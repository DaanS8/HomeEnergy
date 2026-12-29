"""The household's EnergyVision contract and Fluvius Zenne-Dijle grid rates, as dated rows.

A new rate, contract or home is a new row in TARIFFS. Sources are in docs/ev-cost.md.
"""

from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal as D


@dataclass(frozen=True)
class Tariff:
    """All rates before VAT, valid from `start` until the next row starts."""

    start: date
    import_multiplier: D
    import_markup_eur_per_mwh: D
    injection_deduction_eur_per_mwh: D
    gsc_eur_per_kwh: D
    wkk_eur_per_kwh: D
    annual_subscription_eur: D
    annual_discount_eur: D
    distribution_eur_per_kwh: D
    annual_data_management_eur: D
    capacity_eur_per_kw_day: D
    grid_cap_eur_per_kwh: D
    excise_eur_per_kwh: D
    energy_contribution_eur_per_kwh: D
    vat_rate: D

    def import_rate(self, price_eur_per_mwh: D) -> D:
        return (self.import_multiplier * price_eur_per_mwh + self.import_markup_eur_per_mwh) / 1000

    def export_rate(self, price_eur_per_mwh: D) -> D:
        return (price_eur_per_mwh - self.injection_deduction_eur_per_mwh) / 1000

    @property
    def import_linked_rate(self) -> D:
        """Charges per imported kWh on top of the dynamic price."""
        return (self.gsc_eur_per_kwh + self.wkk_eur_per_kwh + self.distribution_eur_per_kwh
                + self.excise_eur_per_kwh + self.energy_contribution_eur_per_kwh)


_JULY_2026 = Tariff(
    start=date(2026, 7, 31),
    import_multiplier=D("1.05"),
    import_markup_eur_per_mwh=D("15"),
    injection_deduction_eur_per_mwh=D("15"),
    gsc_eur_per_kwh=D("0.01074"),
    wkk_eur_per_kwh=D("0.00392"),
    annual_subscription_eur=D("47.17"),
    annual_discount_eur=D("169.81"),
    distribution_eur_per_kwh=D("0.0553885"),
    annual_data_management_eur=D("17.85"),
    capacity_eur_per_kw_day=D("0.15376"),
    grid_cap_eur_per_kwh=D("0.3276168"),
    excise_eur_per_kwh=D("0.04748"),
    energy_contribution_eur_per_kwh=D("0.0019261"),
    vat_rate=D("0.06"),
)
_AUGUST_2026 = replace(_JULY_2026, start=date(2026, 8, 1),
                       excise_eur_per_kwh=D("0.046"), energy_contribution_eur_per_kwh=D(0))
_NOVEMBER_2026 = replace(_AUGUST_2026, start=date(2026, 11, 1), excise_eur_per_kwh=D("0.0422"))
# Certificate costs carry over from the December 2026 card.
_JANUARY_2027 = replace(_NOVEMBER_2026, start=date(2027, 1, 1),
                        distribution_eur_per_kwh=D("0.0585259"), annual_data_management_eur=D("18.48"),
                        capacity_eur_per_kw_day=D("0.16126"), grid_cap_eur_per_kwh=D("0.3395"),
                        excise_eur_per_kwh=D("0.0392"))
# The welcome discount covers the first contract year.
_AFTER_DISCOUNT = replace(_JANUARY_2027, start=date(2027, 7, 31), annual_discount_eur=D(0))

TARIFFS = (_JULY_2026, _AUGUST_2026, _NOVEMBER_2026, _JANUARY_2027, _AFTER_DISCOUNT)
LAST_TARIFF_DAY = date(2027, 12, 31)


def tariff_on(day: date) -> Tariff:
    if not TARIFFS[0].start <= day <= LAST_TARIFF_DAY:
        raise ValueError(f"Tariffs are configured for {TARIFFS[0].start} through {LAST_TARIFF_DAY}.")
    return next(tariff for tariff in reversed(TARIFFS) if tariff.start <= day)


def estimated_import_price(price_eur_per_mwh: D, day: date) -> D:
    """Household EUR/kWh including VAT, without capacity, fixed costs or the welcome discount.

    Days outside the configured tariffs use the nearest one, so this is not a billing rate.
    """
    tariff = tariff_on(min(max(day, TARIFFS[0].start), LAST_TARIFF_DAY))
    return (tariff.import_rate(price_eur_per_mwh) + tariff.import_linked_rate) * (1 + tariff.vat_rate)
