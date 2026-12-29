"""Load the days a bill needs: stored snapshots first, then missing days in memory."""

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from itertools import groupby
from pathlib import Path
from typing import Generic, Literal, TypeVar

from ..home import ZONE
from ..prices.entsoe import (
    DayAheadPriceClient, InvalidPriceDataError, PriceAPIError, PriceConfigurationError, PricesUnavailableError,
)
from ..prices.models import DayAheadPriceDay
from ..prices.repository import DayAheadPriceRepository
from ..usage.fusionsolar import FusionSolarClient, FusionSolarError
from ..usage.ingestion import fetch_day
from ..usage.models import EnergyBalanceDay
from ..usage.repository import EnergyBalanceRepository
from .bill import CostReport, billing_dates, calculate_costs
from .grid import estimated_grid, require_nonnegative
from .meter import read_fluvius_csv


Snapshot = TypeVar("Snapshot", EnergyBalanceDay, DayAheadPriceDay)


@dataclass(frozen=True)
class SourceDay:
    day: date
    origin: Literal["stored", "fetched", "missing"]


@dataclass(frozen=True)
class SourceDays(Generic[Snapshot]):
    days: dict[date, Snapshot]
    errors: dict[date, str]
    coverage: tuple[SourceDay, ...]


def _load(repository, dates: list[date], fetch, fetch_before: date | None) -> SourceDays:
    days = {snapshot.day: snapshot for snapshot in repository.load_range(dates[0], dates[-1])}
    stored = set(days)
    missing = [day for day in dates if day not in days]
    errors = {}
    if fetch_before is not None and missing:
        fetchable = [day for day in missing if day < fetch_before]
        errors = {day: "This day has yet to finish." for day in missing if day not in fetchable}
        if fetchable:
            errors |= fetch(fetchable, days)
    return SourceDays(days, errors, tuple(
        SourceDay(day, "stored" if day in stored else "fetched" if day in days else "missing") for day in dates))


def load_usage(repository, dates: list[date], *, fetch_before: date | None = None) -> SourceDays[EnergyBalanceDay]:
    """Fetch missing days before `fetch_before`; None only reads storage."""
    return _load(repository, dates, _fetch_usage, fetch_before)


def load_prices(repository, dates: list[date], *, fetch_before: date | None = None) -> SourceDays[DayAheadPriceDay]:
    """Fetch missing days before `fetch_before`; None only reads storage."""
    return _load(repository, dates, _fetch_prices, fetch_before)


def _fetch_usage(dates: list[date], usage: dict[date, EnergyBalanceDay]) -> dict[date, str]:
    errors = {}
    try:
        with FusionSolarClient.from_config() as client:
            for day in dates:
                try:
                    usage[day] = fetch_day(client, day)
                except (FusionSolarError, ValueError, OSError) as error:
                    errors[day] = str(error)
    except (FusionSolarError, ValueError, OSError) as error:
        errors.update((day, str(error)) for day in dates if day not in usage)
    return errors


def _fetch_prices(dates: list[date], prices: dict[date, DayAheadPriceDay]) -> dict[date, str]:
    errors = {}
    try:
        with DayAheadPriceClient.from_config() as client:
            groups = groupby(enumerate(dates), key=lambda item: item[1].toordinal() - item[0])
            for _, group in groups:
                batch = [day for _, day in group]
                try:
                    for price in client.get_range(batch[0], batch[-1]):
                        prices.setdefault(price.day, price)
                except (InvalidPriceDataError, PricesUnavailableError) as error:
                    if len(batch) == 1:
                        errors[batch[0]] = str(error)
                        continue
                    # One incomplete day fails the whole range, so recover the others one by one.
                    for day in batch:
                        try:
                            prices[day] = client.get_day(day)
                        except PriceAPIError as day_error:
                            errors[day] = str(day_error)
                except PriceAPIError as error:
                    errors.update((day, str(error)) for day in batch)
    except (PriceAPIError, PriceConfigurationError) as error:
        errors.update((day, str(error)) for day in dates if day not in prices)
    return errors


def retrieve_costs(start: date, end: date, *, meter_csv: Path | None = None,
                   billing_peak_kw: Decimal | None = None) -> CostReport:
    dates = billing_dates(start, end)
    today = datetime.now(ZONE).date()
    if end >= today:
        raise ValueError("Cost calculation requires completed Brussels delivery days.")
    if billing_peak_kw is not None:
        require_nonnegative(billing_peak_kw, "Billing peak")
    if meter_csv is None:
        source = "FusionSolar estimate"
        usage = load_usage(EnergyBalanceRepository(), dates, fetch_before=today)
        _require_complete("usage", usage)
        grid = [quarter for day in dates for quarter in estimated_grid(usage.days[day])]
    else:
        source = "Meter CSV"
        grid = read_fluvius_csv(meter_csv, start, end)
    prices = load_prices(DayAheadPriceRepository(), dates, fetch_before=today)
    _require_complete("market prices", prices)
    return calculate_costs(start, end, grid, prices.days.values(), meter_source=source, billing_peak_kw=billing_peak_kw)


def _require_complete(label: str, source: SourceDays) -> None:
    missing = [day.day for day in source.coverage if day.origin == "missing"]
    if missing:
        raise ValueError(f"Missing {label} for {', '.join(map(str, missing))}. {source.errors.get(missing[0], '')}".strip())
