"""
Configure the DAQ6510 in a separate dialog while acquisition is stopped.

The dialog handles editor state, user confirmation, and worker lifetime.
The project's channels module owns discovery, address resolution, and verification.
Each worker opens and closes one VISA session.
"""

from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Self

from PySide6.QtCore import Qt
from PySide6.QtCore import QThread
from PySide6.QtWidgets import QComboBox
from PySide6.QtWidgets import QDialog
from PySide6.QtWidgets import QFileDialog
from PySide6.QtWidgets import QFormLayout
from PySide6.QtWidgets import QHBoxLayout
from PySide6.QtWidgets import QLineEdit
from PySide6.QtWidgets import QMessageBox
from PySide6.QtWidgets import QTabWidget
from PySide6.QtWidgets import QVBoxLayout
from PySide6.QtWidgets import QWidget

from daq_keithley.constants import AC_FUNCTIONS
from daq_keithley.constants import NPLC
from daq_keithley.constants import RANGE_V
from daq_keithley.constants import CHANNEL_CONFIG_PATH
from daq_keithley.constants import CONFIG_TIMEOUT_MS
from daq_keithley.constants import TEMPERATURE_SENSORS
from daq_keithley.constants import THERMOCOUPLE_TYPES

from daq_keithley.channels import apply_channel_configuration
from daq_keithley.channels import apply_scan_configuration
from daq_keithley.channels import channel_commands
from daq_keithley.channels import read_discovered_channel
from daq_keithley.channels import read_scanner
from daq_keithley.channels import save_scanner
from daq_keithley.channels import scan_commands
from daq_keithley.channels import ChannelReadback
from daq_keithley.channels import ChannelValues
from daq_keithley.channels import ScannerState

from daq_keithley.connection import open_daq
from daq_keithley.instrument import SMUKeithleyDAQ6510

from daq_keithley.gui.widgets import button
from daq_keithley.gui.widgets import label
from daq_keithley.gui.widgets import show_error_details


class ConfigurationWorker(QThread):
    """Run a single read or confirmed write and return its result to Qt."""

    def __init__(self: Self, resource: str | None, action: Callable[[SMUKeithleyDAQ6510], object], parent: QDialog):
        super().__init__(parent)

        self.resource = resource
        self.action = action
        self.result: object = None
        self.failure = ""

    def run(self: Self):
        """Open a bounded VISA session, run the supplied backend operation, and store its result or failure for the dialog's finished handler."""
        try:
            with open_daq(self.resource, CONFIG_TIMEOUT_MS) as daq:
                self.result = self.action(daq)
        except Exception as error:
            self.failure = str(error)


class ChannelForm(QWidget):
    """
    Present settings for one scanner channel.

    The form combines channel identity and measurement-function controls with:
        * optional range, autorange, integration-time, and temperature-sensor fields.
    For an existing channel, it displays read-back values and instrument-side details such as:
        * relay state, timing, filtering, and autozero.
    Blank optional values preserve **the device setting where supported**, and **settings are not copied across measurement functions**.

    Only controls applicable to the selected function and sensor are enabled.
    """

    def __init__(self: Self):
        super().__init__()
        layout = QFormLayout(self)

        # A channel can be configured from scratch. 
        # Blank optional fields retain the device's setting for the chosen measurement function.
        self.channel = QComboBox()
        self.name = QLineEdit()
        self.function = QComboBox()

        self.measurement_range = QLineEdit()
        self.measurement_range.setPlaceholderText("Keep hardware setting")

        self.nplc = QLineEdit()
        self.nplc.setPlaceholderText("Keep hardware setting")

        self.autorange = QComboBox()
        self.sensor = QComboBox()
        self.thermocouple = QComboBox()

        layout.addRow("Scanner input", self.channel)
        layout.addRow("Channel label", self.name)
        layout.addRow("Measurement function", self.function)
        layout.addRow("Manual range", self.measurement_range)
        layout.addRow("Autorange", self.autorange)
        layout.addRow("Integration (NPLC)", self.nplc)
        layout.addRow("Temperature sensor", self.sensor)
        layout.addRow("Thermocouple type", self.thermocouple)

        # Readback covers the settings that can explain slow or unexpected readings.
        # These belong to the instrument, including relay state.
        self.details = label("", muted=True)
        self.details.setWordWrap(True)
        layout.addRow(self.details)
        self.readback: ChannelReadback | None = None

        self.function.currentTextChanged.connect(self.update_function)
        self.autorange.currentIndexChanged.connect(self.update_fields)
        self.sensor.currentTextChanged.connect(self.update_fields)

    def show_readback(self: Self, readback: ChannelReadback):
        """Replace stale edits with values read from the selected input."""
        self.readback = readback
        values = readback.values
        self.name.setText(values.label)

        blocked = self.function.blockSignals(True)

        self.function.clear()
        functions = readback.channel.functions
        if values.function not in functions:
            self.function.addItem(values.function)

        self.function.addItems(functions)
        self.function.setCurrentText(values.function)
        self.function.blockSignals(blocked)
        self.update_function()

        details = f"Relay {readback.relay_state} · Channel delay {readback.delay_s} s"

        if readback.aperture_s:
            timing = f"Aperture {readback.aperture_s} s · Auto delay {readback.automatic_delay}"
            filtering = f"Filter {readback.filter_state} · {readback.filter_count} readings · {readback.filter_type}"
            details = "\n".join((details, timing, filtering))

        if readback.detector_bw_hz:
            timing = f"Detector Bw {readback.detector_bw_hz} Hz · Auto delay {readback.automatic_delay}"
            details = f"{details}\n{timing}"

        if readback.autozero:
            details = f"{details}\nAutozero {readback.autozero}"

        self.details.setText(details)

    def update_function(self: Self):
        """
        Load values for the original function or clear optional fields when selecting a different function.
        Values from DC volts are never copied into a current, resistance, or temperature configuration.
        """
        if self.readback is None:
            return

        values = self.readback.values
        same_function = self.function.currentText() == values.function

        range_value = values.range_value if same_function else None
        autorange = values.autorange if same_function else None
        nplc = values.nplc if same_function else None

        # Seed a fresh DC-voltage setup with the capture defaults.
        # Existing measurement settings always come from readback.
        if values.function in ("", "NONE") and self.function.currentText() == "VOLT:DC":
            range_value = RANGE_V
            nplc = NPLC
            autorange = False

        sensor = values.sensor if same_function else None
        thermocouple = values.thermocouple if same_function else None

        range_text = "" if range_value is None else str(range_value)
        nplc_text = "" if nplc is None else str(nplc)

        self.measurement_range.setText(range_text)
        self.nplc.setText(nplc_text)

        self.autorange.clear()
        self.autorange.addItem("Keep hardware setting")
        self.autorange.addItem("On", True)
        self.autorange.addItem("Off", False)

        autorange_index = 0
        if autorange is not None:
            autorange_index = 1 if autorange else 2
        self.autorange.setCurrentIndex(autorange_index)

        self.sensor.clear()
        self.sensor.addItems(("", *TEMPERATURE_SENSORS))

        sensor_text = sensor or ""
        self.sensor.setCurrentText(sensor_text)

        self.thermocouple.clear()
        self.thermocouple.addItems(("", *THERMOCOUPLE_TYPES))
        thermocouple_text = thermocouple or ""
        self.thermocouple.setCurrentText(thermocouple_text)
        self.update_fields()

    def update_fields(self: Self):
        """Enable only fields applicable to the selected function and sensor."""
        function = self.function.currentText()

        supported = self.readback is not None and function in self.readback.channel.functions
        temperature = supported and function == "TEMP"

        ranged = supported and not temperature

        manual_range = ranged and self.autorange.currentData() is not True
        thermocouple = temperature and self.sensor.currentText() == "TC"

        integration = supported and function not in AC_FUNCTIONS

        self.autorange.setEnabled(ranged)
        self.measurement_range.setEnabled(manual_range)
        self.nplc.setEnabled(integration)
        self.sensor.setEnabled(temperature)
        self.thermocouple.setEnabled(thermocouple)

    def edited_values(self: Self) -> ChannelValues:
        """Collect form values for validation before a preview can be shown."""
        name = self.name.text()
        function = self.function.currentText()

        range_text = self.measurement_range.text().strip()
        range_value = float(range_text) if range_text and self.measurement_range.isEnabled() else None

        autorange = self.autorange.currentData()

        nplc_text = self.nplc.text().strip()
        nplc = float(nplc_text) if nplc_text and self.nplc.isEnabled() else None

        sensor = self.sensor.currentText() or None
        thermocouple = self.thermocouple.currentText() or None

        return ChannelValues(name, function, range_value, autorange, nplc, sensor, thermocouple)


class ChannelConfiguration(QDialog):
    """
    Configure DAQ6510 scanner channels through the instrument's SCPI interface.

    The dialog discovers available scanner slots, presents each channel's current:
        * HW state, and lets the user edit its name, measurement function, range, integration time, and temperature sensor settings.

    Edited values are converted into explicit SCPI commands and applied only after validation and user preview.
    """

    def __init__(self: Self, resource: str | None, parent: QWidget):
        super().__init__(parent)
        self.setWindowTitle("Channel configuration | Keithley DAQ6510")
        self.resize(800, 600)

        self.worker: ConfigurationWorker | None = None
        self.on_result: Callable[[object], None] | None = None
        self.state: ScannerState | None = None
        self.readings: dict[int, ChannelReadback] = {}
        self.selected: ChannelReadback | None = None

        # Keep the connection entry usable even when the instrument is absent.
        content = QVBoxLayout(self)
        connection = QHBoxLayout()
        self.resource = QLineEdit()
        if resource:
            self.resource.setText(resource)

        self.resource.setPlaceholderText("Enter a VISA address or let the app automatically search for connected USB instruments.")
        self.discover = button("Read hardware", "mdi6.refresh", primary=True)

        connection.addWidget(self.resource)
        connection.addWidget(self.discover)
        content.addLayout(connection)

        self.hardware = label("", muted=True)
        self.hardware.setWordWrap(True)
        content.addWidget(self.hardware)

        # Scan replacement gets its own tab and confirmation. Editing one
        # channel never replaces the running instrument's scan list.
        self.tabs = QTabWidget()
        self.form = ChannelForm()
        self.tabs.addTab(self.form, "Channel")

        scan = QWidget()
        scan_layout = QFormLayout(scan)
        self.scan_list = QLineEdit()
        self.scan_count = QLineEdit()
        self.scan_info = label("", muted=True)
        self.scan_info.setWordWrap(True)

        self.apply_scan = button("Review scan changes", "mdi6.format-list-checks")
        scan_layout.addRow("Ordered channels", self.scan_list)
        scan_layout.addRow("Scan count (0 = continuous)", self.scan_count)
        scan_layout.addRow(self.scan_info)
        scan_layout.addRow(self.apply_scan)

        self.tabs.addTab(scan, "Scan")
        content.addWidget(self.tabs)

        self.status = label("Read hardware to discover the two scanner slots.", muted=True)
        self.status.setWordWrap(True)
        self.error_detail = ""
        self.error_details = button("Error details", "mdi6.information-outline")
        self.error_details.clicked.connect(lambda: show_error_details(self, self.error_detail))
        self.error_details.hide()

        feedback = QHBoxLayout()
        feedback.addWidget(self.status, 1)
        feedback.addWidget(self.error_details)
        content.addLayout(feedback)

        actions = QHBoxLayout()

        self.save = button("Save INI snapshot", "mdi6.content-save-outline")
        self.apply = button("Review channel changes", "mdi6.cog-outline")
        self.use_channel = button("Use for acquisition", "mdi6.waveform")

        for control in (self.save, self.apply, self.use_channel):
            actions.addWidget(control)

        content.addLayout(actions)

        self.discover.clicked.connect(self.discover_hardware)
        self.form.channel.currentIndexChanged.connect(self.read_selected)
        self.tabs.currentChanged.connect(self.update_controls)
        self.apply.clicked.connect(self.preview_channel)
        self.apply_scan.clicked.connect(self.preview_scan)
        self.use_channel.clicked.connect(self.choose_channel)
        self.save.clicked.connect(self.save_snapshot)
        self.resource.textEdited.connect(self.invalidate)
        self.update_controls()

    def update_controls(self: Self):
        """
        Gate connection controls on worker ownership and edit controls on readback.
        The scope handoff also requires a DC-voltage-capable input.
        """
        ready = self.worker is None
        have_state = ready and self.state is not None
        readback = self.form.readback
        have_channel = ready and readback is not None

        channel_tab = self.tabs.currentIndex() == 0
        self.resource.setEnabled(ready)
        self.discover.setEnabled(ready)
        self.tabs.setEnabled(have_state)

        for editor in (self.form.name, self.form.function):
            editor.setEnabled(have_channel)

        self.apply.setEnabled(have_channel and channel_tab)
        self.apply_scan.setEnabled(have_state)

        self.save.setEnabled(have_state)
        usable = ready and readback is not None and readback.channel.supports_voltage_capture()
        self.use_channel.setEnabled(usable and channel_tab)

    def invalidate(self: Self):
        """Discard stale readback when the operator chooses a different VISA target."""
        self.state = None
        self.form.readback = None

        self.readings.clear()
        self.hardware.clear()

        self.status.setText("Read hardware at the selected VISA address.")
        self.error_details.hide()
        self.update_controls()

    def start_task(self: Self, resource: str | None, action: Callable[[SMUKeithleyDAQ6510], object], on_result: Callable[[object], None], message: str):
        """
        Register the worker and its completion callback before the thread starts.
        While it owns the VISA session, the operator cannot begin another operation or close the dialog.
        """
        if self.worker is not None:
            return

        worker = ConfigurationWorker(resource, action, self)
        self.worker = worker
        self.on_result = on_result
        self.status.setText(message)
        self.error_details.hide()

        worker.finished.connect(self.finish_task)
        self.update_controls()
        worker.start()

    def finish_task(self: Self):
        """Display a result on the GUI thread after the session has closed."""
        worker = self.worker
        callback = self.on_result
        if worker is None:
            return

        self.worker = None
        self.on_result = None

        if worker.failure:
            self.error_detail = worker.failure
            summary = self.error_detail.splitlines()[0]
            self.status.setText(summary)

            self.error_details.show()
            self.discover.setText("Read hardware")

        elif callback is not None:
            callback(worker.result)

        worker.deleteLater()
        self.update_controls()

    def discover_hardware(self: Self):
        """Refresh inventory, routing, and scan metadata from the selected resource."""
        self.invalidate()
        resource = self.resource.text().strip() or None
        self.start_task(resource, read_scanner, self.show_scanner, "Reading scanner slots and scan setup…")

    def show_scanner(self: Self, result: object):
        """Populate the channel picker using the reported inputs in slot order."""
        if not isinstance(result, ScannerState):
            return

        self.state = result
        metadata = f"{result.identity} · {result.line_hz:g} Hz · {result.terminals} terminals"
        summary = "\n".join((metadata, *result.modules))
        self.hardware.setText(summary)

        picker = self.form.channel
        previous = picker.currentData()
        blocked = picker.blockSignals(True)

        picker.clear()
        for channel in result.inputs:
            picker.addItem(channel.title, channel.address)

        if previous is not None:
            index = picker.findData(previous)
            if index >= 0:
                picker.setCurrentIndex(index)
        picker.blockSignals(blocked)

        self.show_scan(result)

        if result.inputs:
            self.read_selected()
        else:
            self.status.setText("No supported physical scanner inputs were found.")

    def show_scan(self: Self, state: ScannerState):
        """Show the scan list and runtime counters returned by the instrument."""
        self.scan_list.setText(state.scan_list)

        scan_count = str(state.scan_count)
        self.scan_count.setText(scan_count)

        details = f"{state.scan_steps} steps · {state.scan_state}\n{state.buffer}: {state.buffered:,} readings"
        self.scan_info.setText(details)

    def read_selected(self: Self):
        """
        Pass the picker's physical address to the backend for live readback.
        Clear the old form data first so it cannot be applied to this input.
        """
        state = self.state
        address = self.form.channel.currentData()
        if state is None or not isinstance(address, int):
            return

        self.form.readback = None
        self.form.details.clear()

        resource = state.resource
        action = partial(read_discovered_channel, state, address)
        status = f"Reading CH{address}…"
        self.start_task(resource, action, self.show_channel, status)

    def show_channel(self: Self, result: object):
        """
        Refresh the editor from the returned settings and cache the result for INI export.
        A changed label updates the existing picker entry.
        """
        if not isinstance(result, ChannelReadback):
            return

        channel = result.channel
        self.readings[channel.address] = result
        name = result.values.label
        state = self.state

        if state is not None and name != channel.label:
            updated_state = state.with_channel_label(channel, name)
            self.state = updated_state
            updated = updated_state.input_at(channel.address)

            picker = self.form.channel
            index = picker.findData(channel.address)
            picker.setItemText(index, updated.title)

        self.form.show_readback(result)
        self.status.setText("Channel settings read from the DAQ6510.")

    def confirm(self: Self, title: str, commands: tuple[str, ...]) -> bool:
        """Show the exact commands and default to keeping the current settings."""
        if not commands:
            self.status.setText("No settings changed.")
            return False

        prompt = QMessageBox(self)
        prompt.setWindowTitle(title)
        prompt.setTextFormat(Qt.TextFormat.PlainText)
        details = "\n".join(commands)

        prompt.setText(f"Send these SCPI commands to the DAQ6510?\n\n{details}")
        prompt.setInformativeText("Each accepted command takes effect immediately.")

        prompt.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel)
        prompt.setDefaultButton(QMessageBox.StandardButton.Cancel)
        return prompt.exec() == QMessageBox.StandardButton.Yes

    def preview_channel(self: Self):
        """
        Preview the backend's channel commands and send the approved plan to the worker.
        The old readback is removed until the worker returns fresh values, including when a write fails partway through.
        """
        state = self.state
        before = self.form.readback

        if state is None or before is None:
            return

        try:
            values = self.form.edited_values()
            commands = channel_commands(before, values, state.line_hz)
        except ValueError as error:
            self.status.setText(str(error))
            return

        if not self.confirm("Apply channel configuration", commands):
            return

        address = before.channel.address
        self.form.readback = None
        self.readings.pop(address, None)

        resource = state.resource
        action = partial(apply_channel_configuration, state, before, values, commands)
        status = "Applying channel settings and reading them back…"
        self.start_task(resource, action, self.show_channel, status)

    def preview_scan(self: Self):
        """
        Ask for explicit confirmation of scan edits.
        Clear the old scan snapshot so the controls wait for the backend's refreshed readback.
        """
        state = self.state
        if state is None:
            return

        try:
            count = int(self.scan_count.text())
            text = self.scan_list.text().strip()
            commands = scan_commands(state, text, count)

        except ValueError as error:
            self.status.setText(str(error))
            return

        if not self.confirm("Apply scan configuration", commands):
            return

        self.state = None
        resource = state.resource
        action = partial(apply_scan_configuration, state, text, count, commands)
        status = "Applying scan settings and reading them back…"
        self.start_task(resource, action, self.show_scanner, status)

    def save_snapshot(self: Self):
        """Save discovered inputs and the settings read for visited channels."""
        state = self.state
        if state is None:
            return

        default_path = Path(CHANNEL_CONFIG_PATH).resolve()
        directory = default_path.parent
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            self.status.setText(str(error))
            return

        suggested_path = str(default_path)
        filename, _ = QFileDialog.getSaveFileName(self, "Save hardware snapshot", suggested_path, "INI files (*.ini)")
        if not filename:
            return

        path = Path(filename)
        readings = tuple(self.readings.values())

        try:
            save_scanner(path, state, readings)
            self.status.setText(f"Saved {path.name}.")
        except (OSError, ValueError) as error:
            self.status.setText(str(error))

    def choose_channel(self: Self):
        """Give the current oscilloscope the selected physical input and verified values."""
        self.selected = self.form.readback
        self.accept()

    def reject(self: Self):
        """Keep the dialog alive until its VISA worker has released the session."""
        if self.worker is None:
            super().reject()
