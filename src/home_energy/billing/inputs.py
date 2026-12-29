"""File adapters for the household cost command."""

import csv
import json
from collections import defaultdict
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .calculation import D, QUARTER, ZONE, CostReport, GridQuarter, _billing_dates, _cost_report, _require_nonnegative


def read_monthly_peaks_csv(path: Path) -> dict[date, Decimal]:
    peaks = {}
    with path.open(newline='', encoding='utf-8-sig') as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames != ['month', 'peak_kw']:
            raise ValueError('Expected monthly peak CSV columns month,peak_kw.')
        for row in reader:
            try:
                month = date.fromisoformat(row['month'] + '-01')
                peak = D(row['peak_kw'])
                _require_nonnegative(peak, 'Monthly grid import peak')
            except (TypeError, ValueError, InvalidOperation):
                raise ValueError(f'Invalid monthly peak CSV row {reader.line_num}.') from None
            if month in peaks:
                raise ValueError(f'Duplicate monthly peak for {month:%Y-%m}.')
            peaks[month] = peak
    return peaks


def _brussels_instants(wall_time: datetime) -> list[datetime]:
    instants = {wall_time.replace(tzinfo=ZONE, fold=fold).astimezone(timezone.utc) for fold in (0, 1)}
    return sorted(stamp for stamp in instants if stamp.astimezone(ZONE).replace(tzinfo=None) == wall_time)


def _fluvius_timestamp(day: str, clock: str) -> datetime:
    if '/' in day:
        day = datetime.strptime(day, '%d/%m/%Y').date().isoformat()
    stamp = datetime.fromisoformat(f'{day}T{clock.zfill(8)}')
    if stamp.tzinfo is not None:
        raise ValueError('Expected Brussels local time.')
    return stamp


def _read_fluvius_grid(reader: csv.DictReader, start: date | None, end: date | None) -> list[GridQuarter]:
    fields = {name.casefold().replace('(', '').replace(')', '').strip(): name for name in reader.fieldnames or ()}
    required = {'van datum', 'van tijdstip', 'tot datum', 'tot tijdstip', 'register', 'volume', 'eenheid'}
    if not required <= fields.keys():
        raise ValueError('Expected a Mijn Fluvius quarter-hour CSV or columns start_at,import_kwh,export_kwh.')
    registers = {'afname dag': 'afname', 'afname nacht': 'afname',
                 'injectie dag': 'injectie', 'injectie nacht': 'injectie'}
    quarters = defaultdict(dict)
    last_start = {}
    connections = set()
    for row in reader:
        values = {name: (row[column] or '').strip() for name, column in fields.items()}
        try:
            begin = _fluvius_timestamp(values['van datum'], values['van tijdstip'])
            if (start is not None and begin.date() < start) or (end is not None and begin.date() > end):
                continue
            finish = _fluvius_timestamp(values['tot datum'], values['tot tijdstip'])
            register = values['register'].casefold()
            if register not in registers or values['eenheid'].casefold() != 'kwh':
                raise ValueError('Expected an electricity import or injection register in kWh.')
            candidates = [stamp for stamp in _brussels_instants(begin)
                          if stamp + QUARTER in _brussels_instants(finish)]
            if len(candidates) > 1 and register in last_start:
                # On the repeated hour, the export orders each register by elapsed time.
                candidates = [stamp for stamp in candidates if stamp > last_start[register]]
            if not candidates:
                raise ValueError('Expected a 15-minute interval in Brussels time.')
            stamp = candidates[0]
            if register in quarters[stamp]:
                raise ValueError('Duplicate register for the same quarter.')
            if values.get('validatiestatus', '').casefold() == 'onvolledig':
                raise ValueError('Consumption reading is incomplete.')
            kwh = D(values['volume'].replace(',', '.'))
            _require_nonnegative(kwh, 'Grid energy kWh')
            quarters[stamp][register] = kwh
            last_start[register] = stamp
            if values.get('ean'):
                connections.add(values['ean'])
        except (InvalidOperation, TypeError, ValueError) as exc:
            message = str(exc) if isinstance(exc, ValueError) else 'Invalid kWh volume.'
            raise ValueError(f'Mijn Fluvius CSV row {reader.line_num}. {message}') from None
    if len(connections) > 1:
        raise ValueError('Expected readings for a single electricity connection.')
    grid = []
    for stamp, volumes in sorted(quarters.items()):
        by_direction = defaultdict(Decimal)
        for register, kwh in volumes.items():
            by_direction[registers[register]] += kwh
        if set(by_direction) != {'afname', 'injectie'}:
            raise ValueError(f'Missing import or injection reading at {stamp.astimezone(ZONE).isoformat()}.')
        grid.append(GridQuarter(stamp, by_direction['afname'], by_direction['injectie']))
    return grid


def read_grid_csv(path: Path, start: date | None = None, end: date | None = None) -> list[GridQuarter]:
    fields = ('start_at', 'import_kwh', 'export_kwh')
    quarters = []
    with path.open(newline='', encoding='utf-8-sig') as stream:
        header = stream.readline()
        stream.seek(0)
        delimiter = max((',', ';', '\t'), key=header.count)
        reader = csv.DictReader(stream, delimiter=delimiter)
        if reader.fieldnames != list(fields):
            return _read_fluvius_grid(reader, start, end)
        for row in reader:
            try:
                stamp, imported, exported = (row[field] for field in fields)
                quarters.append(GridQuarter(datetime.fromisoformat(stamp.replace('Z', '+00:00')), D(imported), D(exported)))
            except (AttributeError, TypeError, ValueError, InvalidOperation):
                raise ValueError(f'Invalid grid CSV row {reader.line_num}.') from None
    return quarters


def costs_from_energyvision_daily(start: date, end: date, path: Path, *,
                                  billing_peak_kw: Decimal | None = None) -> CostReport:
    """Calculate usage-linked charges from the portal's daily meter totals."""
    dates = _billing_dates(start, end)
    payload = json.loads(path.read_text(encoding='utf-8-sig'), parse_float=D)
    try:
        period = payload['meta']['resolvedPeriod']
        first, last = (date.fromisoformat(period[key]) for key in ('startDate', 'endDate'))
        stats = payload['stats']
        if payload.get('hasDailyData') is not True or not isinstance(stats, list):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise ValueError('Expected an EnergyVision response with daily stats and meta.resolvedPeriod.') from None
    if start < first or end > last:
        raise ValueError(f'EnergyVision meter readings cover {first} through {last}.')

    daily_import = {}
    export_kwh = D(0)
    for row in stats:
        try:
            day = date(row['year'], row['month'], row['day'])
            if not start <= day <= end:
                continue
            imported, exported = (D(row[key]) for key in ('gridConsumption', 'solarInjection'))
        except (KeyError, TypeError, ValueError, InvalidOperation):
            raise ValueError('Invalid EnergyVision daily meter reading.') from None
        if day in daily_import:
            raise ValueError(f'Duplicate EnergyVision meter reading for {day}.')
        _require_nonnegative(imported, 'Daily grid import kWh')
        _require_nonnegative(exported, 'Daily grid export kWh')
        daily_import[day] = imported
        export_kwh += exported
    for day in dates:
        if day not in daily_import:
            raise ValueError(f'Missing EnergyVision daily meter reading for {day}.')
    return _cost_report(start, end, 'EnergyVision daily meter totals', daily_import, export_kwh, billing_peak_kw, [])


