"""Tests for the robustness check's scoring, so its numbers mean the same as the backtest's."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from ukpower.config import BatterySettings, ForecastSettings

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "robustness_check.py"
spec = importlib.util.spec_from_file_location("robustness_check", SCRIPT)
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)


def one_day(prices: list[float]) -> pd.DataFrame:
    start = pd.Timestamp("2026-01-15", tz="UTC")
    return pd.DataFrame(
        {
            "settlement_date": pd.Timestamp("2026-01-15"),
            "start_time_utc": [start + pd.Timedelta(minutes=30 * p) for p in range(48)],
            "target_price": prices,
            "typical_28d": 50.0,
        }
    )


def test_a_flat_forecast_never_trades_so_earns_nothing() -> None:
    day = one_day([50.0] * 24 + [150.0] * 24)
    result = check.score_run(day, pd.Series(80.0, index=day.index), BatterySettings())
    assert result["profit"] == pytest.approx(0.0)
    assert result["mae"] == pytest.approx(50.0)
    assert result["half_hours"] == 48


def test_a_perfect_forecast_makes_money_on_a_cheap_then_dear_day() -> None:
    prices = [20.0] * 24 + [200.0] * 24
    day = one_day(prices)
    result = check.score_run(day, pd.Series(prices, index=day.index), BatterySettings())
    assert result["profit"] > 0
    assert result["mae"] == pytest.approx(0.0)


def test_a_day_with_a_missing_price_is_left_out_of_the_money() -> None:
    prices = [20.0] * 24 + [200.0] * 23 + [np.nan]
    day = one_day(prices)
    result = check.score_run(day, pd.Series(100.0, index=day.index), BatterySettings())
    assert result["profit"] == 0.0
    assert result["half_hours"] == 47


def test_with_seed_changes_only_the_seed() -> None:
    cfg = ForecastSettings()
    changed = check.with_seed(cfg, 7)
    assert changed.lightgbm.seed == 7
    assert changed.lightgbm.model_copy(update={"seed": cfg.lightgbm.seed}) == cfg.lightgbm
    assert cfg.lightgbm.seed == 42
