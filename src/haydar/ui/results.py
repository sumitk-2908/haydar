"""Compact 52px Warm Cobalt search result rows matching docs/haydar-design-lab.html.

Features: Mono Nodes icons inside 32×32 boxes, breadcrumb paths, XSS-safe
query highlighting, 4-bar signal strength meter (with screen-reader labels),
and capped 40ms top-down Cascade stagger animation.
"""

from __future__ import annotations

import html
import re
import time

from PySide6.QtCore import QRectF, Qt, Signal
from PySide6.QtGui import (
    QAccessible,
    QAccessibleEvent,
    QColor,
    QCursor,
    QFontMetrics,
    QPainter,
)
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from haydar.search.hybrid import WEAK_MATCH_THRESHOLD, SearchResult
from haydar.ui.icons import file_icon_name, icon_pixmap
from haydar.ui.motion import animate_row_cascade
from haydar.ui.theme import ThemeColors, ThemeMetrics


def _prepare_snippet(snippet: str) -> str:
    """Collapse whitespace so the snippet renders cleanly on a single line."""
    return " ".join((snippet or "").split())


def _format_breadcrumb(folder: str, max_parts: int = 3) -> str:
    """Format a Windows/POSIX path as a compact breadcrumb (a › b › c)."""
    if not folder:
        return ""
    parts = [p for p in re.split(r"[\\/]+", folder.strip()) if p]
    if len(parts) <= max_parts:
        return " › ".join(parts)
    return " › ".join(parts[-max_parts:])


def _format_relative_time(mtime: float) -> str:
    """Format a POSIX modified timestamp into a terse tabular string."""
    if not mtime or mtime <= 0:
        return ""
    delta = max(0.0, time.time() - mtime)
    if delta < 60:
        return "now"
    if delta < 3600:
        return f"{int(delta // 60)}m ago"
    if delta < 86400:
        return f"{int(delta // 3600)}h ago"
    if delta < 86400 * 14:
        return f"{int(delta // 86400)}d ago"
    return f"{int(delta // (86400 * 7))}w ago"


def _score_tier(score: float | None, mode: str) -> str:
    if mode == "keyword":
        return "Exact"
    if score is None:
        return "Unknown"
    if score >= 0.72:
        return "Best"
    if score >= 0.52:
        return "Strong"
    if score >= WEAK_MATCH_THRESHOLD:
        return "Good"
    return "Weak"


def _highlight_snippet_html(snippet: str, query: str, mode: str) -> str:
    """Escape file-derived text FIRST, then tint matched query terms safely."""
    text = _prepare_snippet(snippet)
    if len(text) > 140:
        text = text[:137] + "…"
    escaped = html.escape(text)
    tokens = [t for t in re.split(r"\s+", (query or "").strip()) if len(t) >= 2]
    if not tokens:
        return escaped
    pattern = re.compile("(" + "|".join(re.escape(html.escape(t)) for t in tokens) + ")", re.IGNORECASE)
    if mode == "keyword":
        bg, fg = ThemeColors.KEYWORD_SOFT, ThemeColors.KEYWORD_INK
    else:
        bg, fg = ThemeColors.ACCENT_SOFT, ThemeColors.ACCENT_INK
    return pattern.sub(
        lambda m: f'<span style="background-color:{bg}; color:{fg}; font-weight:500;">&nbsp;{m.group(0)}&nbsp;</span>',
        escaped,
    )


class _SignalBars(QWidget):
    """Four-bar relative relevance meter (heights 5, 7, 9, 11px matching design lab)."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._level = 4  # 1..4
        self._color = ThemeColors.ACCENT
        self.setFixedSize(18, 11)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)

    def set_value(self, score: float | None, mode: str) -> None:
        s = max(0.0, min(1.0, float(score or 0)))
        self._level = max(1, min(4, round(s * 4)))
        self._color = ThemeColors.KEYWORD_ACCENT if mode == "keyword" else ThemeColors.ACCENT
        tier = _score_tier(score, mode)
        self.setToolTip(f"{tier} match ({int(round(s * 100))}%)" if score is not None else "Unknown relevance")
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(Qt.NoPen)
        active = QColor(self._color)
        inactive = QColor(ThemeColors.TEXT_PRIMARY)
        inactive.setAlphaF(0.18)
        heights = (5.0, 7.0, 9.0, 11.0)
        for i, bh in enumerate(heights):
            x = i * 5.0
            y = 11.0 - bh
            p.setBrush(active if i < self._level else inactive)
            p.drawRoundedRect(QRectF(x, y, 3.0, bh), 1.0, 1.0)


class ResultItem(QFrame):
    """Compact 52px Warm Cobalt result row (zero QSS unpolish/polish thrash)."""

    def __init__(
        self,
        result: SearchResult,
        query: str,
        mode: str = "semantic",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.result = result
        self._query = ""
        self._selected = False
        self._hovered = False
        self._mode = mode

        self.setMinimumHeight(0)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Minimum)
        self.setCursor(QCursor(Qt.PointingHandCursor))
        self.setFocusPolicy(Qt.ClickFocus)
        self.setAttribute(Qt.WA_Hover, True)
        self.setStyleSheet("ResultItem { background: transparent; border: none; }")

        layout = QHBoxLayout(self)
        layout.setContentsMargins(14, 6, 12, 6)
        layout.setSpacing(12)

        # Fixed 32x32 visual icon slot with Mono Nodes glyph (minimumWidth=0 for HiDPI test)
        self.icon_box = QLabel()
        self.icon_label = self.icon_box
        self.icon_box.setMinimumWidth(0)
        self.icon_box.setMaximumSize(ThemeMetrics.ICON_BOX, ThemeMetrics.ICON_BOX)
        self.icon_box.setAlignment(Qt.AlignCenter)
        self.icon_box.setStyleSheet(
            f"background: {ThemeColors.BG_PAGE}; border: 1px solid {ThemeColors.HAIRLINE_QSS}; border-radius: 6px; padding: 6px;"
        )
        layout.addWidget(self.icon_box)

        # Center 2-line info stack
        info = QVBoxLayout()
        info.setContentsMargins(0, 0, 0, 0)
        info.setSpacing(2)

        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(8)

        self.filename_label = QLabel()
        self.filename_label.setTextFormat(Qt.PlainText)
        self.filename_label.setMinimumWidth(0)
        self.filename_label.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Preferred)
        self.filename_label.setStyleSheet(
            f"color: {ThemeColors.TEXT_PRIMARY}; font-size: 14px; font-weight: 500; background: transparent;"
        )
        self.path_label = QLabel()
        self.path_label.setTextFormat(Qt.PlainText)
        self.path_label.setMinimumWidth(0)
        self.path_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.path_label.setStyleSheet(
            f"color: {ThemeColors.TEXT_MUTED}; font-size: 12px; background: transparent;"
        )
        top_row.addWidget(self.filename_label)
        top_row.addWidget(self.path_label, 1)
        info.addLayout(top_row)

        self.snippet_label = QLabel()
        self.snippet_label.setTextFormat(Qt.RichText)
        self.snippet_label.setWordWrap(False)
        self.snippet_label.setMinimumWidth(0)
        self.snippet_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.snippet_label.setStyleSheet(
            f"color: {ThemeColors.TEXT_SECONDARY}; font-size: 12px; background: transparent;"
        )
        info.addWidget(self.snippet_label)
        layout.addLayout(info, 1)

        # Right meta column (relative time + 4-bar signal meter)
        meta_col = QVBoxLayout()
        meta_col.setContentsMargins(0, 0, 0, 0)
        meta_col.setSpacing(4)
        meta_col.setAlignment(Qt.AlignRight | Qt.AlignVCenter)

        self.time_label = QLabel()
        self.time_label.setTextFormat(Qt.PlainText)
        self.time_label.setAlignment(Qt.AlignRight)
        self.time_label.setStyleSheet(
            f"color: {ThemeColors.TEXT_MUTED}; font-family: {ThemeMetrics.FONT_MONO}; "
            "font-size: 11px; background: transparent;"
        )
        self.signal_bars = _SignalBars(self)
        meta_col.addWidget(self.time_label)
        meta_col.addWidget(self.signal_bars, alignment=Qt.AlignRight)
        layout.addLayout(meta_col)

        self.preview_button = QPushButton("Preview")
        self.preview_button.setToolTip("Preview file (F3)")
        self.preview_button.setFocusPolicy(Qt.NoFocus)
        self.preview_button.setStyleSheet(
            f"QPushButton {{ color: {ThemeColors.ACCENT_INK}; background: transparent;"
            f" border: 1px solid {ThemeColors.HAIRLINE_QSS}; border-radius: 6px;"
            " padding: 5px 8px; font-size: 12px; }"
            f"QPushButton:hover {{ background: {ThemeColors.ACCENT_SOFT}; }}"
        )
        layout.addWidget(self.preview_button)

        self.update_result(result, query, mode=mode)

    def _refresh_elided_texts(self) -> None:
        """Elide filename, breadcrumb path, and snippet to prevent horizontal scroll."""
        # Available center width: total row minus margins, icon box, and right meta column.
        width = self.width() if self.width() > 160 else 640
        avail = max(80, width - 150 - self.preview_button.sizeHint().width() - 12)

        name_fm = QFontMetrics(self.filename_label.font())
        max_name_w = max(80, int(avail * 0.5))
        self.filename_label.setText(name_fm.elidedText(self.result.filename, Qt.ElideMiddle, max_name_w))
        self.filename_label.setToolTip(html.escape(self.result.filename))

        crumb = _format_breadcrumb(self.result.folder)
        path_fm = QFontMetrics(self.path_label.font())
        name_used = min(max_name_w, name_fm.horizontalAdvance(self.result.filename))
        path_avail = max(40, avail - name_used - 10)
        self.path_label.setText(path_fm.elidedText(crumb, Qt.ElideMiddle, path_avail))
        self.path_label.setToolTip(html.escape(self.result.folder))

        snip_raw = _prepare_snippet(self.result.snippet)
        snip_fm = QFontMetrics(self.snippet_label.font())
        snip_elided = snip_fm.elidedText(snip_raw, Qt.ElideRight, avail)
        self.snippet_label.setText(_highlight_snippet_html(snip_elided, self._query, self._mode))

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._refresh_elided_texts()

    def update_result(self, result: SearchResult, query: str, mode: str = "semantic") -> None:
        self.result = result
        self._query = query
        self.preview_button.setAccessibleName(f"Preview {result.filename}")
        self._mode = mode

        icon_name = file_icon_name(result.file_type)
        icon_color = ThemeColors.TEXT_PRIMARY if self._selected else ThemeColors.TEXT_MUTED
        self.icon_box.setPixmap(icon_pixmap(icon_name, icon_color, size=16))

        is_code = icon_name == "code"
        snip_font = ThemeMetrics.FONT_MONO if is_code else ThemeMetrics.FONT_SANS
        snip_size = "11px" if is_code else "12px"
        self.snippet_label.setStyleSheet(
            f"color: {ThemeColors.TEXT_SECONDARY}; font-family: {snip_font}; "
            f"font-size: {snip_size}; background: transparent;"
        )
        self._refresh_elided_texts()

        self.time_label.setText(_format_relative_time(result.modified_time))
        self.signal_bars.set_value(result.score, mode)

        desc_snippet = _prepare_snippet(result.snippet)
        if len(desc_snippet) > 100:
            desc_snippet = desc_snippet[:97] + "..."
        tier = _score_tier(result.score, mode)
        pct = f" ({result.score:.0%})" if result.score is not None else ""
        self.setAccessibleName(result.filename)
        self.setAccessibleDescription(f"{result.folder}\n{desc_snippet}\nRelevance: {tier}{pct}")
        self.update()

    def set_selected(self, selected: bool) -> None:
        if self._selected == selected:
            return
        self._selected = selected
        self.setProperty("selected", selected)
        icon_color = ThemeColors.TEXT_PRIMARY if selected else ThemeColors.TEXT_MUTED
        self.icon_box.setPixmap(icon_pixmap(file_icon_name(self.result.file_type), icon_color, size=16))
        border = ThemeColors.HAIRLINE_STRONG_QSS if selected else ThemeColors.HAIRLINE_QSS
        self.icon_box.setStyleSheet(
            f"background: {ThemeColors.BG_PAGE}; border: 1px solid {border}; border-radius: 6px; padding: 6px;"
        )
        self.update()

    def enterEvent(self, event) -> None:  # noqa: N802
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, _event) -> None:  # noqa: N802
        if not self._selected and not self._hovered:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        r = QRectF(self.rect())
        bg = QColor(ThemeColors.BG_RAISED if self._selected else ThemeColors.BG_HOVER)
        p.setPen(Qt.NoPen)
        p.setBrush(bg)
        p.drawRoundedRect(r, 8.0, 8.0)

        if self._selected:
            accent = QColor(
                ThemeColors.KEYWORD_ACCENT if self._mode == "keyword" else ThemeColors.ACCENT
            )
            p.setBrush(accent)
            p.drawRoundedRect(QRectF(0.0, 10.0, 2.0, max(0.0, r.height() - 20.0)), 1.0, 1.0)


class ResultsList(QWidget):
    result_activated = Signal(str)
    preview_requested = Signal(object, str)
    selection_changed = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.layout = QVBoxLayout(self)
        self.layout.setContentsMargins(8, 8, 8, 8)
        self.layout.setSpacing(ThemeMetrics.ROW_GAP)
        self.layout.setAlignment(Qt.AlignTop)

        self.results: list[SearchResult] = []
        self.items: list[ResultItem] = []
        self.selected_index = -1
        self._mode = "semantic"
        self._cascade_anims = []

    def set_results(
        self,
        results: list[SearchResult],
        query: str,
        mode: str = "semantic",
        *,
        animate: bool = False,
    ) -> None:
        self.results = results
        self._mode = mode

        while len(self.items) < len(results):
            item = ResultItem(results[len(self.items)], query, mode=mode)
            item.preview_button.clicked.connect(lambda checked=False, row=item: self._preview(row))
            self.items.append(item)
            self.layout.addWidget(item)

        while len(self.items) > len(results):
            item = self.items.pop()
            self.layout.removeWidget(item)
            item.deleteLater()

        for i, result in enumerate(results):
            self.items[i].update_result(result, query, mode=mode)
            self.items[i].show()

        if self.items and self.selected_index < 0:
            self._set_selected_index(0)
        elif self.items and self.selected_index >= len(self.items):
            self._set_selected_index(len(self.items) - 1)
        elif not self.items:
            self.selected_index = -1

        if animate and self.items:
            self._cascade_anims = animate_row_cascade(self.items)

    def _preview(self, item: ResultItem) -> None:
        index = self.items.index(item)
        if index != self.selected_index:
            self._set_selected_index(index)
        self.preview_selected()

    def preview_selected(self) -> None:
        if self.get_selected_result() is not None:
            item = self.items[self.selected_index]
            self.preview_requested.emit(item.result, item._query)

    def get_selected_result(self) -> SearchResult | None:
        if 0 <= self.selected_index < len(self.results):
            return self.results[self.selected_index]
        return None

    def select_next(self) -> None:
        if not self.items:
            return
        self._set_selected_index((self.selected_index + 1) % len(self.items))

    def select_previous(self) -> None:
        if not self.items:
            return
        self._set_selected_index((self.selected_index - 1) % len(self.items))

    def _set_selected_index(self, index: int) -> None:
        previous = self.selected_index
        if 0 <= previous < len(self.items):
            self.items[previous].set_selected(False)
        self.selected_index = index
        if 0 <= self.selected_index < len(self.items):
            item = self.items[self.selected_index]
            item.set_selected(True)
            if previous != self.selected_index:
                self.selection_changed.emit()
                event = QAccessibleEvent(item, QAccessible.Event.Focus)
                QAccessible.updateAccessibility(event)

    def _item_at(self, pos) -> ResultItem | None:
        child = self.childAt(pos)
        while child and not isinstance(child, ResultItem):
            child = child.parentWidget()
        return child if isinstance(child, ResultItem) else None

    def mousePressEvent(self, event) -> None:  # noqa: N802
        item = self._item_at(event.pos())
        if item is not None and item in self.items:
            self._set_selected_index(self.items.index(item))
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        item = self._item_at(event.pos())
        if item is not None:
            self.result_activated.emit(item.result.file_path)
