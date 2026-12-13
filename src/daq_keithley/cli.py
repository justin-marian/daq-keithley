"""
Text-mode front end that runs one DAQ6510 capture and reports it.
    1. Parses acquisition arguments, validates them.
    2. Drives the capture through the same worker and streamer the GUI uses.
    3. Prints a quality and rate, summary when the run ends.
Errors surface as a non-zero (1-PyVISA/2-Workers) exit status with a one-line reason.
"""

import argparse
import logging
import math
import threading
from datetime import datetime
from pathlib import Path
from typing import NoReturn
from typing import Self

from pyvisa.errors import VisaIOError

from daq_keithley.constants import CHANNEL_CONFIG_PATH
from daq_keithley.constants import MIN_DURATION_S
from daq_keithley.constants import MAX_DURATION_S

from daq_keithley.channels import find_capture_profile
from daq_keithley.channels import load_capture_profiles
from daq_keithley.channels import resolve_channel
from daq_keithley.channels import CaptureProfile

from daq_keithley.connection import open_daq
from daq_keithley.connection import describe_visa_error
from daq_keithley.instrument import sample_interval_s
from daq_keithley.streamer import BufferStreamer

from daq_keithley.plotting import plot_current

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
