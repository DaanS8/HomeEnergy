"""Grid quantities, native market cadence and settlement lines."""

import csv
import json
import tempfile
import unittest
from datetime import date, timedelta
from decimal import Decimal as D
from pathlib import Path

from home_energy.billing import (CostLine, GridQuarter, billing_peak_from_monthly_peaks,
                                 calculate_costs, costs_from_energyvision_daily,
                                 estimated_grid, grid_charges, money, read_grid_csv, supplier_charges,
                                 tax_charges, vat)
from home_energy.prices.entsoe import normalize_prices
from home_energy.usage.constants import PLANT_ID, PLANT_TIMEZONE
from home_energy.usage.energy_balance import parse_energy_balance
from price_helpers import price_series


class BillingTests(unittest.TestCase):
    def test_capacity_applies_the_floor_before_averaging_and_weights_the_settlement_days(self):
        history = {date(2025, month, 1): D(5) for month in range(8, 13)}
        history.update({date(2026, month, 1): D(5) for month in range(1, 10)})
        history[date(2025, 8, 1)] = D('0.5')
        history[date(2026, 8, 1)] = D(7)
        history[date(2026, 9, 1)] = D(8)
        last = date(2026, 9, 30)
        self.assertEqual(billing_peak_from_monthly_peaks(date(2026, 9, 1), last, history), D('5.417'))
        self.assertEqual(billing_peak_from_monthly_peaks(date(2026, 7, 31), last, history), D('5.282'))
        del history[date(2026, 1, 1)]
        with self.assertRaisesRegex(ValueError, 'Missing peak history for 2026-01'):
            billing_peak_from_monthly_peaks(date(2026, 9, 1), last, history)

    def test_fluvius_csv_prices_both_registers_through_the_repeated_hour(self):
        day = date(2026, 10, 25)
        series = price_series(day, '0')
        series.iloc[8] = '100'
        series.iloc[12] = '200'
        prices = normalize_prices(series, day)
        local = list(enumerate(series.index.tz_convert(PLANT_TIMEZONE)))
        # Mijn Fluvius lists both occurrences of a repeated quarter next to each other.
        interleaved = sorted(local, key=lambda item: item[1].replace(tzinfo=None))

        def read(order, date_format, connection, second_connection='fixture'):
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / 'kwartiertotalen.csv'
                with path.open('w', newline='', encoding='utf-8-sig') as stream:
                    writer = csv.writer(stream, delimiter=';')
                    writer.writerow(['Van (datum)', 'Van (tijdstip)', 'Tot (datum)', 'Tot (tijdstip)',
                                     connection, 'Register', 'Volume', 'Eenheid', 'Validatiestatus'])
                    for index, stamp in order:
                        finish = stamp + timedelta(minutes=15)
                        interval = [stamp.strftime(date_format), stamp.strftime('%H:%M:%S'),
                                    finish.strftime(date_format), finish.strftime('%H:%M:%S')]
                        writer.writerow([*interval, 'fixture', 'Afname Nacht', '1,000' if index == 8 else '0',
                                         'kWh', 'Uitgelezen'])
                        writer.writerow([*interval, second_connection, 'Injectie Nacht',
                                         '0,750' if index == 12 else '0', 'kWh', 'Uitgelezen'])
                return read_grid_csv(path, day, day)

        for layout, order, date_format, connection in [('export', interleaved, '%d-%m-%Y', 'EAN-code'),
                                                       ('elapsed', local, '%d/%m/%Y', 'EAN')]:
            with self.subTest(layout=layout):
                grid = read(order, date_format, connection)
                self.assertEqual([q.start_at for q in grid], [p.start_at for p in prices.intervals])
                report = calculate_costs(day, day, grid, [prices], meter_source='Meter CSV')
                self.assertEqual((report.import_kwh, report.export_kwh), (D(1), D('0.75')))
                self.assertEqual([line.amount_eur for line in report.lines[:2]], [D('0.12'), D('-0.14')])
                with self.assertRaisesRegex(ValueError, 'single electricity connection'):
                    read(order, date_format, connection, 'other')

    def test_welcome_discount_stops_after_the_first_contract_year(self):
        def discount(first, last):
            days = [first + timedelta(days=n) for n in range((last - first).days + 1)]
            prices = [normalize_prices(price_series(day, '100'), day) for day in days]
            grid = [GridQuarter(p.start_at, D(1), D(0)) for price in prices for p in price.intervals]
            report = calculate_costs(first, last, grid, prices, meter_source='Meter CSV')
            return next(line.amount_eur for line in report.lines if line.name == 'Welcome discount')

        self.assertEqual(discount(date(2027, 7, 29), date(2027, 8, 1)), D('-0.93'))
        self.assertEqual(discount(date(2027, 8, 1), date(2027, 8, 2)), D(0))
        with self.assertRaisesRegex(ValueError, 'cannot cross'):
            discount(date(2026, 12, 31), date(2027, 1, 1))

    def test_prices_grid_import_and_export_by_quarter_and_preserves_negative_rates(self):
        day = date(2026, 9, 1)
        series = price_series(day, '0')
        series.iloc[:2] = ['100', '-50']
        prices = normalize_prices(series, day)
        grid = [GridQuarter(p.start_at, D(0), D(0)) for p in prices.intervals]
        grid[0] = GridQuarter(grid[0].start_at, D(1), D('0.25'))
        grid[1] = GridQuarter(grid[1].start_at, D(0), D(1))
        report = calculate_costs(day, day, grid, [prices], meter_source='Meter CSV')
        self.assertEqual(report.lines[:2], (CostLine('Dynamic import', D('0.12')),
                                            CostLine('Dynamic injection', D('0.04'), D(0))))
        self.assertEqual(report.highest_quarter_kw, D(4))
        self.assertIsNone(report.total_eur)
        for invalid, label in [(grid[:-1], 'Missing grid quarter'), (grid + grid[:1], 'duplicated')]:
            with self.subTest(label=label), self.assertRaisesRegex(ValueError, label):
                calculate_costs(day, day, invalid, [prices], meter_source='Meter CSV')

    def test_fusionsolar_fall_back_uses_local_load_to_estimate_both_grid_directions(self):
        day = date(2026, 10, 25)
        local = price_series(day).index.tz_convert(PLANT_TIMEZONE)
        samples = [quarter + offset * timedelta(minutes=5) for quarter in local for offset in range(3)]
        labels = [stamp.strftime('%Y-%m-%d %H:%M') + (' DST' if stamp.dst() else '') for stamp in samples]
        # Net grid import is 4 kW except for the first and second 02:00 quarters.
        payload = {'data': {'stationDn': PLANT_ID, 'xAxis': labels, 'usePower': [5] * 300,
                            'chargePower': [2] * 300, 'productPower': [1] * 300, 'dischargePower': [2] * 300,
                            'totalUsePower': '125', 'totalBuyPower': '98', 'totalOnGridPower': '2'}}
        for index in (24, 36):
            payload['data']['productPower'][index:index + 3] = [9, 9, 9]
        snapshot = parse_energy_balance(payload, plant_id=PLANT_ID, day=day, timezone_name=PLANT_TIMEZONE)
        grid = estimated_grid(snapshot)
        self.assertEqual(len(grid), 100)
        self.assertEqual(grid[12].start_at - grid[8].start_at, timedelta(hours=1))
        self.assertEqual(grid[8].import_kwh, D(0))
        self.assertEqual(grid[8].export_kwh, D(1))
        self.assertEqual(grid[12].export_kwh, D(1))
        self.assertEqual(sum(q.import_kwh for q in grid), D(98))

    def test_energyvision_daily_uses_grid_consumption_and_excludes_placeholder_days(self):
        actual, placeholder = date(2026, 11, 27), date(2026, 11, 28)
        payload = {'hasDailyData': True, 'stats': [
            {'year': 2026, 'month': 11, 'day': 27, 'gridConsumption': 30, 'solarInjection': 0.005,
             'totalConsumption': 900},
            {'year': 2026, 'month': 11, 'day': 28, 'gridConsumption': 0, 'solarInjection': 0}],
            'meta': {'resolvedPeriod': {'startDate': actual.isoformat(), 'endDate': actual.isoformat()}}}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'usage.json'
            path.write_text(json.dumps(payload), encoding='utf-8')
            report = costs_from_energyvision_daily(actual, actual, path, billing_peak_kw=D(4))
            self.assertEqual((report.import_kwh, report.export_kwh), (D('30'), D('0.005')))
            self.assertIsNone(report.total_eur)
            amounts = {line.name: line.amount_eur for line in report.lines}
            self.assertEqual(amounts['Special excise'], D('1.27'))
            self.assertEqual(amounts['Distribution'], D('1.66'))
            self.assertNotIn('Dynamic import', amounts)
            with self.assertRaisesRegex(ValueError, 'meter readings cover'):
                costs_from_energyvision_daily(actual, placeholder, path)

    def test_settlement_lines_and_vat_from_quantities_and_rates(self):
        imported = D('500')
        energy = imported * D('0.17')
        lines = [CostLine('Dynamic import', money(energy)),
                 CostLine('Dynamic injection', -money(D('300') * D('0.075')), D(0))]
        lines += supplier_charges(imported, 62, energy)
        lines += grid_charges(imported, 62, D('5'))
        lines += tax_charges({date(2026, 7, 31): D('4'), date(2026, 9, 30): D('496')})
        self.assertEqual([line.amount_eur for line in lines], list(map(D, [
            '85.00', '-22.50', '5.37', '1.96', '8.01', '-28.84', '27.69', '3.03', '47.67', '23.01', '0.01',
        ])))
        self.assertEqual(vat(lines), D('10.37'))
        self.assertEqual(sum(line.amount_eur for line in lines) + vat(lines), D('160.78'))
