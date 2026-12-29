"""Pure EnergyVision tariff and bill calculation."""

from calendar import monthrange
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Iterable, Mapping
from zoneinfo import ZoneInfo

from ..filling import validate_range
from ..prices.models import TIMEZONE, DayAheadPriceDay, day_bounds


D = Decimal
ZONE = ZoneInfo(TIMEZONE)
QUARTER = timedelta(minutes=15)
CONTRACT_START = date(2026, 7, 31)
LAST_TARIFF_DAY = date(2026, 12, 31)
AUGUST_EXCISE_CHANGE = date(2026, 8, 1)
NOVEMBER_EXCISE_CHANGE = date(2026, 11, 1)
WELCOME_DISCOUNT_END = date(2027, 7, 30)
MINIMUM_MONTH_PEAK_KW = D('2.5')


@dataclass(frozen=True)
class EnergyVisionTariff:
    start: date = CONTRACT_START
    end: date = LAST_TARIFF_DAY
    import_multiplier: Decimal = D('1.05')
    import_markup_eur_per_mwh: Decimal = D('15')
    injection_deduction_eur_per_mwh: Decimal = D('15')
    gsc_eur_per_kwh: Decimal = D('0.0107400')
    wkk_eur_per_kwh: Decimal = D('0.0039243')
    annual_subscription_eur: Decimal = D('47.17')
    annual_discount_eur: Decimal = D('169.81')
    distribution_eur_per_kwh: Decimal = D('0.0553885')
    annual_data_management_eur: Decimal = D('17.85')
    capacity_eur_per_kw_month: Decimal = D('4.6769053')
    capacity_eur_per_kw_day: Decimal = D('0.15376')
    grid_cap_eur_per_kwh: Decimal = D('0.3276168')
    july_excise_eur_per_kwh: Decimal = D('0.04748')
    autumn_excise_eur_per_kwh: Decimal = D('0.04600')
    winter_excise_eur_per_kwh: Decimal = D('0.04220')
    july_energy_contribution_eur_per_kwh: Decimal = D('0.0019261')
    import_vat_rate: Decimal = D('0.06')


HOUSEHOLD_TARIFF = EnergyVisionTariff()
# Sources: docs/ev-cost.md. Certificate costs carry over from the December 2026 card.
HOUSEHOLD_TARIFF_2027 = replace(
    HOUSEHOLD_TARIFF, start=date(2027, 1, 1), end=date(2027, 12, 31),
    distribution_eur_per_kwh=D('0.0585259'), annual_data_management_eur=D('18.48'),
    capacity_eur_per_kw_month=D('4.9049601'), capacity_eur_per_kw_day=D('0.16126'),
    grid_cap_eur_per_kwh=D('0.3395000'), winter_excise_eur_per_kwh=D('0.03920'),
)
TARIFFS = (HOUSEHOLD_TARIFF, HOUSEHOLD_TARIFF_2027)


def tariff_for(start: date, end: date) -> EnergyVisionTariff:
    for tariff in TARIFFS:
        if tariff.start <= start and end <= tariff.end:
            return tariff
    raise ValueError('Tariffs are configured for ' + ' and '.join(f'{t.start} through {t.end}' for t in TARIFFS)
                     + '. A period cannot cross them.')


@dataclass(frozen=True)
class GridQuarter:
    start_at: datetime
    import_kwh: Decimal
    export_kwh: Decimal


@dataclass(frozen=True)
class CostLine:
    name: str
    amount_eur: Decimal
    vat_rate: Decimal = D('0.06')


@dataclass(frozen=True)
class CostReport:
    start: date
    end: date
    meter_source: str
    import_kwh: Decimal
    export_kwh: Decimal
    highest_quarter_kw: Decimal | None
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
        if self.highest_quarter_kw is None or self.billing_peak_kw is None:
            return None
        return self.included_cost_eur


def money(amount: Decimal) -> Decimal:
    return amount.quantize(D('0.01'), rounding=ROUND_HALF_UP)


def vat(lines: Iterable[CostLine]) -> Decimal:
    bases = defaultdict(Decimal)
    for line in lines:
        bases[line.vat_rate] += line.amount_eur
    return sum((money(rate * base) for rate, base in bases.items()), D(0))


def import_rate(price_eur_per_mwh: Decimal, tariff: EnergyVisionTariff = HOUSEHOLD_TARIFF) -> Decimal:
    return (tariff.import_multiplier * price_eur_per_mwh + tariff.import_markup_eur_per_mwh) / 1000


def export_rate(price_eur_per_mwh: Decimal, tariff: EnergyVisionTariff = HOUSEHOLD_TARIFF) -> Decimal:
    return (price_eur_per_mwh - tariff.injection_deduction_eur_per_mwh) / 1000


def supplier_charges(import_kwh: Decimal, days: int, import_charge: Decimal | None = None,
                     *, discount_days: int | None = None,
                     tariff: EnergyVisionTariff = HOUSEHOLD_TARIFF) -> list[CostLine]:
    gsc = import_kwh * tariff.gsc_eur_per_kwh
    wkk = import_kwh * tariff.wkk_eur_per_kwh
    subscription = tariff.annual_subscription_eur * days / 365
    rate = tariff.import_vat_rate
    lines = [CostLine('Green certificates (GSC)', money(gsc), rate), CostLine('Cogeneration (WKK)', money(wkk), rate),
             CostLine('Subscription', money(subscription), rate)]
    if import_charge is not None:
        eligible = max(D(0), import_charge + gsc + wkk + subscription)
        discount = min(tariff.annual_discount_eur * (days if discount_days is None else discount_days) / 365, eligible)
        lines.append(CostLine('Welcome discount', -money(discount), rate))
    return lines


def grid_charges(import_kwh: Decimal, days: int, billing_peak_kw: Decimal | None,
                 *, full_month: bool, tariff: EnergyVisionTariff = HOUSEHOLD_TARIFF) -> list[CostLine]:
    distribution = import_kwh * tariff.distribution_eur_per_kwh
    rate = tariff.import_vat_rate
    lines = [CostLine('Distribution', money(distribution), rate),
             CostLine('Data management', money(tariff.annual_data_management_eur * days / 365), rate)]
    if billing_peak_kw is not None:
        _require_nonnegative(billing_peak_kw, 'Billing peak')
        capacity_rate = tariff.capacity_eur_per_kw_month if full_month else tariff.capacity_eur_per_kw_day * days
        minimum = MINIMUM_MONTH_PEAK_KW * capacity_rate
        capacity = max(MINIMUM_MONTH_PEAK_KW, billing_peak_kw) * capacity_rate
        capped = max(minimum, min(distribution + capacity, import_kwh * tariff.grid_cap_eur_per_kwh))
        lines.append(CostLine('Capacity', money(capacity), rate))
        if capped < distribution + capacity:
            adjustment = money(capped) - money(distribution) - money(capacity)
            if adjustment:
                lines.append(CostLine('Grid tariff cap adjustment', adjustment, rate))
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
                raise ValueError(f'Missing peak history for {previous:%Y-%m}.')
            value = monthly_peaks_kw[previous]
            _require_nonnegative(value, 'Monthly grid import peak')
            peaks.append(max(MINIMUM_MONTH_PEAK_KW, value))
            previous = (previous - timedelta(days=1)).replace(day=1)
        rolling_kw = (sum(peaks) / 12).quantize(D('0.001'), rounding=ROUND_HALF_UP)
        month_end = month.replace(day=monthrange(month.year, month.month)[1])
        covered_days = (min(end, month_end) - max(start, month)).days + 1
        weighted_kw += rolling_kw * covered_days
        month = month_end + timedelta(days=1)
    return (weighted_kw / ((end - start).days + 1)).quantize(D('0.001'), rounding=ROUND_HALF_UP)


def tax_charges(daily_import: dict[date, Decimal], *, tariff: EnergyVisionTariff = HOUSEHOLD_TARIFF) -> list[CostLine]:
    july = sum((kwh for day, kwh in daily_import.items() if day < AUGUST_EXCISE_CHANGE), D(0))
    excise = sum((kwh * _excise_rate(day, tariff) for day, kwh in daily_import.items()), D(0))
    lines = [CostLine('Special excise', money(excise), tariff.import_vat_rate)]
    if daily_import and min(daily_import) < AUGUST_EXCISE_CHANGE:
        lines.append(CostLine('Energy contribution', money(july * tariff.july_energy_contribution_eur_per_kwh),
                              tariff.import_vat_rate))
    return lines


def _excise_rate(day: date, tariff: EnergyVisionTariff) -> Decimal:
    if day < AUGUST_EXCISE_CHANGE:
        return tariff.july_excise_eur_per_kwh
    if day < NOVEMBER_EXCISE_CHANGE:
        return tariff.autumn_excise_eur_per_kwh
    return tariff.winter_excise_eur_per_kwh


def import_linked_rate(day: date, tariff: EnergyVisionTariff) -> Decimal:
    """Unrounded per-kWh import charges before VAT, in addition to dynamic import."""
    contribution = tariff.july_energy_contribution_eur_per_kwh if day < AUGUST_EXCISE_CHANGE else D(0)
    return (tariff.gsc_eur_per_kwh + tariff.wkk_eur_per_kwh + tariff.distribution_eur_per_kwh
            + _excise_rate(day, tariff) + contribution)


def estimated_import_price(price_eur_per_mwh: Decimal, day: date) -> Decimal:
    """Household EUR/kWh including VAT, without capacity, fixed costs or the welcome discount.

    Days outside the configured tariffs use the nearest one, so this is not a billing rate.
    """
    day = min(max(day, TARIFFS[0].start), TARIFFS[-1].end)
    tariff = tariff_for(day, day)
    return (import_rate(price_eur_per_mwh, tariff) + import_linked_rate(day, tariff)) * (1 + tariff.import_vat_rate)


def _require_nonnegative(value: Decimal, label: str) -> None:
    if not value.is_finite() or value < 0:
        raise ValueError(f'{label} must be a finite nonnegative value.')


def calculate_costs(start: date, end: date, grid: Iterable[GridQuarter], prices: Iterable[DayAheadPriceDay],
                    *, meter_source: str, billing_peak_kw: Decimal | None = None,
                    tariff: EnergyVisionTariff | None = None) -> CostReport:
    dates = _billing_dates(start, end, tariff)
    tariff = tariff or tariff_for(start, end)
    first, stop = day_bounds(start)[0], day_bounds(end)[1]
    readings = {}
    for reading in grid:
        stamp = reading.start_at
        if stamp.utcoffset() is None:
            raise ValueError('Grid quarter timestamps need a UTC offset.')
        stamp = stamp.astimezone(timezone.utc)
        if stamp < first or stamp >= stop:
            continue
        if stamp in readings or (stamp - first) % QUARTER:
            raise ValueError(f'Grid quarter is duplicated or misaligned at {stamp.isoformat()}.')
        _require_nonnegative(reading.import_kwh, 'Grid import kWh')
        _require_nonnegative(reading.export_kwh, 'Grid export kWh')
        readings[stamp] = reading
    prices_by_day = {price.day: price for price in prices}
    daily_import = {}
    import_charge = export_credit = export_kwh = peak_kw = D(0)
    for day in dates:
        if day not in prices_by_day:
            raise ValueError(f'Missing market prices for {day}.')
        price_day = prices_by_day[day]
        price_day.validate()
        daily_import[day] = D(0)
        for price in price_day.intervals:
            if price.start_at not in readings:
                raise ValueError(f'Missing grid quarter at {price.start_at.astimezone(ZONE).isoformat()}.')
            reading = readings[price.start_at]
            daily_import[day] += reading.import_kwh
            export_kwh += reading.export_kwh
            import_charge += reading.import_kwh * import_rate(price.price_eur_per_mwh, tariff)
            export_credit += reading.export_kwh * export_rate(price.price_eur_per_mwh, tariff)
            peak_kw = max(peak_kw, reading.import_kwh * 4)

    lines = [CostLine('Dynamic import', money(import_charge), tariff.import_vat_rate),
             CostLine('Dynamic injection', -money(export_credit), D(0))]
    return _cost_report(start, end, meter_source, daily_import, export_kwh, billing_peak_kw, lines,
                        highest_quarter_kw=peak_kw, import_charge=import_charge, tariff=tariff)


def _cost_report(start: date, end: date, source: str, daily_import: dict[date, Decimal], export_kwh: Decimal,
                 billing_peak_kw: Decimal | None, lines: list[CostLine], *,
                 highest_quarter_kw: Decimal | None = None, import_charge: Decimal | None = None,
                 tariff: EnergyVisionTariff | None = None) -> CostReport:
    tariff = tariff or tariff_for(start, end)
    import_kwh = sum(daily_import.values(), D(0))
    days = len(daily_import)
    full_month = start.day == 1 and start.replace(day=monthrange(start.year, start.month)[1]) == end
    discount_days = sum(day <= WELCOME_DISCOUNT_END for day in daily_import)
    lines.extend(supplier_charges(import_kwh, days, import_charge, discount_days=discount_days, tariff=tariff))
    lines.extend(grid_charges(import_kwh, days, billing_peak_kw, full_month=full_month, tariff=tariff))
    lines.extend(tax_charges(daily_import, tariff=tariff))
    return CostReport(start, end, source, import_kwh, export_kwh, highest_quarter_kw, billing_peak_kw, tuple(lines))


def _billing_dates(start: date, end: date, tariff: EnergyVisionTariff | None = None) -> list[date]:
    validate_range(start, end)
    tariff = tariff or tariff_for(start, end)
    if start < tariff.start or end > tariff.end:
        raise ValueError(f'Tariffs are configured for {tariff.start} through {tariff.end}.')
    return [start + timedelta(days=offset) for offset in range((end - start).days + 1)]


