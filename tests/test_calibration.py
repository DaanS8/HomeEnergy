"""The monthly EV power follows recent clean stops without letting single stops dominate."""

import unittest
from datetime import date, datetime, timedelta
from decimal import Decimal

from home_energy.usage.calibration import calibrate, calibration_period
from home_energy.usage.ev import REFERENCE_POWER_KW
from home_energy.usage.report import EVUsageReportService
from service_helpers import MemoryRepository
from usage_helpers import ZONE, complete_source_days


NOVEMBER = date(2026, 11, 1)
FIRST_CHARGE = date(2026, 10, 5)


def charge(day, power):
    return f"{day} 02:00", f"{day} 04:00", power


class CalibrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Each drop is the load minus the 0.2 kW background; 5.0 is an outlier.
        powers = [2.3] * 5 + [2.4] + [2.6] * 4 + [5.0]
        loads = [charge(FIRST_CHARGE + timedelta(days=n), power) for n, power in enumerate(powers)]
        loads += [charge(date(2026, 8, 31), 3.0), charge(NOVEMBER, 3.0), charge(date(2026, 11, 2), 3.0)]
        cls.days = complete_source_days(first=date(2026, 8, 31), count=65, loads=loads)

    def test_power_is_the_median_of_clean_stops_in_the_two_previous_calendar_months(self):
        self.assertEqual(calibration_period(date(2027, 1, 15)), (date(2026, 11, 1), date(2026, 12, 31)))
        model = calibrate(date(2026, 11, 20), self.days)
        self.assertEqual((model.power_kw, model.clean_stops, model.calibrated), (Decimal("2.2"), 11, True))
        self.assertEqual((model.measured_from, model.measured_through), (date(2026, 9, 1), date(2026, 10, 31)))

    def test_missing_days_leave_out_their_stops_and_too_few_stops_use_the_reference(self):
        for removed, stops, power in ((1, 10, Decimal("2.3")), (2, 9, REFERENCE_POWER_KW)):
            with self.subTest(removed=removed):
                missing = {FIRST_CHARGE + timedelta(days=n) for n in range(removed)}
                model = calibrate(NOVEMBER, [day for day in self.days if day.day not in missing])
                self.assertEqual((model.clean_stops, model.power_kw), (stops, power))

    def test_daily_report_charges_at_the_months_power(self):
        service = EVUsageReportService(MemoryRepository(self.days), now=lambda: datetime(2026, 11, 4, tzinfo=ZONE))
        report = service(NOVEMBER)
        self.assertEqual(report.model.power_kw, Decimal("2.2"))
        self.assertEqual(report.usage.ev_total_kwh, Decimal("4.4"))


if __name__ == "__main__":
    unittest.main()
