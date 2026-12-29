"""Estimate monthly EV power from how far consumption drops when charging stops."""

from collections.abc import Sequence
from datetime import date, datetime, timedelta
from decimal import Decimal
from statistics import mean, median, quantiles

from .consumption import consumption_readings, midnight
from .ev import MINIMUM_CLEAN_STOPS, REFERENCE_MODEL, SAMPLE_INTERVAL, EVModel, find_regions
from .models import EnergyBalanceDay


CALIBRATION_MONTHS = 2
WINDOW_SAMPLES = 2
GUARD_SAMPLES = 2
MAXIMUM_SPREAD_KW = Decimal("0.2")


def stop_windows(stop: datetime, *, interval: timedelta = SAMPLE_INTERVAL, samples: int = WINDOW_SAMPLES,
                 guard: int = GUARD_SAMPLES) -> tuple[list[datetime], list[datetime]]:
    """Return the readings to compare on both sides, skipping those that may contain part of the stop."""
    before = guard // 2
    after = guard - before
    return ([stop + offset * interval for offset in range(-before - samples, -before)],
            [stop + offset * interval for offset in range(after, after + samples)])


def stop_rejections(before: Sequence, after: Sequence, region_q10, *, censored: bool,
                    maximum_spread=MAXIMUM_SPREAD_KW) -> list[str]:
    """Explain why a stop cannot measure EV power; an empty list accepts it. None marks a missing reading."""
    reasons = ["censored_region"] if censored else []
    if any(value is None for value in (*before, *after)):
        return [*reasons, "missing_window_samples"]
    drop = mean(before) - mean(after)
    return reasons + [reason for failed, reason in (
        (max(before) - min(before) > maximum_spread, "unstable_before"),
        (max(after) - min(after) > maximum_spread, "unstable_after"),
        (drop <= 0, "nonpositive_drop"),
        # A household load ending inside a lower plateau must not calibrate the EV.
        (drop > region_q10, "drop_exceeds_region_q10"),
    ) if failed]


def clean_stop_drops(readings: dict[datetime, Decimal | None]) -> list[tuple[datetime, Decimal]]:
    """Measure the drop at each clean stop of the regions that count as charging."""
    drops = []
    for start, stop in find_regions(sorted(readings.items())):
        before, after = ([readings.get(stamp) for stamp in stamps] for stamps in stop_windows(stop))
        load = [readings[start + offset * SAMPLE_INTERVAL] for offset in range((stop - start) // SAMPLE_INTERVAL)]
        censored = readings.get(start - SAMPLE_INTERVAL) is None or readings.get(stop) is None
        if not stop_rejections(before, after, quantiles(load, n=10, method="inclusive")[0], censored=censored):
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
                                    end + (GUARD_SAMPLES + WINDOW_SAMPLES) * SAMPLE_INTERVAL)
    drops = [drop for stop, drop in clean_stop_drops(readings) if start <= stop < end]
    power = (median(drops).quantize(Decimal("0.001")) if len(drops) >= MINIMUM_CLEAN_STOPS
             else REFERENCE_MODEL.power_kw)
    return EVModel(power, len(drops), first, last)


def load_ev_model(repository, month: date) -> EVModel:
    """Calibrate from stored days; missing days only leave out their own stops."""
    first, last = calibration_period(month)
    return calibrate(month, repository.load_range(first - timedelta(days=1), last + timedelta(days=1)))
