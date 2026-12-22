"""Flat Mono Nodes SVG icon renderer for Haydar UI (DPR-aware, cached).

Exact parity with docs/haydar-design-lab.html Mono Nodes icon set:
viewBox='0 0 24 24', uniform 1.25 hairline strokes paired with solid catalog pins,
and zero gradients, shadows, or emojis. Safe for QSvgRenderer and HiDPI scaling.
"""

from __future__ import annotations

from PySide6.QtCore import QByteArray, QRectF, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

_MONO_NODES_SVGS: dict[str, str] = {
    "brand": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="1.25">'
        '<path d="M4 5h6l2 2.5h8V19H4z"/>'
        '<path d="M8.5 13.25h7"/>'
        '<circle cx="8.5" cy="13.25" r="1.75" fill="currentColor" stroke="none"/>'
        '<circle cx="15.5" cy="13.25" r="1.75" fill="currentColor" stroke="none"/>'
        "</svg>"
    ),
    "search": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="1.25">'
        '<circle cx="11" cy="11" r="6.5"/>'
        '<path d="m16 16 4 4"/>'
        '<circle cx="11" cy="11" r="1.5" fill="currentColor" stroke="none"/>'
        "</svg>"
    ),
    "settings": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="1.25">'
        '<path d="M4 7h16M4 12h16M4 17h16"/>'
        '<circle cx="9" cy="7" r="1.75" fill="currentColor" stroke="none"/>'
        '<circle cx="15" cy="12" r="1.75" fill="currentColor" stroke="none"/>'
        '<circle cx="11" cy="17" r="1.75" fill="currentColor" stroke="none"/>'
        "</svg>"
    ),
    "code": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="1.25">'
        '<path d="M7 12h10"/>'
        '<circle cx="7" cy="12" r="1.6" fill="currentColor" stroke="none"/>'
        '<circle cx="12" cy="7" r="1.6" fill="currentColor" stroke="none"/>'
        '<circle cx="17" cy="12" r="1.6" fill="currentColor" stroke="none"/>'
        '<path d="m7 12 5-5 5 5"/>'
        "</svg>"
    ),
    "doc": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="1.25">'
        '<path d="M5 4h14v16H5z"/>'
        '<path d="M8 9h8M8 13h8M8 17h5"/>'
        '<circle cx="16" cy="17" r="1.2" fill="currentColor" stroke="none"/>'
        "</svg>"
    ),
    "step1": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="1.25">'
        '<path d="M4 7h16M4 12h16M4 17h16"/>'
        '<circle cx="8" cy="7" r="1.6" fill="currentColor" stroke="none"/>'
        '<circle cx="15" cy="12" r="1.6" fill="currentColor" stroke="none"/>'
        '<circle cx="10.5" cy="17" r="1.6" fill="currentColor" stroke="none"/>'
        "</svg>"
    ),
    "step2": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="1.25">'
        '<path d="M7 5.5 12 13l5-7.5M12 5.5v13M5 18.5h14"/>'
        '<circle cx="7" cy="5.5" r="1.5" fill="currentColor" stroke="none"/>'
        '<circle cx="12" cy="5.5" r="1.5" fill="currentColor" stroke="none"/>'
        '<circle cx="17" cy="5.5" r="1.5" fill="currentColor" stroke="none"/>'
        '<circle cx="12" cy="13" r="1.5" fill="currentColor" stroke="none"/>'
        "</svg>"
    ),
    "step3": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="1.25">'
        '<path d="M3 5.5h6.5l2 2H21v11H3z"/>'
        '<path d="M7.5 13h9"/>'
        '<circle cx="7.5" cy="13" r="1.5" fill="currentColor" stroke="none"/>'
        '<circle cx="12" cy="13" r="1.5" fill="currentColor" stroke="none"/>'
        '<circle cx="16.5" cy="13" r="1.5" fill="currentColor" stroke="none"/>'
        "</svg>"
    ),
    "step4": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="1.25">'
        '<circle cx="12" cy="12" r="7.5"/>'
        '<path d="M12 12 17.3 6.7"/>'
        '<circle cx="12" cy="12" r="1.75" fill="currentColor" stroke="none"/>'
        '<circle cx="17.3" cy="6.7" r="1.5" fill="currentColor" stroke="none"/>'
        "</svg>"
    ),
    "done": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="1.25">'
        '<circle cx="12" cy="12" r="8"/>'
        '<path d="m8.2 12.2 2.6 2.6 5-5.3"/>'
        "</svg>"
    ),
    "active": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="1.25">'
        '<circle cx="12" cy="12" r="8" stroke-opacity="0.25"/>'
        '<path d="M12 4a8 8 0 0 1 8 8"/>'
        '<circle cx="20" cy="12" r="1.75" fill="currentColor" stroke="none"/>'
        "</svg>"
    ),
    "paused": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="1.25">'
        '<circle cx="12" cy="12" r="8"/>'
        '<path d="M10 9v6M14 9v6"/>'
        "</svg>"
    ),
    "error": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="1.25">'
        '<circle cx="12" cy="12" r="8"/>'
        '<path d="M12 7.5v5.5"/>'
        '<circle cx="12" cy="16" r="1.25" fill="currentColor" stroke="none"/>'
        "</svg>"
    ),
    "pending": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="1.25">'
        '<circle cx="12" cy="12" r="8" stroke-opacity="0.35"/>'
        '<circle cx="12" cy="12" r="1.5" fill="currentColor" fill-opacity="0.45" stroke="none"/>'
        "</svg>"
    ),
    "folder": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="1.25">'
        '<path d="M3 5.5h6.5l2 2H21v11H3z"/>'
        '<circle cx="17.5" cy="14.5" r="1.25" fill="currentColor" stroke="none"/>'
        "</svg>"
    ),
    "chevron": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="1.25">'
        '<path d="M9.5 6.5 15 12l-5.5 5.5"/>'
        '<circle cx="15" cy="12" r="1.25" fill="currentColor" stroke="none"/>'
        "</svg>"
    ),
    "chevron_down": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="1.25">'
        '<path d="M6.5 9.5 12 15l5.5-5.5"/>'
        '<circle cx="12" cy="15" r="1.25" fill="currentColor" stroke="none"/>'
        "</svg>"
    ),
    "image": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="1.25">'
        '<rect x="4" y="4" width="16" height="16"/>'
        '<path d="m4 16 5-5 4 4 3-3 4 4"/>'
        '<circle cx="15.5" cy="8.5" r="1.5" fill="currentColor" stroke="none"/>'
        "</svg>"
    ),
    "check": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="2">'
        '<path d="m5 12.5 4.5 4.5L19 7.5"/>'
        "</svg>"
    ),
    # Aliases matching existing callers and Settings rail keys
    "appearance": None,  # populated below
    "advanced": None,
    "list": None,
}
_MONO_NODES_SVGS["appearance"] = _MONO_NODES_SVGS["settings"]
_MONO_NODES_SVGS["advanced"] = _MONO_NODES_SVGS["code"]
_MONO_NODES_SVGS["list"] = _MONO_NODES_SVGS["doc"]

_PIXMAP_CACHE: dict[tuple[str, str, int, int], QPixmap] = {}


def icon_pixmap(name: str, color: str, size: int = 16, dpr: float = 2.0) -> QPixmap:
    """Render a Mono Nodes SVG icon into a crisp DPR-scaled QPixmap."""
    scale = max(1, int(round(dpr)))
    key = (name, color, size, scale)
    cached = _PIXMAP_CACHE.get(key)
    if cached is not None:
        return cached

    raw = _MONO_NODES_SVGS.get(name) or _MONO_NODES_SVGS["doc"]
    tinted = raw.replace("currentColor", color)
    renderer = QSvgRenderer(QByteArray(tinted.encode("utf-8")))
    px = QPixmap(size * scale, size * scale)
    px.fill(Qt.transparent)
    painter = QPainter(px)
    renderer.render(painter, QRectF(0.0, 0.0, float(size * scale), float(size * scale)))
    painter.end()
    px.setDevicePixelRatio(float(scale))
    _PIXMAP_CACHE[key] = px
    return px


def rotated_icon_pixmap(
    name: str,
    color: str,
    angle_deg: float,
    size: int = 16,
    dpr: float = 2.0,
) -> QPixmap:
    """Render a Mono Nodes icon rotated around its center (e.g. drawer chevron)."""
    scale = max(1, int(round(dpr)))
    px = QPixmap(size * scale, size * scale)
    px.fill(Qt.transparent)
    base = icon_pixmap(name, color, size=size, dpr=float(scale))
    painter = QPainter(px)
    painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
    half = (size * scale) * 0.5
    painter.translate(half, half)
    painter.rotate(angle_deg)
    painter.translate(-half, -half)
    painter.drawPixmap(QRectF(0.0, 0.0, float(size * scale), float(size * scale)), base, QRectF(base.rect()))
    painter.end()
    px.setDevicePixelRatio(float(scale))
    return px


def brand_tile_icon(
    bg_color: str = "#fdfbf7",
    fg_color: str = "#1f1b16",
    border_color: str = "#d6cfc3",
    size: int = 32,
    dpr: float = 2.0,
) -> QIcon:
    """Render a crisp Warm Cobalt Mono Nodes brand tile (system tray / taskbar)."""
    scale = max(1, int(round(dpr)))
    full = size * scale
    px = QPixmap(full, full)
    px.fill(Qt.transparent)
    painter = QPainter(px)
    painter.setRenderHint(QPainter.Antialiasing, True)
    rect = QRectF(scale * 0.75, scale * 0.75, full - scale * 1.5, full - scale * 1.5)
    painter.setBrush(QColor(bg_color))
    painter.setPen(QColor(border_color))
    painter.drawRoundedRect(rect, 7.0 * scale, 7.0 * scale)
    glyph_size = int(round(size * 0.68))
    glyph = icon_pixmap("brand", fg_color, size=glyph_size, dpr=float(scale))
    offset = (full - glyph_size * scale) * 0.5
    painter.drawPixmap(
        QRectF(offset, offset, float(glyph_size * scale), float(glyph_size * scale)),
        glyph,
        QRectF(glyph.rect()),
    )
    painter.end()
    px.setDevicePixelRatio(float(scale))
    return QIcon(px)


def mono_icon(name: str, color: str, size: int = 16) -> QIcon:
    """Return a QIcon backed by the cached Mono Nodes pixmap."""
    return QIcon(icon_pixmap(name, color, size=size))


def file_icon_name(file_type: str) -> str:
    """Map a file extension to a Mono Nodes icon key."""
    ext = (file_type or "").lower()
    if ext in {
        ".py", ".js", ".ts", ".jsx", ".tsx", ".java", ".c", ".cpp", ".cc", ".h",
        ".hpp", ".rs", ".go", ".rb", ".html", ".css", ".json", ".xml", ".sql",
        ".sh", ".ps1", ".bat", ".toml", ".yaml", ".yml", ".ini", ".cfg",
    }:
        return "code"
    if ext in {".png", ".jpg", ".jpeg", ".tiff", ".webp", ".bmp", ".gif"}:
        return "image"
    return "doc"
