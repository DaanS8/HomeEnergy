"""Compare monthly household costs with and without estimated EV charging."""

from calendar import monthrange
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from itertools import groupby
from typing import Mapping

from ..prices.models import DayAheadPriceDay, day_bounds
from ..usage.constants import PLANT_ID, PLANT_TIMEZONE
from ..usage.consumption import consumption_readings
from ..usage.ev import EV_POWER_KW, MINIMUM_EV_DURATION, MODEL_VERSION, SAMPLE_INTERVAL, find_regions
from ..usage.models import EnergyBalanceDay
from .calculation import (
    QUARTER, ZONE, CostReport, EnergyVisionTariff, GridQuarter,
    _billing_dates, calculate_costs, export_rate, import_linked_rate, import_rate, money, tariff_for, vat,
)
from .ev_surplus import EVLoad, EVSampleImpact, replay_ev_surplus
from .grid import GridProfile, GridSample, calibrated_grid


ZERO = Decimal(0)
EXCLUDED_LINES = frozenset(("Capacity", "Grid tariff cap adjustment"))


@dataclass(frozen=True)
class EVModel:
    version: str = MODEL_VERSION
    power_kw: Decimal = EV_POWER_KW
    minimum_duration: timedelta = MINIMUM_EV_DURATION


@dataclass(frozen=True)
class CoverageIssue:
    source: str
    day: date
    reason: str


class MonthlyEVRequestError(ValueError):
    """The month is unfinished or outside the supported billing period."""


class IncompleteMonthError(ValueError):
    def __init__(self, issues: tuple[CoverageIssue, ...]):
        self.issues = issues
        super().__init__("; ".join(f"{issue.source} {issue.day}: {issue.reason}" for issue in issues))


@dataclass(frozen=True)
class SessionQuarter:
    start_at: datetime
    block: int
    ev_kwh: Decimal
    additional_import_kwh: Decimal
    foregone_injection_kwh: Decimal
    import_cost_eur: Decimal
    import_linked_cost_eur: Decimal
    battery_import_kwh: Decimal

    @property
    def energy_cost_eur(self) -> Decimal:
        return self.import_cost_eur

    @property
    def variable_cost_eur(self) -> Decimal:
        return self.import_cost_eur + self.import_linked_cost_eur


@dataclass(frozen=True)
class EVSession:
    block: int
    observed_start: datetime
    observed_end: datetime
    month_start: datetime
    month_end: datetime
    touches_context_start: bool
    touches_context_end: bool
    quarters: tuple[SessionQuarter, ...]

    @property
    def energy_kwh(self) -> Decimal:
        return sum((part.ev_kwh for part in self.quarters), ZERO)

    @property
    def energy_cost_eur(self) -> Decimal:
        return sum((part.energy_cost_eur for part in self.quarters), ZERO)

    @property
    def average_dynamic_eur_per_kwh(self) -> Decimal:
        return self.energy_cost_eur / self.energy_kwh

    @property
    def variable_cost_eur(self) -> Decimal:
        return sum((part.variable_cost_eur for part in self.quarters), ZERO)


@dataclass(frozen=True)
class EVQuarter:
    baseline: GridQuarter
    without_ev: GridQuarter
    spot_eur_per_mwh: Decimal
    import_eur_per_kwh: Decimal
    injection_eur_per_kwh: Decimal
    sessions: tuple[SessionQuarter, ...]
    impacts: tuple[EVSampleImpact, ...]


@dataclass(frozen=True)
class ChargeChange:
    name: str
    with_ev_eur: Decimal
    without_ev_eur: Decimal

    @property
    def change_eur(self) -> Decimal:
        return self.with_ev_eur - self.without_ev_eur


@dataclass(frozen=True)
class MonthlyEVReport:
    month: date
    model: EVModel
    household: CostReport
    without_ev: CostReport
    sessions: tuple[EVSession, ...]
    quarters: tuple[EVQuarter, ...]
    tariff: EnergyVisionTariff
    unresolved_battery_kwh: Decimal
    unresolved_source_kwh: Decimal
    following_month_import_kwh: Decimal
    following_month_injection_kwh: Decimal

    @property
    def charging_kwh(self) -> Decimal:
        return sum((session.energy_kwh for session in self.sessions), ZERO)

    @property
    def additional_import_kwh(self) -> Decimal:
        return sum((part.additional_import_kwh for session in self.sessions for part in session.quarters), ZERO)

    @property
    def foregone_injection_kwh(self) -> Decimal:
        return sum((part.foregone_injection_kwh for session in self.sessions for part in session.quarters), ZERO)

    @property
    def battery_import_kwh(self) -> Decimal:
        return sum((part.battery_import_kwh for session in self.sessions for part in session.quarters), ZERO)

    @property
    def charges(self) -> tuple[ChargeChange, ...]:
        baseline = tuple(line for line in self.household.lines if line.name not in EXCLUDED_LINES)
        other = {line.name: line.amount_eur for line in self.without_ev.lines}
        # Preserve the observed scenario's injection line in both amounts.
        # Export differences are measured in the physical scenarios only.
        other["Dynamic injection"] = next(line.amount_eur for line in baseline if line.name == "Dynamic injection")
        return (
            *(ChargeChange(line.name, line.amount_eur, other[line.name]) for line in baseline),
            ChargeChange("VAT", vat(baseline), self.without_ev.vat_eur),
        )

    @property
    def subtotal(self) -> ChargeChange:
        charges = self.charges
        return ChargeChange(
            "Included subtotal", sum((line.with_ev_eur for line in charges), ZERO),
            sum((line.without_ev_eur for line in charges), ZERO),
        )

    @property
    def injection_credit_change_eur(self) -> Decimal:
        with_ev, without_ev = (
            next(line.amount_eur for line in scenario.lines if line.name == "Dynamic injection")
            for scenario in (self.household, self.without_ev)
        )
        return with_ev - without_ev

    @property
    def session_amounts_incl_vat(self) -> tuple[Decimal, ...]:
        return tuple(money(session.variable_cost_eur * (1 + self.tariff.import_vat_rate)) for session in self.sessions)

    @property
    def discount_change_incl_vat(self) -> Decimal:
        change = next(line.change_eur for line in self.charges if line.name == "Welcome discount")
        return money(change * (1 + self.tariff.import_vat_rate))

    @property
    def session_rounding_eur(self) -> Decimal:
        return self.subtotal.change_eur - self.discount_change_incl_vat - sum(self.session_amounts_incl_vat, ZERO)

    @property
    def average_eur_per_kwh(self) -> Decimal | None:
        charging_kwh = self.charging_kwh
        return self.subtotal.change_eur / charging_kwh if charging_kwh else None


def month_dates(month: date, tariff: EnergyVisionTariff | None = None) -> list[date]:
    if month.day != 1:
        raise MonthlyEVRequestError("Pass the first day of the Brussels calendar month.")
    end = month.replace(day=monthrange(month.year, month.month)[1])
    try:
        return _billing_dates(month, end, tariff)
    except ValueError as error:
        raise MonthlyEVRequestError(str(error)) from error


def _validated_sources(
    dates: list[date], usage: Mapping[date, EnergyBalanceDay], prices: Mapping[date, DayAheadPriceDay],
    context_start: datetime, start: datetime, stop: datetime, context_end: datetime,
) -> tuple[dict[date, GridProfile], dict[datetime, Decimal]]:
    context_days = (
        (context_start, start),
        (stop, context_end),
    )
    profiles, context, issues = {}, {}, []
    for day in dates:
        try:
            if day not in usage:
                raise ValueError("Missing snapshot.")
            snapshot = usage[day]
            if (snapshot.day, snapshot.plant_id, snapshot.timezone) != (day, PLANT_ID, PLANT_TIMEZONE):
                raise ValueError("Expected a snapshot for this day and the configured Brussels plant.")
            profiles[day] = calibrated_grid(snapshot)
        except ValueError as error:
            issues.append(CoverageIssue("Usage", day, str(error)))
        try:
            if day not in prices:
                raise ValueError("Missing market prices.")
            if prices[day].day != day:
                raise ValueError("Expected prices for this delivery date.")
            prices[day].validate()
        except ValueError as error:
            issues.append(CoverageIssue("Market prices", day, str(error)))

    for window_start, window_end in context_days:
        # The window can span multiple dates for a model with a longer minimum.
        for day in _context_dates(window_start, window_end):
            try:
                if day not in usage or usage[day].day != day:
                    raise ValueError("Missing boundary snapshot.")
                if (usage[day].plant_id, usage[day].timezone) != (PLANT_ID, PLANT_TIMEZONE):
                    raise ValueError("Expected a boundary snapshot for the configured Brussels plant.")
                first, end = day_bounds(day)
                first, end = max(first, window_start), min(end, window_end)
                readings = consumption_readings([usage[day]], first, end)
                for offset in range((end - first) // SAMPLE_INTERVAL):
                    stamp = first + offset * SAMPLE_INTERVAL
                    value = readings.get(stamp)
                    if value is None:
                        raise ValueError(f"Missing boundary consumption at {stamp.isoformat()}.")
                    context[stamp] = value
            except ValueError as error:
                issues.append(CoverageIssue("Usage context", day, str(error)))
    if issues:
        raise IncompleteMonthError(tuple(issues))
    return profiles, context


def _context_dates(start: datetime, end: datetime) -> list[date]:
    first = start.astimezone(ZONE).date()
    last = (end - SAMPLE_INTERVAL).astimezone(ZONE).date()
    return [first + timedelta(days=offset) for offset in range((last - first).days + 1)]


def _quarter_start(stamp: datetime, start: datetime) -> datetime:
    return start + ((stamp - start) // QUARTER) * QUARTER


def _session_quarter(
    quarter: datetime, block: int, ev_kwh: Decimal, impacts: list[EVSampleImpact],
    rates: Mapping[datetime, tuple[Decimal, Decimal, Decimal]], tariff: EnergyVisionTariff, start: datetime,
) -> SessionQuarter:
    imported = injected = import_cost = linked_cost = battery_import = ZERO
    for impact in impacts:
        stamp = impact.start_at
        energy = impact.additional_import_kwh
        imported += energy
        injected += impact.foregone_injection_kwh
        import_cost += energy * rates[_quarter_start(stamp, start)][1]
        linked_cost += energy * import_linked_rate(stamp.astimezone(ZONE).date(), tariff)
        if impact.battery:
            battery_import += energy
    return SessionQuarter(quarter, block, ev_kwh, imported, injected, import_cost, linked_cost, battery_import)


def _battery_lookahead(
    samples: tuple[GridSample, ...], usage: Mapping[date, EnergyBalanceDay], stop: datetime, model: EVModel,
) -> tuple[tuple[GridSample, ...], dict[datetime, Decimal]]:
    # A following-day battery discharge or refill can establish what happens to
    # energy saved near month end. These intervals never enter the billed month.
    snapshot = usage.get(stop.astimezone(ZONE).date())
    if snapshot is None:
        return (), {}
    try:
        lookahead = calibrated_grid(snapshot).samples
    except ValueError:
        return (), {}
    tail = [sample for sample in samples if sample.start_at >= stop - model.minimum_duration]
    readings = [(sample.start_at, sample.use_kw) for sample in (*tail, *lookahead)]
    regions = find_regions(readings, threshold_kw=model.power_kw, minimum_duration=model.minimum_duration)
    energy = model.power_kw * Decimal(SAMPLE_INTERVAL // timedelta(seconds=1)) / 3600
    other_ev = {}
    for begin, end in regions:
        begin = max(begin, stop)
        for offset in range((end - begin) // SAMPLE_INTERVAL):
            other_ev[begin + offset * SAMPLE_INTERVAL] = energy
    return lookahead, other_ev


def calculate_monthly_ev_cost(
    month: date, usage: Mapping[date, EnergyBalanceDay], prices: Mapping[date, DayAheadPriceDay],
    *, tariff: EnergyVisionTariff | None = None, model: EVModel = EVModel(),
    billing_peak_kw: Decimal | None = None,
) -> MonthlyEVReport:
    """Price a complete Brussels month and its counterfactual from source snapshots."""
    dates = month_dates(month, tariff)
    tariff = tariff or tariff_for(dates[0], dates[-1])
    if not model.power_kw.is_finite() or model.power_kw <= 0:
        raise ValueError("The EV model needs finite positive power.")
    if model.minimum_duration <= timedelta(0) or model.minimum_duration % SAMPLE_INTERVAL:
        raise ValueError("The EV minimum duration needs to be a positive multiple of five minutes.")
    start, stop = day_bounds(dates[0])[0], day_bounds(dates[-1])[1]
    context_start, context_end = start - model.minimum_duration, stop + model.minimum_duration
    profiles, context = _validated_sources(dates, usage, prices, context_start, start, stop, context_end)
    samples = tuple(sample for profile in profiles.values() for sample in profile.samples)
    readings = context | {sample.start_at: sample.use_kw for sample in samples}
    rates = {
        interval.start_at: (interval.price_eur_per_mwh, import_rate(interval.price_eur_per_mwh, tariff),
                            export_rate(interval.price_eur_per_mwh, tariff))
        for day in dates for interval in prices[day].intervals
    }
    detected = find_regions(sorted(readings.items()), threshold_kw=model.power_kw, minimum_duration=model.minimum_duration)
    regions = [(begin, end) for begin, end in detected if begin < stop and end > start]
    charging, energy_by_block = {}, {}
    for block, (begin, end) in enumerate(regions, 1):
        first, last = max(begin, start), min(end, stop)
        stamps = (first + offset * SAMPLE_INTERVAL for offset in range((last - first) // SAMPLE_INTERVAL))
        energy_by_block[block] = {}
        for quarter, group in groupby(stamps, key=lambda stamp: _quarter_start(stamp, start)):
            ev_kwh = ZERO
            first_in_quarter = max(first, quarter)
            for stamp in group:
                elapsed = stamp + SAMPLE_INTERVAL - first_in_quarter
                next_ev_kwh = model.power_kw * Decimal(elapsed // timedelta(seconds=1)) / 3600
                charging[stamp] = EVLoad(block, next_ev_kwh - ev_kwh)
                ev_kwh = next_ev_kwh
            energy_by_block[block][quarter] = ev_kwh

    lookahead, following_ev = _battery_lookahead(samples, usage, stop, model)
    replay = replay_ev_surplus((*samples, *lookahead), charging, other_ev_kwh=following_ev)
    impacts_at_quarter, impacts_by_origin = defaultdict(list), defaultdict(list)
    following_import = following_injection = ZERO
    for impact in replay.impacts:
        if impact.start_at >= stop:
            following_import += impact.additional_import_kwh
            following_injection += impact.foregone_injection_kwh
            continue
        impacts_at_quarter[_quarter_start(impact.start_at, start)].append(impact)
        impacts_by_origin[impact.block, _quarter_start(impact.origin_at, start)].append(impact)

    sessions, parts_by_quarter = [], defaultdict(list)
    for block, (begin, end) in enumerate(regions, 1):
        parts = tuple(_session_quarter(quarter, block, energy, impacts_by_origin[block, quarter], rates, tariff, start)
                      for quarter, energy in energy_by_block[block].items())
        for part in parts:
            parts_by_quarter[part.start_at].append(part)
        sessions.append(EVSession(block, begin, end, max(begin, start), min(end, stop),
                                  begin == context_start, end == context_end, parts))

    quarters = []
    for profile in profiles.values():
        for baseline in profile.quarters:
            stamp = baseline.start_at
            parts = tuple(parts_by_quarter[stamp])
            impacts = tuple(impacts_at_quarter[stamp])
            without = GridQuarter(
                stamp,
                max(ZERO, baseline.import_kwh - sum((impact.additional_import_kwh for impact in impacts), ZERO)),
                max(ZERO, baseline.export_kwh + sum((impact.foregone_injection_kwh for impact in impacts), ZERO)),
            )
            quarters.append(EVQuarter(baseline, without, *rates[stamp], parts, impacts))

    market = [prices[day] for day in dates]
    household = calculate_costs(dates[0], dates[-1], (q.baseline for q in quarters), market,
                                meter_source="FusionSolar estimate", billing_peak_kw=billing_peak_kw, tariff=tariff)
    without_ev = calculate_costs(dates[0], dates[-1], (q.without_ev for q in quarters), market,
                                 meter_source="FusionSolar estimate without EV", tariff=tariff)
    return MonthlyEVReport(month, model, household, without_ev, tuple(sessions), tuple(quarters), tariff,
                           sum(replay.unresolved_battery_kwh.values(), ZERO),
                           sum(replay.unresolved_source_kwh.values(), ZERO), following_import, following_injection)
