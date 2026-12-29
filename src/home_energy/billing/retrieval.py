"""Read-only repository and provider access for billing."""

from contextlib import ExitStack
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from itertools import groupby
from pathlib import Path
from typing import Literal

from ..prices.entsoe import (
    DayAheadPriceClient, InvalidPriceDataError, PriceAPIError, PriceConfigurationError, PricesUnavailableError,
)
from ..prices.models import DayAheadPriceDay
from ..prices.repository import DayAheadPriceRepository
from ..usage.calibration import load_ev_model
from ..usage.energy_balance import parse_energy_balance
from ..usage.fusionsolar import FusionSolarClient, FusionSolarError
from ..usage.models import EnergyBalanceDay
from ..usage.repository import EnergyBalanceRepository
from .calculation import ZONE, CostReport, _billing_dates, _require_nonnegative, calculate_costs
from .grid import estimated_grid
from .inputs import read_grid_csv
from .monthly_ev import (CoverageIssue, IncompleteMonthError, MonthlyEVReport, MonthlyEVRequestError,
                         calculate_monthly_ev_cost, month_dates)


def _fetch_usage_day(client: FusionSolarClient, day: date) -> EnergyBalanceDay:
    return parse_energy_balance(
        client.get_energy_balance(day), plant_id=client.plant_id, day=day,
        timezone_name=client.timezone, units=client.config.get('units'),
    )


def retrieve_costs(start: date, end: date, *, meter_csv: Path | None = None,
                   billing_peak_kw: Decimal | None = None) -> CostReport:
    """Read stored days first and fetch missing source data in memory."""
    dates = _billing_dates(start, end)
    if end >= datetime.now(ZONE).date():
        raise ValueError('Cost calculation requires completed Brussels delivery days.')
    if billing_peak_kw is not None:
        _require_nonnegative(billing_peak_kw, 'Billing peak')
    with ExitStack() as stack:
        if meter_csv is None:
            source = 'FusionSolar estimate'
            days = {day.day: day for day in EnergyBalanceRepository().load_range(start, end)}
            missing = [day for day in dates if day not in days]
            if missing:
                client = stack.enter_context(FusionSolarClient.from_config())
                for day in missing:
                    days[day] = _fetch_usage_day(client, day)
            grid = [quarter for day in dates for quarter in estimated_grid(days[day])]
        else:
            source = 'Meter CSV'
            grid = read_grid_csv(meter_csv, start, end)

        prices = {day.day: day for day in DayAheadPriceRepository().load_range(start, end)}
        missing = [day for day in dates if day not in prices]
        if missing:
            client = stack.enter_context(DayAheadPriceClient.from_config())
            for day in client.get_range(missing[0], missing[-1]):
                prices.setdefault(day.day, day)
    return calculate_costs(start, end, grid, prices.values(), meter_source=source, billing_peak_kw=billing_peak_kw)


@dataclass(frozen=True)
class SourceDay:
    day: date
    origin: Literal["stored", "fetched", "missing"]


@dataclass(frozen=True)
class MonthlyEVRun:
    month: date
    usage: tuple[SourceDay, ...]
    prices: tuple[SourceDay, ...]
    issues: tuple[CoverageIssue, ...]
    report: MonthlyEVReport | None


def _fetch_usage(
    dates: list[date], usage: dict[date, EnergyBalanceDay],
) -> dict[date, str]:
    errors = {}
    if not dates:
        return errors
    try:
        with FusionSolarClient.from_config() as client:
            for day in dates:
                try:
                    usage[day] = _fetch_usage_day(client, day)
                except (FusionSolarError, ValueError, OSError) as error:
                    errors[day] = str(error)
    except (FusionSolarError, ValueError, OSError) as error:
        errors.update((day, str(error)) for day in dates if day not in usage)
    return errors


def _fetch_prices(
    dates: list[date], prices: dict[date, DayAheadPriceDay],
) -> dict[date, str]:
    errors = {}
    if not dates:
        return errors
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
                    # The range adapter validates all days together. Recover
                    # available days individually when one response is incomplete.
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


def _coverage(dates: list[date], stored: set[date], available: set[date]) -> tuple[SourceDay, ...]:
    return tuple(SourceDay(day, "stored" if day in stored else "fetched" if day in available else "missing")
                 for day in dates)


def retrieve_monthly_ev_cost(
    month: date, *, stored_only: bool = False, billing_peak_kw: Decimal | None = None,
    now: datetime | None = None,
) -> MonthlyEVRun:
    """Read both repositories before fetching missing completed days in memory."""
    dates = month_dates(month)
    now = now if now is not None else datetime.now(ZONE)
    if now.utcoffset() is None:
        raise ValueError("now must be timezone-aware.")
    today = now.astimezone(ZONE).date()
    if dates[-1] >= today:
        raise MonthlyEVRequestError("EV cost requires a completed Brussels calendar month.")
    if billing_peak_kw is not None:
        _require_nonnegative(billing_peak_kw, "Billing peak")
    usage_dates = [dates[0] - timedelta(days=1), *dates, dates[-1] + timedelta(days=1)]
    repository = EnergyBalanceRepository()
    model = load_ev_model(repository, month)
    usage = {snapshot.day: snapshot for snapshot in repository.load_range(usage_dates[0], usage_dates[-1])}
    prices = {snapshot.day: snapshot for snapshot in DayAheadPriceRepository().load_range(dates[0], dates[-1])}
    stored_usage, stored_prices = set(usage), set(prices)
    usage_errors, price_errors = {}, {}
    if not stored_only:
        usage_errors = _fetch_usage([day for day in usage_dates if day not in usage and day < today], usage)
        price_errors = _fetch_prices([day for day in dates if day not in prices], prices)
        if today == usage_dates[-1] and today not in usage:
            usage_errors[today] = "The following Brussels context day has yet to finish."

    issues = ()
    try:
        report = calculate_monthly_ev_cost(month, usage, prices, model=model, billing_peak_kw=billing_peak_kw)
    except IncompleteMonthError as error:
        report = None
        issues = tuple(
            CoverageIssue(issue.source, issue.day,
                          (price_errors if issue.source == "Market prices" else usage_errors).get(issue.day, issue.reason))
            for issue in error.issues
        )
    return MonthlyEVRun(month, _coverage(usage_dates, stored_usage, set(usage)),
                        _coverage(dates, stored_prices, set(prices)), issues, report)
