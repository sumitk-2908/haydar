"""Design tokens for Haydar's Warm Cobalt UI (design-lab parity).

Selected spec (docs/haydar-design-lab.html):
  Scheme: Warm Cobalt | Frame: Split Rail | Input: Flat Paper | Icons: Mono Nodes
  Motion: Cascade | Primary: Dark ink | Density: 52px | Path: Breadcrumb
  Score: Signal bars | Steps: Timeline | SettingsNav: Sidebar

All foreground colors meet WCAG 2.1 AA (>= 4.8:1) against their target surface.
"""

from __future__ import annotations


def _linear_channel(channel: int) -> float:
    """Convert one sRGB channel to linear light for WCAG calculations."""
    value = channel / 255.0
    return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4


def composite_rgba(
    foreground: tuple[int, int, int],
    alpha: float,
    background: tuple[int, int, int],
) -> tuple[int, int, int]:
    """Composite an RGB foreground over an opaque background."""
    red = round(foreground[0] * alpha + background[0] * (1.0 - alpha))
    green = round(foreground[1] * alpha + background[1] * (1.0 - alpha))
    blue = round(foreground[2] * alpha + background[2] * (1.0 - alpha))
    return red, green, blue


def contrast_ratio(
    foreground: tuple[int, int, int],
    background: tuple[int, int, int],
) -> float:
    """Return the WCAG 2 relative-luminance contrast ratio."""

    def luminance(rgb: tuple[int, int, int]) -> float:
        red, green, blue = (_linear_channel(channel) for channel in rgb)
        return 0.2126 * red + 0.7152 * green + 0.0722 * blue

    lighter, darker = sorted((luminance(foreground), luminance(background)), reverse=True)
    return (lighter + 0.05) / (darker + 0.05)


class ThemeColors:
    # Warm Cobalt surfaces (exact match to docs/haydar-design-lab.html)
    STAGE_BACKDROP = "#e9e3d8"
    BG_DEEP = "#efe9df"
    BG_PAGE = "#f7f4ee"
    BG_CARD = "#fdfbf7"
    BG_RAISED = "#ece6dc"
    BG_INPUT = "#ffffff"
    BG_HOVER = "#f3eee6"
    BG_PRESSED = "#e6dfd3"
    BG_TRANSPARENT = "transparent"

    # Hairline borders
    HAIRLINE = "rgba(31, 27, 22, 0.09)"
    HAIRLINE_STRONG = "rgba(31, 27, 22, 0.18)"
    BORDER_EDITORIAL = "rgba(31, 27, 22, 0.26)"
    HAIRLINE_QSS = "rgba(31, 27, 22, 23)"
    HAIRLINE_STRONG_QSS = "rgba(31, 27, 22, 46)"

    # Three text roles (all >= 4.8:1 on BG_PAGE / BG_CARD)
    TEXT_PRIMARY = "#1f1b16"
    TEXT_SECONDARY = "#5e554a"
    TEXT_MUTED = "#70665a"
    TEXT_SCORE = "#70665a"

    # Mode accents (calm cobalt for Semantic, forest green for Keyword)
    ACCENT = "#2266a8"
    ACCENT_SOFT = "rgba(34, 102, 168, 0.10)"
    ACCENT_SOFT_QSS = "rgba(34, 102, 168, 26)"
    ACCENT_INK = "#1b5288"
    ACCENT_BORDER_QSS = "rgba(34, 102, 168, 72)"

    MODE_SEMANTIC = "#1b5288"
    MODE_KEYWORD = "#126137"
    KEYWORD_ACCENT = "#167c46"
    KEYWORD_SOFT = "rgba(22, 124, 70, 0.10)"
    KEYWORD_SOFT_QSS = "rgba(22, 124, 70, 26)"
    KEYWORD_INK = "#126137"

    # Primary Dark ink button role
    PRIMARY_FILL = "#1f1b16"
    PRIMARY_FILL_HOVER = "#342e27"
    PRIMARY_INK = "#fdfbf7"

    # Semantic state colors
    POSITIVE = "#167c46"
    POSITIVE_SOFT = "rgba(22, 124, 70, 26)"
    POSITIVE_BORDER_QSS = "rgba(22, 124, 70, 77)"
    WARNING = "#825305"  # WCAG AA >= 5.45:1 on BG_DEEP / BG_PAGE / BG_CARD
    WARNING_SOFT = "rgba(148, 96, 6, 26)"
    WARNING_BORDER_QSS = "rgba(148, 96, 6, 77)"
    ERROR = "#c42b31"
    ERROR_SOFT = "rgba(196, 43, 49, 20)"
    ERROR_BORDER_QSS = "rgba(196, 43, 49, 64)"

    # Backdrop & shadow
    MODAL_BACKDROP = "rgba(31, 27, 22, 92)"
    SHADOW_COLOR = (31, 27, 22, 31)

    # Legacy alias attributes kept for UI modules / tests
    TEXT_INFO_ALPHA = "#5e554a"
    TEXT_ERROR_ALPHA = ERROR
    TEXT_WARNING_ALPHA = WARNING


def apply_system_contrast(app) -> None:
    """Use the selected Windows contrast palette before constructing any widgets."""
    import ctypes
    import sys

    if sys.platform != "win32":
        return

    class HighContrast(ctypes.Structure):
        _fields_ = [("size", ctypes.c_uint), ("flags", ctypes.c_uint), ("scheme", ctypes.c_void_p)]

    state = HighContrast()
    state.size = ctypes.sizeof(state)
    if not ctypes.windll.user32.SystemParametersInfoW(0x42, state.size, ctypes.byref(state), 0) or not state.flags & 1:
        return
    palette = app.palette()
    background = palette.window().color().name()
    foreground = palette.windowText().color().name()
    for role in vars(ThemeColors):
        if not role.isupper() or role in {"SHADOW_COLOR", "BG_TRANSPARENT", "MODAL_BACKDROP"}:
            continue
        if role == "PRIMARY_INK" or role.startswith("BG_") or "_SOFT" in role or role == "STAGE_BACKDROP":
            setattr(ThemeColors, role, background)
        else:
            setattr(ThemeColors, role, foreground)
    app.setStyleSheet("QWidget:focus { border: 2px solid palette(window-text); }")


class ThemeMetrics:
    """4px spacing grid, nested radii, and exact design-lab metrics."""

    FONT_SANS = '"Segoe UI Variable Text", "Instrument Sans", "Inter", "Segoe UI", sans-serif'
    FONT_DISPLAY = '"Segoe UI Variable Display", "Instrument Sans", "Inter", "Segoe UI", sans-serif'
    FONT_MONO = '"Cascadia Mono", "JetBrains Mono", "IBM Plex Mono", "Consolas", monospace'

    # Nested radii (exact design-lab values)
    WINDOW_RADIUS = 16
    CARD_RADIUS = 12
    GROUP_RADIUS = 10
    INNER_RADIUS = 8
    CONTROL_RADIUS = 8
    BUTTON_SM_RADIUS = 6
    KEYCAP_RADIUS = 4

    # Launcher dimensions
    LAUNCHER_WIDTH = 700
    SEARCH_BAR_HEIGHT = 56
    FOOTER_HEIGHT = 40
    ROW_HEIGHT = 52
    ROW_GAP = 4
    ICON_BOX = 32
    ICON_SIZE = 16

    # Onboarding & Settings dimensions
    ONBOARDING_WIDTH = 720
    ONBOARDING_RAIL_WIDTH = 210
    SETTINGS_WIDTH = 740
    SETTINGS_MIN_HEIGHT = 520
    SETTINGS_RAIL_WIDTH = 192

    # Cascade motion timings (ms)
    MOTION_HOVER_MS = 160
    MOTION_PRESS_MS = 100
    MOTION_FOCUS_MS = 160
    MOTION_MODAL_IN_MS = 300
    MOTION_MODAL_OUT_MS = 180
    MOTION_STEP_MS = 260
    MOTION_PROGRESS_MS = 280
    MOTION_ERROR_MS = 280
    MOTION_DRAWER_MS = 260
    MOTION_TOAST_MS = 160
    MOTION_TOGGLE_MS = 140
    MOTION_RISE_PX = 8
    STAGGER_STEP_MS = 40
    STAGGER_MAX_ITEMS = 4
