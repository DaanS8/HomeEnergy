"""Daily measured consumption with estimated EV blocks, ready for sharing."""

from collections import Counter
from collections.abc import Iterable
from datetime import datetime
from decimal import Decimal

from matplotlib.figure import Figure

from ..charts import COLORS, LineSeries, build_line_chart, steady_axis
from .consumption import ZONE
from .models import DailyUsage


AXIS_TOP = Decimal(5)
AXIS_MARGIN = Decimal(1)
TICK_STEP = Decimal(1)


def two_hour_ticks(stamps: Iterable[datetime]) -> tuple[list[datetime], list[str]]:
    """Label even Brussels hours, adding the UTC offset to an hour that occurs twice."""
    ticks = [stamp for stamp in stamps
             if stamp.astimezone(ZONE).minute == 0 and stamp.astimezone(ZONE).hour % 2 == 0]
    local_ticks = [stamp.astimezone(ZONE) for stamp in ticks]
    counts = Counter(local.replace(tzinfo=None, fold=0) for local in local_ticks)
    return ticks, [local.strftime("%H:%M") +
                   ("\n" + local.strftime("%z")[:3] if counts[local.replace(tzinfo=None, fold=0)] > 1 else "")
                   for local in local_ticks]


def create_ev_usage_chart(report: DailyUsage) -> Figure:
    """Preserve five-minute intervals and cross-midnight clipping without smoothing."""
    x = [stamp for interval in report.consumption for stamp in (interval.start_at, interval.end_at)]
    total = [interval.power_kw for interval in report.consumption for _ in range(2)]
    ev = [interval.ev_power_kw for interval in report.consumption for _ in range(2)]
    ticks, labels = two_hour_ticks(interval.start_at for interval in report.consumption)
    detail = f"{len(report.ev_blocks)} EV block(s)" if report.ev_blocks else "No EV charging detected"
    ylim, yticks = steady_axis([*total, *ev], top=AXIS_TOP, margin=AXIS_MARGIN, tick_step=TICK_STEP)
    figure = build_line_chart(
        [LineSeries(x, total, label="Total consumption"),
         LineSeries(x, ev, label="Estimated EV charging", role="accent")],
        title="Energy consumption and EV charging",
        subtitle=f"{report.day} · Europe/Brussels · Total {report.total_kwh:.2f} kWh"
                 f" · EV {report.ev_total_kwh:.2f} kWh · {detail}",
        ylabel="kW", figsize=(12, 5), xticks=[*ticks, x[-1]],
        xticklabels=[*labels, "24:00"], xlim=(x[0], x[-1]),
        ylim=ylim, yticks=yticks,
    )
    figure.axes[0].fill_between(x, 0, [float(power) for power in ev], color=COLORS["accent"], alpha=0.18)
    return figure
