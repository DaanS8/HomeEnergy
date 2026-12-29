"""Prepare a persisted price day and an in-memory report, independently of HTTP."""

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from ..charts import render_png
from ..home import ZONE
from ..prices.analysis import (DEFAULT_HYSTERESIS, DEFAULT_THRESHOLD, PriceRange, analyse_prices,
                               validate_price_thresholds)
from ..prices.ingestion import DayAheadPriceIngestionService, validate_price_range
from .day_charts import create_price_chart


class ReportRequestError(ValueError):
    """Invalid caller input; distinct from errors processing stored/provider data."""


@dataclass(frozen=True)
class PriceReport:
    day: date
    market: str
    timezone: str
    threshold: Decimal
    hysteresis: Decimal
    fetched_at: datetime
    high_price_ranges: tuple[PriceRange, ...]
    warning: str | None
    png: bytes


def _time_label(instant: datetime, day: date) -> str:
    local = instant.astimezone(ZONE)
    label = local.strftime("%H:%M")
    if local.replace(fold=0).utcoffset() != local.replace(fold=1).utcoffset():
        label += local.strftime(" (%z)")
    if local.date() != day:
        label = f"{local.date()} {label}"
    return label


def warning_summary(ranges: tuple[PriceRange, ...], day: date) -> str | None:
    labels = [f"van {_time_label(r.start_at, day)} tot {_time_label(r.end_at, day)}"
              for r in ranges]
    if not labels:
        return None
    if len(labels) == 1:
        return labels[0]
    return ", ".join(labels[:-1]) + " en " + labels[-1]


class DayAheadReportService:
    def __init__(self, repository=None, *, ingestion_service: DayAheadPriceIngestionService | None = None, now=None):
        self.ingestion = (ingestion_service if ingestion_service is not None
                          else DayAheadPriceIngestionService(repository, now=now))
        self.repository = self.ingestion.repository
        self.now = now if now is not None else self.ingestion.now

    def __call__(self, selected_date: date, threshold: Decimal = DEFAULT_THRESHOLD, *,
                 hysteresis: Decimal = DEFAULT_HYSTERESIS) -> PriceReport:
        try:
            validate_price_range(selected_date, now=self.now())
            threshold, hysteresis = validate_price_thresholds(threshold, hysteresis)
        except ValueError as exc:
            raise ReportRequestError(str(exc)) from None

        self.ingestion.fill(selected_date)
        day = self.repository.load_day(selected_date)
        if day is None:
            raise RuntimeError("A completed price fill did not produce a stored day.")
        analysis = analyse_prices(day, threshold=threshold, hysteresis=hysteresis)
        png = render_png(lambda: create_price_chart(day, threshold=threshold, hysteresis=hysteresis, analysis=analysis))
        return PriceReport(day.day, day.market, day.timezone, threshold, hysteresis, day.fetched_at,
                           analysis.high_price_ranges,
                           warning_summary(analysis.high_price_ranges, day.day), png)
