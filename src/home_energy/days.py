"""Local calendar days as UTC instants; a day has 23, 24 or 25 hours."""

from calendar import monthrange
from datetime import date, datetime, time, timedelta, timezone

from .home import ZONE


def validate_range(start: date, end: date | None = None) -> date:
    end = start if end is None else end
    if any(not isinstance(day, date) or isinstance(day, datetime) for day in (start, end)):
        raise ValueError("Dates must be datetime.date values.")
    if start > end:
        raise ValueError("Range start must not be after its end.")
    return end


def date_range(start: date, end: date) -> list[date]:
    validate_range(start, end)
    return [start + timedelta(days=offset) for offset in range((end - start).days + 1)]


def month_end(day: date) -> date:
    return day.replace(day=monthrange(day.year, day.month)[1])


def midnight(day: date) -> datetime:
    return datetime.combine(day, time.min, ZONE).astimezone(timezone.utc)


def day_bounds(day: date) -> tuple[datetime, datetime]:
    validate_range(day)
    return midnight(day), midnight(day + timedelta(days=1))
