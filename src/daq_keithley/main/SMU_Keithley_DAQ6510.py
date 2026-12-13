"""Measure off-supply current with a Keithley DAQ6510.

Setup and entry points
  Run ``uv sync`` from the project directory with Python 3.12 or later.
  The instrument also needs an available VISA backend such as NI-VISA.

  GUI: ``uv run python -m daq_keithley --gui``
  CLI: ``uv run python -m daq_keithley -ch 102 -d 600 -s 100 -n 0.1``
  Single file: ``uv run python src/daq_keithley/main/SMU_Keithley_DAQ6510.py --gui``

Acquisition and display
  The DAQ6510 measures DC voltage across a shunt. The software converts that
  voltage to milliamps. SimpleLoop acquires a fixed reading count and
  DurationLoop acquires for a configured time. Both use the instrument clock
  and record elapsed time with each voltage sample in defbuffer1.

  A worker polls the trigger state and the buffer write position, copies
  completed readings in binary blocks, and flushes each block to CSV. Reading
  a block leaves the instrument buffer intact. The GUI draws a bounded time
  window from worker snapshots and can display statistics for the window or
  the entire run. Pausing the display does not pause acquisition.

Timing (read this if the rate is not what you expect):
  Requested interval = 1 / rate
  Aperture           = NPLC / line frequency      (50 Hz mains: 1 NPLC = 20 ms, 0.1 NPLC = 2 ms)
  Trigger delay      = max(0, interval - aperture)

  A reading cannot be shorter than its aperture. On a 50 Hz line NPLC 1 therefore limits the
  instrument to 50 readings/s no matter what -s says. For 100 readings/s use NPLC <= 0.5
  (0.1 is a good compromise). The script checks this after connecting and tells you.
  Instrument overhead adds a few tens of microseconds per reading, so the achieved rate is
  slightly below the request; the final summary reports the real rate from the instrument's own
  timestamps and suggests a corrected -s value if you need to hit the rate exactly.

Default measurement settings:
  Voltage range : 0.1 V (the DAQ6510 smallest DCV range; 0.01 was silently rounded up to this)
                  0.1 V on a 0.1 Ohm shunt = 1 A full scale (+20 % out-of-range)
  Shunt resistor: 0.1 Ohm
  Autozero      : OFF  (autozero doubles the conversion time)
  Auto delay    : OFF

Buffer behaviour:
  defbuffer1 is made as large as the instrument allows (up to ~6 million readings, about 16 hours
  at 100 Hz) and runs in continuous (circular) mode. Slots are numbered 1..capacity.
  The stream thread tracks the instrument write head (TRACe:ACTual:END?) and its own read pointer.
  The streamer reports overwritten readings it can identify from successive write positions.
  Timestamp gaps help flag loss the position alone cannot resolve. A logical reading number
  maps to its physical slot using slot = ((seq - 1) mod capacity) + 1.

Connection (VI_ERROR_RSRC_NFOUND):
  One single VISA ResourceManager is used for discovery and for opening (the old script closed
  the manager after discovery and created a second one). Discovery is retried, a pyvisa-py
  fallback is tried, and --resource lets you give the exact VISA string. On failure a checklist
  of the usual causes is printed together with every resource that VISA could see.

Output:
  The CSV contains elapsed_s, voltage_V, and current_ma. Elapsed time is the
  instrument's relative timestamp. Invalid or out-of-range current is stored
  as nan. The CLI plot can reduce the displayed point count while retaining
  extrema. The GUI can export the current waveform view directly as a PNG.

References:
  Keithley Instruments, DAQ6510 Data Acquisition and Multimeter System Reference Manual,
  DAQ6510-901-01 Rev. C, June 2024.
    2-16...2-17     USB communication and VISA resource string
    12-57...12-58   FORMat:BORDer (default SWAPped = little endian), FORMat[:DATA] REAL (#0 block)
    12-143          NPLC limits; 1 PLC = 20 ms at 50 Hz / 400 Hz, 16.67 ms at 60 Hz
    12-149          RANGe[:UPPer]; DCV ranges are 100 mV, 1 V, 10 V, 100 V, 1000 V
    12-224          SYSTem:LFRequency?
    12-229...12-231 TRACe:ACTual?, TRACe:ACTual:END?
    12-237...12-239 TRACe:DATA? (READing, RELative elements)
    12-240          TRACe:FILL:MODE
    12-248          TRACe:POINts (0 = largest possible)
    12-323          TRIGger:LOAD "DurationLoop"
    12-334          TRIGger:STATe? (instrument refreshes the state every 100 ms)

  Tektronix / Keithley, DAQ6510 Datasheet 1KW-61317-3.
    p.21  Typical rates: 0.1 NPLC ~ 490 readings/s into buffer at 50 Hz, 1 NPLC ~ 48 readings/s
    p.22  USB binary transfer 272,000 readings/s with relative timestamp
"""

import argparse
import csv
import logging
import math
import re
import struct
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Iterator
from configparser import ConfigParser
from configparser import Error as ConfigError
from contextlib import contextmanager
from dataclasses import fields
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Annotated
from typing import ClassVar
from typing import NamedTuple
from typing import NoReturn
from typing import Protocol
from typing import Self
from typing import TextIO
from typing import cast

from pydantic import ConfigDict
from pydantic import ValidationInfo
from pydantic import Field
from pydantic import field_validator
from pydantic import with_config
from pydantic.dataclasses import dataclass
from pyvisa import ResourceManager
from pyvisa.errors import VisaIOError
from pyvisa.resources import MessageBasedResource


# --------------------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------------------
#######################################################################################
SCANNER_SLOTS: tuple[int, ...] = (1, 2)
SCANNER_SLOT_WIDTH = 100
#######################################################################################
CONFIG_TIMEOUT_MS = 5_000  # ms
SCRIPT_DIRECTORY = Path(__file__).resolve().parent
PACKAGE_DIRECTORY = SCRIPT_DIRECTORY.parent if SCRIPT_DIRECTORY.name == "main" else SCRIPT_DIRECTORY
CHANNEL_CONFIG_PATH = PACKAGE_DIRECTORY / "config" / "chs_config_daq6510.ini"
MAX_CHANNEL_LABEL_LENGTH = 19
#######################################################################################
IDLE_TRIGGER_STATES: tuple[str, ...] = ("IDLE", "EMPTY", "ABORTED", "FAILED")
VOLTAGE_FUNCTIONS: tuple[str, ...] = ("VOLT:DC", "VOLT:AC", "RES", "FRES", "TEMP")
CURRENT_FUNCTIONS: tuple[str, ...] = ("CURR:DC", "CURR:AC")
AC_FUNCTIONS: tuple[str, ...] = ("VOLT:AC", "CURR:AC")
#######################################################################################
TEMPERATURE_SENSORS: tuple[str, ...] = ("TC", "RTD", "TRTD", "FRTD", "THER")
THERMOCOUPLE_TYPES: tuple[str, ...] = ("B", "E", "J", "K", "N", "R", "S", "T")
#######################################################################################
MAX_SCAN_COUNT = 100_000_000
NO_SCANNER_CARD_ERROR = 1151
#######################################################################################
RANGE_V   = 0.1    # V
SHUNT_OHM = 0.1    # ohm
AUTOZERO  = False  # on/off, no unit
#######################################################################################
BUFFER = "defbuffer1"  # instrument buffer name, no unit
#######################################################################################
BYTES_PER_READING  = 16      # bytes
MAX_FETCH_READINGS = 20_000  # readings
#######################################################################################
POLL_SLEEP_S     = 0.01  # s
START_GRACE_S    = 0.5   # s
PROGRESS_EVERY_S = 10.0  # s
#######################################################################################
OVERFLOW_LEVEL = 9.0e37  # V
#######################################################################################
CONNECT_ATTEMPTS       = 5       # tries
CONNECT_RETRY_S        = 2.0     # s
OPEN_TIMEOUT_MS        = 5_000   # ms
MEASUREMENT_TIMEOUT_MS = 30_000  # ms
#######################################################################################
DURATION_S = 600  # s
RATE_HZ    = 100  # Hz (readings/s)
#######################################################################################
NPLC    = 0.1    # PLC (power line cycles, unitless ratio)
COUNT   = 1_000  # readings
LINE_HZ = 50     # Hz
#######################################################################################
LINE_FREQUENCIES_HZ: tuple[int, ...] = (50, 60, 400)                        # Hz
VOLTAGE_RANGES_V: tuple[float, ...] = (0.1, 1.0, 10.0, 100.0, 1_000.0)      # V
#######################################################################################
MIN_DURATION_S = 500e-9     # s
MAX_DURATION_S = 100_000.0  # s
#######################################################################################
MIN_NPLC = 0.0005  # PLC
MAX_NPLC = 15.0    # PLC
#######################################################################################
MIN_TRIGGER_DELAY_S = 167e-9    # s
MAX_TRIGGER_DELAY_S = 10_000.0  # s
#######################################################################################
TIME_WINDOWS_S: tuple[int, ...] = (1, 2, 5, 10, 30, 60)  # s
TIME_WINDOW_S = 5                                        # s
DISPLAY_REFRESH_MS = 200                                 # ms
#######################################################################################


# --------------------------------------------------------------------------------------
# Instrument
# --------------------------------------------------------------------------------------
# Configure the measurement unit over VISA and decode its binary readings.
# The driver sets up the measurement channel, circular buffer, and trigger model.
# It exposes raw voltage and elapsed-time pairs to the streamer:
#     * owns CSV output and the logic for following the buffer write position.

logger = logging.getLogger(__name__)


def sample_interval_s(rate_hz: float) -> float:
    """Convert requested sample rate to seconds between readings."""
    return 1.0 / rate_hz


def integration_aperture_s(nplc: float, line_hz: float) -> float:
    """Estimate the integration time in seconds from the line cycle count."""
    return nplc / line_hz


def nominal_trigger_delay_s(rate_hz: float, aperture_s: float) -> float:
    """Return the time left in a requested period after ADC integration."""
    interval_s = sample_interval_s(rate_hz)
    available_s: float = interval_s - aperture_s
    return max(0.0, available_s)


def planned_readings(duration_s: float, rate_hz: float) -> int:
    """Estimate a duration run's reading count before instrument overhead."""
    estimated: int = round(duration_s * rate_hz)
    return max(1, estimated)


class SMUKeithleyDAQ6510:
    """
    Own one open instrument session and its active measurement settings.
    Use a single owner for VISA calls. 

    Text commands and binary reads share the same session and temporarily use different read-termination rules.
    The line frequency comes from the instrument.

    The measurement aperture and buffer capacity are available after their respective setup methods.
    """

    def __init__(self: Self, rm: ResourceManager, inst: MessageBasedResource, resource_name: str):
        self.rm = rm
        self.inst = inst
        self.resource_name = resource_name

        self.inst.write_termination = "\n"
        self.inst.read_termination = "\n"
        try:
            self.inst.chunk_size = 1 << 20  # fewer USB read loops for binary blocks
        except Exception:
            pass

        # A configuration session must leave any front-panel activity alone.
        self.identity = self.query_scpi("*IDN?")
        identity_fields = self.identity.split(",")

        model = identity_fields[1].strip().upper() if len(identity_fields) > 1 else ""
        if model not in ("DAQ6510", "MODEL DAQ6510"):
            raise RuntimeError(f"Expected a Keithley DAQ6510, got {self.identity}.")

        logger.info(f"Connected to: {self.identity}")

        line_frequency_text = self.query_scpi("SYST:LFR?")
        self.line_hz = float(line_frequency_text)
        logger.info(f"Line frequency: {self.line_hz:g} Hz")

        self.channel = ""
        self.nplc = 0.0
        self.aperture_s = 0.0
        self.capacity = 0
        self.combined_position_query = True
        self.owns_trigger = False

    # ---- LOW-LVL SCPI COMMANDs HELPERs -------------------------------------------------------------
    def write_scpi(self: Self, command: str):
        logger.debug(f"SCPI WRITE -> {command}")
        self.inst.write(command)

    def query_scpi(self: Self, command: str) -> str:
        logger.debug(f"SCPI QUERY -> {command}")
        response = self.inst.query(command).strip()
        preview: str = response[:120]
        logger.debug(f"SCPI QUERY <- {command} | {preview}")
        return response

    def query_binary(self: Self, command: str) -> bytes:
        """Read a complete binary response and restore text-session settings."""
        # Binary data may contain 0x0A. The newline read-termination must be disabled,
        # otherwise the read can stop in the middle of a block.
        saved: str | None = self.inst.read_termination
        self.inst.read_termination = None
        try:
            logger.debug(f"SCPI QUERY(bin) -> {command}")
            self.inst.write(command)
            return self.inst.read_raw()
        finally:
            self.inst.read_termination = saved

    def raise_on_instrument_error(self: Self, context: str):
        """Read queued SCPI errors and report them with the failed operation."""
        # Drain several entries because one wrong SCPI operation can queue more than one error.
        errors: list[str] = []

        for _ in range(20):
            response = self.query_scpi("SYST:ERR?")
            code_text = response.split(",", 1)[0].strip()

            try:
                code = int(code_text)
            except ValueError:
                break
            if code == 0:
                break

            errors.append(response)

        if errors:
            raise RuntimeError(f"DAQ6510 error during {context}: " + " | ".join(errors))

    # ---- CONFIGURATION EQUIPEMENT FUNCs -----------------------------------------------------------------
    def abort(self: Self):
        try:
            self.write_scpi("ABOR")
        except Exception as error:
            logger.debug(f"ABOR failed: {error}")

    def require_idle(self: Self):
        """Refuse configuration or capture while the front panel owns a trigger."""
        state = self.trigger_state()
        if state not in IDLE_TRIGGER_STATES:
            raise RuntimeError(f"The DAQ6510 trigger is {state}. Stop it at the instrument and retry.")

    def configure_channel(
        self: Self, channel: str,
        nplc: float = NPLC,
        voltage_range: float = RANGE_V,
        autorange: bool = False,
        autozero: bool = AUTOZERO,
        shunt_ohm: float = SHUNT_OHM
    ):
        """
        Configure one scanner channel for DC voltage across the shunt.

        Validate NPLC against the detected line frequency, then read back the aperture and voltage range the instrument accepted.
        Leave the selected relay closed for the run.
        The shunt value converts the reported voltage range to a current range for the setup log.
        """
        max_nplc: float = 15.0 if round(self.line_hz) == 60 else 12.0
        if not MIN_NPLC <= nplc <= max_nplc:
            message = f"NPLC {nplc:g} is outside 0.0005...{max_nplc:g} for a {self.line_hz:g} Hz line."
            raise ValueError(message)

        ch = f"(@{channel})"
        self.channel = channel
        self.nplc = nplc

        # Start from a known routing state, then configure the channel before closing its relay.
        self.write_scpi("ROUT:OPEN:ALL")
        self.write_scpi(f'SENS:FUNC "VOLT:DC", {ch}')
        self.write_scpi(f"SENS:VOLT:DC:RANG {voltage_range}, {ch}")

        range_mode = "ON" if autorange else "OFF"

        self.write_scpi(f"SENS:VOLT:DC:RANG:AUTO {range_mode}, {ch}")
        self.write_scpi(f"SENS:VOLT:DC:NPLC {nplc}, {ch}")
        self.write_scpi(f"SENS:VOLT:DC:AZER {'ON' if autozero else 'OFF'}, {ch}")
        self.write_scpi(f"SENS:VOLT:DC:DEL:AUTO OFF, {ch}")

        #! Current conversion requires raw volts with no relative offset.
        #! Disable filtering so each timed DC reading reflects one integration.
        self.write_scpi(f"SENS:VOLT:DC:UNIT VOLT, {ch}")
        self.write_scpi(f"SENS:VOLT:DC:REL:STAT OFF, {ch}")
        self.write_scpi(f"SENS:VOLT:DC:AVER:STAT OFF, {ch}")

        self.aperture_s = float(self.query_scpi(f"SENS:VOLT:DC:APER? {ch}"))
        actual_range = float(self.query_scpi(f"SENS:VOLT:DC:RANG? {ch}"))

        # Close the selected relay once and leave it closed during acquisition.
        self.write_scpi(f"ROUT:CLOS {ch}")
        time.sleep(0.1)

        self.raise_on_instrument_error("measurement configuration")

        full_scale_ma = self.voltage_to_current_ma(actual_range, shunt_ohm)
        aperture_ms: float = self.aperture_s * 1000.0
        range_message = (
            f"Range        : {actual_range:g} V  "
            f"(full scale {full_scale_ma:g} mA on {shunt_ohm:g} ohm)"
        )
        logger.info(f"Channel      : CH{channel}")
        logger.info(range_message)
        logger.info(f"NPLC         : {nplc:g}  ->  aperture {aperture_ms:.3f} ms")

    def check_timing(self: Self, rate_hz: float) -> bool:
        """
        Warn when the configured integration leaves no room in the requested period.

        This check uses the aperture read back from the instrument.
        A false result explains the timing limit and leaves the configured run intact.
        The final measured rate comes from the instrument timestamps.
        """
        interval_s = sample_interval_s(rate_hz)
        max_rate: float = 1.0 / self.aperture_s

        if self.aperture_s >= interval_s:
            recommended: float = 0.9 * self.line_hz / rate_hz  # 90% from the existing max frequency Hz
            interval_ms: float = interval_s * 1000
            aperture_ms: float = self.aperture_s * 1000
            warning = (
                f"WARNING: requested {rate_hz:g} readings/s needs an interval of {interval_ms:.3f} ms, "
                f"but NPLC {self.nplc:g} on a {self.line_hz:g} Hz line is already {aperture_ms:.3f} ms per reading.\n"
                f"         The maximum possible rate is therefore below {max_rate:.1f} readings/s.\n"
                f"         For {rate_hz:g} readings/s use NPLC <= {recommended:.2g} (for example 0.1)."
            )
            logger.warning(warning)
            return False

        return True

    @staticmethod
    def voltage_to_current_ma(voltage_v: float, shunt_resistance_ohm: float = SHUNT_OHM) -> float:
        """Convert shunt voltage in volts to current in milliamps using Ohm's law."""
        return (voltage_v / shunt_resistance_ohm) * 1000.0

    def trigger_delay_s(self: Self, rate_hz: float) -> float:
        """Turn the nominal delay into a value the trigger model accepts.

        Leave a zero delay as zero. Raise a positive delay to the instrument
        minimum when necessary and reject values beyond the allowed maximum.
        """
        # The delay fills the remaining interval after ADC integration.
        delay_s = nominal_trigger_delay_s(rate_hz, self.aperture_s)

        if 0.0 < delay_s < MIN_TRIGGER_DELAY_S:
            delay_s = MIN_TRIGGER_DELAY_S

        if delay_s > MAX_TRIGGER_DELAY_S:
            message = f"Calculated trigger delay {delay_s:g} s exceeds the DAQ6510 limit of 10000 s."
            raise ValueError(message)

        return delay_s

    def prepare_buffer(self: Self) -> int:
        """Clear the circular buffer, select binary output, and return its capacity."""
        # The DAQ6510 shares memory between reading buffers. defbuffer2 is unused, so shrink it,
        # then ask for the largest defbuffer1 possible (0 = maximum).
        self.write_scpi('TRAC:POIN 10, "defbuffer2"')
        self.write_scpi(f'TRAC:POIN 0, "{BUFFER}"')

        # Continuous (circular) fill. Changing the fill mode also clears the buffer.
        self.write_scpi(f'TRAC:FILL:MODE CONT, "{BUFFER}"')
        self.write_scpi(f'TRAC:CLEAR "{BUFFER}"')

        # Binary transfer: float64 values, little endian (the manual says SWAPped is required for Windows).
        self.write_scpi("FORM:DATA REAL")
        self.write_scpi("FORM:BORD SWAP")

        self.raise_on_instrument_error("buffer setup")

        self.capacity = int(float(self.query_scpi(f'TRAC:POIN? "{BUFFER}"')))
        logger.info(f"Buffer       : {BUFFER}, capacity {self.capacity:,} readings")
        return self.capacity

    def prepare_acquisition(
        self: Self, channel: str,
        nplc: float, rate_hz: float,
        duration_s: float, count: int | None,
        voltage_range: float = RANGE_V,
        autorange: bool = False,
        autozero: bool = AUTOZERO,
        shunt_ohm: float = SHUNT_OHM
    ):
        """
        Configure a run without resetting saved channel labels or settings on other channels.

        A supplied count selects SimpleLoop. Otherwise the duration selects DurationLoop.
        The buffer may wrap on a long run, so the caller must start draining it while the instrument acquires.
        """
        self.require_idle()
        self.raise_on_instrument_error("before acquisition")
        terminals = self.query_scpi("ROUT:TERM?")

        if terminals.upper() != "REAR":
            raise RuntimeError("Select REAR terminals on the DAQ6510 before capturing a scanner input.")

        self.write_scpi("FORM:DATA ASC")
        self.configure_channel(channel, voltage_range, nplc, autozero, autorange, shunt_ohm)
        self.check_timing(rate_hz)
        capacity = self.prepare_buffer()

        if count is not None:
            self.load_simple_loop(count, rate_hz)
        else:
            estimated = planned_readings(duration_s, rate_hz)
            if estimated > capacity:
                warning = (
                    f"Note: about {estimated:,} readings are expected but defbuffer1 holds {capacity:,}. "
                    "The buffer will wrap; the stream thread copies data out while it runs."
                )
                logger.warning(warning)
            self.load_duration_loop(duration_s, rate_hz)

    # ---- TRIGGER REQUEST MODEL FUNCs -----------------------------------------------------------------
    def load_simple_loop(self: Self, count: int, rate_hz: float):
        """Load a trigger model that completes after a fixed reading count."""
        delay_s = self.trigger_delay_s(rate_hz)
        self.write_scpi(f'TRIG:LOAD "SimpleLoop", {count}, {delay_s:.12g}, "{BUFFER}"')
        self.raise_on_instrument_error("SimpleLoop setup")

        delay_ms: float = delay_s * 1000.0
        logger.info(f"Trigger model: SimpleLoop, {count:,} readings, delay {delay_ms:.6f} ms")

    def load_duration_loop(self: Self, duration_s: float, rate_hz: float):
        """Load a trigger model that completes after the configured duration."""
        delay_s = self.trigger_delay_s(rate_hz)
        self.write_scpi(f'TRIG:LOAD "DurationLoop", {duration_s:.12g}, {delay_s:.12g}, "{BUFFER}"')
        self.raise_on_instrument_error("DurationLoop setup")

        delay_ms: float = delay_s * 1000.0
        logger.info(f"Trigger model: DurationLoop, {duration_s:g} s, delay {delay_ms:.6f} ms")

    def start(self: Self):
        self.owns_trigger = True
        self.write_scpi("INIT")

    def trigger_state(self: Self) -> str:
        # Reply looks like "IDLE;IDLE;9" or "RUNNING;RUNNING;3": first token is the state.
        return self.query_scpi("TRIG:STAT?").split(";", 1)[0].strip().upper()

    # ---- BUFFER ACCESS FUNCTs -----------------------------------------------------------------
    def buffer_position(self: Self) -> tuple[int, int]:
        """
        Return the readings held and the newest one-based buffer slot.

        Prefer one combined query to minimize time between the two values.
        If the instrument does not answer in that form, use separate queries for the remainder of the session.
        """
        if self.combined_position_query:
            response = self.query_scpi(f':TRAC:ACT? "{BUFFER}";:TRAC:ACT:END? "{BUFFER}"')
            parts = response.split(";")

            if len(parts) == 2:
                try:
                    return int(float(parts[0])), int(float(parts[1]))  # s, mV
                except ValueError:
                    pass

            logger.debug("Combined position query not understood; using 2 separate queries.")
            self.combined_position_query = False

        count = int(float(self.query_scpi(f'TRAC:ACT? "{BUFFER}"')))
        end = int(float(self.query_scpi(f'TRAC:ACT:END? "{BUFFER}"')))
        return count, end

    @staticmethod
    def parse_block(raw: bytes, expected: int) -> list[tuple[float, float]]:
        """
        Decode a SCPI block of LSB voltage and timestamp pairs.
        Each reading contains two 64-bit floats in volts and seconds.
        Accept either block header form and strip a trailing newline only when the length shows it is outside the payload.
        Reject any other size mismatch.
        """
        # Response: "#0" + expected * 16 bytes + "\n". Definite-length "#<n><len>" is accepted too.
        start: int = raw.find(b"#")
        if start < 0 or start + 1 >= len(raw):
            raise RuntimeError(f"TRAC:DATA? returned no binary block ({len(raw)} bytes received).")

        marker: bytes = raw[start + 1 : start + 2]

        if marker == b"0":
            payload: bytes = raw[start + 2 :]

        elif marker.isdigit():
            digits = int(marker)
            length = int(raw[start + 2 : start + 2 + digits])
            payload = raw[start + 2 + digits : start + 2 + digits + length]

        else:
            raise RuntimeError(f"Unrecognised binary block header: {raw[start : start + 8]!r}")

        if len(payload) % BYTES_PER_READING == 1 and payload.endswith(b"\n"):
            payload = payload[:-1]

        if len(payload) != expected * BYTES_PER_READING:
            raise RuntimeError(
                f"Binary block size mismatch: expected {expected * BYTES_PER_READING} bytes"
                f" for {expected} readings, received {len(payload)}."
            )

        return list(struct.iter_unpack("<dd", payload))

    def fetch_block(self: Self, first_slot: int, last_slot: int) -> list[tuple[float, float]]:
        """
        Copy an inclusive range of physical slots as voltage and elapsed time.
        The caller splits transfers at the ring boundary.
        Reading a slot leaves its contents intact, so the trigger can keep filling the buffer.
        """
        expected: int = last_slot - first_slot + 1
        command = f'TRAC:DATA? {first_slot}, {last_slot}, "{BUFFER}", READ, REL'

        try:
            raw = self.query_binary(command)
        except VisaIOError as error:
            detail = ""
            try:
                self.raise_on_instrument_error("TRAC:DATA?")
            except RuntimeError as queue_error:
                detail = f" | {queue_error}"
            raise RuntimeError(f"{command} failed: {error.abbreviation}{detail}") from error

        return self.parse_block(raw, expected)

    def close(self: Self):
        """Release VISA resources and restore output only if this session ran a capture."""
        try:
            if self.owns_trigger:
                self.abort()
            if self.channel:
                try:
                    self.write_scpi("FORM:DATA ASC")  # ASCII received
                except Exception:
                    pass
        finally:
            try:
                self.inst.close()
            finally:
                try:
                    self.rm.close()
                except Exception:
                    pass


# --------------------------------------------------------------------------------------
# Connection
# --------------------------------------------------------------------------------------
# VISA discovery and the session that opens the DAQ6510.
# Owns the connection lifecycle:
#    * probing backends, choosing a resource, and opening a bounded session with the timeouts the rest of the app relies on.

logger = logging.getLogger(__name__)


# VISA status codes we expect to see on the discovery and measurement path.
# Keyed by abbreviation so the table stays readable and version-independent.
VISA_ERROR_HINTS: dict[str, str] = {
    "VI_ERROR_RSRC_NFOUND":         "no matching VISA resource",
    "VI_ERROR_RSRC_BUSY":           "resource already open in another session",
    "VI_ERROR_TMO":                 "instrument did not respond before the timeout",
    "VI_ERROR_IO":                  "VISA I/O error",
    "VI_ERROR_INV_RSRC_NAME":       "malformed VISA resource string",
    "VI_ERROR_LIBRARY_NFOUND":      "VISA backend library not installed",
    "VI_ERROR_SYSTEM_ERROR":        "VISA backend system error",
    "VI_ERROR_NLISTENERS":          "no VISA listeners available"
}

CONNECTION_CHECKLIST: tuple[str, ...] = (
    "",
    "Checklist (most common causes first):",
    # ===========================================================================================================
    "  1. Another program owns the instrument: close KickStart, TSP Toolkit, NI MAX, the VISA",
    "  Interactive Control and any python.exe left over from an interrupted run (Task Manager).",
    # ===========================================================================================================
    "  2. Power-cycle the DAQ6510 and unplug/replug the USB cable. A run that was killed while the",
    "  trigger model was running can leave the USBTMC session stuck.",
    # ===========================================================================================================
    "  3. Use the REAR USB Type-B port (not the front USB host port), a direct port, no hub.",
    # ===========================================================================================================
    "  4. The device must show up in NI MAX or the Keithley Configuration Panel as",
    "  USB0::0x05E6::0x6510::<serial>::INSTR. If it does not, install NI-VISA / Keithley I/O Layer.",
    # ===========================================================================================================
    '  5. If it does show up there, pass the exact string: --resource "USB0::0x05E6::0x6510::<serial>::INSTR"',
    "  (also printed on the instrument: MENU > Communication > USB).",
    # ===========================================================================================================
    "  6. pyvisa-py only works if the device is bound to a libusb driver, which breaks NI-VISA for it.",
    "  Do not mix the two on the same machine.",
    # ===========================================================================================================
    '  7. LAN alternative (unplug USB first, USB has priority): --resource "TCPIP0::<ip>::inst0::INSTR"',
    ""
)


def describe_visa_error(error: VisaIOError) -> str:
    """
    Return human-readable reason for a VISA error.
    The raw message from pyvisa can run several lines and often echoes the backend internals.
    This collapses it to a hint (when the abbreviation is known) plus the flattened message.
    """
    hint = VISA_ERROR_HINTS.get(error.abbreviation, "unclassified VISA error")
    detail = " ".join(str(error).splitlines())
    return f"{hint}: {detail}"


def list_resources(rm: ResourceManager) -> list[str]:
    """List addresses visible to a VISA backend; discovery failure reads as empty."""
    try:
        resources = list(rm.list_resources())
        return resources
    except VisaIOError as error:
        logger.debug(f"List of available resources raised {describe_visa_error(error)}")
        return []


def pick_daq_resource(resources: list[str]) -> str | None:
    """Choose the Keithley DAQ6510, falling back to any Keithley instrument, then any USB or TCPIP instrument."""
    # Tiers, best first: exact DAQ6510 -> Keithley vendor -> anything else.
    # The fingerprint is:
    #  * <vendor>::<product> for USB 
    #  * <host>::<service> for TCPIP
    # so the same keyword table applies to both transports.
    tiers = ((0, ("0X05E6::0X6510", "DAQ6510", "0X6510")), (1, ("0X05E6", "KEITHLEY")))
    min_parts = {"USB": 5, "TCP": 4}

    best: str | None = None
    best_rank = 3

    for resource in resources:
        parts = resource.upper().split("::")
        required = min_parts.get(parts[0][:3], 0) if parts else 0
        if len(parts) < required or parts[-1] != "INSTR":
            continue

        fingerprint = "::".join(parts[1:3])
        rank = next((r for r, ks in tiers if any(k in fingerprint for k in ks)), 2)
        if rank < best_rank:
            best, best_rank = resource, rank

    if best is not None and best_rank > 0:
        logger.warning(f"Selected instrument which is not a DAQ6510: {best}")

    return best


def open_connection(resource: str | None, timeout_ms: int) -> tuple[ResourceManager, MessageBasedResource, str]:
    """
    Open a session with the selected resource and I/O timeout.

    An explicit address wins over USB discovery.
    The default VISA backend is tried first with retries, then the PyVISA-py once.

    Each backend uses a one manager for both discovery and opening, so the address seen in discovery is the one opened.
    On total failure the observed addresses and per-backend errors are folded into the raised exception.
    """
    seen: list[str] = []
    notes: list[str] = []
    last_error: Exception | None = None

    # Default backend first (NI-VISA / Keithley I/O Layer), then pyvisa-py as a fallback.
    for backend, attempts in (("", CONNECT_ATTEMPTS), ("@py", 1)):
        label: str = backend or "default VISA"

        try:
            rm = ResourceManager(backend)
        except Exception as error:
            error_text = " ".join(str(error).splitlines())
            notes.append(f"{label}: backend could not be loaded ({error_text})")
            logger.debug(f"Backend {label} unavailable: {error}")
            continue

        for attempt in range(1, attempts + 1):
            found = list_resources(rm)
            for item in found:
                if item not in seen:
                    seen.append(item)

            target: str | None = resource or pick_daq_resource(found)
            discovery = f"[{label}] attempt {attempt}/{attempts}: resources={found} target={target}"
            logger.debug(discovery)

            if target:
                try:
                    inst = rm.open_resource(target, open_timeout=OPEN_TIMEOUT_MS)
                    inst.timeout = timeout_ms
                    logger.info(f"VISA backend : {label}")
                    logger.info(f"Resource     : {target}")

                    # PyVISA exposes a generic Resource type here; the DAQ uses SCPI messages.
                    message_resource = cast(MessageBasedResource, inst)
                    return rm, message_resource, target

                except VisaIOError as error:
                    last_error = error
                    logger.debug(f"[{label}] open_resource({target}) failed: {error.abbreviation}")
                    if attempt < attempts:
                        retry = f"Open failed ({error.abbreviation}); retrying in {CONNECT_RETRY_S:g} s ({attempt}/{attempts})..."
                        logger.info(retry)

            elif attempt < attempts:
                retry = "No DAQ6510 visible on USB yet; retrying in {CONNECT_RETRY_S:g} s ({attempt}/{attempts})..."
                logger.info(retry)

            if attempt < attempts:
                time.sleep(CONNECT_RETRY_S)

        try:
            rm.close()
        except Exception:
            pass

    raise RuntimeError(format_connection_help(resource, seen, notes, last_error))


@contextmanager
def open_daq(resource: str | None, timeout_ms: int = MEASUREMENT_TIMEOUT_MS) -> Iterator[SMUKeithleyDAQ6510]:
    """
    Yield the driver and release VISA resources on all exits.
    Close the raw instrument and manager directly if driver initialization fails. 
    After initialization, the driver handles abort and cleanup.
    """
    rm, inst, address = open_connection(resource, timeout_ms)
    daq: SMUKeithleyDAQ6510 | None = None

    try:
        daq = SMUKeithleyDAQ6510(rm, inst, address)
        yield daq
    finally:
        if daq is None:
            try:
                inst.close()
            finally:
                rm.close()
        else:
            daq.close()


def format_connection_help(resource: str | None, seen: list[str], notes: list[str], last_error: Exception | None) -> str:
    lines = ["Could not open the DAQ6510 over VISA."]

    if last_error is not None:
        flattened_error = " ".join(str(last_error).splitlines())
        lines.append(f"Last VISA error : {flattened_error}")

    lines.append(f"Requested       : {resource or '(auto-detect USB0::0x05E6::0x6510::...)'}")
    lines.append(f"Resources seen  : {', '.join(seen) if seen else 'none'}")

    for note in notes:
        lines.append(f"Note            : {note}")

    lines.extend(CONNECTION_CHECKLIST)
    message = "\n".join(lines)
    return message


# --------------------------------------------------------------------------------------
# Plotting
# --------------------------------------------------------------------------------------
# Current statistics and plots for streamed readings and saved captures.
# Both paths share 1 summary, so a live trace and a rendered CSV agree on min/max/average.
#
# Every valid reading reaches the plot, so the rendered trace shows the capture exactly as recorded.
# The summary is computed from the same readings that are plotted, so the numbers beside the plot and the drawn line always describe the same set.

logger = logging.getLogger(__name__)


class CurrentSummary(NamedTuple):
    """Latest current, minimum, arithmetic mean, and maximum in milliamps."""

    latest: float
    minimum: float
    average: float
    maximum: float


# Bridge the instrument streamer thread to the Qt display thread.
#     * 1. A worker thread owns the VISA session and drives the capture.
#     * 2. The GUI thread only ever reads copies of the visible waveform plus
#     *    a summary of the full acquisition, so it never blocks on the instrument.
from typing import TypeAlias  # noqa: E402
# The waveform, run summary, quality flags, and peaks are published together.
CaptureSnapshot: TypeAlias = tuple[
    list[tuple[float, float]],                  # 1. Visible waveform readings as (s, mA).
    CurrentSummary,                             # 2. Cumulative summary statistics for the full acquisition.
    int, str,                                   # 3. Total count of received readings, including invalid and out-of-range readings.
                                                #    Quality warning text describing invalid readings, lost data, gaps, or ordering issues.
    tuple[tuple[float, float], ...],            # 4. Recent peak markers as (s, mA).
    int                                         # 5. Cumulative count of detected peaks.
]

class CurrentStatistics:
    """
    Accumulate current statistics without retaining the samples.

    Keep track of the latest reading even when it is invalid.
    Only finite currents contribute to the mean and extrema.
    This keeps full-run memory use independent of the number of readings.
    """

    def __init__(self: Self):
        self.latest: float = math.nan
        self.minimum: float = math.inf
        self.maximum: float = -math.inf

        self.total = 0.0
        self.count = 0

    def add(self: Self, current: float):
        self.latest = current

        if math.isfinite(current):
            self.minimum = min(self.minimum, current)
            self.maximum = max(self.maximum, current)

            self.total += current
            self.count += 1

    def summary(self: Self) -> CurrentSummary:
        """Return NaNs while no valid measurements are available."""
        if not self.count:
            return CurrentSummary(math.nan, math.nan, math.nan, math.nan)
        return CurrentSummary(self.latest, self.minimum, self.total / self.count, self.maximum)

    @classmethod
    def from_currents(cls: type[Self], currents: Iterable[float]) -> CurrentSummary:
        statistics: CurrentStatistics = cls()
        for current in currents:
            statistics.add(current)
        return statistics.summary()


def plot_current(csv_file: Path, channel: str, show: bool):
    """
    Write an interactive current plot beside the capture CSV and optionally open it.

    A standalone HTML file is always written next to the CSV, so the trace can be
    zoomed, panned, and hovered in any browser without Python or the original data.

    A static PNG is written too when kaleido is installed; if it is missing only the HTML is produced.
    Either way the trace keeps every finite reading, and the statistics shown on the chart come from that same set.
    """
    import plotly.graph_objects as go

    elapsed_s: list[float] = []
    current_ma: list[float] = []

    statistics = CurrentStatistics()

    peak_s: list[float] = []
    peak_ma: list[float] = []

    with open(csv_file, "r", encoding="utf-8") as file:
        for row in csv.DictReader(file):
            current = float(row["current_ma"])
            if not math.isfinite(current):
                continue

            elapsed = float(row["elapsed_s"])
            elapsed_s.append(elapsed)

            if row.get("peak_current_ma", "").startswith("*"):
                peak_s.append(elapsed)
                peak_ma.append(current)

            current_ma.append(current)
            statistics.add(current)

    if not current_ma:
        logger.info("No measurement data available for plotting.")
        return

    values = statistics.summary()
    stats_text = f"Min: {values.minimum:.6f} mA<br>Avg: {values.average:.6f} mA<br>Max: {values.maximum:.6f} mA"

    # Y axis always reaches zero so the trace keeps a visible baseline.
    low: float = min(0.0, min(current_ma))
    high: float = max(0.0, max(current_ma))
    pad: float = max((high - low) * 0.05, 0.01)

    figure = go.Figure()
    figure.add_trace(go.Scattergl(
        x=elapsed_s, y=current_ma, 
        mode="lines", name=channel,
        line=dict(width=1, color="#1f77b4"),
        hovertemplate="t = %{x:.3f} s<br>I = %{y:.6f} mA<extra></extra>"
    ))

    figure.add_trace(go.Scattergl(
        x=peak_s, y=peak_ma, mode="markers", name="Peak current",
        marker=dict(color="#c62828", size=5, symbol="circle")
    ))

    figure.update_layout(
        title=channel,
        xaxis_title=f"DAQ6510 relative time [s] · Peaks: {len(peak_s):,}", yaxis_title="Current [mA]",
        hovermode="x unified", template="plotly_white",
        showlegend=False, margin=dict(l=70, r=20, t=50, b=50),
        annotations=[dict(
            text=stats_text, 
            xref="paper", yref="paper", 
            x=0.99, y=0.98,
            xanchor="right", yanchor="top", 
            showarrow=False, align="right",
            font=dict(size=11, family="monospace"), 
            bgcolor="rgba(255,255,255,0.85)", 
            bordercolor="#cccccc", borderwidth=1
        )],
    )

    figure.update_xaxes(showgrid=False)
    figure.update_yaxes(showgrid=True, gridwidth=0.5, gridcolor="rgba(0,0,0,0.15)")

    if len(elapsed_s) > 1:
        figure.update_xaxes(range=[elapsed_s[0], elapsed_s[-1]])
    figure.update_yaxes(range=[low - pad, high + pad])

    html_file = csv_file.with_suffix(".html")
    figure.write_html(str(html_file), include_plotlyjs="cdn", auto_open=show)
    logger.info(f"Interactive plot: {html_file}")

    plot_file = csv_file.with_suffix(".png")
    try:
        figure.write_image(str(plot_file), width=1600, height=900, scale=1)  # 16:9 ratio
        logger.info(f"Plot file: {plot_file}")
    except (ValueError, ImportError, RuntimeError) as error:
        logger.debug(f"Static PNG skipped: {error}")


# --------------------------------------------------------------------------------------
# Streamer
# --------------------------------------------------------------------------------------
# Stream the DAQ6510 circular buffer into a CSV while the trigger model runs.
# The instrument supplies both the readings and their relative timestamps:
#     * 1. Tracking which buffer slots have already been drained:
#     *    converts shunt voltage into milliamps, and surfaces data loss or invalid readings as they occur.
#     * 2. Everything is driven from a background thread, so the caller can keep a UI responsive while a long capture is in progress.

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


# --------------------------------------------------------------------------------------
# Channels
# --------------------------------------------------------------------------------------
# Discover and configure the scanner inputs installed in a Keithley DAQ6510.
#
# The inventory comes from the scanner cards. It includes inputs that have
# never been labeled, configured for a measurement, or added to a scan.
#
# Readback, planning, and applying changes are separate operations. The
# front end can show the exact SCPI plan before sending it. The apply methods
# verify that the instrument and its relevant settings still match the
# snapshot used to build the plan.

@dataclass
@with_config(ConfigDict(frozen=True, allow_inf_nan=False))
class CaptureProfile:
    """
    Per-channel startup settings for a timed current capture.

    The INI can override the fixed range, integration, and run length.
    Local shunt and timing settings do not belong to instrument readback.
    """

    address: str
    label: str = ""

    function: str = "VOLT:DC"
    range_value: float = RANGE_V

    autorange: bool = False
    autozero: bool = AUTOZERO

    nplc: float = Field(default=NPLC, ge=MIN_NPLC, le=MAX_NPLC)
    rate_hz: float = Field(default=RATE_HZ, gt=0)

    duration_s: float = Field(default=DURATION_S, ge=MIN_DURATION_S, le=MAX_DURATION_S)
    samples_count: int | None = Field(default=None, gt=0)

    shunt_ohm: float = Field(default=SHUNT_OHM, gt=0)

    @field_validator("range_value")
    @classmethod
    def validate_range(cls: type[Self], value: float, info: ValidationInfo) -> float:
        function = info.data.get("function", "VOLT:DC")
        if function.upper() in ("VOLT", "VOLT:DC") and value not in VOLTAGE_RANGES_V:
            raise ValueError("Select a supported DC voltage range.")
        return value

    @property
    def title(self: Self) -> str:
        address = f"CH{self.address}"
        if self.label:
            return f"{self.label} · {address}"
        return address


def load_capture_profiles(path: Path) -> tuple[CaptureProfile, ...]:
    """
    Load channel sections before opening VISA.
    A missing file leaves channel selection to discovery.
    Invalid settings identify the INI and section.
    """
    config = ConfigParser(interpolation=None)
    try:
        with path.open(encoding="utf-8") as file:
            config.read_file(file)
    except FileNotFoundError:
        return ()

    profiles: list[CaptureProfile] = []

    for section in config.sections():
        address = section.removeprefix("channel.")

        if address == section:
            continue
        if re.fullmatch(r"[1-9][0-9]*", address) is None:
            raise ValueError(f"{path} has an invalid channel section: {section}.")

        # Read only editable acquisition values. Empty entries use the
        # same constants as an input with no profile.
        settings = config[section]
        try:
            label = settings.get("label", "")
            function = settings.get("function") or "VOLT:DC"

            range_value = float(settings.get("range_value") or RANGE_V)
            autozero = bool(settings.getboolean("autozero") if settings.get("autozero") else AUTOZERO)
            autorange = bool(settings.getboolean("autorange") if settings.get("autorange") else False)

            nplc = float(settings.get("nplc") or NPLC)
            rate_hz = float(settings.get("rate_hz") or RATE_HZ)
            duration_s = float(settings.get("duration_s") or DURATION_S)

            count_text = settings.get("samples_count", "").strip()
            samples_count = int(count_text) if count_text else None
            shunt_ohm = float(settings.get("shunt_ohm") or SHUNT_OHM)

            profile = CaptureProfile(
                address, label, function,
                range_value, autorange, autozero,
                nplc, rate_hz, duration_s, samples_count,
                shunt_ohm
            )

        except ValueError as error:
            raise ValueError(f"{path} [{section}]: {error}") from error
        profiles.append(profile)

    return tuple(profiles)


def find_capture_profile(profiles: tuple[CaptureProfile, ...], requested: str) -> CaptureProfile | None:
    """Prefer a physical address, then accept an unambiguous edited label."""
    for profile in profiles:
        if profile.address == requested:
            return profile

    matches = [profile for profile in profiles if profile.label and profile.label.casefold() == requested.casefold()]
    if len(matches) > 1:
        raise ValueError(f"Channel label {requested!r} is ambiguous in the INI.")
    return matches[0] if matches else None


@dataclass
@with_config(ConfigDict(frozen=True, allow_inf_nan=False))
class ScannerInput:
    """
    One physical input and the capabilities reported for its scanner card.

    The address includes the slot prefix and identifies the input even when the hardware label is blank.
    The label can change during configuration.
    """

    address: int
    slot: int
    module: str
    functions: tuple[str, ...]
    label: str

    @property
    def title(self: Self) -> str:
        """Return a display name that always includes the physical address."""
        address = f"CH{self.address}"
        if self.label:
            return f"{self.label} · {address}"
        return address

    def supports_voltage_capture(self: Self) -> bool:
        """Report whether this input can measure DC voltage across the scope's shunt."""
        return "VOLT:DC" in self.functions


@dataclass
@with_config(ConfigDict(frozen=True, allow_inf_nan=False))
class ChannelValues:
    """
    Settings read from the instrument or requested by the operator.

    None leaves an optional setting alone when building a plan.
    The empty string is a valid label and clears the hardware label when applied.
    """

    label: Annotated[str, Field(max_length=MAX_CHANNEL_LABEL_LENGTH)]
    function: str

    range_value: float | None = Field(default=None, gt=0)
    autorange: bool | None = None
    nplc: float | None = Field(default=None, ge=MIN_NPLC, le=MAX_NPLC)

    sensor: str | None = None
    thermocouple: str | None = None

    @field_validator("label")
    @classmethod
    def validate_label(cls: type[Self], label: str) -> str:
        """Keep instrument labels within the quoted SCPI string and device limits."""
        if label and (label[0].isdigit() or not label.isascii() or not label.isprintable() or '"' in label):
            raise ValueError("Use a printable ASCII label without quotes or a leading digit.")
        return label


@dataclass
@with_config(ConfigDict(frozen=True, allow_inf_nan=False))
class ChannelReadback:
    """
    Snapshot of the input's measurement settings and read-only details.

    Timing and filter values stay in the instrument's text format.
    An empty value indicates that the detail does not apply to the function.
    """

    channel: ScannerInput
    values: ChannelValues

    relay_state: str
    delay_s: str

    aperture_s: str = ""
    detector_bw_hz: str = ""
    autozero: str = ""

    filter_state: str = ""
    filter_count: str = ""
    filter_type: str = ""

    automatic_delay: str = ""


@dataclass
@with_config(ConfigDict(frozen=True, allow_inf_nan=False))
class ScannerState:
    """
    Inventory, scan settings, and buffer metadata from one instrument session.

    The identity ties this snapshot to its source instrument.
    The scan list is kept in its original SCPI form so it can also serve as the baseline for detecting changes before a scan is updated.
    """

    identity: str
    resource: str
    line_hz: float
    terminals: str

    modules: tuple[str, ...]
    inputs: tuple[ScannerInput, ...]

    scan_list: str
    scan_count: int
    scan_steps: int
    scan_state: str

    buffer: str
    buffered: int

    def input_at(self: Self, address: int) -> ScannerInput:
        """Look up a physical address selected from this discovery snapshot."""
        for channel in self.inputs:
            if channel.address == address:
                return channel
        raise ValueError(f"CH{address} is outside the discovered measurement inputs.")

    def with_channel_label(self: Self, channel: ScannerInput, label: str) -> Self:
        """Refresh the inventory label from a channel readback. The physical address and card capabilities remain the same."""
        updated = ScannerInput(channel.address, channel.slot, channel.module, channel.functions, label)
        inputs = tuple(updated if entry.address == channel.address else entry for entry in self.inputs)
        return replace(self, inputs=inputs)


def channel_token(token: str) -> str:
    """Normalize quoted SCPI enum responses while retaining unknown functions."""
    return token.strip().strip('"').strip("'").upper()


def channel_range(daq: SMUKeithleyDAQ6510, slot: int, kind: str) -> range:
    """
    Read a capability's first and last channel.
    Cards report local channel numbers, so translate them to the address used by the ROUTe commands.
    """
    start = int(daq.query_scpi(f"SYST:CARD{slot}:{kind}?"))
    end = int(daq.query_scpi(f"SYST:CARD{slot}:{kind}:END?"))
    if start == end == 0:
        return range(0)

    # Accept both the card-local range and a range that already includes
    # the slot prefix. Reject a range that would cross the slot boundary.
    offset = slot * SCANNER_SLOT_WIDTH
    if 0 < start <= end < SCANNER_SLOT_WIDTH:
        return range(offset + start, offset + end + 1)
    if offset < start <= end < offset + SCANNER_SLOT_WIDTH:
        return range(start, end + 1)
    raise RuntimeError(f"Unexpected {kind} input range for slot {slot}: {start}–{end}.")


def scanner_inputs(daq: SMUKeithleyDAQ6510) -> tuple[tuple[str, ...], tuple[ScannerInput, ...]]:
    """
    Discover 2-wire and current inputs without relying on scan membership or existing labels.
    Matrix cards and pseudo cards have no usable DMM inputs here.
    """
    modules: list[str] = []
    inputs: list[ScannerInput] = []

    for slot in SCANNER_SLOTS:
        identity = daq.query_scpi(f"SYST:CARD{slot}:IDN?")
        error = daq.query_scpi("SYST:ERR?")
        code = int(error.split(",", 1)[0])

        if code == NO_SCANNER_CARD_ERROR:
            modules.append(f"Slot {slot}: empty")
            continue

        if code:
            raise RuntimeError(f"Reading scanner slot {slot}: {error}")

        model = re.search(r"\b77\d{2}\b", identity)
        if model is None:
            empty = channel_token(identity)
            if empty not in ("", "0", "NONE", "EMPTY", "NO CARD", "NO CARD INSTALLED"):
                raise RuntimeError(f"Unrecognized scanner in slot {slot}: {identity}")
            modules.append(f"Slot {slot}: empty")
            continue

        modules.append(f"Slot {slot}: {identity}")
        module = model.group()
        if module == "7709" or "PSEUDO" in identity.upper():
            continue

        voltage = channel_range(daq, slot, "VCH")
        current = channel_range(daq, slot, "ACH")
        addresses = sorted(set(voltage).union(current))

        # Determine functionality from the card groups. A fresh channel may
        # have no measurement function, but it can still be selected here.
        for address in addresses:
            voltage_functions = VOLTAGE_FUNCTIONS if address in voltage else ()
            current_functions = CURRENT_FUNCTIONS if address in current else ()

            functions = (*voltage_functions, *current_functions)
            label = daq.query_scpi(f"ROUT:LAB? (@{address})")

            channel = ScannerInput(address, slot, module, functions, label)
            inputs.append(channel)

    daq.raise_on_instrument_error("scanner discovery")
    return tuple(modules), tuple(inputs)


def read_scanner(daq: SMUKeithleyDAQ6510) -> ScannerState:
    """
    Read scanner inventory first, then capture scan and buffer metadata.

    The inventory is the source for selecting inputs.
    Scan state and buffer counters describe the instrument at the time of this readback.
    """
    daq.require_idle()
    daq.raise_on_instrument_error("before scanner discovery")

    modules, inputs = scanner_inputs(daq)

    terminals = daq.query_scpi("ROUT:TERM?")
    scan_list = daq.query_scpi("ROUT:SCAN?")

    scan_count = int(daq.query_scpi("ROUT:SCAN:COUN:SCAN?"))
    scan_steps = int(daq.query_scpi("ROUT:SCAN:COUN:STEP?"))
    scan_state = daq.query_scpi("ROUT:SCAN:STAT?")

    buffer = daq.query_scpi("ROUT:SCAN:BUFF?").strip('"')
    buffered_text = daq.query_scpi(f'TRAC:ACT? "{buffer}"')
    buffered = int(buffered_text)

    daq.raise_on_instrument_error("scanner readback")

    identity = daq.identity
    resource = daq.resource_name
    line_hz = daq.line_hz
    return ScannerState(
        identity, resource, line_hz, terminals, modules, inputs,
        scan_list, scan_count, scan_steps, scan_state, buffer, buffered
    )


def read_channel(daq: SMUKeithleyDAQ6510, channel: ScannerInput) -> ChannelReadback:
    """
    Read common routing settings first.
    Query function settings only when that function is already configured on the requested input.
    """
    daq.require_idle()
    daq.raise_on_instrument_error("before channel readback")

    target = f"(@{channel.address})"

    label = daq.query_scpi(f"ROUT:LAB? {target}")
    response = daq.query_scpi(f"SENS:FUNC? {target}")

    function = channel_token(response)
    if function in ("VOLT", "CURR"):
        function = f"{function}:DC"

    # Range and autorange do not apply to a temperature measurement.
    prefix = f"SENS:{function}"

    range_value = None
    autorange = None
    nplc = None
    sensor = None
    thermocouple = None

    aperture_s = ""
    detector_bw_hz = ""
    autozero = ""
    filter_state = ""
    filter_count = ""
    filter_type = ""
    automatic_delay = ""

    if function in channel.functions:
        if function == "TEMP":
            response = daq.query_scpi(f"{prefix}:TRAN? {target}")
            sensor = channel_token(response)
            if sensor == "TC":
                response = daq.query_scpi(f"{prefix}:TC:TYPE? {target}")
                thermocouple = channel_token(response)
        else:
            range_value = float(daq.query_scpi(f"{prefix}:RANG? {target}"))
            response = daq.query_scpi(f"{prefix}:RANG:AUTO? {target}")
            autorange = response in ("1", "ON")

        automatic_delay = daq.query_scpi(f"{prefix}:DEL:AUTO? {target}")
        if function in AC_FUNCTIONS:
            detector_bw_hz = daq.query_scpi(f"{prefix}:DET:BAND? {target}")
        else:
            nplc = float(daq.query_scpi(f"{prefix}:NPLC? {target}"))
            aperture_s = daq.query_scpi(f"{prefix}:APER? {target}")

            filter_state = daq.query_scpi(f"{prefix}:AVER:STAT? {target}")
            filter_count = daq.query_scpi(f"{prefix}:AVER:COUN? {target}")
            filter_type = daq.query_scpi(f"{prefix}:AVER:TCON? {target}")

            autozero = daq.query_scpi(f"{prefix}:AZER? {target}")

    relay_state = daq.query_scpi(f"ROUT:STAT? {target}")
    delay_s = daq.query_scpi(f"ROUT:DEL? {target}")
    daq.raise_on_instrument_error(f"channel {channel.address} readback")

    values = ChannelValues(label, function, range_value, autorange, nplc, sensor, thermocouple)
    return ChannelReadback(
        channel, values, relay_state, delay_s,
        aperture_s, detector_bw_hz, autozero,
        filter_state, filter_count, filter_type, automatic_delay
    )


def channel_commands(before: ChannelReadback, after: ChannelValues, line_hz: float) -> tuple[str, ...]:
    """
    Build a per-channel plan. Function changes come first because the remaining
    commands address settings for the requested function.
    """
    channel = before.channel
    previous = before.values
    changed_function = after.function != previous.function

    if changed_function and after.function not in channel.functions:
        raise ValueError(f"{after.function} is unavailable on CH{channel.address}.")

    max_nplc = MAX_NPLC if round(line_hz) == 60 else 12.0
    if after.nplc is not None and after.nplc > max_nplc:
        raise ValueError(f"NPLC must be at most {max_nplc:g} on a {line_hz:g} Hz line.")
    if after.nplc is not None and after.function in AC_FUNCTIONS:
        raise ValueError("AC measurements use detector bw for timing.")

    target = f"(@{channel.address})"
    prefix = f"SENS:{after.function}"

    commands: list[str] = []

    # Select the new function before writing any settings that belong to it.
    if changed_function:
        commands.append(f'SENS:FUNC "{after.function}", {target}')
    if after.label != previous.label:
        commands.append(f'ROUT:LAB "{after.label}", {target}')
    if after.function not in channel.functions:
        return tuple(commands)

    if after.nplc is not None and (changed_function or after.nplc != previous.nplc):
        commands.append(f"{prefix}:NPLC {after.nplc:g}, {target}")

    if after.function == "TEMP":
        if after.sensor is not None and after.sensor not in TEMPERATURE_SENSORS:
            raise ValueError("Select a supported temperature sensor.")

        changed_sensor = changed_function or after.sensor != previous.sensor
        if after.sensor is not None and changed_sensor:
            commands.append(f"{prefix}:TRAN {after.sensor}, {target}")

        if after.sensor == "TC" and after.thermocouple is not None:
            if after.thermocouple not in THERMOCOUPLE_TYPES:
                raise ValueError("Select a supported thermocouple type.")

            if changed_sensor or after.thermocouple != previous.thermocouple:
                commands.append(f"{prefix}:TC:TYPE {after.thermocouple}, {target}")

        return tuple(commands)

    # Setting a fixed range implicitly disables autorange on the DAQ6510.
    if after.autorange is not True and after.range_value is not None:
        if changed_function or after.range_value != previous.range_value:
            commands.append(f"{prefix}:RANG {after.range_value:g}, {target}")

    if after.autorange is not None and (changed_function or after.autorange != previous.autorange):
        state = "ON" if after.autorange else "OFF"
        commands.append(f"{prefix}:RANG:AUTO {state}, {target}")

    return tuple(commands)


def scan_addresses(channel_list: str, inputs: tuple[ScannerInput, ...]) -> tuple[int, ...]:
    """
    Expand a simple numeric scan list into discovered input addresses.

    Preserve the operator's ordering.
    A complex scan is retained as instrument text until the operator explicitly supplies a numeric list.
    """
    text = channel_list.strip()
    if text.startswith("(@") and text.endswith(")"):
        text = text[2:-1].strip()
    if not text:
        return ()

    available = {channel.address for channel in inputs}
    addresses: list[int] = []

    for item in text.split(","):
        parts = re.fullmatch(r"([0-9]{1,3})(?:\s*:\s*([0-9]{1,3}))?", item.strip())
        if parts is None:
            raise ValueError("Use comma-separated channel numbers or ranges, such as 101,103:105.")

        first = int(parts[1])
        last = int(parts[2] or parts[1])
        if first > last:
            raise ValueError("A channel range must be in ascending order.")

        for address in range(first, last + 1):
            if address not in available:
                raise ValueError(f"CH{address} is outside the discovered measurement inputs.")
            addresses.append(address)

    return tuple(addresses)


def scan_commands(state: ScannerState, channel_list: str, count: int) -> tuple[str, ...]:
    """
    Plan only the scan settings that differ from their readback values.

    Changing the scan count alone leaves the original scan list intact.
    An edited list must refer to inputs present in the inventory.
    """
    if not 0 <= count <= MAX_SCAN_COUNT:
        raise ValueError(f"Scan count must be between 0 and {MAX_SCAN_COUNT:,}.")

    commands: list[str] = []
    if channel_list != state.scan_list:
        addresses = scan_addresses(channel_list, state.inputs)
        text = ",".join(str(address) for address in addresses)
        commands.append(f"ROUT:SCAN:CRE (@{text})")

    if count != state.scan_count:
        commands.append(f"ROUT:SCAN:COUN:SCAN {count}")

    return tuple(commands)


def verify_scanner_identity(daq: SMUKeithleyDAQ6510, state: ScannerState):
    """
    Require a newly opened session to point to the instrument that supplied the discovery snapshot.
    USB discovery or a reused address can otherwise point to a different unit between opening the dialog and applying changes.
    """
    if daq.identity != state.identity:
        raise RuntimeError("The connected instrument changed. Read the hardware again.")


def read_discovered_channel(state: ScannerState, address: int, daq: SMUKeithleyDAQ6510) -> ChannelReadback:
    """
    Resolve a selected physical address against the last scanner inventory
    and read its live settings from that same instrument.
    """
    verify_scanner_identity(daq, state)
    channel = state.input_at(address)
    return read_channel(daq, channel)


def write_configuration(daq: SMUKeithleyDAQ6510, state: ScannerState, commands: tuple[str, ...]):
    """
    Verify device identity and trigger state again immediately before writing.
    Check each command so later settings are skipped if the instrument rejects
    an earlier one. Accepted commands may already have taken effect.
    """
    verify_scanner_identity(daq, state)
    daq.require_idle()
    daq.raise_on_instrument_error("before configuration")

    for command in commands:
        daq.write_scpi(command)
        daq.raise_on_instrument_error(command)


def apply_channel_configuration(
    state: ScannerState,
    before: ChannelReadback,
    requested: ChannelValues,
    commands: tuple[str, ...],
    daq: SMUKeithleyDAQ6510
) -> ChannelReadback:
    """
    Apply a reviewed channel plan and return the settings the instrument accepted.

    Read the input again before writing so front-panel edits made after the
    preview are preserved. Compare the returned label and function to the
    request. Return the actual numeric settings because the instrument can
    round a requested range to one of its supported ranges.
    """
    channel = before.channel
    current = read_discovered_channel(state, channel.address, daq)
    if current.values != before.values:
        raise RuntimeError("The channel changed since readback. Read the hardware again before applying.")

    write_configuration(daq, state, commands)

    result = read_channel(daq, channel)
    accepted = result.values
    if accepted.label != requested.label or accepted.function != requested.function:
        raise RuntimeError("The accepted label or function differs from the request. Read hardware again.")

    return result


def apply_scan_configuration(
    state: ScannerState,
    channel_list: str,
    count: int,
    commands: tuple[str, ...],
    daq: SMUKeithleyDAQ6510
) -> ScannerState:
    """
    Apply a reviewed scan plan if the device's list and count are still current.

    After writing, compare the count and any replaced list with the request.
    Expand numerical ranges before comparing so equivalent instrument
    responses are accepted even when formatted differently.
    """
    verify_scanner_identity(daq, state)
    daq.require_idle()

    current_list = daq.query_scpi("ROUT:SCAN?")
    if current_list != state.scan_list:
        raise RuntimeError("The scan list changed since readback. Read the hardware again.")

    current_count = int(daq.query_scpi("ROUT:SCAN:COUN:SCAN?"))
    if current_count != state.scan_count:
        raise RuntimeError("The scan count changed since readback. Read the hardware again.")

    addresses = None
    if channel_list != state.scan_list:
        addresses = scan_addresses(channel_list, state.inputs)

    write_configuration(daq, state, commands)

    result = read_scanner(daq)
    if result.scan_count != count:
        raise RuntimeError("The accepted scan count differs from the request. Read hardware again.")

    if addresses is not None:
        accepted = scan_addresses(result.scan_list, result.inputs)
        if accepted != addresses:
            raise RuntimeError("The accepted scan list differs from the request. Read hardware again.")

    return result


def resolve_channel(daq: SMUKeithleyDAQ6510, requested: str) -> str:
    """
    Resolve a CLI argument to the physical address of a discovered voltage input.

    Compare against live hardware labels and return the address used by the
    acquisition driver. A label is optional, so an address also works on a
    newly installed card.
    """
    daq.require_idle()
    daq.raise_on_instrument_error("before channel selection")

    _, inputs = scanner_inputs(daq)
    for channel in inputs:
        address = str(channel.address)
        if channel.supports_voltage_capture() and requested in (address, channel.label):
            return address

    raise ValueError(f"No discovered voltage input matches {requested!r}.")


def save_scanner(path: Path, state: ScannerState, readings: tuple[ChannelReadback, ...]):
    """
    Write an INI snapshot of the instrument and channels read in this session.
    Preserve local descriptions and file references by address when refreshing a snapshot.
    Disable interpolation so percent signs in labels and descriptions remain literal.
    """
    previous = ConfigParser(interpolation=None)
    try:
        with path.open(encoding="utf-8") as file:
            previous.read_file(file)
    except FileNotFoundError:
        pass
    except ConfigError as error:
        raise ValueError(f"Cannot preserve descriptions from {path.name}: {error}") from error

    config = ConfigParser(interpolation=None)

    config["connection"] = {"resource": state.resource}
    config["instrument"] = {"identity": state.identity, "line_hz": str(state.line_hz), "terminals": state.terminals}
    config["scan"] = {
        "channels": state.scan_list, "state": state.scan_state,
        "scan_count": str(state.scan_count), "scan_steps": str(state.scan_steps),
        "buffer": state.buffer, "buffered_readings": str(state.buffered)
    }

    for channel in state.inputs:
        section = f"channel.{channel.address}"

        # Description is operator metadata.
        # Refresh the instrument fields and carry over only the notes stored for this address in this file.
        about_ch = previous.get(section, "about_ch", fallback=None)
        if about_ch is None:
            about_ch = previous.get(section, "description", fallback="")

        details_ch = previous.get(section, "details_ch", fallback=None)
        if details_ch is None:
            details_ch = previous.get(section, "description_file", fallback="")

        # ConfigParser indents continuation lines when writing this block.
        marker = '"""'
        if not (about_ch.startswith(marker + "\n") and about_ch.endswith("\n" + marker)):
            lines = (marker, about_ch, marker) if about_ch else (marker, marker)
            about_ch = "\n".join(lines)

        config[section] = {
            "slot": str(channel.slot),
            "module": channel.module,
            "label": channel.label,
            "about_ch": about_ch,
            "details_ch": details_ch
        }

        for key in ("rate_hz", "duration_s", "samples_count", "shunt_ohm"):
            value = previous.get(section, key, fallback=None)
            if value is not None:
                config[section][key] = value

    for reading in readings:
        section = config[f"channel.{reading.channel.address}"]
        for source in (reading.values, reading):
            for field in fields(source):
                key = field.name
                if key in ("channel", "values"):
                    continue
                value = getattr(source, key)
                if value is not None and value != "":
                    section[key] = str(value)

    with path.open("w", encoding="utf-8") as file:
        config.write(file)


# --------------------------------------------------------------------------------------
# Cli
# --------------------------------------------------------------------------------------
# Text-mode front end that runs one DAQ6510 capture and reports it.
#     1. Parses acquisition arguments, validates them.
#     2. Drives the capture through the same worker and streamer the GUI uses.
#     3. Prints a quality and rate, summary when the run ends.
# Errors surface as a non-zero (1-PyVISA/2-Workers) exit status with a one-line reason.

logger = logging.getLogger(__name__)


class MeasurementParser(argparse.ArgumentParser):
    def error(self: Self, message: str) -> NoReturn:
        detail = " ".join(message.splitlines())
        logger.error(f"Error: {detail}")
        self.exit(2)


def build_parser() -> argparse.ArgumentParser:
    """
    Build the CLI parser. The instrument resolves the channel after parsing.
    The description carries the accepted:
        * value ranges, the rate limit implied by NPLC and line frequency, the duration/count precedence;
        * the formula sheet, so ``--help`` is the single reference for the CLI;
    """

    description = (
        "================================================================================ \n"
        "                    Keithley DAQ6510 Current Measurement                         \n"
        "================================================================================ \n"
        "Measures DC voltage through a 0.1 ohm shunt and converts it to current.          \n"
        "The DAQ6510 samples on its own clock into defbuffer1; the PC streams it to CSV.  \n"
        "-------------------------------------------------------------------------------- \n"
        "ACCEPTED VALUES                                                                  \n"
        "channel : scanner address or a label stored on the DAQ6510                       \n"
        "duration: 0.0000005...100000 s; used only when count is not specified            \n"
        "rate    : > 0 Hz; used by both duration and count modes                          \n"
        "count   : >= 1 reading; overrides duration when specified                        \n"
        "NPLC    : 0.0005...15 at 60 Hz | 0.0005...12 at 50/400 Hz                        \n"
        "-------------------------------------------------------------------------------- \n"
        "RATE LIMIT                                                                       \n"
        "A reading takes NPLC / line-frequency seconds. At 50 Hz, NPLC 1 = 20 ms, so the  \n"
        "rate cannot exceed 50 readings/s. For 100 readings/s use NPLC <= 0.5 (e.g. 0.1). \n"
        "-------------------------------------------------------------------------------- \n"
        "MEASUREMENT MODES                                                                \n"
        "duration only : -d controls DurationLoop                                         \n"
        "count only    : -c controls SimpleLoop                                           \n"
        "count + dur.  : -c wins; supplied -d value is ignored                            \n"
        "neither       : default duration = 600 s                                         \n"
        "-------------------------------------------------------------------------------- \n"
        "EXAMPLES                                                                         \n"
        "duration mode : -ch 102 -d 1800 -s 100 -n 0.1                                    \n"
        "count mode    : -ch 102 -c 1000 -s 100 -n 0.1                                    \n"
        'fixed address : -ch 102 -n 0.1 --resource "USB0::0x05E6::0x6510::<serial>::INSTR"\n'
        "-------------------------------------------------------------------------------- \n"
        "FORMULA                            |     INPUT -> OUTPUT                         \n"
        "-------------------------------------------------------------------------------- \n"
        "interval = 1 / rate                |     sample rate -> requested interval       \n"
        "duration = count / rate            |     sample count + rate -> duration         \n"
        "aperture = NPLC / line frequency   |     NPLC -> DAQ6510 integration time        \n"
        "delay = max(0, interval - aperture)|     trigger delay before each reading       \n"
        "current = voltage / shunt * 1000   |     voltage + shunt -> current [mA]         \n"
        "================================================================================ \n"
    )

    parser = MeasurementParser(description=description, formatter_class=argparse.RawDescriptionHelpFormatter)

    parser.add_argument("-ch", "--channel", required=True, help="Scanner address or a label stored on the DAQ6510")
    parser.add_argument("-d", "--duration", type=float, metavar="SECONDS", help="Duration mode time in seconds: 0.0000005...100000 (default: 600; ignored when -c/--count is used)")
    parser.add_argument("-s", "--rate", type=float, metavar="HZ", help="Requested sample rate in Hz: must be > 0 (default: 100; limited by NPLC and DAQ6510 overhead)")
    parser.add_argument("-c", "--count", type=int, default=None, metavar="SAMPLES", help="Count mode exact readings: must be >= 1; overrides --duration and uses count / rate as nominal duration")
    parser.add_argument("-n", "--nplc", type=float, help="Override the INI or default NPLC integration: 0.0005...15 at 60 Hz or 0.0005...12 at 50/400 Hz (use <= 0.5 for 100 Hz at 50 Hz mains)")

    parser.add_argument("--resource", default=None, metavar="VISA", help="Exact VISA resource string; skips auto-detection (USB0::0x05E6::0x6510::<serial>::INSTR | TCPIP0::<ip>::inst0::INSTR)")
    parser.add_argument("--no-plot", action="store_true", help="Write the CSV only; skip the PNG plot")
    parser.add_argument("--no-show", action="store_true", help="Save the PNG but do not open the plot window")
    parser.add_argument("--debug", action="store_true", help="Show detailed SCPI/VISA operation logging")

    return parser


def validate(args: argparse.Namespace, parser: argparse.ArgumentParser):
    """Reject invalid options before opening a VISA session."""
    if args.rate is not None and (not math.isfinite(args.rate) or args.rate <= 0):
        parser.error("--rate must be greater than 0 Hz.")
    if args.count is None and args.duration is not None and not MIN_DURATION_S <= args.duration <= MAX_DURATION_S:
        parser.error("--duration must be between 0.0000005 and 100000 seconds.")
    if args.count is not None and args.count <= 0:
        parser.error("--count must be at least 1 reading.")
    if args.nplc is not None and (not math.isfinite(args.nplc) or args.nplc <= 0):
        parser.error("--nplc must be greater than 0.")
    if not args.channel.strip():
        parser.error("--channel requires a scanner address or instrument label.")


def main(argv: list[str] | None = None) -> int:
    """
    Run one CLI capture and return the process exit status.
    Inputs are validated before VISA opens:
        * A first Ctrl+C requests an orderly abort and drain so the CSV retains the readings already acquired; 
        * A second one is allowed to propagate. The completed capture is plotted when plotting is enabled.
    """
    parser = build_parser()
    args = parser.parse_args(argv)

    log_level: int = logging.DEBUG if args.debug else logging.INFO
    log_format: str = "%(asctime)s | %(levelname)s | %(message)s" if args.debug else "%(message)s"
    logging.basicConfig(level=log_level, format=log_format)

    interrupted = False

    try:
        validate(args, parser)
        path = Path(CHANNEL_CONFIG_PATH)

        profiles = load_capture_profiles(path)
        profile = find_capture_profile(profiles, args.channel)
        requested = profile.address if profile is not None else args.channel

        with open_daq(args.resource) as daq:
            channel = resolve_channel(daq, requested)

            profile = find_capture_profile(profiles, channel) or CaptureProfile(channel)
            if profile.function.upper() not in ("VOLT", "VOLT:DC"):
                raise ValueError(f"CH{channel} must use DC voltage for current capture.")

            if args.rate is None:
                args.rate = profile.rate_hz
            if args.nplc is None:
                args.nplc = profile.nplc
            if args.duration is None:
                args.duration = profile.duration_s
                if args.count is None:
                    args.count = profile.samples_count

            validate(args, parser)
            voltage_range = profile.range_value
            shunt_ohm = profile.shunt_ohm
            autozero = profile.autozero
            autorange = profile.autorange

            daq.prepare_acquisition(
                channel,
                args.nplc, args.rate, args.duration, args.count,
                voltage_range, autozero, autorange,
                shunt_ohm
            )

            now = datetime.now()
            timestamp = now.strftime("%Y%m%d_%H%M%S")
            csv_name = f"daq_measure_CH{channel}_{timestamp}.csv"
            filename = Path(csv_name)

            logger.info(f"CSV file     : {filename}")
            logger.info("Acquiring... press Ctrl+C to stop early (data measured so far is kept).")

            stop_event = threading.Event()

            # A reading cannot be shorter than its integration, so the effective interval is
            # the larger of the requested one and what the instrument can deliver.
            requested_interval_s: float = sample_interval_s(args.rate)
            interval_s: float = max(requested_interval_s, daq.aperture_s)

            streamer = BufferStreamer(daq, filename, stop_event, args.count, interval_s, shunt_ohm)
            streamer.start()

            # Polling with a short join keeps the main thread responsive to Ctrl+C;
            while streamer.is_alive():
                try:
                    streamer.join(0.2)
                except KeyboardInterrupt:
                    if interrupted:
                        raise
                    interrupted = True
                    stop_event.set()

            if streamer.error is not None:
                raise streamer.error

            streamer.report_run(args.rate)

            if interrupted:
                logger.error("Error: measurement interrupted by user (partial data was saved).")
                return 130

            if not args.no_plot and streamer.total_saved > 0:
                plot_label = f"{args.channel}=CH{channel}"
                show_plot: bool = not args.no_show
                plot_current(filename, plot_label, show_plot)

            EXIT_SUCCESS = 0
            return EXIT_SUCCESS

    except KeyboardInterrupt:
        logger.error("Error: measurement interrupted by user.")
        interrupt_exit = 130
        return interrupt_exit
    except VisaIOError as error:
        logger.error(describe_visa_error(error))
        EXIT_FAILURE_VISA = 2
        return EXIT_FAILURE_VISA
    except Exception as error:
        logger.error(f"Error: {error}")
        EXIT_FAILURE = 1
        return EXIT_FAILURE


def run_oscilloscope(argv: list[str]) -> int:
    from enum import Enum
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QGuiApplication, QColor, QPalette
    from PySide6.QtGui import QIcon
    from PySide6.QtWidgets import QFrame
    from PySide6.QtWidgets import QLabel
    from PySide6.QtWidgets import QPushButton
    from PySide6.QtWidgets import QSizePolicy
    from qtawesome import icon
    from math import isfinite
    from typing import Self
    from dataclasses import dataclass
    from pydantic import ConfigDict
    from pydantic import Field
    from pydantic import model_validator
    from pydantic import with_config
    from collections.abc import Sequence
    from PySide6.QtCore import QLocale
    from PySide6.QtCore import Signal
    from PySide6.QtGui import QDoubleValidator
    from PySide6.QtGui import QIntValidator
    from PySide6.QtWidgets import QComboBox
    from PySide6.QtWidgets import QGridLayout
    from PySide6.QtWidgets import QHBoxLayout
    from PySide6.QtWidgets import QLineEdit
    from PySide6.QtWidgets import QStackedWidget
    from PySide6.QtWidgets import QVBoxLayout
    from PySide6.QtWidgets import QWidget
    from pydantic import ValidationError
    import math
    from collections.abc import Iterator
    from pathlib import Path
    from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
    from matplotlib.figure import Figure
    from matplotlib.ticker import AutoLocator
    from typing import ClassVar
    from PySide6.QtWidgets import QButtonGroup
    from collections import deque
    from threading import Event
    from threading import Lock
    from PySide6.QtCore import QThread
    from PySide6.QtCore import QObject
    from collections.abc import Callable
    from functools import partial
    from PySide6.QtGui import QTextOption
    from PySide6.QtWidgets import QDialog
    from PySide6.QtWidgets import QDialogButtonBox
    from PySide6.QtWidgets import QPlainTextEdit
    from PySide6.QtWidgets import QFileDialog
    from PySide6.QtWidgets import QFormLayout
    from PySide6.QtWidgets import QMessageBox
    from PySide6.QtWidgets import QTabWidget
    import os
    import shutil
    from datetime import datetime
    from tempfile import NamedTemporaryFile
    from tempfile import TemporaryDirectory
    from PySide6.QtCore import QTimer
    import argparse
    from configparser import Error as ConfigError
    import logging
    import sys
    from PySide6.QtGui import QCloseEvent
    from PySide6.QtGui import QResizeEvent
    from PySide6.QtGui import QFont
    from PySide6.QtGui import QFontDatabase
    from PySide6.QtWidgets import QApplication
    from PySide6.QtWidgets import QBoxLayout
    from PySide6.QtWidgets import QScrollArea
    from matplotlib import get_data_path


    # --------------------------------------------------------------------------------------
    # Theme
    # --------------------------------------------------------------------------------------
    # System light/dark preference, so the app blends with whichever desktop it launches on.
    #
    # Every surface - controls and oscilloscope - follows the system theme, so the app reads as one coherent window
    # instead of a bright shell wrapped around a permanently dark instrument screen.
    #
    # The display just uses a more saturated trace color on light to hold the same visual weight against a bright background that amber holds against a dark one.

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


    # --------------------------------------------------------------------------------------
    # Widgets
    # --------------------------------------------------------------------------------------
    # Qt controls for the oscilloscope panels.
    # Three small factories: a label, a button, and a panel frame.
    # Keep every widget in the UI visually consistent.

    theme_controls = controls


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
        text.setReadOnly(True)
        text.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        text.setPlainText(detail)

        actions = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        actions.rejected.connect(dialog.reject)

        layout = QVBoxLayout(dialog)
        layout.addWidget(text)
        layout.addWidget(actions)
        dialog.exec()
        dialog.deleteLater()


    # --------------------------------------------------------------------------------------
    # Config
    # --------------------------------------------------------------------------------------
    # The validated, immutable settings handed from the Qt form to the worker.
    # Per-field constraints catch obvious range errors (enforces cross-field rules):
    #     * mapped channel, supported voltage range, duration span in duration mode, finite full-scale current

    @with_config(ConfigDict(frozen=True, allow_inf_nan=False))
    @dataclass
    class AcquisitionSettings:
        """
        Immutable snapshot of the selected acquisition:
            * 1. A reading count selects SimpleLoop and turns the duration into a preview value; 
            *    its absence selects DurationLoop and makes the duration the hardware limit.
            * 2. The line frequency here is the preview setting, the driver reads the actual 
            *    frequency and aperture back from the instrument once connected.
        """

        ch_address: str
        channel_label: str

        voltage_range: float
        autozero: bool = AUTOZERO
        autorange: bool = False

        nplc: float = Field(ge=MIN_NPLC, le=MAX_NPLC)
        rate_hz: float = Field(gt=0)
        line_hz: float = Field(gt=0)

        duration_s: float = Field(gt=0)
        samples_count: int | None = Field(default=None, gt=0)
        shunt_ohm: float = Field(gt=0)

        @model_validator(mode="after")
        def validate_measurement(self: Self) -> Self:
            """
            The channel must be mapped. 
            The voltage range supported by the driver.
            The duration must fit the hardware span when a duration drives the capture.
            The range/shunt pairing must produce a finite full-scale current so downstream conversions stay real numbers.
            """
            if not self.ch_address.isascii() or not self.ch_address.isdigit() or int(self.ch_address) <= 0:
                raise ValueError("Select a discovered scanner input.")
            if self.voltage_range not in VOLTAGE_RANGES_V:
                raise ValueError(f"Unsupported DC voltage range: {self.voltage_range:g} V")

            # The duration span only matters when it drives the capture (no reading count); 
            # The counting loop gets its stop condition from the count instead.
            if self.samples_count is None and not MIN_DURATION_S <= self.duration_s <= MAX_DURATION_S:
                raise ValueError(f"DurationLoop requires {MIN_DURATION_S:g} to {MAX_DURATION_S:g} seconds.")

            # Full-scale current is derived from range and shunt, so it can only be rejected here.
            full_scale_ma = SMUKeithleyDAQ6510.voltage_to_current_ma(self.voltage_range, self.shunt_ohm)
            if not isfinite(full_scale_ma):
                raise ValueError("The selected range and shunt produce a non-finite current.")

            return self


    # --------------------------------------------------------------------------------------
    # Settings
    # --------------------------------------------------------------------------------------
    # Build the measurement form and convert it to validated run settings.
    # Qt validators handle numeric editing on each editor.
    #
    # The settings model then validates the resulting acquisition as a whole, including the
    # cross-field rules no single editor can enforce, before the controller can start a run.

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


    # --------------------------------------------------------------------------------------
    # Waveform
    # --------------------------------------------------------------------------------------
    # Live current trace plotted against the DAQ6510's relative timestamps.
    # The widget owns its own plotting surface.
    # The trace updates and PNG export share one figure rather than duplicating the axis setup.

    class Waveform(QWidget):
        """
        Render current in milliamps as a live trace.
        Time is shown relative to the newest instrument reading, so the trace scrolls left as new samples arrive. 
        The exported PNG captures the same figure and axis limits currently visible in the window, including any paused time window.
        """

        def __init__(self: Self):
            super().__init__()

            # The palette is stable for the life of the widget, so resolve it once instead of on every draw.
            theme = display()
            card = panel()

            layout = QVBoxLayout(self)
            layout.setContentsMargins(0, 0, 0, 0)

            layout.addWidget(card)
            plot = QVBoxLayout(card)
            plot.setContentsMargins(7, 5, 7, 2)

            figure_size: tuple[float, float] = (8, 3.2)
            self.figure = Figure(figsize=figure_size, layout="tight", facecolor=theme["frame"])
            self.axes = self.figure.subplots()

            # Embed the same figure that Save PNG writes to disk.
            self.canvas = FigureCanvasQTAgg(self.figure)
            self.setMinimumHeight(240)
            # Let the dashboard allocate spare height above the chart minimum.
            policy = self.sizePolicy()
            policy.setVerticalPolicy(QSizePolicy.Policy.Ignored)
            self.setSizePolicy(policy)
            plot.addWidget(self.canvas)

            # Axes chrome: grid behind the trace, neutral spines, no tick marks, labels in the theme text color.
            self.axes.set_facecolor(theme["background"])
            self.axes.set_axisbelow(True)
            self.axes.grid(color=theme["grid"], linewidth=0.8)
            self.axes.axhline(0, color=theme["axis"], linewidth=0.8, linestyle="--")
            self.axes.tick_params(length=0, pad=6, labelsize=8, colors=theme["text"])

            for spine in self.axes.spines.values():
                spine.set_color(theme["grid"])

            self.axes.set_xlabel("Time from latest reading (s)", fontsize=9, loc="right", color=theme["text"])
            self.axes.set_ylabel("Current (mA)", fontsize=9, loc="top", color=theme["text"])
            self.axes.xaxis.set_major_locator(AutoLocator())

            # Empty trace at construction: update trace function fills it once samples arrive.
            self.trace, = self.axes.plot([], [], color=theme["trace"], linewidth=1.25, zorder=3)
            self.peaks, = self.axes.plot([], [], color="#c62828", marker="o", markersize=4, linestyle="none", zorder=4)
            # Anchor the count in the figure footer below the time ticks.
            self.peak_count = self.axes.annotate(
                "Peaks: 0", (0, 0), xycoords="axes fraction",
                xytext=(0, -17), textcoords="offset points", annotation_clip=False,
                color=theme["text"], fontsize=9, va="top"
            )

            # Center the waiting message as a block. Point offsets keep the lines
            # together when the plot height changes or the figure is exported.
            center = (0.5, 0.5)
            self.empty_title = self.axes.annotate(
                "Awaiting instrument samples", center, xycoords="axes fraction",
                xytext=(0, 4), textcoords="offset points", ha="center", va="bottom",
                fontsize=12, color=theme["text"], backgroundcolor=theme["background"]
            )
            self.empty_note = self.axes.annotate(
                "The waveform appears when the DAQ6510 streams valid readings.",
                center, xycoords="axes fraction",
                xytext=(0, -4), textcoords="offset points", ha="center", va="top",
                fontsize=9, color=theme["text"], backgroundcolor=theme["background"]
            )

        def resizeEvent(self: Self, event: QResizeEvent):
            """Give wide charts a taller minimum while keeping short windows scrollable."""
            width = event.size().width()
            scaled_minimum = round(width / 4)
            minimum_height = min(340, max(240, scaled_minimum))
            preferred_height = round(width * 9 / 16)
            height_limit = max(minimum_height, preferred_height)

            self.setMaximumHeight(height_limit)
            self.setMinimumHeight(minimum_height)
            super().resizeEvent(event)

        def update_trace(
            self: Self,
            points: list[tuple[float, float]],
            window_s: int, full_scale_ma: float,
            peaks: tuple[tuple[float, float], ...] = (), peak_count: int = 0
        ):
            """
            Plot the latest window without changing the source timestamps.
            Shift timestamps only for display. 
            Keep the horizontal span fixed to the selected window and scale the vertical axis to the observed trace.
            While no finite current is available, show the nominal full-scale range and a waiting message instead.
            """
            left_edge_s: int = -window_s
            self.axes.set_xlim(left_edge_s, 0)

            validity: Iterator[bool] = (math.isfinite(current) for _, current in points)
            has_current: bool = any(validity)
            show_placeholder: bool = not has_current
            latest: float | None = None

            self.empty_title.set_visible(show_placeholder)
            self.empty_note.set_visible(show_placeholder)

            if has_current:
                latest = points[-1][0]

                elapsed_s: list[float] = [timestamp - latest for timestamp, _ in points]
                current_ma: list[float] = [current for _, current in points]

                marker: str = "." if len(points) == 1 else "None"

                # Keep NaNs in the trace so invalid readings leave visible gaps.
                self.trace.set_data(elapsed_s, current_ma)
                self.trace.set_marker(marker)

                self.axes.set_autoscaley_on(True)
                self.axes.relim()
                self.axes.autoscale_view(scalex=False)
            else:
                minimum_ma: float = -full_scale_ma
                self.trace.set_data([], [])
                self.axes.set_ylim(minimum_ma, full_scale_ma)

            visible_peaks: list[tuple[float, float]] = []
            if latest is not None:
                visible_peaks = [(timestamp - latest, current) for timestamp, current in peaks if latest - window_s <= timestamp <= latest]

            peak_x = [timestamp for timestamp, _ in visible_peaks]
            peak_y = [current for _, current in visible_peaks]

            self.peaks.set_data(peak_x, peak_y)
            self.peak_count.set_text(f"Peaks: {len(visible_peaks):,} visible / {peak_count:,} total")
            self.canvas.draw_idle()

        def save_png(self: Self, path: Path):
            """Save the current view at 300 DPI with its existing units and limits."""
            filename = str(path)
            self.figure.savefig(filename, dpi=300)


    # --------------------------------------------------------------------------------------
    # Metrics
    # --------------------------------------------------------------------------------------
    # Show the nominal acquisition figures alongside the current statistics.
    # The panel has two sections:
    #    * list the timing and range values implied by the current settings;
    #    * summarize the measured current;
    # A toggle lets the operator switch the statistics between the visible window and the full run without re-reading the CSV.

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

        for widget in (caption, value, equation):
            policy = widget.sizePolicy()
            policy.setHorizontalPolicy(QSizePolicy.Policy.Maximum)
            widget.setSizePolicy(policy)
            cell.addWidget(widget, alignment=Qt.AlignmentFlag.AlignLeft)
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

            self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)

            self.sections_layout = QVBoxLayout(self)
            self.sections_layout.setContentsMargins(0, 0, 0, 0)
            self.sections_layout.setSpacing(12)

            self.initialize_nominal()
            self.initialize_live()
            self.arrange_fields(0)

        def section(self: Self, title: str, caption: str) -> QVBoxLayout:
            """
            Place the heading on the left and its caption at the right edge of the card.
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
            caption_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

            heading.setSpacing(10)
            heading.addWidget(heading_label, 1)
            heading.addWidget(caption_label)

            content.addLayout(heading)
            return content

        def initialize_nominal(self: Self):
            """
            Group the six derived figures in a grid that reflows with the window.
                * requested interval, integration aperture, (nominal)[trigger delay, duration, current range], and planned reading count. 
            Each cell shows its formula under the value so the derivation is visible while the fields are empty.
            """
            content = self.section("Constant calculations", "From acquisition settings")

            grid = QGridLayout()
            grid.setVerticalSpacing(9)
            self.nominal_grid = grid
            # Give spare width to the empty column after the metrics.
            grid.setColumnStretch(3, 1)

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
            Group the latest, minimum, average, and maximum current in a responsive grid.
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
            grid.setVerticalSpacing(9)
            self.live_grid = grid
            grid.setColumnStretch(4, 1)

            self.latest = metric(grid, 0, 0, "Current", Formula.CURRENT)
            self.minimum = metric(grid, 0, 1, "Minimum", Formula.MINIMUM)
            self.average = metric(grid, 0, 2, "Average", Formula.AVERAGE)
            self.maximum = metric(grid, 0, 3, "Maximum", Formula.MAXIMUM)
            content.addLayout(grid)

            self.note = label("No data received. Invalid and out-of-range readings are excluded.", muted=True)
            self.note.setWordWrap(True)

            content.addWidget(self.note)

        def arrange_fields(self: Self, card_width: int):
            """
            Use the widest grouping that fits the current font and metric captions.

            Reuse the cells in reading order when wrapping to another row. The empty
            column absorbs unused width so the populated columns stay together.
            """
            sections = ((self.nominal_grid, (6, 3, 2, 1)), (self.live_grid, (4, 2, 1)))
            for grid, column_options in sections:
                card = grid.parentWidget()
                if not card or not card.layout():
                    continue
                
                margins = card.layout().contentsMargins() # type: ignore
                frame = card.contentsMargins()
                usable_width = card_width - margins.left() - margins.right() - frame.left() - frame.right()
                spacing = min(24, max(10, usable_width // 60))
                grid.setHorizontalSpacing(spacing)

                # Safely extract layouts from the grid
                cells = []
                for index in range(grid.count()):
                    item = grid.itemAt(index)
                    if item and item.layout():
                        cells.append(item.layout())

                if not cells:
                    continue

                columns = 1 # Initialize to prevent Pylance unbound error
                for cols in column_options:
                    widths = []
                    for index in range(cols):
                        col_cells = [c for c in cells[index::cols] if c is not None]
                        if col_cells:
                            widths.append(max(c.sizeHint().width() for c in col_cells))
                        else:
                            widths.append(0)
                    required_width = sum(widths) + spacing * (cols - 1)
                    if required_width <= usable_width:
                        columns = cols
                        break

                # Clear existing stretches
                for index in range(grid.columnCount()):
                    grid.setColumnStretch(index, 0)

                # Reposition cells
                for index, cell in enumerate(cells):
                    if cell is not None:
                        grid.removeItem(cell)
                        row, column = divmod(index, columns)
                        grid.addLayout(cell, row, column)

                # Force the empty column to absorb all remaining space
                grid.setColumnStretch(columns, 1)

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


    # --------------------------------------------------------------------------------------
    # Acquisition
    # --------------------------------------------------------------------------------------
    # Bridge the instrument streamer thread to the Qt display thread.
    #     * 1. A worker thread owns the VISA session and drives the capture.
    #     * 2. The GUI thread only ever reads copies of the visible waveform plus
    #     *    a summary of the full acquisition, so it never blocks on the instrument.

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


    # --------------------------------------------------------------------------------------
    # Channels
    # --------------------------------------------------------------------------------------
    # Configure the DAQ6510 in a separate dialog while acquisition is stopped.
    #
    # The dialog handles editor state, user confirmation, and worker lifetime.
    # The project's channels module owns discovery, address resolution, and verification.
    # Each worker opens and closes one VISA session.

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


    # --------------------------------------------------------------------------------------
    # Controller
    # --------------------------------------------------------------------------------------
    # Coordinate acquisition and display on the Qt event thread.
    #
    # Control handlers start and stop workers, select recording destinations, and refresh the view.
    # VISA communication and capture writes happen in the worker.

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

        view: ScopeWindow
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
            self.view.error_details.hide()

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
                self.view.show_capture_error(detail)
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


    # --------------------------------------------------------------------------------------
    # Window
    # --------------------------------------------------------------------------------------
    # Compose and launch the oscilloscope.

    def configure_appearance(app: QApplication):
        """
        Apply the Fusion style, the DejaVu type, and the theme palette.

        Fusion is used in both themes so controls render identically across platforms.
        The fonts are loaded from the copy Matplotlib already ships, so a PNG exported by Matplotlib uses the same face as the window.
        """
        app.setStyle("Fusion")

        # The on-screen chrome share one typeface without shipping our own copy.
        data_path = get_data_path()
        fonts: Path = Path(data_path) / "fonts" / "ttf"
        for filename in ("DejaVuSans.ttf", "DejaVuSans-Bold.ttf"):
            font_path: Path = fonts / filename
            font_file = str(font_path)
            QFontDatabase.addApplicationFont(font_file)

        base_font = QFont("DejaVu Sans", 10)
        app.setFont(base_font)

        # Build the palette from the application's current one so any platform values the theme does not override are preserved.
        palette = app.palette()
        palette = build_palette(palette)
        app.setPalette(palette)


    class ScopeWindow(QWidget):
        """Lay out the instrument controls, readouts, and waveform."""

        def __init__(self: Self, resource: str | None = None):
            super().__init__()

            brand_icon: QIcon = icon("mdi6.waveform", color=KEITHLEY_RED)
            self.setWindowTitle("Current Oscilloscope | Keithley DAQ6510")
            self.setWindowIcon(brand_icon)

            # Let advanced settings expand without forcing the window to grow.
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QFrame.Shape.NoFrame)
            scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

            # QScrollArea scrolls one child. Put every section on the same page.
            page = QWidget()
            scroll.setWidget(page)

            # Fill the host window with the viewport. The page supplies the padding.
            body = QVBoxLayout(self)
            body.setContentsMargins(0, 0, 0, 0)
            body.addWidget(scroll)

            # Center the dashboard inside the scrollable page. The outer
            # stretches absorb any width beyond the dashboard's preferred span.
            page_layout = QHBoxLayout(page)
            page_layout.setContentsMargins(0, 0, 0, 0)
            page_layout.addStretch()
            self.dashboard = QWidget()
            self.dashboard.setMaximumWidth(1600)
            page_layout.addWidget(self.dashboard, 1)
            page_layout.addStretch()

            # Stack the panels so the graph can take the available height.
            content = QVBoxLayout(self.dashboard)
            content.setContentsMargins(22, 18, 22, 18)
            content.setSpacing(12)

            header = self.header()
            content.addLayout(header)
            config_path = Path(CHANNEL_CONFIG_PATH)
            profiles = load_capture_profiles(config_path)
            self.settings = Settings(profiles)
            content.addWidget(self.settings)

            # Keep the chart and its controls together when the metrics go beside them.
            self.capture_view = QWidget()
            capture = QVBoxLayout(self.capture_view)
            capture.setContentsMargins(0, 0, 0, 0)
            capture.setSpacing(12)

            # Stack the channel beneath the title so its length cannot shift the heading.
            graph_heading = QVBoxLayout()
            graph_heading.setSpacing(2)
            graph_title = label("Live current waveform", size=12, bold=True)
            graph_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
            graph_heading.addWidget(graph_title)

            self.channel = label("", muted=True)
            self.channel.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.channel.setWordWrap(True)
            graph_heading.addWidget(self.channel)
            capture.addLayout(graph_heading)

            self.waveform = Waveform()
            capture.addWidget(self.waveform, 1)
            actions = self.action_bar()
            capture.addLayout(actions)

            self.message = label("Open Channels to discover and select an input on the DAQ6510.", muted=True)
            self.message.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.message.setWordWrap(True)
            self.error_detail = ""
            self.error_details = button("Error details", "mdi6.information-outline")
            self.error_details.clicked.connect(lambda: show_error_details(self, self.error_detail))
            self.error_details.hide()

            feedback = QHBoxLayout()
            feedback.addWidget(self.message, 1)
            feedback.addWidget(self.error_details, alignment=Qt.AlignmentFlag.AlignTop)
            capture.addLayout(feedback)

            capture.addStretch()
            self.metrics = Metrics()

            # The waveform and both metrics cards share the same width in a vertical stack.
            content.addWidget(self.capture_view, 1)
            content.addWidget(self.metrics)
            content.addStretch()
            # The controller connects signals to controls only after every control exists.
            self.controller = ScopeController(self, resource)
            self.channels.clicked.connect(self.configure_channels)

            # Size the initial window to the current screen in Qt logical pixels.
            self.scrollbar_width = scroll.verticalScrollBar().sizeHint().width()
            minimum_width = self.dashboard.minimumSizeHint().width() + self.scrollbar_width
            self.setMinimumSize(minimum_width, 480)
            screen = self.screen().availableGeometry()
            height = min(900, round(screen.height() * 0.88))
            width = min(round(height * 1.45), round(screen.width() * 0.94))
            self.resize(width, height)
            window_width = self.width()
            self.arrange_dashboard(window_width)

        def arrange_dashboard(self: Self, window_width: int):
            """
            Reflow the advanced form before its current minimum size constrains a resize.
            Reserve room for the scrollbar so toggling the form does not change its columns.
            """
            available_width = window_width - self.scrollbar_width
            dashboard_width = min(available_width, self.dashboard.maximumWidth())
            margins = self.dashboard.layout().contentsMargins()
            card_width = dashboard_width - margins.left() - margins.right()
            self.settings.arrange_fields(card_width)
            self.metrics.arrange_fields(card_width)

        def resizeEvent(self: Self, event: QResizeEvent):
            """Update the form and metric columns for the new dashboard width."""
            size = event.size()
            width = size.width()
            self.arrange_dashboard(width)
            super().resizeEvent(event)

        def configure_channels(self: Self):
            """Keep instrument configuration separate from the acquisition worker."""
            if self.controller.active():
                return

            dialog = ChannelConfiguration(self.controller.resource, self)
            dialog.exec()

            selected = dialog.selected
            state = dialog.state

            if selected is not None and state is not None:
                self.controller.resource = state.resource
                self.settings.select_channel(selected, state.line_hz)
                self.message.setText("Capture uses the scope's DC voltage range, NPLC, and local shunt value.")
                self.error_details.hide()

            dialog.deleteLater()

        def header(self: Self) -> QHBoxLayout:
            """
            Build the top row: brand mark, title block, and connection status.

            Three groups laid left to right:
               * The mark is the window icon reused at pixel size; 
               * The middle block stacks the product title over a one-line description;
               * The right side reports connection state;

            The status starts as "Disconnected" so the window is never briefly blank before the controller runs.
            """
            heading = QHBoxLayout()
            heading.setSpacing(10)

            # Brand mark: the window icon rendered at 32 px for the header row.
            mark = QLabel()
            brand_icon = self.windowIcon()
            mark_image = brand_icon.pixmap(32, 32)
            mark.setPixmap(mark_image)
            heading.addWidget(mark)

            # Title block: product name above the one-line description of what the instrument setup is.
            titles = QVBoxLayout()
            titles.setSpacing(1)
            title = label("Current Oscilloscope", size=21, bold=True)
            subtitle = label("Keithley DAQ6510 \u00b7 DC voltage across a shunt", muted=True)
            titles.addWidget(title)
            titles.addWidget(subtitle)
            heading.addLayout(titles)

            # Push the status group to the far right.
            heading.addStretch()

            self.channels = button("Channels", "mdi6.cog-outline")
            heading.addWidget(self.channels)

            # Status group: icon and text kept vertically centered on the row.
            self.status_icon = QLabel()
            self.status = label("", bold=True)
            heading.addWidget(self.status_icon, alignment=Qt.AlignmentFlag.AlignVCenter)
            heading.addWidget(self.status, alignment=Qt.AlignmentFlag.AlignVCenter)

            # Seed with a disconnected state so the window does not flash an empty
            # status between construction and the controller's first update.
            self.set_status("Disconnected", "mdi6.lan-disconnect")

            return heading

        def action_bar(self: Self) -> QHBoxLayout:
            """
            Build the row of capture controls under the waveform.

            Two groups: 
               * The run controls (start, pause, stop, record) drive the capture lifecycle; 
               * The export controls (CSV, PNG);
            Save what has already been captured.

            Start is styled as the primary action so the operator's eye lands on it first.
            """
            controls = QHBoxLayout()
            controls.setSpacing(7)

            # Run controls: Start is primary; the others are neutral because they only make sense once a run exists.
            self.start = button("Start", "mdi6.play-circle-outline", primary=True)
            self.pause = button("Pause", "mdi6.pause-circle-outline")
            self.stop = button("Stop", "mdi6.stop-circle-outline")
            self.record = button("Record", "mdi6.record-circle-outline")

            # Export controls: act on the current capture without changing its state.
            self.csv = button("Export CSV", "mdi6.download-outline")
            self.png = button("Save PNG", "mdi6.image-outline")

            # One loop over the same order the buttons were constructed in, so adding a button above only requires appending it here.
            run_controls = (self.start, self.pause, self.stop, self.record)
            export_controls = (self.csv, self.png)
            for control in (*run_controls, *export_controls):
                controls.addWidget(control)

            controls.setAlignment(Qt.AlignmentFlag.AlignHCenter)
            return controls

        def set_status(self: Self, text: str, glyph: str, detail: str = "", color: str | None = None):
            """
            Update the connection indicator in the header.
            Glyph, text, and label foreground share one color so a status change  reads as a single signal.
            The color defaults to the theme's muted ink.
            """
            # Resolved at call time, not import time, so the fallback tracks the theme the application is actually using.
            status_color = color if color is not None else controls()["muted_ink"]

            # Icon and label foreground move together: one color, one status.
            status_icon: QIcon = icon(glyph, color=status_color)
            status_image = status_icon.pixmap(18, 18)
            self.status_icon.setPixmap(status_image)

            palette = self.status.palette()
            palette_color = QColor(status_color)
            palette.setColor(QPalette.ColorRole.WindowText, palette_color)

            self.status.setPalette(palette)
            self.status.setText(text)
            self.status.setToolTip(detail)

        def show_capture_error(self: Self, detail: str):
            """Show the capture error summary below the chart and retain the full report."""
            self.error_detail = detail
            summary = detail.splitlines()[0]
            self.set_status("Disconnected", "mdi6.lan-disconnect", color=KEITHLEY_RED)
            self.message.setText(summary)
            self.error_details.show()

        def closeEvent(self: Self, event: QCloseEvent):
            """
            Defer the window close while a capture is still running.

            - A capture holds the VISA session and the scratch CSV open.
            - Closing the window out from under it would kill the worker mid-write.
            - The controller is asked first: 
                * True means the window can close now.
                * False means an orderly shutdown has started; the controller re-asks once the worker exits.
            """
            if self.controller.close():
                event.accept()
            else:
                event.ignore()


    def launch_ui(argv: list[str] | None = None) -> int:
        """
        Start the Qt application and run its event loop until the window closes.

        Parses the UI-only options, seeds logging, and applies the theme before
        the window is built so its first paint already uses the chosen palette.

        Returns the event loop's exit code.
        """
        parser = argparse.ArgumentParser(description="Current measurement with Keithley DAQ6510.")
        parser.add_argument("--resource", help="Exact VISA resource string. USB is auto-detected by default.")
        parser.add_argument("--debug", action="store_true", help="Log SCPI and VISA operations.")

        args = parser.parse_args(argv)
        resource: str | None = args.resource

        log_level: int = logging.DEBUG if args.debug else logging.INFO
        logging.basicConfig(level=log_level, format="%(message)s")

        QGuiApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)

        qt_args: list[str] = [sys.argv[0]]
        app = QApplication(qt_args)

        # Theme must be applied before the window is built: 
        # widgets read the palette once at construction and will not repaint on a later change.
        configure_appearance(app)

        try:
            window = ScopeWindow(resource)
        except (OSError, ValueError, ConfigError) as error:
            message = str(error)
            logging.error(message)
            QMessageBox.critical(None, "Channel settings", message)
            return 2
        window.show()

        exit_code = app.exec()
        return exit_code


    return launch_ui(argv)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--gui"]:
        arguments = sys.argv[2:]
        exit_code = run_oscilloscope(arguments)
        sys.exit(exit_code)

    arguments = sys.argv[2:] if sys.argv[1:2] == ["--cli"] else sys.argv[1:]
    exit_code = main(arguments)
    sys.exit(exit_code)
