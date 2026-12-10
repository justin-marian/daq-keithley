"""
Coordinate acquisition and display on the Qt event thread.

Control handlers start and stop workers, select recording destinations, and refresh the view.
VISA communication and capture writes happen in the worker.
"""

import os
import shutil
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from tempfile import TemporaryDirectory
from typing import Self
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QFileDialog

from daq_keithley.constants import DISPLAY_REFRESH_MS
from daq_keithley.constants import RANGE_V
from daq_keithley.constants import SHUNT_OHM

from daq_keithley.instrument import SMUKeithleyDAQ6510
from daq_keithley.plotting import CurrentStatistics
from daq_keithley.plotting import CurrentSummary

from daq_keithley.gui.theme import KEITHLEY_RED
from daq_keithley.gui.theme import controls
from daq_keithley.gui.acquisition import Acquisition
from daq_keithley.gui.acquisition import CaptureSnapshot
from daq_keithley.gui.config import AcquisitionSettings
if TYPE_CHECKING:
    from daq_keithley.gui.window import ScopeWindow


def copy_capture(source: Path, target: Path):
    """
    Publish a completed CSV without leaving a partial destination file.

    Copy to a temporary file beside the destination so the final replace happens on the same FS. 
    Remove the temporary file on failure.
    """
    directory: Path = target.parent
    with NamedTemporaryFile(dir=directory, delete=False) as file:
        temporary = Path(file.name)
    try:
        shutil.copyfile(source, temporary)
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


class ScopeController(QObject):
    """
    Manage the lifetime of a capture and present its state to the operator.

    Start uses temporary CSV storage. 
    Record either streams directly to a chosen file or saves the complete temporary capture after the run. 
    Pause freezes the displayed snapshot without interrupting the instrument or CSV.
    """

    view: "ScopeWindow"
    resource: str | None
    scratch: TemporaryDirectory[str]
    timer: QTimer

    # States of recording into CSV.
    running: bool
    closing: bool
    paused: bool

    # State for the current VISA run and destination selected by Record.
    capture: Acquisition | None
    configuration: AcquisitionSettings | None
    actual_line_hz: float | None
    recording: Path | None

    # State for drawing and pausing the display independently of the worker.
    cached_display: CaptureSnapshot | None
    last_draw: tuple[int, int, float] | None

    def __init__(self: Self, view: "ScopeWindow", resource: str | None):
        super().__init__(view)

        self.view = view
        self.resource = resource
        self.scratch = TemporaryDirectory(prefix="keithley-daq6510-")

        self.capture = None
        self.configuration = None
        self.actual_line_hz = None
        self.recording = None
        self.running = False
        self.closing = False

        self.paused = False
        self.cached_display = None
        self.last_draw = None

        view.settings.changed.connect(self.update_settings)
        view.metrics.scope_changed.connect(self.render)
        view.start.clicked.connect(self.start)
        view.pause.clicked.connect(self.toggle_pause)
        view.stop.clicked.connect(self.stop)
        view.record.clicked.connect(self.record)
        view.csv.clicked.connect(self.export_csv)
        view.png.clicked.connect(self.export_png)

        self.timer = QTimer(self)
        self.timer.setInterval(DISPLAY_REFRESH_MS)
        self.timer.timeout.connect(self.render)
        self.update_settings()

    def active(self: Self) -> bool:
        return self.running

    def update_settings(self: Self):
        self.configuration = self.view.settings.acquisition_settings()

        # A connected instrument supplies the line frequency used for the running preview.
        line_hz: float | None = self.actual_line_hz if self.active() else None
        self.view.metrics.show_nominal(self.configuration, line_hz)

        settings = self.configuration
        if self.capture and self.capture.samples:
            settings = self.capture.settings

        channel_text = ""
        if settings is not None:
            channel_text = f"CH{settings.ch_address}"
            if settings.channel_label:
                channel_text = f"{settings.channel_label} · {channel_text}"

        self.view.channel.setText(channel_text)

        self.render()

    def update_controls(self: Self):
        """Gate controls on form validity, worker state, and available readings."""
        active = self.running
        configured = self.configuration is not None
        recording = self.recording is not None

        capture = self.capture
        streamer = capture.streamer if capture is not None else None

        # What the current run exposes, independent of which button needs it.
        have_samples = capture is not None and capture.samples > 0
        have_stats = streamer is not None and streamer.current_statistics.count > 0

        aborting = capture is not None and capture.stop_event.is_set()
        connecting = active and self.actual_line_hz is None

        can_start = configured and not active
        can_pause = active and not connecting
        can_stop = active and capture is not None and not aborting

        # One gate per control, named after the control rather than the state.
        can_record = not recording and (active or configured)
        can_export = have_samples and not active
        can_save_png = have_samples and have_stats
        record_text = "Recording" if recording else "Record"

        self.view.start.setEnabled(can_start)
        self.view.pause.setEnabled(can_pause)
        self.view.stop.setEnabled(can_stop)
        self.view.record.setEnabled(can_record)
        self.view.record.setText(record_text)
        self.view.csv.setEnabled(can_export)
        self.view.png.setEnabled(can_save_png)

        self.view.channels.setEnabled(not active)
        self.view.settings.lock_acquisition_fields(active)

    def start(self: Self):
        """
        Start a worker using the validated form and chosen recording path.

        Discard the previous display cache before connecting signals to the new worker.
        Use temporary storage when no recording path was selected.
        """
        configuration: AcquisitionSettings | None = self.configuration
        if self.active() or configuration is None:
            return

        if self.capture:
            self.capture.deleteLater()

        self.actual_line_hz = None
        self.cached_display = None
        self.last_draw = None

        # Start stages an exportable CSV. Record streams to the chosen path.
        path: Path | None = self.recording
        if path is None:
            directory = Path(self.scratch.name)
            path = directory / "capture.csv"

        capture = Acquisition(configuration, path, self.resource, self)
        self.capture = capture
        capture.connected.connect(self.connected)
        capture.finished.connect(self.finished)

        self.view.set_status("Connecting", "mdi6.lan-pending", color=controls()["wait"])
        self.view.message.setText("Opening a VISA session with the DAQ6510\u2026")
        self.view.message.setToolTip("")

        self.running = True
        capture.start()
        self.timer.start()
        self.update_settings()

    def connected(self: Self, resource: str, line_hz: float):
        """Show instrument timing once setup has completed and the run can start."""
        capture: Acquisition | None = self.capture
        if capture is None or capture.stop_event.is_set():
            return

        self.actual_line_hz = line_hz
        self.view.set_status("Acquiring", "mdi6.lan-connect", resource, color=controls()["active"])

        message = f"Instrument line frequency {line_hz:g} Hz. Pause freezes the display. Stop ends acquisition."
        self.view.message.setText(message)
        self.update_settings()

    def stop(self: Self):
        capture: Acquisition | None = self.capture

        if self.active() and capture is not None:
            capture.stop_event.set()
            self.view.set_status("Stopping", "mdi6.stop-circle-outline", color=controls()["wait"])
            self.update_controls()

    def toggle_pause(self: Self):
        """Freeze or resume the view while acquisition continues in the worker."""
        self.paused = not self.paused
        text: str = "Resume" if self.paused else "Pause"

        self.view.pause.setText(text)
        self.view.settings.time_window.setDisabled(self.paused)
        self.render()

    def render(self: Self):
        """
        Refresh the plot, statistics, and quality flags from one snapshot.

        A paused view keeps its previous snapshot.
        The waveform always uses the selected time window.
        The statistics selector can summarize that window or display the worker's cumulative reading statistics.
        """
        window_s = self.view.settings.window_s()

        capture: Acquisition | None = self.capture
        points: list[tuple[float, float]]

        full: CurrentSummary
        samples: int
        quality: str
        peaks: tuple[tuple[float, float], ...] = ()
        peak_count = 0

        if capture is not None:
            # Pause holds the last refresh while the worker keeps writing the CSV.
            snapshot: CaptureSnapshot | None = self.cached_display
            if snapshot is None or not self.paused:
                snapshot = capture.snapshot(window_s)
                self.cached_display = snapshot
            points, full, samples, quality, peaks, peak_count = snapshot
        else:
            points = []
            statistics = CurrentStatistics()
            full = statistics.summary()
            samples = 0
            quality = ""

        settings: AcquisitionSettings | None = self.configuration
        if samples and capture is not None:
            settings = capture.settings

        voltage: float = RANGE_V
        shunt: float = SHUNT_OHM
        if settings is not None:
            voltage = settings.voltage_range
            shunt = settings.shunt_ohm

        full_scale_ma = SMUKeithleyDAQ6510.voltage_to_current_ma(voltage, shunt)
        draw: tuple[int, int, float] = (samples, window_s, full_scale_ma)
        if draw != self.last_draw:
            self.view.waveform.update_trace(points, window_s, full_scale_ma, peaks, peak_count)
            self.last_draw = draw

        values: CurrentSummary
        if self.view.metrics.visible.isChecked():
            currents: Iterator[float] = (current for _, current in points)
            values = CurrentStatistics.from_currents(currents)
        else:
            values = full

        self.view.metrics.show_current(values)

        if samples:
            note = f"{samples:,} samples received"
            if quality:
                note = f"{note} \u00b7 {quality}"
        else:
            note = "No data received. Invalid and out-of-range readings are excluded."
        self.view.metrics.note.setText(note)
        self.update_controls()

    def finished(self: Self):
        """
        Finish recording and expose the captured data after the worker exits.
        Use the final snapshot even when the display was paused. 
        Save any requested recording once the source CSV is closed, restore the form, and finish a window close that was deferred during acquisition.
        """
        self.running = False
        self.timer.stop()

        if self.paused:
            self.toggle_pause()

        self.actual_line_hz = None

        capture: Acquisition | None = self.capture
        if capture is None:
            return

        if capture.failure:
            detail: str = capture.failure
            lines = detail.splitlines()
            summary: str = lines[0]

            self.view.set_status("Disconnected", "mdi6.lan-disconnect", detail, color=KEITHLEY_RED)
            self.view.message.setText(summary)
            self.view.message.setToolTip(detail)
        else:
            stopped = capture.stop_event.is_set()
            status: str = "Stopped" if stopped else "Complete"
            message: str = "Acquisition stopped." if stopped else "Acquisition complete."

            self.view.set_status(status, "mdi6.check-circle-outline", color=controls()["active"])
            self.view.message.setText(message)

        if self.recording is not None and capture.samples:
            if capture.path == self.recording:
                message = f"Saved {self.recording.name}"
                destination_text = str(self.recording)

                self.view.message.setText(message)
                self.view.message.setToolTip(destination_text)
            else:
                self.save_csv(self.recording)

        self.recording = None
        self.update_settings()
        if self.closing:
            self.view.close()

    def choose_path(self: Self, title: str, suffix: str, channel: str) -> Path | None:
        """Suggest a capture filename from its channel and the current time."""
        now = datetime.now()
        timestamp = now.strftime("%Y%m%d_%H%M%S")
        filename = f"daq_measure_CH{channel}_{timestamp}.{suffix}"

        file_type = suffix.upper()
        file_filter = f"{file_type} (*.{suffix})"

        dialog = QFileDialog(self.view, title)

        dialog.setAcceptMode(QFileDialog.AcceptMode.AcceptSave)
        dialog.setNameFilter(file_filter)
        dialog.setDefaultSuffix(suffix)
        dialog.selectFile(filename)

        if not dialog.exec():
            return None

        files = dialog.selectedFiles()
        selected: str = files[0]
        return Path(selected)

    def record(self: Self):
        """Select a permanent CSV destination for a new or ongoing run.

        A new recording goes directly to the selected file.
        An ongoing run keeps its open CSV and exports it when the worker finishes:
            * the recording includes readings captured before Record was clicked.
        """
        capture: Acquisition | None = self.capture

        was_active = self.active()
        if was_active and capture is not None:
            channel: str = capture.settings.ch_address
        else:
            channel = self.view.settings.channel_address()

        destination = self.choose_path("Record acquisition to CSV", "csv", channel)
        if destination is None:
            return

        # The worker may finish while the native file chooser runs its event loop.
        if was_active and not self.active():
            if capture is not None and capture.samples:
                self.save_csv(destination)
            return

        self.recording = destination
        if self.active():
            message = f"Recording will be saved to {destination.name} when acquisition ends."
            self.view.message.setText(message)
            self.update_controls()
        else:
            self.start()

    def save_csv(self: Self, destination: Path):
        capture: Acquisition | None = self.capture
        if capture is None:
            return

        try:
            source = capture.path.resolve()
            target = destination.resolve()
            if source != target:
                copy_capture(source, target)

            message = f"Saved {destination.name}"
            destination_text = str(destination)

            self.view.message.setText(message)
            self.view.message.setToolTip(destination_text)

        except OSError as error:
            message = f"Could not save CSV. {error}"
            self.view.message.setText(message)

    def export_csv(self: Self):
        """Copy the finished capture, including invalid rows, to a chosen CSV."""
        capture: Acquisition | None = self.capture
        if capture is None:
            return

        channel: str = capture.settings.ch_address
        destination = self.choose_path("Export acquisition CSV", "csv", channel)
        if destination is not None:
            self.save_csv(destination)

    def export_png(self: Self):
        """Export the plot as displayed, including any paused time window."""
        capture: Acquisition | None = self.capture
        if capture is None:
            return

        channel: str = capture.settings.ch_address
        destination = self.choose_path("Save waveform image", "png", channel)
        if destination is not None:
            try:
                self.view.waveform.save_png(destination)
                message = f"Saved {destination.name}"
                self.view.message.setText(message)
            except OSError as error:
                message = f"Could not save PNG. {error}"
                self.view.message.setText(message)

    def close(self: Self) -> bool:
        """Allow the window to close once the worker releases its capture file."""
        if self.active():
            # Let the worker abort, drain, and close VISA before removing its scratch file.
            self.closing = True
            self.stop()
            return False
        self.scratch.cleanup()
        return True
