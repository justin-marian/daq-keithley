"""
Discover and configure the scanner inputs installed in a Keithley DAQ6510.

The inventory comes from the scanner cards. It includes inputs that have
never been labeled, configured for a measurement, or added to a scan.

Readback, planning, and applying changes are separate operations. The
front end can show the exact SCPI plan before sending it. The apply methods
verify that the instrument and its relevant settings still match the
snapshot used to build the plan.
"""

import re
from configparser import ConfigParser
from configparser import Error as ConfigError
from pathlib import Path
from dataclasses import fields
from dataclasses import replace
from typing import Annotated
from typing import Self

from pydantic import ConfigDict
from pydantic import Field
from pydantic import ValidationInfo
from pydantic import field_validator
from pydantic import with_config
from pydantic.dataclasses import dataclass

from daq_keithley.constants import SHUNT_OHM
from daq_keithley.constants import NPLC
from daq_keithley.constants import AUTOZERO
from daq_keithley.constants import DURATION_S
from daq_keithley.constants import RANGE_V
from daq_keithley.constants import VOLTAGE_RANGES_V
from daq_keithley.constants import RATE_HZ
from daq_keithley.constants import MIN_NPLC
from daq_keithley.constants import MAX_NPLC
from daq_keithley.constants import MIN_DURATION_S
from daq_keithley.constants import MAX_DURATION_S
from daq_keithley.constants import AC_FUNCTIONS
from daq_keithley.constants import CURRENT_FUNCTIONS
from daq_keithley.constants import MAX_CHANNEL_LABEL_LENGTH
from daq_keithley.constants import MAX_SCAN_COUNT
from daq_keithley.constants import NO_SCANNER_CARD_ERROR
from daq_keithley.constants import SCANNER_SLOTS
from daq_keithley.constants import SCANNER_SLOT_WIDTH
from daq_keithley.constants import TEMPERATURE_SENSORS
from daq_keithley.constants import THERMOCOUPLE_TYPES
from daq_keithley.constants import VOLTAGE_FUNCTIONS

from daq_keithley.instrument import SMUKeithleyDAQ6510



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
