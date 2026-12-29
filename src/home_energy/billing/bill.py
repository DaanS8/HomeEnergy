"""Price grid quarters into bill lines, using the tariff that applies on each day."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Callable, Iterable, Mapping

from ..days import date_range, day_bounds, month_end, validate_range
from ..home import ZONE
from ..prices.models import DayAheadPriceDay
from .grid import QUARTER, GridQuarter, require_nonnegative
from .tariff import Tariff, tariff_on


D = Decimal
MINIMUM_MONTH_PEAK_KW = D("2.5")


@dataclass(frozen=True)
class CostLine:
    name: str
    amount_eur: Decimal
    vat_rate: Decimal


@dataclass(frozen=True)
class CostReport:
    start: date
    end: date
    meter_source: str
    import_kwh: Decimal
    export_kwh: Decimal
    highest_quarter_kw: Decimal
    billing_peak_kw: Decimal | None
    lines: tuple[CostLine, ...]

    @property
    def vat_eur(self) -> Decimal:
        return vat(self.lines)

    @property
    def included_cost_eur(self) -> Decimal:
        return sum((line.amount_eur for line in self.lines), D(0)) + self.vat_eur

    @property
    def total_eur(self) -> Decimal | None:
        """The full bill, or None while the capacity charge is unknown."""
        return None if self.billing_peak_kw is None else self.included_cost_eur


def money(amount: Decimal) -> Decimal:
    return amount.quantize(D("0.01"), rounding=ROUND_HALF_UP)


def vat(lines: Iterable[CostLine]) -> Decimal:
    bases = defaultdict(Decimal)
    for line in lines:
        bases[line.vat_rate] += line.amount_eur
    return sum((money(rate * base) for rate, base in bases.items()), D(0))


def billing_dates(start: date, end: date) -> list[date]:
    """The days of a billing period; every one needs a tariff."""
    dates = date_range(start, end)
    tariff_on(start), tariff_on(end)
    return dates


def bill_lines(daily_import: Mapping[date, Decimal], *, import_charge: Decimal, export_credit: Decimal,
               billing_peak_kw: Decimal | None = None) -> list[CostLine]:
    """Round each line once, over the whole period; `daily_import` holds every billed day."""
    energy, days = defaultdict(Decimal), Counter()
    for day, kwh in daily_import.items():
        tariff = tariff_on(day)
        energy[tariff] += kwh
        days[tariff] += 1
    vat_rates = {tariff.vat_rate for tariff in days}
    if len(vat_rates) != 1:
        raise ValueError("A bill needs a single import VAT rate.")
    vat_rate, = vat_rates

    def per_kwh(rate: Callable[[Tariff], Decimal]) -> Decimal:
        return sum((kwh * rate(tariff) for tariff, kwh in energy.items()), D(0))

    def per_day(rate: Callable[[Tariff], Decimal]) -> Decimal:
        return sum((rate(tariff) * count for tariff, count in days.items()), D(0))

    def line(name: str, amount: Decimal) -> CostLine:
        return CostLine(name, money(amount), vat_rate)

    gsc = per_kwh(lambda t: t.gsc_eur_per_kwh)
    wkk = per_kwh(lambda t: t.wkk_eur_per_kwh)
    subscription = per_day(lambda t: t.annual_subscription_eur) / 365
    discount = min(per_day(lambda t: t.annual_discount_eur) / 365,
                   max(D(0), import_charge + gsc + wkk + subscription))
    distribution = per_kwh(lambda t: t.distribution_eur_per_kwh)
    lines = [
        line("Dynamic import", import_charge),
        CostLine("Dynamic injection", -money(export_credit), D(0)),
        line("Green certificates (GSC)", gsc),
        line("Cogeneration (WKK)", wkk),
        line("Subscription", subscription),
        line("Welcome discount", -discount),
        line("Distribution", distribution),
        line("Data management", per_day(lambda t: t.annual_data_management_eur) / 365),
    ]
    if billing_peak_kw is not None:
        require_nonnegative(billing_peak_kw, "Billing peak")
        per_kw = per_day(lambda t: t.capacity_eur_per_kw_day)
        capacity = max(MINIMUM_MONTH_PEAK_KW, billing_peak_kw) * per_kw
        capped = max(MINIMUM_MONTH_PEAK_KW * per_kw,
                     min(distribution + capacity, per_kwh(lambda t: t.grid_cap_eur_per_kwh)))
        lines.append(line("Capacity", capacity))
        if capped < distribution + capacity:
            adjustment = money(capped) - money(distribution) - money(capacity)
            if adjustment:
                lines.append(line("Grid tariff cap adjustment", adjustment))
    lines.append(line("Special excise", per_kwh(lambda t: t.excise_eur_per_kwh)))
    if any(tariff.energy_contribution_eur_per_kwh for tariff in days):
        lines.append(line("Energy contribution", per_kwh(lambda t: t.energy_contribution_eur_per_kwh)))
    return lines


def billing_peak_from_monthly_peaks(start: date, end: date, monthly_peaks_kw: Mapping[date, Decimal]) -> Decimal:
    """Use a complete month-peak history for the same household and connection."""
    validate_range(start, end)
    month = start.replace(day=1)
    weighted_kw = D(0)
    while month <= end:
        peaks = []
        previous = month
        for _ in range(12):
            if previous not in monthly_peaks_kw:
                raise ValueError(f"Missing peak history for {previous:%Y-%m}.")
            value = monthly_peaks_kw[previous]
            require_nonnegative(value, "Monthly grid import peak")
            peaks.append(max(MINIMUM_MONTH_PEAK_KW, value))
            previous = (previous - timedelta(days=1)).replace(day=1)
        rolling_kw = (sum(peaks) / 12).quantize(D("0.001"), rounding=ROUND_HALF_UP)
        covered_days = (min(end, month_end(month)) - max(start, month)).days + 1
        weighted_kw += rolling_kw * covered_days
        month = month_end(month) + timedelta(days=1)
    return (weighted_kw / ((end - start).days + 1)).quantize(D("0.001"), rounding=ROUND_HALF_UP)


def calculate_costs(start: date, end: date, grid: Iterable[GridQuarter], prices: Iterable[DayAheadPriceDay],
                    *, meter_source: str, billing_peak_kw: Decimal | None = None) -> CostReport:
    dates = billing_dates(start, end)
    first, stop = day_bounds(start)[0], day_bounds(end)[1]
    readings = {}
    for reading in grid:
        stamp = reading.start_at
        if stamp.utcoffset() is None:
            raise ValueError("Grid quarter timestamps need a UTC offset.")
        stamp = stamp.astimezone(timezone.utc)
        if stamp < first or stamp >= stop:
            continue
        if stamp in readings or (stamp - first) % QUARTER:
            raise ValueError(f"Grid quarter is duplicated or misaligned at {stamp.isoformat()}.")
        require_nonnegative(reading.import_kwh, "Grid import kWh")
        require_nonnegative(reading.export_kwh, "Grid export kWh")
        readings[stamp] = reading
    prices_by_day = {price.day: price for price in prices}
    daily_import = {}
    import_charge = export_credit = export_kwh = peak_kw = D(0)
    for day in dates:
        if day not in prices_by_day:
            raise ValueError(f"Missing market prices for {day}.")
        price_day = prices_by_day[day]
        price_day.validate()
        tariff = tariff_on(day)
        daily_import[day] = D(0)
        for price in price_day.intervals:
            if price.start_at not in readings:
                raise ValueError(f"Missing grid quarter at {price.start_at.astimezone(ZONE).isoformat()}.")
            reading = readings[price.start_at]
            daily_import[day] += reading.import_kwh
            export_kwh += reading.export_kwh
            import_charge += reading.import_kwh * tariff.import_rate(price.price_eur_per_mwh)
            export_credit += reading.export_kwh * tariff.export_rate(price.price_eur_per_mwh)
            peak_kw = max(peak_kw, reading.import_kwh * 4)
    lines = bill_lines(daily_import, import_charge=import_charge, export_credit=export_credit,
                       billing_peak_kw=billing_peak_kw)
    return CostReport(start, end, meter_source, sum(daily_import.values(), D(0)), export_kwh, peak_kw,
                      billing_peak_kw, tuple(lines))
