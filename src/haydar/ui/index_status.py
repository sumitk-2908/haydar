"""Unified IndexStatusBand card matching docs/haydar-design-lab.html.

Full-width rounded band (`#fdfbf7`, `10px` radius, `min-height: 48px`) with a
3px state-colored progress rail integrated directly along the bottom edge of
the card. Search and settings stay usable in every indexing state.
"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from haydar.search.indexing_status import (
    IndexSnapshot,
    JobKind,
    JobOutcome,
    JobPhase,
    deferred_message,
    describe,
)
from haydar.ui.components import StatusDot
from haydar.ui.theme import ThemeColors, ThemeMetrics

_MIN_BUTTON = 24


class IndexStatusBand(QFrame):
    """Presentation and user commands for background indexing."""

    pause_requested = Signal()
    resume_requested = Signal()
    cancel_requested = Signal()
    retry_requested = Signal()
    rescan_requested = Signal()
    install_ocr_requested = Signal()
    view_log_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("indexStatusBand")
        self._snapshot: IndexSnapshot | None = None
        self._resumed = False
        self._awaiting: str | None = None

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        main_row = QWidget()
        main_row.setMinimumHeight(48)
        layout = QHBoxLayout(main_row)
        layout.setContentsMargins(14, 8, 14, 8)
        layout.setSpacing(8)

        self._dot = StatusDot(ThemeColors.ACCENT, size=6, parent=main_row)
        layout.addWidget(self._dot)

        self.title_label = QLabel("")
        self.title_label.setTextFormat(Qt.PlainText)
        self.title_label.setStyleSheet(
            f"color: {ThemeColors.TEXT_PRIMARY}; font-size: 13px; font-weight: 500; border: none; background: transparent;"
        )
        layout.addWidget(self.title_label)

        self.message_label = QLabel()
        self.message_label.setTextFormat(Qt.PlainText)
        self.message_label.setWordWrap(True)
        self.message_label.setStyleSheet(
            f"color: {ThemeColors.TEXT_MUTED}; font-family: {ThemeMetrics.FONT_MONO}; "
            "font-size: 11.5px; border: none; background: transparent;"
        )
        self.message_label.setAccessibleName("Background indexing status")
        layout.addWidget(self.message_label, 1)

        self.pause_button = self._make_button(
            "Pause", "Pause indexing", "Pause background indexing", role="secondary"
        )
        self.pause_button.clicked.connect(self._on_pause)
        self.resume_button = self._make_button(
            "Resume", "Resume indexing", "Resume background indexing", role="primary"
        )
        self.resume_button.clicked.connect(self._on_resume)
        self.cancel_button = self._make_button(
            "Cancel", "Cancel indexing", "Stop indexing; indexed files stay searchable", role="ghost"
        )
        self.cancel_button.clicked.connect(self._on_cancel)
        self.retry_button = self._make_button(
            "Retry", "Retry indexing", "Try background indexing again", role="secondary"
        )
        self.retry_button.clicked.connect(self.retry_requested.emit)
        self.log_button = self._make_button(
            "Log", "View log", "Open the Haydar log file", role="ghost"
        )
        self.log_button.clicked.connect(self.view_log_requested.emit)
        self.rescan_button = self._make_button(
            "Rescan", "Rescan folders", "Check indexed folders for changes", role="ghost"
        )
        self.rescan_button.clicked.connect(self.rescan_requested.emit)
        self.ocr_button = self._make_button(
            "Install OCR", "Install OCR", "Install image text recognition", role="secondary"
        )
        self.ocr_button.clicked.connect(self.install_ocr_requested.emit)

        for button in self._all_buttons():
            layout.addWidget(button)
            button.hide()

        outer.addWidget(main_row)

        # Integrated 3px progress rail directly along the bottom inside the band card.
        self.progress = QProgressBar(self)
        self.progress.setFixedHeight(3)
        self.progress.setTextVisible(False)
        self.progress.setAccessibleName("Indexing progress")
        outer.addWidget(self.progress)

        self._apply_surface("active")
        self.hide()

    def _apply_surface(self, tone: str) -> None:
        if tone == "error":
            border = ThemeColors.ERROR_BORDER_QSS
            dot = ThemeColors.ERROR
            title_color = ThemeColors.ERROR
            fill = ThemeColors.ERROR
        elif tone == "paused":
            border = ThemeColors.HAIRLINE_STRONG_QSS
            dot = ThemeColors.WARNING
            title_color = ThemeColors.TEXT_PRIMARY
            fill = ThemeColors.WARNING
        elif tone == "done":
            border = ThemeColors.HAIRLINE_STRONG_QSS
            dot = ThemeColors.POSITIVE
            title_color = ThemeColors.TEXT_PRIMARY
            fill = ThemeColors.POSITIVE
        else:
            border = ThemeColors.HAIRLINE_STRONG_QSS
            dot = ThemeColors.ACCENT
            title_color = ThemeColors.TEXT_PRIMARY
            fill = ThemeColors.ACCENT

        self.setStyleSheet(
            f"QFrame#indexStatusBand {{ background: {ThemeColors.BG_CARD}; "
            f"border: 1px solid {border}; border-radius: 10px; }}"
        )
        self._dot.set_color(dot)
        self.title_label.setStyleSheet(
            f"color: {title_color}; font-size: 13px; font-weight: 500; border: none; background: transparent;"
        )
        self.progress.setStyleSheet(
            f"QProgressBar {{ background: {ThemeColors.BG_RAISED}; border: none; "
            f"border-bottom-left-radius: 9px; border-bottom-right-radius: 9px; }} "
            f"QProgressBar::chunk {{ background: {fill}; "
            f"border-bottom-left-radius: 9px; border-bottom-right-radius: 9px; }}"
        )

    def _make_button(self, text: str, name: str, description: str, *, role: str = "secondary") -> QPushButton:
        button = QPushButton(text)
        button.setMinimumSize(_MIN_BUTTON, 28)
        button.setCursor(Qt.PointingHandCursor)
        button.setToolTip(description)
        button.setAccessibleName(name)
        button.setAccessibleDescription(description)
        if role == "primary":
            button.setStyleSheet(
                f"QPushButton {{ background: {ThemeColors.PRIMARY_FILL}; border: 1px solid {ThemeColors.PRIMARY_FILL}; "
                f"border-radius: 6px; padding: 0px 12px; color: {ThemeColors.PRIMARY_INK}; font-size: 12px; font-weight: 500; }} "
                f"QPushButton:hover {{ background: {ThemeColors.PRIMARY_FILL_HOVER}; }} "
                f"QPushButton:focus {{ border: 2px solid {ThemeColors.ACCENT}; }} "
                f"QPushButton:disabled {{ background: {ThemeColors.BG_RAISED}; color: {ThemeColors.TEXT_MUTED}; border-color: transparent; }}"
            )
        elif role == "ghost":
            button.setStyleSheet(
                f"QPushButton {{ background: transparent; border: 1px solid transparent; "
                f"border-radius: 6px; padding: 0px 10px; color: {ThemeColors.TEXT_SECONDARY}; font-size: 12px; font-weight: 500; }} "
                f"QPushButton:hover {{ background: {ThemeColors.BG_HOVER}; color: {ThemeColors.TEXT_PRIMARY}; }} "
                f"QPushButton:focus {{ border: 2px solid {ThemeColors.ACCENT}; }} "
                f"QPushButton:disabled {{ color: {ThemeColors.TEXT_MUTED}; }}"
            )
        else:
            button.setStyleSheet(
                f"QPushButton {{ background: {ThemeColors.BG_CARD}; border: 1px solid {ThemeColors.HAIRLINE_STRONG_QSS}; "
                f"border-radius: 6px; padding: 0px 12px; color: {ThemeColors.TEXT_PRIMARY}; font-size: 12px; font-weight: 500; }} "
                f"QPushButton:hover {{ background: {ThemeColors.BG_RAISED}; }} "
                f"QPushButton:focus {{ border: 2px solid {ThemeColors.ACCENT}; }} "
                f"QPushButton:disabled {{ color: {ThemeColors.TEXT_MUTED}; }}"
            )
        return button

    def _all_buttons(self) -> tuple[QPushButton, ...]:
        return (
            self.pause_button,
            self.resume_button,
            self.cancel_button,
            self.retry_button,
            self.log_button,
            self.rescan_button,
            self.ocr_button,
        )

    def _on_pause(self) -> None:
        self._awaiting = "pause"
        self.pause_button.setEnabled(False)
        self.pause_requested.emit()

    def _on_resume(self) -> None:
        self._awaiting = "resume"
        self.resume_button.setEnabled(False)
        self._resumed = True
        self.resume_requested.emit()

    def _on_cancel(self) -> None:
        self._awaiting = "cancel"
        self.cancel_button.setEnabled(False)
        self.cancel_requested.emit()

    def update_snapshot(self, snapshot: IndexSnapshot) -> None:
        """Render a job snapshot. Never disables search or settings."""
        self._snapshot = snapshot
        message = describe(snapshot, resumed=self._resumed and snapshot.outcome is None)

        outcome = snapshot.outcome
        active = outcome is None
        is_error = outcome is JobOutcome.FAILED
        is_paused = outcome in (JobOutcome.PAUSED, JobOutcome.CANCELLED)
        is_done = outcome is JobOutcome.COMPLETE

        if is_error:
            tone, title = "error", "Indexing error"
        elif is_paused:
            tone, title = "paused", "Indexing paused"
        elif is_done:
            tone, title = "done", "Index up to date"
        else:
            tone, title = "active", "Indexing files"

        self._apply_surface(tone)
        self.title_label.setText(title)
        self.title_label.setAccessibleName(title)

        if snapshot.ocr_deferred > 0 and snapshot.kind is not JobKind.OCR_BACKFILL:
            message = f"{message} {deferred_message(snapshot.ocr_deferred)}"
        self.message_label.setText(message)
        self.message_label.setAccessibleDescription(message)

        self.progress.show()
        if active:
            if snapshot.has_stable_total:
                total = snapshot.discovered + snapshot.skipped_unchanged
                done = snapshot.examined + snapshot.skipped_unchanged
                self.progress.setRange(0, max(total, 1))
                self.progress.setValue(min(done, max(total, 1)))
            else:
                self.progress.setRange(0, 0)
        elif is_paused and snapshot.has_stable_total:
            total = snapshot.discovered + snapshot.skipped_unchanged
            done = snapshot.examined + snapshot.skipped_unchanged
            self.progress.setRange(0, max(total, 1))
            self.progress.setValue(min(done, max(total, 1)))
        else:
            self.progress.setRange(0, 100)
            self.progress.setValue(100)

        pausing = snapshot.phase in (JobPhase.PAUSING, JobPhase.CANCELLING)
        self._set_visible(
            pause=active and not pausing,
            resume=is_paused,
            cancel=active,
            retry=is_error,
            log=is_error,
            rescan=is_done,
            ocr=snapshot.ocr_deferred > 0 and snapshot.kind is not JobKind.OCR_BACKFILL,
        )

        if outcome is not None or pausing:
            self._awaiting = None
        if outcome is not None:
            self._resumed = False

        for button in self._all_buttons():
            if button.isVisible():
                button.setEnabled(True)
        if self._awaiting == "pause":
            self.pause_button.setEnabled(False)
        elif self._awaiting == "cancel":
            self.cancel_button.setEnabled(False)

        self.show()

    def _set_visible(
        self,
        *,
        pause: bool,
        resume: bool,
        cancel: bool,
        retry: bool,
        log: bool,
        rescan: bool,
        ocr: bool,
    ) -> None:
        self.pause_button.setVisible(pause)
        self.resume_button.setVisible(resume)
        self.cancel_button.setVisible(cancel)
        self.retry_button.setVisible(retry)
        self.log_button.setVisible(log)
        self.rescan_button.setVisible(rescan)
        self.ocr_button.setVisible(ocr)

    def show_message(self, message: str) -> None:
        """Show a plain status strip with no controls (used for setup / OCR handoff)."""
        self._apply_surface("active")
        self.title_label.setText("")
        self.message_label.setText(message)
        self.message_label.setAccessibleDescription(message)
        self.progress.hide()
        self._set_visible(
            pause=False, resume=False, cancel=False, retry=False, log=False, rescan=False, ocr=False
        )
        self.show()

    def collapse(self) -> None:
        """Hide the band once a completed state has been shown briefly."""
        self.hide()
