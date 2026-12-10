"""
Current statistics and plots for streamed readings and saved captures.
Both paths share 1 summary, so a live trace and a rendered CSV agree on min/max/average.

Every valid reading reaches the plot, so the rendered trace shows the capture exactly as recorded.
The summary is computed from the same readings that are plotted, so the numbers beside the plot and the drawn line always describe the same set.
"""

import csv
import logging
import math
from collections.abc import Iterable
from pathlib import Path
from typing import Self
from typing import NamedTuple

logger = logging.getLogger(__name__)


class CurrentSummary(NamedTuple):
    """Latest current, minimum, arithmetic mean, and maximum in milliamps."""

    latest: float
    minimum: float
    average: float
    maximum: float


class CurrentStatistics:
    """
    Accumulate current statistics without retaining the samples.

    Keep track of the latest reading even when it is invalid.
    Only finite currents contribute to the mean and extrema.
    This keeps full-run memory use independent of the number of readings.
    """

    def __init__(self: Self):
        self.latest: float = math.nan
        self.minimum: float = math.inf
        self.maximum: float = -math.inf

        self.total = 0.0
        self.count = 0

    def add(self: Self, current: float):
        self.latest = current

        if math.isfinite(current):
            self.minimum = min(self.minimum, current)
            self.maximum = max(self.maximum, current)

            self.total += current
            self.count += 1

    def summary(self: Self) -> CurrentSummary:
        """Return NaNs while no valid measurements are available."""
        if not self.count:
            return CurrentSummary(math.nan, math.nan, math.nan, math.nan)
        return CurrentSummary(self.latest, self.minimum, self.total / self.count, self.maximum)

    @classmethod
    def from_currents(cls: type[Self], currents: Iterable[float]) -> CurrentSummary:
        statistics: CurrentStatistics = cls()
        for current in currents:
            statistics.add(current)
        return statistics.summary()


def plot_current(csv_file: Path, channel: str, show: bool):
    """
    Write an interactive current plot beside the capture CSV and optionally open it.

    A standalone HTML file is always written next to the CSV, so the trace can be
    zoomed, panned, and hovered in any browser without Python or the original data.

    A static PNG is written too when kaleido is installed; if it is missing only the HTML is produced.
    Either way the trace keeps every finite reading, and the statistics shown on the chart come from that same set.
    """
    import plotly.graph_objects as go

    elapsed_s: list[float] = []
    current_ma: list[float] = []

    statistics = CurrentStatistics()

    peak_s: list[float] = []
    peak_ma: list[float] = []

    with open(csv_file, "r", encoding="utf-8") as file:
        for row in csv.DictReader(file):
            current = float(row["current_ma"])
            if not math.isfinite(current):
                continue

            elapsed = float(row["elapsed_s"])
            elapsed_s.append(elapsed)

            if row.get("peak_current_ma", "").startswith("*"):
                peak_s.append(elapsed)
                peak_ma.append(current)

            current_ma.append(current)
            statistics.add(current)

    if not current_ma:
        logger.info("No measurement data available for plotting.")
        return

    values = statistics.summary()
    stats_text = f"Min: {values.minimum:.6f} mA<br>Avg: {values.average:.6f} mA<br>Max: {values.maximum:.6f} mA"

    # Y axis always reaches zero so the trace keeps a visible baseline.
    low: float = min(0.0, min(current_ma))
    high: float = max(0.0, max(current_ma))
    pad: float = max((high - low) * 0.05, 0.01)

    figure = go.Figure()
    figure.add_trace(go.Scattergl(
        x=elapsed_s, y=current_ma, 
        mode="lines", name=channel,
        line=dict(width=1, color="#1f77b4"),
        hovertemplate="t = %{x:.3f} s<br>I = %{y:.6f} mA<extra></extra>"
    ))

    figure.add_trace(go.Scattergl(
        x=peak_s, y=peak_ma, mode="markers", name="Peak current",
        marker=dict(color="#c62828", size=5, symbol="circle")
    ))

    figure.update_layout(
        title=channel,
        xaxis_title=f"DAQ6510 relative time [s] · Peaks: {len(peak_s):,}", yaxis_title="Current [mA]",
        hovermode="x unified", template="plotly_white",
        showlegend=False, margin=dict(l=70, r=20, t=50, b=50),
        annotations=[dict(
            text=stats_text, 
            xref="paper", yref="paper", 
            x=0.99, y=0.98,
            xanchor="right", yanchor="top", 
            showarrow=False, align="right",
            font=dict(size=11, family="monospace"), 
            bgcolor="rgba(255,255,255,0.85)", 
            bordercolor="#cccccc", borderwidth=1
        )],
    )

    figure.update_xaxes(showgrid=False)
    figure.update_yaxes(showgrid=True, gridwidth=0.5, gridcolor="rgba(0,0,0,0.15)")

    if len(elapsed_s) > 1:
        figure.update_xaxes(range=[elapsed_s[0], elapsed_s[-1]])
    figure.update_yaxes(range=[low - pad, high + pad])

    html_file = csv_file.with_suffix(".html")
    figure.write_html(str(html_file), include_plotlyjs="cdn", auto_open=show)
    logger.info(f"Interactive plot: {html_file}")

    plot_file = csv_file.with_suffix(".png")
    try:
        figure.write_image(str(plot_file), width=1600, height=900, scale=1)  # 16:9 ratio
        logger.info(f"Plot file: {plot_file}")
    except (ValueError, ImportError, RuntimeError) as error:
        logger.debug(f"Static PNG skipped: {error}")
