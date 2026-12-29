# Chart style

Charts are calm, dark and technical. The data is always stronger than the grid and axes.

[`charts/style.py`](../src/home_energy/charts/style.py) holds the colors and defaults. Build charts with `build_line_chart()`, or inside `chart_style()`; never change global Matplotlib settings.

| Color role | Use |
| --- | --- |
| `primary`, blue | The data |
| `accent`, mint | The one thing to notice, such as EV charging |
| `muted`, slate | Context and comparison |
| `warning`, amber | Warning |
| `error`, coral | Failure, and expensive prices |

- Horizontal grid lines only. No spines, shadows, gradients or markers on dense series.
- Short sentence-case title, with the date, scope and totals in the subtitle.
- Draw measured intervals as steps, without smoothing. Missing readings stay gaps.
- Readable numbers: `14.6 kW`, `12:00`.

## Day charts

[`reports/day_charts.py`](../src/home_energy/reports/day_charts.py) draws both day charts. Their axes are fixed so days compare at a glance, and extend only when a value needs the room:

| Chart | Axis | Tick | Extends to |
| --- | --- | --- | --- |
| Price | 0 to 0.40 EUR/kWh | 0.10 | 0.05 beyond the highest price, and below 0 for a negative household price |
| Consumption | 0 to 5 kW | 1 | 1 kW above the highest reading |

Hours that occur twice in October show their UTC offset. The reference profile in the price chart is a supplied curve of unknown origin.
