# Architecture

The structure follows the data. Two providers give one immutable snapshot per day; everything else is computed from those snapshots on request.

```text
FusionSolar ─> usage   ─┐
                        ├─> billing ─> ev ─> reports ─> api ─> n8n ─> Discord
ENTSO-E     ─> prices  ─┘                           └─> cli
```

## The data

| Layer | Main types | Stored | Package |
| --- | --- | --- | --- |
| Facts | `EnergyBalanceDay` (five-minute samples and daily totals), `DayAheadPriceDay` (price intervals) | PostgreSQL, one immutable snapshot per day | `usage/`, `prices/` |
| Contract | `Tariff`: one row per date from which rates change | [`billing/tariff.py`](../src/home_energy/billing/tariff.py) | `billing/` |
| Bill | `GridQuarter` (kWh in and out per quarter) × price × tariff → `CostLine` | No | `billing/` |
| EV | `EVBlock` per day, `MonthlyEVReport` per month | No | `ev/` |
| Reports | JSON, text, PNG and PDF | No | `reports/` |

Nothing derived is stored, so a better method or a corrected rate applies to every past day without a migration.

**Each package imports only the layers below it**; `usage/` and `prices/` do not know each other. EV charging sits on top: the facts and the bill work without it. [`test_structure.py`](../tests/test_structure.py) checks this.

## Map

```text
src/home_energy/
├── home.py            This home: plant, market, timezone, EV or not
├── days.py            Brussels days as UTC instants, date ranges, months
├── filling.py         Fetch missing days one by one; a failed range can resume
├── usage/             Consumption facts
│   ├── fusionsolar.py, auth.py    Provider requests and login
│   ├── energy_balance.py          Provider payload to snapshot
│   └── consumption.py             Complete readings and the daily total
├── prices/            Price facts
│   ├── entsoe.py                  Provider requests to snapshot
│   └── analysis.py                High-price ranges
│                      Both have models.py, ingestion.py and repository.py
├── billing/
│   ├── tariff.py                  Dated rates
│   ├── grid.py, meter.py          Grid quarters from FusionSolar or a Fluvius export
│   ├── bill.py                    Quarters, prices and tariff to bill lines
│   └── sources.py                 Load stored days, fetch missing ones in memory
├── ev/
│   ├── detection.py, power.py     Which load is the car, and how strong it is
│   ├── surplus.py                 What the battery would have done without the car
│   └── cost.py, retrieval.py      The month's bill with and without the car
├── reports/           Day-ahead, daily usage and monthly EV reports with their charts
├── charts/            Chart style and rendering, no energy knowledge
├── database/          Connection and schema
├── api/, cli.py       The two ways in
deploy/n8n/            Schedules, retries and Discord messages
```

## Where a change goes

| Change | Place |
| --- | --- |
| New rate, contract or grid operator | A row in `billing/tariff.py`, with its source in [ev-cost.md](ev-cost.md) |
| Another inverter or meter | An adapter in `usage/` that returns an `EnergyBalanceDay` |
| Another price source | An adapter in `prices/` that returns a `DayAheadPriceDay` |
| Another large load to explain, such as a heat pump | A package beside `ev/` |
| A new report | A module in `reports/`, a route in `api/` and a workflow in `deploy/n8n/` |

## Moving house

1. In `home.py`, set the new `PLANT_ID`. Old days stay in the database under the old plant.
2. Without EV charging, set `HAS_EV = False` and delete `deploy/n8n/monthly-ev-cost.json`. The daily report then shows consumption only and needs no adjacent days, and the monthly EV endpoint disappears. Delete the workflow in n8n by hand.
3. Replace the rows in `billing/tariff.py`.
4. With EV charging, measure the reference power and threshold in `ev/detection.py` again. They belong to this car and charger.

## Rules

- Days are Europe/Brussels and last 23, 24 or 25 hours. Joins use UTC instants.
- Power is kW, energy kWh, market prices EUR/MWh. Money and energy are `Decimal`, and strings in JSON.
- A day is stored only when complete, in one transaction, and never changes.
- Daily and price reports read back what was stored, also when another request stored it first.
- The cost commands and the monthly report fetch missing days in memory and store nothing.
