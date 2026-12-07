"""
Build the measurement form and convert it to validated run settings.
Qt validators handle numeric editing on each editor.

The settings model then validates the resulting acquisition as a whole, including the
cross-field rules no single editor can enforce, before the controller can start a run.
"""

from collections.abc import Sequence
from typing import Self

from PySide6.QtCore import QLocale
from PySide6.QtCore import Signal
from PySide6.QtGui import QDoubleValidator
from PySide6.QtGui import QIntValidator
from PySide6.QtWidgets import QComboBox
from PySide6.QtWidgets import QFrame
from PySide6.QtWidgets import QGridLayout
from PySide6.QtWidgets import QHBoxLayout
from PySide6.QtWidgets import QLineEdit
from PySide6.QtWidgets import QStackedWidget
from PySide6.QtWidgets import QVBoxLayout
from PySide6.QtWidgets import QWidget

from pydantic import ValidationError

from constants import AUTOZERO
from constants import CHANNEL_MAP
from constants import DEFAULT_CHANNEL
from constants import DEFAULT_COUNT
from constants import DEFAULT_DURATION_S
from constants import DEFAULT_LINE_HZ
from constants import DEFAULT_NPLC
from constants import DEFAULT_RATE_HZ
from constants import DEFAULT_TIME_WINDOW_S
from constants import LINE_FREQUENCIES_HZ
from constants import MAX_DURATION_S
from constants import MAX_NPLC
from constants import MAX_TRIGGER_DELAY_S
from constants import MIN_DURATION_S
from constants import MIN_NPLC
from constants import RANGE_V
from constants import SHUNT_OHM
from constants import TIME_WINDOWS_S
from constants import VOLTAGE_RANGES_V

from ui.config import AcquisitionSettings

from ui.widgets import button
from ui.widgets import label
from ui.widgets import panel


def choices(items: Sequence[str], selected: int) -> QComboBox:
    """Create a dropdown preloaded with items and a chosen starting index."""
    control = QComboBox()
    control.addItems(items)
    control.setCurrentIndex(selected)
    control.setMinimumHeight(30)
    return control


def number(value: float, minimum: float = 0.0, maximum: float = float("inf")) -> QLineEdit:
    """
    Create a numeric editor bounded to a range, using C-locale decimals.

    The locale override keeps Qt validation and Python's float parsing on the same decimal convention. 
    The value that passes the validator can be parsed without a second attempt.
    """
    text = f"{value:g}"
    control = QLineEdit(text)
    validator = QDoubleValidator(minimum, maximum, -1, control)

    # Keep Qt validation and Python parsing on the same decimal convention.
    locale = QLocale.c()
    locale.setNumberOptions(QLocale.NumberOption.RejectGroupSeparator)
    validator.setLocale(locale)

    control.setValidator(validator)
    control.setMinimumHeight(30)
    return control


def add_field(grid: QGridLayout, row: int, column: int, title: str, control: QWidget) -> None:
    """
    Add a muted caption above its editor.

    The caller indexes by logical row and gets paired vertical spacing for free.
    The caption is paired with its editor so clicking it focuses the editor and screen readers associate the two.
    """
    caption = label(title, muted=True)
    caption.setBuddy(control)

    caption_row: int = row * 2
    control_row: int = caption_row + 1
    grid.addWidget(caption, caption_row, column)
    grid.addWidget(control, control_row, column)


class Settings(QFrame):
    """
    Expose measurement editors and a live display-window selector.

    Primary controls stay visible:
       * the advanced editors live under a toggle so the panel stays compact;
    Every edit emits a change signal, which drives the controller's settings snapshot refresh.
    """

    changed = Signal()

    def __init__(self: Self) -> None:
        super().__init__()

        # Panel: bordered card that hosts every control in this widget.
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        card = panel()
        layout.addWidget(card)

        content = QVBoxLayout(card)
        content.setContentsMargins(16, 12, 16, 14)
        content.setSpacing(10)

        # Heading: title on the left, toggle button on the right.
        heading = QHBoxLayout()
        title = label("Measurement configuration", size=11, bold=True)
        heading.addWidget(title)
        heading.addStretch()

        self.details_button = button("Show settings", "mdi6.cog-outline")
        self.details_button.setCheckable(True)
        heading.addWidget(self.details_button)
        content.addLayout(heading)

        # Primary controls: channel and time window.
        self.channels: tuple[str, ...] = tuple(CHANNEL_MAP)
        channel_labels: list[str] = [f"{name} \u00b7 CH{address}" for name, address in CHANNEL_MAP.items()]
        channel_index = self.channels.index(DEFAULT_CHANNEL)
        self.channel = choices(channel_labels, channel_index)

        window_labels: list[str] = [f"{value} s" for value in TIME_WINDOWS_S]
        window_index = TIME_WINDOWS_S.index(DEFAULT_TIME_WINDOW_S)
        self.time_window = choices(window_labels, window_index)

        primary = QGridLayout()
        primary.setColumnStretch(0, 1)
        primary.setColumnStretch(1, 1)
        primary.setHorizontalSpacing(16)

        add_field(primary, 0, 0, "Mapped channel", self.channel)
        add_field(primary, 0, 1, "Time window", self.time_window)
        content.addLayout(primary)

        # Advanced editors: hidden until the toggle is checked.
        self.details = QWidget()
        self.initialize_details()
        content.addWidget(self.details)
        self.details.hide()
        self.details_button.toggled.connect(self.show_details)

        # Any edit feeds the same change signal; the controller does not care which field moved, only that it needs to re-read settings.
        for control in (self.channel, self.time_window, self.line, self.voltage_range, self.mode):
            control.currentIndexChanged.connect(self.changed)
        for editor in (self.rate, self.nplc, self.shunt, self.duration, self.count):
            editor.textChanged.connect(self.changed)

    def initialize_details(self: Self) -> None:
        """
        Create the advanced editors and show one run limit per trigger mode.

        The rate editor's bounds are from the NPLC and frequency limits - out-of-range value is rejected before the settings model sees it.
        Duration and count live on stacked pages: only the one matching the active mode is shown, and its value drives the computed duration.
        """
        minimum_frequency: int = min(LINE_FREQUENCIES_HZ)
        maximum_frequency: int = max(LINE_FREQUENCIES_HZ)

        slowest: float = 1.0 / (MAX_TRIGGER_DELAY_S + MAX_NPLC / minimum_frequency)
        fastest: float = maximum_frequency / MIN_NPLC

        # Editors. The count editor is set up in place because it carries
        # its own integer validator rather than the numeric one.
        self.shunt = number(SHUNT_OHM)
        self.rate = number(DEFAULT_RATE_HZ, slowest, fastest)
        self.nplc = number(DEFAULT_NPLC, MIN_NPLC, MAX_NPLC)
        self.duration = number(DEFAULT_DURATION_S, MIN_DURATION_S, MAX_DURATION_S)

        mode_labels = ["DurationLoop", "SimpleLoop"]
        self.mode = choices(mode_labels, 0)

        line_labels: list[str] = [f"{value} Hz" for value in LINE_FREQUENCIES_HZ]
        line_index = LINE_FREQUENCIES_HZ.index(DEFAULT_LINE_HZ)
        self.line = choices(line_labels, line_index)

        range_labels: list[str] = [f"{value:g} V" for value in VOLTAGE_RANGES_V]
        range_index = VOLTAGE_RANGES_V.index(RANGE_V)
        self.voltage_range = choices(range_labels, range_index)

        count_text = str(DEFAULT_COUNT)
        self.count = QLineEdit(count_text)
        count_validator = QIntValidator(1, 2_147_483_647, self.count)
        count_locale = QLocale.c()
        count_locale.setNumberOptions(QLocale.NumberOption.RejectGroupSeparator)
        count_validator.setLocale(count_locale)
        self.count.setMinimumHeight(30)
        self.count.setValidator(count_validator)

        # Grid registration: two columns, one caption above each editor.
        layout = QVBoxLayout(self.details)
        layout.setContentsMargins(0, 0, 0, 0)

        grid = QGridLayout()
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        grid.setHorizontalSpacing(16)

        add_field(grid, 0, 0, "Sample rate (Hz)", self.rate)
        add_field(grid, 0, 1, "NPLC", self.nplc)
        add_field(grid, 1, 0, "Line frequency for preview", self.line)
        add_field(grid, 1, 1, "Shunt resistance (\u03a9)", self.shunt)
        add_field(grid, 2, 0, "DC voltage range", self.voltage_range)
        add_field(grid, 2, 1, "Acquisition mode", self.mode)

        # Stacked extent: match page order to the mode list so Qt can switch
        # between them without a mapping table.
        extent = QStackedWidget()

        duration_page = QWidget()
        duration_grid = QGridLayout(duration_page)
        duration_grid.setContentsMargins(0, 0, 0, 0)
        add_field(duration_grid, 0, 0, "Duration (s)", self.duration)
        extent.addWidget(duration_page)

        count_page = QWidget()
        count_grid = QGridLayout(count_page)
        count_grid.setContentsMargins(0, 0, 0, 0)
        add_field(count_grid, 0, 0, "Reading count", self.count)
        extent.addWidget(count_page)
        self.mode.currentIndexChanged.connect(extent.setCurrentIndex)

        # Autozero is a fixed instrument setting, shown read-only alongside
        # the extent so the operator can see what the capture will use.
        autozero_text: str = "On" if AUTOZERO else "Off \u00b7 instrument setup"
        autozero_label = label("Autozero", muted=True)
        autozero_value = label(autozero_text)
        grid.addWidget(extent, 6, 0, 2, 1)
        grid.addWidget(autozero_label, 6, 1)
        grid.addWidget(autozero_value, 7, 1)
        layout.addLayout(grid)

        note = label("Settings are applied on Start. The DAQ6510 reads its own line frequency for acquisition.", muted=True)
        note.setWordWrap(True)
        layout.addWidget(note)

    def show_details(self: Self, visible: bool) -> None:
        """Toggle the advanced editors and relabel the button to match."""
        text: str = "Hide settings" if visible else "Show settings"
        self.details.setVisible(visible)
        self.details_button.setText(text)

    def channel_name(self: Self) -> str:
        """Return the label of the selected channel, not its slot address."""
        index = self.channel.currentIndex()
        return self.channels[index]

    def window_s(self: Self) -> int:
        """Return the selected display window in seconds."""
        index = self.time_window.currentIndex()
        return TIME_WINDOWS_S[index]

    def acquisition_settings(self: Self) -> AcquisitionSettings | None:
        """
        Build a validated settings snapshot from the active form fields.

        Return None while an editor is mid-edit or the model rejects the combination.
        In count mode the duration is derived from count and requested rate;
        in duration mode the entered duration is used and the reading count is left unset.
        """
        mode_index = self.mode.currentIndex()
        use_count: bool = mode_index == 1
        extent: QLineEdit = self.count if use_count else self.duration

        # A hidden field may still contain an unfinished edit from the other mode.
        for control in (self.rate, self.nplc, self.shunt, extent):
            if not control.hasAcceptableInput():
                return None

        rate_hz = float(self.rate.text())
        shunt_ohm = float(self.shunt.text())
        nplc = float(self.nplc.text())

        range_index = self.voltage_range.currentIndex()
        voltage_range: float = VOLTAGE_RANGES_V[range_index]

        line_index = self.line.currentIndex()
        line_hz: float = LINE_FREQUENCIES_HZ[line_index]

        channel = self.channel_name()

        reading_count: int | None = None
        duration_s: float
        extent_text = extent.text()

        if use_count:
            reading_count = int(extent_text)
            duration_s = reading_count / rate_hz
        else:
            duration_s = float(extent_text)

        # Check the active editors; the model checks settings that depend on each other.
        try:
            settings = AcquisitionSettings(
                channel=channel,
                rate_hz=rate_hz, 
                line_hz=line_hz,
                nplc=nplc,
                shunt_ohm=shunt_ohm, 
                voltage_range=voltage_range,
                reading_count=reading_count,
                duration_s=duration_s
            )
            return settings
        except ValidationError:
            return None

    def lock_acquisition_fields(self: Self, locked: bool) -> None:
        """Prevent hardware-setting changes while leaving time-window changes free."""
        self.channel.setDisabled(locked)
        self.details.setDisabled(locked)
