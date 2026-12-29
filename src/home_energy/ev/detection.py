"""Recognise EV charging in total consumption: a long run above the charging power."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from ..days import day_bounds
from ..usage.consumption import complete_readings
from ..usage.models import SAMPLE_INTERVAL, EnergyBalanceDay


# Mean of 21 clean stops in the 2026-10-23 investigation; see docs/ev-estimation.md.
REFERENCE_POWER_KW = Decimal("2.159")
DETECTION_THRESHOLD_KW = REFERENCE_POWER_KW
MINIMUM_CLEAN_STOPS = 10
MINIMUM_EV_DURATION = timedelta(hours=2)
MODEL_VERSION = "clean-stops-two-month-median-v4"


@dataclass(frozen=True)
class EVModel:
    """The EV power for one month and the clean stops behind it."""

    power_kw: Decimal
    clean_stops: int = 0
    measured_from: date | None = None
    measured_through: date | None = None

    @property
    def calibrated(self) -> bool:
        return self.clean_stops >= MINIMUM_CLEAN_STOPS


REFERENCE_MODEL = EVModel(REFERENCE_POWER_KW)


@dataclass(frozen=True)
class EVBlock:
    start_at: datetime
    end_at: datetime
    power_kw: Decimal
    energy_kwh: Decimal


@dataclass(frozen=True)
class DailyCharging:
    model: EVModel
    blocks: tuple[EVBlock, ...]

    @property
    def total_kwh(self) -> Decimal:
        return sum((block.energy_kwh for block in self.blocks), Decimal(0))

    def power_at(self, stamp: datetime) -> Decimal:
        charging = any(block.start_at <= stamp < block.end_at for block in self.blocks)
        return self.model.power_kw if charging else Decimal(0)


def find_regions(readings: Iterable[tuple[datetime, Decimal | None]]) -> list[tuple[datetime, datetime]]:
    """Find long above-threshold runs in ordered readings; nulls and gaps break runs.

    Each reading covers the following sampling interval. Returned ends are
    exclusive UTC instants.
    """
    regions = []
    run_start = previous = None

    def finish(end):
        if run_start is not None and end - run_start >= MINIMUM_EV_DURATION:
            regions.append((run_start, end))

    for stamp, power in readings:
        if stamp.utcoffset() is None:
            raise ValueError("Region timestamps must be timezone-aware.")
        stamp = stamp.astimezone(timezone.utc)
        if previous is not None and stamp <= previous:
            raise ValueError("Region readings must be ordered and unique.")
        if previous is not None and stamp != previous + SAMPLE_INTERVAL:
            finish(previous + SAMPLE_INTERVAL)
            run_start = None
        if power is not None and power > DETECTION_THRESHOLD_KW:
            if run_start is None:
                run_start = stamp
        else:
            finish(stamp)
            run_start = None
        previous = stamp
    if previous is not None:
        finish(previous + SAMPLE_INTERVAL)
    return regions


def daily_charging(days: list[EnergyBalanceDay], selected: date, model: EVModel = REFERENCE_MODEL) -> DailyCharging:
    """Detect with context from both adjacent days, then count only the energy inside the selected day."""
    start, end = day_bounds(selected)
    readings = complete_readings(days, start - MINIMUM_EV_DURATION, end + MINIMUM_EV_DURATION)
    blocks = []
    for begin, finish in find_regions(readings):
        begin, finish = max(begin, start), min(finish, end)
        if begin < finish:
            energy = model.power_kw * Decimal(int((finish - begin).total_seconds())) / Decimal(3600)
            blocks.append(EVBlock(begin, finish, model.power_kw, energy))
    return DailyCharging(model, tuple(blocks))
