"""
Show the nominal acquisition figures alongside the current statistics.
The panel has two sections: 
   * list the timing and range values implied by the current settings; 
   * summarize the measured current;
A toggle lets the operator switch the statistics between the visible window and the full run without re-reading the CSV.
"""

import math

from typing import Self
from typing import ClassVar

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QButtonGroup
from PySide6.QtWidgets import QGridLayout
from PySide6.QtWidgets import QHBoxLayout
from PySide6.QtWidgets import QLabel
from PySide6.QtWidgets import QPushButton
from PySide6.QtWidgets import QVBoxLayout
from PySide6.QtWidgets import QWidget

from daq_keithley.instrument import integration_aperture_s
from daq_keithley.instrument import nominal_trigger_delay_s
from daq_keithley.instrument import planned_readings
from daq_keithley.instrument import sample_interval_s
from daq_keithley.instrument import SMUKeithleyDAQ6510

from daq_keithley.plotting import CurrentSummary

from daq_keithley.gui.widgets import label
from daq_keithley.gui.widgets import panel
from daq_keithley.gui.config import AcquisitionSettings


class Formula:
    """
    HTML snippets for the metric captions on the panel.

    Kept in one place so the visual language of the displayed equations stays consistent across the nominal and live sections. 
    Each value is a fragment the metric cell renders under its title.
    """

    INTERVAL: ClassVar[str] = "<i>\u0394t</i> = 1 / <i>f</i><sub>s</sub>"
    APERTURE: ClassVar[str] = "<i>T</i><sub>ap</sub> = NPLC / <i>f</i><sub>line</sub>"
    DELAY: ClassVar[str] = "<i>T</i><sub>delay</sub> = max(0, \u0394<i>t</i> \u2212 <i>T</i><sub>ap</sub>)"
    DURATION: ClassVar[str] = "<i>T</i> = configured duration or <i>N</i> / <i>f</i><sub>s</sub>"
    RANGE: ClassVar[str] = "<i>I</i><sub>FS</sub> = <i>V</i><sub>range</sub> / <i>R</i><sub>shunt</sub>"
    COUNT: ClassVar[str] = "<i>N</i> \u2248 <i>f</i><sub>s</sub> \u00d7 <i>T</i>"
    CURRENT: ClassVar[str] = "<i>I</i><sub>k</sub> = <i>V</i><sub>k</sub> / <i>R</i><sub>shunt</sub>"
    MINIMUM: ClassVar[str] = "<i>I</i><sub>min</sub> = min(<i>I</i>)"
    AVERAGE: ClassVar[str] = "<i>I</i><sub>avg</sub> = mean(<i>I</i>)"
    MAXIMUM: ClassVar[str] = "<i>I</i><sub>max</sub> = max(<i>I</i>)"


def nominal_values(settings: AcquisitionSettings, actual_line_hz: float | None = None) -> tuple[str, ...]:
    """
    Describe the configured timing and range as display-ready strings.
    Timing is nominal and excludes per-reading overhead:
        * DurationLoop relies on the estimated count.
        * SimpleLoop overrides it with the count it read.
    """
    line_hz = settings.line_hz if actual_line_hz is None else actual_line_hz

    interval_s = sample_interval_s(settings.rate_hz)
    aperture_s = integration_aperture_s(settings.nplc, line_hz)
    delay_s = nominal_trigger_delay_s(settings.rate_hz, aperture_s)

    current_ma = SMUKeithleyDAQ6510.voltage_to_current_ma(settings.voltage_range, settings.shunt_ohm)

    count = settings.samples_count
    if count is None:
        count = planned_readings(settings.duration_s, settings.rate_hz)

    interval_text = f"{interval_s * 1000:.3f} ms"
    aperture_text = f"{aperture_s * 1000:.3f} ms"
    delay_text = f"{delay_s * 1000:.3f} ms"

    duration_text = f"{settings.duration_s:.2f} s"
    current_text = f"\u00b1{current_ma:.3f} mA"

    count_text = f"{count:,}"
    return (interval_text, aperture_text, delay_text, duration_text, current_text, count_text)


def metric(grid: QGridLayout, row: int, column: int, title: str, formula: str) -> QLabel:
    """
    Add a metric cell to ``grid`` and return the label that holds its value.

    The cell stacks a muted caption, a bold value placeholder (an em dash until filled), 
    and the muted formula. Callers keep the returned label and set its text once the value is known.
    """
    cell = QVBoxLayout()
    cell.setSpacing(2)

    caption = label(title, muted=True)
    value = label("\u2014", size=13, bold=True)
    equation = label(formula, muted=True)

    cell.addWidget(caption)
    cell.addWidget(value)
    cell.addWidget(equation)
    grid.addLayout(cell, row, column)

    return value


class Metrics(QWidget):
    """Show nominal settings alongside statistics calculated from actual readings."""

    scope_changed = Signal()

    def __init__(self: Self):
        """
        Build the panel and wire up its nominal and live sections.

        The panel is split vertically into a nominal block
        (configured timing and range) and a live block (current readings),
        both empty until the caller pushes settings or measurements in.
        """
        super().__init__()

        self.sections_layout = QVBoxLayout(self)
        self.sections_layout.setContentsMargins(0, 0, 0, 0)
        self.sections_layout.setSpacing(12)

        self.initialize_nominal()
        self.initialize_live()

    def section(self: Self, title: str, caption: str) -> QVBoxLayout:
        """
        The card has a bold heading on the left and a muted caption on the right, both on a single row above the body. 
        Callers keep the returned layout and populate it with the card's contents.
        """
        card = panel()
        self.sections_layout.addWidget(card)

        content = QVBoxLayout(card)
        content.setContentsMargins(16, 13, 16, 14)
        content.setSpacing(10)

        heading = QHBoxLayout()

        heading_label = label(title, size=11, bold=True)
        caption_label = label(caption, muted=True)

        heading.addWidget(heading_label)
        heading.addStretch()
        heading.addWidget(caption_label)

        content.addLayout(heading)
        return content

    def initialize_nominal(self: Self):
        """
        Lays out six derived figures in a two-row grid: 
            * requested interval, integration aperture, (nominal)[trigger delay, duration, current range], and planned reading count. 
        Each cell shows its formula under the value so the derivation is visible while the fields are empty.
        """
        content = self.section("Constant calculations", "From acquisition settings")

        grid = QGridLayout()
        grid.setVerticalSpacing(9)
        for column in range(3):
            grid.setColumnStretch(column, 1)

        self.interval = metric(grid, 0, 0, "Requested interval", Formula.INTERVAL)
        self.aperture = metric(grid, 0, 1, "Integration aperture", Formula.APERTURE)
        self.delay = metric(grid, 0, 2, "Nominal trigger delay", Formula.DELAY)
        self.duration = metric(grid, 1, 0, "Nominal duration", Formula.DURATION)
        self.current_range = metric(grid, 1, 1, "Nominal current range", Formula.RANGE)
        self.count = metric(grid, 1, 2, "Planned reading count", Formula.COUNT)
        content.addLayout(grid)

    def initialize_live(self: Self):
        """
        Live-readings section for the four current statistics.
        Lays out the latest, minimum, average, and maximum current in a single row.
        Values by default are empty until the first block of finite readings arrive from the worker.
        The values received are the actually ones offered by the measurement unit tool.
        """
        content = self.section("Dynamic current ranges", "Actual samples only")

        choices = QHBoxLayout()
        self.scope_group = QButtonGroup(self)

        self.visible = QPushButton("Visible window")
        self.full = QPushButton("Full acquisition")

        for control in (self.visible, self.full):
            control.setCheckable(True)
            control.setMinimumHeight(28)
            self.scope_group.addButton(control)
            choices.addWidget(control)

        self.visible.setChecked(True)
        self.scope_group.buttonClicked.connect(self.scope_changed)

        choices.addStretch()
        content.addLayout(choices)

        grid = QGridLayout()
        for column in range(4):
            grid.setColumnStretch(column, 1)

        self.latest = metric(grid, 0, 0, "Current", Formula.CURRENT)
        self.minimum = metric(grid, 0, 1, "Minimum", Formula.MINIMUM)
        self.average = metric(grid, 0, 2, "Average", Formula.AVERAGE)
        self.maximum = metric(grid, 0, 3, "Maximum", Formula.MAXIMUM)
        content.addLayout(grid)

        self.note = label("No data received. Invalid and out-of-range readings are excluded.", muted=True)
        self.note.setWordWrap(True)

        content.addWidget(self.note)

    def show_nominal(self: Self, settings: AcquisitionSettings | None, line_hz: float | None = None):
        """
        Write the nominal timing and range figures into the panel. 
        When no settings are available every field is cleared to a dash.
        The line frequency can be supplied by the caller so the displayed aperture reflects the instrument's real value.
        """
        fields: tuple[QLabel, ...] = (self.interval, self.aperture, self.delay, self.duration, self.current_range, self.count)
        if settings is None:
            values: tuple[str, ...] = ("\u2014",) * len(fields)
        else:
            values = nominal_values(settings, line_hz)

        for field, value in zip(fields, values):
            field.setText(value)

    def show_current(self: Self, values: CurrentSummary):
        """
        Write the latest, minimum, average, and maximum currents into the panel.
        The four readings are consumed in that order and must line up with the label order. 
        Non-finite readings (from an empty window or a failed read) are rendered as a dash so the UI never shows raw float noise.
        """
        fields: tuple[QLabel, ...] = (self.latest, self.minimum, self.average, self.maximum)

        for field, value in zip(fields, values):
            text: str = f"{value:.3f} mA" if math.isfinite(value) else "\u2014 mA"
            field.setText(text)
