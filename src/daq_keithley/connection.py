"""
VISA discovery and the session that opens the DAQ6510.
Owns the connection lifecycle: 
   * probing backends, choosing a resource, and opening a bounded session with the timeouts the rest of the app relies on.
"""
import warnings
import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import cast

from pyvisa import ResourceManager
from pyvisa.resources import MessageBasedResource
from pyvisa.errors import VisaIOError

from daq_keithley.constants import CONNECT_ATTEMPTS
from daq_keithley.constants import CONNECT_RETRY_S
from daq_keithley.constants import OPEN_TIMEOUT_MS
from daq_keithley.constants import MEASUREMENT_TIMEOUT_MS

from daq_keithley.instrument import SMUKeithleyDAQ6510

# Windows systems may not have the underlying C library for GPIB - desn;t appear after NI-VISA is installed
warnings.filterwarnings("ignore", category=UserWarning, module="gpib_ctypes")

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

CONNECTION_CHECKLIST = """Checklist (most common causes first):
  1. Another program owns the instrument:
     \u00b7 close KickStart, TSP Toolkit, NI MAX, the VISA Interactive Control
     \u00b7 any python.exe left over from an interrupted run (Task Manager).
  2. Power-cycle the DAQ6510 and unplug/replug the USB cable.
     \u00b7 A run that was killed while the trigger model was running can leave the USBTMC session stuck.
  3. Use the REAR USB Type-B port (not the front USB host port), a direct port, no hub.
  4. The device must show up in NI MAX or the Keithley Configuration Panel as USB0::0x05E6::0x6510::<serial>::INSTR.
     \u00b7 If it does not, install NI-VISA / Keithley I/O Layer.
  5. If it does show up there, pass the exact string: --resource "USB0::0x05E6::0x6510::<serial>::INSTR"
     \u00b7 (also printed on the instrument: MENU > Communication > USB).
  6. pyvisa-py only works if the device is bound to a libusb driver, which breaks NI-VISA for it.
     \u00b7 Do not mix the two on the same machine.
  7. LAN alternative (unplug USB first, USB has priority): --resource "TCPIP0::<ip>::inst0::INSTR\"
"""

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
        resources = list(rm.list_resources("(USB|TCPIP)?*::INSTR"))  # list(rm.list_resources())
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
    candidates = []

    for resource in resources:
        address = resource.upper()

        if not address.startswith(("USB", "TCPIP")) or not address.endswith("::INSTR"):
            continue
        if "0X05E6::0X6510::" in address or "DAQ6510" in address:
            return resource

        candidates.append(resource)

    for resource in candidates:
        if "0X05E6" in resource.upper() or "KEITHLEY" in resource.upper():
            return resource

    return candidates[0] if candidates else None


def open_connection(resource: str | None, timeout_ms: int) -> tuple[ResourceManager, MessageBasedResource, str]:
    """
    Open a session with the selected resource and I/O timeout.

    An explicit address wins over USB discovery.
    The default VISA backend is tried first with retries, then the PyVISA-py once.

    Each backend uses a one manager for both discovery and opening, so the address seen in discovery is the one opened.
    On total failure the observed addresses and per-backend errors are folded into the raised exception.
    """
    rm = ResourceManager("@ivi")
    seen: list[str] = []
    last_error: VisaIOError | None = None

    for attempt in range(1, CONNECT_ATTEMPTS + 1):
        found = list_resources(rm)
        seen = list(dict.fromkeys(seen + found))
        target = resource or pick_daq_resource(found)

        logger.debug(f"Attempt {attempt}/{CONNECT_ATTEMPTS}: resources={found}, target={target}")

        if target:
            try:
                inst = cast(MessageBasedResource, rm.open_resource(target, open_timeout=OPEN_TIMEOUT_MS))
                inst.timeout = timeout_ms

                logger.info("VISA backend : IVI")
                logger.info(f"Resource     : {target}")

                return rm, inst, target

            except VisaIOError as error:
                last_error = error
                logger.warning(f"Connection failed: {describe_visa_error(error)}")

        if attempt < CONNECT_ATTEMPTS:
            logger.info(f"Retrying in {CONNECT_RETRY_S:g} s ({attempt}/{CONNECT_ATTEMPTS})...")
            time.sleep(CONNECT_RETRY_S)

    rm.close()
    raise RuntimeError(format_connection_help(resource, seen, [], last_error))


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
    def fmt(label: str, text: str) -> str:
        prefix = f"{label:<30} : "
        indent = " " * len(prefix)
        return prefix + str(text).replace("\n", "\n" + indent)

    lines = ["Could not open the DAQ6510 over VISA."]

    if last_error is not None:
        flattened_error = " ".join(str(last_error).splitlines())
        lines.append(fmt("Last VISA error", flattened_error))

    req_str = resource or '(auto-detect USB0::0x05E6::0x6510::...)'
    lines.append(fmt("Requested", req_str))
    
    seen_str = ', '.join(seen) if seen else 'none'
    lines.append(fmt("Resources seen", seen_str))

    if notes:
        lines.append("")
        for note in notes:
            lines.append(fmt("Note", note))

    lines.append("")
    lines.append(CONNECTION_CHECKLIST)
    return "\n".join(lines)
