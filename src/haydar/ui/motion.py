"""Staggered Cascade motion helpers for Haydar UI (design-lab parity).

Uses cubic-bezier(0.22, 1, 0.36, 1) with disciplined 40ms top-down stagger
capped at 4 items (0, 40, 80, 120ms). Automatically respects Windows
SPI_GETCLIENTAREAANIMATION and snaps cleanly when offscreen/headless so
automated tests remain deterministic.
"""

from __future__ import annotations

import ctypes
import os
import sys

from PySide6.QtCore import (
    QEasingCurve,
    QParallelAnimationGroup,
    QPoint,
    QPointF,
    QPropertyAnimation,
    QSequentialAnimationGroup,
)
from PySide6.QtWidgets import QGraphicsOpacityEffect, QWidget

from haydar.ui.theme import ThemeMetrics

MAX_STAGGER_ITEMS = ThemeMetrics.STAGGER_MAX_ITEMS
STAGGER_STEP_MS = ThemeMetrics.STAGGER_STEP_MS
MODAL_ENTER_MS = ThemeMetrics.MOTION_MODAL_IN_MS      # 300ms
MODAL_EXIT_MS = ThemeMetrics.MOTION_MODAL_OUT_MS      # 180ms
STEP_TRANSITION_MS = ThemeMetrics.MOTION_STEP_MS      # 260ms
DRAWER_MS = ThemeMetrics.MOTION_DRAWER_MS             # 260ms
TOAST_MS = ThemeMetrics.MOTION_TOAST_MS               # 160ms
TOGGLE_MS = ThemeMetrics.MOTION_TOGGLE_MS             # 140ms
RISE_PX = ThemeMetrics.MOTION_RISE_PX                 # 8px


def cascade_curve() -> QEasingCurve:
    """Canonical ease-out curve: cubic-bezier(0.22, 1, 0.36, 1)."""
    curve = QEasingCurve(QEasingCurve.Type.BezierSpline)
    curve.addCubicBezierSegment(
        QPointF(0.22, 1.0),
        QPointF(0.36, 1.0),
        QPointF(1.0, 1.0),
    )
    return curve


def prefers_reduced_motion() -> bool:
    """Return True when animations should snap immediately."""
    if os.environ.get("QT_QPA_PLATFORM") == "offscreen":
        return True
    if sys.platform == "win32":
        try:
            enabled = ctypes.c_bool(True)
            ctypes.windll.user32.SystemParametersInfoW(
                0x1042, 0, ctypes.byref(enabled), 0  # SPI_GETCLIENTAREAANIMATION
            )
            return not enabled.value
        except Exception:
            return False
    return False


def animate_window_fade_in(
    window: QWidget,
    target_opacity: float = 1.0,
    duration_ms: int = MODAL_ENTER_MS,
    rise_px: int = RISE_PX,
) -> QParallelAnimationGroup | QPropertyAnimation | None:
    """Smooth opacity + upward rise entrance matching the Cascade profile."""
    if prefers_reduced_motion() or duration_ms <= 0:
        window.setWindowOpacity(target_opacity)
        return None

    curve = cascade_curve()
    fade = QPropertyAnimation(window, b"windowOpacity", window)
    fade.setDuration(duration_ms)
    fade.setStartValue(0.0)
    fade.setEndValue(target_opacity)
    fade.setEasingCurve(curve)

    if rise_px <= 0:
        fade.start()
        return fade

    end_pos = window.pos()
    start_pos = QPoint(end_pos.x(), end_pos.y() + rise_px)
    window.move(start_pos)

    slide = QPropertyAnimation(window, b"pos", window)
    slide.setDuration(duration_ms)
    slide.setStartValue(start_pos)
    slide.setEndValue(end_pos)
    slide.setEasingCurve(curve)

    group = QParallelAnimationGroup(window)
    group.addAnimation(fade)
    group.addAnimation(slide)
    group.start()
    return group


def stagger_delay_ms(index: int) -> int:
    """Return capped 40ms cascade delay for item ``index`` (max 120ms)."""
    return min(max(index, 0), MAX_STAGGER_ITEMS - 1) * STAGGER_STEP_MS


def build_stagger_pause(parent, index: int, child_anim) -> QSequentialAnimationGroup:
    """Wrap an animation with its capped cascade delay."""
    seq = QSequentialAnimationGroup(parent)
    delay = stagger_delay_ms(index)
    if delay > 0 and not prefers_reduced_motion():
        seq.addPause(delay)
    seq.addAnimation(child_anim)
    return seq


def animate_row_cascade(
    widgets: list[QWidget],
    duration_ms: int = STEP_TRANSITION_MS,
) -> list[QSequentialAnimationGroup]:
    """Fade in visible rows with capped 40ms top-down Cascade stagger."""
    if prefers_reduced_motion() or not widgets:
        for w in widgets:
            eff = w.graphicsEffect()
            if isinstance(eff, QGraphicsOpacityEffect):
                eff.setOpacity(1.0)
                w.setGraphicsEffect(None)
        return []

    groups: list[QSequentialAnimationGroup] = []
    curve = cascade_curve()
    limit = min(len(widgets), MAX_STAGGER_ITEMS)
    for idx in range(limit):
        w = widgets[idx]
        effect = w.graphicsEffect()
        if not isinstance(effect, QGraphicsOpacityEffect):
            effect = QGraphicsOpacityEffect(w)
            w.setGraphicsEffect(effect)
        effect.setOpacity(0.0)
        anim = QPropertyAnimation(effect, b"opacity", w)
        anim.setDuration(duration_ms)
        anim.setStartValue(0.0)
        anim.setEndValue(1.0)
        anim.setEasingCurve(curve)

        def _cleanup(_w=w):
            if _w.graphicsEffect() is not None:
                _w.setGraphicsEffect(None)

        anim.finished.connect(_cleanup)
        seq = build_stagger_pause(w, idx, anim)
        seq.start()
        groups.append(seq)
    return groups
