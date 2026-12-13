"""
Qt controls for the oscilloscope panels.
Three small factories: a label, a button, and a panel frame.
Keep every widget in the UI visually consistent.
"""

from PySide6.QtGui import QColor
from PySide6.QtGui import QIcon
from PySide6.QtGui import QPalette
from PySide6.QtGui import QTextOption
from PySide6.QtWidgets import QDialog
from PySide6.QtWidgets import QDialogButtonBox
from PySide6.QtWidgets import QFrame
from PySide6.QtWidgets import QPlainTextEdit
from PySide6.QtWidgets import QVBoxLayout
from PySide6.QtWidgets import QWidget
from PySide6.QtWidgets import QLabel
from PySide6.QtWidgets import QPushButton

from qtawesome import icon

from daq_keithley.gui.theme import KEITHLEY_RED
from daq_keithley.gui.theme import controls as theme_controls


def label(text: str, size: int = 0, bold: bool = False, muted: bool = False) -> QLabel:
    """
    Create a label with: font size, weight, and muted color.

    Size ``0`` means "leave the size alone"; anything else sets a point size.
    Muted uses the palette's placeholder role instead of a hard-coded color, so it tracks the active theme.
    """
    widget = QLabel(text)
    font = widget.font()

    if size:
        font.setPointSize(size)
    font.setBold(bold)

    widget.setFont(font)

    if muted:
        widget.setForegroundRole(QPalette.ColorRole.PlaceholderText)

    return widget


def button(text: str, glyph: str, primary: bool = False) -> QPushButton:
    """
    Create a push button with a themed icon and an primary style.

    A primary button gets a dark-red background and a panel-colored label so it stands out as the action of the panel;
    A normal button keeps the platform default.

    The disabled colors are derived from the same palette so the icon and text dim together rather than the icon vanishing.
    """
    palette = QPalette()
    roles: type[QPalette.ColorRole] = QPalette.ColorRole
    disabled_group: QPalette.ColorGroup = QPalette.ColorGroup.Disabled

    if primary:
        # Disabled text inherits the platform's disabled ButtonText so it stays legible.
        theme = theme_controls()

        background = QColor(KEITHLEY_RED)
        foreground = QColor(theme["panel"])
        disabled_background = QColor(theme["key"])
        disabled_foreground = palette.color(disabled_group, roles.ButtonText)

        background = background.darker(125)

        palette.setColor(roles.Button, background)
        palette.setColor(roles.ButtonText, foreground)
        palette.setColor(disabled_group, roles.Button, disabled_background)
        palette.setColor(disabled_group, roles.ButtonText, disabled_foreground)

    # The icon color is pulled from the same palette the button uses, so a theme change moves text and icon together.
    normal = palette.color(roles.ButtonText)
    disabled = palette.color(disabled_group, roles.ButtonText)
    action_icon: QIcon = icon(glyph, color=normal, color_disabled=disabled)

    widget = QPushButton(action_icon, text)
    widget.setPalette(palette)
    widget.setMinimumHeight(32)

    return widget


def panel() -> QFrame:
    """Create a filled frame used as the base of a panel section, with the given theme colors."""
    frame = QFrame()
    frame.setFrameShape(QFrame.Shape.StyledPanel)
    frame.setBackgroundRole(QPalette.ColorRole.Base)
    frame.setAutoFillBackground(True)
    return frame


def show_error_details(parent: QWidget, detail: str):
    """
    Display the complete instrument error in a scrollable, selectable view.

    Wrap long VISA addresses and commands at the edge of the text area.
    Keeping the diagnostic here lets the originating window keep its size.
    """
    dialog = QDialog(parent)
    dialog.setWindowTitle("DAQ6510 error details")

    width = min(parent.width(), 680)
    height = min(parent.height(), 420)
    dialog.resize(width, height)

    text = QPlainTextEdit()
    text.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
    text.setReadOnly(True)
    text.setPlainText(detail)

    actions = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
    actions.rejected.connect(dialog.reject)

    layout = QVBoxLayout(dialog)
    layout.addWidget(text)
    layout.addWidget(actions)
    dialog.exec()
    dialog.deleteLater()
