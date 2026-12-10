"""
Bridge the instrument streamer thread to the Qt display thread.
    * 1. A worker thread owns the VISA session and drives the capture.
    * 2. The GUI thread only ever reads copies of the visible waveform plus 
    *    a summary of the full acquisition, so it never blocks on the instrument.
"""

from collections import deque
from collections.abc import Iterator
from pathlib import Path
from threading import Event
from threading import Lock
from typing import Self
from typing import TypeAlias

from PySide6.QtCore import QThread
from PySide6.QtCore import QObject
from PySide6.QtCore import Signal

from daq_keithley.constants import TIME_WINDOWS_S

from daq_keithley.channels import resolve_channel
from daq_keithley.connection import open_daq
from daq_keithley.instrument import sample_interval_s
from daq_keithley.streamer import BufferStreamer

from daq_keithley.plotting import CurrentStatistics
from daq_keithley.plotting import CurrentSummary

from daq_keithley.gui.config import AcquisitionSettings

# The waveform, run summary, quality flags, and peaks are published together.
CaptureSnapshot: TypeAlias = tuple[
    list[tuple[float, float]],                  # 1. Visible waveform readings as (s, mA).
    CurrentSummary,                             # 2. Cumulative summary statistics for the full acquisition.
    int, str,                                   # 3. Total count of received readings, including invalid and out-of-range readings.
                                                #    Quality warning text describing invalid readings, lost data, gaps, or ordering issues.
    tuple[tuple[float, float], ...],            # 4. Recent peak markers as (s, mA).
    int                                         # 5. Cumulative count of detected peaks.
]


class Acquisition(QThread):
    """
    Run one capture off the GUI thread and retain a bounded trace.

    Only the widest display window is kept in memory for plotting. 
    The full CSV and the full-run statistics live in the streamer as the data arrives.
    Reading a display snapshot therefore never waits on a VISA command.
    """

    #! Instrument name and resource line frequency (real aperture)
    connected = Signal(str, float)

    def __init__(self: Self, settings: AcquisitionSettings, path: Path, resource: str | None, parent: QObject | None = None):
        super().__init__(parent)

        self.settings = settings
        self.path = path
        self.resource = resource

        # Cross-thread coordination: the stop flag is set by the GUI.
        # The lock guards the display state shared with snapshots.
        self.stop_event = Event()
        self.lock = Lock()
        self.points: deque[tuple[float, float]] = deque()

        # Streamer is created once VISA is open. 
        # It may be not initialized while the worker is idle or has already failed.
        self.streamer: BufferStreamer | None = None

        # Display state starts empty so a snapshot before the first block renders 0 and a clean quality note.
        statistics = CurrentStatistics()
        self.statistics = statistics.summary()

        self.samples = 0
        self.quality = ""
        self.peaks: tuple[tuple[float, float], ...] = ()
        self.peak_count = 0
        self.failure = ""

    def run(self: Self):
        """
        Own VISA setup, streaming, and cleanup for the lifetime of the worker.

        A stop request can arrive while VISA is busy, so it is re-checked around configuration.
        The connected signal is published only after configuration succeeds, then streaming runs on this thread.
        Any failure is stashed for the GUI to report once the worker finishes.
        """
        try:
            with open_daq(self.resource) as daq:
                if self.stop_event.is_set():
                    return

                settings: AcquisitionSettings = self.settings
                channel = resolve_channel(daq, settings.ch_address)

                samples_count: int | None = settings.samples_count
                shunt_ohm: float = settings.shunt_ohm

                daq.prepare_acquisition(
                    channel, 
                    settings.nplc, settings.rate_hz, 
                    settings.duration_s, samples_count,
                    settings.voltage_range, settings.autozero, settings.autorange,
                    shunt_ohm
                )

                # Stop may arrive while VISA opens or the driver configures the trigger.
                if self.stop_event.is_set():
                    return

                # A reading cannot be shorter than its integration, so the effective interval
                # is the larger of what was requested and what the instrument can actually deliver.
                requested_interval_s: float = sample_interval_s(settings.rate_hz)
                aperture_s: float = daq.aperture_s
                interval_s: float = max(requested_interval_s, aperture_s)

                streamer = BufferStreamer(
                    daq, self.path, self.stop_event,
                    samples_count, interval_s, shunt_ohm, 
                    self.collect
                )

                # Publish the streamer before signalling connected so a snapshot,
                # the GUI thread can find it as soon as the signal fires.
                self.streamer = streamer
                self.connected.emit(daq.resource_name, daq.line_hz)

                streamer.run()
                if streamer.error is not None:
                    raise streamer.error

                # Final summary updates the cumulative statistics.
                # The empty block republishes display state without adding points.
                streamer.report_run(settings.rate_hz)
                self.collect([])

        except Exception as error:
            self.failure = str(error)

    def collect(self: Self, points: list[tuple[float, float]]):
        """
        Accept a block from the streamer and publish the updated display state.

        Retained display points stay in timestamp order so a snapshot can stop at its time cutoff.
        Backward timestamps still reach the CSV and are reflected in the quality counters; 
        dropping old display points leaves the cumulative statistics intact.

        Everything is published under one lock so a GUI refresh sees readings and statistics from the same buffer block.
        """
        streamer: BufferStreamer | None = self.streamer
        # No active acquisition; nothing to publish.
        if streamer is None:
            return

        with self.lock:
            # Keep the deque ordered. A backward timestamp would break the snapshot cutoff and the popleft trim.
            # It is skipped here, but still reaches the CSV via the streamer.
            for point in points:
                if not self.points or point[0] >= self.points[-1][0]:
                    self.points.append(point)

            # Trim to the widest window the GUI can request; narrower windows are sliced from this at snapshot time.
            if self.points:
                latest: float = self.points[-1][0]
                maximum_window_s: int = TIME_WINDOWS_S[-1]
                cutoff: float = latest - maximum_window_s
                while self.points[0][0] < cutoff:
                    self.points.popleft()

            # Statistics come from the streamer's cumulative counters, not from
            # the trimmed display deque, so trimming above cannot skew them.
            self.statistics = streamer.current_statistics.summary()
            self.peaks = tuple(streamer.recent_peaks)
            self.peak_count = streamer.peak_count
            self.samples = streamer.current_statistics.count + streamer.invalid + streamer.overflows

            # Only non-zero counters make it into the note, so a clean run shows an empty string rather than a row of zeros.
            flags: tuple[tuple[int, str], ...] = (
                (streamer.invalid,      "invalid"),
                (streamer.overflows,    "out-of-range"),
                (streamer.lost,         "lost"),
                (streamer.gaps,         "timestamp gaps"),
                (streamer.order_errors, "out-of-order")
            )
            warnings: list[str] = [f"{count:,} {name}" for count, name in flags if count]
            self.quality = " \u00b7 ".join(warnings)

    def snapshot(self: Self, window_s: int) -> CaptureSnapshot:
        """
        Return the visible trace and cumulative acquisition state.

        The trace covers the trailing window back from the newest retained instrument timestamp, in chronological order. 
        No retained points yields an empty trace; non-finite currents are kept so gaps stay visible in the plot.

        The remaining values are the full-run current summary, the count of received readings, and the quality note.
        The count includes invalid and out-of-range rows but excludes overwritten readings. 
        Peak markers and the cumulative peak count come from the same buffer update.
        """
        with self.lock:
            points: list[tuple[float, float]] = []
            if self.points:
                cutoff: float = self.points[-1][0] - window_s

                # The deque is ordered, so no earlier point can reenter the window.
                recent_points: Iterator[tuple[float, float]] = reversed(self.points)
                for point in recent_points:
                    if point[0] < cutoff:
                        break
                    points.append(point)
                points.reverse()

            statistics = self.statistics
            samples = self.samples
            quality = self.quality
            peaks = self.peaks
            peak_count = self.peak_count

        return (points, statistics, samples, quality, peaks, peak_count)
