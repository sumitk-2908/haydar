"""First-run folder selection, setup progress and resumable indexing."""

from __future__ import annotations

import contextlib
import html
import logging
import os
import threading
import time
from pathlib import Path

from PySide6.QtCore import (
    QObject,
    QPoint,
    QPropertyAnimation,
    Qt,
    QThread,
    QTimer,
    QVariantAnimation,
    Signal,
    Slot,
)
from PySide6.QtGui import QColor, QIcon
from PySide6.QtWidgets import (
    QCheckBox,
    QFileDialog,
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from haydar.config import (
    HAYDAR_DIR,
    HaydarConfig,
    get_documents_folder,
    get_log_path,
    get_optional_default_folders,
    validate_folder,
)
from haydar.lifecycle import IndexLifecycle
from haydar.setup import (
    FolderScanResult,
    SetupCancelled,
    SetupCoordinator,
    SetupPhase,
    SetupProgress,
    format_eta,
    scan_folder,
)
from haydar.ui.components import ConfirmModal, MonoCheckBox
from haydar.ui.icons import icon_pixmap, rotated_icon_pixmap
from haydar.ui.motion import (
    DRAWER_MS,
    animate_window_fade_in,
    cascade_curve,
    prefers_reduced_motion,
)
from haydar.ui.spinner import HaydarSpinner, ShimmerProgressBar
from haydar.ui.theme import ThemeColors, ThemeMetrics

logger = logging.getLogger(__name__)

# Checklist step indices displayed inside the setup rail.
STEP_PREP = 0
STEP_MODEL = 1
STEP_INDEX = 2
STEP_WARMUP = 3

_STEP_TITLES = [
    "Prepare workspace",
    "Download AI model",
    "Scan & index folders",
    "Warm up search engine",
]


class SetupWorker(QObject):
    """Run first-run provisioning away from the Qt GUI thread."""

    progress = Signal(object)
    ready = Signal(object)
    paused = Signal(str)
    failed = Signal(str)
    finished = Signal()

    def __init__(
        self,
        config: HaydarConfig,
        *,
        coordinator_factory=None,
    ) -> None:
        super().__init__()
        self.config = config
        self.cancel_event = threading.Event()
        self._coordinator_factory = coordinator_factory or SetupCoordinator
        self.last_store = None

    @Slot()
    def run(self) -> None:
        try:
            coordinator = self._coordinator_factory(self.config)
            result = coordinator.prepare_search(
                progress_callback=self.progress.emit,
                cancel_event=self.cancel_event,
            )
            self.last_store = getattr(coordinator, "last_store", None)
            self.ready.emit(result)
        except SetupCancelled:
            self.paused.emit("Download paused. Click Resume Setup to continue.")
        except Exception as exc:
            logger.exception("First-run setup failed")
            self.failed.emit(str(exc))
        finally:
            self.finished.emit()

    def cancel(self) -> None:
        self.cancel_event.set()


class _FolderScanWorker(QObject):
    """Estimate a folder's indexable size off the GUI thread."""

    scanned = Signal(str, object)
    failed = Signal(str, str)
    finished = Signal()

    def __init__(self, folders: list[Path], config: HaydarConfig) -> None:
        super().__init__()
        self._folders = folders
        self._config = config
        self.cancel_event = threading.Event()

    @Slot()
    def run(self) -> None:
        try:
            for folder in self._folders:
                if self.cancel_event.is_set():
                    break
                try:
                    result = scan_folder(
                        folder,
                        self._config,
                        cancel_event=self.cancel_event,
                    )
                    self.scanned.emit(str(folder), result)
                except SetupCancelled:
                    break
                except Exception as exc:
                    self.failed.emit(str(folder), str(exc))
        finally:
            self.finished.emit()

    def cancel(self) -> None:
        self.cancel_event.set()


_format_eta = format_eta


def _format_scan_badge(result: FolderScanResult) -> str:
    count = f"{result.supported_files:,}"
    if result.is_network_root:
        return f"{count}+ (network)"
    if result.is_drive_root:
        return f"{count}+ (drive)"
    if result.incomplete or result.soft_timed_out:
        return f"{count}+ (large)"
    if result.needs_confirmation:
        return f"{count} (large)"
    unit = "file" if result.supported_files == 1 else "files"
    return f"{count} {unit}"


class SetupWindow(QWidget):
    """Frameless Split Rail setup card covering prerequisites, folders, indexing, and warm-up."""

    ready = Signal(object)
    cancelled = Signal()
    repair_requested = Signal()
    retry_requested = Signal(str)
    pause_requested = Signal()
    pause_exit_requested = Signal()
    resume_requested = Signal()
    folders_changed = Signal(list)

    def __init__(
        self,
        config: HaydarConfig,
        *,
        auto_start: bool = True,
        coordinator_factory=None,
    ) -> None:
        super().__init__()
        self.config = config
        self._coordinator_factory = coordinator_factory
        self._drag_origin: QPoint | None = None
        self._reviewing = False
        self._failed_stage = "setup"
        self._mode = "setup"
        self._pause_target = "indexing"
        self._pause_requested_during_setup = False
        self._exit_requested_during_setup = False
        self._eta_samples: list[tuple[float, int]] = []
        self._last_committed_count = -1
        self._step_states = ["pending", "pending", "pending", "pending"]
        self._folder_checkboxes: dict[str, QCheckBox] = {}
        self._folder_badges: dict[str, QLabel] = {}
        self._folder_rows: dict[str, QWidget] = {}
        self._scan_threads: list[tuple[QThread, _FolderScanWorker]] = []
        self._verified_store = None
        self._entrance_anim = None
        self._drawer_anim: QPropertyAnimation | None = None
        self._chev_anim: QVariantAnimation | None = None
        self._drawer_angle = 0.0

        self.last_progress: SetupProgress | None = None
        self.failure_message: str = ""

        self.setWindowTitle("Haydar setup")
        self.setFixedWidth(min(720, self.screen().availableGeometry().width()))
        self.setWindowFlags(
            Qt.Window | Qt.FramelessWindowHint | Qt.WindowContextHelpButtonHint
        )
        self.setWindowFlag(Qt.WindowContextHelpButtonHint, False)
        self.setAttribute(Qt.WA_TranslucentBackground, True)

        self._build_ui()
        self._apply_styles()

        self.setup_thread: QThread | None = None
        self.worker: SetupWorker | None = None
        if auto_start:
            self._start_setup_worker()

    # -- UI construction ---------------------------------------------------

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 16, 16, 16)

        self.card = QFrame()
        self.card.setObjectName("setupCard")
        shadow = QGraphicsDropShadowEffect(self.card)
        shadow.setBlurRadius(28)
        shadow.setColor(QColor(31, 27, 22, 34))
        shadow.setOffset(0, 8)
        self.card.setGraphicsEffect(shadow)
        self._viewport = QScrollArea()
        self._viewport.setFrameShape(QFrame.NoFrame)
        self._viewport.setWidgetResizable(True)
        self._viewport.setStyleSheet("QScrollArea {background:transparent;}")
        self._viewport.setWidget(self.card)
        outer.addWidget(self._viewport)

        split = QHBoxLayout(self.card)
        split.setContentsMargins(0, 0, 0, 0)
        split.setSpacing(0)

        # ---- Left Context Rail (#efe9df) ----
        self.left_rail = QFrame()
        self.left_rail.setObjectName("splitRail")
        self.left_rail.setFixedWidth(ThemeMetrics.ONBOARDING_RAIL_WIDTH)
        rail_layout = QVBoxLayout(self.left_rail)
        rail_layout.setContentsMargins(20, 24, 20, 20)
        rail_layout.setSpacing(16)

        brand_row = QHBoxLayout()
        brand_row.setSpacing(8)
        brand_mark = QLabel()
        brand_mark.setPixmap(icon_pixmap("brand", ThemeColors.TEXT_PRIMARY, size=22))
        brand_mark.setFixedSize(24, 24)
        brand_name = QLabel("Haydar")
        brand_name.setObjectName("brandName")
        brand_row.addWidget(brand_mark)
        brand_row.addWidget(brand_name)
        brand_row.addStretch(1)
        rail_layout.addLayout(brand_row)

        rail_desc = QLabel("Private keyword and semantic search across your local folders")
        rail_desc.setWordWrap(True)
        rail_desc.setObjectName("railDesc")
        rail_layout.addWidget(rail_desc)

        # Vertical Timeline checklist inside the left rail.
        self._step_icons: list[QLabel] = []
        self._step_labels: list[QLabel] = []
        self._step_metas: list[QLabel] = []
        timeline = QVBoxLayout()
        timeline.setSpacing(10)
        for text in _STEP_TITLES:
            row = QHBoxLayout()
            row.setSpacing(8)
            ico = QLabel()
            ico.setFixedSize(18, 18)
            ico.setAlignment(Qt.AlignCenter)
            ico.setPixmap(icon_pixmap("pending", ThemeColors.TEXT_MUTED, size=16))
            lbl = QLabel(text)
            lbl.setTextFormat(Qt.PlainText)
            lbl.setWordWrap(True)
            lbl.setObjectName("stepLabel")
            meta = QLabel("")
            meta.setTextFormat(Qt.PlainText)
            meta.setObjectName("stepMeta")
            meta.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            self._step_icons.append(ico)
            self._step_labels.append(lbl)
            self._step_metas.append(meta)
            row.addWidget(ico)
            row.addWidget(lbl, 1)
            row.addWidget(meta)
            timeline.addLayout(row)
        rail_layout.addLayout(timeline)
        rail_layout.addStretch(1)

        rail_foot = QLabel("Offline · Local index")
        rail_foot.setObjectName("railFoot")
        rail_layout.addWidget(rail_foot)
        split.addWidget(self.left_rail)

        # ---- Right Workspace Pane (#fdfbf7) ----
        right = QFrame()
        right.setObjectName("splitMain")
        layout = QVBoxLayout(right)
        layout.setContentsMargins(24, 24, 24, 20)
        layout.setSpacing(16)

        header = QHBoxLayout()
        header.setSpacing(12)
        self.spinner = HaydarSpinner(size=40, parent=right, framed=True)
        header.addWidget(self.spinner)

        head_text = QVBoxLayout()
        head_text.setSpacing(2)
        self.title_label = QLabel("Setting up Haydar")
        self.title_label.setObjectName("setupTitle")
        self.subtitle_label = QLabel("Preparing local search on your\u00a0PC")
        self.subtitle_label.setTextFormat(Qt.PlainText)
        self.subtitle_label.setWordWrap(True)
        self.subtitle_label.setObjectName("setupSubtitle")
        head_text.addWidget(self.title_label)
        head_text.addWidget(self.subtitle_label)
        header.addLayout(head_text, 1)
        layout.addLayout(header)

        # Status & single-hue progress block (error replaces bar cleanly!).
        self.progress_container = QWidget()
        prog_layout = QVBoxLayout(self.progress_container)
        prog_layout.setContentsMargins(0, 0, 0, 0)
        prog_layout.setSpacing(6)

        self.status_label = QLabel("Setting up search…")
        self.status_label.setWordWrap(True)
        self.status_label.setTextFormat(Qt.PlainText)
        self.status_label.setObjectName("setupStatus")
        prog_layout.addWidget(self.status_label)

        self.progress_bar = ShimmerProgressBar(height=4, parent=self.progress_container)
        self.progress_bar.setAccessibleName("Setup progress")
        prog_layout.addWidget(self.progress_bar)
        layout.addWidget(self.progress_container)

        # Error callout (shown ONLY on _on_failed — replaces active bar).
        self.error_callout = QFrame()
        self.error_callout.setObjectName("errorCallout")
        self.error_callout.setVisible(False)
        err_layout = QHBoxLayout(self.error_callout)
        err_layout.setContentsMargins(12, 10, 12, 10)
        err_layout.setSpacing(10)
        err_icon = QLabel()
        err_icon.setPixmap(icon_pixmap("error", ThemeColors.ERROR, size=16))
        err_icon.setFixedSize(16, 16)
        err_icon.setAlignment(Qt.AlignTop)
        self._error_detail_label = QLabel("")
        self._error_detail_label.setWordWrap(True)
        self._error_detail_label.setTextFormat(Qt.PlainText)
        self._error_detail_label.setObjectName("errorDetail")
        err_layout.addWidget(err_icon, alignment=Qt.AlignTop)
        err_layout.addWidget(self._error_detail_label, 1)
        layout.addWidget(self.error_callout)

        # Collapsible Folders to Search drawer (never stretches toggle or clips Add row).
        folder_box = QFrame()
        folder_box.setObjectName("drawerBox")
        folder_box.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
        drawer_layout = QVBoxLayout(folder_box)
        drawer_layout.setContentsMargins(0, 0, 0, 0)
        drawer_layout.setSpacing(0)
        drawer_layout.setAlignment(Qt.AlignTop)
        drawer_layout.setSizeConstraint(QLayout.SetMinimumSize)

        self.folders_toggle_btn = QPushButton("Folders to search")
        self.folders_toggle_btn.setObjectName("drawerToggle")
        self.folders_toggle_btn.setFixedHeight(36)
        self.folders_toggle_btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.folders_toggle_btn.setIcon(QIcon(rotated_icon_pixmap("chevron", ThemeColors.TEXT_MUTED, 0.0, size=14)))
        self.folders_toggle_btn.setCursor(Qt.PointingHandCursor)
        self.folders_toggle_btn.setAccessibleName("Toggle folders to search")
        self.folders_toggle_btn.setAccessibleDescription(
            "Choose which folders Haydar includes in its initial index."
        )
        self.folders_toggle_btn.clicked.connect(self._toggle_folders_panel)
        drawer_layout.addWidget(self.folders_toggle_btn)

        self.folders_panel = QFrame()
        self.folders_panel.setObjectName("foldersPanel")
        self.folders_panel.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        self.folders_panel.setVisible(False)
        panel_outer = QVBoxLayout(self.folders_panel)
        panel_outer.setContentsMargins(12, 10, 12, 10)
        panel_outer.setSpacing(8)
        panel_outer.setSizeConstraint(QLayout.SetMinimumSize)

        # Flat Paper filter input inside drawer.
        self.folder_filter_edit = QLineEdit()
        self.folder_filter_edit.setPlaceholderText("Filter folders")
        self.folder_filter_edit.setObjectName("flatPaperInput")
        self.folder_filter_edit.setAccessibleName("Filter folders")
        self.folder_filter_edit.setAccessibleDescription("Type to filter the list of folders")
        self.folder_filter_edit.setClearButtonEnabled(True)
        self.folder_filter_edit.textChanged.connect(self._filter_folders)
        panel_outer.addWidget(self.folder_filter_edit)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setFrameShape(QScrollArea.NoFrame)
        scroll.setFixedHeight(128)
        scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        scroll_inner = QWidget()
        scroll_inner.setStyleSheet("background: transparent;")
        self._folders_layout = QVBoxLayout(scroll_inner)
        self._folders_layout.setContentsMargins(0, 0, 4, 0)
        self._folders_layout.setSpacing(4)
        self._populate_folder_options()
        self._folders_layout.addStretch(1)
        scroll.setWidget(scroll_inner)
        panel_outer.addWidget(scroll)

        add_row = QHBoxLayout()
        add_row.setSpacing(8)
        self.add_path_edit = QLineEdit()
        self.add_path_edit.setPlaceholderText("Add folder path")
        self.add_path_edit.setObjectName("flatPaperMonoInput")
        self.add_path_edit.setAccessibleName("Folder path to add")
        self.add_path_edit.returnPressed.connect(self._on_add_path_inline)
        add_inline_btn = QPushButton("Add")
        add_inline_btn.setObjectName("secondaryButton")
        add_inline_btn.setCursor(Qt.PointingHandCursor)
        add_inline_btn.setAccessibleName("Add entered folder path")
        add_inline_btn.clicked.connect(self._on_add_path_inline)
        add_browse_btn = QPushButton("Browse")
        add_browse_btn.setObjectName("linkButton")
        add_browse_btn.setMinimumHeight(24)
        add_browse_btn.setAccessibleName("Add folder to search")
        add_browse_btn.setCursor(Qt.PointingHandCursor)
        add_browse_btn.clicked.connect(self._on_add_folder)
        add_row.addWidget(self.add_path_edit, 1)
        add_row.addWidget(add_inline_btn)
        add_row.addWidget(add_browse_btn)
        panel_outer.addLayout(add_row)

        drawer_layout.addWidget(self.folders_panel)
        layout.addWidget(folder_box)

        layout.addStretch(1)

        # Divider + Action Bar (safe Exit left, Pause/Resume/Retry right).
        divider = QFrame()
        divider.setFixedHeight(1)
        divider.setStyleSheet(f"background: {ThemeColors.HAIRLINE_QSS}; border: none;")
        layout.addWidget(divider)

        actions = QHBoxLayout()
        actions.setSpacing(8)

        self.cancel_button = QPushButton("Exit")
        self.cancel_button.setObjectName("ghostButton")
        self.cancel_button.setAccessibleName("Exit setup")
        self.cancel_button.setAccessibleDescription(
            "Exits Haydar setup. Exiting while setup is active may restart the current step."
        )
        self.cancel_button.clicked.connect(self._cancel)
        actions.addWidget(self.cancel_button)

        actions.addStretch(1)

        self.view_log_button = QPushButton("View log")
        self.view_log_button.setObjectName("secondaryButton")
        self.view_log_button.setAccessibleName("View setup log")
        self.view_log_button.clicked.connect(self._open_log)
        self.view_log_button.setVisible(False)
        actions.addWidget(self.view_log_button)

        self.pause_button = QPushButton("Pause")
        self.pause_button.setObjectName("secondaryButton")
        self.pause_button.setAccessibleName("Pause setup")
        self.pause_button.setAccessibleDescription(
            "Pauses safely and keeps your progress so you can resume here."
        )
        self.pause_button.clicked.connect(self._on_pause_clicked)
        actions.addWidget(self.pause_button)

        self.retry_button = QPushButton("Retry")
        self.retry_button.setObjectName("primaryButton")
        self.retry_button.setAccessibleName("Retry setup")
        self.retry_button.clicked.connect(self._on_retry_clicked)
        self.retry_button.setVisible(False)
        actions.addWidget(self.retry_button)
        self.start_button = QPushButton("Start indexing")
        self.start_button.setObjectName("primaryButton")
        self.start_button.setAccessibleName("Start indexing")
        self.start_button.clicked.connect(self._accept_folders)
        self.start_button.hide()
        actions.addWidget(self.start_button)
        self.repair_button = QPushButton("Repair / Rebuild")
        self.repair_button.setObjectName("primaryButton")
        self.repair_button.clicked.connect(self.repair_requested.emit)
        self.repair_button.hide()
        actions.addWidget(self.repair_button)

        self.resume_button = QPushButton("Resume Setup")
        self.resume_button.setObjectName("primaryButton")
        self.resume_button.setAccessibleName("Resume setup")
        self.resume_button.clicked.connect(self._on_resume_clicked)
        self.resume_button.setVisible(False)
        actions.addWidget(self.resume_button)

        layout.addLayout(actions)
        split.addWidget(right, 1)
        self._update_folder_toggle_text()

    def _apply_styles(self) -> None:
        self.setStyleSheet(
            f"""
            QFrame#setupCard {{
                background-color: {ThemeColors.BG_CARD};
                border: 1px solid {ThemeColors.HAIRLINE_STRONG_QSS};
                border-radius: 16px;
            }}
            QFrame#splitRail {{
                background-color: {ThemeColors.BG_DEEP};
                border-right: 1px solid {ThemeColors.HAIRLINE_QSS};
                border-top-left-radius: 16px;
                border-bottom-left-radius: 16px;
            }}
            QFrame#splitMain {{
                background-color: {ThemeColors.BG_CARD};
                border-top-right-radius: 16px;
                border-bottom-right-radius: 16px;
            }}
            QLabel#brandName {{
                color: {ThemeColors.TEXT_PRIMARY};
                font-size: 15px;
                font-weight: 500;
            }}
            QLabel#railDesc {{
                color: {ThemeColors.TEXT_SECONDARY};
                font-size: 12px;
            }}
            QLabel#railFoot {{
                color: {ThemeColors.TEXT_MUTED};
                font-family: {ThemeMetrics.FONT_MONO};
                font-size: 11px;
            }}
            QLabel#setupTitle {{
                color: {ThemeColors.TEXT_PRIMARY};
                font-size: 18px;
                font-weight: 500;
            }}
            QLabel#setupSubtitle {{
                color: {ThemeColors.TEXT_SECONDARY};
                font-size: 12.5px;
            }}
            QLabel#stepLabel {{
                color: {ThemeColors.TEXT_MUTED};
                font-size: 12px;
            }}
            QLabel#stepMeta {{
                color: {ThemeColors.TEXT_MUTED};
                font-family: {ThemeMetrics.FONT_MONO};
                font-size: 10.5px;
            }}
            QLabel#setupStatus {{
                color: {ThemeColors.TEXT_SECONDARY};
                font-size: 12px;
            }}
            QFrame#errorCallout {{
                background-color: {ThemeColors.ERROR_SOFT};
                border: 1px solid rgba(196, 43, 49, 72);
                border-radius: 8px;
            }}
            QLabel#errorDetail {{
                color: {ThemeColors.ERROR};
                font-size: 12px;
            }}
            QFrame#drawerBox {{
                background-color: {ThemeColors.BG_PAGE};
                border: 1px solid {ThemeColors.HAIRLINE_QSS};
                border-radius: 8px;
            }}
            QFrame#foldersPanel {{
                background-color: {ThemeColors.BG_PAGE};
                border-top: 1px solid {ThemeColors.HAIRLINE_QSS};
                border-bottom-left-radius: 8px;
                border-bottom-right-radius: 8px;
            }}
            QPushButton#drawerToggle {{
                background: transparent;
                border: none;
                text-align: left;
                padding: 0px 12px;
                min-height: 36px;
                max-height: 36px;
                font-size: 12.5px;
                font-weight: 500;
                color: {ThemeColors.TEXT_PRIMARY};
            }}
            QPushButton#drawerToggle:hover {{
                background-color: {ThemeColors.BG_HOVER};
            }}
            QLineEdit#flatPaperInput, QLineEdit#flatPaperMonoInput {{
                background-color: {ThemeColors.BG_INPUT};
                border: 1px solid {ThemeColors.HAIRLINE_STRONG_QSS};
                border-radius: 8px;
                padding: 6px 10px;
                font-size: 12px;
                color: {ThemeColors.TEXT_PRIMARY};
            }}
            QLineEdit#flatPaperMonoInput {{
                font-family: {ThemeMetrics.FONT_MONO};
                font-size: 11.5px;
            }}
            QLineEdit#flatPaperInput:focus, QLineEdit#flatPaperMonoInput:focus {{
                border: 1.5px solid {ThemeColors.ACCENT};
            }}
            QCheckBox {{
                color: {ThemeColors.TEXT_PRIMARY};
                font-size: 12px;
                spacing: 8px;
            }}
            QCheckBox::indicator {{
                width: 15px;
                height: 15px;
                border-radius: 4px;
                border: 1px solid {ThemeColors.HAIRLINE_STRONG_QSS};
                background-color: {ThemeColors.BG_INPUT};
            }}
            QCheckBox::indicator:checked {{
                background-color: {ThemeColors.PRIMARY_FILL};
                border-color: {ThemeColors.PRIMARY_FILL};
            }}
            QPushButton#linkButton {{
                background: transparent;
                border: none;
                color: {ThemeColors.ACCENT_INK};
                font-size: 12px;
                font-weight: 500;
                padding: 2px 0px;
            }}
            QPushButton#linkButton:hover {{
                color: {ThemeColors.TEXT_PRIMARY};
            }}
            QPushButton#primaryButton {{
                background-color: {ThemeColors.PRIMARY_FILL};
                color: {ThemeColors.PRIMARY_INK};
                border: 1px solid {ThemeColors.PRIMARY_FILL};
                border-radius: 8px;
                padding: 7px 16px;
                font-size: 12.5px;
                font-weight: 500;
            }}
            QPushButton#primaryButton:hover {{
                background-color: {ThemeColors.PRIMARY_FILL_HOVER};
            }}
            QPushButton#secondaryButton {{
                background-color: {ThemeColors.BG_CARD};
                color: {ThemeColors.TEXT_PRIMARY};
                border: 1px solid {ThemeColors.HAIRLINE_STRONG_QSS};
                border-radius: 8px;
                padding: 4px 12px;
                min-height: 28px;
                font-size: 12.5px;
                font-weight: 500;
            }}
            QPushButton#secondaryButton:hover {{
                background-color: {ThemeColors.BG_RAISED};
            }}
            QPushButton#secondaryButton:disabled {{
                color: {ThemeColors.TEXT_MUTED};
            }}
            QPushButton#ghostButton {{
                background: transparent;
                color: {ThemeColors.TEXT_SECONDARY};
                border: 1px solid transparent;
                border-radius: 8px;
                padding: 7px 10px;
                font-size: 12.5px;
                font-weight: 500;
            }}
            QPushButton#ghostButton:hover {{
                background-color: {ThemeColors.BG_HOVER};
                color: {ThemeColors.TEXT_PRIMARY};
            }}
            """
        )

    def adjustSize(self):  # noqa: N802
        area = self.screen().availableGeometry()
        self.left_rail.setVisible(area.width() >= 720)
        self.setFixedWidth(min(720, area.width()))
        width = self.width() - 32
        height = max(self.card.heightForWidth(width), self.card.sizeHint().height()) + 32
        self.resize(self.width(), min(area.height(), height))

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self.adjustSize()
        self._entrance_anim = animate_window_fade_in(self, 1.0)

    # -- folder review -----------------------------------------------------

    def _populate_folder_options(self) -> None:
        configured = {os.path.normcase(os.path.abspath(p)) for p in self.config.folders}
        entries: list[tuple[str, Path, bool]] = []

        docs = get_documents_folder()
        if docs is not None:
            norm = os.path.normcase(os.path.abspath(str(docs)))
            checked = norm in configured or (not configured and not self.config.folders_configured)
            entries.append(("Documents", docs, checked))

        for label, path in get_optional_default_folders():
            norm = os.path.normcase(os.path.abspath(str(path)))
            entries.append((label, path, norm in configured))

        known = {os.path.normcase(os.path.abspath(str(p))) for _, p, _ in entries}
        for folder in self.config.folders:
            norm = os.path.normcase(os.path.abspath(folder))
            if norm not in known:
                entries.append((Path(folder).name or folder, Path(folder), True))
                known.add(norm)

        for label, path, checked in entries:
            self._add_folder_row(label, path, checked)

    def _add_folder_row(self, label: str, path: Path, checked: bool) -> None:
        path_str = str(path)
        norm = os.path.normcase(os.path.abspath(path_str))
        if norm in self._folder_checkboxes:
            self._folder_checkboxes[norm].setChecked(checked)
            return

        row_widget = QWidget()
        row_widget.setMinimumHeight(40)
        row = QHBoxLayout(row_widget)
        row.setContentsMargins(2, 4, 2, 4)
        row.setSpacing(8)
        checkbox = MonoCheckBox(label)
        checkbox.setChecked(checked)
        checkbox.setToolTip(html.escape(path_str))
        checkbox.setAccessibleName(f"Include {label} folder")
        checkbox.setAccessibleDescription(path_str)
        checkbox.setProperty("folderPath", path_str)
        checkbox.toggled.connect(self._on_folder_toggled)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(0)
        path_lbl = QLabel(path_str)
        path_lbl.setTextFormat(Qt.PlainText)
        path_lbl.setStyleSheet(
            f"color: {ThemeColors.TEXT_MUTED}; font-family: {ThemeMetrics.FONT_MONO}; font-size: 10.5px; padding-left: 23px;"
        )
        text_col.addWidget(checkbox)
        text_col.addWidget(path_lbl)

        badge = QLabel("")
        badge.setTextFormat(Qt.PlainText)
        badge.setStyleSheet(
            f"color: {ThemeColors.TEXT_MUTED}; font-family: {ThemeMetrics.FONT_MONO}; font-size: 11px;"
        )

        row.addLayout(text_col, 1)
        row.addWidget(badge, alignment=Qt.AlignVCenter)
        insert_idx = max(0, self._folders_layout.count() - 1) if self._folder_checkboxes else 0
        self._folders_layout.insertWidget(insert_idx, row_widget)
        self._folder_checkboxes[norm] = checkbox
        self._folder_badges[norm] = badge
        self._folder_rows[norm] = row_widget

    def _filter_folders(self, query: str) -> None:
        q = (query or "").strip().lower()
        for norm, cb in self._folder_checkboxes.items():
            row_w = self._folder_rows.get(norm)
            if row_w is None:
                continue
            full_path = str(cb.property("folderPath")).lower()
            visible = not q or q in cb.text().lower() or q in full_path
            row_w.setVisible(visible)

    def _on_folder_toggled(self, _checked: bool) -> None:
        self._update_folder_toggle_text()
        self._persist_folder_selection()

    def _update_folder_toggle_text(self) -> None:
        count = len(self.selected_folders())
        action = "Hide" if not self.folders_panel.isHidden() else "Edit"
        self.folders_toggle_btn.setText(f"Folders to search  ·  {count} selected  ({action})")
        angle = 90.0 if not self.folders_panel.isHidden() else 0.0
        self._drawer_angle = angle
        self.folders_toggle_btn.setIcon(
            QIcon(rotated_icon_pixmap("chevron", ThemeColors.TEXT_MUTED, angle, size=14))
        )

    def _animate_chevron(self, expanding: bool) -> None:
        target = 90.0 if expanding else 0.0
        if prefers_reduced_motion():
            self._drawer_angle = target
            self.folders_toggle_btn.setIcon(
                QIcon(rotated_icon_pixmap("chevron", ThemeColors.TEXT_MUTED, target, size=14))
            )
            return
        if self._chev_anim is not None:
            self._chev_anim.stop()
        anim = QVariantAnimation(self)
        anim.setDuration(DRAWER_MS)
        anim.setStartValue(self._drawer_angle)
        anim.setEndValue(target)
        anim.setEasingCurve(cascade_curve())
        anim.valueChanged.connect(
            lambda val: self.folders_toggle_btn.setIcon(
                QIcon(rotated_icon_pixmap("chevron", ThemeColors.TEXT_MUTED, float(val), size=14))
            )
        )
        anim.start()
        self._chev_anim = anim

    @Slot()
    def _on_add_path_inline(self) -> None:
        raw = self.add_path_edit.text().strip()
        if not raw:
            return
        folder = Path(raw)
        if not folder.is_dir():
            return
        self._add_folder_row(folder.name or raw, folder, True)
        self.add_path_edit.clear()
        self._update_folder_toggle_text()
        self._persist_folder_selection()
        self._start_folder_scans(only=[folder])
        self.adjustSize()

    def selected_folders(self) -> list[str]:
        return [
            str(cb.property("folderPath"))
            for cb in self._folder_checkboxes.values()
            if cb.isChecked()
        ]

    @Slot()
    def _toggle_folders_panel(self) -> None:
        expanding = self.folders_panel.isHidden()
        self._animate_chevron(expanding)
        if prefers_reduced_motion():
            self.folders_panel.setFixedHeight(235 if expanding else 0)
            self.folders_panel.setVisible(expanding)
            self._update_folder_toggle_text()
            if expanding:
                self._start_folder_scans()
            if self.layout() is not None:
                self.layout().activate()
            self.adjustSize()
            return

        if self._drawer_anim is not None:
            self._drawer_anim.stop()

        if expanding:
            target_h = 235
            self.folders_panel.setMinimumHeight(0)
            self.folders_panel.setMaximumHeight(0)
            self.folders_panel.setVisible(True)
            self._start_folder_scans()
            anim = QPropertyAnimation(self.folders_panel, b"maximumHeight", self)
            anim.setDuration(DRAWER_MS)
            anim.setStartValue(0)
            anim.setEndValue(target_h)
            anim.setEasingCurve(cascade_curve())

            def _tick_expand(_v):
                self.folders_panel.parentWidget().updateGeometry()
                self.adjustSize()

            anim.valueChanged.connect(_tick_expand)

            def _finish_expand():
                self.folders_panel.setFixedHeight(target_h)
                self.folders_panel.parentWidget().updateGeometry()
                self.adjustSize()

            anim.finished.connect(_finish_expand)
            anim.start()
            self._drawer_anim = anim
        else:
            start_h = self.folders_panel.height()
            self.folders_panel.setMinimumHeight(0)
            anim = QPropertyAnimation(self.folders_panel, b"maximumHeight", self)
            anim.setDuration(DRAWER_MS)
            anim.setStartValue(start_h)
            anim.setEndValue(0)
            anim.setEasingCurve(cascade_curve())
            anim.valueChanged.connect(lambda _v: self.adjustSize())

            def _finish_collapse():
                self.folders_panel.setVisible(False)
                self.folders_panel.setFixedHeight(0)
                self._update_folder_toggle_text()
                self.adjustSize()

            anim.finished.connect(_finish_collapse)
            anim.start()
            self._drawer_anim = anim

        self._update_folder_toggle_text()

    def _start_folder_scans(self, only: list[Path] | None = None) -> None:
        targets = only
        if targets is None:
            targets = [
                Path(str(cb.property("folderPath")))
                for norm, cb in self._folder_checkboxes.items()
                if not self._folder_badges[norm].text()
            ]
        targets = [p for p in targets if p.is_dir()]
        if not targets:
            return
        for p in targets:
            norm = os.path.normcase(os.path.abspath(str(p)))
            if norm in self._folder_badges:
                self._folder_badges[norm].setText("Scanning…")

        thread = QThread(self)
        worker = _FolderScanWorker(targets, self.config)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.scanned.connect(self._on_folder_scanned)
        worker.failed.connect(self._on_folder_scan_failed)
        worker.finished.connect(thread.quit)
        thread.finished.connect(worker.deleteLater)
        self._scan_threads.append((thread, worker))
        thread.start()

    @Slot(str, object)
    def _on_folder_scanned(self, path_str: str, result: FolderScanResult) -> None:
        norm = os.path.normcase(os.path.abspath(path_str))
        badge = self._folder_badges.get(norm)
        if badge is not None:
            badge.setText(_format_scan_badge(result))
            if result.needs_confirmation:
                badge.setStyleSheet(
                    f"color: {ThemeColors.WARNING}; font-family: {ThemeMetrics.FONT_MONO}; font-size: 11px;"
                )

    @Slot(str, str)
    def _on_folder_scan_failed(self, path_str: str, _error: str) -> None:
        norm = os.path.normcase(os.path.abspath(path_str))
        badge = self._folder_badges.get(norm)
        if badge is not None:
            badge.setText("Unavailable")

    @Slot()
    def _on_add_folder(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "Choose folder to search")
        if not chosen:
            return
        folder = Path(chosen)
        self._add_folder_row(folder.name or chosen, folder, True)
        self._update_folder_toggle_text()
        self._persist_folder_selection()
        self._start_folder_scans(only=[folder])
        self.adjustSize()

    def review_folders(self):
        self._mode = "review"
        self._reviewing = True
        self.spinner.stop()
        self.title_label.setText("Choose folders to search")
        self.subtitle_label.setText("Review your selection before indexing")
        self.status_label.setText(
            f"Haydar downloads a search model (about 80 MB) and stores private data in {HAYDAR_DIR}. "
            "Large or network folders can take longer. Cloud files may download."
        )
        self.progress_bar.hide()
        self.pause_button.hide()
        self.start_button.show()
        self.folders_panel.setEnabled(True)
        self.folders_toggle_btn.setEnabled(True)
        if self.folders_panel.isHidden():
            self._toggle_folders_panel()

    def _accept_folders(self):
        if not self._reviewing:
            return
        try:
            selected = [validate_folder(folder) for folder in self.selected_folders()]
            if not selected:
                raise ValueError("Choose at least one folder. Use Add folder to locate your files.")
            IndexLifecycle(self.config).mark_folders_configured(selected)
        except Exception as exc:
            self.status_label.setText(str(exc))
            return
        self._reviewing = False
        self.start_button.hide()
        self.progress_bar.show()
        self._lock_selection()
        if self.config.search_ready:
            self.ready.emit(self.config)
        else:
            self._start_setup_worker()

    def _lock_selection(self):
        self.folders_panel.setEnabled(False)
        self.folders_toggle_btn.setEnabled(False)

    def show_recovery(self, reason):
        self._lock_selection()
        self._on_failed(reason)
        self.title_label.setText("Repair the search index")
        self.subtitle_label.setText("A new index will be verified before it replaces the current one.")
        self.retry_button.hide()
        self.repair_button.show()

    def _persist_folder_selection(self) -> None:
        if self._reviewing:
            return
        selected = self.selected_folders()
        try:
            IndexLifecycle(self.config).mark_folders_configured(selected)
        except Exception as exc:
            self.status_label.setText(str(exc))
            return
        self.folders_changed.emit(selected)

    # -- step rendering ----------------------------------------------------

    def _set_step(self, index: int, state: str, detail: str = "") -> None:
        self._step_states[index] = state
        colors = {
            "pending": ThemeColors.TEXT_MUTED,
            "active": ThemeColors.ACCENT,
            "done": ThemeColors.POSITIVE,
            "error": ThemeColors.ERROR,
            "paused": ThemeColors.WARNING,
        }
        text_colors = {
            "pending": ThemeColors.TEXT_MUTED,
            "active": ThemeColors.TEXT_PRIMARY,
            "done": ThemeColors.TEXT_PRIMARY,
            "error": ThemeColors.ERROR,
            "paused": ThemeColors.WARNING,
        }
        icon_col = colors.get(state, ThemeColors.TEXT_MUTED)
        self._step_icons[index].setPixmap(icon_pixmap(state, icon_col, size=16))
        weight = "500" if state in ("active", "error") else "400"
        self._step_labels[index].setStyleSheet(
            f"color: {text_colors.get(state, ThemeColors.TEXT_SECONDARY)}; font-size: 12px; font-weight: {weight};"
        )
        self._step_metas[index].setText(detail or ("Done" if state == "done" else ""))
        self._step_metas[index].setStyleSheet(
            f"color: {icon_col}; font-family: {ThemeMetrics.FONT_MONO}; font-size: 10.5px;"
        )

    # -- setup worker ------------------------------------------------------

    def _start_setup_worker(self) -> None:
        self._lock_selection()
        self._mode = "setup"
        self._pause_requested_during_setup = False
        self._exit_requested_during_setup = False
        self.failure_message = ""
        self.title_label.setText("Setting up Haydar")
        self.subtitle_label.setText("Preparing local search on your\u00a0PC")
        self.status_label.setText("Setting up search…")
        self.status_label.setStyleSheet(f"color: {ThemeColors.TEXT_SECONDARY}; font-size: 12px;")
        self.progress_container.setVisible(True)
        self.error_callout.setVisible(False)
        self.spinner.set_state("active")
        self.progress_bar.set_state("active")
        self.progress_bar.set_indeterminate()
        self.retry_button.setVisible(False)
        self.view_log_button.setVisible(False)
        self.resume_button.setVisible(False)
        self.pause_button.setVisible(True)
        self.pause_button.setEnabled(True)
        self.cancel_button.setText("Exit")
        self.cancel_button.setEnabled(True)
        self._set_step(STEP_PREP, "active")

        thread = QThread(self)
        worker = SetupWorker(
            self.config, coordinator_factory=self._coordinator_factory
        )
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.progress.connect(self._on_progress)
        worker.ready.connect(self._on_ready)
        worker.paused.connect(self._on_setup_paused)
        worker.failed.connect(self._on_failed)
        worker.finished.connect(thread.quit)
        thread.finished.connect(self._on_thread_finished)
        self.setup_thread = thread
        self.worker = worker
        thread.start()

    @Slot(object)
    def _on_progress(self, progress: SetupProgress) -> None:
        self.last_progress = progress
        self.status_label.setText(progress.message)
        self.status_label.setStyleSheet(f"color: {ThemeColors.TEXT_SECONDARY}; font-size: 12px;")
        phase = progress.phase
        status = progress.status

        if phase in (SetupPhase.PREPARING_DIRECTORIES, SetupPhase.PREPARING_KEYWORD_SEARCH):
            self._set_step(STEP_PREP, "active")
        elif phase is SetupPhase.PREPARING_MODEL:
            self._set_step(STEP_PREP, "done")
            if status == "completed":
                self._set_step(STEP_MODEL, "done")
                self.progress_bar.set_indeterminate()
            elif progress.total and progress.total > 0 and progress.completed is not None:
                frac = min(1.0, progress.completed / progress.total)
                pct = int(frac * 100)
                self._set_step(STEP_MODEL, "active", f"{pct}%")
                self.progress_bar.set_progress(frac)
            else:
                self._set_step(STEP_MODEL, "active")
        elif phase is SetupPhase.PREPARING_COLLECTION:
            self._set_step(STEP_PREP, "done")
            self._set_step(STEP_MODEL, "done")
            self.progress_bar.set_indeterminate()
        elif phase is SetupPhase.SEARCH_READY:
            self._set_step(STEP_PREP, "done")
            self._set_step(STEP_MODEL, "done")

    @Slot(object)
    def _on_ready(self, config: HaydarConfig) -> None:
        if self._exit_requested_during_setup:
            self.close()
            return
        self._verified_store = self.worker.last_store if self.worker is not None else None
        self._set_step(STEP_PREP, "done")
        self._set_step(STEP_MODEL, "done")
        if self._pause_requested_during_setup:
            self._pause_requested_during_setup = False
            self.show_resumable_pause("Setup is ready. Resume to begin indexing.")
            return
        self.ready.emit(config)

    @property
    def verified_store(self):
        return self._verified_store

    @Slot(str)
    def _on_setup_paused(self, message: str) -> None:
        if self._exit_requested_during_setup:
            self._exit_requested_during_setup = False
            self.close()
            return
        self._pause_requested_during_setup = False
        self.show_resumable_pause(
            message,
            target="setup",
            step_index=STEP_MODEL,
            preserve_progress=True,
        )

    @Slot(str)
    def _on_failed(self, message: str) -> None:
        if self._exit_requested_during_setup:
            self._exit_requested_during_setup = False
            self.close()
            return
        if self._mode != "error":
            self._failed_stage = self._mode
        self._mode = "error"
        self.repair_button.setVisible(self._failed_stage in ("warmup", "indexing"))
        self._pause_requested_during_setup = False
        self.failure_message = message
        self.spinner.set_state("error")
        # Halt progress bar cleanly and show the error callout instead of a stuck 100% bar!
        self.progress_bar.set_state("error")
        self.progress_container.setVisible(False)
        self.error_callout.setVisible(True)
        from PySide6.QtGui import QAccessible, QAccessibleEvent

        self._error_detail_label.setText(message)
        QAccessible.updateAccessibility(QAccessibleEvent(self._error_detail_label, QAccessible.Event.Alert))
        self.status_label.setText(message)
        self.status_label.setStyleSheet(f"color: {ThemeColors.ERROR}; font-size: 12px;")
        self.title_label.setText("Setup ran into an issue")
        self.subtitle_label.setText("Saved progress is kept — retry or view the log")
        self.retry_button.setVisible(True)
        self.view_log_button.setVisible(True)
        self.resume_button.setVisible(False)
        self.pause_button.setVisible(False)
        self.cancel_button.setText("Close")
        self.cancel_button.setEnabled(True)
        for idx, st in enumerate(self._step_states):
            if st == "active":
                self._set_step(idx, "error", "Failed")
                break
        if self.layout() is not None:
            self.layout().activate()
        self.adjustSize()

    # -- Phase 2 hooks: indexing, warm-up, resumable pause -----------------

    def begin_indexing_stage(self, *, resumed: bool = False) -> None:
        self._lock_selection()
        self.repair_button.hide()
        self._mode = "indexing"
        self._pause_target = "indexing"
        self._eta_samples.clear()
        self._last_committed_count = -1
        self.progress_container.setVisible(True)
        self.error_callout.setVisible(False)
        self.spinner.set_state("active")
        self.progress_bar.set_state("active")
        self.retry_button.setVisible(False)
        self.resume_button.setVisible(False)
        self.view_log_button.setVisible(False)
        self.pause_button.setVisible(True)
        self.pause_button.setEnabled(True)
        self.cancel_button.setText("Exit")
        self.cancel_button.setEnabled(True)
        self._set_step(STEP_PREP, "done")
        self._set_step(STEP_MODEL, "done")
        self._set_step(STEP_INDEX, "active")
        self._set_step(STEP_WARMUP, "pending")
        self.title_label.setText("Indexing your files")
        self.subtitle_label.setText(
            "Resuming where you left off" if resumed else "Runs once and keeps search instant"
        )
        self.status_label.setText("Scanning your folders…")
        self.status_label.setStyleSheet(f"color: {ThemeColors.TEXT_SECONDARY}; font-size: 12px;")
        self.progress_bar.set_indeterminate()

    def update_index_snapshot(self, snapshot) -> None:
        done = snapshot.examined + snapshot.skipped_unchanged
        total = snapshot.discovered + snapshot.skipped_unchanged
        if not snapshot.has_stable_total:
            self.progress_bar.set_indeterminate()
            found_text = f"Found {snapshot.discovered:,} file(s) so far…"
            if snapshot.skipped_unchanged:
                found_text += f" ({snapshot.skipped_unchanged:,} already indexed)"
            self._set_step(STEP_INDEX, "active", f"{snapshot.discovered:,}")
            self.status_label.setText(found_text)
            return

        if total <= 0:
            self.progress_bar.set_progress(1.0)
            self._set_step(STEP_INDEX, "done", "0")
            self.status_label.setText("No indexable files found in the selected folders")
            return

        frac = min(1.0, done / total)
        pct = int(frac * 100)
        self.progress_bar.set_progress(frac)

        committed = snapshot.committed_files + snapshot.skipped_unchanged
        if committed > self._last_committed_count and snapshot.committed_files > 0:
            self._last_committed_count = committed
            self._eta_samples.append((time.monotonic(), committed))

        eta_text = ""
        if len(self._eta_samples) >= 2 and done < total:
            t0, c0 = self._eta_samples[0]
            t1, c1 = self._eta_samples[-1]
            dt = t1 - t0
            dc = c1 - c0
            if dt > 0.2 and dc > 0:
                rate = dc / dt
                eta_text = f" · {_format_eta((total - done) / rate)}"

        self._set_step(STEP_INDEX, "active", f"{pct}%")
        self.status_label.setText(f"Indexed {done:,} of {total:,} files ({pct}%){eta_text}")

    def begin_warmup_stage(self) -> None:
        self.repair_button.hide()
        self.retry_button.hide()
        self._mode = "warmup"
        self.progress_container.setVisible(True)
        self.error_callout.setVisible(False)
        self.spinner.set_state("active")
        self.progress_bar.set_state("active")
        self.progress_bar.set_indeterminate()
        self._set_step(STEP_PREP, "done")
        self._set_step(STEP_MODEL, "done")
        self._set_step(STEP_INDEX, "done")
        self._set_step(STEP_WARMUP, "active")
        self.title_label.setText("Almost ready")
        self.subtitle_label.setText("Warming up the search engine")
        self.status_label.setText("Loading search index into memory…")
        self.pause_button.hide()
        self.cancel_button.setEnabled(True)

    def show_resumable_pause(
        self,
        summary: str,
        *,
        target: str = "indexing",
        step_index: int = STEP_INDEX,
        preserve_progress: bool = False,
    ) -> None:
        self._lock_selection()
        self._mode = "paused"
        self._pause_target = target
        self.progress_container.setVisible(True)
        self.error_callout.setVisible(False)
        self.spinner.set_state("paused")
        self.progress_bar.set_state("paused")
        if not preserve_progress:
            self.progress_bar.set_progress(0.0)
        if target == "setup":
            self._set_step(STEP_PREP, "done")
            self._set_step(STEP_MODEL, "paused", "Paused")
            self._set_step(STEP_INDEX, "pending")
            self._set_step(STEP_WARMUP, "pending")
        else:
            self._set_step(STEP_PREP, "done")
            self._set_step(STEP_MODEL, "done")
            self._set_step(step_index, "paused", "Paused")
            self._set_step(STEP_WARMUP, "pending")
        self.title_label.setText("Setup paused")
        self.subtitle_label.setText("Your progress is saved safely on this PC")
        self.status_label.setText(summary)
        self.status_label.setStyleSheet(f"color: {ThemeColors.WARNING}; font-size: 12px;")
        self.resume_button.setVisible(True)
        self.retry_button.setVisible(False)
        self.view_log_button.setVisible(False)
        self.pause_button.setVisible(False)
        self.cancel_button.setText("Close")
        self.cancel_button.setEnabled(True)
        if self.layout() is not None:
            self.layout().activate()
        self.adjustSize()

    # -- actions -----------------------------------------------------------

    @Slot()
    def _on_retry_clicked(self) -> None:
        if self._failed_stage in ("indexing", "warmup"):
            self.retry_requested.emit(self._failed_stage)
            return
        if self.setup_thread is not None and self.setup_thread.isRunning():
            QTimer.singleShot(50, self, self._on_retry_clicked)
            return
        self._start_setup_worker()

    @Slot()
    def _on_resume_clicked(self) -> None:
        self.resume_button.setVisible(False)
        if self._pause_target == "setup":
            if self.setup_thread is not None and self.setup_thread.isRunning():
                QTimer.singleShot(50, self, self._on_resume_clicked)
                return
            self._start_setup_worker()
            return
        self.resume_requested.emit()

    @Slot()
    def _on_pause_clicked(self) -> None:
        if self._mode == "indexing":
            self.pause_button.setEnabled(False)
            self.status_label.setText("Saving progress and pausing…")
            self.pause_requested.emit()
            return
        if self._mode == "setup":
            self._pause_requested_during_setup = True
            self.pause_button.setEnabled(False)
            self.status_label.setText("Pausing download…")
            if self.worker is not None:
                self.worker.cancel()

    def _confirm_exit(self) -> bool:
        """Ask the user to confirm exiting via custom Warm Cobalt ConfirmModal."""
        if self._mode == "indexing":
            body = (
                "Haydar is still indexing your files. "
                "Exiting now may interrupt the current step. Use Pause to keep your place."
            )
        else:
            body = (
                "Haydar is still downloading the AI search model. "
                "Exiting now may interrupt the download. Use Pause to keep your place."
            )
        modal = ConfirmModal(
            "Exit setup now?",
            body,
            destructive_label="Exit anyway",
            keep_label="Keep running",
            severity="warning",
            parent=self,
        )
        modal.exec()
        return modal.confirmed_destructive

    @Slot()
    def _open_log(self) -> None:
        try:
            if os.name == "nt":
                os.startfile(str(get_log_path()))
        except OSError:
            pass

    @Slot()
    def _cancel(self) -> None:
        if self._mode in ("error", "paused", "review", "warmup"):
            self.close()
            return
        if self._mode in ("setup", "indexing") and not self._confirm_exit():
            return
        if self._mode == "indexing":
            self.pause_button.setEnabled(False)
            self.cancel_button.setEnabled(False)
            self.status_label.setText("Saving progress and exiting…")
            self.pause_exit_requested.emit()
            return
        self._exit_requested_during_setup = True
        self.pause_button.setEnabled(False)
        self.cancel_button.setEnabled(False)
        self.status_label.setText("Stopping setup…")
        if self.worker is not None:
            self.worker.cancel()
        else:
            self.close()

    @Slot()
    def _on_thread_finished(self) -> None:
        sender = self.sender()
        if sender is self.setup_thread and self.worker is not None:
            with contextlib.suppress(RuntimeError):
                self.worker.deleteLater()
            self.worker = None

    # -- frameless window drag & teardown ----------------------------------

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            self._drag_origin = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._drag_origin is not None and event.buttons() & Qt.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_origin)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        self._drag_origin = None
        super().mouseReleaseEvent(event)

    def stop_workers(self):
        self.spinner.stop()
        threads = []
        for thread, worker in self._scan_threads:
            if thread.isRunning():
                worker.cancel()
                threads.append(thread)
        if self.setup_thread and self.setup_thread.isRunning():
            if self.worker:
                self.worker.cancel()
            threads.append(self.setup_thread)
        for thread in threads:
            thread.quit()
        return not any(thread.isRunning() for thread in threads)

    def closeEvent(self, event) -> None:  # noqa: N802
        self._exit_requested_during_setup = True
        self.stop_workers()
        self.cancelled.emit()
        super().closeEvent(event)
