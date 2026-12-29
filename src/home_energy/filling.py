"""Shared inclusive-range filling with immutable skips and per-day progress."""

from dataclasses import dataclass
from datetime import date
from typing import Callable

from .days import date_range


@dataclass(frozen=True)
class FillResult:
    day: date
    inserted: bool


class FillError(RuntimeError):
    def __init__(self, day: date, cause: Exception):
        self.day = day
        self.cause = cause
        super().__init__(f"Fill failed for {day.isoformat()} ({type(cause).__name__}).")


def fill_missing_days(start: date, end: date, *, has_day: Callable[[date], bool],
                      fetch_and_save: Callable[[date], bool],
                      on_result: Callable[[FillResult], None] | None = None) -> list[FillResult]:
    results = []
    for day in date_range(start, end):
        try:
            result = FillResult(day, False if has_day(day) else fetch_and_save(day))
        except Exception as exc:
            raise FillError(day, exc) from exc
        results.append(result)
        if on_result is not None:
            on_result(result)
    return results
