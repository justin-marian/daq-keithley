"""Compose and launch the oscilloscope."""

import argparse
from configparser import Error as ConfigError
import logging
import sys
from pathlib import Path
from typing import Self

from PySide6.QtCore import Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtGui import QColor
from PySide6.QtGui import QCloseEvent
from PySide6.QtGui import QFont
from PySide6.QtGui import QFontDatabase
from PySide6.QtGui import QIcon
from PySide6.QtGui import QPalette
from PySide6.QtGui import QResizeEvent
from PySide6.QtWidgets import QApplication
from PySide6.QtWidgets import QFrame
from PySide6.QtWidgets import QLabel
from PySide6.QtWidgets import QButtonGroup
from PySide6.QtWidgets import QPushButton
from PySide6.QtWidgets import QMessageBox
from PySide6.QtWidgets import QScrollArea
from PySide6.QtWidgets import QHBoxLayout
from PySide6.QtWidgets import QVBoxLayout
from PySide6.QtWidgets import QWidget
from PySide6.QtWidgets import QSizePolicy

from matplotlib import get_data_path
from qtawesome import icon

from daq_keithley.constants import CHANNEL_CONFIG_PATH

from daq_keithley.gui.theme import KEITHLEY_RED
from daq_keithley.gui.theme import build_palette
from daq_keithley.gui.theme import controls
from daq_keithley.gui.widgets import button
from daq_keithley.gui.widgets import label
from daq_keithley.gui.widgets import show_error_details

from daq_keithley.gui.waveform import Waveform
from daq_keithley.gui.channels import ChannelConfiguration
from daq_keithley.gui.controller import ScopeController
from daq_keithley.gui.metrics import Metrics
from daq_keithley.gui.settings import Settings

from daq_keithley.channels import load_capture_profiles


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

        # Ensure scrollbars only appear when needed (default, but good to be explicit)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        # Scrolls one child. Put every section on the same page.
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
        graph_heading = QHBoxLayout()
        graph_title = label("Live current waveform", size=12, bold=True)
        graph_heading.addWidget(graph_title)

        graph_heading.addStretch() 

        self.channel = label("", muted=True)
        graph_heading.addWidget(self.channel)

        self.scope_group = QButtonGroup(self)

        self.visible = QPushButton("Visible window")
        self.full = QPushButton("Full acquisition")

        for control in (self.visible, self.full):
            control.setCheckable(True)
            control.setMinimumHeight(28)
            self.scope_group.addButton(control)
            graph_heading.addWidget(control)

        self.visible.setChecked(True)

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
        self.metrics.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.scope_group.buttonClicked.connect(self.metrics.scope_changed.emit)

        # The waveform takes up the remaining vertical space
        content.addWidget(self.capture_view, 1)
        content.addWidget(self.metrics)
        content.addStretch()

        # The controller connects signals to controls only after every control exists.
        self.controller = ScopeController(self, resource)
        self.channels.clicked.connect(self.configure_channels)

        # Size the initial window to the current screen in Qt logical pixels.
        self.scrollbar_width = scroll.verticalScrollBar().sizeHint().width()
        self.start_width, self.start_height = 720, 960  #! golden ratio !#
        self.resize(self.start_width, self.start_height)

        self.setWindowFlags(
            Qt.WindowType.Window | 
            Qt.WindowType.WindowTitleHint | 
            Qt.WindowType.WindowSystemMenuHint | 
            Qt.WindowType.WindowMinimizeButtonHint | 
            Qt.WindowType.WindowCloseButtonHint
        )

        # screen = self.screen().availableGeometry()
        # height = min(900, round(screen.height() * 0.88))
        # width = min(round(height * 1.45), round(screen.width() * 0.94))
        # self.resize(width, height)

        print("\n--- WINDOW & DASHBOARD RANGES ---")
        print(f"Window Actual Size:     {self.width()} x {self.height()}")
        print(f"Window Minimum Size:    {self.minimumWidth()} x {self.minimumHeight()}")
        print(f"Dashboard Actual Size:  {self.dashboard.width()} x {self.dashboard.height()}")
        print(f"Dashboard Max Width:    {self.dashboard.maximumWidth()}")
        print(f"Metrics Size Hint:      {self.metrics.sizeHint().width()} x {self.metrics.sizeHint().height()}")
        print("---------------------------------\n")

        window_width, window_height = self.width(), self.height()
        self.arrange_dashboard(window_width, window_height)

    def arrange_dashboard(self: Self, window_width: int, window_height: int):
        """
        Reflow the advanced form before its current minimum size constrains a resize.
        Reserve room for the scrollbar so toggling the form does not change its columns.
        """
        available_width = window_width - self.scrollbar_width
        dashboard_width = min(available_width, self.dashboard.maximumWidth())
        print(f"[Resize] Win: {window_width}x{window_height} | SB: {self.scrollbar_width} | Dash: {dashboard_width}x{self.dashboard.height()}")

        layout = self.dashboard.layout()
        if layout is None:
            return
        margins = layout.contentsMargins()

        card_width = dashboard_width - margins.left() - margins.right()
        self.settings.arrange_fields(card_width)
        self.metrics.arrange_fields(card_width)

    def resizeEvent(self: Self, event: QResizeEvent):
        """Update the form and metric columns for the new dashboard width."""
        width = event.size().width()
        height = event.size().height()
        self.arrange_dashboard(width, height)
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

    # Force Hight-DPI - 4k monitors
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
