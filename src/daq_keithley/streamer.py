"""
Stream the DAQ6510 circular buffer into a CSV while the trigger model runs.
The instrument supplies both the readings and their relative timestamps:
    * 1. Tracking which buffer slots have already been drained:
    *    converts shunt voltage into milliamps, and surfaces data loss or invalid readings as they occur.
    * 2. Everything is driven from a background thread, so the caller can keep a UI responsive while a long capture is in progress.
"""

import csv
import logging
import math
import threading
import time
from collections import deque
from collections.abc import Callable
from collections.abc import Iterable
from pathlib import Path
from typing import ClassVar
from typing import Protocol
from typing import Self
from typing import TextIO

from daq_keithley.constants import MAX_FETCH_READINGS
from daq_keithley.constants import OVERFLOW_LEVEL
from daq_keithley.constants import POLL_SLEEP_S
from daq_keithley.constants import PROGRESS_EVERY_S
from daq_keithley.constants import START_GRACE_S
from daq_keithley.constants import SHUNT_OHM, TIME_WINDOWS_S

from daq_keithley.instrument import SMUKeithleyDAQ6510
from daq_keithley.plotting import CurrentStatistics

logger = logging.getLogger(__name__)


class CsvRowsWriter(Protocol):
    """The CSV writer operation used when a buffer block is ready."""

    def writerows(self: Self, rows: Iterable[Iterable[str]], /): ...


class BufferStreamer(threading.Thread):
    """
    Drain a configured acquisition until its trigger completes or is stopped.

    Reading positions are tracked as monotonically increasing sequence numbers, 
    deliberately separate from the one of the slots of the instrument buffer: 
        * once the ring wraps, slot numbers repeat while the sequence numbers never do. 

    If the instrument overwrites readings before a transfer, they are accounted as lost and the drain resumes at the oldest slot still held.
    The poll interval must be shorter than one lap of the ring, otherwise successive wraps are indistinguishable.
    """

    ACTIVE: ClassVar[set[str]] = {"RUNNING", "WAITING"}
    FINISHED: ClassVar[set[str]] = {"IDLE", "ABORTED"}

    def __init__(
        self: Self,
        daq: SMUKeithleyDAQ6510,
        csv_file: Path,
        stop_event: threading.Event,
        expected_count: int | None,
        interval_s: float,
        shunt_ohm: float = SHUNT_OHM,
        on_readings: Callable[[list[tuple[float, float]]], None] | None = None
    ):
        super().__init__(name="stream", daemon=True)

        self.daq = daq
        self.csv_file = csv_file
        self.stop_event = stop_event
        self.expected_count = expected_count
        self.shunt_ohm = shunt_ohm
        self.on_readings = on_readings

        self.error: BaseException | None = None
        self.aborted = False

        # Timestamp checks can flag possible loss even when the write head has wrapped.
        # Allow 2.5 expected intervals plus 1 ms before reporting a gap.
        self.gap_limit_s: float = 2.5 * interval_s + 1e-3
        self.gaps = 0
        self.max_gap_s = 0.0
        self.order_errors = 0

        # Sequence-number bookkeeping:
        #
        # Three counters track the run from different angles: 
        #  * how many readings the instrument has produced so far, 
        #  * how far the drain has progressed (counting both copied and skipped positions),
        #  * how many positions fell behind the write head before they could be copied. 
        # 
        # The fourth value remembers the last observed write head, so each poll can turn the raw slot
        # number into a wrap-aware advance rather than a delta that goes backwards when the ring rolls over.
        self.capacity: int = daq.capacity
        self.prev_end = 0
        self.total_written = 0  # readings the instrument has produced (sequence numbers 1..N)
        self.total_saved = 0    # last accounted position, including overwritten readings

        self.lost = 0
        self.overflows = 0
        self.invalid = 0

        # Running statistics, kept here so the report does not need to re-read the CSV.
        self.current_statistics = CurrentStatistics()

        # A peak needs a following sample. Hold one CSV row across drains so
        # a peak at the boundary between instrument blocks is still marked.
        self.pending_row: tuple[str, str, str] | None = None
        self.previous_point = (math.nan, math.nan)
        self.pending_point = (math.nan, math.nan)
        self.peak_count = 0
        self.recent_peaks: deque[tuple[float, float]] = deque()
        self.first_t: float | None = None
        self.last_t: float | None = None
        self.dt_min: float = math.inf
        self.dt_max: float = 0.0

    def slot(self: Self, sequence: int) -> int:
        """Map a logical reading number to its circular buffer slot."""
        return ((sequence - 1) % self.capacity) + 1

    def run(self: Self):
        """Record failures for the caller and abort the trigger if streaming fails."""
        try:
            self.run_stream()
        except BaseException as error:  # reported to the main thread
            self.error = error
            self.daq.abort()

    def run_stream(self: Self):
        """
        Start the acquisition, poll the write head, and drain the final readings.
        A stop request aborts the trigger once; the loop keeps running until the instrument reports a finished state and its remaining readings have reached the CSV.
        The startup grace period guards against a stale IDLE reply immediately after INIT, since the instrument refreshes its trigger state only every **100 ms**.
        """
        with open(self.csv_file, "w", newline="", encoding="utf-8") as file:
            writer = csv.writer(file)
            writer.writerow(["elapsed_s", "voltage_V", "current_ma", "peak_current_ma"])

            self.daq.start()
            started = time.perf_counter()

            saw_active = False
            abort_sent = False
            last_progress: float = started

            try:
                while True:
                    # A stop request aborts the trigger exactly once.
                    if self.stop_event.is_set() and not abort_sent:
                        message = "Stopping: aborting the trigger model and saving what was measured..."
                        logger.info(message)
                        self.daq.abort()
                        abort_sent = True
                        self.aborted = True

                    # State is read BEFORE draining:
                    # If it already says finished, the drain below is the last one,
                    # so this iteration's fetched block is guaranteed to include everything the instrument produced.
                    state = self.daq.trigger_state()

                    if state in self.ACTIVE:
                        saw_active = True
                    if state == "FAILED":
                        raise RuntimeError("DAQ6510 trigger model ended in state FAILED.")

                    fetched = self.drain_buffer(writer, file)

                    # Progress is logged on a wall-clock cadence, not per iteration, so a fast poll does not flood the console.
                    now = time.perf_counter()
                    if now - last_progress >= PROGRESS_EVERY_S:
                        last_progress = now
                        elapsed_s: float = self.last_t or 0.0
                        progress = f"  {self.total_saved:,} readings saved, t = {elapsed_s:.1f} s, state {state}"
                        logger.info(progress)

                    if state in self.FINISHED:
                        # Trust IDLE only when the run has been seen active, was aborted, produced the expected count, or outlived the grace period.
                        # A finished state observed before any of those is a stale reply from a previous run and must not end the loop.
                        reached: bool = self.expected_count is not None and self.total_saved >= self.expected_count
                        trusted: bool = saw_active or abort_sent or reached or now - started > START_GRACE_S

                        # The drain has caught up with the write head, so there is nothing more to fetch.
                        if trusted and self.total_saved >= self.total_written:
                            break

                    # An EMPTY trigger state after the grace period means no template was ever loaded;
                    # This is a configuration failure, not a normal end of run.
                    if state == "EMPTY" and now - started > START_GRACE_S:
                        raise RuntimeError("DAQ6510 trigger model is EMPTY; the template was not loaded.")

                    # Sleep only when the drain found nothing.
                    # A burst of new readings is copied without waiting a poll interval between each one.
                    if not fetched:
                        time.sleep(POLL_SLEEP_S)
            finally:
                if self.pending_row is not None:
                    writer.writerow((*self.pending_row, ""))
                    self.pending_row = None

    def update_write_position(self: Self) -> int:
        """
        Advance the logical write position and return the readings held.

        While the buffer is still filling, its count is an exact position and is used to resync the sequence number.
        Once full, only the change in the newest slot is available, so the advance is derived from that and corrected for wraparound.
        Any unread slots already overwritten by the instrument are skipped and counted as lost.
        """
        count, end = self.daq.buffer_position()
        if count == 0:
            return 0

        # The newest slot only moves forward, except across a wrap; a negative delta means the write pointer crossed the end of the buffer.
        delta: int = end - self.prev_end
        if delta < 0:
            delta += self.capacity
        self.prev_end = end

        self.total_written += delta

        # Until the buffer has wrapped, the count is exact: use it to resync the sequence number.
        if count < self.capacity:
            self.total_written = count

        # Overwrite test: the oldest reading still held must not be newer than the next unsaved one.
        oldest: int = self.total_written - min(count, self.capacity) + 1
        if oldest > self.total_saved + 1:
            lost: int = oldest - (self.total_saved + 1)
            self.lost += lost
            self.total_saved = oldest - 1

            warning = f"WARNING: {lost:,} readings were overwritten before they could be copied. Lower the rate or the NPLC load on the PC."
            logger.warning(warning)

        return count

    def drain_buffer(self: Self, writer: CsvRowsWriter, file: TextIO) -> bool:
        """
        Copy readings up to the write position observed at the start of this drain.

        Split transfers at the end of the ring or at the fetch limit.
        Flush each block before moving on. 
        Return whether any slots were copied so the caller can avoid sleeping while there is work to do.
        """
        self.update_write_position()
        fetched = False

        while self.total_saved < self.total_written:
            first_seq: int = self.total_saved + 1
            first_slot = self.slot(first_seq)

            # Never cross the physical end of the buffer in a single TRAC:DATA? call.
            pending: int = self.total_written - self.total_saved
            slots_until_wrap: int = self.capacity - first_slot + 1

            # Fetch data received, number of blocks do not overflow the buffer limit.
            n: int = min(pending, MAX_FETCH_READINGS, slots_until_wrap)
            last_slot: int = first_slot + n - 1
            rows = self.daq.fetch_block(first_slot, last_slot)

            self.store_readings(rows, writer)
            file.flush()

            self.total_saved += n
            fetched = True

        return fetched

    def store_readings(self: Self, rows: list[tuple[float, float]], writer: CsvRowsWriter):
        """
        Write instrument readings and update the run's statistics.

        Each row carries a voltage in volts and an elapsed time in seconds.
        Invalid and out-of-range readings still reach the CSV, but as NaN, so the trace shows a gap instead of a fabricated value.

        The display callback, when set, receives seconds-and-milliamps pairs.
        A reading whose timestamp cannot be placed on the plot is dropped from that callback while remaining in the CSV.

        Time statistics (min and max spacing, order errors, gaps) only consider readings with a usable timestamp, since a NaN time cannot be compared.
        """
        out: list[tuple[str, str, str, str]] = []
        live: list[tuple[float, float]] = []

        for voltage_v, relative_s in rows:
            valid_time: bool = math.isfinite(relative_s)

            # Bad timestamp or NaN/inf voltage counts as invalid.
            if not valid_time or not math.isfinite(voltage_v):
                self.invalid += 1
                current_ma: float = math.nan

            # Beyond the configured range counts as overflow.
            elif abs(voltage_v) > OVERFLOW_LEVEL:
                self.overflows += 1
                current_ma = math.nan

            # In range converted; a non-finite result is invalid too.
            else:
                current_ma = self.daq.voltage_to_current_ma(voltage_v, self.shunt_ohm)
                if not math.isfinite(current_ma):
                    self.invalid += 1
                    current_ma = math.nan

            self.current_statistics.add(current_ma)

            if self.on_readings is not None and valid_time:
                live.append((relative_s, current_ma))

            row = (f"{relative_s:.9f}", f"{voltage_v:.12g}", f"{current_ma:.6f}")
            point = (relative_s, current_ma)
            marked = self.mark_peak(row, point)
            if marked is not None:
                out.append(marked)

            if not valid_time:
                continue

            # Spacing stats need a previous reading; the first valid one seeds
            # the baseline without producing a delta, so it only sets first time and last time below.
            if self.last_t is not None:
                dt: float = relative_s - self.last_t
                self.dt_min = min(self.dt_min, dt)
                self.dt_max = max(self.dt_max, dt)

                if dt <= 0.0:
                    self.order_errors += 1
                elif dt > self.gap_limit_s:
                    self.gaps += 1
                    self.max_gap_s = max(self.max_gap_s, dt)

            if self.first_t is None:
                self.first_t = relative_s
            self.last_t = relative_s

        writer.writerows(out)
        if self.on_readings is not None:
            self.on_readings(live)

    def mark_peak(self: Self, row: tuple[str, str, str], point: tuple[float, float]) -> tuple[str, str, str, str] | None:
        """
        Finalize the previous row once its right neighbor arrives.

        Count strict local maxima on the signed current trace. Invalid
        values, repeated timestamps, and time gaps break the comparison.
        """
        left_t, left = self.previous_point
        center_t, center = self.pending_point
        right_t, right = point
        peak_value = ""
        if (
            0 < center_t - left_t <= self.gap_limit_s
            and 0 < right_t - center_t <= self.gap_limit_s
            and center > left and center > right
        ):
            peak_value = f"*{center:.6f}"
            self.peak_count += 1
            self.recent_peaks.append(self.pending_point)

        cutoff = right_t - TIME_WINDOWS_S[-1]
        while self.recent_peaks and self.recent_peaks[0][0] < cutoff:
            self.recent_peaks.popleft()

        pending = self.pending_row
        self.previous_point = self.pending_point
        self.pending_point = point
        self.pending_row = row
        if pending is None:
            return None
        return (*pending, peak_value)

    def report_run(self: Self, requested_rate_hz: float):
        """
        Report data quality and timing using the instrument's timestamps:

        Timing needs at least two readings and an increasing span.
        Losses and timestamp anomalies are logged before the rate estimate so an unreliable capture is flagged before its numbers are shown.
        The achieved rate uses logical reading positions, so overwritten slots can contribute to the estimate even though they have no CSV row.
        """
        n: int = self.total_saved

        logger.info("")
        logger.info(f"Measurement finished. Samples: {n:,}")
        logger.info(f"CSV file: {self.csv_file}")

        # Build every warning first, then emit them in order. That keeps the
        # conditions separate from the logging call so each reads on its own.
        expected = self.expected_count
        shortfall = not self.aborted and expected is not None and n + self.lost < expected

        gap_limit_ms: float = self.gap_limit_s * 1000
        max_gap_ms: float = self.max_gap_s * 1000

        warnings: list[str] = []
        if self.lost:
            warnings.append(f"WARNING: {self.lost:,} readings were lost (buffer overwritten).")
        if self.order_errors:
            warnings.append(f"WARNING: {self.order_errors:,} timestamps were not increasing. The buffer was overwritten faster than it was read; the data in the CSV is NOT reliable.")
        if self.gaps:
            warnings.append(f"WARNING: {self.gaps:,} timestamp gaps larger than {gap_limit_ms:.1f} ms (largest {max_gap_ms:.1f} ms); readings may be missing.")
        if shortfall:
            warnings.append(f"WARNING: only {n:,} of {expected:,} requested readings were obtained.")
        if self.overflows:
            warnings.append(f"WARNING: {self.overflows:,} readings were out-of-range (> range); stored as nan current.")
        if self.invalid:
            warnings.append(f"WARNING: {self.invalid:,} readings were invalid; stored as nan current.")

        for warning in warnings:
            logger.warning(warning)

        # Rate estimation needs a rising timestamp span. Each precondition is its own guard so the failure mode is obvious at a glance.
        if n < 2:
            return
        if self.first_t is None or self.last_t is None:
            return
        if self.last_t <= self.first_t:
            return

        span_time: float = self.last_t - self.first_t
        achieved_rate_hz: float = (n - 1) / span_time
        achieved_period: float = 1 / achieved_rate_hz
        mean_period_ms: float = 1000.0 / achieved_rate_hz
        min_period_ms: float = self.dt_min * 1000
        max_period_ms: float = self.dt_max * 1000

        logger.info(f"Time span    : {span_time:.3f} s (DAQ6510 timestamps)")
        logger.info(f"Sample rate  : {achieved_rate_hz:.3f} readings/s achieved, {requested_rate_hz:g} requested")
        logger.info(f"Sample period: min {min_period_ms:.4f} ms, mean {mean_period_ms:.4f} ms, max {max_period_ms:.4f} ms")

        error_pct: float = (achieved_rate_hz - requested_rate_hz) / requested_rate_hz * 100.0
        if abs(error_pct) <= 1.0:
            return

        # Overhead from the extra seconds per reading beyond the requested period.
        # Asking for that much less gets the achieved rate back to the request.
        requested_period: float = 1.0 / requested_rate_hz
        overhead: float = achieved_period - requested_period
        corrected: float | None = None
        if overhead > 0 and requested_period > overhead:
            corrected = 1.0 / (requested_period - overhead)

        hint: str = ""
        if corrected is not None:
            hint = f" Try -s {corrected:.2f} to compensate the instrument overhead."

        logger.info(f"Rate is {error_pct:+.1f} % from the request.{hint}")
