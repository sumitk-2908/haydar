"""Single-lifecycle Qt application controller for onboarding and search.

This is an adapter, not a decision-maker. It converts
:class:`haydar.application.ApplicationService` callbacks into Qt signals and owns
threads and windows; the sequencing rules (when search may open, when the crawl
starts, when the watcher is safe to start) live in the service so they can be
tested without a display.

One ``QApplication`` exists per process. Onboarding and search are top-level
views within that single event loop — the handoff never exits the loop or
constructs a second application.
"""

from __future__ import annotations

import logging
import signal
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

from PySide6.QtCore import QObject, QThread, QTimer, Signal, Slot
from PySide6.QtGui import (
    QAction,
    QFont,
    QIcon,
)
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

from haydar.application import ApplicationService, default_watcher_factory
from haydar.config import HaydarConfig
from haydar.search.indexing_status import IndexSnapshot, JobOutcome
from haydar.ui.icons import brand_tile_icon
from haydar.ui.onboarding import SetupWindow
from haydar.ui.single_instance import SingleInstanceGuard, server_name_for_dir
from haydar.ui.theme import ThemeColors
from haydar.ui.window import (
    SearchWindow,
    _configure_qt_dpi_policy,
    create_search_window,
)

logger = logging.getLogger(__name__)

# How long a completed status stays on screen before the band collapses.
COMPLETE_COLLAPSE_MS = 6000

# Packaged-startup probe cadence. The poll is short so setup is cancelled soon
# after it reports its first phase; the deadline bounds a hung startup.
STARTUP_PROBE_POLL_MS = 50
STARTUP_PROBE_DEADLINE_MS = 120_000


def _is_alive(widget: object) -> bool:
    """Whether a Qt object's underlying C++ instance still exists.

    Deferred callbacks (``QTimer.singleShot``, queued signals) can outlive the
    widget they target: Python still holds a wrapper after Qt has destroyed the
    C++ side, and touching it raises inside the event loop. Checking is cheaper
    than reasoning about every possible teardown order.
    """
    try:
        from shiboken6 import isValid
    except ImportError:  # pragma: no cover - shiboken ships with PySide6
        return widget is not None
    try:
        return isValid(widget)
    except (RuntimeError, TypeError):
        return False


class _OcrInstallWorker(QObject):
    """Provision the OCR engine off the GUI thread."""

    finished = Signal(object)
    failed = Signal(str)
    progress = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self.cancel_event = threading.Event()

    @Slot()
    def run(self) -> None:
        from haydar.ocr import OcrProvisionError, install_ocr

        try:
            result = install_ocr(
                cancel_event=self.cancel_event,
                progress_callback=lambda event: self.progress.emit(event.message),
            )
        except OcrProvisionError as exc:
            # Already phrased for a normal user, and never mentions pip, PATH,
            # or a manual download.
            self.failed.emit(str(exc))
            return
        except Exception as exc:
            logger.exception("OCR provisioning failed")
            self.failed.emit(f"Text recognition setup could not finish. {exc}")
            return

        if not result.ready:
            self.failed.emit(result.message or "Setup did not finish.")
            return
        self.finished.emit(result)

    def cancel(self) -> None:
        self.cancel_event.set()


class _WarmupWorker(QObject):
    """Run one warm semantic query off the GUI thread before handoff."""

    finished = Signal()
    succeeded = Signal()
    failed = Signal(str)

    def __init__(self, service: ApplicationService) -> None:
        super().__init__()
        self._service = service

    @Slot()
    def run(self) -> None:
        try:
            self._service.warmup_search()
            self.succeeded.emit()
        except Exception as exc:
            logger.exception("Search warm-up failed")
            self.failed.emit(str(exc))
        finally:
            self.finished.emit()


def _build_tray_icon() -> QIcon:
    """Render the Warm Cobalt Mono Nodes brand tile (replaces legacy rainbow diamond)."""
    return brand_tile_icon(
        bg_color=ThemeColors.BG_CARD,
        fg_color=ThemeColors.TEXT_PRIMARY,
        border_color="#cfc7ba",
        size=32,
    )


def _format_tray_tooltip(snapshot: IndexSnapshot) -> str:
    if snapshot.outcome is JobOutcome.PAUSED:
        return "Haydar — Indexing paused"
    if snapshot.outcome is JobOutcome.FAILED:
        return "Haydar — Indexing stopped"
    if snapshot.outcome is None and snapshot.discovered > 0:
        if snapshot.has_stable_total:
            done = snapshot.examined + snapshot.skipped_unchanged
            total = snapshot.discovered + snapshot.skipped_unchanged
            return f"Haydar — Indexing ({done:,} of {total:,})"
        return f"Haydar — Discovering ({snapshot.discovered:,} found)"
    return "Haydar — Ready"


class GuiApplicationController(QObject):
    """Own all top-level windows and workers for one Qt event loop."""

    snapshot_received = Signal(object)
    settings_finished = Signal(str)
    repair_finished = Signal(str)

    def __init__(
        self,
        app: QApplication,
        config: HaydarConfig,
        *,
        service: ApplicationService | None = None,
        instance_guard: SingleInstanceGuard | None = None,
    ) -> None:
        super().__init__()
        self.app = app
        self._quitting = False
        self._repairing = False
        self._clear_on_exit = False
        self.repair_finished.connect(self._repair_done)
        # Haydar lives in the system tray and SearchWindow uses Qt.Tool, which
        # Qt excludes from lastWindowClosed counting. Leaving this True makes
        # closing SetupWindow (during onboarding handoff) or SettingsWindow exit
        # the entire process silently.
        self.app.setQuitOnLastWindowClosed(False)
        self.config = config
        self.service = service or _build_service(config)
        self._settings_queue = ThreadPoolExecutor(max_workers=1, thread_name_prefix="haydar-settings")
        self.setup_window: SetupWindow | None = None
        self.search_window: SearchWindow | None = None
        self._instance_guard = instance_guard
        self._tray_icon: QSystemTrayIcon | None = None
        self._tray_menu: QMenu | None = None
        self._tray_settings_action: QAction | None = None
        self._tray_mode_action: QAction | None = None
        self._tray_toggle_index_action: QAction | None = None
        self._tray_indexing_active = False
        self._tray_index_paused = False
        self._got_sigint = False
        self._subscription = None
        self._onboarding_subscription = None
        self._onboarding_active = False
        self._pause_exit_pending = False
        self._warmup_thread: QThread | None = None
        self._warmup_worker: _WarmupWorker | None = None
        self._ocr_thread: QThread | None = None
        self._ocr_worker: _OcrInstallWorker | None = None

        # Job snapshots arrive on a worker thread; this signal marshals them
        # onto the GUI thread, which is the only place widgets may be touched.
        self.snapshot_received.connect(self._on_snapshot)

        self._signal_timer = QTimer(self)
        self._signal_timer.timeout.connect(lambda: None)
        self._signal_timer.start(200)

        signal.signal(signal.SIGINT, self._handle_sigint)
        if self._instance_guard is not None:
            self._instance_guard.activation_requested.connect(
                self.activate_existing_window
            )
        self.app.aboutToQuit.connect(self.shutdown)

    # -- tray & single-instance activation ---------------------------------

    def _setup_tray_icon(self) -> None:
        """Create the system tray icon when supported by the current platform."""
        if self._tray_icon is not None or not QSystemTrayIcon.isSystemTrayAvailable():
            return
        tray = QSystemTrayIcon(_build_tray_icon(), self)
        tray.setToolTip("Haydar — Ready")

        menu = QMenu()
        menu.setStyleSheet(
            f"""
            QMenu {{
                background-color: {ThemeColors.BG_CARD};
                border: 1px solid {ThemeColors.HAIRLINE_STRONG_QSS};
                border-radius: 10px;
                padding: 6px;
                color: {ThemeColors.TEXT_PRIMARY};
                font-size: 12.5px;
            }}
            QMenu::item {{
                padding: 6px 12px;
                border-radius: 6px;
                min-width: 196px;
            }}
            QMenu::item:selected {{
                background-color: {ThemeColors.BG_RAISED};
                color: {ThemeColors.TEXT_PRIMARY};
            }}
            QMenu::item:disabled {{
                color: {ThemeColors.TEXT_MUTED};
            }}
            QMenu::separator {{
                height: 1px;
                background: {ThemeColors.HAIRLINE_QSS};
                margin: 4px 6px;
            }}
            """
        )
        open_action = QAction("Open Haydar", menu)
        self._tray_open_action = open_action
        open_action.triggered.connect(self.activate_existing_window)
        menu.addAction(open_action)

        mode_action = QAction("Mode: Semantic\tCtrl+Tab", menu)
        mode_action.triggered.connect(self._toggle_mode_from_tray)
        mode_action.setEnabled(False)
        menu.addAction(mode_action)

        menu.addSeparator()

        toggle_index_action = QAction("Pause indexing", menu)
        toggle_index_action.triggered.connect(self._toggle_index_from_tray)
        toggle_index_action.setEnabled(False)
        menu.addAction(toggle_index_action)

        settings_action = QAction("Settings", menu)
        settings_action.triggered.connect(self._open_settings_from_tray)
        menu.addAction(settings_action)

        menu.addSeparator()
        quit_action = QAction("Quit", menu)
        quit_action.triggered.connect(self.request_quit)
        menu.addAction(quit_action)

        tray.setContextMenu(menu)
        tray.activated.connect(self._on_tray_activated)
        tray.show()

        self._tray_icon = tray
        self._tray_menu = menu
        self._tray_settings_action = settings_action
        self._tray_mode_action = mode_action
        self._tray_toggle_index_action = toggle_index_action
        self._update_tray_state(self.service.snapshot())

    def _sync_hotkey_hint(self, *_args):
        listener = getattr(self.search_window, "_hotkey_listener", None)
        hint = ""
        if listener:
            hint = "\t" + "+".join(k.strip("<>").title() for k in listener.hotkey.split("+"))
        if hasattr(self, "_tray_open_action") and _is_alive(self._tray_open_action):
            self._tray_open_action.setText("Open Haydar" + hint)

    def _update_tray_state(self, snapshot: IndexSnapshot) -> None:
        if self._tray_icon is None or not _is_alive(self._tray_icon):
            return
        self._sync_hotkey_hint()
        self._tray_icon.setToolTip(_format_tray_tooltip(snapshot))
        if self._tray_settings_action is not None:
            self._tray_settings_action.setEnabled(
                self.search_window is not None and not self._onboarding_active
            )
        if self._tray_mode_action is not None:
            ready = self.search_window is not None and not self._onboarding_active
            self._tray_mode_action.setEnabled(ready)
            mode = getattr(self.search_window, "search_mode", self.config.default_search_mode)
            label = "Keyword" if mode == "keyword" else "Semantic"
            self._tray_mode_action.setText(f"Mode: {label}\tCtrl+Tab")
        if self._tray_toggle_index_action is not None:
            if snapshot.outcome is None and not self._onboarding_active:
                self._tray_indexing_active = True
                self._tray_index_paused = False
                self._tray_toggle_index_action.setText("Pause indexing")
                self._tray_toggle_index_action.setEnabled(True)
            elif snapshot.outcome is JobOutcome.PAUSED:
                self._tray_indexing_active = False
                self._tray_index_paused = True
                self._tray_toggle_index_action.setText("Resume indexing")
                self._tray_toggle_index_action.setEnabled(True)
            else:
                self._tray_indexing_active = False
                self._tray_index_paused = False
                self._tray_toggle_index_action.setText("Pause indexing")
                self._tray_toggle_index_action.setEnabled(False)

    @Slot(object)
    def _on_tray_activated(self, reason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.activate_existing_window()

    @Slot()
    def activate_existing_window(self) -> None:
        """Bring the active onboarding or search window to the foreground."""
        if self.setup_window is not None and _is_alive(self.setup_window):
            self.setup_window.show()
            self.setup_window.raise_()
            self.setup_window.activateWindow()
            return
        if self.search_window is not None and _is_alive(self.search_window):
            if not self.search_window.isVisible():
                self.search_window.toggle()
            else:
                self.search_window.raise_()
                self.search_window.activateWindow()
                if hasattr(self.search_window, "search_input"):
                    self.search_window.search_input.setFocus()

    @Slot()
    def _open_settings_from_tray(self) -> None:
        if self.search_window is not None and _is_alive(self.search_window):
            show_settings = getattr(self.search_window, "_show_settings", None)
            if callable(show_settings):
                show_settings()

    @Slot()
    def _toggle_mode_from_tray(self) -> None:
        if self.search_window is not None and _is_alive(self.search_window):
            toggle = getattr(self.search_window, "toggle_search_mode", None)
            if callable(toggle):
                toggle()
                self._update_tray_state(self.service.snapshot())

    @Slot()
    def _toggle_index_from_tray(self) -> None:
        if self._tray_indexing_active:
            self.service.pause_index()
        elif self._tray_index_paused:
            self._resume_index()

    # -- startup -----------------------------------------------------------

    def start(self) -> None:
        """Show onboarding or go straight to search under the strict gate."""
        self._setup_tray_icon()
        if not self.service.needs_onboarding and not self.service.recovery_reason:
            # Complete installs and migrated legacy installs bypass onboarding.
            self._show_search(self.config)
            return

        self._onboarding_active = True
        self._pause_exit_pending = False
        from haydar.startup_probe import is_probing

        state = self.config.initial_index_state
        self.setup_window = SetupWindow(self.config, auto_start=False)
        self.setup_window.ready.connect(self._on_prereqs_ready)
        self.setup_window.pause_requested.connect(self._on_pause_indexing)
        self.setup_window.pause_exit_requested.connect(self._on_pause_exit)
        self.setup_window.resume_requested.connect(self._on_resume_setup)
        self.setup_window.retry_requested.connect(self._retry_stage)
        self.setup_window.repair_requested.connect(self._repair)
        self.setup_window.cancelled.connect(self._setup_closed)
        self.setup_window.show()

        if self.service.recovery_reason:
            self.setup_window.show_recovery(self.service.recovery_reason)
        elif is_probing():
            self.setup_window._start_setup_worker()
        elif not self.config.search_ready or not self.config.folders:
            self.setup_window.review_folders()
        elif state == "cancelled" or (
            state == "paused" and self.config.initial_index_pause_reason == "user"
        ):
            self.setup_window.show_resumable_pause(
                f"Initial indexing was {state}. Resume setup when you're ready."
            )
        elif state == "failed":
            self.setup_window.begin_indexing_stage()
            self.setup_window._on_failed(self.config.initial_index_error or "Indexing failed. Retry setup.")
        else:
            self._begin_onboarding_indexing(resumed=state in ("paused", "running"))

    @Slot()
    def _setup_closed(self):
        if self._onboarding_active:
            self.request_quit()

    @Slot(str)
    def _retry_stage(self, stage):
        if stage == "warmup":
            self._begin_warmup()
        else:
            self._begin_onboarding_indexing(resumed=True)

    @Slot()
    def _repair(self):
        if self._repairing or self._quitting:
            return
        self._repairing = True
        self.service.cancel_index()
        if self.search_window is not None:
            self.search_window._invalidate_search()
            self.search_window.search_input.setEnabled(False)
            settings = self.search_window._settings_window
            settings.setEnabled(False)
            settings.health_label.setText("Building a new index. The previous index stays in place until verification.")
        elif self.setup_window:
            self.setup_window.begin_warmup_stage()
            self.setup_window.title_label.setText("Repairing the index")
            self.setup_window.status_label.setText("Building and verifying a new index...")

        def run():
            try:
                self.service.repair()
            except Exception as exc:
                logger.exception("Index repair failed")
                self.repair_finished.emit(str(exc) or "Repair failed.")
            else:
                self.repair_finished.emit("")

        self._settings_queue.submit(run)

    @Slot(str)
    def _repair_done(self, error):
        self._repairing = False
        if self._quitting:
            return
        if self.setup_window:
            if error:
                self.setup_window.show_recovery(error)
            else:
                self._begin_warmup()
            return
        window = self.search_window
        settings = window._settings_window
        settings.setEnabled(True)
        window.search_input.setEnabled(True)
        if error:
            settings.health_label.setText(error)
        else:
            window.reopen_index()
            settings.refresh_health()
        self._maybe_start_watcher()

    @Slot(object)
    def _on_prereqs_ready(self, config: HaydarConfig) -> None:
        """Called once SetupCoordinator persists search_ready."""
        if self._quitting:
            return
        self.config = config
        self.service.config = config
        if self.setup_window is not None and _is_alive(self.setup_window):
            verified_store = getattr(self.setup_window, "verified_store", None)
            if verified_store is not None:
                self.service.set_shared_store(verified_store)

        if not self.service.needs_onboarding and not self.service.recovery_reason:
            self._handoff_to_search(config)
            return
        self._begin_onboarding_indexing(
            resumed=config.initial_index_state in ("paused", "cancelled", "failed", "running")
        )

    @Slot(object)
    def _on_search_ready(self, config: HaydarConfig) -> None:
        """Complete onboarding handoff: show SearchWindow before closing SetupWindow."""
        self._handoff_to_search(config)

    def _handoff_to_search(self, config: HaydarConfig) -> None:
        self.config = config
        self.service.config = config
        self._onboarding_active = False
        if self._onboarding_subscription is not None:
            self._onboarding_subscription.cancel()
            self._onboarding_subscription = None
        logger.info("Onboarding complete; handing off to search window.")
        # Search opens first, then onboarding closes. quitOnLastWindowClosed is
        # also disabled so closing the last non-Tool Qt.Window never quits Qt.
        self._show_search(config, start_initial=False)
        if self.search_window is not None and _is_alive(self.search_window):
            if hasattr(self.search_window, "raise_"):
                self.search_window.raise_()
            if hasattr(self.search_window, "activateWindow"):
                self.search_window.activateWindow()
        if self.setup_window is not None:
            self.setup_window.close()
            self._retired_setup = self.setup_window
            self.setup_window = None

    def _begin_onboarding_indexing(self, *, resumed: bool = False) -> None:
        window = self.setup_window
        if window is not None and _is_alive(window):
            window.begin_indexing_stage(resumed=resumed)
        if self._onboarding_subscription is None:
            self._onboarding_subscription = self.service.subscribe(
                self.snapshot_received.emit
            )
        if not self.config.folders:
            if window:
                window.review_folders()
            return
        try:
            run_id = (
                self.service.resume_index()
                if resumed
                else self.service.start_initial_index_if_due()
            )
            if run_id is None and self.config.initial_index_state == "complete":
                self._begin_warmup()
        except Exception:
            logger.exception("Could not start onboarding indexing")
            if window is not None and _is_alive(window):
                window._on_failed("Could not start indexing your folders.")

    @Slot()
    def _on_pause_indexing(self) -> None:
        self._pause_exit_pending = False
        self.service.pause_index()

    @Slot()
    def _on_pause_exit(self) -> None:
        self._pause_exit_pending = True
        self.service.pause_index()
        self.request_quit()

    @Slot()
    def _on_resume_setup(self) -> None:
        self._pause_exit_pending = False
        self._begin_onboarding_indexing(resumed=True)

    def _begin_warmup(self) -> None:
        if self._quitting:
            return
        if self._warmup_thread is not None:
            QTimer.singleShot(60, self, self._begin_warmup)
            return
        window = self.setup_window
        if window is not None and _is_alive(window):
            window.begin_warmup_stage()
        thread = QThread(self)
        worker = _WarmupWorker(self.service)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.succeeded.connect(self._on_warmup_finished)
        worker.failed.connect(self._warmup_failed)
        worker.finished.connect(thread.quit)
        thread.finished.connect(self._on_warmup_thread_finished)
        self._warmup_thread = thread
        self._warmup_worker = worker
        thread.start()

    @Slot(str)
    def _warmup_failed(self, error):
        if self.setup_window and not self._quitting:
            self.setup_window._on_failed(f"Semantic search is unavailable. {error}")

    @Slot()
    def _on_warmup_finished(self) -> None:
        if self._quitting:
            return
        if self._pause_exit_pending:
            self.request_quit()
            return
        self._handoff_to_search(self.config)

    @Slot()
    def _on_warmup_thread_finished(self) -> None:
        if self._warmup_worker is not None:
            self._warmup_worker.deleteLater()
        self._warmup_worker = None
        self._warmup_thread = None

    def _show_search(
        self, config: HaydarConfig, *, start_initial: bool = True
    ) -> None:
        if self.search_window is not None:
            return
        shared_store = self.service.get_shared_store()
        if shared_store is not None:
            self.search_window = create_search_window(config, store=shared_store)
        else:
            self.search_window = create_search_window(config)
        self._wire_status_controls(self.search_window)
        self.search_window.toggle()

        self._subscription = self.service.subscribe(self.snapshot_received.emit)
        if start_initial:
            # Start on the next event-loop turn so the window is interactive first.
            # `self` is passed as the timer's context object so Qt cancels the pending
            # call if this controller is destroyed first.
            QTimer.singleShot(0, self, self._start_initial_index)
        else:
            self._maybe_start_watcher()

    def _wire_status_controls(self, window: SearchWindow) -> None:
        catch_up = getattr(window, "catch_up_requested", None)
        if catch_up is not None and hasattr(catch_up, "connect"):
            catch_up.connect(self._on_catch_up_requested)
        folders_changed = getattr(window, "folders_changed_requested", None)
        settings = getattr(window, "_settings_window", None)
        if settings is not None:
            settings.managed_save = True
            settings.repair_requested.connect(self._repair)
            settings.retry_requested.connect(self._on_catch_up_requested)
            settings.log_requested.connect(self._open_log)
            settings.clear_requested.connect(self._clear_and_quit)
            settings.save_requested.connect(self._save_settings)
            if hasattr(window, "finish_hotkey"):
                self.settings_finished.connect(window.finish_hotkey)
            self.settings_finished.connect(self._sync_hotkey_hint)
            self._sync_hotkey_hint()
            self.settings_finished.connect(settings.finish_save)
        elif folders_changed is not None and hasattr(folders_changed, "connect"):
            folders_changed.connect(self._on_folders_changed)
        band = getattr(window, "index_band", None)
        if band is None:
            return
        band.pause_requested.connect(self.service.pause_index)
        band.cancel_requested.connect(self.service.cancel_index)
        band.resume_requested.connect(self._resume_index)
        band.retry_requested.connect(self._retry_index)
        if hasattr(band, "rescan_requested"):
            band.rescan_requested.connect(self._on_catch_up_requested)
        band.install_ocr_requested.connect(self.install_ocr)
        band.view_log_requested.connect(self._open_log)

    @Slot()
    def _on_catch_up_requested(self) -> None:
        try:
            self.service.request_catch_up()
        except Exception:
            logger.exception("Could not start index catch-up")

    @Slot(list)
    def _on_folders_changed(self, folders: list[str]) -> None:
        # Run off the GUI thread because apply_folder_change waits for any
        # active crawl to reach a terminal state before starting the new one.
        def _apply() -> None:
            try:
                self.service.apply_folder_change(folders)
            except Exception:
                logger.exception("Could not apply folder change")

        self._settings_queue.submit(_apply)

    @Slot(object)
    def _save_settings(self, revision) -> None:
        if (self.search_window and revision.hotkey != self.config.hotkey
                and not self.search_window.prepare_hotkey(revision.hotkey)):
            self.settings_finished.emit(
                "That shortcut could not be registered. Choose another. You can still use the tray."
            )
            return

        def commit() -> None:
            try:
                self.service.apply_settings(revision)
            except Exception as exc:
                logger.exception("Could not apply settings")
                self.settings_finished.emit(str(exc))
            else:
                self.settings_finished.emit("")

        self._settings_queue.submit(commit)

    @Slot()
    def _start_initial_index(self) -> None:
        if self._quitting:
            return
        try:
            self.service.start_initial_index_if_due()
        except Exception:
            logger.exception("Could not start the initial index")
        self._maybe_start_watcher()

    # -- job status --------------------------------------------------------

    @Slot(object)
    def _on_snapshot(self, snapshot: IndexSnapshot) -> None:
        if self._quitting or self._repairing:
            return
        self._update_tray_state(snapshot)
        # During strict onboarding, progress drives SetupWindow until warm-up.
        if self._onboarding_active:
            setup = self.setup_window
            if setup is not None and _is_alive(setup):
                setup.update_index_snapshot(snapshot)
            if snapshot.outcome is JobOutcome.COMPLETE:
                self._begin_warmup()
                return
            if snapshot.outcome is JobOutcome.PAUSED:
                if self._pause_exit_pending:
                    if self.config.initial_index_state == "paused":
                        self._pause_exit_pending = False
                        self.request_quit()
                    return
                if setup is not None and _is_alive(setup):
                    done = snapshot.committed_files + snapshot.skipped_unchanged
                    total = snapshot.discovered + snapshot.skipped_unchanged
                    msg = (
                        f"{done:,} of {total:,} files already saved."
                        if total > 0
                        else "Your progress is saved. Resume when ready."
                    )
                    setup.show_resumable_pause(msg)
                return
            if snapshot.outcome is JobOutcome.FAILED:
                if setup is not None and _is_alive(setup):
                    setup._on_failed(
                        snapshot.error_message or "Indexing stopped unexpectedly."
                    )
                return
            if snapshot.outcome is JobOutcome.CANCELLED and setup is not None:
                setup.show_resumable_pause("Indexing was cancelled. Resume when ready.")
            return

        window = self.search_window
        if window is None:
            return
        if hasattr(window, "_is_indexing"):
            window._is_indexing = snapshot.outcome is None
        band = getattr(window, "index_band", None)
        # Snapshots originate on a worker thread, so the window may have closed
        # between the emit and this slot running.
        if band is not None and _is_alive(band):
            band.update_snapshot(snapshot)
            window.refresh_layout()

        if snapshot.outcome is not None:
            settings = getattr(window, "_settings_window", None)
            if settings is not None and settings.isVisible():
                settings.refresh_health()
            if snapshot.outcome is JobOutcome.COMPLETE:
                # Context object, so a controller destroyed inside this six-second
                # window cancels the callback instead of being called after free.
                # `_collapse_status` still guards the band, which can die on its own.
                QTimer.singleShot(COMPLETE_COLLAPSE_MS, self, self._collapse_status)
            # A terminal state may have made the watcher eligible.
            self._maybe_start_watcher()

    @Slot()
    def _collapse_status(self) -> None:
        window = self.search_window
        if window is None:
            return
        band = getattr(window, "index_band", None)
        snapshot = self.service.snapshot()
        # Only collapse if still complete: a new run may have started since.
        if band is None or snapshot.outcome is not JobOutcome.COMPLETE:
            return
        # This runs six seconds after completion, so the window may have been
        # closed and its C++ side destroyed while the timer was pending. Touching
        # a freed widget raises inside the Qt event loop, which Qt cannot route
        # anywhere useful.
        if not _is_alive(band):
            return
        band.collapse()
        window.refresh_layout()

    @Slot()
    def _resume_index(self) -> None:
        try:
            self.service.resume_index()
        except Exception:
            logger.exception("Could not resume indexing")

    @Slot()
    def _retry_index(self) -> None:
        try:
            self.service.retry_index()
        except Exception:
            logger.exception("Could not retry indexing")

    @Slot()
    def _open_log(self) -> None:
        import os

        from haydar.config import get_log_path

        try:
            os.startfile(str(get_log_path()))
        except OSError:
            logger.exception("Could not open the log file")
            if self.search_window:
                self.search_window._settings_window.health_label.setText(
                    "Could not open the log. Check your default app for .log files."
                )

    def _maybe_start_watcher(self) -> None:
        """Start the watcher only once the service says it is safe."""
        try:
            self.service.start_watcher_if_eligible()
        except Exception:
            logger.exception("Could not start the file watcher")

    def _live_band(self):
        """Return the status band only while it is safe to touch.

        OCR provisioning runs on a worker thread and can report progress long
        after the user closed the window, so every band access from those
        callbacks goes through here.
        """
        window = self.search_window
        if window is None:
            return None
        band = getattr(window, "index_band", None)
        return band if band is not None and _is_alive(band) else None

    # -- OCR ---------------------------------------------------------------

    @Slot()
    def install_ocr(self) -> None:
        """Provision OCR in one click, then backfill deferred images."""
        if self._ocr_thread is not None and self._ocr_thread.isRunning():
            return
        band = self._live_band()
        if band is not None:
            band.show_message("Installing image text recognition…")

        thread = QThread(self)
        worker = _OcrInstallWorker()
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.progress.connect(self._on_ocr_progress)
        worker.finished.connect(self._on_ocr_installed)
        worker.failed.connect(self._on_ocr_failed)
        worker.finished.connect(thread.quit)
        worker.failed.connect(thread.quit)
        thread.finished.connect(self._on_ocr_thread_finished)
        self._ocr_thread = thread
        self._ocr_worker = worker
        thread.start()

    @Slot(str)
    def _on_ocr_progress(self, message: str) -> None:
        band = self._live_band()
        if band is not None:
            band.show_message(message)

    @Slot(object)
    def _on_ocr_installed(self, result) -> None:
        if self._quitting:
            return
        version = getattr(result, "version_token", "") or ""
        try:
            # Image-only: non-image cache and vector records are untouched, and
            # a completed initial crawl is not regressed.
            self.service.jobs.start_ocr_backfill(version)
        except Exception:
            logger.exception("Could not start the OCR backfill")

    @Slot(str)
    def _on_ocr_failed(self, message: str) -> None:
        band = self._live_band()
        if band is not None:
            band.show_message(f"OCR installation failed. {message[:160]}")

    @Slot()
    def _on_ocr_thread_finished(self) -> None:
        if self._ocr_worker is not None:
            self._ocr_worker.deleteLater()
        self._ocr_worker = None
        self._ocr_thread = None

    # -- shutdown ----------------------------------------------------------

    def _handle_sigint(self, _signum, _frame) -> None:
        self._got_sigint = True
        self.request_quit()

    @Slot()
    def _clear_and_quit(self):
        if not self._repairing and not self._quitting:
            self._clear_on_exit = True
            self.request_quit()

    @Slot()
    def request_quit(self):
        if self._quitting:
            return
        self._quitting = True
        self.service.cancel_repair()
        self.service.pause_index()
        if self._ocr_worker:
            self._ocr_worker.cancel()
        if self.setup_window:
            self.setup_window.stop_workers()
        if self.search_window:
            self.search_window.stop_workers()
        self._stopped = self._settings_queue.submit(self.service.shutdown)
        self._poll_shutdown()

    def _poll_shutdown(self):
        from PySide6.QtCore import QThreadPool

        from haydar.ui.settings import SettingsWindow

        waiting = any(thread and thread.isRunning() for thread in (
            self._warmup_thread, self._ocr_thread
        ))
        for window in (self.setup_window, self.search_window, getattr(self, "_retired_setup", None)):
            if window and _is_alive(window) and window.stop_workers() is False:
                waiting = True
        if (waiting or SettingsWindow._active_ocr_jobs or QThreadPool.globalInstance().activeThreadCount() or not self._stopped.done()
                or self.service.jobs.is_running):
            QTimer.singleShot(60, self, self._poll_shutdown)
            return
        if self._stopped.exception() is not None:
            logger.warning("Still waiting for watcher shutdown: %s", self._stopped.exception())
            self._stopped = self._settings_queue.submit(self.service.shutdown)
            QTimer.singleShot(250, self, self._poll_shutdown)
            return
        if self._clear_on_exit:
            from PySide6.QtWidgets import QMessageBox

            from haydar.search.maintenance import clear_index

            try:
                shared = self.service.get_shared_store()
                local = getattr(self.search_window.search_engine, "_store", None)
                if local and local is not shared:
                    local.close()
                if shared:
                    shared.close()
                clear_index(self.config)
            except Exception:
                logger.exception("Could not clear the index")
                QMessageBox.warning(self.search_window, "Haydar", "Could not clear all index files. "
                                    "Check profile permissions and retry after restarting.")
        self.app.quit()

    @Slot()
    def shutdown(self) -> None:
        """Cooperatively stop work, then release stores and the one event loop."""
        if (
            self.setup_window is not None
            and self.setup_window.setup_thread is not None
            and self.setup_window.setup_thread.isRunning()
        ):
            if self.setup_window.worker is not None:
                self.setup_window.worker.cancel()
            self.setup_window.setup_thread.quit()
            self.setup_window.setup_thread.wait(3000)

        if self._warmup_thread is not None and self._warmup_thread.isRunning():
            self._warmup_thread.quit()
            self._warmup_thread.wait(3000)

        if self._ocr_worker is not None:
            self._ocr_worker.cancel()
        if self._ocr_thread is not None and self._ocr_thread.isRunning():
            self._ocr_thread.quit()
            self._ocr_thread.wait(3000)

        if self.search_window is not None and _is_alive(self.search_window):
            stop = getattr(self.search_window, "stop_workers", None)
            if stop:
                stop()
        if self._onboarding_subscription is not None:
            self._onboarding_subscription.cancel()
            self._onboarding_subscription = None
        if self._subscription is not None:
            self._subscription.cancel()
            self._subscription = None

        self._quitting = True
        self.service.cancel_repair()
        self._settings_queue.shutdown(wait=False, cancel_futures=True)
        try:
            # On timeout this leaves `running` persisted on purpose: next launch
            # recovers it to `paused` and resumes safely.
            self.service.shutdown()
        except Exception:
            logger.exception("Error during application shutdown")

        if (
            self.search_window is not None
            and self.search_window._hotkey_listener is not None
        ):
            self.search_window._hotkey_listener.stop()

        if self._tray_icon is not None and _is_alive(self._tray_icon):
            self._tray_icon.hide()
            self._tray_icon.deleteLater()
            self._tray_icon = None
        if self._tray_menu is not None and _is_alive(self._tray_menu):
            self._tray_menu.deleteLater()
            self._tray_menu = None

        if self._instance_guard is not None:
            self._instance_guard.release()
            self._instance_guard = None

    @property
    def interrupted(self) -> bool:
        return self._got_sigint

    # -- packaged startup probe --------------------------------------------

    def startup_report(self):
        """Describe what this controller reached, for the packaged-startup probe.

        Read from the controller's own windows rather than from a flag set at
        launch, so the report reflects what was actually constructed.
        """
        from haydar.startup_probe import build_report

        if self.search_window is not None:
            view = "search"
        elif self.setup_window is not None:
            view = "onboarding"
        else:
            view = "none"

        phase = ""
        detail = ""
        window = self.setup_window
        if window is not None and _is_alive(window):
            progress = window.last_progress
            if progress is not None:
                phase = getattr(progress.phase, "value", str(progress.phase))
                detail = progress.message
            if window.failure_message:
                detail = window.failure_message
        return build_report(
            view=view,
            setup_started=bool(phase),
            setup_phase=phase,
            setup_detail=detail,
        )


def _run_startup_probe(app: QApplication, controller: GuiApplicationController) -> None:
    """Report what the packaged GUI reached, then end the one event loop.

    The probe drives the run rather than sleeping through it: it waits for the
    setup worker to report its first phase, cancels it, waits for the worker
    thread to actually finish, and only then writes the report and quits.

    Both halves matter. Waiting for a phase is what makes "onboarding reached
    setup" an observation instead of a guess. Cancelling immediately afterwards
    stops the pipeline at its next checkpoint, which is well before the phase
    that downloads the embedding model — a probe must not need the network, and
    quitting while that download held a worker thread is what made an early
    version of this probe tear the process down with a fast-fail exit code.
    """
    runner = _StartupProbeRunner(app, controller)
    runner.start()
    # Parented to the app so it outlives this function without a module global.
    runner.setParent(app)


class _StartupProbeRunner(QObject):
    """Poll the controller until startup can be reported, then quit the app."""

    def __init__(self, app: QApplication, controller: GuiApplicationController) -> None:
        super().__init__()
        self._app = app
        self._controller = controller
        self._elapsed_ms = 0
        self._cancel_requested = False
        self._timer = QTimer(self)
        self._timer.setInterval(STARTUP_PROBE_POLL_MS)
        self._timer.timeout.connect(self._poll)

    def start(self) -> None:
        self._timer.start()

    def _setup_window(self):
        window = self._controller.setup_window
        return window if window is not None and _is_alive(window) else None

    @Slot()
    def _poll(self) -> None:
        self._elapsed_ms += STARTUP_PROBE_POLL_MS
        timed_out = self._elapsed_ms >= STARTUP_PROBE_DEADLINE_MS

        # A migrated ready profile never shows onboarding; there is no setup
        # worker to wind down, so the observation is complete immediately.
        if self._controller.search_window is not None:
            self._finish([])
            return

        window = self._setup_window()
        if window is None:
            if timed_out:
                self._finish(["no top-level window appeared before the deadline"])
            return

        if not self._cancel_requested:
            reached = window.last_progress is not None or bool(window.failure_message)
            if not reached:
                if timed_out:
                    self._finish(["setup never reported a phase before the deadline"])
                return
            if window.worker is not None:
                window.worker.cancel()
            if window.setup_thread is not None:
                window.setup_thread.quit()
            self._cancel_requested = True
            return

        if window.setup_thread is None or window.setup_thread.isFinished():
            self._finish([])
        elif timed_out:
            self._finish(["the setup worker did not stop before the deadline"])

    def _finish(self, errors: list[str]) -> None:
        from haydar.startup_probe import StartupReport, write_report

        self._timer.stop()
        try:
            report = self._controller.startup_report()
            report.errors.extend(errors)
        except Exception as exc:
            logger.exception("Startup probe could not build its report")
            report = StartupReport(errors=[*errors, f"{type(exc).__name__}: {exc}"])
        write_report(report)
        self._app.quit()


def _build_service(config: HaydarConfig) -> ApplicationService:
    """Construct the application service with its real collaborators.

    The watcher factory lives in the service layer, so this module needs no
    dependency on the indexer package beyond the value types re-exported
    through ``search``.
    """
    return ApplicationService(config, watcher_factory=default_watcher_factory)


def run_gui_application(config: HaydarConfig) -> None:
    """Create one Qt application and run onboarding/search within it."""
    from haydar.config import HAYDAR_DIR
    from haydar.startup_probe import is_probing

    _configure_qt_dpi_policy()
    # Reusing an existing instance supports tests and embedded callers;
    # production always constructs exactly one.
    app = QApplication.instance() or QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    from haydar.ui.theme import apply_system_contrast

    apply_system_contrast(app)
    app.setFont(QFont("Inter", 10))

    from contextlib import ExitStack

    from haydar.ownership import ProfileBusy, profile_writer

    guard = None if is_probing() else SingleInstanceGuard(server_name_for_dir(HAYDAR_DIR), parent=app)
    with ExitStack() as stack:
        try:
            stack.enter_context(profile_writer("Haydar desktop"))
        except ProfileBusy:
            # A simultaneous launch can win the file lock just before listen().
            import time

            if guard is not None:
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    if guard.try_notify_existing(confirm=True):
                        return
                    time.sleep(0.05)
            raise

        if guard is not None:
            if not guard.acquire():
                return
            stack.callback(guard.release)
        from haydar.config import CURRENT_SCHEMA_VERSION, ConfigFormatError

        config = HaydarConfig.load()
        if config.schema_version > CURRENT_SCHEMA_VERSION:
            raise ConfigFormatError("Incompatible index schema. Check the installed Haydar version.")
        controller = GuiApplicationController(app, config, instance_guard=guard)
        if is_probing():
            _run_startup_probe(app, controller)
        else:
            from haydar.search.generations import problem

            controller.service.recovery_reason = problem(config)
        controller.start()
        app.exec()
        if controller.interrupted:
            raise KeyboardInterrupt
