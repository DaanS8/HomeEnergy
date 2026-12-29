"""Meter readings and month peaks from CSV files."""

import csv
from collections import defaultdict
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from ..home import ZONE
from .grid import D, QUARTER, GridQuarter, require_nonnegative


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
                require_nonnegative(peak, 'Monthly grid import peak')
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
    day = day.replace('/', '-')
    if day[2:3] == '-':
        day = datetime.strptime(day, '%d-%m-%Y').date().isoformat()
    stamp = datetime.fromisoformat(f'{day}T{clock.zfill(8)}')
    if stamp.tzinfo is not None:
        raise ValueError('Expected Brussels local time.')
    return stamp


def read_fluvius_csv(path: Path, start: date | None = None, end: date | None = None) -> list[GridQuarter]:
    """Read the quarter-hour export (Kwartiertotalen) from Mijn Fluvius."""
    with path.open(newline='', encoding='utf-8-sig') as stream:
        delimiter = max((',', ';', '\t'), key=stream.readline().count)
        stream.seek(0)
        return _read_quarters(csv.DictReader(stream, delimiter=delimiter), start, end)


def _read_quarters(reader: csv.DictReader, start: date | None, end: date | None) -> list[GridQuarter]:
    fields = {name.casefold().replace('(', '').replace(')', '').strip(): name for name in reader.fieldnames or ()}
    required = {'van datum', 'van tijdstip', 'tot datum', 'tot tijdstip', 'register', 'volume', 'eenheid'}
    if not required <= fields.keys():
        raise ValueError('Expected a quarter-hour CSV (Kwartiertotalen) from Mijn Fluvius.')
    registers = {'afname dag': 'afname', 'afname nacht': 'afname',
                 'injectie dag': 'injectie', 'injectie nacht': 'injectie'}
    quarters = defaultdict(dict)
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
            if not candidates:
                raise ValueError('Expected a 15-minute interval in Brussels time.')
            # The repeated hour lists both occurrences, either interleaved or one after the other.
            stamp = next((stamp for stamp in candidates if register not in quarters[stamp]), None)
            if stamp is None:
                raise ValueError('Duplicate register for the same quarter.')
            if values.get('validatiestatus', '').casefold() == 'onvolledig':
                raise ValueError('Consumption reading is incomplete.')
            kwh = D(values['volume'].replace(',', '.'))
            require_nonnegative(kwh, 'Grid energy kWh')
            quarters[stamp][register] = kwh
            connection = values.get('ean-code') or values.get('ean')
            if connection:
                connections.add(connection)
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
