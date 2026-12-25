import logging
import os
import sys
import threading
import time
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QBrush, QColor, QCursor, QPainter, QPen, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

import haydar
from haydar.config import HaydarConfig, get_log_path
from haydar.search.hybrid import (
    WEAK_MATCH_THRESHOLD,
    HybridSearch,
    SearchEvent,
    SearchResult,
)
from haydar.search.indexing_status import get_index_summary
from haydar.search.staleness import estimate_unindexed_count
from haydar.ui.components import KeycapBadge, StatusDot
from haydar.ui.hotkey import HotkeyListener
from haydar.ui.icons import icon_pixmap, mono_icon
from haydar.ui.index_status import IndexStatusBand
from haydar.ui.motion import MODAL_ENTER_MS, RISE_PX, animate_window_fade_in
from haydar.ui.preview import PreviewPane
from haydar.ui.results import ResultsList
from haydar.ui.spinner import ShimmerProgressBar
from haydar.ui.theme import ThemeColors, ThemeMetrics
from haydar.updater import get_latest_version, get_release_url, is_newer


def _configure_qt_dpi_policy() -> None:
    """Configure Qt 6 fractional scaling before QApplication construction."""
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )


class UpdateCheckWorker(QObject):
    update_available = Signal(str)
    checked = Signal(float)
    finished = Signal()

    def __init__(self, config: HaydarConfig, *, store=None):
        super().__init__()
        self.config = config

    def check(self):
        try:
            if self.config.update_check_interval_hours == 0:
                return
            if not getattr(sys, "frozen", False):
                return
            now = time.time()
            if now < self.config.update_check_snoozed_until:
                return
            elapsed = now - self.config.last_update_check
            if 0 <= elapsed < self.config.update_check_interval_hours * 3600:
                return
            latest = get_latest_version()
            if latest is None:
                return
            if is_newer(latest, haydar.__version__):
                self.update_available.emit(latest)
            self.checked.emit(time.time())
        except Exception:
            logging.getLogger(__name__).exception("Background update check failed")
        finally:
            self.finished.emit()


class _StalenessWorker(QObject):
    result_ready = Signal(int)
    finished = Signal()

    def __init__(self, config: HaydarConfig, *, store=None):
        super().__init__()
        self.config = config

    def run(self) -> None:
        try:
            count = estimate_unindexed_count(self.config.folders, self.config)
            self.result_ready.emit(count)
        except Exception:
            logging.getLogger(__name__).exception("Background staleness check failed")
        finally:
            self.finished.emit()


class SearchWorker(QObject):
    event_ready = Signal(object)

    def __init__(self, search_engine: HybridSearch):
        super().__init__()
        self.search_engine = search_engine
        self.cancel_event = threading.Event()
        self._request_id = 0

    def set_request_id(self, request_id: int) -> None:
        self.cancel_event.set()
        self._request_id = request_id
        self.cancel_event = threading.Event()

    def cancel(self):
        self.cancel_event.set()

    def do_search(self, query: str, mode: str, limit: int, req_id: int):
        cancel = self.cancel_event
        if req_id != self._request_id:
            self.event_ready.emit(SearchEvent(req_id, "cancelled"))
            return
        for event in self.search_engine.events(query, limit, mode, cancel, req_id):
            self.event_ready.emit(event)


class SearchWindow(QWidget):
    """Floating search window with keyboard navigation and file previews."""

    BASE_WIDTH = 700
    MIN_WIDTH = 320
    BASE_EMPTY_HEIGHT = 276
    BASE_RESULTS_HEIGHT = 530
    BASE_ERROR_HEIGHT = 296
    SCREEN_MARGIN = 16
    VERTICAL_OFFSET = 117

    search_requested = Signal(str, str, int, int)
    toggle_requested = Signal()
    catch_up_requested = Signal()
    folders_changed_requested = Signal(list)

    def __init__(self, config: HaydarConfig, *, store=None):
        super().__init__()
        self.config = config
        self._configured_patterns = list(config.excluded_patterns)
        self._configured_folders = list(config.folders)
        self._active_request_id = 0
        self._results_current = False
        self._is_indexing = False
        self._had_results = False
        self._force_cascade_next = True
        self.toggle_requested.connect(self.toggle)
        self._always_on_top = config.always_on_top
        self._hotkey_listener = None
        self._pending_hotkey = None
        self._settings_window = None
        self._whatsnew_banner: QWidget | None = None
        self._staleness_thread: QThread | None = None
        self._staleness_worker: _StalenessWorker | None = None
        self._entrance_anim = None

        flags = Qt.FramelessWindowHint | Qt.Tool
        if self._always_on_top:
            flags |= Qt.WindowStaysOnTopHint
        self.setWindowFlags(flags)
        self.setWindowTitle("Haydar — File Search")
        self.setWindowOpacity(self.config.window_opacity / 100.0)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.resize(self.BASE_WIDTH, self.BASE_EMPTY_HEIGHT)

        default_mode = getattr(config, "default_search_mode", "semantic")
        self.search_mode = default_mode if default_mode in ("semantic", "keyword") else "semantic"
        self.engine_error: str | None = None
        try:
            if store is not None:
                self.search_engine = HybridSearch(self.config, store=store)
            else:
                self.search_engine = HybridSearch(self.config)
        except Exception as exc:
            logging.getLogger(__name__).error("Failed to init search engine: %s", exc)
            hint = getattr(exc, "hint", None)
            self.engine_error = f"{exc}" + (f"\n{hint}" if hint else "")
            self.search_engine = None

        self.search_thread = None
        self.search_worker = None
        if self.search_engine is not None:
            self._start_search_worker()

        self.setup_ui()
        self._start_staleness_check()

        self._update_thread: QThread | None = None
        self._update_worker: UpdateCheckWorker | None = None
        self._start_update_check()

        self.search_timer = QTimer(self)
        self.search_timer.setSingleShot(True)
        debounce_ms = getattr(self.config, "search_debounce_ms", 180)
        self.search_timer.setInterval(max(0, int(debounce_ms)))
        self.search_timer.timeout.connect(self._trigger_search)
        self._scope_timer = QTimer(self)
        self._scope_timer.timeout.connect(self._refresh_scope)
        self._scope_timer.start(500)

        self.drag_pos = None

        from haydar import __version__

        if self.config.last_seen_version == "":
            self.config.last_seen_version = __version__
            try:
                self.config.save()
            except OSError:
                self.config.last_seen_version = ""
                logging.getLogger(__name__).exception(
                    "Could not persist the first-launch version"
                )
        elif self.config.last_seen_version != __version__:
            self._show_whatsnew_banner(__version__)

    def setup_ui(self):
        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(15, 15, 15, 15)

        self.container = QFrame()
        self.container.setStyleSheet("QFrame { background: transparent; border: none; }")

        shadow = QGraphicsDropShadowEffect()
        shadow.setBlurRadius(28)
        shadow.setColor(QColor(*ThemeColors.SHADOW_COLOR))
        shadow.setOffset(0, 8)
        self.container.setGraphicsEffect(shadow)

        container_layout = QVBoxLayout(self.container)
        container_layout.setContentsMargins(0, 0, 0, 0)
        container_layout.setSpacing(0)

        # ---- Slot 0: Update Banner (full-width strip) ----
        self._update_banner = QFrame()
        self._update_banner.setObjectName("updateBanner")
        self._update_banner.setStyleSheet(
            f"QFrame#updateBanner {{ background: {ThemeColors.BG_DEEP}; "
            f"border-bottom: 1px solid {ThemeColors.HAIRLINE_QSS}; "
            "border-top-left-radius: 16px; border-top-right-radius: 16px; }"
        )
        banner_layout = QHBoxLayout(self._update_banner)
        banner_layout.setContentsMargins(16, 8, 12, 8)
        banner_layout.setSpacing(8)

        self._update_label = QLabel()
        self._update_label.setTextFormat(Qt.PlainText)
        self._update_label.setWordWrap(True)
        self._update_label.setStyleSheet(
            f"border: none; background: transparent; color: {ThemeColors.TEXT_SECONDARY}; font-size: 12px;"
        )
        self._update_label.setAccessibleName("Update available status")

        self._download_btn = QPushButton("View update")
        self._download_btn.setCursor(Qt.PointingHandCursor)
        self._download_btn.setStyleSheet(
            f"QPushButton {{ border: 1px solid {ThemeColors.HAIRLINE_STRONG_QSS}; border-radius: 6px; "
            f"padding: 3px 10px; background: {ThemeColors.BG_CARD}; color: {ThemeColors.TEXT_PRIMARY}; font-size: 12px; font-weight: 500; }} "
            f"QPushButton:hover {{ background: {ThemeColors.BG_RAISED}; }}"
        )
        self._download_btn.setAccessibleName("Download update")
        self._download_btn.setAccessibleDescription("Download the latest release from GitHub")

        self._dismiss_btn = QPushButton("×")
        self._dismiss_btn.setCursor(Qt.PointingHandCursor)
        self._dismiss_btn.setFixedSize(24, 24)
        self._dismiss_btn.setStyleSheet(
            f"QPushButton {{ border: none; font-weight: 500; font-size: 15px; color: {ThemeColors.TEXT_MUTED}; background: transparent; border-radius: 4px; }} "
            f"QPushButton:hover {{ background: {ThemeColors.BG_HOVER}; color: {ThemeColors.TEXT_PRIMARY}; }}"
        )
        self._dismiss_btn.setAccessibleName("Dismiss update")
        self._dismiss_btn.setAccessibleDescription("Hide this update notification")

        banner_layout.addWidget(self._update_label, 1)
        banner_layout.addWidget(self._download_btn)
        banner_layout.addWidget(self._dismiss_btn)
        self._update_banner.hide()
        container_layout.addWidget(self._update_banner)

        # ---- Slot 1: Unified 56px Search Bar (kept as QHBoxLayout for test_window/test_hidpi) ----
        search_layout = QHBoxLayout()
        search_layout.setContentsMargins(16, 10, 12, 10)
        search_layout.setSpacing(10)

        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("Search filenames and contents")
        self.search_input.setFixedHeight(36)
        self.search_input.addAction(
            mono_icon("search", ThemeColors.TEXT_MUTED, size=16),
            QLineEdit.LeadingPosition,
        )
        self.search_input.setAccessibleName("Search query")
        self.search_input.setAccessibleDescription("Search by filename or file contents")
        self.search_input.setStyleSheet(f"""
            QLineEdit {{
                background-color: {ThemeColors.BG_INPUT};
                border: 1px solid {ThemeColors.HAIRLINE_STRONG_QSS};
                border-radius: 8px;
                color: {ThemeColors.TEXT_PRIMARY};
                font-family: {ThemeMetrics.FONT_SANS};
                font-size: 13px;
                padding: 0px 10px;
            }}
            QLineEdit:focus {{
                border: 1.5px solid {ThemeColors.ACCENT};
                background-color: {ThemeColors.BG_INPUT};
            }}
        """)
        self.search_input.installEventFilter(self)
        self.mode_shortcut = QShortcut("Ctrl+Tab", self)
        self.mode_shortcut.setAutoRepeat(False)
        self.mode_shortcut.activated.connect(self.toggle_search_mode)
        self.search_input.textChanged.connect(self.on_text_changed)
        search_layout.addWidget(self.search_input, 1)

        # Segmented 2-option Mode Switch (Keyword | Semantic) matching design lab
        self.mode_switch = QFrame()
        self.mode_switch.setObjectName("modeSwitch")
        self.mode_switch.setStyleSheet(
            f"QFrame#modeSwitch {{ background-color: {ThemeColors.BG_DEEP}; "
            f"border: 1px solid {ThemeColors.HAIRLINE_QSS}; border-radius: 8px; }}"
        )
        mode_layout = QHBoxLayout(self.mode_switch)
        mode_layout.setContentsMargins(2, 2, 2, 2)
        mode_layout.setSpacing(2)

        self.keyword_mode_btn = QPushButton("● Keyword")
        self.keyword_mode_btn.setCursor(Qt.PointingHandCursor)
        self.keyword_mode_btn.setFixedHeight(28)
        self.keyword_mode_btn.setAccessibleName("Keyword search mode")
        self.keyword_mode_btn.setAccessibleDescription("Search exact terms and symbols")
        self.keyword_mode_btn.clicked.connect(lambda: self._set_search_mode("keyword"))

        self.semantic_mode_btn = QPushButton("● Semantic")
        self.semantic_mode_btn.setCursor(Qt.PointingHandCursor)
        self.semantic_mode_btn.setFixedHeight(28)
        self.semantic_mode_btn.setAccessibleName("Semantic search mode")
        self.semantic_mode_btn.setAccessibleDescription("Search files by meaning")
        self.semantic_mode_btn.clicked.connect(lambda: self._set_search_mode("semantic"))

        mode_layout.addWidget(self.keyword_mode_btn)
        mode_layout.addWidget(self.semantic_mode_btn)

        for button in (self.keyword_mode_btn, self.semantic_mode_btn):
            button.setCheckable(True)
        self._style_mode_button()
        search_layout.addWidget(self.mode_switch)

        # 32x32 ghost Settings button
        self.settings_btn = QPushButton()
        self.settings_btn.setIcon(mono_icon("settings", ThemeColors.TEXT_SECONDARY, size=16))
        self.settings_btn.setMinimumSize(24, 24)
        self.settings_btn.setMaximumSize(32, 32)
        self.settings_btn.setCursor(Qt.PointingHandCursor)
        self.settings_btn.setToolTip("Open Haydar settings (Ctrl+,)")
        self.settings_btn.setAccessibleName("Settings")
        self.settings_btn.setAccessibleDescription("Open Haydar configuration window")
        self.settings_btn.setStyleSheet(f"""
            QPushButton {{
                border: 1px solid transparent;
                border-radius: 6px;
                background: transparent;
                padding: 7px;
            }}
            QPushButton:hover {{
                background: {ThemeColors.BG_HOVER};
            }}
            QPushButton:focus {{
                border: 2px solid {ThemeColors.ACCENT};
                background: {ThemeColors.BG_HOVER};
            }}
        """)
        self.settings_btn.clicked.connect(self._show_settings)
        search_layout.addWidget(self.settings_btn)

        container_layout.addLayout(search_layout)

        # Bottom hairline under the 56px search bar
        bar_rule = QFrame()
        bar_rule.setFixedHeight(1)
        bar_rule.setStyleSheet(f"background: {ThemeColors.HAIRLINE_QSS}; border: none;")
        container_layout.addWidget(bar_rule)

        # Staleness banner strip
        self._staleness_banner = QFrame()
        self._staleness_banner.setObjectName("stalenessBanner")
        self._staleness_banner.setStyleSheet(
            f"QFrame#stalenessBanner {{ background: {ThemeColors.WARNING_SOFT}; "
            f"border-bottom: 1px solid {ThemeColors.HAIRLINE_QSS}; }}"
        )
        staleness_layout = QHBoxLayout(self._staleness_banner)
        staleness_layout.setContentsMargins(16, 7, 12, 7)
        staleness_layout.setSpacing(8)
        self._staleness_label = QLabel()
        self._staleness_label.setTextFormat(Qt.PlainText)
        self._staleness_label.setWordWrap(True)
        self._staleness_label.setStyleSheet(
            f"border: none; background: transparent; color: {ThemeColors.WARNING}; font-size: 12px;"
        )
        self._staleness_label.setAccessibleName("Index freshness status")
        self._staleness_catchup_btn = QPushButton("Reindex")
        self._staleness_catchup_btn.setObjectName("catchUpButton")
        self._staleness_catchup_btn.setCursor(Qt.PointingHandCursor)
        self._staleness_catchup_btn.setAccessibleName("Refresh index now")
        self._staleness_catchup_btn.setStyleSheet(
            f"QPushButton {{ border: 1px solid {ThemeColors.HAIRLINE_STRONG_QSS}; border-radius: 6px; "
            f"padding: 3px 10px; background: {ThemeColors.BG_CARD}; color: {ThemeColors.TEXT_PRIMARY}; font-size: 12px; font-weight: 500; }} "
            f"QPushButton:hover {{ background: {ThemeColors.BG_RAISED}; }}"
        )
        self._staleness_catchup_btn.clicked.connect(self._on_catch_up_clicked)
        self._dismiss_staleness_btn = QPushButton("×")
        self._dismiss_staleness_btn.setObjectName("dismissStalenessButton")
        self._dismiss_staleness_btn.setCursor(Qt.PointingHandCursor)
        self._dismiss_staleness_btn.setFixedSize(24, 24)
        self._dismiss_staleness_btn.setAccessibleName("Dismiss index freshness warning")
        self._dismiss_staleness_btn.setStyleSheet(
            f"QPushButton {{ border: none; font-weight: 500; font-size: 15px; background: transparent; color: {ThemeColors.TEXT_MUTED}; border-radius: 4px; }} "
            f"QPushButton:hover {{ background: {ThemeColors.BG_HOVER}; color: {ThemeColors.TEXT_PRIMARY}; }}"
        )
        self._dismiss_staleness_btn.clicked.connect(self._dismiss_staleness)
        staleness_layout.addWidget(self._staleness_label, 1)
        staleness_layout.addWidget(self._staleness_catchup_btn)
        staleness_layout.addWidget(self._dismiss_staleness_btn)
        self._staleness_banner.hide()
        container_layout.addWidget(self._staleness_banner)

        # Index Status Band (integrated 3px progress rail inside the band card)
        self._band_wrap = QWidget()
        band_wrap_layout = QVBoxLayout(self._band_wrap)
        band_wrap_layout.setContentsMargins(12, 8, 12, 4)
        band_wrap_layout.setSpacing(0)
        self.index_band = IndexStatusBand()
        self.index_band.hide()
        band_wrap_layout.addWidget(self.index_band)
        self._band_wrap.hide()
        container_layout.addWidget(self._band_wrap)

        # Thin single-hue cobalt bar shown while a query is running.
        self._searching_bar = ShimmerProgressBar(height=2, parent=self.container)
        self._searching_bar.hide()
        container_layout.addWidget(self._searching_bar)

        # ---- Dedicated Empty State ----
        self._empty_state = QWidget()
        empty_layout = QVBoxLayout(self._empty_state)
        empty_layout.setContentsMargins(24, 18, 24, 18)
        empty_layout.setSpacing(6)
        empty_layout.setAlignment(Qt.AlignCenter)

        empty_ico = QLabel()
        empty_ico.setPixmap(icon_pixmap("search", ThemeColors.TEXT_MUTED, size=22))
        empty_ico.setFixedHeight(24)
        empty_ico.setAlignment(Qt.AlignCenter)
        self._empty_title = QLabel("Type to search local files")
        self._empty_title.setAlignment(Qt.AlignCenter)
        self._empty_title.setStyleSheet(
            f"color: {ThemeColors.TEXT_PRIMARY}; font-size: 14px; font-weight: 500;"
        )
        empty_sub = QLabel("Use Keyword for exact terms or Semantic to search by meaning")
        empty_sub.setAlignment(Qt.AlignCenter)
        empty_sub.setWordWrap(False)
        empty_sub.setStyleSheet(f"color: {ThemeColors.TEXT_MUTED}; font-size: 12px;")
        empty_layout.addWidget(empty_ico)
        empty_layout.addWidget(self._empty_title)
        empty_layout.addWidget(empty_sub)
        container_layout.addWidget(self._empty_state, 1)

        # ---- Dedicated No Results State ----
        self._no_results_state = QWidget()
        nr_layout = QVBoxLayout(self._no_results_state)
        nr_layout.setContentsMargins(24, 18, 24, 18)
        nr_layout.setSpacing(6)
        nr_layout.setAlignment(Qt.AlignCenter)

        nr_ico = QLabel()
        nr_ico.setPixmap(icon_pixmap("search", ThemeColors.TEXT_MUTED, size=22))
        nr_ico.setFixedHeight(24)
        nr_ico.setAlignment(Qt.AlignCenter)
        self._no_results_title = QLabel("No matches found")
        self._no_results_title.setTextFormat(Qt.PlainText)
        self._no_results_title.setAlignment(Qt.AlignCenter)
        self._no_results_title.setStyleSheet(
            f"color: {ThemeColors.TEXT_PRIMARY}; font-size: 14px; font-weight: 500;"
        )
        nr_sub = QLabel("Try switching modes or adding another indexed folder")
        nr_sub.setAlignment(Qt.AlignCenter)
        nr_sub.setStyleSheet(f"color: {ThemeColors.TEXT_SECONDARY}; font-size: 12px;")

        nr_btns = QHBoxLayout()
        nr_btns.setContentsMargins(0, 8, 0, 0)
        nr_btns.setSpacing(8)
        nr_btns.setAlignment(Qt.AlignCenter)

        self._try_keyword_btn = QPushButton("Try Keyword mode")
        self._try_keyword_btn.setObjectName("tryKeywordButton")
        self._try_keyword_btn.setCursor(Qt.PointingHandCursor)
        self._try_keyword_btn.setFixedHeight(28)
        self._try_keyword_btn.setAccessibleName("Switch to keyword search mode")
        self._try_keyword_btn.setStyleSheet(
            f"QPushButton {{ background: {ThemeColors.PRIMARY_FILL}; color: {ThemeColors.PRIMARY_INK}; "
            f"border: 1px solid {ThemeColors.PRIMARY_FILL}; border-radius: 6px; padding: 0px 12px; font-size: 12px; font-weight: 500; }} "
            f"QPushButton:hover {{ background: {ThemeColors.PRIMARY_FILL_HOVER}; }}"
        )
        self._try_keyword_btn.clicked.connect(self._try_keyword_mode)

        self._manage_folders_btn = QPushButton("Manage folders")
        self._manage_folders_btn.setCursor(Qt.PointingHandCursor)
        self._manage_folders_btn.setFixedHeight(28)
        self._manage_folders_btn.setAccessibleName("Manage indexed folders")
        self._manage_folders_btn.setStyleSheet(
            f"QPushButton {{ background: {ThemeColors.BG_CARD}; color: {ThemeColors.TEXT_PRIMARY}; "
            f"border: 1px solid {ThemeColors.HAIRLINE_STRONG_QSS}; border-radius: 6px; padding: 0px 12px; font-size: 12px; font-weight: 500; }} "
            f"QPushButton:hover {{ background: {ThemeColors.BG_RAISED}; }}"
        )
        self._manage_folders_btn.clicked.connect(self._show_settings)

        nr_btns.addWidget(self._try_keyword_btn)
        nr_btns.addWidget(self._manage_folders_btn)
        nr_layout.addWidget(nr_ico)
        nr_layout.addWidget(self._no_results_title)
        nr_layout.addWidget(nr_sub)
        nr_layout.addLayout(nr_btns)
        self._no_results_state.hide()
        container_layout.addWidget(self._no_results_state, 1)

        # ---- Dedicated Error Callout State (.err-box) ----
        self._error_state = QWidget()
        err_outer = QVBoxLayout(self._error_state)
        err_outer.setContentsMargins(16, 16, 16, 16)
        err_box = QFrame()
        err_box.setObjectName("launcherErrorBox")
        err_box.setStyleSheet(
            f"QFrame#launcherErrorBox {{ background: {ThemeColors.ERROR_SOFT}; "
            f"border: 1px solid {ThemeColors.ERROR_BORDER_QSS}; border-radius: 8px; }}"
        )
        err_row = QHBoxLayout(err_box)
        err_row.setContentsMargins(16, 14, 16, 16)
        err_row.setSpacing(10)

        err_ico = QLabel()
        err_ico.setPixmap(icon_pixmap("error", ThemeColors.ERROR, size=16))
        err_ico.setFixedSize(16, 16)
        err_row.addWidget(err_ico, alignment=Qt.AlignTop)

        err_col = QVBoxLayout()
        err_col.setSpacing(6)
        err_title = QLabel("Search engine unavailable")
        err_title.setStyleSheet(
            f"color: {ThemeColors.ERROR}; font-size: 13px; font-weight: 500; background: transparent;"
        )
        self._error_detail_label = QLabel("")
        self._error_detail_label.setTextFormat(Qt.PlainText)
        self._error_detail_label.setWordWrap(True)
        self._error_detail_label.setMinimumHeight(36)
        self._error_detail_label.setStyleSheet(
            f"color: {ThemeColors.TEXT_SECONDARY}; font-size: 12px; background: transparent;"
        )

        err_btns = QHBoxLayout()
        err_btns.setContentsMargins(0, 12, 0, 2)
        err_btns.setSpacing(8)
        self._retry_search_btn = QPushButton("Retry")
        self._retry_search_btn.setObjectName("retrySearchButton")
        self._retry_search_btn.setCursor(Qt.PointingHandCursor)
        self._retry_search_btn.setFixedHeight(28)
        self._retry_search_btn.setAccessibleName("Retry search")
        self._retry_search_btn.setStyleSheet(
            f"QPushButton {{ background: {ThemeColors.PRIMARY_FILL}; color: {ThemeColors.PRIMARY_INK}; "
            f"border: 1px solid {ThemeColors.PRIMARY_FILL}; border-radius: 6px; padding: 0px 12px; font-size: 12px; font-weight: 500; }} "
            f"QPushButton:hover {{ background: {ThemeColors.PRIMARY_FILL_HOVER}; }}"
        )
        self._retry_search_btn.clicked.connect(self._trigger_search)

        self._view_log_btn = QPushButton("View log")
        self._view_log_btn.setCursor(Qt.PointingHandCursor)
        self._view_log_btn.setFixedHeight(28)
        self._view_log_btn.setAccessibleName("View Haydar log file")
        self._view_log_btn.setStyleSheet(
            f"QPushButton {{ background: {ThemeColors.BG_CARD}; color: {ThemeColors.TEXT_PRIMARY}; "
            f"border: 1px solid {ThemeColors.HAIRLINE_STRONG_QSS}; border-radius: 6px; padding: 0px 12px; font-size: 12px; font-weight: 500; }} "
            f"QPushButton:hover {{ background: {ThemeColors.BG_RAISED}; }}"
        )
        self._view_log_btn.clicked.connect(self._open_log)

        err_btns.addWidget(self._retry_search_btn)
        err_btns.addWidget(self._view_log_btn)
        err_btns.addStretch(1)

        err_col.addWidget(err_title)
        err_col.addWidget(self._error_detail_label)
        err_col.addLayout(err_btns)
        err_row.addLayout(err_col, 1)
        err_outer.addWidget(err_box)
        self._error_state.hide()
        container_layout.addWidget(self._error_state, 1)

        # ---- Scrollable Results List ----
        self.scroll_area = QScrollArea()
        self.scroll_area.setAccessibleName("Search results area")
        self.scroll_area.setAccessibleDescription("Scrollable area containing matching files")
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll_area.setStyleSheet("""
            QScrollArea { background: transparent; border: none; }
            QScrollBar:vertical { background: transparent; width: 7px; }
            QScrollBar::handle:vertical { background: rgba(31, 27, 22, 48); border-radius: 3px; }
            QScrollBar::handle:vertical:hover { background: rgba(31, 27, 22, 82); }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0px; }
        """)
        self.results_list = ResultsList()
        self.results_list.setStyleSheet("background: transparent;")
        self.results_list.result_activated.connect(self.open_file)
        self.results_list.preview_requested.connect(self.preview_file)
        self.scroll_area.viewport().setStyleSheet("background: transparent;")
        self.scroll_area.setWidget(self.results_list)
        self.scroll_area.setMinimumWidth(320)
        self.preview_pane = PreviewPane(self.config)
        self.preview_pane.open_requested.connect(self.open_file)
        self.preview_pane.close_requested.connect(self.close_preview)
        self.preview_pane.hide()
        self.results_splitter = QSplitter(Qt.Horizontal)
        self.results_splitter.setChildrenCollapsible(False)
        self.results_splitter.setHandleWidth(6)
        self.results_splitter.setStyleSheet(
            f"QSplitter::handle {{ background: {ThemeColors.BG_DEEP}; }}"
            f"QSplitter::handle:hover {{ background: {ThemeColors.ACCENT}; }}"
        )
        self.results_splitter.addWidget(self.scroll_area)
        self.results_splitter.addWidget(self.preview_pane)
        self.results_splitter.hide()
        container_layout.addWidget(self.results_splitter, 1)
        self.results_list.selection_changed.connect(self._follow_selection)
        self._split_sizes = [540, 600]

        # ---- Dedicated 40px Recessed Footer (#efe9df) with Keycap Badges ----
        self._footer = QFrame()
        self._footer.setObjectName("launcherFooter")
        self._footer.setFixedHeight(ThemeMetrics.FOOTER_HEIGHT)
        self._footer.setStyleSheet(
            f"QFrame#launcherFooter {{ background-color: {ThemeColors.BG_DEEP}; "
            f"border-top: 1px solid {ThemeColors.HAIRLINE_QSS}; "
            "border-bottom-left-radius: 16px; border-bottom-right-radius: 16px; }"
        )
        status_layout = QHBoxLayout(self._footer)
        status_layout.setContentsMargins(16, 0, 16, 0)
        status_layout.setSpacing(8)

        self._footer_dot = StatusDot(ThemeColors.POSITIVE, size=6, parent=self._footer)
        status_layout.addWidget(self._footer_dot)

        self.status_label = QLabel("Ready")
        self.status_label.setTextFormat(Qt.PlainText)
        self.status_label.setStyleSheet(f"color: {ThemeColors.TEXT_MUTED}; font-size: 12px;")
        self.status_label.setAccessibleName("Search status")

        self.skipped_label = QLabel()
        self.skipped_label.setTextFormat(Qt.PlainText)
        self.skipped_label.setStyleSheet(f"color: {ThemeColors.ERROR}; font-size: 11px;")
        self.skipped_label.setAccessibleName("Skipped files warning")
        self.skipped_label.hide()

        status_layout.addWidget(self.status_label)
        status_layout.addWidget(self.skipped_label)
        status_layout.addStretch(1)

        self._result_hints = QWidget()
        rh_layout = QHBoxLayout(self._result_hints)
        rh_layout.setContentsMargins(0, 0, 0, 0)
        rh_layout.setSpacing(10)
        for key, lbl in (("F3", "Preview"), ("↵", "Open"), ("Ctrl+↵", "Reveal")):
            pair = QHBoxLayout()
            pair.setSpacing(5)
            pair.addWidget(KeycapBadge(key))
            t = QLabel(lbl)
            t.setStyleSheet(f"color: {ThemeColors.TEXT_MUTED}; font-size: 12px;")
            pair.addWidget(t)
            rh_layout.addLayout(pair)
        self._result_hints.hide()
        status_layout.addWidget(self._result_hints)

        for key, lbl in (("Ctrl+Tab", "Mode"), ("Esc", "Close")):
            pair = QHBoxLayout()
            pair.setSpacing(5)
            pair.addWidget(KeycapBadge(key))
            t = QLabel(lbl)
            t.setStyleSheet(f"color: {ThemeColors.TEXT_MUTED}; font-size: 12px;")
            pair.addWidget(t)
            status_layout.addLayout(pair)

        container_layout.addWidget(self._footer)
        main_layout.addWidget(self.container)

        QWidget.setTabOrder(self.search_input, self.keyword_mode_btn)
        QWidget.setTabOrder(self.keyword_mode_btn, self.semantic_mode_btn)
        QWidget.setTabOrder(self.semantic_mode_btn, self.settings_btn)

    def _target_screen(self):
        screen = QApplication.screenAt(QCursor.pos())
        if screen is None and self.windowHandle() is not None:
            screen = self.windowHandle().screen()
        return screen or QApplication.primaryScreen()

    def _logical_width(self, screen=None) -> int:
        screen = screen or self._target_screen()
        if screen is None:
            return self.BASE_WIDTH
        available_width = max(1, screen.availableGeometry().width() - 2 * self.SCREEN_MARGIN)
        return min(self.BASE_WIDTH, available_width)

    def _set_logical_size(self, width: int, height: int, screen=None) -> None:
        logical_width = max(1, int(width))
        logical_height = max(1, int(height))
        screen = screen or self._target_screen()
        if screen is not None:
            available = screen.availableGeometry()
            logical_width = min(logical_width, max(1, available.width()))
            logical_height = min(logical_height, max(1, available.height()))
        self.setFixedSize(logical_width, logical_height)

    def _set_content_height(self, base_height: int, screen=None) -> None:
        self._current_base_height = base_height
        self.layout().activate()
        extra_height = 0
        if not self._update_banner.isHidden():
            extra_height += self._update_banner.sizeHint().height() + 12
        if not self._staleness_banner.isHidden():
            extra_height += 40
        if self._whatsnew_banner is not None and not self._whatsnew_banner.isHidden():
            extra_height += 40
        if not self.index_band.isHidden():
            self._band_wrap.show()
            extra_height += self.index_band.sizeHint().height() + 12
        else:
            self._band_wrap.hide()
        if not self.preview_pane.isHidden():
            screen = screen or self.screen()
            target_width = min(1180, screen.availableGeometry().width() - 2 * self.SCREEN_MARGIN)
            base_height = max(base_height, 640)
        else:
            target_width = self._logical_width(screen)
        if not self._error_state.isHidden() and base_height == self.BASE_ERROR_HEIGHT:
            content_width = max(120, target_width - 110)
            err_h = (
                self._error_detail_label.heightForWidth(content_width)
                if self._error_detail_label.hasHeightForWidth()
                else self._error_detail_label.sizeHint().height()
            )
            extra_height += max(0, err_h - 68)
        self._set_logical_size(target_width, base_height + extra_height, screen)

    def set_indexing_status(self, message: str | None) -> None:
        if message:
            self.index_band.show_message(message)
        else:
            self.index_band.collapse()
        self.refresh_layout()

    def refresh_layout(self) -> None:
        self._set_content_height(
            getattr(self, "_current_base_height", self.BASE_EMPTY_HEIGHT)
        )

    def _start_staleness_check(self) -> None:
        thread = QThread(self)
        worker = _StalenessWorker(self.config)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.result_ready.connect(self._on_staleness_result)
        worker.finished.connect(thread.quit)
        self._staleness_thread = thread
        self._staleness_worker = worker
        thread.start()

    def _on_staleness_result(self, count: int) -> None:
        if count <= 0:
            return
        message = (
            f"~{count} files may be unindexed. "
            "Refresh index to keep results current."
        )
        self._staleness_label.setText(message)
        self._staleness_label.setAccessibleDescription(message)
        self._staleness_banner.show()
        self._set_content_height(
            getattr(self, "_current_base_height", self.BASE_EMPTY_HEIGHT)
        )

    def _on_catch_up_clicked(self) -> None:
        self._staleness_banner.hide()
        self._set_content_height(
            getattr(self, "_current_base_height", self.BASE_EMPTY_HEIGHT)
        )
        self.catch_up_requested.emit()

    def _dismiss_staleness(self) -> None:
        self._staleness_banner.hide()
        self._set_content_height(
            getattr(self, "_current_base_height", self.BASE_EMPTY_HEIGHT)
        )

    def _start_update_check(self) -> None:
        thread = QThread(self)
        worker = UpdateCheckWorker(self.config)
        worker.moveToThread(thread)
        thread.started.connect(worker.check)
        worker.update_available.connect(self.on_update_available)
        worker.checked.connect(self._record_update_check)
        worker.finished.connect(thread.quit)
        self._update_thread = thread
        self._update_worker = worker
        thread.start()

    def _record_update_check(self, checked_at: float) -> None:
        self.config.last_update_check = checked_at
        try:
            self.config.save()
        except Exception:
            logging.getLogger(__name__).exception(
                "Could not persist the update-check timestamp"
            )

    def on_update_available(self, version: str) -> None:
        self._available_version = version
        self._update_label.setText(f"Haydar {version} is available.")
        self._update_label.setAccessibleDescription(f"Version {version} is available for download")

        if not getattr(self, "_update_actions_connected", False):
            self._download_btn.clicked.connect(self._download_update)
            self._dismiss_btn.clicked.connect(self._dismiss_update)
            self._update_actions_connected = True

        self._current_base_height = getattr(self, "_current_base_height", self.BASE_EMPTY_HEIGHT)
        self._update_banner.show()
        self._set_content_height(self._current_base_height)

    def _download_update(self) -> None:
        try:
            os.startfile(get_release_url(self._available_version))
        except OSError:
            logging.getLogger(__name__).exception("Could not open release page")

    def _dismiss_update(self) -> None:
        self._update_banner.hide()
        self.config.update_check_snoozed_until = time.time() + 7 * 86400
        self.config.save()
        self._set_content_height(self._current_base_height)

    def _open_log(self) -> None:
        try:
            os.startfile(str(get_log_path()))
        except OSError:
            logging.getLogger(__name__).exception("Could not open log file")

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.fillRect(self.rect(), Qt.transparent)
        rect = self.rect().adjusted(15, 15, -15, -15)
        painter.setBrush(QBrush(QColor(ThemeColors.BG_CARD)))
        pen = QPen(QColor(31, 27, 22, 46))
        pen.setWidth(1)
        painter.setPen(pen)
        painter.drawRoundedRect(rect, 16, 16)

    def _style_mode_button(self) -> None:
        kw_active = self.search_mode == "keyword"
        active_tpl = (
            f"QPushButton {{ background: {ThemeColors.BG_CARD}; color: {ThemeColors.TEXT_PRIMARY}; "
            f"border: 1px solid {ThemeColors.HAIRLINE_QSS}; border-radius: 6px; padding: 0px 10px; "
            f"font-size: 12px; font-weight: 500; }}"
        )
        inactive_tpl = (
            f"QPushButton {{ background: transparent; color: {ThemeColors.TEXT_MUTED}; "
            f"border: 1px solid transparent; border-radius: 6px; padding: 0px 10px; "
            f"font-size: 12px; font-weight: 500; }} "
            f"QPushButton:hover {{ color: {ThemeColors.TEXT_PRIMARY}; }}"
        )
        focus_style = " QPushButton:focus { border: 2px solid " + ThemeColors.ACCENT + "; }"
        active_tpl += focus_style
        inactive_tpl += focus_style
        self.keyword_mode_btn.setStyleSheet(
            active_tpl.replace(ThemeColors.TEXT_PRIMARY, ThemeColors.MODE_KEYWORD) if kw_active else inactive_tpl
        )
        self.semantic_mode_btn.setStyleSheet(
            active_tpl.replace(ThemeColors.TEXT_PRIMARY, ThemeColors.MODE_SEMANTIC) if not kw_active else inactive_tpl
        )
        self.keyword_mode_btn.setChecked(kw_active)
        self.semantic_mode_btn.setChecked(not kw_active)

    def _set_search_mode(self, mode: str) -> None:
        if mode == self.search_mode:
            self._style_mode_button()
            return
        self.search_mode = mode
        self._force_cascade_next = True
        self._style_mode_button()
        self._trigger_search()

    def toggle_search_mode(self):
        self._set_search_mode("keyword" if self.search_mode == "semantic" else "semantic")

    def toggle(self):
        if self.isVisible():
            self.hide()
        else:
            self.search_input.clear()
            self._had_results = False
            self._force_cascade_next = True
            self.results_list.set_results([], "")
            self._hide_results()
            self._no_results_state.hide()
            self._error_state.hide()
            self._empty_state.show()
            self._result_hints.hide()
            self.skipped_label.hide()
            self._footer_dot.set_color(ThemeColors.POSITIVE)
            self.status_label.setText("Ready")
            if self._settings_window is not None and self._hotkey_listener is None:
                self._activation_error("Shortcut unavailable. Open Haydar from the tray or change Settings.")
            screen = self._target_screen()
            self._set_content_height(self.BASE_EMPTY_HEIGHT, screen)

            if screen is not None:
                available = screen.availableGeometry()
                fitted_x = available.left() + (available.width() - self.width()) // 2
                fitted_y = available.top() + (available.height() - self.height()) // 2
                max_x = available.right() - self.width() + 1
                max_y = available.bottom() - self.height() + 1
                x = min(max(fitted_x, available.left()), max_x)
                y = min(max(fitted_y, available.top()), max_y)
                y = max(available.top(), y - self.VERTICAL_OFFSET)
                self.move(x, y)

            self.show()
            self._entrance_anim = animate_window_fade_in(
                self,
                self.config.window_opacity / 100.0,
                duration_ms=MODAL_ENTER_MS,
                rise_px=RISE_PX,
            )
            self.activateWindow()
            self.search_input.setFocus()

    def _refresh_scope(self):
        self.config.refresh_scope()
        if (self.config.folders != self._configured_folders
                or self.config.excluded_patterns != self._configured_patterns):
            self.on_config_changed(self.config)
            return True
        return False

    def _invalidate_search(self, *, pending=False):
        self._results_current = False
        self._active_request_id += 1
        if self.search_worker is not None:
            self.search_worker.set_request_id(self._active_request_id)
        self.results_list.set_results([], "")
        self.close_preview()
        # Keep a stretchable center while the previous results are invalid.
        self.results_splitter.setVisible(pending and self._empty_state.isHidden())
        self._error_state.hide()
        self._no_results_state.hide()
        self._result_hints.hide()
        self._try_keyword_btn.hide()
        self._retry_search_btn.hide()
        self.skipped_label.clear()
        self.skipped_label.setAccessibleDescription("")
        self.skipped_label.setToolTip("")
        self.skipped_label.hide()
        self._searching_bar.hide()
        self.status_label.setText("Ready")
        self.status_label.setAccessibleDescription("Ready")

    def on_text_changed(self, text: str):
        self._invalidate_search(pending=bool(text.strip()))
        if text.strip():
            self.search_timer.start()
        else:
            self.search_timer.stop()
            self._had_results = False
            self._force_cascade_next = True
            self._empty_state.show()
            self._footer_dot.set_color(ThemeColors.POSITIVE)
            self._set_content_height(self.BASE_EMPTY_HEIGHT)

    def _trigger_search(self):
        self.search_timer.stop()
        self._results_current = False
        query = self.search_input.text().strip()

        if self.search_worker is None:
            if query and self.engine_error:
                self.on_search_error(self.engine_error)
            return

        self._invalidate_search(pending=bool(query))

        if query:
            self._try_keyword_btn.hide()
            self._retry_search_btn.hide()
            self.status_label.setStyleSheet(f"color: {ThemeColors.TEXT_MUTED}; font-size: 12px;")
            self.status_label.setText("Searching…")
            self.status_label.setAccessibleDescription("Searching…")
            self.status_label.show()
            self._searching_bar.set_indeterminate()
            self._searching_bar.show()
            self.search_requested.emit(query, self.search_mode, self.config.results_limit, self._active_request_id)

    def _on_search_event(self, event: SearchEvent):
        if event.request_id != self._active_request_id or self._refresh_scope():
            return
        if event.status == "error":
            self.on_search_error(event.error)
        elif event.status == "cancelled":
            self._searching_bar.hide()
            self.status_label.setText("Cancelled")
        else:
            self.on_search_results([r for r in event.results if self.config.allows(Path(r.file_path))])
            self.on_skipped_files(event.warnings)
            if event.status == "partial":
                self._searching_bar.show()

    def _try_keyword_mode(self) -> None:
        target = "keyword" if self.search_mode == "semantic" else "semantic"
        self._set_search_mode(target)
        self.search_input.setFocus()

    def on_search_results(self, results: list[SearchResult]):
        self._results_current = bool(results)
        query = self.search_input.text().strip()
        self._searching_bar.hide()
        self._retry_search_btn.hide()
        self._error_state.hide()
        self._empty_state.hide()

        should_animate = bool(results) and (self._force_cascade_next or not self._had_results)
        self._force_cascade_next = False
        self.results_list.set_results(results, query, mode=self.search_mode, animate=should_animate)
        self.status_label.setStyleSheet(f"color: {ThemeColors.TEXT_MUTED}; font-size: 12px;")

        if results:
            self._had_results = True
            self._try_keyword_btn.hide()
            self._no_results_state.hide()
            self.results_splitter.show()
            self._follow_selection()
            self._result_hints.show()
            self._footer_dot.set_color(ThemeColors.POSITIVE)
            msg = f"{len(results)} results found"
            if self.search_mode == "semantic":
                score = results[0].score
                if score is None:
                    msg += " (unknown relevance)"
                elif score < WEAK_MATCH_THRESHOLD:
                    msg += " (weak matches)"
            self.status_label.setText(msg)
            self.status_label.setAccessibleDescription(msg)
            self.status_label.show()
            self._set_content_height(self.BASE_RESULTS_HEIGHT)
        else:
            self._had_results = False
            self._hide_results()
            self._result_hints.hide()
            self._footer_dot.set_color(ThemeColors.TEXT_MUTED)
            summary = get_index_summary(is_indexing=self._is_indexing)
            folder_count = len(self.config.folders)
            if summary.indexed_file_count > 0:
                msg = (
                    f"No results ({summary.indexed_file_count:,} files in "
                    f"{folder_count} folder(s))"
                )
            elif folder_count == 0:
                msg = "No results — no folders configured"
            else:
                msg = f"No results ({folder_count} folder(s) configured)"
            self._no_results_title.setText(
                f'No matches for "{query}"' if query else "No matches found"
            )
            self.status_label.setText(msg)
            self.status_label.setAccessibleDescription(msg)
            self.status_label.show()
            self._try_keyword_btn.setText(
                "Try Keyword mode" if self.search_mode == "semantic" else "Try Semantic mode"
            )
            self._try_keyword_btn.setVisible(self.search_mode == "semantic" and bool(query))
            self._no_results_state.show()
            if getattr(self, "_current_base_height", None) != self.BASE_RESULTS_HEIGHT:
                self._set_content_height(self.BASE_EMPTY_HEIGHT)

    def on_search_error(self, message: str):
        """Handle errors from the search worker with the dedicated error callout."""
        self._results_current = False
        self._searching_bar.hide()
        self._try_keyword_btn.hide()
        self._empty_state.hide()
        self._no_results_state.hide()
        self._hide_results()
        self._result_hints.hide()
        self._error_state.show()
        self._retry_search_btn.show()
        self._footer_dot.set_color(ThemeColors.ERROR)

        log_msg = f"Full log: {get_log_path()}"
        if log_msg not in message:
            message = f"{message}\n{log_msg}"

        self._error_detail_label.setTextFormat(Qt.PlainText)
        self._error_detail_label.setText(message)
        self._announce_error(self._error_detail_label)
        self.status_label.setText("Search unavailable — see details above")
        self.status_label.setAccessibleDescription("Error: " + message)
        self.status_label.setStyleSheet(f"color: {ThemeColors.ERROR}; font-size: 12px; font-weight: 500;")
        self.status_label.show()
        self._set_content_height(self.BASE_ERROR_HEIGHT)

    def on_skipped_files(self, skipped: list[str]):
        if skipped:
            msg = f"{len(skipped)} files skipped"
            self.skipped_label.setText(msg)
            self.skipped_label.setAccessibleDescription(f"{len(skipped)} files skipped (e.g. permission denied)")
            self.skipped_label.show()
            self.skipped_label.setToolTip("\n".join(skipped[:10]) + ("\n..." if len(skipped) > 10 else ""))
        else:
            self.skipped_label.hide()

    def _hide_results(self):
        self.close_preview()
        self.results_splitter.hide()

    def _follow_selection(self):
        if not self.preview_pane.isHidden():
            self.results_list.preview_selected()

    def preview_file(self, result: SearchResult, query: str) -> None:
        if self._refresh_scope():
            return
        path = Path(result.file_path)
        if not self._results_current or not self.config.allows(path, available=False):
            self.close_preview()
            return
        if path.exists() and not self.config.allows(path):
            self.close_preview()
            return
        if self.preview_pane.isHidden():
            self._compact_position = self.pos()
            self.preview_pane.show()
            self._resize_preview(self.geometry().center())
            self.results_splitter.setSizes(self._split_sizes)
        self.preview_pane.preview(result, query)

    def _resize_preview(self, center):
        screen = self.screen()
        area = screen.availableGeometry()
        self._set_content_height(self.BASE_RESULTS_HEIGHT, screen)
        x = center.x() - self.width() // 2
        y = center.y() - self.height() // 2
        self.move(
            max(area.left(), min(x, area.right() - self.width() + 1)),
            max(area.top(), min(y, area.bottom() - self.height() + 1)),
        )

    def close_preview(self):
        if self.preview_pane.isHidden():
            return
        self._split_sizes = self.results_splitter.sizes()
        self.preview_pane.clear()
        self.preview_pane.hide()
        self._set_content_height(self.BASE_RESULTS_HEIGHT, self.screen())
        self.move(self._compact_position)
        self.search_input.setFocus()

    def hideEvent(self, event):  # noqa: N802
        self.close_preview()
        super().hideEvent(event)

    def open_file(self, file_path: str, *, reveal: bool = False):
        """All mouse, preview and keyboard activation passes through this check."""
        import subprocess

        if self._refresh_scope() or not self._results_current:
            return
        path = Path(file_path)
        if not self.config.allows(path):
            self._activation_error("File unavailable or outside your search folders.")
            return
        # Unknown extensions, scripts and shortcuts always go to Explorer.
        documents = {".txt", ".pdf", ".docx", ".xlsx", ".pptx", ".md", ".csv",
                     ".rtf", ".odt", ".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff"}
        try:
            if reveal or path.suffix.lower() not in documents:
                subprocess.Popen(["explorer", "/select,", os.path.normpath(file_path)])
            else:
                os.startfile(file_path)
        except (AttributeError, OSError, ValueError):
            self._activation_error("Could not open file. Check the default app or use Ctrl+Enter to reveal.")
            return
        self.hide()

    def _activation_error(self, message):
        self.status_label.setText(message)
        self.status_label.setAccessibleDescription(message)
        self.status_label.show()
        self._footer_dot.set_color(ThemeColors.ERROR)
        self._announce_error(self.status_label)

    @staticmethod
    def _announce_error(label):
        from PySide6.QtGui import QAccessible, QAccessibleEvent

        QAccessible.updateAccessibility(QAccessibleEvent(label, QAccessible.Event.Alert))

    def eventFilter(self, watched, event):
        # QLineEdit processes Return before the parent sees the key.
        if (
            watched is self.search_input
            and event.type() == QEvent.KeyPress
            and self._activate_selection(event)
        ):
            return True
        return super().eventFilter(watched, event)

    def _activate_selection(self, event) -> bool:
        if event.key() not in (Qt.Key_Return, Qt.Key_Enter):
            return False
        modifiers = event.modifiers() & ~Qt.KeypadModifier
        if modifiers not in (Qt.NoModifier, Qt.ControlModifier):
            return False
        if event.isAutoRepeat() or not self._results_current or not self.scroll_area.isVisible():
            return True
        result = self.results_list.get_selected_result()
        if result:
            self.open_file(result.file_path, reveal=modifiers == Qt.ControlModifier)
        return True

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Comma and event.modifiers() == Qt.ControlModifier:
            self._show_settings()
        elif event.key() == Qt.Key_F3 and self.scroll_area.isVisible():
            if self.preview_pane.isHidden():
                self.results_list.preview_selected()
            else:
                self.close_preview()
        elif event.key() == Qt.Key_Escape and not self.preview_pane.isHidden():
            self.close_preview()
        elif event.key() == Qt.Key_Escape:
            self.hide()
        elif (
            self.hasFocus() or self.results_list.isAncestorOf(QApplication.focusWidget())
        ) and self._activate_selection(event):
            event.accept()
        elif event.key() == Qt.Key_Down or (event.key() == Qt.Key_N and event.modifiers() == Qt.ControlModifier):
            self.results_list.select_next()
            self.ensure_selected_visible()
        elif event.key() == Qt.Key_Up or (event.key() == Qt.Key_P and event.modifiers() == Qt.ControlModifier):
            self.results_list.select_previous()
            self.ensure_selected_visible()
        else:
            super().keyPressEvent(event)

    def ensure_selected_visible(self):
        if self.results_list.selected_index >= 0 and self.results_list.items:
            item = self.results_list.items[self.results_list.selected_index]
            self.scroll_area.ensureWidgetVisible(item, 0, 0)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.drag_pos = event.globalPosition().toPoint()
            event.accept()

    def mouseMoveEvent(self, event):
        if self.drag_pos is not None and event.buttons() == Qt.LeftButton:
            delta = event.globalPosition().toPoint() - self.drag_pos
            self.move(self.pos() + delta)
            self.drag_pos = event.globalPosition().toPoint()
            event.accept()

    def mouseReleaseEvent(self, event):
        self.drag_pos = None
        event.accept()

    def _start_search_worker(self):
        self.search_thread = QThread()
        self.search_worker = SearchWorker(self.search_engine)
        self.search_worker.set_request_id(self._active_request_id)
        self.search_worker.moveToThread(self.search_thread)
        self.search_requested.connect(self.search_worker.do_search)
        self.search_worker.event_ready.connect(self._on_search_event)
        self.search_thread.start()

    def reopen_index(self):
        self._invalidate_search()
        self.search_engine = HybridSearch(self.config)
        self.engine_error = None
        if self.search_worker:
            self.search_worker.search_engine = self.search_engine
        else:
            self._start_search_worker()

    def stop_workers(self):
        self._scope_timer.stop()
        self.search_timer.stop()
        self.preview_pane.clear()
        if self.search_worker:
            self.search_worker.cancel()
        self.finish_hotkey("Stopping")
        if self._hotkey_listener is not None:
            self._hotkey_listener.stop()
            self._hotkey_listener = None
        threads = [self._staleness_thread, self._update_thread, self.search_thread]
        for thread in threads:
            if thread:
                thread.quit()
        return not self.preview_pane.busy() and not any(thread and thread.isRunning() for thread in threads)

    def closeEvent(self, event):
        if not self.stop_workers():
            event.ignore()
            QTimer.singleShot(50, self, self.close)
            return
        super().closeEvent(event)

    def set_settings_window(self, window):
        self._settings_window = window

    def _show_settings(self):
        if self._settings_window:
            self._settings_window.show_settings()

    def on_config_changed(self, config: HaydarConfig) -> None:
        previous_folders = list(self._configured_folders)
        # Appearance previews are detached drafts and must never receive lifecycle saves.
        if self._settings_window is None or config is self._settings_window.config:
            self.config = config
            self.preview_pane.config = config
            if self.search_engine is not None:
                self.search_engine.config = config
        self._restart_hotkey(config.hotkey)
        self.setWindowOpacity(config.window_opacity / 100.0)
        debounce_ms = getattr(config, "search_debounce_ms", 180)
        self.search_timer.setInterval(max(0, int(debounce_ms)))
        default_mode = getattr(config, "default_search_mode", None)
        if default_mode in ("semantic", "keyword") and not self.search_input.text().strip():
            self.search_mode = default_mode
            self._style_mode_button()
        if config.always_on_top != self._always_on_top:
            self.hide()
            flags = self.windowFlags()
            if config.always_on_top:
                flags |= Qt.WindowStaysOnTopHint
            else:
                flags &= ~Qt.WindowStaysOnTopHint
            self.setWindowFlags(flags)
            self.show()
            self._always_on_top = config.always_on_top
        if list(config.folders) != previous_folders or config.excluded_patterns != self._configured_patterns:
            self._configured_patterns = list(config.excluded_patterns)
            self.search_timer.stop()
            self._invalidate_search()
            self._empty_state.show()
            self._set_content_height(self.BASE_EMPTY_HEIGHT)
            self._configured_folders = list(config.folders)
            self.folders_changed_requested.emit(list(config.folders))

    def prepare_hotkey(self, hotkey: str) -> bool:
        if self._hotkey_listener and self._hotkey_listener.hotkey == hotkey:
            return True
        candidate = HotkeyListener(hotkey, self.toggle_requested.emit)
        if not candidate.start():
            self._activation_error("Shortcut unavailable. Open Haydar from the tray or change Settings.")
            return False
        self._pending_hotkey = candidate
        return True

    def finish_hotkey(self, error: str):
        candidate, self._pending_hotkey = self._pending_hotkey, None
        if candidate is None:
            return
        if error:
            candidate.stop()
            return
        if self._hotkey_listener:
            self._hotkey_listener.stop()
        self._hotkey_listener = candidate

    def _restart_hotkey(self, hotkey: str) -> None:
        if self.prepare_hotkey(hotkey):
            self.finish_hotkey("")

    def _show_whatsnew_banner(self, version: str) -> None:
        self._whatsnew_banner = QFrame()
        self._whatsnew_banner.setObjectName("whatsNewBanner")
        self._whatsnew_banner.setStyleSheet(
            f"QFrame#whatsNewBanner {{ background: {ThemeColors.ACCENT_SOFT_QSS}; "
            f"border-bottom: 1px solid {ThemeColors.HAIRLINE_QSS}; }}"
        )
        layout = QHBoxLayout(self._whatsnew_banner)
        layout.setContentsMargins(16, 7, 12, 7)
        layout.setSpacing(8)

        self._whatsnew_label = QLabel(f"Updated to Haydar {version}")
        self._whatsnew_label.setTextFormat(Qt.PlainText)
        self._whatsnew_label.setStyleSheet(
            f"border: none; background: transparent; color: {ThemeColors.TEXT_PRIMARY}; font-size: 12px;"
        )
        self._whatsnew_label.setAccessibleName("Haydar update status")
        self._whatsnew_label.setAccessibleDescription(
            f"Haydar was updated to version {version}"
        )

        self._see_whatsnew_btn = QPushButton("See what's new")
        self._see_whatsnew_btn.setObjectName("seeWhatsNewButton")
        self._see_whatsnew_btn.setCursor(Qt.PointingHandCursor)
        self._see_whatsnew_btn.setAccessibleName("See what's new")
        self._see_whatsnew_btn.setAccessibleDescription(
            "Open settings to view changes in this Haydar version"
        )
        self._see_whatsnew_btn.setStyleSheet(
            f"QPushButton {{ border: 1px solid {ThemeColors.HAIRLINE_STRONG_QSS}; border-radius: 6px; "
            f"padding: 3px 10px; background: {ThemeColors.BG_CARD}; color: {ThemeColors.TEXT_PRIMARY}; font-size: 12px; font-weight: 500; }} "
            f"QPushButton:hover {{ background: {ThemeColors.BG_RAISED}; }}"
        )
        self._see_whatsnew_btn.clicked.connect(self._open_whats_new)

        self._dismiss_whatsnew_btn = QPushButton("×")
        self._dismiss_whatsnew_btn.setObjectName("dismissWhatsNewButton")
        self._dismiss_whatsnew_btn.setCursor(Qt.PointingHandCursor)
        self._dismiss_whatsnew_btn.setFixedSize(24, 24)
        self._dismiss_whatsnew_btn.setAccessibleName("Dismiss what's new")
        self._dismiss_whatsnew_btn.setAccessibleDescription("Hide this version notification")
        self._dismiss_whatsnew_btn.setStyleSheet(
            f"QPushButton {{ border: none; font-weight: 500; font-size: 15px; background: transparent; color: {ThemeColors.TEXT_MUTED}; border-radius: 4px; }} "
            f"QPushButton:hover {{ background: {ThemeColors.BG_HOVER}; color: {ThemeColors.TEXT_PRIMARY}; }}"
        )
        self._dismiss_whatsnew_btn.clicked.connect(self._dismiss_whats_new)

        layout.addWidget(self._whatsnew_label, 1)
        layout.addWidget(self._see_whatsnew_btn)
        layout.addWidget(self._dismiss_whatsnew_btn)
        self.container.layout().insertWidget(1, self._whatsnew_banner)
        self._set_content_height(
            getattr(self, "_current_base_height", self.BASE_EMPTY_HEIGHT)
        )

    def _open_whats_new(self) -> None:
        if self._settings_window is None:
            logging.getLogger(__name__).warning(
                "Cannot open What's New because settings is unavailable"
            )
            return
        try:
            self._settings_window.show_whats_new()
        except Exception:
            logging.getLogger(__name__).exception(
                "Could not open the What's New settings tab"
            )
            return
        if self._mark_seen():
            self._hide_whats_new_banner()

    def _dismiss_whats_new(self) -> None:
        if self._mark_seen():
            self._hide_whats_new_banner()

    def _hide_whats_new_banner(self) -> None:
        if self._whatsnew_banner is None:
            return
        self._whatsnew_banner.hide()
        self._set_content_height(
            getattr(self, "_current_base_height", self.BASE_EMPTY_HEIGHT)
        )

    def _mark_seen(self) -> bool:
        from haydar import __version__

        previous_version = self.config.last_seen_version
        self.config.last_seen_version = __version__
        try:
            self.config.save()
        except OSError:
            self.config.last_seen_version = previous_version
            logging.getLogger(__name__).exception(
                "Could not persist the acknowledged version"
            )
            return False
        return True


def create_search_window(config: HaydarConfig, *, store=None) -> SearchWindow:
    """Construct and wire search/settings UI inside an existing Qt application."""
    window = SearchWindow(config, store=store)

    from haydar.ui.settings import SettingsWindow

    settings_window = SettingsWindow(config)
    settings_window.config_changed.connect(window.on_config_changed)
    window.set_settings_window(settings_window)
    window._restart_hotkey(config.hotkey)
    return window


def launch_search_window(config: HaydarConfig):
    """Use the desktop controller, including activation and profile ownership."""
    from haydar.ui.application import run_gui_application

    run_gui_application(config)
