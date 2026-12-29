"""Prepare one day of consumption, with EV charging when the home has it, and its PNG."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Callable

from ..charts import render_png
from ..ev.detection import DailyCharging, daily_charging
from ..ev.power import load_ev_model
from ..home import HAS_EV, ZONE
from ..usage.consumption import daily_usage
from ..usage.energy_balance import EnergyBalanceValidationError
from ..usage.ingestion import UsageIngestionService
from ..usage.models import DailyUsage
from .day_charts import create_usage_chart


class DailyUsageRequestError(ValueError):
    """The selected day or its following context day has not finished."""


@dataclass(frozen=True)
class DailyUsageReport:
    usage: DailyUsage
    ev: DailyCharging | None
    png: bytes


def validate_daily_date(selected: date, now: datetime) -> None:
    if now.utcoffset() is None:
        raise ValueError("now must be timezone-aware.")
    if (not isinstance(selected, date) or isinstance(selected, datetime)
            or selected <= date.min or selected > now.astimezone(ZONE).date() - timedelta(days=2)):
        raise DailyUsageRequestError("Select a Brussels date at least two days ago.")


class DailyUsageReportService:
    def __init__(self, repository=None, *, ingestion_service: UsageIngestionService | None = None,
                 now: Callable[[], datetime] | None = None, has_ev: bool = HAS_EV):
        self.ingestion = ingestion_service if ingestion_service is not None else UsageIngestionService(repository, now=now)
        self.repository = self.ingestion.repository
        self.now = now if now is not None else self.ingestion.now
        self.has_ev = has_ev

    def __call__(self, selected: date | None = None) -> DailyUsageReport:
        now = self.now()
        if selected is None:
            selected = now.astimezone(ZONE).date() - timedelta(days=2)
        validate_daily_date(selected, now)
        context = timedelta(days=1 if self.has_ev else 0)
        first, last = selected - context, selected + context
        self.ingestion.fill(first, last)
        # Always use committed snapshots, including when a concurrent insert wins.
        days = self.repository.load_range(first, last)
        stored = next((day for day in days if day.day == selected), None)
        if stored is None:
            raise EnergyBalanceValidationError("The requested consumption day is missing.")
        usage = daily_usage(stored)
        ev = daily_charging(days, selected, load_ev_model(self.repository, selected)) if self.has_ev else None
        return DailyUsageReport(usage, ev, render_png(lambda: create_usage_chart(usage, ev)))
