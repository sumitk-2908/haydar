"""Settings dialog for folders, search preferences, appearance and indexing."""

from __future__ import annotations

import copy
from pathlib import Path

from PySide6.QtCore import QObject, QPoint, QSize, Qt, QThread, Signal, Slot
from PySide6.QtGui import QColor, QKeyEvent, QPalette
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSlider,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from haydar.changelog import SECTION_NAMES, ChangelogEntry
from haydar.config import ConfigFormatError, HaydarConfig, SettingsRevision
from haydar.ocr import (
    TesseractInfo,
    TesseractStatus,
    detect_tesseract,
    get_install_instructions,
)
from haydar.ui.components import (
    ConfirmModal,
    InfoModal,
    ToastNotification,
    ToggleSwitch,
)
from haydar.ui.icons import mono_icon
from haydar.ui.motion import animate_window_fade_in
from haydar.ui.theme import ThemeColors, ThemeMetrics


class _OcrDetectionWorker(QObject):
    result = Signal(object)
    finished = Signal()

    @Slot()
    def run(self) -> None:
        try:
            self.result.emit(detect_tesseract())
        finally:
            self.finished.emit()


def _make_setting_row(
    title: str,
    subtitle: str,
    control: QWidget,
    *,
    extra_below: QWidget | None = None,
) -> QWidget:
    """Build one clean design-lab row (title + muted subtitle left, control right)."""
    row = QWidget()
    outer = QVBoxLayout(row)
    outer.setContentsMargins(0, 12, 0, 12)
    outer.setSpacing(4)

    line = QHBoxLayout()
    line.setContentsMargins(0, 0, 0, 0)
    line.setSpacing(16)

    text_col = QVBoxLayout()
    text_col.setContentsMargins(0, 0, 0, 0)
    text_col.setSpacing(2)
    t = QLabel(title)
    t.setTextFormat(Qt.PlainText)
    t.setStyleSheet(
        f"color: {ThemeColors.TEXT_PRIMARY}; font-size: 13px; font-weight: 500; background: transparent;"
    )
    text_col.addWidget(t)
    if subtitle:
        s = QLabel(subtitle)
        s.setTextFormat(Qt.PlainText)
        s.setWordWrap(True)
        s.setStyleSheet(
            f"color: {ThemeColors.TEXT_MUTED}; font-size: 12px; background: transparent;"
        )
        text_col.addWidget(s)

    line.addLayout(text_col, 1)
    line.addWidget(control, alignment=Qt.AlignRight | Qt.AlignVCenter)
    outer.addLayout(line)
    if extra_below is not None:
        outer.addWidget(extra_below)
    return row


def _make_group_card(rows: list[QWidget]) -> QFrame:
    """Wrap rows inside the Warm Cobalt .setting-group card separated by hairlines."""
    card = QFrame()
    card.setObjectName("settingGroup")
    card.setStyleSheet(
        f"QFrame#settingGroup {{ background-color: {ThemeColors.BG_PAGE}; "
        f"border: 1px solid {ThemeColors.HAIRLINE_QSS}; border-radius: 10px; }}"
    )
    layout = QVBoxLayout(card)
    layout.setContentsMargins(16, 2, 16, 2)
    layout.setSpacing(0)
    for idx, row in enumerate(rows):
        if idx > 0:
            sep = QFrame()
            sep.setFixedHeight(1)
            sep.setStyleSheet(f"background: {ThemeColors.HAIRLINE_QSS}; border: none;")
            layout.addWidget(sep)
        layout.addWidget(row)
    return card


def _key_event_to_pynput(event: QKeyEvent) -> str | None:
    """Convert a Qt key press to pynput hotkey format (e.g. '<ctrl>+<space>')."""
    mods = event.modifiers()
    key = event.key()
    if key in (Qt.Key_Control, Qt.Key_Shift, Qt.Key_Alt, Qt.Key_Meta, Qt.Key_unknown):
        return None
    parts: list[str] = []
    if mods & Qt.ControlModifier:
        parts.append("<ctrl>")
    if mods & Qt.AltModifier:
        parts.append("<alt>")
    if mods & Qt.ShiftModifier:
        parts.append("<shift>")
    if mods & Qt.MetaModifier:
        parts.append("<cmd>")
    special = {
        Qt.Key_Space: "<space>",
        Qt.Key_Tab: "<tab>",
        Qt.Key_Return: "<enter>",
        Qt.Key_Enter: "<enter>",
        Qt.Key_Escape: "<esc>",
    }
    if key in special:
        parts.append(special[key])
    elif Qt.Key_F1 <= key <= Qt.Key_F12:
        parts.append(f"<f{key - Qt.Key_F1 + 1}>")
    else:
        ch = chr(key).lower() if 48 <= key <= 90 else event.text().strip().lower()
        if not ch or not ch.isalnum():
            return None
        parts.append(ch)
    if len(parts) < 2:
        return None
    return "+".join(parts)


class SettingsWindow(QWidget):
    config_changed = Signal(HaydarConfig)
    save_requested = Signal(object)
    repair_requested = Signal()
    retry_requested = Signal()
    log_requested = Signal()
    clear_requested = Signal()
    managed_save = False
    _active_ocr_jobs: set[tuple[QThread, _OcrDetectionWorker]] = set()

    def __init__(self, config: HaydarConfig, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.config = config
        self._pending_folders = list(config.folders)
        self._drag_origin: QPoint | None = None
        self._recording_hotkey = False
        self._entrance_anim = None
        self._toast = ToastNotification(self)

        self.setWindowFlags(Qt.Window | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setMinimumSize(360, 320)
        screen = QApplication.screenAt(self.pos()) or QApplication.primaryScreen()
        target_w = ThemeMetrics.SETTINGS_WIDTH + 30  # 740px card + 15px shadow margins
        target_h = ThemeMetrics.SETTINGS_MIN_HEIGHT + 30
        if screen is None:
            self.resize(target_w, target_h)
        else:
            available = screen.availableGeometry()
            self.resize(min(target_w, available.width()), min(target_h, available.height()))
        self.setWindowTitle("Haydar Settings")
        self.setObjectName("settingsWindow")

        self._apply_styles()

        shell = QVBoxLayout(self)
        shell.setContentsMargins(15, 15, 15, 15)

        self.card = QFrame()
        self.card.setObjectName("settingsCard")
        shadow = QGraphicsDropShadowEffect(self.card)
        shadow.setBlurRadius(28)
        shadow.setColor(QColor(*ThemeColors.SHADOW_COLOR))
        shadow.setOffset(0, 8)
        self.card.setGraphicsEffect(shadow)
        shell.addWidget(self.card)

        outer = QVBoxLayout(self.card)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # Split body: 192px left Sidebar Rail + right QTabWidget (native tabBar hidden)
        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)

        self._sidebar = QFrame()
        self._sidebar.setObjectName("settingsSidebar")
        self._sidebar.setFixedWidth(ThemeMetrics.SETTINGS_RAIL_WIDTH)
        side_layout = QVBoxLayout(self._sidebar)
        side_layout.setContentsMargins(10, 14, 10, 14)
        side_layout.setSpacing(4)

        rail_title = QLabel("Settings")
        rail_title.setObjectName("railTitle")
        side_layout.addWidget(rail_title)

        self.tab_widget = QTabWidget()
        self._nav_buttons: list[QPushButton] = []
        nav_items = [
            ("Folders", "folder"),
            ("Search", "search"),
            ("Appearance", "settings"),
            ("Advanced", "code"),
            ("What's New", "doc"),
        ]
        for idx, (label, icon_key) in enumerate(nav_items):
            btn = QPushButton(label)
            btn.setObjectName("railBtn")
            btn.setFixedHeight(34)
            btn.setCheckable(True)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setIcon(mono_icon(icon_key, ThemeColors.TEXT_SECONDARY, size=16))
            btn.setAccessibleName(f"{label} settings")
            btn.clicked.connect(lambda _checked=False, i=idx: self.tab_widget.setCurrentIndex(i))
            self._nav_buttons.append(btn)
            side_layout.addWidget(btn)
        side_layout.addStretch(1)
        body.addWidget(self._sidebar)

        self.tab_widget.setObjectName("settingsTabs")
        self.tab_widget.tabBar().hide()
        self.tab_widget.setDocumentMode(True)
        self.tab_widget.setAccessibleName("Settings categories")

        self.folders_tab = QWidget()
        self.search_tab = QWidget()
        self.appearance_tab = QWidget()
        self.advanced_tab = QWidget()
        self.whats_new_tab = QWidget()

        for pane, title in ((self.folders_tab, "Folders"), (self.search_tab, "Search"),
                            (self.appearance_tab, "Appearance")):
            scroll = QScrollArea()
            scroll.setFrameShape(QFrame.NoFrame)
            scroll.setWidgetResizable(True)
            scroll.setObjectName("settingsScroll")
            scroll.setWidget(pane)
            pane.setAutoFillBackground(False)
            self.tab_widget.addTab(scroll, title)
        self.tab_widget.addTab(self.advanced_tab, "Advanced")
        self.tab_widget.addTab(self.whats_new_tab, "What's New")
        self.tab_widget.currentChanged.connect(self._sync_nav_buttons)
        body.addWidget(self.tab_widget, 1)
        outer.addLayout(body, 1)

        self._setup_folders_tab()
        self._setup_search_tab()
        self._setup_appearance_tab()
        self._setup_advanced_tab()
        self._setup_whats_new_tab()
        self._sync_nav_buttons(0)

        # Recessed 56px footer with Reset defaults (left) and Cancel / Save changes (right)
        footer = QFrame()
        footer.setObjectName("settingsFooter")
        footer.setFixedHeight(56)
        btn_layout = QHBoxLayout(footer)
        btn_layout.setContentsMargins(20, 0, 20, 0)
        btn_layout.setSpacing(8)

        self.reset_btn = QPushButton("Reset defaults")
        self.reset_btn.setObjectName("dangerGhostButton")
        self.reset_btn.setCursor(Qt.PointingHandCursor)
        self.reset_btn.setAccessibleName("Reset defaults")
        self.reset_btn.setAccessibleDescription("Restore all Haydar settings to their default values")
        self.reset_btn.clicked.connect(self._on_reset_defaults)
        btn_layout.addWidget(self.reset_btn)

        btn_layout.addStretch(1)

        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.setObjectName("secondaryButton")
        self.cancel_btn.setAutoDefault(False)
        self.cancel_btn.setCursor(Qt.PointingHandCursor)
        self.cancel_btn.setAccessibleName("Cancel")
        self.cancel_btn.setAccessibleDescription("Discard changes and close")
        self.cancel_btn.clicked.connect(self._on_cancel)

        self.save_btn = QPushButton("Save changes")
        self.save_btn.setObjectName("primaryButton")
        self.save_btn.setCursor(Qt.PointingHandCursor)
        self.save_btn.setAccessibleName("Save settings")
        self.save_btn.setAccessibleDescription("Save configuration and close")
        self.save_btn.clicked.connect(self._apply)

        btn_layout.addWidget(self.cancel_btn)
        btn_layout.addWidget(self.save_btn)
        outer.addWidget(footer)

        self._set_tab_order()
        self._start_ocr_check()

    def _apply_styles(self) -> None:
        self.setStyleSheet(
            f"""
            QWidget#settingsWindow {{
                background: transparent;
                color: {ThemeColors.TEXT_PRIMARY};
            }}
            QFrame#settingsCard {{
                background-color: {ThemeColors.BG_CARD};
                border: 1px solid {ThemeColors.HAIRLINE_STRONG_QSS};
                border-radius: 16px;
            }}
            QFrame#settingsSidebar {{
                background-color: {ThemeColors.BG_DEEP};
                border-right: 1px solid {ThemeColors.HAIRLINE_QSS};
                border-top-left-radius: 16px;
            }}
            QLabel#railTitle {{
                color: {ThemeColors.TEXT_MUTED};
                font-size: 12px;
                font-weight: 500;
                padding: 4px 10px 8px 10px;
            }}
            QPushButton#railBtn {{
                background: transparent;
                border: 1px solid transparent;
                border-radius: 6px;
                color: {ThemeColors.TEXT_SECONDARY};
                font-size: 13px;
                font-weight: 400;
                padding: 0px 10px;
                text-align: left;
            }}
            QPushButton#railBtn:hover {{
                background-color: {ThemeColors.BG_HOVER};
                color: {ThemeColors.TEXT_PRIMARY};
            }}
            QPushButton#railBtn:checked {{
                background-color: {ThemeColors.BG_CARD};
                border: 1px solid {ThemeColors.HAIRLINE_STRONG_QSS};
                color: {ThemeColors.TEXT_PRIMARY};
                font-weight: 500;
            }}
            QPushButton#railBtn:focus {{
                border: 1px solid {ThemeColors.TEXT_SECONDARY};
            }}
            QScrollArea#settingsScroll {{
                background-color: {ThemeColors.BG_CARD};
                border: none;
            }}
            QTabWidget#settingsTabs::pane {{
                border: none;
                background-color: {ThemeColors.BG_CARD};
            }}
            QFrame#settingsFooter {{
                background-color: {ThemeColors.BG_DEEP};
                border-top: 1px solid {ThemeColors.HAIRLINE_QSS};
                border-bottom-left-radius: 16px;
                border-bottom-right-radius: 16px;
            }}
            QLabel {{
                color: {ThemeColors.TEXT_PRIMARY};
                font-size: 13px;
                background: transparent;
            }}
            QMessageBox {{
                background-color: {ThemeColors.BG_CARD};
            }}
            QMessageBox QPushButton {{
                background-color: {ThemeColors.PRIMARY_FILL};
                color: {ThemeColors.PRIMARY_INK};
                border: 1px solid {ThemeColors.PRIMARY_FILL};
                border-radius: 6px;
                padding: 6px 16px;
            }}
            QMessageBox QPushButton:focus {{
                border-color: {ThemeColors.ACCENT};
            }}
            QLabel#paneTitle {{
                color: {ThemeColors.TEXT_PRIMARY};
                font-size: 18px;
                font-weight: 500;
            }}
            QLabel#paneSubtitle {{
                color: {ThemeColors.TEXT_SECONDARY};
                font-size: 13px;
            }}
            QLabel#sectionHint {{
                color: {ThemeColors.TEXT_MUTED};
                font-size: 11px;
            }}
            QLineEdit, QSpinBox, QDoubleSpinBox, QPlainTextEdit, QComboBox {{
                background-color: {ThemeColors.BG_INPUT};
                border: 1px solid {ThemeColors.HAIRLINE_STRONG_QSS};
                border-radius: 8px;
                color: {ThemeColors.TEXT_PRIMARY};
                padding: 5px 10px;
                font-size: 13px;
                selection-background-color: {ThemeColors.ACCENT_SOFT_QSS};
                selection-color: {ThemeColors.TEXT_PRIMARY};
            }}
            QSpinBox, QDoubleSpinBox {{
                padding-right: 22px;
            }}
            QSpinBox::up-button, QSpinBox::down-button,
            QDoubleSpinBox::up-button, QDoubleSpinBox::down-button {{
                subcontrol-origin: border;
                width: 18px;
                border: none;
                background: transparent;
            }}
            QSpinBox::up-button:hover, QSpinBox::down-button:hover,
            QDoubleSpinBox::up-button:hover, QDoubleSpinBox::down-button:hover {{
                background: {ThemeColors.BG_HOVER};
                border-radius: 4px;
            }}
            QComboBox::drop-down {{
                border: none;
                width: 24px;
                background: transparent;
            }}
            QComboBox QAbstractItemView {{
                background-color: {ThemeColors.BG_INPUT};
                color: {ThemeColors.TEXT_PRIMARY};
                border: 1px solid {ThemeColors.HAIRLINE_STRONG_QSS};
                border-radius: 8px;
                padding: 4px;
                outline: 0;
                selection-background-color: {ThemeColors.ACCENT_SOFT_QSS};
                selection-color: {ThemeColors.TEXT_PRIMARY};
            }}
            QComboBox QAbstractItemView::item {{
                color: {ThemeColors.TEXT_PRIMARY};
                background-color: transparent;
                min-height: 28px;
                padding: 4px 10px;
                border-radius: 6px;
            }}
            QComboBox QAbstractItemView::item:hover {{
                background-color: {ThemeColors.BG_HOVER};
                color: {ThemeColors.TEXT_PRIMARY};
            }}
            QComboBox QAbstractItemView::item:selected {{
                background-color: {ThemeColors.ACCENT_SOFT_QSS};
                color: {ThemeColors.TEXT_PRIMARY};
            }}
            QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QPlainTextEdit:focus, QComboBox:focus {{
                border: 1.5px solid {ThemeColors.ACCENT};
            }}
            QLineEdit[invalid="true"] {{
                border: 1.5px solid {ThemeColors.ERROR};
            }}
            QListWidget {{
                background-color: {ThemeColors.BG_PAGE};
                border: 1px solid {ThemeColors.HAIRLINE_QSS};
                border-radius: 10px;
                color: {ThemeColors.TEXT_PRIMARY};
                padding: 4px 6px;
                font-size: 13px;
            }}
            QListWidget::item {{
                padding: 2px 4px;
                border-bottom: 1px solid {ThemeColors.HAIRLINE_QSS};
            }}
            QListWidget::item:selected {{
                background-color: {ThemeColors.BG_RAISED};
                border-radius: 6px;
            }}
            QSlider::groove:horizontal {{
                height: 4px;
                background: {ThemeColors.BG_RAISED};
                border-radius: 2px;
            }}
            QSlider::sub-page:horizontal {{
                background: {ThemeColors.ACCENT};
                border-radius: 2px;
            }}
            QSlider::handle:horizontal {{
                background: {ThemeColors.PRIMARY_FILL};
                border: 2px solid {ThemeColors.BG_CARD};
                width: 14px;
                height: 14px;
                margin: -5px 0;
                border-radius: 7px;
            }}
            QPushButton#primaryButton {{
                background-color: {ThemeColors.PRIMARY_FILL};
                color: {ThemeColors.PRIMARY_INK};
                border: 1px solid {ThemeColors.PRIMARY_FILL};
                border-radius: 6px;
                padding: 0px 14px;
                min-height: 28px;
                font-size: 12px;
                font-weight: 500;
            }}
            QPushButton#primaryButton:hover {{
                background-color: {ThemeColors.PRIMARY_FILL_HOVER};
            }}
            QPushButton#primaryButton:focus {{
                border: 2px solid {ThemeColors.ACCENT};
            }}
            QPushButton#secondaryButton {{
                background-color: {ThemeColors.BG_CARD};
                color: {ThemeColors.TEXT_PRIMARY};
                border: 1px solid {ThemeColors.HAIRLINE_STRONG_QSS};
                border-radius: 6px;
                padding: 0px 12px;
                min-height: 28px;
                font-size: 12px;
                font-weight: 500;
            }}
            QPushButton#secondaryButton:hover {{
                background-color: {ThemeColors.BG_RAISED};
            }}
            QPushButton#secondaryButton:focus {{
                border: 2px solid {ThemeColors.ACCENT};
            }}
            QPushButton#secondaryButton:disabled {{
                color: {ThemeColors.TEXT_MUTED};
            }}
            QPushButton#dangerGhostButton {{
                background: transparent;
                color: {ThemeColors.TEXT_SECONDARY};
                border: 1px solid transparent;
                border-radius: 6px;
                padding: 0px 10px;
                min-height: 28px;
                font-size: 12px;
                font-weight: 500;
            }}
            QPushButton#dangerGhostButton:hover {{
                background-color: {ThemeColors.ERROR_SOFT};
                color: {ThemeColors.ERROR};
            }}
            QPushButton#dangerGhostButton:focus {{
                border: 2px solid {ThemeColors.ACCENT};
            }}
            QScrollBar:vertical {{
                background: transparent;
                width: 7px;
            }}
            QScrollBar::handle:vertical {{
                background: rgba(31, 27, 22, 46);
                border-radius: 3px;
            }}
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
                height: 0px;
            }}
            """
        )

    def _sync_nav_buttons(self, index: int) -> None:
        for i, btn in enumerate(self._nav_buttons):
            btn.setChecked(i == index)
        self._sidebar.update()

    def _set_tab_order(self) -> None:
        chain = [
            self.tab_widget,
            self.folders_list,
            self.add_path_edit,
            self.add_folder_btn,
            self.remove_folder_btn,
            self.default_mode_combo,
            self.hotkey_edit,
            self.record_hotkey_btn,
            self.limit_spin,
            self.debounce_spin,
            self.always_on_top_check,
            self.opacity_slider,
            self.model_edit,
            self.chunk_size_spin,
            self.chunk_overlap_spin,
            self.excluded_edit,
            self.ocr_install_btn,
        ]
        if self._whats_new_show_all_btn is not None:
            chain.append(self._whats_new_show_all_btn)
        chain.extend([self.reset_btn, self.cancel_btn, self.save_btn])
        for current, following in zip(chain, chain[1:], strict=False):
            QWidget.setTabOrder(current, following)

    def _pane_header(self, title: str, subtitle: str) -> QWidget:
        wrap = QWidget()
        col = QVBoxLayout(wrap)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(2)
        t = QLabel(title)
        t.setTextFormat(Qt.PlainText)
        t.setObjectName("paneTitle")
        s = QLabel(subtitle)
        s.setTextFormat(Qt.PlainText)
        s.setObjectName("paneSubtitle")
        s.setWordWrap(True)
        col.addWidget(t)
        col.addWidget(s)
        return wrap

    # -- Folders tab -------------------------------------------------------

    def _setup_folders_tab(self) -> None:
        layout = QVBoxLayout(self.folders_tab)
        layout.setContentsMargins(24, 20, 24, 16)
        layout.setSpacing(14)

        layout.addWidget(
            self._pane_header(
                "Folders",
                "Choose which folders Haydar indexes and searches",
            )
        )

        self.folders_list = QListWidget()
        self.folders_list.setSelectionMode(QListWidget.SingleSelection)
        self.folders_list.setAccessibleName("Indexed folders")
        self.folders_list.setAccessibleDescription("List of directories to search")
        layout.addWidget(self.folders_list, 1)

        add_row = QHBoxLayout()
        add_row.setSpacing(8)
        self.add_path_edit = QLineEdit()
        self.add_path_edit.setPlaceholderText(r"C:\Users\name\Projects")
        self.add_path_edit.setStyleSheet(f"font-family: {ThemeMetrics.FONT_MONO}; font-size: 12px;")
        self.add_path_edit.setAccessibleName("Folder path to add")
        self.add_path_edit.returnPressed.connect(self._on_add_folder_inline)

        self.add_folder_btn = QPushButton("Add folder")
        self.add_folder_btn.setObjectName("secondaryButton")
        self.add_folder_btn.setFixedHeight(36)
        self.add_folder_btn.setAccessibleName("Add folder")
        self.add_folder_btn.setAccessibleDescription("Browse for a new directory to index")
        self.add_folder_btn.clicked.connect(self._on_add_folder)

        self.remove_folder_btn = QPushButton("Remove")
        self.remove_folder_btn.setObjectName("dangerGhostButton")
        self.remove_folder_btn.setEnabled(False)
        self.remove_folder_btn.setAccessibleName("Remove selected folder")
        self.remove_folder_btn.setAccessibleDescription(
            "Remove the currently selected directory from the index"
        )
        self.remove_folder_btn.clicked.connect(self._on_remove_folder)
        self.folders_list.currentRowChanged.connect(
            lambda row: self.remove_folder_btn.setEnabled(row >= 0)
        )
        self._populate_folders_list()

        add_row.addWidget(self.add_path_edit, 1)
        add_row.addWidget(self.add_folder_btn)
        add_row.addWidget(self.remove_folder_btn)
        layout.addLayout(add_row)

        info_label = QLabel("Folder changes apply automatically when you save")
        info_label.setTextFormat(Qt.PlainText)
        info_label.setObjectName("sectionHint")
        layout.addWidget(info_label)

    def _add_folder_list_item(self, folder: str) -> None:
        # Leave item display text empty so Qt does not paint it beneath setItemWidget().
        item = QListWidgetItem()
        item.setData(Qt.UserRole, folder)
        row = QWidget()
        row.setStyleSheet("background: transparent;")
        rl = QHBoxLayout(row)
        rl.setContentsMargins(10, 8, 6, 8)
        rl.setSpacing(12)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(2)
        name = Path(folder).name or folder
        n_lbl = QLabel(name)
        n_lbl.setTextFormat(Qt.PlainText)
        n_lbl.setStyleSheet(
            f"color: {ThemeColors.TEXT_PRIMARY}; font-size: 13px; font-weight: 500; background: transparent;"
        )
        p_lbl = QLabel(folder)
        p_lbl.setTextFormat(Qt.PlainText)
        p_lbl.setStyleSheet(
            f"color: {ThemeColors.TEXT_MUTED}; font-family: {ThemeMetrics.FONT_MONO}; font-size: 11px; background: transparent;"
        )
        text_col.addWidget(n_lbl)
        text_col.addWidget(p_lbl)

        rm_btn = QPushButton("Remove")
        rm_btn.setObjectName("dangerGhostButton")
        rm_btn.setCursor(Qt.PointingHandCursor)
        rm_btn.setAccessibleName(f"Remove {name}")
        rm_btn.clicked.connect(lambda _checked=False, f=folder: self._remove_folder_value(f))

        rl.addLayout(text_col, 1)
        rl.addWidget(rm_btn)
        item.setSizeHint(QSize(0, max(54, row.sizeHint().height())))
        self.folders_list.addItem(item)
        self.folders_list.setItemWidget(item, row)

    def _populate_folders_list(self) -> None:
        self.folders_list.clear()
        for folder in self._pending_folders:
            self._add_folder_list_item(folder)

    def _remove_folder_value(self, folder: str) -> None:
        if folder in self._pending_folders:
            idx = self._pending_folders.index(folder)
            self._pending_folders.pop(idx)
            self._populate_folders_list()
            self._toast.show_message("Folder removed (save to apply)", anchor=self)

    def _on_add_folder_inline(self) -> None:
        path = self.add_path_edit.text().strip()
        if not path:
            return
        self._pending_folders.append(path)
        self._add_folder_list_item(path)
        self.add_path_edit.clear()

    def _on_add_folder(self) -> None:
        inline = self.add_path_edit.text().strip()
        if inline:
            self._on_add_folder_inline()
            return
        path = QFileDialog.getExistingDirectory(self, "Select folder", str(Path.home()))
        if path:
            self._pending_folders.append(path)
            self._add_folder_list_item(path)

    def _on_remove_folder(self) -> None:
        row = self.folders_list.currentRow()
        if row >= 0:
            self.folders_list.takeItem(row)
            self._pending_folders.pop(row)

    # -- Search tab --------------------------------------------------------

    def _setup_search_tab(self) -> None:
        outer = QVBoxLayout(self.search_tab)
        outer.setContentsMargins(24, 20, 24, 16)
        outer.setSpacing(14)

        outer.addWidget(
            self._pane_header(
                "Search",
                "Set the default search mode, results limit, and global hotkey",
            )
        )

        self.default_mode_combo = QComboBox()
        self.default_mode_combo.addItem("Semantic", "semantic")
        self.default_mode_combo.addItem("Keyword", "keyword")
        cur_mode = getattr(self.config, "default_search_mode", "semantic")
        self.default_mode_combo.setCurrentIndex(1 if cur_mode == "keyword" else 0)
        self.default_mode_combo.setFixedWidth(140)
        combo_view = self.default_mode_combo.view()
        combo_palette = combo_view.palette()
        combo_palette.setColor(QPalette.Base, QColor(ThemeColors.BG_INPUT))
        combo_palette.setColor(QPalette.Window, QColor(ThemeColors.BG_INPUT))
        combo_palette.setColor(QPalette.Text, QColor(ThemeColors.TEXT_PRIMARY))
        combo_palette.setColor(QPalette.WindowText, QColor(ThemeColors.TEXT_PRIMARY))
        combo_palette.setColor(QPalette.Highlight, QColor(34, 102, 168, 26))
        combo_palette.setColor(QPalette.HighlightedText, QColor(ThemeColors.TEXT_PRIMARY))
        combo_view.setPalette(combo_palette)
        combo_view.viewport().setPalette(combo_palette)
        combo_view.setStyleSheet(
            f"""
            QAbstractItemView {{
                background-color: {ThemeColors.BG_INPUT};
                color: {ThemeColors.TEXT_PRIMARY};
                border: 1px solid {ThemeColors.HAIRLINE_STRONG_QSS};
                border-radius: 8px;
                padding: 4px;
                outline: 0;
            }}
            QAbstractItemView::item {{
                color: {ThemeColors.TEXT_PRIMARY};
                background-color: transparent;
                min-height: 28px;
                padding: 4px 10px;
                border-radius: 6px;
            }}
            QAbstractItemView::item:hover {{
                background-color: {ThemeColors.BG_HOVER};
                color: {ThemeColors.TEXT_PRIMARY};
            }}
            QAbstractItemView::item:selected {{
                background-color: {ThemeColors.ACCENT_SOFT_QSS};
                color: {ThemeColors.TEXT_PRIMARY};
            }}
            """
        )
        self.default_mode_combo.setAccessibleName("Default search mode")
        self.default_mode_combo.setAccessibleDescription("Mode selected when launcher opens")

        self.limit_spin = QSpinBox()
        self.limit_spin.setRange(1, 50)
        self.limit_spin.setSingleStep(1)
        self.limit_spin.setFixedWidth(96)
        self.limit_spin.setStyleSheet(f"font-family: {ThemeMetrics.FONT_MONO};")
        self.limit_spin.setValue(self.config.results_limit)
        self.limit_spin.setAccessibleName("Results limit")
        self.limit_spin.setAccessibleDescription("Maximum number of results to display")

        self.debounce_spin = QDoubleSpinBox()
        self.debounce_spin.setRange(0.05, 60.0)
        self.debounce_spin.setSingleStep(0.05)
        self.debounce_spin.setDecimals(2)
        self.debounce_spin.setSuffix(" s")
        self.debounce_spin.setFixedWidth(112)
        self.debounce_spin.setStyleSheet(f"font-family: {ThemeMetrics.FONT_MONO};")
        self.debounce_spin.setValue(self.config.watcher_debounce_seconds)
        self.debounce_spin.setAccessibleName("Search debounce")
        self.debounce_spin.setAccessibleDescription("Delay in seconds before triggering file watcher updates")

        hk_controls = QWidget()
        hk_row = QHBoxLayout(hk_controls)
        hk_row.setContentsMargins(0, 0, 0, 0)
        hk_row.setSpacing(6)
        self.hotkey_edit = QLineEdit(self.config.hotkey)
        self.hotkey_edit.setFixedWidth(160)
        self.hotkey_edit.setStyleSheet(f"font-family: {ThemeMetrics.FONT_MONO}; font-size: 12px;")
        self.hotkey_edit.setAccessibleName("Global hotkey")
        self.hotkey_edit.setAccessibleDescription("Keyboard shortcut to show or hide the search window")
        self.record_hotkey_btn = QPushButton("Record")
        self.record_hotkey_btn.setObjectName("secondaryButton")
        self.record_hotkey_btn.setCursor(Qt.PointingHandCursor)
        self.record_hotkey_btn.setAccessibleName("Record global hotkey")
        self.record_hotkey_btn.clicked.connect(self._toggle_record_hotkey)
        hk_row.addWidget(self.hotkey_edit)
        hk_row.addWidget(self.record_hotkey_btn)

        self.hotkey_error_label = QLabel("Unrecognised hotkey format — e.g. <ctrl>+<space>")
        self.hotkey_error_label.setStyleSheet(f"color: {ThemeColors.ERROR}; font-size: 11px;")
        self.hotkey_error_label.hide()

        rows = [
            _make_setting_row("Default mode", "Mode selected when launcher opens", self.default_mode_combo),
            _make_setting_row("Result limit", "Maximum number of files per search", self.limit_spin),
            _make_setting_row("File update delay", "Delay before re-indexing saved files", self.debounce_spin),
            _make_setting_row(
                "Global hotkey",
                "Click Record, then press your shortcut keys together.",
                hk_controls,
                extra_below=self.hotkey_error_label,
            ),
        ]
        outer.addWidget(_make_group_card(rows))
        outer.addStretch(1)

    def _toggle_record_hotkey(self) -> None:
        self._recording_hotkey = not self._recording_hotkey
        if self._recording_hotkey:
            self.record_hotkey_btn.setText("Press keys…")
            self.grabKeyboard()
        else:
            self.releaseKeyboard()
            self.record_hotkey_btn.setText("Record")

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        if self._recording_hotkey:
            if event.key() == Qt.Key_Escape:
                self._toggle_record_hotkey()
                event.accept()
                return
            chord = _key_event_to_pynput(event)
            if chord:
                self.hotkey_edit.setText(chord)
                self._toggle_record_hotkey()
                self._toast.show_message(f"Hotkey set to {chord}", anchor=self)
                event.accept()
                return
        elif event.key() == Qt.Key_Escape:
            self._on_cancel()
            event.accept()
            return
        super().keyPressEvent(event)

    # -- Appearance tab ----------------------------------------------------

    def _setup_appearance_tab(self) -> None:
        outer = QVBoxLayout(self.appearance_tab)
        outer.setContentsMargins(24, 20, 24, 16)
        outer.setSpacing(14)

        outer.addWidget(
            self._pane_header(
                "Appearance",
                "Adjust window visibility and opacity",
            )
        )

        self.always_on_top_check = ToggleSwitch(self.config.always_on_top)
        self.always_on_top_check.setAccessibleName("Always on top")
        self.always_on_top_check.setAccessibleDescription("Keep the search window above other applications")
        self.always_on_top_check.stateChanged.connect(self._on_always_on_top_changed)

        op_wrap = QWidget()
        op_row = QHBoxLayout(op_wrap)
        op_row.setContentsMargins(0, 0, 0, 0)
        op_row.setSpacing(10)
        self.opacity_slider = QSlider(Qt.Horizontal)
        self.opacity_slider.setFixedWidth(140)
        self.opacity_slider.setRange(50, 100)
        self.opacity_slider.setTickInterval(10)
        self.opacity_slider.setTickPosition(QSlider.NoTicks)
        self.opacity_slider.setValue(self.config.window_opacity)
        self.opacity_slider.setAccessibleName("Window opacity")
        self.opacity_slider.setAccessibleDescription("Adjust the transparency of the search window")
        self.opacity_slider.valueChanged.connect(self._on_opacity_changed)
        self._opacity_value_label = QLabel(f"{self.config.window_opacity}%")
        self._opacity_value_label.setFixedWidth(38)
        self._opacity_value_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self._opacity_value_label.setStyleSheet(
            f"font-family: {ThemeMetrics.FONT_MONO}; font-size: 12px; color: {ThemeColors.TEXT_SECONDARY};"
        )
        op_row.addWidget(self.opacity_slider)
        op_row.addWidget(self._opacity_value_label)

        rows = [
            _make_setting_row("Always on top", "Keep launcher above other windows", self.always_on_top_check),
            _make_setting_row("Window opacity", "Keeps text crisp over bright wallpapers", op_wrap),
        ]
        outer.addWidget(_make_group_card(rows))
        outer.addStretch(1)

    def _preview_config(self) -> HaydarConfig:
        temp_config = copy.deepcopy(self.config)
        temp_config.window_opacity = self.opacity_slider.value()
        temp_config.always_on_top = self.always_on_top_check.isChecked()
        return temp_config

    def _on_opacity_changed(self, value: int) -> None:
        if hasattr(self, "_opacity_value_label"):
            self._opacity_value_label.setText(f"{value}%")
        self.config_changed.emit(self._preview_config())

    def _on_always_on_top_changed(self, _state: int) -> None:
        self.config_changed.emit(self._preview_config())

    # -- Advanced tab ------------------------------------------------------

    def _setup_advanced_tab(self) -> None:
        outer = QVBoxLayout(self.advanced_tab)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)
        scroll.setObjectName("settingsScroll")
        content = QWidget()

        inner = QVBoxLayout(content)
        inner.setContentsMargins(24, 20, 24, 16)
        inner.setSpacing(14)

        inner.addWidget(
            self._pane_header(
                "Advanced",
                "Manage the search index and choose how files are processed.",
            )
        )

        self.updates_check = ToggleSwitch(bool(self.config.update_check_interval_hours))
        self.updates_check.setAccessibleName("Check for updates at startup")
        inner.addWidget(_make_group_card([
            _make_setting_row("Check for updates at startup", "Checks GitHub once a day by default.", self.updates_check)
        ]))

        self.repair_button = QPushButton("Rebuild index")
        self.repair_button.setObjectName("secondaryButton")
        self.repair_button.clicked.connect(self.repair_requested.emit)
        self.health_label = QLabel()
        self.health_label.setWordWrap(True)
        self.health_label.setTextFormat(Qt.PlainText)
        self.health_label.setAccessibleName("Index health and last scan by folder")
        self.health_label.setTextInteractionFlags(Qt.TextSelectableByKeyboard | Qt.TextSelectableByMouse)
        self.health_label.setContentsMargins(0, 10, 0, 10)
        self.health_label.setStyleSheet(f"color: {ThemeColors.TEXT_SECONDARY}; font-size: 12px;")
        action_row = QWidget()
        actions = QHBoxLayout(action_row)
        actions.setContentsMargins(0, 10, 0, 10)
        actions.setSpacing(8)
        for label, callback in (("Retry scan", self.retry_requested.emit),
                                ("Open log", self.log_requested.emit),
                                ("Clear index...", self._confirm_clear)):
            button = QPushButton(label)
            button.setObjectName("secondaryButton")
            button.clicked.connect(callback)
            actions.addWidget(button)
        actions.addStretch()
        inner.addWidget(_make_group_card([
            _make_setting_row("Search index", "Rebuild using saved folders and settings.", self.repair_button),
            self.health_label,
            action_row,
        ]))

        self.model_edit = QLineEdit(self.config.embedding_model)
        self.model_edit.setFixedWidth(180)
        self.model_edit.setStyleSheet(f"font-family: {ThemeMetrics.FONT_MONO}; font-size: 12px;")
        self.model_edit.setAccessibleName("Embedding model")
        self.model_edit.setAccessibleDescription("The sentence-transformers model used for semantic search")

        chunk_wrap = QWidget()
        chunk_row = QHBoxLayout(chunk_wrap)
        chunk_row.setContentsMargins(0, 0, 0, 0)
        chunk_row.setSpacing(10)

        size_col = QVBoxLayout()
        size_col.setContentsMargins(0, 0, 0, 0)
        size_col.setSpacing(2)
        size_lbl = QLabel("Size (tokens)")
        size_lbl.setTextFormat(Qt.PlainText)
        size_lbl.setStyleSheet(f"color: {ThemeColors.TEXT_MUTED}; font-size: 10.5px; background: transparent;")
        self.chunk_size_spin = QSpinBox()
        self.chunk_size_spin.setRange(1, 2000)
        self.chunk_size_spin.setSingleStep(50)
        self.chunk_size_spin.setFixedWidth(92)
        self.chunk_size_spin.setStyleSheet(f"font-family: {ThemeMetrics.FONT_MONO};")
        self.chunk_size_spin.setValue(self.config.chunk_size)
        self.chunk_size_spin.setAccessibleName("Chunk size")
        self.chunk_size_spin.setAccessibleDescription("Number of tokens per indexed chunk")
        self.chunk_size_spin.setToolTip("Number of tokens per indexed chunk")
        size_col.addWidget(size_lbl)
        size_col.addWidget(self.chunk_size_spin)

        overlap_col = QVBoxLayout()
        overlap_col.setContentsMargins(0, 0, 0, 0)
        overlap_col.setSpacing(2)
        overlap_lbl = QLabel("Overlap (tokens)")
        overlap_lbl.setTextFormat(Qt.PlainText)
        overlap_lbl.setStyleSheet(f"color: {ThemeColors.TEXT_MUTED}; font-size: 10.5px; background: transparent;")
        self.chunk_overlap_spin = QSpinBox()
        self.chunk_overlap_spin.setRange(0, 200)
        self.chunk_overlap_spin.setSingleStep(10)
        self.chunk_overlap_spin.setFixedWidth(84)
        self.chunk_overlap_spin.setStyleSheet(f"font-family: {ThemeMetrics.FONT_MONO};")
        self.chunk_overlap_spin.setValue(self.config.chunk_overlap)
        self.chunk_overlap_spin.setAccessibleName("Chunk overlap")
        self.chunk_overlap_spin.setAccessibleDescription("Number of overlapping tokens between consecutive chunks")
        self.chunk_overlap_spin.setToolTip("Shared tokens between consecutive chunks so split sentences stay searchable")
        overlap_col.addWidget(overlap_lbl)
        overlap_col.addWidget(self.chunk_overlap_spin)

        chunk_row.addLayout(size_col)
        chunk_row.addLayout(overlap_col)

        self.overlap_error_label = QLabel("Overlap must be less than chunk size")
        self.overlap_error_label.setStyleSheet(f"color: {ThemeColors.ERROR}; font-size: 11px;")
        self.overlap_error_label.hide()

        self.ocr_status_label = QLabel("Checking...")
        self.ocr_status_label.setAccessibleName("OCR status")
        self.ocr_status_label.setAccessibleDescription("Image OCR readiness")
        self.ocr_status_label.setTextFormat(Qt.PlainText)
        self.ocr_status_label.setStyleSheet(f"color: {ThemeColors.TEXT_SECONDARY}; font-size: 12px;")

        self.ocr_install_btn = QPushButton("Install instructions")
        self.ocr_install_btn.setObjectName("secondaryButton")
        self.ocr_install_btn.setCursor(Qt.PointingHandCursor)
        self.ocr_install_btn.setAccessibleName("Install OCR instructions")
        self.ocr_install_btn.setAccessibleDescription("Show image OCR installation instructions")
        self.ocr_install_btn.clicked.connect(self._show_ocr_install_instructions)

        rows = [
            _make_setting_row(
                "Embedding model",
                "Changing models downloads the new model and rebuilds the index.",
                self.model_edit,
            ),
            _make_setting_row(
                "Text chunks",
                "Size sets the length of each chunk. Overlap repeats tokens between chunks. Changes rebuild the index.",
                chunk_wrap,
                extra_below=self.overlap_error_label,
            ),
            _make_setting_row(
                "Image text recognition (OCR)",
                "Make text in images searchable.",
                self.ocr_install_btn,
                extra_below=self.ocr_status_label,
            ),
        ]
        inner.addWidget(_make_group_card(rows))

        excl_lbl = QLabel("Excluded patterns")
        excl_lbl.setStyleSheet(f"color: {ThemeColors.TEXT_PRIMARY}; font-size: 13px; font-weight: 500;")
        inner.addWidget(excl_lbl)
        self.excluded_edit = QPlainTextEdit("\n".join(self.config.excluded_patterns))
        self.excluded_edit.setMaximumHeight(92)
        self.excluded_edit.setStyleSheet(f"font-family: {ThemeMetrics.FONT_MONO}; font-size: 12px;")
        self.excluded_edit.setAccessibleName("Excluded patterns")
        self.excluded_edit.setAccessibleDescription("Patterns for files and directories to ignore during indexing")
        inner.addWidget(self.excluded_edit)
        excl_hint = QLabel("Enter one folder name or pattern per line, such as node_modules or *.tmp.")
        excl_hint.setObjectName("sectionHint")
        inner.addWidget(excl_hint)

        inner.addStretch(1)
        scroll.setWidget(content)
        content.setAutoFillBackground(False)
        outer.addWidget(scroll)

    # -- What's New tab ----------------------------------------------------

    def _setup_whats_new_tab(self) -> None:
        layout = QVBoxLayout(self.whats_new_tab)
        layout.setContentsMargins(24, 20, 24, 16)
        layout.setSpacing(14)

        layout.addWidget(
            self._pane_header(
                "What's New",
                "See recent updates and changes in Haydar",
            )
        )

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)
        scroll.setStyleSheet(
            "QScrollArea { background: transparent; } "
            "QWidget#whatsNewContent { background: transparent; }"
        )

        self._whats_new_content = QWidget()
        self._whats_new_content.setObjectName("whatsNewContent")
        self._whats_new_layout = QVBoxLayout(self._whats_new_content)
        self._whats_new_layout.setContentsMargins(0, 0, 6, 0)
        self._whats_new_layout.setSpacing(8)
        self._hidden_version_entries: list[ChangelogEntry] = []
        self._whats_new_show_all_btn: QPushButton | None = None

        from haydar.changelog import find_changelog, parse_changelog

        path = find_changelog()
        versions = parse_changelog(path) if path is not None else []
        if not versions:
            self._add_changelog_unavailable()
        else:
            for entry in versions[:3]:
                self._whats_new_layout.addWidget(self._create_version_widget(entry))
            self._hidden_version_entries = versions[3:]
            if self._hidden_version_entries:
                self._whats_new_show_all_btn = QPushButton("Show all versions")
                self._whats_new_show_all_btn.setObjectName("secondaryButton")
                self._whats_new_show_all_btn.setAccessibleName("Show all changelog versions")
                self._whats_new_show_all_btn.clicked.connect(self._show_all_versions)
                self._whats_new_layout.addWidget(self._whats_new_show_all_btn, alignment=Qt.AlignLeft)
            self._whats_new_layout.addStretch()

        scroll.setWidget(self._whats_new_content)
        layout.addWidget(scroll, 1)

    def _add_changelog_unavailable(self) -> None:
        label = QLabel("Changelog not available.")
        label.setStyleSheet(f"color: {ThemeColors.TEXT_MUTED};")
        label.setTextFormat(Qt.PlainText)
        self._whats_new_layout.addWidget(label)
        self._whats_new_layout.addStretch()

    def _create_version_widget(self, entry: ChangelogEntry) -> QWidget:
        section_colors = {
            "Added": ThemeColors.POSITIVE,
            "Changed": ThemeColors.ACCENT_INK,
            "Fixed": ThemeColors.ERROR,
            "Removed": ThemeColors.TEXT_MUTED,
        }
        container = QFrame()
        container.setStyleSheet(
            f"QFrame {{ background: {ThemeColors.BG_PAGE}; border: 1px solid {ThemeColors.HAIRLINE_QSS}; border-radius: 10px; }}"
        )
        version_layout = QVBoxLayout(container)
        version_layout.setContentsMargins(16, 12, 16, 12)
        version_layout.setSpacing(4)
        ver = entry["version"]
        title_text = "Unreleased" if ver.lower() == "unreleased" else f"v{ver}  —  {entry['date'] or 'Unreleased'}"
        header = QLabel(title_text)
        header.setStyleSheet(
            f"font-family: {ThemeMetrics.FONT_MONO}; font-weight: 500; color: {ThemeColors.ACCENT_INK}; font-size: 12px; border: none;"
        )
        header.setTextFormat(Qt.PlainText)
        version_layout.addWidget(header)

        for section_name in SECTION_NAMES:
            items = entry["sections"][section_name]
            if not items:
                continue
            section_header = QLabel(section_name)
            section_header.setStyleSheet(
                f"color: {section_colors[section_name]}; font-size: 11px; font-weight: 500; border: none; margin-top: 4px;"
            )
            section_header.setTextFormat(Qt.PlainText)
            version_layout.addWidget(section_header)
            for item in items:
                item_label = QLabel(f"• {item}")
                item_label.setWordWrap(True)
                item_label.setTextFormat(Qt.PlainText)
                item_label.setStyleSheet(
                    f"color: {ThemeColors.TEXT_SECONDARY}; font-size: 12.5px; border: none;"
                )
                version_layout.addWidget(item_label)
        return container

    def _show_all_versions(self) -> None:
        if self._whats_new_show_all_btn is None:
            return
        for entry in self._hidden_version_entries:
            self._whats_new_layout.insertWidget(
                self._whats_new_layout.indexOf(self._whats_new_show_all_btn),
                self._create_version_widget(entry),
            )
        self._hidden_version_entries = []
        self._whats_new_show_all_btn.hide()

    # -- OCR ---------------------------------------------------------------

    def _start_ocr_check(self) -> None:
        thread = QThread()
        worker = _OcrDetectionWorker()
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.result.connect(self._set_ocr_status)
        worker.finished.connect(thread.quit, Qt.DirectConnection)
        worker.finished.connect(worker.deleteLater)
        thread.finished.connect(thread.deleteLater)
        job = (thread, worker)
        jobs = self._active_ocr_jobs
        thread.finished.connect(lambda job=job: jobs.discard(job))
        self._ocr_thread = thread
        self._ocr_worker = worker
        jobs.add(job)
        thread.start()

    @Slot(object)
    def _set_ocr_status(self, info: TesseractInfo) -> None:
        if info.status is TesseractStatus.FOUND:
            self.ocr_status_label.setText(f"Tesseract v{info.version} found; image OCR enabled")
            self.ocr_status_label.setStyleSheet(f"color: {ThemeColors.POSITIVE}; font-size: 12px;")
        elif info.status is TesseractStatus.PYTHON_PACKAGE_MISSING:
            self.ocr_status_label.setText("Python OCR adapter not installed")
            self.ocr_status_label.setStyleSheet(f"color: {ThemeColors.WARNING}; font-size: 12px;")
        elif info.status is TesseractStatus.NOT_FOUND:
            self.ocr_status_label.setText("Tesseract executable not found")
            self.ocr_status_label.setStyleSheet(f"color: {ThemeColors.WARNING}; font-size: 12px;")
        elif info.status is TesseractStatus.WRONG_VERSION:
            self.ocr_status_label.setText(f"Version {info.version} found (v4+ required)")
            self.ocr_status_label.setStyleSheet(f"color: {ThemeColors.WARNING}; font-size: 12px;")
        else:
            self.ocr_status_label.setText("Tesseract could not be verified; check logs")
            self.ocr_status_label.setStyleSheet(f"color: {ThemeColors.ERROR}; font-size: 12px;")

    @Slot()
    def _show_ocr_install_instructions(self) -> None:
        dialog = InfoModal(
            "Install OCR for image text search",
            get_install_instructions(),
            ok_label="Got it",
            icon_name="image",
            parent=self,
        )
        dialog.exec()

    # -- lifecycle / actions -----------------------------------------------

    def _warning(self, message: str):
        dialog = QMessageBox(self)
        dialog.setWindowTitle("Haydar Settings")
        dialog.setIcon(QMessageBox.Warning)
        dialog.setTextFormat(Qt.PlainText)
        dialog.setText(message)
        dialog.exec()

    def _confirm_clear(self):
        from haydar.config import HAYDAR_DIR

        dialog = QMessageBox(self)
        dialog.setWindowTitle("Clear index and quit Haydar?")
        dialog.setTextFormat(Qt.PlainText)
        dialog.setText(
            f"Delete all index generations and extracted text under {HAYDAR_DIR}? "
            "Haydar will quit. Settings, models, logs and original files stay in place. "
            "Start indexing again next time you open Haydar."
        )
        dialog.setStandardButtons(QMessageBox.Yes | QMessageBox.Cancel)
        dialog.setDefaultButton(QMessageBox.Cancel)
        if dialog.exec() == QMessageBox.Yes:
            self.clear_requested.emit()

    def refresh_health(self):
        from haydar.search.indexing_status import health_details

        self.health_label.setText("\n\n".join(health_details(self.config).splitlines()))

    def show_settings(self, tab_index: int = 0) -> None:
        self.refresh_health()
        self.tab_widget.setCurrentIndex(tab_index)
        self.show()
        self._entrance_anim = animate_window_fade_in(self, 1.0)
        self.raise_()

    def show_whats_new(self) -> None:
        self.show_settings(4)

    def _on_reset_defaults(self) -> None:
        modal = ConfirmModal(
            "Reset all settings?",
            "Restores default folders, hotkey, opacity, and search parameters",
            destructive_label="Reset defaults",
            keep_label="Cancel",
            severity="error",
            parent=self,
        )
        modal.exec()
        if not modal.confirmed_destructive:
            return
        defaults = HaydarConfig()
        self._pending_folders = list(defaults.folders)
        self._populate_folders_list()
        self.default_mode_combo.setCurrentIndex(1 if defaults.default_search_mode == "keyword" else 0)
        self.updates_check.setChecked(bool(defaults.update_check_interval_hours))
        self.hotkey_edit.setText(defaults.hotkey)
        self.hotkey_edit.setProperty("invalid", False)
        self.hotkey_edit.style().polish(self.hotkey_edit)
        self.hotkey_error_label.hide()
        self.debounce_spin.setValue(defaults.watcher_debounce_seconds)
        self.limit_spin.setValue(defaults.results_limit)
        self.opacity_slider.setValue(defaults.window_opacity)
        self.always_on_top_check.setChecked(defaults.always_on_top)
        self.model_edit.setText(defaults.embedding_model)
        self.chunk_size_spin.setValue(defaults.chunk_size)
        self.chunk_overlap_spin.setValue(defaults.chunk_overlap)
        self.overlap_error_label.hide()
        self.excluded_edit.setPlainText("\n".join(defaults.excluded_patterns))
        self._toast.show_message("Defaults restored (save to apply)", anchor=self)

    def _apply(self) -> None:
        from haydar.config import collapse_roots, valid_hotkey, validate_folder
        try:
            validated = collapse_roots([
                folder if folder in self.config.folders else validate_folder(folder)
                for folder in self._pending_folders
            ])
        except ValueError as exc:
            self._warning(str(exc))
            return

        hotkey = self.hotkey_edit.text().strip()
        if not valid_hotkey(hotkey):
            self.hotkey_edit.setProperty("invalid", True)
            self.hotkey_edit.style().unpolish(self.hotkey_edit)
            self.hotkey_edit.style().polish(self.hotkey_edit)
            self.hotkey_error_label.show()
            self.hotkey_edit.setAccessibleDescription(self.hotkey_error_label.text())
            self.tab_widget.setCurrentIndex(1)
            self.hotkey_edit.setFocus()
            return
        self.hotkey_edit.setProperty("invalid", False)
        self.hotkey_edit.style().unpolish(self.hotkey_edit)
        self.hotkey_edit.style().polish(self.hotkey_edit)
        self.hotkey_error_label.hide()
        self.hotkey_edit.setAccessibleDescription("Keyboard shortcut to show or hide the search window")

        if self.chunk_overlap_spin.value() >= self.chunk_size_spin.value():
            self.overlap_error_label.show()
            self.tab_widget.setCurrentIndex(3)
            return
        self.overlap_error_label.hide()

        needs_reindex = (
            self.config.embedding_model != self.model_edit.text().strip()
            or self.config.chunk_size != self.chunk_size_spin.value()
            or self.config.chunk_overlap != self.chunk_overlap_spin.value()
        )

        draft = copy.copy(self.config)
        self._pending_folders = validated
        draft.folders = list(validated)
        self._populate_folders_list()
        draft.default_search_mode = str(self.default_mode_combo.currentData() or "semantic")
        draft.hotkey = hotkey
        draft.update_check_interval_hours = (
            (self.config.update_check_interval_hours or 24.0) if self.updates_check.isChecked() else 0.0
        )
        draft.watcher_debounce_seconds = self.debounce_spin.value()
        draft.results_limit = self.limit_spin.value()
        draft.window_opacity = self.opacity_slider.value()
        draft.always_on_top = self.always_on_top_check.isChecked()
        draft.embedding_model = self.model_edit.text().strip()
        draft.chunk_size = self.chunk_size_spin.value()
        draft.chunk_overlap = self.chunk_overlap_spin.value()
        draft.excluded_patterns = [
            line.strip()
            for line in self.excluded_edit.toPlainText().splitlines()
            if line.strip()
        ]

        try:
            revision = SettingsRevision.capture(draft)
            self._needs_reindex = needs_reindex
            if self.managed_save:
                self.setEnabled(False)
                self.save_requested.emit(revision)
                return
            self.config.publish(revision)
        except (ConfigFormatError, OSError, RuntimeError, ValueError) as exc:
            self.finish_save(str(exc))
            return
        self.finish_save("")

    @Slot(str)
    def finish_save(self, error: str) -> None:
        self.setEnabled(True)
        if error:
            self._warning(error)
            return
        self.config_changed.emit(self.config)
        if self._needs_reindex:
            dialog = InfoModal(
                "Settings saved",
                "To apply these changes, open Settings, select Advanced and click Rebuild index.",
                ok_label="OK",
                icon_name="settings",
                parent=self,
            )
            dialog.exec()
            dialog.deleteLater()
        else:
            self._toast.show_message("Settings saved", anchor=self)

        self.hide()

    def _revert(self) -> None:
        self._pending_folders = list(self.config.folders)
        self._populate_folders_list()

        cur_mode = getattr(self.config, "default_search_mode", "semantic")
        self.default_mode_combo.setCurrentIndex(1 if cur_mode == "keyword" else 0)
        self.updates_check.setChecked(bool(self.config.update_check_interval_hours))
        self.hotkey_edit.setText(self.config.hotkey)
        self.hotkey_edit.setProperty("invalid", False)
        self.hotkey_edit.style().unpolish(self.hotkey_edit)
        self.hotkey_edit.style().polish(self.hotkey_edit)
        self.hotkey_error_label.hide()
        self.debounce_spin.setValue(self.config.watcher_debounce_seconds)
        self.limit_spin.setValue(self.config.results_limit)

        self.opacity_slider.setValue(self.config.window_opacity)
        self.always_on_top_check.setChecked(self.config.always_on_top)

        self.model_edit.setText(self.config.embedding_model)
        self.chunk_size_spin.setValue(self.config.chunk_size)
        self.chunk_overlap_spin.setValue(self.config.chunk_overlap)
        self.overlap_error_label.hide()
        self.excluded_edit.setPlainText("\n".join(self.config.excluded_patterns))

    def _on_cancel(self) -> None:
        if self._recording_hotkey:
            self._toggle_record_hotkey()
        self._revert()
        self.config_changed.emit(self.config)
        self.hide()

    # -- frameless drag ----------------------------------------------------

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
