"""FusionSolar grid calibration shared by household and EV billing."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal

from ..prices.models import day_bounds
from ..usage.ev import SAMPLE_INTERVAL
from ..usage.models import EnergyBalanceDay
from .calculation import D, QUARTER, ZONE, GridQuarter, _require_nonnegative


@dataclass(frozen=True)
class GridSample:
    start_at: datetime
    use_kw: Decimal
    net_kwh: Decimal
    solar_kw: Decimal = D(0)
    battery_charge_kw: Decimal = D(0)
    battery_discharge_kw: Decimal = D(0)
    battery_soc_percent: Decimal | None = None


@dataclass(frozen=True)
class GridProfile:
    samples: tuple[GridSample, ...]
    quarters: tuple[GridQuarter, ...]


def estimated_grid(day: EnergyBalanceDay) -> list[GridQuarter]:
    """Use the five-minute power balance for shape and daily grid kWh for volume."""
    return list(calibrated_grid(day).quarters)


def calibrated_grid(day: EnergyBalanceDay) -> GridProfile:
    """Return calibrated signed samples and the original household grid quarters."""
    factors = {'usePower': 1, 'chargePower': 1, 'productPower': -1, 'dischargePower': -1}
    start, end = day_bounds(day.day)
    power, soc = defaultdict(dict), {}
    for sample in day.samples:
        if sample.measurement not in factors and sample.measurement != 'soc':
            continue
        stamp, value = sample.observed_at, sample.value
        expected = start + sample.sample_index * SAMPLE_INTERVAL
        if stamp is None:
            # The feed labels the first occurrence "DST" and leaves the second
            # unqualified. Accept that second label only at its ordered UTC slot.
            local = expected.astimezone(ZONE)
            if local.fold == 1 and sample.axis_label.replace('T', ' ') in (
                    local.strftime('%Y-%m-%d %H:%M'), local.strftime('%Y-%m-%d %H:%M:%S')):
                stamp = expected
        elif stamp.utcoffset() is not None:
            stamp = stamp.astimezone(timezone.utc)
        aligned = stamp == expected and start <= expected < end
        if sample.measurement == 'soc':
            if (aligned and value is not None and value.is_finite() and D(0) <= value <= D(100)
                    and sample.unit in (None, '%')):
                soc[expected] = value
            continue
        if not aligned or value is None or sample.unit not in (None, 'kW'):
            label = expected.astimezone(ZONE).isoformat()
            raise ValueError(f'Invalid FusionSolar {sample.measurement} at {label}.')
        _require_nonnegative(value, sample.measurement)
        if sample.measurement in power[expected]:
            raise ValueError(f'Duplicate FusionSolar power reading on {day.day}.')
        power[expected][sample.measurement] = value
    for offset in range((end - start) // SAMPLE_INTERVAL):
        stamp = start + offset * SAMPLE_INTERVAL
        missing = factors.keys() - power.get(stamp, {}).keys()
        if missing:
            names = ", ".join(sorted(missing))
            raise ValueError(f'Incomplete FusionSolar power series at {stamp.astimezone(ZONE).isoformat()} ({names}).')


    # Separate import and injection before calibrating either direction.
    raw_quarters = defaultdict(list)
    for stamp, row in sorted(power.items()):
        quarter = start + ((stamp - start) // QUARTER) * QUARTER
        net_kw = sum(factor * row[name] for name, factor in factors.items())
        raw_quarters[quarter].append((stamp, row['usePower'], net_kw))
    imports = {quarter: sum((max(net, D(0)) for _, _, net in rows), D(0))
               for quarter, rows in raw_quarters.items()}
    exports = {quarter: sum((max(-net, D(0)) for _, _, net in rows), D(0))
               for quarter, rows in raw_quarters.items()}

    metrics = {metric.name: metric for metric in day.metrics}
    scales = []
    for name, modeled in [('totalBuyPower', imports), ('totalOnGridPower', exports)]:
        metric = metrics.get(name)
        if metric is None or metric.value is None or metric.unit not in (None, 'kWh'):
            raise ValueError(f'Missing FusionSolar daily {name} in kWh on {day.day}.')
        _require_nonnegative(metric.value, name)
        total = sum(modeled.values(), D(0))
        if not total and metric.value:
            raise ValueError(f'No five-minute profile for nonzero {name} on {day.day}.')
        scales.append((metric.value, total or D(1)))
    (daily_import, modeled_import), (daily_export, modeled_export) = scales

    samples, quarters = [], []
    for stamp, rows in raw_quarters.items():
        imported = imports[stamp] * daily_import / modeled_import
        exported = exports[stamp] * daily_export / modeled_export
        quarters.append(GridQuarter(stamp, imported, exported))
        # Allocate the calibrated quarter total in proportion to the raw
        # five-minute shape. Differences of cumulative shares keep the last
        # reading aligned with the household quarter at Decimal precision.
        raw_import = raw_export = allocated_import = allocated_export = D(0)
        for sample_at, use_kw, net_kw in rows:
            raw_import += max(net_kw, D(0))
            raw_export += max(-net_kw, D(0))
            next_import = _allocated_share(raw_import, imports[stamp], imported)
            next_export = _allocated_share(raw_export, exports[stamp], exported)
            net_kwh = (next_import - allocated_import) - (next_export - allocated_export)
            row = power[sample_at]
            samples.append(GridSample(sample_at, use_kw, net_kwh, row['productPower'], row['chargePower'],
                                      row['dischargePower'], soc.get(sample_at)))
            allocated_import, allocated_export = next_import, next_export
    return GridProfile(tuple(samples), tuple(quarters))


def _allocated_share(raw: Decimal, total: Decimal, calibrated: Decimal) -> Decimal:
    if raw == total:
        return calibrated
    return raw * calibrated / total
