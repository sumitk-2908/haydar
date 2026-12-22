"""Reusable atomic UI components matching docs/haydar-design-lab.html.

Provides:
- ToggleSwitch: 36x20 animated pill switch (compatible with QCheckBox API)
- KeycapBadge: mono bordered keycap hint (Ctrl+Space, Tab, Enter, Esc)
- StatusDot: 6px colored semantic indicator dot
- ToastNotification: bottom-center dark-ink floating pill with Cascade fade/slide
- ConfirmModal: frameless Warm Cobalt Split-Rail confirmation dialog
"""

from __future__ import annotations

from PySide6.QtCore import (
    Property,
    QPoint,
    QPropertyAnimation,
    QRectF,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import QColor, QKeyEvent, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QStyleOptionButton,
    QVBoxLayout,
    QWidget,
)

from haydar.ui.icons import icon_pixmap
from haydar.ui.motion import (
    TOAST_MS,
    TOGGLE_MS,
    animate_window_fade_in,
    cascade_curve,
    prefers_reduced_motion,
)
from haydar.ui.theme import ThemeColors, ThemeMetrics


class StatusDot(QWidget):
    """Crisp 6px circular indicator dot."""

    def __init__(self, color: str = ThemeColors.POSITIVE, size: int = 6, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._color = QColor(color)
        self.setFixedSize(size, size)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)

    def set_color(self, color: str) -> None:
        self._color = QColor(color)
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(Qt.NoPen)
        p.setBrush(self._color)
        p.drawEllipse(QRectF(0.0, 0.0, float(self.width()), float(self.height())))


class KeycapBadge(QLabel):
    """Monospace bordered keycap matching the design lab .kbd primitive."""

    def __init__(self, text: str, parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setTextFormat(Qt.PlainText)
        self.setAlignment(Qt.AlignCenter)
        self.setFixedHeight(20)
        self.setMinimumWidth(20)
        self.setStyleSheet(
            f"QLabel {{ "
            f"background-color: {ThemeColors.BG_CARD}; "
            f"color: {ThemeColors.TEXT_SECONDARY}; "
            f"border: 1px solid {ThemeColors.HAIRLINE_STRONG_QSS}; "
            f"border-radius: 4px; "
            f"font-family: {ThemeMetrics.FONT_MONO}; "
            f"font-size: 11px; "
            f"padding: 0px 5px; "
            f"}}"
        )


class ToggleSwitch(QWidget):
    """Animated 36×20 pill toggle switch (Dark ink when checked)."""

    toggled = Signal(bool)
    stateChanged = Signal(int)

    def __init__(self, checked: bool = False, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._checked = bool(checked)
        self._offset = 1.0 if self._checked else 0.0
        self.setFixedSize(36, 20)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.StrongFocus)
        self._anim: QPropertyAnimation | None = None

    def _get_offset(self) -> float:
        return self._offset

    def _set_offset(self, value: float) -> None:
        self._offset = max(0.0, min(1.0, float(value)))
        self.update()

    thumbOffset = Property(float, _get_offset, _set_offset)

    def isChecked(self) -> bool:
        return self._checked

    def setChecked(self, checked: bool) -> None:
        target = bool(checked)
        if target == self._checked:
            return
        self._checked = target
        self._animate_to(1.0 if target else 0.0)
        self.toggled.emit(target)
        self.stateChanged.emit(Qt.Checked.value if target else Qt.Unchecked.value)

    def toggle(self) -> None:
        self.setChecked(not self._checked)

    def _animate_to(self, end_value: float) -> None:
        if prefers_reduced_motion():
            self._set_offset(end_value)
            return
        if self._anim is not None:
            self._anim.stop()
        anim = QPropertyAnimation(self, b"thumbOffset", self)
        anim.setDuration(TOGGLE_MS)
        anim.setStartValue(self._offset)
        anim.setEndValue(end_value)
        anim.setEasingCurve(cascade_curve())
        anim.start()
        self._anim = anim

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton and self.rect().contains(event.pos()):
            self.toggle()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        if event.key() in (Qt.Key_Space, Qt.Key_Return, Qt.Key_Enter):
            self.toggle()
            event.accept()
            return
        super().keyPressEvent(event)

    def paintEvent(self, _event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        w, h = float(self.width()), float(self.height())
        rect = QRectF(0.5, 0.5, w - 1.0, h - 1.0)

        # Interpolate track & thumb between off (#ece6dc / #70665a) and on (#1f1b16 / #fdfbf7)
        t = self._offset
        off_bg, on_bg = QColor(ThemeColors.BG_RAISED), QColor(ThemeColors.PRIMARY_FILL)
        bg = QColor(
            round(off_bg.red() + (on_bg.red() - off_bg.red()) * t),
            round(off_bg.green() + (on_bg.green() - off_bg.green()) * t),
            round(off_bg.blue() + (on_bg.blue() - off_bg.blue()) * t),
        )
        border = QColor(ThemeColors.PRIMARY_FILL) if t > 0.5 else QColor(31, 27, 22, 46)
        p.setBrush(bg)
        p.setPen(QPen(border, 1.0))
        p.drawRoundedRect(rect, 10.0, 10.0)

        if self.hasFocus():
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(QColor(ThemeColors.ACCENT), 1.5))
            p.drawRoundedRect(rect.adjusted(-1.0, -1.0, 1.0, 1.0), 11.0, 11.0)

        off_th, on_th = QColor(ThemeColors.TEXT_MUTED), QColor(ThemeColors.PRIMARY_INK)
        thumb_color = QColor(
            round(off_th.red() + (on_th.red() - off_th.red()) * t),
            round(off_th.green() + (on_th.green() - off_th.green()) * t),
            round(off_th.blue() + (on_th.blue() - off_th.blue()) * t),
        )
        tx = 3.0 + 16.0 * t
        p.setPen(Qt.NoPen)
        p.setBrush(thumb_color)
        p.drawEllipse(QRectF(tx, 3.0, 14.0, 14.0))


class ToastNotification(QLabel):
    """Floating Dark-ink pill toast with 160ms Cascade fade & auto-dismiss."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setTextFormat(Qt.PlainText)
        self.setAlignment(Qt.AlignCenter)
        self.setAccessibleName("Notification")
        self.setWindowFlags(Qt.ToolTip | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setStyleSheet(
            f"QLabel {{ "
            f"background-color: {ThemeColors.PRIMARY_FILL}; "
            f"color: {ThemeColors.PRIMARY_INK}; "
            f"border-radius: 8px; "
            f"padding: 8px 14px; "
            f"font-size: 12px; "
            f"font-weight: 500; "
            f"}}"
        )
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.hide)
        self._anim = None
        self.hide()

    def show_message(self, message: str, anchor: QWidget | None = None, duration_ms: int = 1700) -> None:
        self.setText(message)
        self.setAccessibleDescription(message)
        self.adjustSize()
        target = anchor or self.parentWidget()
        if target is not None:
            geo = target.frameGeometry()
            x = geo.left() + (geo.width() - self.width()) // 2
            y = geo.bottom() - self.height() - 18
            self.move(x, y)
        self.show()
        self._anim = animate_window_fade_in(self, 1.0, duration_ms=TOAST_MS, rise_px=8)
        self._timer.start(duration_ms)


class ConfirmModal(QDialog):
    """Custom frameless Warm Cobalt confirmation dialog matching design lab."""

    def __init__(
        self,
        title: str,
        body: str,
        *,
        destructive_label: str,
        keep_label: str,
        severity: str = "warning",  # "warning" | "error"
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setModal(True)
        self.setWindowFlags(Qt.Dialog | Qt.FramelessWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setFixedWidth(440)
        self.confirmed_destructive = False
        self._entrance_anim = None

        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 16, 16, 16)

        card = QFrame()
        card.setObjectName("confirmCard")
        shadow = QGraphicsDropShadowEffect(card)
        shadow.setBlurRadius(28)
        shadow.setColor(QColor(*ThemeColors.SHADOW_COLOR))
        shadow.setOffset(0, 8)
        card.setGraphicsEffect(shadow)
        card.setStyleSheet(
            f"""
            QFrame#confirmCard {{
                background-color: {ThemeColors.BG_CARD};
                border: 1px solid {ThemeColors.HAIRLINE_STRONG_QSS};
                border-radius: 16px;
            }}
            QFrame#confirmFooter {{
                background-color: {ThemeColors.BG_DEEP};
                border-top: 1px solid {ThemeColors.HAIRLINE_QSS};
                border-bottom-left-radius: 16px;
                border-bottom-right-radius: 16px;
            }}
            QPushButton#primaryBtn {{
                background-color: {ThemeColors.PRIMARY_FILL};
                color: {ThemeColors.PRIMARY_INK};
                border: 1px solid {ThemeColors.PRIMARY_FILL};
                border-radius: 6px;
                padding: 6px 14px;
                font-size: 12px;
                font-weight: 500;
            }}
            QPushButton#primaryBtn:hover {{
                background-color: {ThemeColors.PRIMARY_FILL_HOVER};
            }}
            QPushButton#dangerOutlineBtn {{
                background-color: {ThemeColors.BG_CARD};
                color: {ThemeColors.ERROR};
                border: 1px solid {ThemeColors.ERROR};
                border-radius: 6px;
                padding: 6px 14px;
                font-size: 12px;
                font-weight: 500;
            }}
            QPushButton#dangerOutlineBtn:hover {{
                background-color: {ThemeColors.ERROR_SOFT};
            }}
            """
        )

        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(0, 0, 0, 0)
        card_layout.setSpacing(0)

        body_box = QWidget()
        body_layout = QVBoxLayout(body_box)
        body_layout.setContentsMargins(24, 20, 24, 20)
        body_layout.setSpacing(8)

        head_row = QHBoxLayout()
        head_row.setSpacing(10)
        icon_color = ThemeColors.ERROR if severity == "error" else ThemeColors.WARNING
        ico = QLabel()
        ico.setPixmap(icon_pixmap("error", icon_color, size=18))
        ico.setFixedSize(18, 18)
        title_lbl = QLabel(title)
        title_lbl.setTextFormat(Qt.PlainText)
        title_lbl.setStyleSheet(
            f"color: {ThemeColors.TEXT_PRIMARY}; font-size: 16px; font-weight: 500; background: transparent;"
        )
        head_row.addWidget(ico)
        head_row.addWidget(title_lbl, 1)
        body_layout.addLayout(head_row)

        body_lbl = QLabel(body)
        body_lbl.setTextFormat(Qt.PlainText)
        body_lbl.setWordWrap(True)
        body_lbl.setStyleSheet(
            f"color: {ThemeColors.TEXT_SECONDARY}; font-size: 13px; background: transparent;"
        )
        body_layout.addWidget(body_lbl)
        card_layout.addWidget(body_box)

        footer = QFrame()
        footer.setObjectName("confirmFooter")
        foot_layout = QHBoxLayout(footer)
        foot_layout.setContentsMargins(24, 12, 24, 12)
        foot_layout.setSpacing(8)
        foot_layout.addStretch(1)

        self.destructive_btn = QPushButton(destructive_label)
        self.destructive_btn.setObjectName("dangerOutlineBtn")
        self.destructive_btn.setCursor(Qt.PointingHandCursor)
        self.destructive_btn.setAccessibleName(destructive_label)
        self.destructive_btn.clicked.connect(self._accept_destructive)

        self.keep_btn = QPushButton(keep_label)
        self.keep_btn.setObjectName("primaryBtn")
        self.keep_btn.setCursor(Qt.PointingHandCursor)
        self.keep_btn.setDefault(True)
        self.keep_btn.setAccessibleName(keep_label)
        self.keep_btn.clicked.connect(self.reject)

        foot_layout.addWidget(self.destructive_btn)
        foot_layout.addWidget(self.keep_btn)
        card_layout.addWidget(footer)

        outer.addWidget(card)
        QWidget.setTabOrder(self.keep_btn, self.destructive_btn)

    def _accept_destructive(self) -> None:
        self.confirmed_destructive = True
        self.accept()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if self.parentWidget() is not None:
            pg = self.parentWidget().frameGeometry()
            x = pg.left() + (pg.width() - self.width()) // 2
            y = pg.top() + (pg.height() - self.height()) // 2
            self.move(QPoint(x, y))
        self._entrance_anim = animate_window_fade_in(self, 1.0)


class MonoCheckBox(QCheckBox):
    """QCheckBox with a crisp QPainter-drawn dark-ink box and white checkmark.

    Avoids external SVG/PNG assets while staying razor-sharp at 100-200% DPI.
    """

    def paintEvent(self, _event) -> None:  # noqa: N802
        option = QStyleOptionButton()
        self.initStyleOption(option)

        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)

        box_size = 15.0
        box_y = (float(self.height()) - box_size) * 0.5
        box_rect = QRectF(0.5, box_y, box_size, box_size)

        checked = self.isChecked()
        if checked:
            p.setBrush(QColor(ThemeColors.PRIMARY_FILL))
            p.setPen(QPen(QColor(ThemeColors.PRIMARY_FILL), 1.0))
        else:
            p.setBrush(QColor(ThemeColors.BG_INPUT))
            border_color = (
                QColor(ThemeColors.ACCENT)
                if self.hasFocus()
                else QColor(31, 27, 22, 46)
            )
            p.setPen(QPen(border_color, 1.5 if self.hasFocus() else 1.0))
        p.drawRoundedRect(box_rect, 4.0, 4.0)

        if checked and self.hasFocus():
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(QColor(ThemeColors.ACCENT), 1.5))
            p.drawRoundedRect(box_rect.adjusted(-1.5, -1.5, 1.5, 1.5), 5.0, 5.0)

        if checked:
            # Draw vector checkmark directly for razor-sharp strokes at every DPR.
            cx, cy = box_rect.center().x(), box_rect.center().y()
            check = QPainterPath()
            check.moveTo(cx - 3.6, cy + 0.1)
            check.lineTo(cx - 1.1, cy + 2.7)
            check.lineTo(cx + 3.8, cy - 2.6)
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(QColor(ThemeColors.PRIMARY_INK), 1.85, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            p.drawPath(check)

        text = self.text()
        if text:
            text_rect = QRectF(box_size + 9.0, 0.0, float(self.width()) - box_size - 9.0, float(self.height()))
            p.setPen(QColor(ThemeColors.TEXT_PRIMARY if self.isEnabled() else ThemeColors.TEXT_MUTED))
            p.setFont(self.font())
            p.drawText(text_rect, Qt.AlignVCenter | Qt.AlignLeft | Qt.TextSingleLine, text)


class InfoModal(QDialog):
    """Readable Warm Cobalt informational modal matching ConfirmModal."""

    def __init__(
        self,
        title: str,
        body: str,
        *,
        ok_label: str = "Got it",
        icon_name: str = "doc",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setModal(True)
        self.setWindowFlags(Qt.Dialog | Qt.FramelessWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setFixedWidth(580)
        self._entrance_anim = None

        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 16, 16, 16)

        card = QFrame()
        card.setObjectName("infoCard")
        shadow = QGraphicsDropShadowEffect(card)
        shadow.setBlurRadius(28)
        shadow.setColor(QColor(*ThemeColors.SHADOW_COLOR))
        shadow.setOffset(0, 8)
        card.setGraphicsEffect(shadow)
        card.setStyleSheet(
            f"""
            QFrame#infoCard {{
                background-color: {ThemeColors.BG_CARD};
                border: 1px solid {ThemeColors.HAIRLINE_STRONG_QSS};
                border-radius: 16px;
            }}
            QFrame#infoFooter {{
                background-color: {ThemeColors.BG_DEEP};
                border-top: 1px solid {ThemeColors.HAIRLINE_QSS};
                border-bottom-left-radius: 16px;
                border-bottom-right-radius: 16px;
            }}
            QPushButton#primaryBtn {{
                background-color: {ThemeColors.PRIMARY_FILL};
                color: {ThemeColors.PRIMARY_INK};
                border: 1px solid {ThemeColors.PRIMARY_FILL};
                border-radius: 6px;
                padding: 0px 16px;
                min-height: 30px;
                font-size: 12.5px;
                font-weight: 500;
            }}
            QPushButton#primaryBtn:hover {{
                background-color: {ThemeColors.PRIMARY_FILL_HOVER};
            }}
            QPushButton#primaryBtn:focus {{
                border: 2px solid {ThemeColors.ACCENT};
            }}
            """
        )

        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(0, 0, 0, 0)
        card_layout.setSpacing(0)

        body_box = QWidget()
        body_layout = QVBoxLayout(body_box)
        body_layout.setContentsMargins(24, 22, 24, 20)
        body_layout.setSpacing(14)

        head_row = QHBoxLayout()
        head_row.setSpacing(10)
        ico_box = QLabel()
        ico_box.setFixedSize(32, 32)
        ico_box.setAlignment(Qt.AlignCenter)
        ico_box.setStyleSheet(
            f"background: {ThemeColors.BG_PAGE}; border: 1px solid {ThemeColors.HAIRLINE_QSS}; border-radius: 8px;"
        )
        ico_box.setPixmap(icon_pixmap(icon_name, ThemeColors.TEXT_PRIMARY, size=16))

        title_lbl = QLabel(title)
        title_lbl.setTextFormat(Qt.PlainText)
        title_lbl.setStyleSheet(
            f"color: {ThemeColors.TEXT_PRIMARY}; font-size: 16px; font-weight: 500; background: transparent;"
        )
        head_row.addWidget(ico_box)
        head_row.addWidget(title_lbl, 1)
        body_layout.addLayout(head_row)

        # Render each paragraph cleanly with subtle recessed styling for commands/URLs.
        self._body_text = body
        self._body_label = QLabel(body)
        self._body_label.setTextFormat(Qt.PlainText)
        self._body_label.setWordWrap(True)
        self._body_label.setVisible(False)
        body_layout.addWidget(self._body_label)

        steps_card = QFrame()
        steps_card.setStyleSheet(
            f"QFrame {{ background: {ThemeColors.BG_PAGE}; "
            f"border: 1px solid {ThemeColors.HAIRLINE_QSS}; border-radius: 10px; }}"
        )
        steps_layout = QVBoxLayout(steps_card)
        steps_layout.setContentsMargins(16, 14, 16, 14)
        steps_layout.setSpacing(10)

        for block in [b.strip() for b in body.split("\n\n") if b.strip()]:
            lines = block.splitlines()
            para_col = QVBoxLayout()
            para_col.setContentsMargins(0, 0, 0, 0)
            para_col.setSpacing(4)
            for idx, line in enumerate(lines):
                lbl = QLabel(line)
                lbl.setTextFormat(Qt.PlainText)
                lbl.setWordWrap(True)
                lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
                is_heading = idx == 0 and line.startswith("Step ")
                is_cmd = (
                    line.startswith('"C:\\')
                    or line.startswith("https://")
                    or line.startswith("C:\\")
                )
                if is_heading:
                    lbl.setStyleSheet(
                        f"color: {ThemeColors.TEXT_PRIMARY}; font-size: 13px; "
                        "font-weight: 500; border: none; background: transparent;"
                    )
                elif is_cmd:
                    lbl.setStyleSheet(
                        f"color: {ThemeColors.ACCENT_INK}; background: {ThemeColors.BG_DEEP}; "
                        f"border: 1px solid {ThemeColors.HAIRLINE_QSS}; border-radius: 6px; "
                        f"font-family: {ThemeMetrics.FONT_MONO}; font-size: 11.5px; padding: 6px 10px;"
                    )
                else:
                    lbl.setStyleSheet(
                        f"color: {ThemeColors.TEXT_SECONDARY}; font-size: 12.5px; "
                        "border: none; background: transparent;"
                    )
                para_col.addWidget(lbl)
            steps_layout.addLayout(para_col)

        body_layout.addWidget(steps_card)
        card_layout.addWidget(body_box)

        footer = QFrame()
        footer.setObjectName("infoFooter")
        foot_layout = QHBoxLayout(footer)
        foot_layout.setContentsMargins(24, 12, 24, 12)
        foot_layout.addStretch(1)

        self.ok_btn = QPushButton(ok_label)
        self.ok_btn.setObjectName("primaryBtn")
        self.ok_btn.setCursor(Qt.PointingHandCursor)
        self.ok_btn.setDefault(True)
        self.ok_btn.setAccessibleName(ok_label)
        self.ok_btn.clicked.connect(self.accept)
        foot_layout.addWidget(self.ok_btn)
        card_layout.addWidget(footer)

        outer.addWidget(card)

    def text(self) -> str:
        return self._body_label.text()

    def textFormat(self) -> Qt.TextFormat:
        return self._body_label.textFormat()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if self.parentWidget() is not None:
            pg = self.parentWidget().frameGeometry()
            x = pg.left() + (pg.width() - self.width()) // 2
            y = pg.top() + (pg.height() - self.height()) // 2
            self.move(QPoint(x, y))
        self._entrance_anim = animate_window_fade_in(self, 1.0)

