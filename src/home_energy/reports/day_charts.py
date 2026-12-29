"""The two day charts: household price and consumption."""

from collections import Counter
from collections.abc import Iterable
from datetime import datetime
from decimal import Decimal

from matplotlib.figure import Figure

from ..billing.tariff import estimated_import_price
from ..charts import COLORS, LineSeries, build_line_chart, steady_axis
from ..ev.detection import DailyCharging
from ..home import ZONE
from ..prices.analysis import DEFAULT_HYSTERESIS, DEFAULT_THRESHOLD, PriceAnalysis, analyse_prices
from ..prices.models import DayAheadPriceDay
from ..usage.models import DailyUsage


D = Decimal
USAGE_AXIS = {"top": D(5), "margin": D(1), "tick_step": D(1)}
PRICE_AXIS = {"top": D("0.40"), "margin": D("0.05"), "tick_step": D("0.10")}


def two_hour_ticks(stamps: Iterable[datetime]) -> tuple[list[datetime], list[str]]:
    """Label even Brussels hours, adding the UTC offset to an hour that occurs twice."""
    ticks = [stamp for stamp in stamps
             if stamp.astimezone(ZONE).minute == 0 and stamp.astimezone(ZONE).hour % 2 == 0]
    local_ticks = [stamp.astimezone(ZONE) for stamp in ticks]
    counts = Counter(local.replace(tzinfo=None, fold=0) for local in local_ticks)
    return ticks, [local.strftime("%H:%M") +
                   ("\n" + local.strftime("%z")[:3] if counts[local.replace(tzinfo=None, fold=0)] > 1 else "")
                   for local in local_ticks]


def _edges(intervals) -> list[datetime]:
    return [stamp for interval in intervals for stamp in (interval.start_at, interval.end_at)]


def _steps(values: Iterable) -> list:
    """Hold each value over its whole interval; pairs with _edges."""
    return [value for value in values for _ in range(2)]


def _day_chart(lines: list[LineSeries], intervals, **options) -> Figure:
    ticks, labels = two_hour_ticks(interval.start_at for interval in intervals)
    start, end = intervals[0].start_at, intervals[-1].end_at
    return build_line_chart(lines, figsize=(12, 5), xticks=[*ticks, end], xticklabels=[*labels, "24:00"],
                            xlim=(start, end), **options)


def create_price_chart(day: DayAheadPriceDay, *, threshold: Decimal = DEFAULT_THRESHOLD,
                       hysteresis: Decimal = DEFAULT_HYSTERESIS, analysis: PriceAnalysis | None = None) -> Figure:
    """Plot estimated EUR/kWh; warnings and their settings stay in day-ahead EUR/MWh."""
    if analysis is None:
        analysis = analyse_prices(day, threshold=threshold, hysteresis=hysteresis)
    x = _edges(day.intervals)
    prices = [estimated_import_price(interval.price_eur_per_mwh, day.day) for interval in day.intervals]
    plotted, lines = list(prices), []
    if analysis.reference_prices is not None:
        reference = [estimated_import_price(D(str(price)), day.day) for price in analysis.reference_prices]
        plotted += reference
        lines.append(LineSeries(x, _steps(reference), label="Reference profile", role="muted"))
    lines.append(LineSeries(x, _steps(prices), label=str(day.day), linewidth=2.5))
    if analysis.high_price_ranges:
        trigger = D(str(threshold))
        lower = trigger - D(str(hysteresis))
        label = (f"> €{estimated_import_price(trigger, day.day):.2f} peak · "
                 f"> €{estimated_import_price(lower, day.day):.2f} range")
        high = _steps(price if high else None for price, high in zip(prices, analysis.high_mask))
        lines.append(LineSeries(x, high, label=label, role="error", linewidth=2.8))
    ylim, yticks = steady_axis(plotted, **PRICE_AXIS)
    return _day_chart(lines, day.intervals, title="Estimated electricity price",
                      subtitle=f"{day.day} · {day.market} · {day.timezone} · "
                               "Day-ahead price plus supplier, grid, taxes and VAT · excl. capacity and fixed costs",
                      ylabel="€/kWh", y_formatter=lambda value: f"{value:.2f}", ylim=ylim, yticks=yticks)


def create_usage_chart(usage: DailyUsage, ev: DailyCharging | None = None) -> Figure:
    """Preserve five-minute intervals without smoothing; EV charging is an overlay."""
    x = _edges(usage.consumption)
    total = [interval.power_kw for interval in usage.consumption]
    lines = [LineSeries(x, _steps(total), label="Total consumption")]
    title, plotted = "Energy consumption", list(total)
    subtitle = f"{usage.day} · {ZONE.key} · Total {usage.total_kwh:.2f} kWh"
    if ev is not None:
        charging = [ev.power_at(interval.start_at) for interval in usage.consumption]
        plotted += charging
        lines.append(LineSeries(x, _steps(charging), label="Estimated EV charging", role="accent"))
        title += " and EV charging"
        detail = f"{len(ev.blocks)} EV block(s)" if ev.blocks else "No EV charging detected"
        subtitle += f" · EV {ev.total_kwh:.2f} kWh · {detail}"
    ylim, yticks = steady_axis(plotted, **USAGE_AXIS)
    figure = _day_chart(lines, usage.consumption, title=title, subtitle=subtitle, ylabel="kW", ylim=ylim, yticks=yticks)
    if ev is not None:
        figure.axes[0].fill_between(x, 0, [float(power) for power in _steps(charging)], color=COLORS["accent"], alpha=0.18)
    return figure
