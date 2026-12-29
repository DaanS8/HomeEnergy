"""Compose an estimated household price chart from stored day-ahead prices."""

from collections import Counter
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from typing import Sequence
from zoneinfo import ZoneInfo

from matplotlib.figure import Figure

from ..billing.calculation import estimated_import_price
from ..charts import LineSeries, build_line_chart
from .analysis import (DEFAULT_HYSTERESIS, DEFAULT_THRESHOLD, SUPPLIED_REFERENCE_PROFILE,
                       PriceAnalysis, analyse_prices)
from .models import DayAheadPriceDay


AXIS_TOP = Decimal("0.40")
AXIS_MARGIN = Decimal("0.05")
TICK_STEP = Decimal("0.10")


def _price_axis(prices: Sequence[Decimal]) -> tuple[tuple[Decimal, Decimal], list[Decimal]]:
    """Keep 0 to 0.40 EUR/kWh and extend it only when prices need the room."""
    lowest = min(prices)
    bottom = lowest - AXIS_MARGIN if lowest < 0 else Decimal(0)
    top = max(AXIS_TOP, max(prices) + AXIS_MARGIN)
    first = int((bottom / TICK_STEP).to_integral_value(ROUND_CEILING))
    last = int((top / TICK_STEP).to_integral_value(ROUND_FLOOR))
    return (bottom, top), [TICK_STEP * index for index in range(first, last + 1)]


def create_price_chart(day: DayAheadPriceDay, *, threshold: Decimal = DEFAULT_THRESHOLD,
                       hysteresis: Decimal = DEFAULT_HYSTERESIS,
                       reference_profile: Sequence | None = SUPPLIED_REFERENCE_PROFILE,
                       analysis: PriceAnalysis | None = None) -> Figure:
    """Plot estimated EUR/kWh; warnings and their settings stay in day-ahead EUR/MWh."""
    if analysis is None:
        analysis = analyse_prices(day, threshold=threshold, hysteresis=hysteresis,
                                  reference_profile=reference_profile)
    x = [stamp for interval in day.intervals for stamp in (interval.start_at, interval.end_at)]
    prices = [estimated_import_price(interval.price_eur_per_mwh, day.day) for interval in day.intervals]
    plotted = list(prices)
    lines = []
    if analysis.reference_prices is not None:
        reference = [estimated_import_price(Decimal(str(price)), day.day) for price in analysis.reference_prices]
        plotted += reference
        lines.append(LineSeries(x, [price for price in reference for _ in range(2)],
                                label="Reference profile", role="muted"))
    lines.append(LineSeries(x, [price for price in prices for _ in range(2)], label=str(day.day), linewidth=2.5))
    if analysis.high_price_ranges:
        trigger = Decimal(str(threshold))
        lower = trigger - Decimal(str(hysteresis))
        label = (f"> €{estimated_import_price(trigger, day.day):.2f} peak · "
                 f"> €{estimated_import_price(lower, day.day):.2f} range")
        high_curve = [price if high else None
                      for price, high in zip(prices, analysis.high_mask) for _ in range(2)]
        lines.append(LineSeries(x, high_curve, label=label, role="error", linewidth=2.8))
    zone = ZoneInfo(day.timezone)
    tick_times = [instant for instant in x[::2]
                  if instant.astimezone(zone).minute == 0 and instant.astimezone(zone).hour % 2 == 0]
    local_ticks = [instant.astimezone(zone) for instant in tick_times]
    counts = Counter(local.strftime("%H:%M") for local in local_ticks)
    # Brussels has whole-hour UTC offsets; compact +02/+01 labels avoid
    # collisions between repeated clock hours separated by one elapsed hour.
    tick_labels = [local.strftime("%H:%M") +
                   ("\n" + local.strftime("%z")[:3] if counts[local.strftime("%H:%M")] > 1 else "")
                   for local in local_ticks]
    ylim, yticks = _price_axis(plotted)
    return build_line_chart(lines, title="Estimated electricity price",
                            subtitle=f"{day.day} · {day.market} · {day.timezone} · "
                                     "Day-ahead price plus supplier, grid, taxes and VAT · excl. capacity and fixed costs",
                            ylabel="€/kWh", figsize=(12, 5), y_formatter=lambda value: f"{value:.2f}",
                            ylim=ylim, yticks=yticks,
                            xticks=[*tick_times, x[-1]], xticklabels=[*tick_labels, "24:00"],
                            xlim=(x[0], x[-1]))
