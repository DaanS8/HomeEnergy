"""Estimate monthly EV power from how far consumption drops when charging stops."""

from collections.abc import Sequence
from datetime import date, datetime, timedelta
from decimal import Decimal
from statistics import mean, median, quantiles

from ..days import midnight
from ..usage.consumption import consumption_readings
from ..usage.models import SAMPLE_INTERVAL, EnergyBalanceDay
from .detection import MINIMUM_CLEAN_STOPS, REFERENCE_MODEL, EVModel, find_regions


CALIBRATION_MONTHS = 2
WINDOW_SAMPLES = 2
MAXIMUM_SPREAD_KW = Decimal("0.2")


def _is_clean(before: Sequence, after: Sequence, load_q10: Decimal) -> bool:
    """Accept a stop only when both windows are complete and steady around a believable drop."""
    if any(value is None for value in (*before, *after)):
        return False
    steady = all(max(window) - min(window) <= MAXIMUM_SPREAD_KW for window in (before, after))
    # A household load ending inside a lower plateau must not calibrate the EV.
    return steady and 0 < mean(before) - mean(after) <= load_q10


def clean_stop_drops(readings: dict[datetime, Decimal | None]) -> list[tuple[datetime, Decimal]]:
    """Measure the drop at each clean stop of the regions that count as charging."""
    def window(first: datetime) -> list[Decimal | None]:
        return [readings.get(first + offset * SAMPLE_INTERVAL) for offset in range(WINDOW_SAMPLES)]

    drops = []
    for start, stop in find_regions(sorted(readings.items())):
        # Skip the reading on each side of the stop: it may contain part of it.
        before, after = window(stop - (WINDOW_SAMPLES + 1) * SAMPLE_INTERVAL), window(stop + SAMPLE_INTERVAL)
        load = [readings[start + offset * SAMPLE_INTERVAL] for offset in range((stop - start) // SAMPLE_INTERVAL)]
        at_gap = readings.get(start - SAMPLE_INTERVAL) is None or readings.get(stop) is None
        if not at_gap and _is_clean(before, after, quantiles(load, n=10, method="inclusive")[0]):
            drops.append((stop, mean(before) - mean(after)))
    return drops


def calibration_period(month: date) -> tuple[date, date]:
    """Return the first and last day of the two calendar months before this one."""
    first = month.year * 12 + month.month - 1 - CALIBRATION_MONTHS
    return date(first // 12, first % 12 + 1, 1), month.replace(day=1) - timedelta(days=1)


def calibrate(month: date, days: list[EnergyBalanceDay]) -> EVModel:
    """Use one EV power for the whole month, so its daily and monthly reports agree."""
    first, last = calibration_period(month)
    start, end = midnight(first), midnight(last + timedelta(days=1))
    readings = consumption_readings(days, start - timedelta(days=1),
                                    end + (1 + WINDOW_SAMPLES) * SAMPLE_INTERVAL)
    drops = [drop for stop, drop in clean_stop_drops(readings) if start <= stop < end]
    power = (median(drops).quantize(Decimal("0.001")) if len(drops) >= MINIMUM_CLEAN_STOPS
             else REFERENCE_MODEL.power_kw)
    return EVModel(power, len(drops), first, last)


def load_ev_model(repository, month: date) -> EVModel:
    """Calibrate from stored days; missing days only leave out their own stops."""
    first, last = calibration_period(month)
    return calibrate(month, repository.load_range(first - timedelta(days=1), last + timedelta(days=1)))
