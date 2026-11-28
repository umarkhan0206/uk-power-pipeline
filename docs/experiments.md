# Forecasting experiments

Every model variant tried, why, and how it scored. All variants use the same walk forward
test: 13 monthly folds, October 2025 to 14 October 2026, retrained at the start of each
month, newest training day = decision day minus 2. All are scored on the same
17,938 half hours (98.6% of 18,192). Scores in £/MWh.

Target: the settled price (`target_price`). Settings were fixed in `config/settings.yaml`
before any LightGBM result was seen, and have not been changed since.

## Baselines (the bar)

| Method | MAE | RMSE |
|---|---|---|
| Same half hour 7 days ago (3 days ago if masked) | 44.53 | 63.36 |
| Same half hour 3 days ago | 45.18 | 64.42 |
| Typical price: median for UK time of day and weekday/weekend, last 28 known days | 33.30 | 47.20 |

## Variant 1: LightGBM direct

LightGBM (median objective) on 36 features, forecasting the price itself.

**Result:** MAE 32.87, RMSE 45.25. Beat the bar by 1.3%, but won only 7 of 13 months
and lost every month from July 2026.

**Diagnosis:** the average price rose from about £76 (October to December 2025) to
£130 to £138 (August to October 2026). The model's median forecast stayed at £84 to £107,
so it was too low by £34 to £40 from August. None of the features explain the overall
level, so a model trained on mostly cheaper history stays anchored to it. The baseline
follows the level because it only uses the last 28 days.

## Variant 2: LightGBM residual

Same model and settings, but it forecasts the distance from the 28 day typical price
(with that price added as a feature), and the forecast is typical price plus correction.
The baseline sets the level; LightGBM corrects the shape. Designed after seeing variant 1's
test results, based on the diagnosis above.

**Result:** MAE 30.22 (9.2% better than the bar), RMSE 41.60 (11.9% better).
Beat the bar in 11 of 13 months (lost November 2025 by £0.48 and May 2026 by £2.35).
Largest gains in the drifting months: September 2026 £44.60 vs £52.72.
Most used features after the typical price: wind forecast, then demand forecasts.
## Variant 3: ranges (quantile LightGBM on the residual set up)

Four more models per month at the 10, 25, 75 and 90% levels; the variant 2 median model
is the 50% level. Each half hour's five levels are sorted so they never cross
(needed on 1,646 of 18,192 half hours). Range baseline: the 10 to 90% levels of the same
28 day window as the typical price. Scored on 18,192 half hours.

| | Typical | LightGBM | Ideal |
|---|---|---|---|
| Inside the 10 to 90% band | 67.8% | 73.2% | 80% |
| Below the 10% line | 14.4% | 10.7% | 10% |
| Above the 90% line | 17.9% | 16.1% | 10% |
| Band width | £82.83 | £81.64 | |
| Pinball (average of 5 levels) | 12.00 | 10.56 | |

**Result:** narrower and better than the baseline (pinball 12% better), with a well
calibrated lower edge. But the band is too narrow on the upside: the price exceeds the
90% line 16.1% of the time, and in volatile months coverage falls to 52% (March 2026)
and 60% (September 2026). Quantile models are unstable (trees from 9 to 2,137).

## Variant 4: monthly calibration of the ranges

Each quantile model's practice run (trained without the last 28 training days) measures
its errors on those days; each level is shifted by the matching percentile of those errors
for the whole coming month. The test month is never used. Median unchanged.

| | LightGBM | Calibrated | Ideal |
|---|---|---|---|
| Inside the 10 to 90% band | 73.2% | 75.4% | 80% |
| Below the 90% line | 83.9% | 86.2% | 90% |
| Band width | £81.64 | £87.62 | |
| Pinball | 10.56 | 10.58 | |

**Result:** coverage improves by 2.3 points, but the band is 7% wider and pinball is
unchanged, so this is a trade of width for coverage, not a better range. Month by month
it helps after volatile spells (October 2026 88.4%, from 70.5%) and hurts after calm ones
(March 2026 44.8%, from 52.1%): a monthly shift reacts too slowly to changes in volatility.
**Not adopted as the headline.** Candidates: a daily adaptive calibration, and new
information about the market level (Elexon market index price).

## Variant 5: market index price (MID) features

New source `elexon_market_index` (APX traded price; no trades means missing). Three new
Gold features, all from days up to D-2 (about 10 hours before the 10:00 decision on D-1):
`mid_lag2` (same half hour), `mid_7d_mean` (level, D-8 to D-2, blank if under 300 traded
half hours) and `mid_7d_profile` (median for the UK time of day, same days). The model
settings are unchanged; all LightGBM models now see 40 features. Baselines unchanged.

| | Before MID | With MID |
|---|---|---|
| LightGBM direct, MAE | 32.87 | 30.79 |
| LightGBM residual, MAE | 30.22 | 29.83 |
| LightGBM residual, RMSE | 41.60 | 41.25 |
| Ranges: pinball | 10.56 | 10.33 |
| Ranges: inside 10 to 90% | 73.15% | 72.92% |
| Ranges: band width | £81.64 | £80.17 |

**Result:** MID carries the price level: the direct model improved by 6.3%, and its worst
month (October 2026) by £10.58. The residual model, which already took the level from the
28 day typical price, improved by 1.3%. Best model now: MAE 29.83 (10.4% better than the
bar), RMSE 41.25 (12.6% better), pinball 10.33 (13.9% better than the range baseline),
winning 11 of 13 months. `mid_7d_mean` ranks 4th by gain. Upside coverage is still too low.
Adding the most promising missing information gained about 1%, which suggests the residual
model is close to what is knowable at 10:00 the day before for this price.

# Battery backtest

A simulated 1 MW / 2 MWh battery (88% round trip, at most 2 cycles a day, £10 wear per MWh
discharged, empty at the start and end of every day). Every day at 10:00 it plans tomorrow's
48 half hours from a forecast (a mixed integer program: never charging and discharging at
once), the plan is locked, and it is paid the settled imbalance price. 379 days,
1 October 2025 to 14 October 2026, the same walk forward forecasts as `docs/experiments.md`.

| Strategy | Profit | Share of perfect foresight | Without the 5 best days | Losing days |
|---|---|---|---|---|
| Perfect foresight (ceiling) | £94,413 | 100% | 100% | 0 |
| LightGBM residual forecast | £28,965 | 30.7% | 29.6% | 108 |
| Typical price (28 days) | £21,019 | 22.3% | 21.2% | 136 |
| Fixed rule (charge 02:00 to 04:00, discharge 17:00 to 19:00 UK) | £10,638 | 11.3% | 10.5% | 139 |
| Same half hour 7 days ago | £79 | 0.1% | negative | 217 |

**Result:** the LightGBM forecast earned 38% more than the best simple forecast and
2.7 times the fixed rule, and beat the typical price forecast in 12 of 13 months.
The ranking holds without the 5 best days.

**Findings:** the 7 days ago forecast is only 34% worse on MAE than the typical price, but
earns almost nothing: single past days carry random spikes that send the battery the wrong
way. The fixed rule is competitive in winter (it beat LightGBM in October 2025, December
and February), when the evening peak is reliable, and loses money in May and July.

**Limits:** imbalance price only (no day ahead, intraday or grid service revenue), the plan
is not adjusted during the day, no fees or network charges, and the battery is assumed too
small to move prices. Perfect foresight is unreachable at 10:00 the day before, so the
comparison that matters is against the alternatives. The settled price is used for payment;
the newest days may still be revised slightly.

Run: `python -m ukpower.backtest.run` (after `python -m ukpower.forecast.evaluate`).

## Robustness checks

Two questions about the LightGBM residual model, checked after the results above and
changing nothing in them. All runs are scored on the same 18,192 test half hours (every half
hour with a settled price, as on the dashboard; the tables above use the 17,938 where every
method has a forecast) with the same battery.

**1. Is the published run a lucky one?** Same data and settings, only LightGBM's random seed
changes. Seed 42 was fixed before any result was seen.

| Seed | MAE (£/MWh) | Battery profit |
|---|---|---|
| 42 (published) | 29.78 | £28,965 |
| 1 | 29.86 | £29,153 |
| 2 | 29.61 | £28,906 |
| 3 | 29.74 | £29,650 |
| 4 | 29.61 | £29,113 |
| 5 | 29.78 | £28,491 |

Seed 42 sits in the middle. Across seeds the forecast is 10.3% to 11.0% better than the
typical price (MAE 33.28 on these half hours) and earns 36% to 41% more (£21,019).
Run to run wobble alone moves profit by up to £1,160.

**2. Did the typical price use prices that were not final yet?** The 28 day typical price
for day D uses settled prices from D-30 to D-3. At 10:00 on D-1 the newest of those days had
not been through every settlement run, but the backtest used their latest values. The
pessimistic version builds the typical price from the feed price only, which was out at the
time, and ignores settlement runs that had already arrived. The truth lies between the two.

| Typical price built from | MAE (£/MWh) | Battery profit | Typical price forecast's own profit |
|---|---|---|---|
| Settled prices (published) | 29.78 | £28,965 | £21,019 |
| Feed price only | 29.85 | £28,400 | £21,236 |

The typical price differs by more than 1p in 7.8% of test half hours, by £0.27 on average.
The pessimistic version costs £565, less than the seed to seed range above, and its gain
over its own typical price forecast is 34%.

**Conclusion:** "about 10% more accurate" holds in every run. The money gain is 34% to 41%
across these checks; 38% is the pre-registered run. Nothing in the headline changes.

Run: `python scripts/robustness_check.py` (about 5 minutes).

## Notes

- The newest training targets are today's settled view, which in real life would not
  all have existed yet (see `docs/data_sources.md`); the 2 day gap limits this.
- Next: quantile forecasts (ranges) on top of variant 2, for the battery backtest.