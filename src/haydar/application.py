"""GUI-neutral product orchestration.

This module answers the sequencing questions the product contract cares about —
when search may open, when the initial crawl starts, when it is safe to start
the watcher — without any Qt involvement. The Qt controller and the CLI are both
thin adapters over it, which is what keeps the frontend replaceable and lets the
sequencing be tested without a display.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass

from haydar.config import HaydarConfig, SettingsRevision
from haydar.indexer.engine import IndexSnapshot
from haydar.indexer.jobs import IndexJobCoordinator
from haydar.lifecycle import IndexLifecycle
from haydar.setup import SetupCoordinator, SetupEvent

logger = logging.getLogger(__name__)

SetupEventCallback = Callable[[SetupEvent], None]
SnapshotCallback = Callable[[IndexSnapshot], None]
ReadyCallback = Callable[[HaydarConfig], None]


@dataclass
class WatcherHandle:
    """A started watcher plus the folder snapshot it was started against."""

    watcher: object
    folders: tuple[str, ...]


def default_watcher_factory(config: HaydarConfig):
    """Build the real file watcher.

    Lives here rather than in the Qt layer so ``ui/`` never imports the indexer
    package; the import is local so this module stays dependency-light.
    """
    from haydar.indexer.watcher import FileWatcher

    return FileWatcher(config)


class ApplicationService:
    """Coordinate setup, indexing, and watcher timing for one configuration."""

    def __init__(
        self,
        config: HaydarConfig,
        *,
        setup_coordinator: SetupCoordinator | None = None,
        job_coordinator: IndexJobCoordinator | None = None,
        watcher_factory: Callable[[HaydarConfig], object] | None = None,
    ) -> None:
        self.config = config
        self._store_lock = threading.RLock()
        self._shared_store: object | None = None
        self.lifecycle = IndexLifecycle(config)
        self.setup = setup_coordinator or SetupCoordinator(config)
        self.jobs = job_coordinator or IndexJobCoordinator(
            config,
            lifecycle=self.lifecycle,
            store_provider=self.get_shared_store,
        )
        # ``None`` disables watching outright (headless callers and tests);
        # real callers pass ``default_watcher_factory``.
        self._watcher_factory = watcher_factory
        self._watcher: WatcherHandle | None = None
        self._watcher_lock = threading.RLock()
        self._settings_lock = threading.RLock()
        self._changing_settings = False
        self.recovery_reason = ""
        self._repair_control = None

    def repair(self):
        from haydar.indexer.engine import JobControl
        from haydar.search.generations import rebuild

        with self._settings_lock, self.jobs.settings_change():
            self._changing_settings = True
            self._repair_control = JobControl()
            try:
                self.jobs.cancel()
                self.stop_watcher()
                if not self.jobs.wait_for_terminal(30):
                    raise TimeoutError("Previous job is still running. Retry repair shortly.")
                rebuild(self.config, control=self._repair_control)
                self.set_shared_store(None)
                self.recovery_reason = ""
            finally:
                self._repair_control = None
                self._changing_settings = False

    def cancel_repair(self):
        if self._repair_control:
            self._repair_control.request_cancel()

    # -- shared store & warm-up --------------------------------------------

    def set_shared_store(self, store: object | None) -> None:
        """Register the verified VectorStore so setup/indexing/search share one load."""
        with self._store_lock:
            self._shared_store = store

    def get_shared_store(self) -> object | None:
        with self._store_lock:
            return self._shared_store

    def warmup_search(self) -> None:
        """Run a single warm semantic query so HNSW pages & kernels are resident."""
        from haydar.search.store import VectorStore

        with self._store_lock:
            store = self._shared_store
        if store is None:
            store = VectorStore(self.config, allow_download=False)
            self.set_shared_store(store)
        query = getattr(store, "query", None)
        if callable(query):
            query("haydar warm up", n_results=1)
        else:
            probe = getattr(store, "embed_probe", None)
            if callable(probe):
                probe("haydar warm up")

    # -- readiness ---------------------------------------------------------

    @property
    def needs_onboarding(self) -> bool:
        """Whether the user must stay in setup before search opens.

        Per the strict onboarding gate, search opens only once prerequisites
        are ready *and* the initial index is complete. Migrated legacy
        installs (``search_ready=True``, ``initial_index_state="complete"``)
        still bypass onboarding completely.
        """
        return (
            not self.config.search_ready
            or self.config.initial_index_state != "complete"
        )

    def prepare_search(
        self,
        *,
        progress_callback: SetupEventCallback | None = None,
        cancel_event: threading.Event | None = None,
    ) -> HaydarConfig:
        """Provision search prerequisites. Returns once readiness is persisted."""
        result = self.setup.prepare_search(
            progress_callback=progress_callback, cancel_event=cancel_event
        )
        last_store = getattr(self.setup, "last_store", None)
        if last_store is not None:
            self.set_shared_store(last_store)
        return result

    # -- indexing ----------------------------------------------------------

    def start_initial_index_if_due(self) -> str | None:
        """Apply the launch policy for the initial crawl."""
        from haydar.indexer.engine import maintenance_due

        if self.config.initial_index_state == "complete" and maintenance_due(self.config):
            return self.jobs.catch_up()
        if not self.config.folders:
            logger.info("No folders configured; skipping the initial index.")
            return None
        return self.jobs.autostart_if_due()

    def pause_index(self) -> None:
        self.jobs.pause()

    def cancel_index(self) -> None:
        self.jobs.cancel()

    def resume_index(self) -> str:
        return self.jobs.resume()

    def retry_index(self) -> str:
        return self.jobs.start_initial()

    def rebuild_index(self) -> str:
        """Start an explicit full refresh, which is allowed even from complete."""
        return self.jobs.start_initial(force=True)

    def snapshot(self) -> IndexSnapshot:
        return self.jobs.snapshot()

    def subscribe(self, callback: SnapshotCallback):
        return self.jobs.subscribe(callback)

    # -- watcher -----------------------------------------------------------

    @property
    def watcher_running(self) -> bool:
        return self._watcher is not None

    def watcher_diagnostics(self) -> dict[str, object]:
        """Return bounded diagnostics for the active watcher, if any."""
        with self._watcher_lock:
            if self._watcher is None:
                return {"watcher_running": False}
            diag_fn = getattr(self._watcher.watcher, "diagnostics", None)
            data = dict(diag_fn()) if callable(diag_fn) else {}
            data["watcher_running"] = True
            return data

    def indexing_diagnostics(self) -> dict[str, object]:
        """Return bounded diagnostics for the job coordinator."""
        diag_fn = getattr(self.jobs, "diagnostics", None)
        return dict(diag_fn()) if callable(diag_fn) else {}

    def start_watcher_if_eligible(self) -> bool:
        """Start the watcher only after a safe terminal crawl state.

        Two conditions must both hold: the persisted lifecycle is in a safe
        terminal state, and no index worker is still holding the writer lock.
        Starting earlier would let watcher writes race the crawl.

        A short incremental catch-up runs after the observer is live so changes
        made during the crawl-to-watch gap are not lost. It is started *after*
        scheduling the observer on purpose: a scan first would reopen the same
        gap between the scan finishing and the observer starting.
        """
        if self._watcher_factory is None:
            # Explicitly disabled (tests, headless callers).
            return False
        with self._watcher_lock:
            if self._changing_settings or self._watcher is not None:
                return False
            if not self.jobs.is_watcher_eligible:
                logger.debug(
                    "Watcher not started: state=%s running=%s",
                    self.lifecycle.state,
                    self.jobs.is_running,
                )
                return False
            if not self.config.folders:
                return False

            watcher = self._watcher_factory(self.config)
            # A burst that outruns the bounded queue drops writes, so the
            # watcher answers overflow with the same catch-up scan.
            register = getattr(watcher, "set_overflow_callback", None)
            if callable(register):
                register(self.request_catch_up)
            report = getattr(watcher, "set_failure_callback", None)
            if callable(report):
                report(self.jobs.watcher_failed)
            start = getattr(watcher, "start", None)
            if callable(start):
                start(blocking=False)
            self._watcher = WatcherHandle(
                watcher=watcher, folders=tuple(self.config.folders)
            )
            logger.info("Watcher started for %d folder(s).", len(self.config.folders))

        self.request_catch_up()
        return True

    def request_catch_up(self) -> str | None:
        """Run an incremental pass to close a gap the watcher could not observe.

        Used both for the crawl-to-watch handoff and for queue overflow. It is
        an *incremental* job by design: it must not regress a completed initial
        crawl, and a cancelled or paused crawl must not gain deletion
        reconciliation it never earned.
        """
        if not self.config.folders or self._changing_settings:
            return None
        try:
            if self.config.initial_index_state == "complete":
                return self.jobs.catch_up()
            return self.jobs.start_incremental()
        except Exception:
            logger.exception("Could not start the watcher catch-up scan")
            return None

    def stop_watcher(self) -> None:
        with self._watcher_lock:
            if self._watcher is None:
                return
            stop = getattr(self._watcher.watcher, "stop", None)
            if callable(stop) and stop() is False:
                raise TimeoutError("The watcher is still stopping. Retry settings shortly.")
            self._watcher = None

    def apply_folder_change(self, folders: list[str]) -> None:
        from dataclasses import replace

        with self._settings_lock:
            self.apply_settings(replace(SettingsRevision.capture(self.config), folders=tuple(folders)))

    def apply_settings(self, revision: SettingsRevision) -> None:
        """Validate before draining. A failed commit leaves the old scope active."""
        with self._settings_lock:
            self.config.check_revision()
            draft = revision.apply_to(self.config)
            scope_changed = (
                draft.folders != self.config.folders
                or draft.excluded_patterns != self.config.excluded_patterns
            )
            restart = scope_changed or any(
                getattr(draft, key) != getattr(self.config, key)
                for key in ("watcher_debounce_seconds", "chunk_size", "chunk_overlap", "embedding_model")
            )
            if not restart:
                self.config.publish(revision)
                return

            with self._watcher_lock:
                self._changing_settings = True
                watching = self.watcher_running
            running = self.config.initial_index_state == "running"
            try:
                with self.jobs.settings_change():
                    self.jobs.cancel()
                    self.stop_watcher()
                    if not self.jobs.wait_for_terminal(timeout=30):
                        raise TimeoutError("Indexing is still stopping. Retry settings shortly.")
                    self.config.publish(revision)
            finally:
                self._changing_settings = False
                if watching and self.config.settings_revision == revision.base:
                    self.start_watcher_if_eligible()

            if scope_changed or running:
                self.jobs.start_initial()
            elif watching:
                self.start_watcher_if_eligible()

    # -- shutdown ----------------------------------------------------------

    def shutdown(self, timeout: float = 10.0) -> None:
        """Stop the watcher, cooperatively pause indexing, and release stores."""
        self.jobs.pause()
        self.stop_watcher()
        self.jobs.shutdown(timeout=timeout)
