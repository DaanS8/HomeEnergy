# EV charging power estimate

Reports measure the EV power again every month from recent charging stops. The reference investigation below shows how a stop measures that power.

## Monthly EV power

```text
EV power for month M = median(clean-stop drops in the two calendar months before M), rounded to 0.001 kW
```

- A clean stop follows [the method below](#how-we-estimate-the-power), applied to the charging blocks the reports detect. The median keeps a single odd stop from moving the result.
- The value holds for the whole month, so the daily reports add up to the monthly report.
- With fewer than 10 clean stops, reports use the reference of 2.159 kW and say so.
- Only stored days count. A missing day leaves out its own stops.

| Month | EV power | Clean stops |
| --- | ---: | ---: |
| September 2026 | 2.159 kW | reference, no earlier data |
| October 2026 | 2.178 kW | 11 |
| November 2026 | 2.159 kW | 26 |
| December 2026 | 2.134 kW | 29 |

[`ev/power.py`](../src/home_energy/ev/power.py) measures the power, and [`ev/detection.py`](../src/home_energy/ev/detection.py) holds the reference and the detection rule.

## Reference: 2.159 kW

The reference is the mean drop of **21 accepted charging stops** between 1 September and 23 October 2026: 53 complete days of five-minute total consumption (`usePower`) from FusionSolar. We treat the readings as kW, although the source does not confirm their unit.

Candidate stops end a period with consumption **>2.13 kW for ≥120 minutes**. Interruptions and missing readings split periods.

## How we estimate the power

We use stops because household activity makes charging starts less clear.

![Consumption around charging starts and stops, aligned without stretching time](images/ev-starts-and-endings.png)

*Each line is one candidate region, aligned at its start or stop. Both views show 120 minutes of charging and 60 minutes of surrounding consumption, without stretching time. The clearer stop drop is what we use to estimate EV power.*

Take **t=0** as the first interval below the threshold:

```text
before = mean(P at −15 and −10 minutes)
after  = mean(P at  +5 and +10 minutes)
drop   = before - after
EV power = mean(accepted drops), rounded to 0.001 kW
```

We skip the readings at −5 and 0 minutes because they may contain part of the charging stop. Assuming household consumption stays the same across the two clean windows, the difference estimates the load that switched off.

We keep a stop when both windows are complete and the period does not touch a gap in the data. The drop must be positive, the readings in each window must lie within **0.2 kW** of each other, and the drop must not exceed the 10th percentile of consumption in the period. Every accepted stop gets equal weight.

**21 of 28 candidate stops passed.** A rejected stop only says nothing about the power; the period still counts as charging.

![Twenty-one accepted charging stops give a mean EV power estimate of 2.159 kW](images/ev-ending-calibration.png)

*Each dot is the power drop at an accepted stop. The dashed line is their mean: 2.159 kW. The shaded band shows the 95% bootstrap interval for that mean, rather than variation between individual stops.*

## Results and stability

| Check | Result |
| --- | --- |
| Mean of 21 accepted stops | **2.159 kW** (unrounded: 2.1594762 kW) |
| 95% bootstrap interval for the mean | **2.1233–2.1947 kW** |
| Standard deviation between accepted stops | 0.0858 kW |
| Nighttime stops only (20 stops, midnight–08:00) | 2.1569 kW |
| Leave one accepted stop out | Means 2.1511–2.1669 kW |
| Window widths 10/15/20 minutes; one/two guarded samples | Means 2.1344–2.1608 kW; 17–21 accepted stops |
| Window spread limits 0.1/0.2/0.3 kW | Means 2.1529–2.1595 kW; 20–22 accepted stops |
| Candidate thresholds 2.0/2.1/2.13/2.159/2.2 kW | Means 2.1595–2.1600 kW; 21–22 accepted stops |

The bootstrap interval resamples whole stops 5,000 times. Window choice moves the estimate by up to 25 W, so window choice and household activity are real sources of uncertainty.

## Using the estimate

Detection requires consumption **>2.159 kW for ≥120 continuous minutes**. This threshold stays fixed, so the monthly power changes the height of an EV block and not when it starts or ends. We subtract no baseload. Each reading covers the following five-minute interval, so energy is `EV power × charging hours`, counting only the part inside the local day. At the reference power, the 53 target days give **28 regions, 236.750 hours and 511.143 kWh**.

The interval assumes independent stops that belong to the EV. Other appliances stopping, or household consumption changing at the same time, can affect the estimate. We have not confirmed whether source readings are instantaneous or averaged. The two-hour rule misses shorter sessions, and clean-stop selection may exclude sessions with different power. Charger logs are needed to check attribution and actual charging energy.

## Reproduce

The investigation code, its settings and every stop measurement were removed once the monthly measurement replaced them. They are in git at commit `b9f9cf3`: `src/home_energy/investigations/ev/` and `docs/data/`.
