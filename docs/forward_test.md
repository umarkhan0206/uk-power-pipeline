# Forward test

The backtest scored a year the model never trained on, but that year was already in the past
when the model was built. The forward test scores days that had not happened yet: each
forecast is committed to GitHub before 10:00 UK on the day before, and the commit time is the
proof. These rules were committed before the first forecast and are not changed afterwards.

## The model

Frozen on 29 November 2026 (`models/frozen/2026-11-29`), trained on every half hour from
1 October 2024 to 27 November 2026 with the backtest's settings and code (checked: retraining
two backtest months with the freeze code reproduces the published forecasts to the penny).
Five LightGBM models: the median and the 10, 25, 75 and 90% levels, not calibrated (as in
the headline). The model card records the fingerprint of every file; the live forecast refuses
a file that does not match.

## Each morning

`.github/workflows/live_forecast.yml` runs `python -m ukpower.live.forecast` twice each
morning and commits two files per run to `live/forecasts/<day>/`. Its first step only lets a
run go ahead between 09:05 and 10:00 UK time, however the run was started.

What starts it: GitHub's own scheduler never fired for this repository (not with its
timezone setting on 2 December 2026, nor in UTC every 15 minutes overnight to 3 December),
so the main trigger is external. cron-job.org calls GitHub's workflow_dispatch API at 09:20
and 09:47 UK time with mode "live", using a token that can only start workflows in this
repository. The UTC schedules stay in the workflow as a backup. The forward test starts with
the first forecast committed this way.

* `<run>.csv`: per half hour, the median the battery plans on, the five levels, the 28 day
  typical price and the battery plan (MWh, positive = sell)
* `<run>.json`: run and decision times, whether it was late, problems, the model card and
  code fingerprints, input ages, blank inputs, the LightGBM version

Inputs are requested as of the run time, never later, and built with the same code that
reproduces Gold exactly (`scripts/check_feature_parity.py`).

Why about 09:20 and 09:47: Elexon publishes the day ahead demand forecast in two parts, the main
issue (half hours 11 to 48) at about 08:45 UK (on 789 of 790 days, latest 09:02) and the first
ten half hours every 30 minutes. A run before about 09:05 is always skipped. The later run
sees the same issues the backtest used (the 09:46 update); the earlier one is a backup in
case the later one is delayed or fails.

## Rules for scoring

1. **The official forecast for a day** is the latest run that finished before 10:00 UK on the
   day before. Runs after 10:00 are kept but marked late and never scored.
2. **Skipped days** (a whole input missing) are reported as skipped, with the reason. They are
   not filled in and not scored as zero.
3. **The answer** is the newest settled price at scoring time, labelled with its run type.
   A day is provisional until its SF run exists and is rescored when later runs arrive. An
   exact £0.00 in the BM or II run is a placeholder (docs/data_sources.md) and is left out
   until a later run replaces it.
4. **Forecast accuracy:** mean absolute error of the median against the 28 day typical price,
   on the same half hours. **Ranges:** coverage of the 10 to 90% range and pinball loss.
5. **Money:** the battery's committed plan paid the settled price, against the typical price
   forecast and the fixed daily rule, with the backtest's battery (1 MW / 2 MWh, 88% round
   trip, £10 wear per MWh sold).
6. Results are reported every month, including the bad ones. The model is not retrained or
   adjusted during the test. Any change would start a new, separately reported forward test.

## Changes during the test

**28 December 2026: demand forecast source.** From 18 December Elexon's combined day ahead
demand endpoint returned a blank national demand, so 20 to 28 December (9 days) were skipped,
as rule 2 requires; 19 December was forecast with 10 of 48 national demand values blank, as
single blanks are allowed. The pipeline now reads the same forecasts from Elexon's NDF and
TSDF datasets. Before switching it was checked that both hold exactly the values the model
was trained on (12 past days, 0 MW difference), that both are published in time, and that the
switch cannot change a forecast: replaying 29 November from the same issues written both ways
gives identical forecasts in every half hour. The model, its settings and the scoring rules
did not change.

One input is not quite as in training. NESO now issues the national demand forecast for the
whole day every 30 minutes, so half hours 11 to 48 use an issue from about 09:43 UK where
training used one from about 08:45: a fresher forecast, still published before the decision.
The forecast age input is taken from the TSDF issue, which kept the old timing. The median
model, which the battery plans on, does not use that input at all (0 splits); the four range
models give it at most 0.47% of their gain.

## Practice runs

`python -m ukpower.live.forecast --practice` (and Run workflow by hand, which defaults to
practice) saves to `live/practice/`, which git ignores. Practice runs are never part of the forward test.
