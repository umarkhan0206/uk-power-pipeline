"""How stable is the headline result? Two checks on the LightGBM residual model.

1. Seeds: the same data and settings, only LightGBM's random seed changes. The published
   run is seed 42, fixed before any result was seen. The spread shows the run to run wobble.
2. Typical price from the feed only: the 28 day typical price normally uses settled prices,
   but at 10:00 on D-1 the newest days in its window had not been through every settlement
   run yet. Building it from the feed price (out at the time) is the pessimistic version.

Every run is scored on the same test half hours, with the same battery as the backtest.
Takes about 5 minutes.

Run (needs data/gold/price_features.parquet):
    python scripts/robustness_check.py
"""

from __future__ import annotations

import logging
import sys

import numpy as np
import pandas as pd

from ukpower.backtest.battery import plan_day, profit
from ukpower.backtest.strategies import filled_forecast
from ukpower.config import BatterySettings, ForecastSettings, load_settings
from ukpower.forecast.baselines import profile_forecast
from ukpower.forecast.data import TARGET, load_gold
from ukpower.forecast.evaluate import PROFILE, run_lightgbm
from ukpower.forecast.splits import Fold, monthly_folds, split

PUBLISHED_SEED = 42
OTHER_SEEDS = [1, 2, 3, 4, 5]


def with_profile(gold: pd.DataFrame, source: pd.Series, cfg: ForecastSettings) -> pd.DataFrame:
    """Gold with the typical price built from `source` in place of the settled price.

    Only the profile sees `source`; the target the model learns stays the settled price.
    """
    history = gold.assign(**{TARGET: source})
    profile = profile_forecast(history, gold, cfg.label_gap_days, cfg.profile_days)
    return gold.assign(**{PROFILE: profile})


def score_run(test: pd.DataFrame, forecast: pd.Series, battery: BatterySettings) -> dict:
    """Average absolute error and battery profit, the same way the backtest computes them."""
    scored = test.assign(lgbm=forecast)
    usable = scored[[TARGET, PROFILE, "lgbm"]].notna().all(axis=1)
    money = 0.0
    for _, day in scored.sort_values("start_time_utc").groupby("settlement_date"):
        actual = day[TARGET].to_numpy(dtype=float)
        if np.isnan(actual).any():
            continue
        planned, _ = filled_forecast(day, "lgbm", PROFILE)
        money += profit(plan_day(planned, battery), actual, battery)
    fair = scored[usable]
    return {
        "half_hours": int(usable.sum()),
        "mae": float((fair[TARGET] - fair["lgbm"]).abs().mean()),
        "profit": money,
    }


def run_once(
    frame: pd.DataFrame, folds: list[Fold], cfg: ForecastSettings, battery: BatterySettings
) -> dict:
    """Walk forward the residual model once and score it."""
    forecast, *_ = run_lightgbm(frame, folds, cfg, "residual")
    test = pd.concat([split(frame, fold)[1] for fold in folds])
    return score_run(test, forecast, battery)


def with_seed(cfg: ForecastSettings, seed: int) -> ForecastSettings:
    """The same forecast settings with a different LightGBM seed."""
    return cfg.model_copy(update={"lightgbm": cfg.lightgbm.model_copy(update={"seed": seed})})


def main() -> int:
    logging.basicConfig(level=logging.WARNING)
    settings = load_settings()
    cfg, battery = settings.forecast, settings.backtest.battery
    gold = load_gold(settings.gold_path)
    folds = monthly_folds(
        gold["settlement_date"].min().date(),
        gold["settlement_date"].max().date(),
        cfg.test_start,
        cfg.label_gap_days,
    )
    settled = with_profile(gold, gold[TARGET], cfg)
    feed = with_profile(gold, gold["feed_price"].fillna(gold[TARGET]), cfg)
    changed = (settled[PROFILE] - feed[PROFILE]).abs()
    test_rows = pd.concat([split(settled, fold)[1] for fold in folds]).index

    runs = []
    for seed in [PUBLISHED_SEED, *OTHER_SEEDS]:
        result = run_once(settled, folds, with_seed(cfg, seed), battery)
        runs.append({"run": f"seed {seed}", **result})
        print(f"seed {seed} done", flush=True)
    result = run_once(feed, folds, with_seed(cfg, PUBLISHED_SEED), battery)
    runs.append({"run": f"feed only profile, seed {PUBLISHED_SEED}", **result})

    table = pd.DataFrame(runs).set_index("run")
    seeds = table.iloc[: 1 + len(OTHER_SEEDS)]
    print(
        f"\nTypical price, settled vs feed only: differs by more than 1p in "
        f"{100 * (changed[test_rows] > 0.01).mean():.1f}% of test half hours, "
        f"by £{changed[test_rows].mean():.2f} on average"
    )
    print("\n" + table.round({"mae": 2, "profit": 0}).to_string())
    print(
        f"\nSeeds: MAE £{seeds['mae'].min():.2f} to £{seeds['mae'].max():.2f}, "
        f"profit £{seeds['profit'].min():,.0f} to £{seeds['profit'].max():,.0f} "
        f"(range £{seeds['profit'].max() - seeds['profit'].min():,.0f})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
