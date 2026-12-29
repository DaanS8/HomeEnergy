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

Import also carries certificates, distribution, excise and VAT. The tariff is in [`billing/calculation.py`](../src/home_energy/billing/calculation.py) and covers full months from August 2026 through December 2027. Add the 2028 rates before reporting on later months.

| 2027 rate, before VAT | Value | Source |
| --- | --- | --- |
| Distribution | €0.0585259/kWh | [Fluvius Zenne-Dijle 2027](https://www.vlaamsenutsregulator.be/elektriciteit-en-aardgas/nettarieven/hoeveel-bedragen-de-distributienettarieven), digital meter: 0.0285040 + 0.0283196 + 0.0017023 |
| Data management, capacity, cap | €18.48/year, €58.8595217/kW/year, €0.3395/kWh | Same list |
| Special excise | €0.03920/kWh | [Law of 25 October 2026](https://emis.vito.be/sites/emis/files/legislation/91/2026/sb301026-1.pdf) |
| Certificates | €0.0146643/kWh | [EnergyVision December 2026 card](https://www.energyvision.be/sites/default/files/2026-11/EV-1226-GSDYN-nl.pdf); check the January card |

The welcome discount ends on 30 July 2027, after the first contract year.

A report needs every day of the month, the day before and the day after. Stored days are read first and missing days are fetched in memory. Incomplete data gives no estimate and lists the affected dates.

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

[n8n-ev-report.json](../deploy/n8n/n8n-ev-report.json) runs at 08:00 on the 2nd for the previous month and sends a Dutch summary with a PDF to `admin`. To send another month, set `test_month` in **Settings** (for example `2026-10`), click **Run manually**, and clear it again.

## Commands

```powershell
uv run --locked home-energy ev-cost 2026-10 --output outputs/ev-cost-2026-10
uv run --locked home-energy cost 2026-10
```

`--stored-only` skips provider access. `ev-cost --output` writes the sessions, quarters and grid impacts as CSV.
