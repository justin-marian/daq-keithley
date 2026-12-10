"""
Entry point for ``python -m daq_keithley``.
Dispatches:
    * to the Qt UI when the first argument is ``--gui``,
    * to the text CLI when it is ``--cli``,
    * otherwise shows the usage.
"""

import sys


if __name__ == "__main__":
    # ``--gui`` selects the GUI and forwards any remaining arguments to it;
    if sys.argv[1:2] == ["--gui"]:
        from daq_keithley.gui.window import launch_ui

        arguments: list[str] = sys.argv[2:]
        exit_code = launch_ui(arguments)
        sys.exit(exit_code)

    # ``--cli`` selects the text CLI, which parses its own arguments;
    elif len(sys.argv) > 1:
        from daq_keithley.cli import main

        arguments = sys.argv[2:] if sys.argv[1] == "--cli" else sys.argv[1:]
        exit_code = main(arguments)
        sys.exit(exit_code)

    # anything else is a caller mistake;
    else:
        print("usage: python -m daq_keithley [--gui | --cli]", file=sys.stderr)
        sys.exit(2)
