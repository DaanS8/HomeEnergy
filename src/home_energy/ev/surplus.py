"""Estimate the grid impact of removing EV charging and reusing saved storage."""

from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Iterable, Mapping

from ..billing.grid import GridSample
from ..usage.models import SAMPLE_INTERVAL


ZERO = Decimal(0)
ROUNDING_KWH = Decimal('1e-24')
IDLE_BATTERY_KW = Decimal('0.05')
MIN_PV_EXPORT_KW = Decimal('0.12')
SATURATION_SAMPLES = 3
SOLAR_CHARGE_CONTEXT = timedelta(hours=4)
SAMPLES_PER_HOUR = timedelta(hours=1) // SAMPLE_INTERVAL


@dataclass(frozen=True)
class EVLoad:
    block: int
    energy_kwh: Decimal


@dataclass(frozen=True)
class EVSampleImpact:
    start_at: datetime
    origin_at: datetime
    block: int
    additional_import_kwh: Decimal = ZERO
    foregone_injection_kwh: Decimal = ZERO
    battery: bool = False


@dataclass(frozen=True)
class EVReplay:
    impacts: tuple[EVSampleImpact, ...]
    unresolved_battery_kwh: Mapping[int, Decimal]
    unresolved_source_kwh: Mapping[int, Decimal]


@dataclass
class _SavedEnergy:
    origin_at: datetime
    block: int
    energy_kwh: Decimal


def _saturation_stamps(samples: tuple[GridSample, ...]) -> set[datetime]:
    full = set()
    export_run = []
    last_solar_charge = None
    for sample in samples:
        stamp = sample.start_at
        if sample.battery_soc_percent == 100:
            full.add(stamp)
        pv_excess = sample.solar_kw - sample.use_kw
        if min(sample.battery_charge_kw, pv_excess) > IDLE_BATTERY_KW:
            last_solar_charge = stamp
        if (last_solar_charge is not None and stamp - last_solar_charge <= SOLAR_CHARGE_CONTEXT
                and sample.battery_discharge_kw <= IDLE_BATTERY_KW
                and sample.battery_charge_kw <= IDLE_BATTERY_KW
                and pv_excess - sample.battery_charge_kw >= MIN_PV_EXPORT_KW):
            export_run.append(stamp)
            if len(export_run) == SATURATION_SAMPLES:
                full.update(export_run)
            elif len(export_run) > SATURATION_SAMPLES:
                full.add(stamp)
        else:
            export_run.clear()
    return full


def _headroom_after_sample(
    flows: list[tuple[Decimal, Decimal]], samples: tuple[GridSample, ...], saturation: set[datetime],
) -> list[tuple[Decimal, bool]]:
    """Use net charging up to a full reading, or the most space later demonstrated."""
    minimum_room = ZERO
    room_at_full = None
    result = []
    for (charge, discharge), sample in zip(reversed(flows), reversed(samples)):
        if sample.start_at in saturation:
            result.append((max(ZERO, discharge - charge), True))
            minimum_room = room_at_full = ZERO
            continue
        delta = charge - discharge
        if room_at_full is None:
            result.append((minimum_room, False))
            minimum_room = max(ZERO, minimum_room + delta)
        else:
            result.append((max(ZERO, room_at_full), True))
            room_at_full += delta
    return result[::-1]


def _apply_saved_energy(
    reserve: deque[_SavedEnergy], amount: Decimal, stamp: datetime, impacts: list[EVSampleImpact], *, spill: bool,
) -> Decimal:
    settled = ZERO
    while reserve and amount > ZERO:
        origin = reserve[0]
        used = min(amount, origin.energy_kwh)
        if used > ROUNDING_KWH:
            impacts.append(EVSampleImpact(stamp, origin.origin_at, origin.block,
                                          ZERO if spill else used, used if spill else ZERO, True))
        amount -= used
        settled += used
        origin.energy_kwh -= used
        if not origin.energy_kwh:
            reserve.popleft()
    return settled


def replay_ev_surplus(
    samples: Iterable[GridSample], charging: Mapping[datetime, EVLoad], *,
    other_ev_kwh: Mapping[datetime, Decimal] | None = None,
) -> EVReplay:
    """Replay contiguous samples with selected EV load removed and later household demand prioritized.

    Impacts are grid import avoided and physical injection added in the scenario
    without EV. Owners follow stored energy from its origin until it is used or
    displaced by new solar. Other EV load is excluded from household evidence.
    """
    if not charging:
        return EVReplay((), {}, {})
    samples = tuple(samples)
    if any(following.start_at - sample.start_at != SAMPLE_INTERVAL for sample, following in zip(samples, samples[1:])):
        raise ValueError('The EV storage replay needs consecutive five-minute grid samples.')
    other_ev_kwh = other_ev_kwh or {}
    saturation = _saturation_stamps(samples)
    battery_flows = [(sample.battery_charge_kw / SAMPLES_PER_HOUR, sample.battery_discharge_kw / SAMPLES_PER_HOUR)
                     for sample in samples]
    charge_limit = max((charge for charge, _ in battery_flows), default=ZERO)
    discharge_limit = max((discharge for _, discharge in battery_flows), default=ZERO)
    battery_observed = bool(saturation) or max(charge_limit, discharge_limit) > IDLE_BATTERY_KW / SAMPLES_PER_HOUR
    headroom = _headroom_after_sample(battery_flows, samples, saturation)

    impacts = []
    unresolved_battery, unresolved_source = defaultdict(Decimal), defaultdict(Decimal)
    reserve = deque()
    stored = ZERO
    for sample, (charge, discharge), (room, room_known) in zip(samples, battery_flows, headroom):
        stamp = sample.start_at
        if stamp in saturation and reserve:
            # The factual battery is now full. Any difference not matched to
            # measured solar charging cannot be placed on the grid timeline.
            for origin in reserve:
                unresolved_battery[origin.block] += origin.energy_kwh
            reserve.clear()
            stored = ZERO

        ev = charging.get(stamp)
        ev_energy = ev.energy_kwh if ev else ZERO
        load = sample.use_kw / SAMPLES_PER_HOUR
        solar = sample.solar_kw / SAMPLES_PER_HOUR
        household = max(ZERO, load - ev_energy - other_ev_kwh.get(stamp, ZERO))
        imported = max(ZERO, sample.net_kwh)
        grid_for_ev = min(imported, ev_energy)
        saved_discharge = min(discharge, ev_energy - grid_for_ev)
        if grid_for_ev:
            impacts.append(EVSampleImpact(stamp, stamp, ev.block, additional_import_kwh=grid_for_ev))

        # Spare storage only serves residual household demand, within a power
        # limit observed at the site and the calibrated import for this sample.
        # Preserve substantial observed charging in the same interval.
        still_discharged = discharge - saved_discharge
        home_gap = max(ZERO, household - solar - still_discharged)
        if stored and sample.battery_charge_kw <= IDLE_BATTERY_KW:
            avoided_import = min(stored, imported - grid_for_ev, home_gap, discharge_limit - still_discharged)
            settled = _apply_saved_energy(reserve, avoided_import, stamp, impacts, spill=False)
            stored = max(ZERO, stored - settled) if reserve else ZERO

        if room_known and stored > room:
            factual_solar_charge = min(charge, max(ZERO, solar - load))
            spilled = min(stored - room, factual_solar_charge)
            settled = _apply_saved_energy(reserve, spilled, stamp, impacts, spill=True)
            stored = max(ZERO, stored - settled) if reserve else ZERO

        if ev is None:
            continue
        rest = ev_energy - grid_for_ev - saved_discharge
        # Compare solar excess before and after removing the EV. The power
        # readings may not reconcile exactly with calibrated import and export.
        pv_excess = max(ZERO, solar - household - charge) - max(ZERO, solar - load - charge)
        pv_for_ev = min(rest, max(ZERO, pv_excess))
        rate_room = min(pv_for_ev, charge_limit - charge) if charge_limit else pv_for_ev
        charged = min(rate_room, max(ZERO, room - stored - saved_discharge)) if charge_limit else ZERO
        if not battery_observed or room_known:
            exported = pv_for_ev - charged
        else:
            exported = pv_for_ev - rate_room
        if exported > ROUNDING_KWH:
            impacts.append(EVSampleImpact(stamp, stamp, ev.block, foregone_injection_kwh=exported))
        unresolved = rest - charged - exported
        if unresolved:
            unresolved_source[ev.block] += unresolved
        if saved_discharge or charged:
            reserved = saved_discharge + charged
            reserve.append(_SavedEnergy(stamp, ev.block, reserved))
            stored += reserved

    for origin in reserve:
        unresolved_battery[origin.block] += origin.energy_kwh
    return EVReplay(
        tuple(impacts),
        {block: energy for block, energy in unresolved_battery.items() if energy > ROUNDING_KWH},
        {block: energy for block, energy in unresolved_source.items() if energy > ROUNDING_KWH},
    )
