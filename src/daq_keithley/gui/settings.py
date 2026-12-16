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
from PySide6.QtWidgets import QBoxLayout
from PySide6.QtWidgets import QComboBox
from PySide6.QtWidgets import QFrame
from PySide6.QtWidgets import QGridLayout
from PySide6.QtWidgets import QHBoxLayout
from PySide6.QtWidgets import QLineEdit
from PySide6.QtWidgets import QStackedWidget
from PySide6.QtWidgets import QVBoxLayout
from PySide6.QtWidgets import QWidget

from pydantic import ValidationError

from daq_keithley.constants import AUTOZERO
from daq_keithley.constants import COUNT
from daq_keithley.constants import DURATION_S
from daq_keithley.constants import LINE_HZ
from daq_keithley.constants import NPLC
from daq_keithley.constants import RATE_HZ
from daq_keithley.constants import TIME_WINDOW_S
from daq_keithley.constants import LINE_FREQUENCIES_HZ
from daq_keithley.constants import MAX_DURATION_S
from daq_keithley.constants import MAX_NPLC
from daq_keithley.constants import MAX_TRIGGER_DELAY_S
from daq_keithley.constants import MIN_DURATION_S
from daq_keithley.constants import MIN_NPLC
from daq_keithley.constants import RANGE_V
from daq_keithley.constants import SHUNT_OHM
from daq_keithley.constants import TIME_WINDOWS_S
from daq_keithley.constants import VOLTAGE_RANGES_V

from daq_keithley.channels import find_capture_profile
from daq_keithley.channels import CaptureProfile
from daq_keithley.channels import ChannelReadback

from daq_keithley.gui.widgets import button
from daq_keithley.gui.widgets import label
from daq_keithley.gui.widgets import panel
from daq_keithley.gui.config import AcquisitionSettings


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


def add_field(grid: QGridLayout, row: int, column: int, title: str, control: QWidget) :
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

    def __init__(self: Self, profiles: tuple[CaptureProfile, ...] = ()):
        super().__init__()

        # Panel: bordered card that hosts every control in this widget.
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        card = panel()
        layout.addWidget(card)

        content = QVBoxLayout(card)
        self.card_layout = content
        content.setContentsMargins(16, 12, 16, 14)
        content.setSpacing(10)

        # Keep the title on the left and the toggle at the right edge of the card.
        heading = QHBoxLayout()
        heading.setSpacing(12)
        title = label("Measurement configuration", size=11, bold=True)
        heading.addWidget(title)
        heading.addStretch()

        self.details_button = button("Show settings", "mdi6.cog-outline")
        self.details_button.setCheckable(True)
        heading.addWidget(self.details_button)
        content.addLayout(heading)

        # The channel configuration window supplies a real scanner address.
        self.selected_channel: ChannelReadback | None = None

        self.profiles = profiles
        self.profile: CaptureProfile | None = None
        self.channel = label("Choose a scanner input in Channels", muted=True)

        window_labels: list[str] = [f"{value} s" for value in TIME_WINDOWS_S]
        window_index = TIME_WINDOWS_S.index(TIME_WINDOW_S)
        self.time_window = choices(window_labels, window_index)

        primary = QGridLayout()
        primary.setColumnStretch(0, 2)
        primary.setColumnStretch(1, 1)
        primary.setHorizontalSpacing(16)

        configured = tuple(profile for profile in profiles if profile.function.upper() in ("VOLT", "VOLT:DC"))
        self.configured_channels = configured

        titles = [profile.title for profile in configured]
        picker = choices(titles, -1)
        picker.setPlaceholderText("Select a configured input")

        self.profile_picker = picker
        picker.setVisible(bool(configured))
        self.channel.setVisible(not configured)

        # Align the scanner and time-window controls. Show the hardware
        # label below the picker only when no INI profile is selected.
        channel_field = QWidget()
        channel_controls = QVBoxLayout(channel_field)
        channel_controls.setContentsMargins(0, 0, 0, 0)
        channel_controls.setSpacing(4)
        channel_controls.addWidget(picker)
        channel_controls.addWidget(self.channel)

        add_field(primary, 0, 0, "Scanner input", channel_field)
        add_field(primary, 0, 1, "Time window", self.time_window)
        content.addLayout(primary)

        # Advanced editors: hidden until the toggle is checked.
        self.details = QWidget()
        self.initialize_details()
        content.addWidget(self.details)

        self.details.hide()
        self.details_button.toggled.connect(self.show_details)
        self.profile_picker.currentIndexChanged.connect(self.choose_profile)

        if self.configured_channels:
            self.profile_picker.setCurrentIndex(0)

        # Any edit feeds the same change signal; the controller does not care which field moved, only that it needs to re-read settings.
        for control in (self.time_window, self.line, self.voltage_range, self.mode):
            control.currentIndexChanged.connect(self.changed)
        for editor in (self.rate, self.nplc, self.shunt, self.duration, self.count):
            editor.textChanged.connect(self.changed)

    def initialize_details(self: Self) :
        """
        Create the advanced editors and show one run limit per trigger mode.

        The rate editor's bounds are from the NPLC and frequency limits - out-of-range value is rejected before the settings model sees it.
        Duration and count live on stacked pages: only the one matching the active mode is shown, and its value drives the computed duration.
        """
        minimum_frequency: int = min(LINE_FREQUENCIES_HZ)
        maximum_frequency: int = max(LINE_FREQUENCIES_HZ)

        slowest: float = 1.0 / (MAX_TRIGGER_DELAY_S + MAX_NPLC / minimum_frequency)
        fastest: float = maximum_frequency / MIN_NPLC

        # Editors. The count editor is set up in place because it carries its own integer validator rather than the numeric one.
        self.shunt = number(SHUNT_OHM)
        self.rate = number(RATE_HZ, slowest, fastest)
        self.nplc = number(NPLC, MIN_NPLC, MAX_NPLC)
        self.duration = number(DURATION_S, MIN_DURATION_S, MAX_DURATION_S)

        mode_labels = ["DurationLoop", "SimpleLoop"]
        self.mode = choices(mode_labels, 0)

        line_labels: list[str] = [f"{value} Hz" for value in LINE_FREQUENCIES_HZ]
        line_index = LINE_FREQUENCIES_HZ.index(LINE_HZ)
        self.line = choices(line_labels, line_index)

        range_labels: list[str] = [f"{value:g} V" for value in VOLTAGE_RANGES_V]
        range_index = VOLTAGE_RANGES_V.index(RANGE_V)
        self.voltage_range = choices(range_labels, range_index)

        count_text = str(COUNT)
        self.count = QLineEdit(count_text)
        count_validator = QIntValidator(1, 2_147_483_647, self.count)
        count_locale = QLocale.c()
        count_locale.setNumberOptions(QLocale.NumberOption.RejectGroupSeparator)
        count_validator.setLocale(count_locale)
        self.count.setMinimumHeight(30)
        self.count.setValidator(count_validator)

        # Pair the timing inputs and measurement inputs in two grids. On a
        # wide card the grids share a row. A narrow card stacks them in order.
        layout = QVBoxLayout(self.details)
        layout.setContentsMargins(0, 0, 0, 0)
        self.detail_fields = QBoxLayout(QBoxLayout.Direction.TopToBottom)
        self.detail_fields.setSpacing(12)
        layout.addLayout(self.detail_fields)

        self.timing_fields = QGridLayout()
        self.range_fields = QGridLayout()
        for grid in (self.timing_fields, self.range_fields):
            grid.setColumnStretch(0, 1)
            grid.setColumnStretch(1, 1)
            grid.setHorizontalSpacing(16)
            self.detail_fields.addLayout(grid, 1)

        add_field(self.timing_fields, 0, 0, "Sample rate (Hz)", self.rate)
        add_field(self.timing_fields, 0, 1, "NPLC", self.nplc)
        add_field(self.timing_fields, 1, 0, "Line frequency for preview", self.line)
        add_field(self.timing_fields, 1, 1, "Shunt resistance (\u03a9)", self.shunt)
        add_field(self.range_fields, 0, 0, "DC voltage range", self.voltage_range)
        add_field(self.range_fields, 0, 1, "Acquisition mode", self.mode)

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
        self.autozero_value = label(autozero_text)
        self.range_fields.addWidget(extent, 2, 0, 2, 1)
        self.range_fields.addWidget(autozero_label, 2, 1)
        self.range_fields.addWidget(self.autozero_value, 3, 1)

        note = label("Settings are applied on Start. The DAQ6510 reads its own line frequency for acquisition.", muted=True)
        note.setWordWrap(True)
        layout.addWidget(note)

    def arrange_fields(self: Self, card_width: int):
        """
        Place the advanced editor grids side by side when two equal-width grids fit.
        Use Qt's size hints so the breakpoint follows the font and theme.
        """
        margins = self.card_layout.contentsMargins()
        usable_width = card_width - margins.left() - margins.right()

        timing_width = self.timing_fields.sizeHint().width()
        range_width = self.range_fields.sizeHint().width()
        advanced_width = 2 * max(timing_width, range_width) + self.detail_fields.spacing()

        direction = QBoxLayout.Direction.TopToBottom
        if usable_width >= advanced_width:
            direction = QBoxLayout.Direction.LeftToRight

        if self.detail_fields.direction() != direction:
            self.detail_fields.setDirection(direction)

    def show_details(self: Self, visible: bool) :
        """Toggle the advanced editors and relabel the button to match."""
        text: str = "Hide settings" if visible else "Show settings"
        self.details.setVisible(visible)
        self.details_button.setText(text)

    def choose_profile(self: Self, index: int):
        """Fill the capture editors from the selected INI section."""
        if index < 0:
            return

        self.selected_channel = None
        profile = self.configured_channels[index]
        self.load_profile(profile)

    def load_profile(self: Self, profile: CaptureProfile):
        """Load a run's editable values, leaving the persisted INI unchanged."""
        self.profile = profile
        self.channel.hide()

        autozero_text = "On" if profile.autozero else "Off"

        self.autozero_value.setText(autozero_text)
        self.rate.setText(f"{profile.rate_hz:g}")
        self.nplc.setText(f"{profile.nplc:g}")
        self.shunt.setText(f"{profile.shunt_ohm:g}")
        self.duration.setText(f"{profile.duration_s:g}")

        count = profile.samples_count
        self.mode.setCurrentIndex(1 if count is not None else 0)
        if count is not None:
            self.count.setText(str(count))

        range_index = VOLTAGE_RANGES_V.index(profile.range_value)
        self.voltage_range.setCurrentIndex(range_index)
        self.changed.emit()

    def channel_address(self: Self) -> str:
        """Return the physical address for a capture or an empty string before selection."""
        if self.profile is not None:
            return self.profile.address

        selected = self.selected_channel
        if selected is None:
            return ""

        return str(selected.channel.address)

    def select_channel(self: Self, readback: ChannelReadback, line_hz: float):
        """
        Import compatible DC-voltage settings into the capture form. A capture
        on a fresh input starts from scope defaults, including its fixed range.
        Shunt resistance stays local to the application.
        """
        self.selected_channel = readback
        self.profile = None
        self.profile_picker.setCurrentIndex(-1)

        channel = readback.channel
        address = str(channel.address)
        profile = find_capture_profile(self.configured_channels, address)
        if profile is not None:
            self.load_profile(profile)
            return

        autozero_text = "On" if AUTOZERO else "Off"
        self.autozero_value.setText(autozero_text)

        self.rate.setText(f"{RATE_HZ:g}")
        self.shunt.setText(f"{SHUNT_OHM:g}")
        self.duration.setText(f"{DURATION_S:g}")

        self.mode.setCurrentIndex(0)
        values = readback.values

        title = f"CH{channel.address}"
        if values.label:
            title = f"{values.label} · {title}"

        self.channel.setText(title)
        self.channel.show()

        nplc = NPLC
        voltage_range = RANGE_V

        if values.function == "VOLT:DC":
            if values.nplc is not None:
                nplc = values.nplc

            read_range = values.range_value
            if read_range is not None and read_range in VOLTAGE_RANGES_V and not values.autorange:
                voltage_range = read_range

        nplc_text = f"{nplc:g}"
        range_index = VOLTAGE_RANGES_V.index(voltage_range)
        self.nplc.setText(nplc_text)
        self.voltage_range.setCurrentIndex(range_index)

        frequency = round(line_hz)
        if frequency in LINE_FREQUENCIES_HZ:
            line_index = LINE_FREQUENCIES_HZ.index(frequency)
            self.line.setCurrentIndex(line_index)

        self.changed.emit()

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
        selected = self.selected_channel
        profile = self.profile
        if selected is None and profile is None:
            return None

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

        ch_address = self.channel_address()
        ch_label = profile.label if profile is not None else selected.values.label if selected is not None else ""
        autozero = profile.autozero if profile is not None else AUTOZERO
        autorange = profile.autorange if profile is not None else False

        samples_count: int | None = None
        duration_s: float
        extent_text = extent.text()

        if use_count:
            samples_count = int(extent_text)
            duration_s = samples_count / rate_hz
        else:
            duration_s = float(extent_text)

        # Check the active editors; the model checks settings that depend on each other.
        try:
            settings = AcquisitionSettings(
                ch_address, ch_label, 
                voltage_range, autozero, autorange, 
                nplc, rate_hz, line_hz, 
                duration_s, samples_count, shunt_ohm
            )
            return settings
        except ValidationError:
            return None

    def lock_acquisition_fields(self: Self, locked: bool) :
        """Prevent hardware-setting changes while leaving time-window changes free."""
        self.channel.setDisabled(locked)
        self.profile_picker.setDisabled(locked)
        self.details.setDisabled(locked)
