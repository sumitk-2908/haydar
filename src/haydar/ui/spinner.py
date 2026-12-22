"""Pure-QPainter Mono Nodes vector indicators for Haydar (Warm Cobalt, design-lab parity).

Zero radial glows, zero rainbow gradients, zero pulsing diamonds. Uses logical
pixels and delta-timed rendering capped at 60 FPS; respects Windows reduced-motion
and stops timers immediately when hidden, paused, done, or in error state.
"""

from __future__ import annotations

import math

from PySide6.QtCore import QElapsedTimer, QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QWidget

from haydar.ui.motion import prefers_reduced_motion
from haydar.ui.theme import ThemeColors

_FRAME_INTERVAL_MS = 16  # 60 FPS delta-timed
_ORBIT_PERIOD_MS = 1100.0  # matches design-lab arcSpin 1100ms


class HaydarSpinner(QWidget):
    """Mono Nodes orbital arc + pin node inside a 40×40 rounded header mark."""

    def __init__(self, size: int = 40, parent: QWidget | None = None, *, framed: bool = True) -> None:
        super().__init__(parent)
        self._size = size
        self._framed = framed
        self._state = "active"  # "active" | "done" | "paused" | "error"
        self._elapsed = QElapsedTimer()
        self.setFixedSize(size, size)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self._timer = QTimer(self)
        self._timer.setInterval(_FRAME_INTERVAL_MS)
        self._timer.timeout.connect(self.update)

    def _should_animate(self) -> bool:
        return self._state == "active" and not prefers_reduced_motion()

    def set_state(self, state: str) -> None:
        """Switch visual mode between active, done, paused, and error."""
        self._state = state
        if self._should_animate() and self.isVisible():
            self._elapsed.start()
            self._timer.start()
        else:
            self._timer.stop()
        self.update()

    def start(self) -> None:
        if self._should_animate() and not self._timer.isActive():
            self._elapsed.start()
            self._timer.start()

    def stop(self) -> None:
        self._timer.stop()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if self._should_animate():
            self._elapsed.start()
            self._timer.start()

    def hideEvent(self, event) -> None:  # noqa: N802
        self._timer.stop()
        super().hideEvent(event)

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)

        w = float(self.width())
        h = float(self.height())
        cx, cy = w * 0.5, h * 0.5

        if self._framed:
            frame_rect = QRectF(0.5, 0.5, w - 1.0, h - 1.0)
            frame_colors = {
                "active": (QColor(ThemeColors.BG_PAGE), QColor(31, 27, 22, 46)),
                "done": (QColor(22, 124, 70, 26), QColor(22, 124, 70, 77)),
                "paused": (QColor(148, 96, 6, 26), QColor(148, 96, 6, 77)),
                "error": (QColor(196, 43, 49, 20), QColor(196, 43, 49, 77)),
            }
            bg, border = frame_colors.get(
                self._state, (QColor(ThemeColors.BG_PAGE), QColor(31, 27, 22, 46))
            )
            painter.setBrush(bg)
            painter.setPen(QPen(border, 1.0))
            painter.drawRoundedRect(frame_rect, 8.0, 8.0)

        radius = min(w, h) * (0.28 if self._framed else 0.36)
        ring_rect = QRectF(cx - radius, cy - radius, radius * 2.0, radius * 2.0)
        stroke_w = max(1.35, min(w, h) * 0.036)

        if self._state == "active":
            track_color = QColor(ThemeColors.TEXT_PRIMARY)
            track_color.setAlphaF(0.16)
            painter.setPen(QPen(track_color, stroke_w))
            painter.setBrush(Qt.NoBrush)
            painter.drawEllipse(ring_rect)

            elapsed_ms = float(self._elapsed.elapsed()) if self._elapsed.isValid() and not prefers_reduced_motion() else 0.0
            frac = (elapsed_ms % _ORBIT_PERIOD_MS) / _ORBIT_PERIOD_MS
            start_deg = 90.0 - frac * 360.0

            accent = QColor(ThemeColors.ACCENT)
            painter.setPen(QPen(accent, stroke_w, Qt.SolidLine, Qt.FlatCap))
            painter.drawArc(ring_rect, int(start_deg * 16), -110 * 16)

            head_rad = math.radians(start_deg - 110.0)
            px = cx + math.cos(head_rad) * radius
            py = cy - math.sin(head_rad) * radius
            pin_r = max(1.8, stroke_w * 1.15)
            painter.setPen(Qt.NoPen)
            painter.setBrush(accent)
            painter.drawEllipse(QRectF(px - pin_r, py - pin_r, pin_r * 2.0, pin_r * 2.0))
            return

        state_fg = {
            "done": QColor(ThemeColors.POSITIVE),
            "paused": QColor(ThemeColors.WARNING),
            "error": QColor(ThemeColors.ERROR),
        }.get(self._state, QColor(ThemeColors.TEXT_SECONDARY))

        painter.setPen(QPen(state_fg, stroke_w))
        painter.setBrush(Qt.NoBrush)
        painter.drawEllipse(ring_rect)

        s = radius * 0.46
        painter.setPen(QPen(state_fg, max(1.4, stroke_w * 1.05), Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        if self._state == "done":
            check = QPainterPath()
            check.moveTo(cx - s * 0.85, cy + s * 0.05)
            check.lineTo(cx - s * 0.15, cy + s * 0.72)
            check.lineTo(cx + s * 0.88, cy - s * 0.62)
            painter.drawPath(check)
        elif self._state == "paused":
            painter.drawLine(QPointF(cx - s * 0.36, cy - s * 0.60), QPointF(cx - s * 0.36, cy + s * 0.60))
            painter.drawLine(QPointF(cx + s * 0.36, cy - s * 0.60), QPointF(cx + s * 0.36, cy + s * 0.60))
        else:
            painter.drawLine(QPointF(cx, cy - s * 0.65), QPointF(cx, cy + s * 0.15))
            painter.setPen(Qt.NoPen)
            painter.setBrush(state_fg)
            dot_r = max(1.3, stroke_w * 0.8)
            painter.drawEllipse(QRectF(cx - dot_r, cy + s * 0.52 - dot_r, dot_r * 2.0, dot_r * 2.0))


class ShimmerProgressBar(QWidget):
    """Single-hue rounded progress bar with active/paused/error/done states."""

    def __init__(self, height: int = 4, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._progress: float | None = None  # None = indeterminate
        self._state = "active"  # "active" | "paused" | "error" | "done"
        self._accent = ThemeColors.ACCENT
        self._elapsed = QElapsedTimer()
        self.setFixedHeight(height)
        self._timer = QTimer(self)
        self._timer.setInterval(_FRAME_INTERVAL_MS)
        self._timer.timeout.connect(self.update)

    def _should_animate(self) -> bool:
        return (
            self._state == "active"
            and (self._progress is None or self._progress < 1.0)
            and self.isVisible()
            and not prefers_reduced_motion()
        )

    def set_state(self, state: str) -> None:
        """Set explicit bar state: active, paused, error, or done."""
        self._state = state
        if state == "error":
            self._accent = ThemeColors.ERROR
            self._timer.stop()
        elif state == "paused":
            self._accent = ThemeColors.WARNING
            self._timer.stop()
        elif state == "done":
            self._accent = ThemeColors.POSITIVE
            self._timer.stop()
        else:
            self._accent = ThemeColors.ACCENT
            if self._should_animate() and not self._timer.isActive():
                self._elapsed.start()
                self._timer.start()
        self.update()

    def set_indeterminate(self) -> None:
        self._progress = None
        self._state = "active"
        if self._should_animate() and not self._timer.isActive():
            self._elapsed.start()
            self._timer.start()
        self.update()

    def set_progress(self, value: float) -> None:
        """Set normalized progress in [0.0, 1.0]."""
        self._progress = max(0.0, min(1.0, float(value)))
        if self._progress >= 1.0 or self._state != "active" or prefers_reduced_motion():
            self._timer.stop()
        elif self.isVisible() and not self._timer.isActive():
            self._elapsed.start()
            self._timer.start()
        self.update()

    def set_accent(self, color: str) -> None:
        self._accent = color
        self.update()

    @property
    def progress(self) -> float | None:
        return self._progress

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if self._should_animate():
            self._elapsed.start()
            self._timer.start()

    def hideEvent(self, event) -> None:  # noqa: N802
        self._timer.stop()
        super().hideEvent(event)

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        w = float(self.width())
        h = float(self.height())
        r = h * 0.5

        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(ThemeColors.BG_RAISED))
        painter.drawRoundedRect(QRectF(0.0, 0.0, w, h), r, r)

        accent = QColor(self._accent)

        if self._progress is None:
            if self._state != "active" or prefers_reduced_motion():
                painter.setBrush(accent)
                painter.drawRoundedRect(QRectF(0.0, 0.0, w * 0.35, h), r, r)
                return
            seg_w = max(36.0, w * 0.28)
            elapsed_ms = float(self._elapsed.elapsed()) if self._elapsed.isValid() else 0.0
            offset = (elapsed_ms % 1200.0) / 1200.0
            x = -seg_w + offset * (w + seg_w)
            clip = QPainterPath()
            clip.addRoundedRect(QRectF(0.0, 0.0, w, h), r, r)
            painter.setClipPath(clip)
            painter.setBrush(accent)
            painter.drawRoundedRect(QRectF(x, 0.0, seg_w, h), r, r)
            return

        fill_w = w * self._progress
        if fill_w <= 0.5:
            return
        painter.setBrush(accent)
        painter.drawRoundedRect(QRectF(0.0, 0.0, fill_w, h), r, r)
