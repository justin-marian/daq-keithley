"""
Configure the measurement unit over VISA and decode its binary readings.
The driver sets up the measurement channel, circular buffer, and trigger model.
It exposes raw voltage and elapsed-time pairs to the streamer: 
    * owns CSV output and the logic for following the buffer write position.
"""

import logging
import struct
import time

from typing import Self

from pyvisa import ResourceManager
from pyvisa.resources import MessageBasedResource
from pyvisa.errors import VisaIOError

from daq_keithley.constants import BUFFER
from daq_keithley.constants import NPLC
from daq_keithley.constants import MIN_NPLC
from daq_keithley.constants import RANGE_V
from daq_keithley.constants import SHUNT_OHM
from daq_keithley.constants import AUTOZERO
from daq_keithley.constants import BYTES_PER_READING
from daq_keithley.constants import IDLE_TRIGGER_STATES
from daq_keithley.constants import MIN_TRIGGER_DELAY_S
from daq_keithley.constants import MAX_TRIGGER_DELAY_S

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
