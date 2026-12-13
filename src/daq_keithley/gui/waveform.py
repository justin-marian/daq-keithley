"""
Live current trace plotted against the DAQ6510's relative timestamps.
The widget owns its own plotting surface.
The trace updates and PNG export share one figure rather than duplicating the axis setup.
"""

import math
from collections.abc import Iterator
from pathlib import Path
from typing import Self

from PySide6.QtGui import QResizeEvent
from PySide6.QtWidgets import QSizePolicy
from PySide6.QtWidgets import QVBoxLayout
from PySide6.QtWidgets import QWidget

from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
from matplotlib.figure import Figure
from matplotlib.ticker import AutoLocator

from daq_keithley.gui.theme import display
from daq_keithley.gui.widgets import panel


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

        # Center the waiting message as a block.
        # Point offsets keep the lines together when the plot height changes or the figure is exported.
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

        self.setMinimumHeight(minimum_height)
        self.setMaximumHeight(height_limit)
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
