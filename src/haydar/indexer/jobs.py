"""GUI-neutral job coordination for indexing runs.

This is the layer the Qt controller and the CLI both drive. It owns the worker
thread, translates run outcomes into persisted lifecycle transitions, and hands
subscribers immutable snapshots. Nothing here imports Qt, so the same
orchestration is exercised by tests and by ``haydar-cli.exe``.

The UI is deliberately kept out of the business of deciding what a run *meant*:
it renders whatever snapshot it is given, and this class decides whether a stop
was a pause, a cancellation, or a failure.
"""

from __future__ import annotations

import logging
import secrets
import threading
from collections.abc import Callable
from contextlib import ExitStack, closing, contextmanager
from dataclasses import replace

from haydar.config import IMAGE_EXTENSIONS, HaydarConfig
from haydar.indexer.engine import (
    IndexingEngine,
    IndexSnapshot,
    JobControl,
    JobKind,
    JobOutcome,
    JobPhase,
)
from haydar.lifecycle import IndexLifecycle
from haydar.ownership import profile_writer

logger = logging.getLogger(__name__)

# How long shutdown waits for a cooperative pause before giving up and letting
# next-launch recovery handle it.
SHUTDOWN_GRACE_SECONDS = 10.0

IndexEventCallback = Callable[[IndexSnapshot], None]
EngineFactory = Callable[[HaydarConfig], IndexingEngine]


class Subscription:
    """A cancellable registration for job snapshots."""

    def __init__(self, unsubscribe: Callable[[], None]) -> None:
        self._unsubscribe = unsubscribe
        self._active = True

    def cancel(self) -> None:
        if self._active:
            self._active = False
            self._unsubscribe()


class IndexJobCoordinator:
    """Own the lifecycle of indexing runs for one configuration.

    Duplicate starts are idempotent while a run is active. Pause and cancel are
    *requests*: the state only changes once the worker acknowledges by reaching
    a terminal snapshot, so the UI never shows a state the data has not reached.
    """

    def __init__(
        self,
        config: HaydarConfig,
        *,
        engine_factory: EngineFactory | None = None,
        lifecycle: IndexLifecycle | None = None,
        store_provider: Callable[[], object | None] | None = None,
    ) -> None:
        self.config = config
        self.lifecycle = lifecycle or IndexLifecycle(config)
        self._store_provider = store_provider
        self._engine_factory = engine_factory or self._default_engine_factory
        self._subscribers: list[IndexEventCallback] = []
        self._lock = threading.RLock()
        self._changing_settings = False
        self._thread: threading.Thread | None = None
        self._control = JobControl()
        self._snapshot = IndexSnapshot(
            phase=JobPhase.STARTING,
            outcome=None,
        )
        self._run_id: str | None = None
        self._terminal = threading.Event()
        self._terminal.set()
        self._retried_this_launch = False
        self._catch_up_pending = False
        self._catch_up_requests = 0
        self._catch_up_runs = 0
        self._last_catch_up_at: float | None = None

    def _default_engine_factory(self, cfg: HaydarConfig) -> IndexingEngine:
        store = self._store_provider() if self._store_provider is not None else None
        return IndexingEngine(cfg, allow_download=False, store=store)  # type: ignore[arg-type]

    # -- subscription ------------------------------------------------------

    def subscribe(self, callback: IndexEventCallback) -> Subscription:
        with self._lock:
            self._subscribers.append(callback)

        def remove() -> None:
            with self._lock:
                if callback in self._subscribers:
                    self._subscribers.remove(callback)

        return Subscription(remove)

    def snapshot(self) -> IndexSnapshot:
        """Return a copy of the latest snapshot, safe to read from any thread."""
        with self._lock:
            return replace(self._snapshot)

    def _publish(self, snapshot: IndexSnapshot) -> None:
        with self._lock:
            self._snapshot = replace(snapshot)
            subscribers = list(self._subscribers)
        for callback in subscribers:
            try:
                callback(self.snapshot())
            except Exception:
                # A misbehaving subscriber must not take down indexing.
                logger.exception("Index snapshot subscriber failed")

    # -- state -------------------------------------------------------------

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def is_watcher_eligible(self) -> bool:
        """Whether the watcher may start: safe terminal state *and* no live writer.

        Both halves matter. A persisted terminal state with a worker still
        finishing its final flush would mean the watcher races the crawl for the
        writer lock.
        """
        return self.lifecycle.is_watcher_eligible and not self.is_running

    # -- commands ----------------------------------------------------------

    def start_initial(self, *, force: bool = False) -> str:
        """Start or resume the initial crawl; returns a stable run id."""
        return self._start(
            kind=JobKind.REBUILD if force else JobKind.INITIAL, force=force
        )

    def resume(self) -> str:
        """Explicitly resume a paused or cancelled crawl."""
        return self._start(kind=JobKind.INITIAL, force=False)

    def start_incremental(self) -> str:
        """Run a catch-up pass without touching initial-crawl completion."""
        return self._start(kind=JobKind.INCREMENTAL, force=False)

    def watcher_failed(self, reason: str) -> None:
        self._publish(IndexSnapshot(kind=JobKind.INCREMENTAL, phase=JobPhase.FAILED,
                                    outcome=JobOutcome.FAILED, error_message=reason))

    def diagnostics(self) -> dict[str, object]:
        """Return bounded, thread-safe job and catch-up diagnostics."""
        with self._lock:
            return {
                "is_running": self.is_running,
                "run_id": self._run_id,
                "kind": self._snapshot.kind.value if self._snapshot.kind else None,
                "phase": self._snapshot.phase.value if self._snapshot.phase else None,
                "outcome": self._snapshot.outcome.value if self._snapshot.outcome else None,
                "catch_up_pending": self._catch_up_pending,
                "catch_up_requests": self._catch_up_requests,
                "catch_up_runs": self._catch_up_runs,
                "last_catch_up_at": self._last_catch_up_at,
            }

    def catch_up(self) -> str:
        import time

        with self._lock:
            self._catch_up_requests += 1
            if self.is_running:
                self._catch_up_pending = True
                return self._run_id or ""
            self._catch_up_runs += 1
            self._last_catch_up_at = time.time()
            return self._start(kind=JobKind.INCREMENTAL, force=False, authoritative=True)

    def start_ocr_backfill(self, ocr_version: str) -> str:
        """Index images that were deferred or processed by an older OCR engine.

        This is a separate job kind on purpose: it must never regress an
        already-complete initial crawl, and it touches only image records.
        """
        return self._start(
            kind=JobKind.OCR_BACKFILL,
            force=False,
            only_extensions=frozenset(IMAGE_EXTENSIONS),
            ocr_version=ocr_version,
        )

    @contextmanager
    def settings_change(self):
        """Prevent catch-up, OCR or retries entering between drain and commit."""
        with self._lock:
            if self._changing_settings:
                raise RuntimeError("Settings are already being saved.")
            self._changing_settings = True
        try:
            yield
        finally:
            with self._lock:
                self._changing_settings = False

    def _start(
        self,
        *,
        kind: JobKind,
        force: bool,
        only_extensions: frozenset[str] | None = None,
        ocr_version: str = "",
        authoritative: bool = False,
    ) -> str:
        with self._lock, ExitStack() as ownership:
            ownership.enter_context(profile_writer("Haydar indexing", shared=True))
            if self._changing_settings:
                raise RuntimeError("Wait for Settings to finish saving.")
            if self.is_running:
                # Idempotent: a second click returns the run already in flight.
                return self._run_id or ""

            run_id = secrets.token_hex(4)
            self._run_id = run_id
            self._control = JobControl()

            # Only a full crawl owns the persisted initial-index lifecycle.
            # Incremental and OCR jobs must not regress a completed crawl.
            if kind is JobKind.INITIAL:
                if self.lifecycle.state == "running":
                    self.lifecycle.recover_interrupted_run()
                if self.lifecycle.state != "running":
                    if self.lifecycle.state == "complete":
                        self.lifecycle.invalidate_initial_completion()
                    self.lifecycle.transition("running")

            lease = ownership.pop_all()
            self._terminal = threading.Event()

            thread = threading.Thread(
                target=self._run,
                args=(run_id, kind, force, only_extensions, ocr_version, lease, authoritative),
                name=f"haydar-index-{run_id}",
                daemon=True,
            )
            self._thread = thread
            try:
                thread.start()
            except BaseException:
                lease.close()
                self._thread = None
                self._terminal.set()
                raise
        return run_id

    def pause(self) -> None:
        """Request a pause. The state changes only once the worker acknowledges."""
        with self._lock:
            self._catch_up_pending = False
            self._control.request_pause()

    def cancel(self) -> None:
        """Request cancellation, forfeiting deletion reconciliation for this run."""
        with self._lock:
            self._catch_up_pending = False
            self._control.request_cancel()

    def wait_for_terminal(self, timeout: float | None = None) -> bool:
        """Block until the current run reaches a terminal state."""
        return self._terminal.wait(timeout)

    def shutdown(self, timeout: float = SHUTDOWN_GRACE_SECONDS) -> bool:
        """Cooperatively pause and wait for the writer lock to be released.

        On timeout the persisted state stays ``running``; the next launch
        recovers it to ``paused`` and resumes safely, which is why leaving it is
        correct rather than forcing a state the data may not have reached.
        """
        self._catch_up_pending = False
        if not self.is_running:
            return True
        self.pause()
        acknowledged = self._terminal.wait(timeout)
        if not acknowledged:
            logger.warning(
                "Index worker did not acknowledge pause within %.1fs; "
                "next launch will recover it.",
                timeout,
            )
        return acknowledged

    # -- worker ------------------------------------------------------------

    def _run(
        self,
        run_id: str,
        kind: JobKind,
        force: bool,
        only_extensions: frozenset[str] | None,
        ocr_version: str,
        lease: ExitStack,
        authoritative: bool,
    ) -> None:
        def progress(snapshot: IndexSnapshot) -> None:
            if snapshot.outcome is None:
                self._publish(snapshot)

        try:
            with closing(self._engine_factory(self.config)) as engine:
                snapshot = engine.run_job(
                    kind=kind,
                    force=force,
                    control=self._control,
                    authoritative=authoritative,
                    on_snapshot=progress,
                    on_committed=progress,
                    only_extensions=only_extensions,
                    ocr_version=ocr_version,
                    run_id=run_id,
                )
        except Exception as exc:
            logger.exception("Index job %s crashed", run_id)
            snapshot = replace(
                self.snapshot(),
                run_id=run_id,
                kind=kind,
                phase=JobPhase.FAILED,
                outcome=JobOutcome.FAILED,
                error_message=str(exc),
            )
        try:
            self._apply_outcome(kind, snapshot)
        finally:
            lease.close()
            with self._lock:
                self._thread = None
                self._snapshot = replace(snapshot)
                terminal = self._terminal
                subscribers = list(self._subscribers)
            for callback in subscribers:
                try:
                    callback(replace(snapshot))
                except Exception:
                    logger.exception("Index snapshot subscriber failed")
            terminal.set()
            with self._lock:
                if (
                    self._catch_up_pending
                    and not self._changing_settings
                    and not self._control.pause_requested
                    and not self._control.cancel_requested
                ):
                    self._catch_up_pending = False
                    self.catch_up()

    def _apply_outcome(self, kind: JobKind, snapshot: IndexSnapshot) -> None:
        """Translate a run outcome into a persisted lifecycle transition."""
        if kind is JobKind.INITIAL:
            try:
                if snapshot.outcome is JobOutcome.COMPLETE:
                    self.lifecycle.transition("complete")
                elif snapshot.outcome is JobOutcome.PAUSED:
                    self.lifecycle.transition(
                        "paused",
                        pause_reason="user" if self._control.pause_requested else "interrupted",
                    )
                elif snapshot.outcome is JobOutcome.CANCELLED:
                    self.lifecycle.transition("cancelled")
                elif snapshot.outcome is JobOutcome.FAILED:
                    self.lifecycle.transition("failed", error=snapshot.error_message)
            except Exception as exc:
                logger.exception("Could not persist the index lifecycle transition")
                snapshot.phase = JobPhase.FAILED
                snapshot.outcome = JobOutcome.FAILED
                snapshot.error_message = f"Could not save indexing state: {exc}"

    # -- launch policy -----------------------------------------------------

    def autostart_if_due(self) -> str | None:
        """Start the initial crawl at launch when the persisted state calls for it.

        Encodes the launch policy in one place: ``not_started`` and an
        interrupted pause start immediately, a failure retries once per launch,
        and an explicit cancellation or user pause waits to be asked.
        """
        if self.is_running:
            return None

        if self.lifecycle.state == "running":
            with profile_writer("Haydar recovery", shared=True):
                self.lifecycle.recover_interrupted_run()

        state = self.lifecycle.state
        if state == "failed":
            if self._retried_this_launch:
                return None
            self._retried_this_launch = True
            logger.info("Retrying the previously failed initial index once.")
            return self.start_initial()

        if self.lifecycle.should_autostart_initial_index:
            return self.start_initial()
        return None
