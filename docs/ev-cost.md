# Monthly EV charging cost

The report estimates what EV charging added to one Europe/Brussels calendar month's electricity bill, including VAT. Capacity and the grid tariff cap are excluded.

## Method

1. **With EV.** Estimate grid import and injection per quarter from FusionSolar's five-minute power profile, calibrated to each day's import and injection totals.
2. **Without EV.** Remove the [detected charging load](ev-estimation.md) and keep the observed solar production and other demand. Battery energy saved this way covers later household demand, priced in the quarter when that import would have happened. Solar that would otherwise have been exported costs €0.
3. **Difference.** Price both scenarios with the same tariff and the same injection credit, and subtract.

Prices are ENTSO-E day-ahead prices per quarter, joined on UTC instants:

| Direction | Rate before VAT in €/kWh, with `P` in €/MWh |
| --- | --- |
| Import | `(1.05 × P + 15) ÷ 1,000` |
| Injection | `(P − 15) ÷ 1,000` |

Import also carries certificates, distribution, excise and VAT. The tariff is in [`billing/calculation.py`](../src/home_energy/billing/calculation.py) and covers full months from August through December 2026. Add the next tariff before reporting on later months.

A report needs every day of the month, the day before and the day after. Stored days are read first and missing days are fetched in memory. Incomplete data gives no estimate and lists the affected dates.

## Monthly Discord workflow

[n8n-ev-report.json](../deploy/n8n/n8n-ev-report.json) runs at 08:00 on the 2nd for the previous month and sends a Dutch summary with a PDF to `admin`. To send another month, set `test_month` in **Settings** (for example `2026-10`), click **Run manually**, and clear it again.

## Commands

```powershell
uv run --locked home-energy ev-cost 2026-10 --output outputs/ev-cost-2026-10
uv run --locked home-energy cost 2026-10
```

`--stored-only` skips provider access. `ev-cost --output` writes the sessions, quarters and grid impacts as CSV.
