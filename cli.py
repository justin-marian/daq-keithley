"""
Text-mode front end that runs one DAQ6510 capture and reports it.
    1. Parses acquisition arguments, validates them.
    2. Drives the capture through the same worker and streamer the GUI uses.
    3. Prints a quality and rate, summary when the run ends.
Errors surface as a non-zero (1-PyVISA/2-Workers) exit status with a one-line reason.
"""

import argparse
import logging
import threading
from datetime import datetime
from pathlib import Path
from typing import NoReturn
from typing import Self

import pyvisa

from constants import CHANNEL_MAP
from constants import DEFAULT_CHANNEL
from constants import DEFAULT_DURATION_S
from constants import DEFAULT_RATE_HZ
from constants import MAX_DURATION_S
from constants import MIN_DURATION_S

from streamer import BufferStreamer

from connection import open_daq, describe_visa_error
from instrument import sample_interval_s
from plotting import plot_current

logger = logging.getLogger(__name__)


class MeasurementParser(argparse.ArgumentParser):
    def error(self: Self, message: str) -> NoReturn:
        detail = " ".join(message.splitlines())
        logger.error(f"Error: {detail}")
        self.exit(2)


def build_parser() -> argparse.ArgumentParser:
    """
    Build the CLI parser, deriving the channel choices from the wiring map.
    The description carries the accepted:
        * value ranges, the rate limit implied by NPLC and line frequency, the duration/count precedence;
        * the formula sheet, so ``--help`` is the single reference for the CLI;
    """

    channel_names = " | ".join(CHANNEL_MAP)
    description = (
        "================================================================================\n"
        "                    Keithley DAQ6510 Current Measurement                        \n"
        "================================================================================\n"
        "Measures DC voltage through a 0.1 ohm shunt and converts it to current.         \n"
        "The DAQ6510 samples on its own clock into defbuffer1; the PC streams it to CSV. \n"
        "--------------------------------------------------------------------------------\n"
        "ACCEPTED VALUES                                                                 \n"
        f"channel : {channel_names:<70}                                                  \n"
        "duration: 0.0000005...100000 s; used only when count is not specified           \n"
        "rate    : > 0 Hz; used by both duration and count modes                         \n"
        "count   : >= 1 reading; overrides duration when specified                       \n"
        "NPLC    : 0.0005...15 at 60 Hz | 0.0005...12 at 50/400 Hz                       \n"
        "--------------------------------------------------------------------------------\n"
        "RATE LIMIT                                                                      \n"
        "A reading takes NPLC / line-frequency seconds. At 50 Hz, NPLC 1 = 20 ms, so the \n"
        "rate cannot exceed 50 readings/s. For 100 readings/s use NPLC <= 0.5 (e.g. 0.1).\n"
        "--------------------------------------------------------------------------------\n"
        "MEASUREMENT MODES                                                               \n"
        "duration only : -d controls DurationLoop                                        \n"
        "count only    : -c controls SimpleLoop                                          \n"
        "count + dur.  : -c wins; supplied -d value is ignored                           \n"
        "neither       : default duration = 600 s                                        \n"
        "--------------------------------------------------------------------------------\n"
        "EXAMPLES                                                                        \n"
        "duration mode : -ch CL30 -d 1800 -s 100 -n 0.1                                  \n"
        "count mode    : -ch CL30 -c 1000 -s 100 -n 0.1                                  \n"
        'fixed address : -n 0.1 --resource "USB0::0x05E6::0x6510::<serial>::INSTR"       \n'
        "--------------------------------------------------------------------------------\n"
        "FORMULA                            |     INPUT -> OUTPUT                        \n"
        "--------------------------------------------------------------------------------\n"
        "interval = 1 / rate                |     sample rate -> requested interval      \n"
        "duration = count / rate            |     sample count + rate -> duration        \n"
        "aperture = NPLC / line frequency   |     NPLC -> DAQ6510 integration time       \n"
        "delay = max(0, interval - aperture)|     trigger delay before each reading      \n"
        "current = voltage / shunt * 1000   |     voltage + shunt -> current [mA]        \n"
        "================================================================================\n"
    )

    parser = MeasurementParser(description=description, formatter_class=argparse.RawDescriptionHelpFormatter)

    parser.add_argument("-ch", "--channel", choices=CHANNEL_MAP, default=DEFAULT_CHANNEL, help="Mapped measurement point")
    parser.add_argument("-d", "--duration", type=float, default=DEFAULT_DURATION_S, metavar="SECONDS", help="Duration mode time in seconds: 0.0000005...100000 (default: 600; ignored when -c/--count is used)")
    parser.add_argument("-s", "--rate", type=float, default=DEFAULT_RATE_HZ, metavar="HZ", help="Requested sample rate in Hz: must be > 0 (default: 100; limited by NPLC and DAQ6510 overhead)")
    parser.add_argument("-c", "--count", type=int, default=None, metavar="SAMPLES", help="Count mode exact readings: must be >= 1; overrides --duration and uses count / rate as nominal duration")
    parser.add_argument("-n", "--nplc", type=float, required=True, help="NPLC integration: 0.0005...15 at 60 Hz or 0.0005...12 at 50/400 Hz (use <= 0.5 for 100 Hz at 50 Hz mains)")

    for name, address in CHANNEL_MAP.items():
        option = f"--{name.lower()}"
        help_text = f"Override the DAQ channel for {name} (default: {address})"
        parser.add_argument(option, default=address, metavar="CH", help=help_text)

    parser.add_argument("--resource", default=None, metavar="VISA", help="Exact VISA resource string; skips auto-detection (USB0::0x05E6::0x6510::<serial>::INSTR | TCPIP0::<ip>::inst0::INSTR)")
    parser.add_argument("--no-plot", action="store_true", help="Write the CSV only; skip the PNG plot")
    parser.add_argument("--no-show", action="store_true", help="Save the PNG but do not open the plot window")
    parser.add_argument("--debug", action="store_true", help="Show detailed SCPI/VISA operation logging")

    return parser


def validate(args: argparse.Namespace, channels: dict[str, str], parser: argparse.ArgumentParser):
    """Reject invalid options before opening a VISA session."""
    if args.rate <= 0:
        parser.error("--rate must be greater than 0 Hz.")
    if args.count is None and not MIN_DURATION_S <= args.duration <= MAX_DURATION_S:
        parser.error("--duration must be between 0.0000005 and 100000 seconds.")
    if args.count is not None and args.count <= 0:
        parser.error("--count must be at least 1 reading.")
    if args.nplc <= 0:
        parser.error("--nplc must be greater than 0.")
    if not channels[args.channel].isdigit() or int(channels[args.channel]) <= 0:
        parser.error(f"Invalid channel mapping for {args.channel}: {channels[args.channel]}")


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
        channels: dict[str, str] = {name: getattr(args, name.lower()) for name in CHANNEL_MAP}
        validate(args, channels, parser)
        channel: str = channels[args.channel]

        with open_daq(args.resource) as daq:
            daq.prepare_acquisition(channel, args.rate, args.nplc, args.duration, args.count)

            now = datetime.now()
            timestamp = now.strftime("%Y%m%d_%H%M%S")
            csv_name = f"daq_measure_{args.channel}_CH{channel}_{timestamp}.csv"
            filename = Path(csv_name)

            logger.info(f"CSV file     : {filename}")
            logger.info("Acquiring... press Ctrl+C to stop early (data measured so far is kept).")

            stop_event = threading.Event()

            # A reading cannot be shorter than its integration, so the effective interval is
            # the larger of the requested one and what the instrument can deliver.
            requested_interval_s: float = sample_interval_s(args.rate)
            interval_s: float = max(requested_interval_s, daq.aperture_s)

            streamer = BufferStreamer(daq, filename, stop_event, args.count, interval_s)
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
    except pyvisa.errors.VisaIOError as error:
        logger.error(describe_visa_error(error))
        EXIT_FAILURE_VISA = 2
        return EXIT_FAILURE_VISA
    except Exception as error:
        logger.error(f"Error: {error}")
        EXIT_FAILURE = 1
        return EXIT_FAILURE
