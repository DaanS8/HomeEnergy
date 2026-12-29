"""Load the source days of a month and price its EV charging."""

from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import Decimal

from ..billing.grid import require_nonnegative
from ..billing.sources import SourceDay, load_prices, load_usage
from ..home import ZONE
from ..prices.repository import DayAheadPriceRepository
from ..usage.repository import EnergyBalanceRepository
from .cost import (CoverageIssue, IncompleteMonthError, MonthlyEVReport, MonthlyEVRequestError,
                   calculate_monthly_ev_cost, month_dates)
from .power import load_ev_model


@dataclass(frozen=True)
class MonthlyEVRun:
    month: date
    usage: tuple[SourceDay, ...]
    prices: tuple[SourceDay, ...]
    issues: tuple[CoverageIssue, ...]
    report: MonthlyEVReport | None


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
        require_nonnegative(billing_peak_kw, "Billing peak")
    context_dates = [dates[0] - timedelta(days=1), *dates, dates[-1] + timedelta(days=1)]
    fetch_before = None if stored_only else today
    repository = EnergyBalanceRepository()
    model = load_ev_model(repository, month)
    usage = load_usage(repository, context_dates, fetch_before=fetch_before)
    prices = load_prices(DayAheadPriceRepository(), dates, fetch_before=fetch_before)

    report, issues = None, ()
    try:
        report = calculate_monthly_ev_cost(month, usage.days, prices.days, model=model, billing_peak_kw=billing_peak_kw)
    except IncompleteMonthError as error:
        issues = tuple(
            replace(issue, reason=(prices if issue.source == "Market prices" else usage).errors.get(issue.day, issue.reason))
            for issue in error.issues
        )
    return MonthlyEVRun(month, usage.coverage, prices.coverage, issues, report)
