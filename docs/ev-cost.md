# Monthly EV charging cost

The report estimates what EV charging added to one Europe/Brussels calendar month's electricity bill, including VAT. Capacity and the grid tariff cap are excluded.

## Method

1. **With EV.** Estimate grid import and injection per quarter from FusionSolar's five-minute power profile, calibrated to each day's import and injection totals.
2. **Without EV.** Remove the [detected charging load](ev-estimation.md) and keep the observed solar production and other demand. Battery energy saved this way covers later household demand, priced in the quarter when that import would have happened. Solar that would otherwise have been exported costs €0.
3. **Difference.** Price both scenarios with the same tariff and the same injection credit, and subtract.

The EV power is the [median of the clean stops in the two months before the billed month](ev-estimation.md#monthly-ev-power). The Discord summary, PDF, API and CLI all show the value and the number of stops behind it.

Prices are ENTSO-E day-ahead prices per quarter, joined on UTC instants:

| Direction | Rate before VAT in €/kWh, with `P` in €/MWh |
| --- | --- |
| Import | `(1.05 × P + 15) ÷ 1,000` |
| Injection | `(P − 15) ÷ 1,000` |

Import also carries certificates, distribution, excise and VAT. The tariff is in [`billing/tariff.py`](../src/home_energy/billing/tariff.py), one row per change, and covers full months from August 2026 through December 2027. Add the 2028 rates before reporting on later months.

### Example: 10 kWh from the grid in December 2026

At a day-ahead price of €150/MWh:

| Step | €/kWh | 10 kWh |
| --- | ---: | ---: |
| Dynamic price: `(1.05 × 150 + 15) ÷ 1,000` | 0.17250 | €1.73 |
| Certificates (GSC and WKK) | 0.01466 | €0.15 |
| Distribution | 0.05539 | €0.55 |
| Special excise | 0.04220 | €0.42 |
| VAT, 6% | 0.01709 | €0.17 |
| **Cost** | **0.30183** | **€3.02** |

A session adds this up for every quarter in which the car caused extra import.

### Rates before VAT

| 2026 rate | Value | Source |
| --- | --- | --- |
| Distribution | €0.0553885/kWh | [Fluvius Zenne-Dijle 2026](https://assets.vlaamsenutsregulator.be/2025-11/FZD%20-%202026%20-%20ELEK.pdf?VersionId=53MPAG7IanNZ1MVs6cwNO2bm2HLQHodC) |
| Data management, capacity, cap | €17.85/year, €0.15376/kW/day, €0.3276168/kWh | Same list |
| Special excise | €0.0460/kWh from August, €0.0422/kWh from November | Invoices |
| Certificates | GSC €0.01074/kWh, WKK €0.00392/kWh | Invoices |
| Subscription, welcome discount | €47.17/year, −€169.81/year | Invoices |

| 2027 rate, before VAT | Value | Source |
| --- | --- | --- |
| Distribution | €0.0585259/kWh | [Fluvius Zenne-Dijle 2027](https://www.vlaamsenutsregulator.be/elektriciteit-en-aardgas/nettarieven/hoeveel-bedragen-de-distributienettarieven), digital meter: 0.0285040 + 0.0283196 + 0.0017023 |
| Data management, capacity, cap | €18.48/year, €0.16126/kW/day, €0.3395/kWh | Same list |
| Special excise | €0.03920/kWh | [Law of 25 October 2026](https://emis.vito.be/sites/emis/files/legislation/91/2026/sb301026-1.pdf) |
| Certificates | €0.01466/kWh, carried over from 2026 | [EnergyVision December 2026 card](https://www.energyvision.be/sites/default/files/2026-11/EV-1226-GSDYN-nl.pdf); check the January card |

The welcome discount ends on 30 July 2027, after the first contract year.

A report needs every day of the month, the day before and the day after. Stored days are read first and missing days are fetched in memory. Incomplete data gives no estimate and lists the affected dates.

## How accurate is it?

**The pricing is confirmed by two invoices.** With the Mijn Fluvius quarter-hour readings, `cost` rebuilds the October 2026 bill to within €0.02. November was kept apart as a test: the tariff was fixed first, and the prediction was 0.1% above the bill. Almost all of that came from an estimated capacity peak, which the EV report leaves out.

| Part | Evidence | Error |
| --- | --- | --- |
| Tariff and formulas | October and November invoices | Below 0.1% |
| FusionSolar instead of the meter | Same two months, without capacity | Household total 1.2–1.3% low |
| EV power | [Spread of the charging stops](ev-estimation.md#results-and-stability) | About ±2% |
| Which load is the car | Not checked against the car or charger | Unknown |
| Charging blocks under two hours | Not counted | Cost too low when they occur |
| Capacity | Left out, needs a peak history without the car | Cost too low |

**Still open:** the first settlement (31 July through 30 September 2026) does not follow the contract formula. Its meter volumes match, but no tested price rule gives both billed energy amounts. October and November do follow the formula, so the calculator keeps it.

ENTSO-E can lack a day: on 29 December it returned no prices for 20 November 2026. A report then needs that day in the database already.

## Reading the PDF

The cost table itemizes the charges that change with imported kWh. **Overig** combines the rest, so the table still adds up to the household totals:

| In Overig | Effect of charging |
| --- | --- |
| Subscription, data management | None, fixed per day |
| Injection credit | None, kept equal in both columns |
| Welcome discount | Only when its cap applies, because the cap depends on the import charges |

To reconstruct the full household bill, run `ev-cost` or `cost`: both print every line separately. Pass `--billing-peak-kw` to include capacity and the grid tariff cap.

The appendix checks the detection. Each chart covers at least 24 hours around one session and shows the measured household consumption in five-minute steps, the detected charging and the detection threshold. Shading marks the energy of that session billed in this month; other sessions in view have an outline only. The month's first and last charts stop two hours outside the month, where the detection data ends. Days without any detected session appear only when they fall within a neighbouring chart.

## Monthly Discord workflow

[monthly-ev-cost.json](../deploy/n8n/monthly-ev-cost.json) runs at 08:00 on the 2nd for the previous month and sends a Dutch summary with a PDF to Discord. To send another month, set `test_month` in **Settings** (for example `2026-10`), click **Run manually**, and clear it again.

## Commands

```powershell
uv run --locked home-energy ev-cost 2026-10 --output outputs/ev-cost-2026-10
uv run --locked home-energy cost 2026-10
uv run --locked home-energy cost 2026-10 --meter-csv kwartiertotalen.csv --billing-peak-kw 5.5
```

To check an invoice, download **Kwartiertotalen** from Mijn Fluvius and pass it with `--meter-csv`. The invoice does not print the billed peak: divide its capacity amount by the number of days and by €0.15376.

`--stored-only` skips provider access. `ev-cost --output` writes the sessions, quarters and grid impacts as CSV.
