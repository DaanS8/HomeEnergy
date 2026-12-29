import base64
import csv
import re
import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D
from functools import partial
from pathlib import Path
from unittest.mock import DEFAULT, patch
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
from matplotlib.figure import Figure

from home_energy.api.app import create_app
from home_energy.billing import calculate_monthly_ev_cost, estimated_grid
from home_energy.billing.calculation import HOUSEHOLD_TARIFF
from home_energy.billing.monthly_ev import IncompleteMonthError, month_dates
from home_energy.billing.monthly_pdf import _bill_rows, _overview, _session_chart, daily_charging, render_monthly_ev_pdf
from home_energy.billing.presentation import format_monthly_ev, write_monthly_ev_details
from home_energy.billing.retrieval import retrieve_monthly_ev_cost
from home_energy.prices.models import MARKET, TIMEZONE, DayAheadPriceDay, PriceInterval, day_bounds
from home_energy.usage.constants import PLANT_ID
from home_energy.usage.daily import analyse_daily_usage
from home_energy.usage.energy_balance import parse_energy_balance
from home_energy.usage.ev import MODEL_VERSION, REFERENCE_POWER_KW, SAMPLE_INTERVAL
from service_helpers import MemoryRepository


SEPTEMBER = date(2026, 9, 1)
OCTOBER = date(2026, 10, 1)
NOW = datetime(2026, 11, 29, tzinfo=timezone.utc)
QUARTER = timedelta(minutes=15)
ZONE = ZoneInfo(TIMEZONE)
MONTHLY_PATH = "/api/v1/reports/ev/monthly"


def usage_payload(day, powers):
    first, stop = day_bounds(day)
    times = [first + offset * SAMPLE_INTERVAL for offset in range((stop - first) // SAMPLE_INTERVAL)]
    readings = [powers(stamp) for stamp in times]
    use, solar, charge, discharge = zip(*(tuple(row) + (0,) * (4 - len(row)) for row in readings))
    balance = [load + into_battery - production - from_battery
               for load, production, into_battery, from_battery in zip(use, solar, charge, discharge)]
    labels = []
    for stamp in times:
        local = stamp.astimezone(ZONE)
        labels.append(local.strftime("%Y-%m-%d %H:%M") + (" DST" if local.dst() else ""))
    return {"data": {
        "stationDn": PLANT_ID, "xAxis": labels,
        "usePower": list(use), "productPower": list(solar),
        "chargePower": list(charge), "dischargePower": list(discharge),
        "totalBuyPower": sum(max(net, 0) for net in balance) / D(12),
        "totalOnGridPower": sum(max(-net, 0) for net in balance) / D(12),
        "totalUsePower": sum(use) / D(12),
    }}


def snapshots(month, powers, price_at=lambda stamp: D(100)):
    dates = month_dates(month)
    usage, prices = {}, {}
    for day in [dates[0] - timedelta(days=1), *dates, dates[-1] + timedelta(days=1)]:
        usage[day] = parse_energy_balance(
            usage_payload(day, powers), plant_id=PLANT_ID, day=day, timezone_name=TIMEZONE, fetched_at=NOW,
        )
    for day in dates:
        first, stop = day_bounds(day)
        times = [first + n * QUARTER for n in range((stop - first) // QUARTER)]
        prices[day] = DayAheadPriceDay(day, MARKET, TIMEZONE, NOW,
                                      [PriceInterval(stamp, stamp + QUARTER, price_at(stamp)) for stamp in times])
    return usage, prices


class MonthlyEVTests(unittest.TestCase):
    def assertEnergyAlmostEqual(self, actual, expected):
        self.assertLess(abs(actual - expected), D("1e-24"))

    def test_grid_only_uses_shared_billing_and_excludes_capacity_cap(self):
        start = day_bounds(SEPTEMBER)[0]
        usage, prices = snapshots(SEPTEMBER, lambda t: (3, 0) if start <= t < start + timedelta(hours=2) else (0, 0))
        report = calculate_monthly_ev_cost(SEPTEMBER, usage, prices, billing_peak_kw=D(6))

        self.assertEqual(len(report.sessions), 1)
        self.assertEnergyAlmostEqual(report.charging_kwh, D("4.318"))
        self.assertEnergyAlmostEqual(report.additional_import_kwh, report.charging_kwh)
        self.assertEqual(report.foregone_injection_kwh, 0)
        self.assertEnergyAlmostEqual(report.sessions[0].energy_cost_eur, D("4.318") * D(".12"))
        self.assertEqual([q.baseline for q in report.quarters[:96]], estimated_grid(usage[SEPTEMBER]))
        scoped = {line.name: line.change_eur for line in report.charges}
        self.assertEqual(scoped["Dynamic import"], D("0.52"))
        self.assertLess(scoped["Welcome discount"], 0)
        self.assertEqual(scoped["Subscription"], 0)
        self.assertEqual(scoped["Data management"], 0)
        self.assertNotIn("Capacity", scoped)
        self.assertNotIn("Grid tariff cap adjustment", scoped)
        self.assertTrue(any(line.name == "Grid tariff cap adjustment" for line in report.household.lines))
        self.assertEqual(report.subtotal.change_eur, sum(scoped.values()))
        self.assertEqual(report.average_eur_per_kwh, report.subtotal.change_eur / report.charging_kwh)

    def test_january_2027_uses_the_new_grid_and_excise_rates(self):
        january = date(2027, 1, 1)
        start = day_bounds(january)[0]
        usage, prices = snapshots(january, lambda t: (3, 0) if start <= t < start + timedelta(hours=2) else (0, 0))
        report = calculate_monthly_ev_cost(january, usage, prices, billing_peak_kw=D(6))
        # 4.318 kWh less import: 0.0585259 distribution and 0.0392 excise per kWh.
        scoped = {line.name: line.change_eur for line in report.charges}
        self.assertEqual((scoped["Distribution"], scoped["Special excise"]), (D("0.25"), D("0.17")))
        household = {line.name: line.amount_eur for line in report.household.lines}
        self.assertEqual((household["Data management"], household["Capacity"]), (D("1.57"), D("29.43")))
        self.assertNotIn("Energy contribution", household)

    def test_mixed_grid_flow_splits_directions_before_quarter_and_preserves_negative_rates(self):
        start = day_bounds(SEPTEMBER)[0]

        def powers(stamp):
            elapsed = stamp - start
            if timedelta(0) <= elapsed < timedelta(hours=2):
                solar = (4, 2, 0)[elapsed // SAMPLE_INTERVAL] if elapsed < QUARTER else 4
                return 3, solar
            return 0, 0

        usage, prices = snapshots(SEPTEMBER, powers, lambda stamp: D(-50))
        report = calculate_monthly_ev_cost(SEPTEMBER, usage, prices)
        q = report.quarters[0]
        part = q.sessions[0]
        self.assertEnergyAlmostEqual(q.baseline.import_kwh, D(4) / 12)
        self.assertEnergyAlmostEqual(q.baseline.export_kwh, D(1) / 12)
        self.assertEnergyAlmostEqual(part.additional_import_kwh, (D(1) + REFERENCE_POWER_KW) / 12)
        self.assertGreater(q.without_ev.export_kwh, q.baseline.export_kwh)
        self.assertGreater(q.without_ev.import_kwh, 0)
        self.assertEqual(q.import_eur_per_kwh, D("-.0375"))
        self.assertEqual(q.injection_eur_per_kwh, D("-.065"))
        self.assertLess(part.energy_cost_eur, 0)
        self.assertLess(report.injection_credit_change_eur, 0)
        self.assertEqual(next(line.change_eur for line in report.charges if line.name == "Dynamic injection"), 0)
        for q in report.quarters:
            if q.sessions:
                self.assertEnergyAlmostEqual(q.sessions[0].ev_kwh,
                                             q.sessions[0].additional_import_kwh + q.sessions[0].foregone_injection_kwh)
        self.assertEnergyAlmostEqual(report.charging_kwh, report.additional_import_kwh + report.foregone_injection_kwh)

    def test_statement_applies_each_vat_rate_and_reconciles_displayed_cents(self):
        start = day_bounds(SEPTEMBER)[0]

        def powers(stamp):
            hours = (stamp - start) // timedelta(hours=1)
            return (3, 1) if hours in (0, 1, 3, 4) else (0, 0)

        usage, prices = snapshots(SEPTEMBER, powers, lambda t: D(100) if t < start + timedelta(hours=2) else D(-50))
        for rate, expected in [(D('.06'), (D('1.00'), D('.33'))), (D('.20'), (D('1.13'), D('.38')))]:
            with self.subTest(import_vat=rate):
                report = calculate_monthly_ev_cost(SEPTEMBER, usage, prices,
                                                   tariff=replace(HOUSEHOLD_TARIFF, import_vat_rate=rate))
                amounts = report.session_amounts_incl_vat
                self.assertEqual(amounts, expected)
                self.assertEqual(sum(amounts) + report.discount_change_incl_vat + report.session_rounding_eur,
                                 report.subtotal.change_eur)
                self.assertLessEqual(abs(report.session_rounding_eur), D('.02'))

        # Rounding belongs on each displayed session, including halfway cents.
        session = report.sessions[0]
        part = replace(session.quarters[0], import_cost_eur=D('.0125'), import_linked_cost_eur=D(0))
        half_cent = replace(report, sessions=(replace(session, quarters=(part,)),))
        self.assertEqual(half_cent.session_amounts_incl_vat, (D('.02'),))

    def test_later_battery_use_is_attributed_to_the_session_at_the_household_quarter_price(self):
        start = day_bounds(SEPTEMBER)[0]
        charging_end = start + timedelta(hours=2)
        use_end = start + timedelta(hours=3)

        def powers(stamp):
            if start <= stamp < charging_end:
                return 3, 0, 0, 2
            if charging_end <= stamp < use_end:
                return 2, 0, 0, 0
            return 0, 0, 0, 0

        usage, prices = snapshots(SEPTEMBER, powers, lambda stamp: D(100) if stamp < charging_end else D(200))
        report = calculate_monthly_ev_cost(SEPTEMBER, usage, prices)
        session, = report.sessions
        self.assertEnergyAlmostEqual(report.battery_import_kwh, D(2))
        self.assertEnergyAlmostEqual(report.additional_import_kwh, D(4))
        self.assertEnergyAlmostEqual(report.unresolved_battery_kwh, D('0.318'))
        self.assertEqual(report.foregone_injection_kwh, 0)
        self.assertEnergyAlmostEqual(session.energy_cost_eur, D(2) * (D('.12') + D('.225')))
        later = report.quarters[8]
        self.assertFalse(later.sessions)
        self.assertTrue(all(impact.battery and impact.block == session.block for impact in later.impacts))
        self.assertEnergyAlmostEqual(later.without_ev.import_kwh, D(0))
        self.assertEqual(sum(report.session_amounts_incl_vat) + report.discount_change_incl_vat
                         + report.session_rounding_eur, report.subtotal.change_eur)

    def test_following_day_battery_use_resolves_energy_without_pricing_outside_the_month(self):
        stop = day_bounds(OCTOBER)[0]

        def powers(stamp):
            if stop - timedelta(hours=2) <= stamp < stop:
                return 3, 0, 0, 2
            if stop <= stamp < stop + timedelta(hours=2):
                return 2, 0, 0, 0
            return 0, 0, 0, 0

        usage, prices = snapshots(SEPTEMBER, powers)
        report = calculate_monthly_ev_cost(SEPTEMBER, usage, prices)
        self.assertEnergyAlmostEqual(report.additional_import_kwh, D(2))
        self.assertEnergyAlmostEqual(report.following_month_import_kwh, D('2.318'))
        self.assertEqual(report.battery_import_kwh, 0)
        self.assertEnergyAlmostEqual(report.unresolved_battery_kwh, 0)
        self.assertEqual(report.sessions[0].energy_cost_eur, D('.24'))

        usage[OCTOBER].samples = [sample for sample in usage[OCTOBER].samples if sample.measurement == 'usePower']
        partial = calculate_monthly_ev_cost(SEPTEMBER, usage, prices)
        self.assertEqual(partial.subtotal, report.subtotal)
        self.assertEqual(partial.following_month_import_kwh, 0)
        self.assertEnergyAlmostEqual(partial.unresolved_battery_kwh, D('2.318'))

    def test_month_edges_clip_energy_and_match_the_production_daily_detector(self):
        start, end = day_bounds(SEPTEMBER)[0], day_bounds(OCTOBER)[0]

        def powers(stamp):
            charging = (start - timedelta(hours=3) <= stamp < start + timedelta(minutes=30)
                        or end - timedelta(minutes=45) <= stamp < end + timedelta(hours=3))
            return (3, 0) if charging else (0, 0)

        usage, prices = snapshots(SEPTEMBER, powers)
        report = calculate_monthly_ev_cost(SEPTEMBER, usage, prices)
        first, last = report.sessions
        self.assertEqual((first.observed_start, first.month_start), (start - timedelta(hours=2), start))
        self.assertEqual((last.observed_end, last.month_end), (end + timedelta(hours=2), end))
        self.assertTrue(first.touches_context_start)
        self.assertTrue(last.touches_context_end)
        self.assertEnergyAlmostEqual(report.charging_kwh, REFERENCE_POWER_KW * D("1.25"))
        energy_by_day = daily_charging(report)
        self.assertEqual(energy_by_day[SEPTEMBER], first.energy_kwh)
        self.assertEqual(energy_by_day[date(2026, 9, 30)], last.energy_kwh)
        daily = sum(analyse_daily_usage(list(usage.values()), day, now=NOW).ev_total_kwh
                    for day in month_dates(SEPTEMBER))
        self.assertEnergyAlmostEqual(report.charging_kwh, daily)

    def test_repeated_hour_keeps_both_offsets_and_prices_in_csv(self):
        day = date(2026, 10, 25)
        first = day_bounds(day)[0] + timedelta(hours=2)
        repeat = first + timedelta(hours=1)
        usage, prices = snapshots(
            OCTOBER,
            lambda t: (3, 0) if first <= t < first + timedelta(hours=2) else (0, 0),
            lambda t: D(200) if t >= repeat else D(100),
        )
        # Mix explicit local offsets and the provider's ordered fallback labels.
        usage[day].samples = [
            replace(sample, observed_at=first.astimezone(ZONE)) if sample.observed_at == first else sample
            for sample in usage[day].samples
        ]
        report = calculate_monthly_ev_cost(OCTOBER, usage, prices)
        self.assertEnergyAlmostEqual(report.charging_kwh, REFERENCE_POWER_KW * 2)
        self.assertEnergyAlmostEqual(report.sessions[0].energy_cost_eur, REFERENCE_POWER_KW * (D(".120") + D(".225")))
        self.assertEqual(daily_charging(report)[day], report.charging_kwh)
        page = Figure()
        _session_chart(page, report, report.sessions[0], 100)
        labels = [label.get_text() for label in page.axes[0].get_xticklabels()]
        self.assertEqual([label for label in labels if label.startswith("02:00")], ["02:00\n+02", "02:00\n+01"])
        page.clear()
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            write_monthly_ev_details(report, output)
            with (output / "quarters.csv").open(newline="", encoding="utf-8") as stream:
                rows = {row["start_at"]: row for row in csv.DictReader(stream)}
            self.assertEqual(len(rows), 31 * 96 + 4)
            self.assertEqual(D(rows["2026-10-25T02:00+02:00"]["import_eur_per_kwh"]), D(".120"))
            self.assertEqual(D(rows["2026-10-25T02:00+01:00"]["import_eur_per_kwh"]), D(".225"))

    def test_session_chart_shows_measured_consumption_around_the_detected_block(self):
        midnight = day_bounds(SEPTEMBER)[0]
        start, end = midnight + timedelta(days=2, hours=9), midnight + timedelta(days=2, hours=12)
        undetected = start - timedelta(hours=5)

        def powers(stamp):
            if start <= stamp < end or undetected <= stamp < undetected + timedelta(hours=1):
                return 3, 0
            return D("0.4"), 0

        # The second load is too short to be a session, so only the consumption line may show it.
        report = calculate_monthly_ev_cost(SEPTEMBER, *snapshots(SEPTEMBER, powers))
        page = Figure()
        _session_chart(page, report, report.sessions[0], 100)
        drawn = [dict(zip(*line.get_data(orig=True))) for line in page.axes[0].lines]
        consumption, charging = (values for values in drawn if len(values) > 2)
        self.assertEqual((min(consumption), max(consumption)),
                         (start - timedelta(hours=10.5), end + timedelta(hours=10.5)))
        inside, short, idle = (stamp + timedelta(minutes=30) for stamp in (start, undetected, end))
        self.assertEqual([consumption[stamp] for stamp in (inside, short, idle)], [3, 3, .4])
        self.assertEqual([charging[stamp] for stamp in (inside, short, idle)], [float(REFERENCE_POWER_KW), 0, 0])

    def test_statement_groups_unaffected_charges_and_still_adds_up(self):
        start = day_bounds(SEPTEMBER)[0]
        usage, prices = snapshots(SEPTEMBER, lambda t: (3, 0) if start <= t < start + timedelta(hours=2) else (0, 0))
        report = calculate_monthly_ev_cost(SEPTEMBER, usage, prices)
        *rows, total = _bill_rows(report)
        self.assertEqual(len(rows), 6)
        self.assertEqual((total.with_ev_eur, total.without_ev_eur),
                         (sum(row.with_ev_eur for row in rows), sum(row.without_ev_eur for row in rows)))
        self.assertEqual(total.change_eur, report.subtotal.change_eur)

    def test_separate_sessions_can_share_one_priced_quarter(self):
        first = day_bounds(SEPTEMBER)[0] + SAMPLE_INTERVAL
        pause = first + timedelta(hours=2)
        end = pause + SAMPLE_INTERVAL + timedelta(hours=2)
        usage, prices = snapshots(SEPTEMBER, lambda t: (3, 0) if first <= t < end and t != pause else (0, 0))
        report = calculate_monthly_ev_cost(SEPTEMBER, usage, prices)
        shared = report.quarters[8]
        self.assertEqual([part.block for part in shared.sessions], [1, 2])
        self.assertEnergyAlmostEqual(sum(part.ev_kwh for part in shared.sessions), REFERENCE_POWER_KW / 6)

    def test_statement_paginates_session_table_and_appendix_on_a4(self):
        start = day_bounds(OCTOBER)[0]

        def powers(stamp):
            elapsed = stamp - start
            charging = timedelta(0) <= elapsed < timedelta(days=24) and elapsed % timedelta(days=1) < timedelta(hours=2)
            return (3, 0) if charging else (0, 0)

        report = calculate_monthly_ev_cost(OCTOBER, *snapshots(OCTOBER, powers))
        self.assertEqual(len(report.sessions), 24)
        pdf = render_monthly_ev_pdf(report)
        self.assertEqual(len(re.findall(rb'/Type /Page\b', pdf)), 9)
        self.assertEqual(len(re.findall(rb'/MediaBox \[ 0 0 595\.275\d+ 841\.889\d+ \]', pdf)), 9)

    def test_missing_day_and_quarter_are_reported_without_a_partial_bill(self):
        usage, prices = snapshots(SEPTEMBER, lambda stamp: (0, 0))
        missing_day = SEPTEMBER + timedelta(days=1)
        del usage[missing_day]
        del usage[OCTOBER]
        usage[SEPTEMBER].samples = [sample for sample in usage[SEPTEMBER].samples if sample.sample_index >= 3]
        prices[SEPTEMBER].intervals.pop()
        with self.assertRaises(IncompleteMonthError) as raised:
            calculate_monthly_ev_cost(SEPTEMBER, usage, prices)
        self.assertEqual([(issue.source, issue.day) for issue in raised.exception.issues],
                         [("Usage", SEPTEMBER), ("Market prices", SEPTEMBER),
                          ("Usage", missing_day), ("Usage context", OCTOBER)])

    @patch("home_energy.billing.retrieval.DayAheadPriceClient")
    @patch("home_energy.billing.retrieval.FusionSolarClient")
    @patch("home_energy.billing.retrieval.DayAheadPriceRepository")
    @patch("home_energy.billing.retrieval.EnergyBalanceRepository")
    def test_stored_only_and_memory_fallback(self, usage_repo, price_repo, fusion_client, price_client):
        powers = lambda stamp: (0, 0)
        usage, prices = snapshots(SEPTEMBER, powers)
        usage_repo.return_value.load_range.return_value = [snap for day, snap in usage.items() if day != OCTOBER]
        price_repo.return_value.load_range.return_value = [snap for day, snap in prices.items() if day != SEPTEMBER]
        no_fetch = retrieve_monthly_ev_cost(SEPTEMBER, stored_only=True, now=NOW)
        self.assertIsNone(no_fetch.report)
        self.assertIn("2026-09-01", format_monthly_ev(no_fetch))
        self.assertIn("2026-10-01", format_monthly_ev(no_fetch))
        fusion_client.from_config.assert_not_called()
        price_client.from_config.assert_not_called()

        fusion = fusion_client.from_config.return_value.__enter__.return_value
        fusion.plant_id, fusion.timezone, fusion.config = PLANT_ID, TIMEZONE, {}
        fusion.get_energy_balance.return_value = usage_payload(OCTOBER, powers)
        market = price_client.from_config.return_value.__enter__.return_value
        market.get_range.return_value = [prices[SEPTEMBER]]
        run = retrieve_monthly_ev_cost(SEPTEMBER, now=NOW)
        self.assertIsNotNone(run.report)
        self.assertEqual(run.report.subtotal.change_eur, 0)
        self.assertIsNone(run.report.average_eur_per_kwh)
        self.assertEqual(run.issues, ())
        self.assertEqual(run.usage[-1].origin, "fetched")
        self.assertEqual(run.prices[0].origin, "fetched")
        self.assertEqual(run.prices[1].origin, "stored")
        fusion.get_energy_balance.assert_called_once_with(OCTOBER)
        market.get_range.assert_called_once_with(SEPTEMBER, SEPTEMBER)
        usage_repo.return_value.save_day.assert_not_called()
        price_repo.return_value.save_day.assert_not_called()


    def test_month_uses_and_shows_the_power_measured_in_the_two_previous_months(self):
        start = day_bounds(SEPTEMBER)[0]

        def powers(stamp):
            return (D("2.4"), 0) if (stamp - start) % timedelta(days=1) < timedelta(hours=2) else (D("0.2"), 0)

        usage, prices = (first | second for first, second in zip(snapshots(SEPTEMBER, powers), snapshots(OCTOBER, powers)))
        with patch.multiple("home_energy.billing.retrieval", EnergyBalanceRepository=lambda: MemoryRepository(usage.values()),
                            DayAheadPriceRepository=lambda: MemoryRepository(prices.values())):
            run = retrieve_monthly_ev_cost(OCTOBER, stored_only=True, now=NOW)
        report = run.report
        self.assertEqual(report.model.power_kw, D("2.2"))
        self.assertEnergyAlmostEqual(report.sessions[0].energy_kwh, D("4.4"))
        self.assertIn("EV power 2.200 kW | median of 30 clean stops from 2026-08-01 through 2026-09-30",
                      format_monthly_ev(run))
        page = _overview(report, "EV-laden", 1)
        self.assertIn("Laadvermogen 2,200 kW  ·  mediaan van 30 laadstops in augustus en september",
                      [text.get_text() for text in page.texts])


class MonthlyEVApiTests(unittest.TestCase):
    def setUp(self):
        repositories = patch.multiple("home_energy.billing.retrieval", EnergyBalanceRepository=DEFAULT,
                                      DayAheadPriceRepository=DEFAULT)
        mocked = repositories.start()
        self.addCleanup(repositories.stop)
        self.usage_repository = mocked["EnergyBalanceRepository"]
        self.price_repository = mocked["DayAheadPriceRepository"]
        self.client = TestClient(create_app(
            schema_initializer=lambda: None,
            monthly_ev_report_service=partial(retrieve_monthly_ev_cost, stored_only=True, now=NOW),
        ))
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def load(self, usage, prices):
        self.usage_repository.return_value.load_range.return_value = usage.values()
        self.price_repository.return_value.load_range.return_value = prices.values()

    def post_month(self, month, **options):
        return self.client.post(MONTHLY_PATH, json={"month": month, **options})

    def test_crossing_sessions_use_month_shares_and_preserve_dst_and_context(self):
        boundary = day_bounds(OCTOBER)[0]
        crossing_start, crossing_end = boundary - timedelta(minutes=110), boundary + QUARTER
        first_02 = day_bounds(date(2026, 10, 25))[0] + timedelta(hours=2)
        repeated_02 = first_02 + timedelta(hours=1)
        november = day_bounds(date(2026, 11, 1))[0]

        def powers(stamp):
            if crossing_start <= stamp < crossing_end or first_02 <= stamp < first_02 + timedelta(hours=2):
                return 3, 0
            if november - timedelta(hours=1) <= stamp < november + timedelta(hours=3):
                return 3, 4  # This charge uses surplus at zero attributed cost.
            return 0, 0

        def october_prices(stamp):
            if stamp < first_02:
                return D(120)
            return D(100) if stamp < repeated_02 else D(200)

        self.load(*snapshots(SEPTEMBER, powers))
        september = self.post_month("2026-09")
        self.assertEqual(september.status_code, 200)
        left, = september.json()["sessions"]

        self.load(*snapshots(OCTOBER, powers, october_prices))
        october = self.post_month("2026-10")
        self.assertEqual(october.status_code, 200)
        report = october.json()
        self.assertEqual(report["session_count"], 3)
        self.assertEqual(report["charging_kwh"], "7.017")
        right, autumn, last = report["sessions"]
        for side in (left, right):
            self.assertEqual(side["observed_start"], "2026-09-30T22:10:00+02:00")
            self.assertEqual(side["observed_end"], "2026-10-01T00:15:00+02:00")
        self.assertTrue(left["continues_into_next_month"])
        self.assertFalse(left["continues_from_previous_month"])
        self.assertTrue(right["continues_from_previous_month"])
        self.assertFalse(right["continues_into_next_month"])
        self.assertEqual((left["charging_kwh"], left["average_dynamic_eur_per_kwh"]), ("3.958", "0.1200"))
        self.assertEqual((right["charging_kwh"], right["average_dynamic_eur_per_kwh"]), ("0.540", "0.1410"))
        self.assertEqual(autumn["observed_start"], "2026-10-25T02:00:00+02:00")
        self.assertEqual(autumn["observed_end"], "2026-10-25T03:00:00+01:00")
        self.assertEqual(autumn["charging_kwh"], "4.318")
        self.assertEqual(autumn["average_dynamic_eur_per_kwh"], "0.1725")
        self.assertTrue(last["touches_context_end"])
        self.assertFalse(last["touches_context_start"])
        self.assertEqual(last["observed_end"], "2026-11-01T02:00:00+01:00")
        self.assertEqual(last["charging_kwh"], "2.159")
        self.assertEqual(last["average_dynamic_eur_per_kwh"], "0.0000")
        self.assertEqual(D(report["with_ev_eur_incl_vat"]) - D(report["without_ev_eur_incl_vat"]),
                         D(report["cost_eur_incl_vat"]))

        with patch('home_energy.billing.retrieval.calculate_monthly_ev_cost', wraps=calculate_monthly_ev_cost) as calculate:
            response = self.post_month('2026-10', include_pdf=True)
        calculate.assert_called_once()
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload.pop('pdf_filename'), 'ev-laden-2026-10.pdf')
        self.assertEqual(payload.pop('pdf_mime_type'), 'application/pdf')
        pdf = base64.b64decode(payload.pop('pdf'), validate=True)
        self.assertTrue(pdf.startswith(b'%PDF-'))
        self.assertEqual(len(re.findall(rb'/Type /Page\b', pdf)), 3)
        self.assertEqual(payload, report)

    def test_empty_month_and_incomplete_source_dates(self):
        usage, prices = snapshots(SEPTEMBER, lambda stamp: (0, 0))
        self.load(usage, prices)
        response = self.post_month("2026-09")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "status": "complete", "month": "2026-09", "timezone": "Europe/Brussels",
            "ev_model": {"version": MODEL_VERSION, "power_kw": "2.159", "method": "fixed_reference", "clean_stops": 0,
                         "measured_from": "2026-07-01", "measured_through": "2026-08-31",
                         "detection_threshold_kw": "2.159", "minimum_minutes": 120},
            "session_count": 0, "charging_kwh": "0.000", "cost_eur_incl_vat": "0.00",
            "with_ev_eur_incl_vat": "1.56", "without_ev_eur_incl_vat": "1.56",
            "average_eur_per_kwh_incl_vat": None, "sessions": [],
        })
        attached = self.post_month('2026-09', include_pdf=True).json()
        self.assertEqual(len(re.findall(rb'/Type /Page\b', base64.b64decode(attached['pdf']))), 1)

        del usage[OCTOBER]
        del prices[SEPTEMBER]
        response = self.post_month("2026-09", include_pdf=True)
        self.assertEqual(response.status_code, 503)
        error = response.json()
        self.assertEqual(error["status"], "error")
        self.assertEqual(error["code"], "incomplete_month")
        self.assertTrue(error["retryable"])
        self.assertNotIn('pdf', error)
        self.assertEqual(error["source_issues"], [
            {"source": "Market prices", "day": "2026-09-01"},
            {"source": "Usage context", "day": "2026-10-01"},
        ])

    def test_invalid_unfinished_and_unsupported_months_use_the_request_error(self):
        for month in (None, "2026-09-01", "2026-13", "0000-01", "2026-11", "2027-01"):
            with self.subTest(month=month):
                response = self.post_month(month)
                self.assertEqual(response.status_code, 422)
                self.assertEqual(response.json()["code"], "invalid_request")
                self.assertFalse(response.json()["retryable"])
        self.usage_repository.assert_not_called()
        self.price_repository.assert_not_called()
