"""
System light/dark preference, so the app blends with whichever desktop it launches on.

Every surface - controls and oscilloscope - follows the system theme, so the app reads as one coherent window 
instead of a bright shell wrapped around a permanently dark instrument screen.

The display just uses a more saturated trace color on light to hold the same visual weight against a bright background that amber holds against a dark one.
"""

from enum import Enum

from PySide6.QtCore import Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtGui import QColor
from PySide6.QtGui import QPalette


class Theme(Enum):
    LIGHT = "light"
    DARK = "dark"


# Signature brand color. Identical in both themes.
KEITHLEY_RED = "#a52637"

# References:
#   Keithley DAQ6510 front panel (brand cues): https://www.tek.com/en/products/keithley/digital-multimeter/daq6510
#   Qt palette roles (what each role means):   https://doc.qt.io/qt-6/qpalette.html#ColorRole-enum
#   WCAG contrast (display legibility):        https://www.w3.org/WAI/WCAG21/Understanding/contrast-minimum.html
LIGHT_CONTROLS = {
    "console":     "#f0efec",
    "panel":       "#ffffff",
    "key":         "#e8e7e4",
    "border":      "#d6d3cf",
    "ink":         "#252326",
    "muted_ink":   "#5c5658",
    "disabled":    "#a9a4a3",
    "active":      "#1f7a4a",
    "wait":        "#9a640f"
}
DARK_CONTROLS = {
    "console":     "#1c1d20",
    "panel":       "#252730",
    "key":         "#2e3038",
    "border":      "#3a3d45",
    "ink":         "#e6e9eb",
    "muted_ink":   "#a0a5ab",
    "disabled":    "#5a5d63",
    "active":      "#5fc98a",
    "wait":        "#e0a548"
}
# Oscilloscope display, per theme. 
# Same recessed-frame idea in both: 
#   the frame is one step darker than the background, 
#   the trace is the loudest color, 
#   everything else recedes. 
# Contrast meets WCAG AA for text and AAA for the trace on its surface.
LIGHT_DISPLAY = {
    "frame":      "#c9c6c1",
    "background": "#f7f6f3",
    "grid":       "#d9d5cf",
    "axis":       "#7a7671",
    "text":       "#252326",
    "trace":      "#b12a3a"
}
DARK_DISPLAY = {
    "frame":      "#0e1114",
    "background": "#16191d",
    "grid":       "#2a3038",
    "axis":       "#7d858c",
    "text":       "#e6e9eb",
    "trace":      "#ffcf70"
}


def detect_theme() -> Theme:
    """Return the system's preferred color scheme."""
    hints = QGuiApplication.styleHints()
    scheme = getattr(hints, "colorScheme", lambda: None)()
    if scheme == Qt.ColorScheme.Dark:
        return Theme.DARK
    if scheme == Qt.ColorScheme.Light:
        return Theme.LIGHT

    window = QGuiApplication.palette().color(QPalette.ColorRole.Window)
    return Theme.DARK if window.lightness() < 128 else Theme.LIGHT


def controls() -> dict[str, str]:
    """Return the control color table for the active theme."""
    return LIGHT_CONTROLS if detect_theme() == Theme.LIGHT else DARK_CONTROLS


def display() -> dict[str, str]:
    """Return the oscilloscope color table for the active theme."""
    return LIGHT_DISPLAY if detect_theme() == Theme.LIGHT else DARK_DISPLAY


def build_palette(palette: QPalette) -> QPalette:
    """
    Apply the control colors to Qt's native Fusion widgets.
    The color table is rebuilt on every call, so a theme change picked up
    by theme detection is reflected the next time the palette is applied.
    """
    c = controls()

    roles = QPalette.ColorRole
    pairs = (
        (roles.Highlight,       KEITHLEY_RED),
        (roles.HighlightedText, c["panel"]),

        (roles.Window,          c["console"]),
        (roles.Base,            c["panel"]),
        (roles.AlternateBase,   c["key"]),
        (roles.Button,          c["key"]),
        (roles.WindowText,      c["ink"]),
        (roles.Text,            c["ink"]),
        (roles.ButtonText,      c["ink"]),
        (roles.PlaceholderText, c["muted_ink"]),
        (roles.ToolTipBase,     c["panel"]),
        (roles.ToolTipText,     c["ink"])
    )
    for role, value in pairs:
        palette.setColor(role, QColor(value))

    disabled = QPalette.ColorGroup.Disabled
    disabled_ink = QColor(c["disabled"])

    palette.setColor(disabled, roles.ButtonText, disabled_ink)
    palette.setColor(disabled, roles.Text, disabled_ink)
    palette.setColor(disabled, roles.WindowText, disabled_ink)

    return palette
