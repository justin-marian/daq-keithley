"""
Entry point for ``python -m daq_controller``.
Dispatches:
    * to the Qt UI when the first argument is ``--ui``,
    * to the text CLI when it is ``--cli``,
    * otherwise shows the usage.
"""

import sys
from pathlib import Path


if __name__ == "__main__":
    # Insert it explicitly when a package is actually present.
    if __package__:
        entry_file = Path(__file__)
        entry_file = entry_file.resolve()
        package_directory = str(entry_file.parent)
        sys.path.insert(0, package_directory)

    # ``--ui`` selects the GUI and forwards any remaining arguments to it;
    if sys.argv[1:2] == ["--ui"]:
        from ui.window import launch_ui

        arguments: list[str] = sys.argv[2:]
        exit_code = launch_ui(arguments)
        sys.exit(exit_code)

    # ``--cli`` selects the text CLI, which parses its own arguments;
    elif len(sys.argv) > 1:
        from cli import main

        arguments = sys.argv[2:] if sys.argv[1] == "--cli" else sys.argv[1:]
        exit_code = main(arguments)
        sys.exit(exit_code)

    # anything else is a caller mistake;
    else:
        print("usage: python -m daq_controller [--ui | --cli]", file=sys.stderr)
        sys.exit(2)
