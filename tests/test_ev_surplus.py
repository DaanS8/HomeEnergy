import unittest
from datetime import datetime, timezone
from decimal import Decimal as D

from home_energy.billing.ev_surplus import EVLoad, replay_ev_surplus
from home_energy.billing.grid import GridSample
from home_energy.usage.ev import SAMPLE_INTERVAL


START = datetime(2026, 10, 1, tzinfo=timezone.utc)


def stamp(index):
    return START + index * SAMPLE_INTERVAL


def sample(index, *, load=0, solar=0, charge=0, discharge=0, net=None, soc=None):
    load, solar, charge, discharge = (D(str(value)) for value in (load, solar, charge, discharge))
    if net is None:
        net = load + charge - solar - discharge
    return GridSample(stamp(index), load * 12, D(net), solar * 12, charge * 12, discharge * 12,
                      D(soc) if soc is not None else None)


class EVSurplusTests(unittest.TestCase):
    def test_grid_and_export_are_separate_impacts(self):
        rows = [sample(0, load=2, solar=1)]
        replay = replay_ev_surplus(rows, {stamp(0): EVLoad(1, D(2))})

        self.assertEqual([(row.additional_import_kwh, row.foregone_injection_kwh) for row in replay.impacts],
                         [(D(1), D(0)), (D(0), D(1))])
        self.assertTrue(all(row.start_at == row.origin_at == stamp(0) and row.block == 1 and not row.battery
                            for row in replay.impacts))
        self.assertEqual(replay.unresolved_source_kwh, {})

    def test_nightly_battery_energy_avoids_later_household_import_at_its_time(self):
        rows = [sample(0, load=2, discharge=1), sample(1, load=1, discharge=1),
                sample(2, load=1.5), sample(3, load=1)]
        replay = replay_ev_surplus(rows, {stamp(0): EVLoad(13, D(2))},
                                   other_ev_kwh={stamp(2): D(1)})

        self.assertEqual([(row.start_at, row.origin_at, row.block, row.additional_import_kwh, row.battery)
                          for row in replay.impacts],
                         [(stamp(0), stamp(0), 13, D(1), False), (stamp(2), stamp(0), 13, D('0.5'), True),
                          (stamp(3), stamp(0), 13, D('0.5'), True)])
        self.assertEqual(replay.unresolved_battery_kwh, {})

    def test_earlier_reserve_can_only_supply_spare_discharge_power(self):
        rows = [sample(0, load=1, discharge=1), sample(1, load=2, discharge=1),
                sample(2, load=2, discharge='0.5')]
        replay = replay_ev_surplus(rows, {stamp(0): EVLoad(1, D(1))})

        self.assertEqual([(row.start_at, row.additional_import_kwh) for row in replay.impacts],
                         [(stamp(2), D('0.5'))])
        self.assertEqual(replay.unresolved_battery_kwh, {1: D('0.5')})

    def test_grid_charging_prevents_simultaneous_discharge_of_saved_energy(self):
        rows = [sample(0, load=1, discharge=1), sample(1, load=1, solar='0.5', charge=1), sample(2, load=1)]
        replay = replay_ev_surplus(rows, {stamp(0): EVLoad(1, D(1))})

        impact, = replay.impacts
        self.assertEqual((impact.start_at, impact.additional_import_kwh, impact.battery), (stamp(2), D(1), True))

    def test_released_solar_can_reduce_grid_import_while_battery_is_charging(self):
        rows = [sample(0, load=2, solar=2, charge=1)]
        replay = replay_ev_surplus(rows, {stamp(0): EVLoad(1, D(2))})

        self.assertEqual([(row.additional_import_kwh, row.foregone_injection_kwh) for row in replay.impacts],
                         [(D(1), D(0)), (D(0), D(1))])

    def test_saved_battery_spills_during_observed_solar_charge_before_full(self):
        rows = [sample(0, load=1, discharge=1), sample(1, solar=1, charge=1),
                sample(2, solar=1), sample(3, solar=1), sample(4, solar=1), sample(5, load=1)]
        replay = replay_ev_surplus(rows, {stamp(0): EVLoad(2, D(1))})

        impact, = replay.impacts
        self.assertEqual((impact.start_at, impact.origin_at, impact.block, impact.foregone_injection_kwh),
                         (stamp(1), stamp(0), 2, D(1)))
        self.assertTrue(impact.battery)
        self.assertEqual(impact.additional_import_kwh, 0)
        self.assertEqual(replay.unresolved_battery_kwh, {})

    def test_would_be_solar_charge_meets_household_demand(self):
        rows = [sample(0, load=1, discharge=1), sample(1, load=1, solar=1),
                sample(2, solar=1, charge=1), sample(3, load=1)]
        replay = replay_ev_surplus(rows, {stamp(1): EVLoad(1, D(1))})

        impact, = replay.impacts
        self.assertEqual((impact.start_at, impact.origin_at, impact.additional_import_kwh),
                         (stamp(3), stamp(1), D(1)))
        self.assertTrue(impact.battery)
        self.assertEqual(replay.unresolved_source_kwh, {})

    def test_full_battery_makes_pv_export_direct(self):
        rows = [sample(0, load=1, solar=1, soc=100), sample(1, solar=1, charge=1)]
        replay = replay_ev_surplus(rows, {stamp(0): EVLoad(1, D(1))})

        impact, = replay.impacts
        self.assertEqual((impact.start_at, impact.foregone_injection_kwh, impact.battery), (stamp(0), D(1), False))

    def test_meter_and_solar_without_headroom_evidence_remain_unresolved(self):
        rows = [sample(0, load=1, net=0), sample(1, solar=1, charge=1), sample(2, load=1, solar=1)]
        replay = replay_ev_surplus(rows, {stamp(0): EVLoad(1, D(1)), stamp(2): EVLoad(2, D(1))})

        self.assertEqual(replay.impacts, ())
        self.assertEqual(replay.unresolved_source_kwh, {1: D(1), 2: D(1)})

    def test_stored_energy_keeps_its_owner_when_another_session_starts(self):
        rows = [sample(0, load=1, discharge=1), sample(1, load=1, discharge=1), sample(2, load=1.5)]
        replay = replay_ev_surplus(rows, {stamp(0): EVLoad(1, D(1)), stamp(1): EVLoad(2, D(1))})

        impact, = replay.impacts
        self.assertEqual((impact.start_at, impact.origin_at, impact.block, impact.additional_import_kwh),
                         (stamp(2), stamp(0), 1, D(1)))
        self.assertEqual(replay.unresolved_battery_kwh, {2: D(1)})


if __name__ == '__main__':
    unittest.main()
