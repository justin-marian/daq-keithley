"""
VISA discovery and the session that opens the DAQ6510.
Owns the connection lifecycle: 
   * probing backends, choosing a resource, and opening a bounded session with the timeouts the rest of the app relies on.
"""

import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import cast

import pyvisa
from pyvisa.resources import MessageBasedResource
from pyvisa.errors import VisaIOError

from daq_keithley.constants import CONNECT_ATTEMPTS
from daq_keithley.constants import CONNECT_RETRY_S
from daq_keithley.constants import OPEN_TIMEOUT_MS
from daq_keithley.constants import MEASUREMENT_TIMEOUT_MS

from daq_keithley.instrument import SMUKeithleyDAQ6510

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


def list_resources(rm: pyvisa.ResourceManager) -> list[str]:
    """List addresses visible to a VISA backend; discovery failure reads as empty."""
    try:
        resources = list(rm.list_resources())
        return resources
    except pyvisa.errors.VisaIOError as error:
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


def open_connection(resource: str | None, timeout_ms: int) -> tuple[pyvisa.ResourceManager, MessageBasedResource, str]:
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
            rm = pyvisa.ResourceManager(backend)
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

                except pyvisa.errors.VisaIOError as error:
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
