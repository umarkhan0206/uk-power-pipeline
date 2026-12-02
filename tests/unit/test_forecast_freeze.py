"""Freezing the model: which labels it learns from, and how it is saved."""

from __future__ import annotations

import hashlib
import json
from datetime import date
from pathlib import Path

import lightgbm as lgb
import numpy as np
import pandas as pd
import pytest

from ukpower.config import ForecastSettings
from ukpower.forecast import freeze
from ukpower.forecast.evaluate import PROFILE
from ukpower.forecast.models import FittedModel


def settled(rows: list[tuple[str, int, str, float, str]]) -> pd.DataFrame:
    """(day, period, run, price, fetched) -> raw settled price records."""
    return pd.DataFrame(
        {
            "settlementDate": [r[0] for r in rows],
            "settlementPeriod": [r[1] for r in rows],
            "runType": [r[2] for r in rows],
            "systemSellPrice": [r[3] for r in rows],
            "_fetched_at": pd.to_datetime([r[4] for r in rows], utc=True),
        }
    )


def test_labels_take_the_newest_download() -> None:
    raw = settled(
        [
            ("2026-10-20", 47, "II", 0.0, "2026-11-01"),
            ("2026-10-20", 47, "SF", 150.5, "2026-11-29"),
        ]
    )
    labels, zeros = freeze.settled_labels(raw)
    assert labels["target_price"].tolist() == [150.5]
    assert labels["target_run_type"].tolist() == ["SF"] and zeros == 0


def test_an_exact_zero_from_an_early_run_is_blank_but_a_settled_zero_is_kept() -> None:
    raw = settled(
        [
            ("2026-10-20", 1, "II", 0.0, "2026-11-01"),
            ("2026-10-20", 2, "BM", 0.0, "2026-11-01"),
            ("2026-10-20", 3, "SF", 0.0, "2026-11-01"),
            ("2026-10-20", 4, "II", 0.01, "2026-11-01"),
        ]
    )
    labels, zeros = freeze.settled_labels(raw)
    prices = labels.set_index("settlement_period")["target_price"]
    assert np.isnan(prices[1]) and np.isnan(prices[2])
    assert prices[3] == 0.0 and prices[4] == 0.01 and zeros == 2


def test_model_features_put_the_typical_price_last_and_never_the_answer() -> None:
    frame = pd.DataFrame(
        columns=["settlement_date", "settlement_period", "start_time_utc", "decision_time_utc",
                 "a", PROFILE, "b", "target_price", "target_run_type"]
    )  # fmt: skip
    assert freeze.model_features(frame) == ["a", "b", PROFILE]


def tiny_model(features: list[str]) -> FittedModel:
    rng = np.random.default_rng(0)
    x = pd.DataFrame(rng.normal(size=(200, len(features))), columns=features)
    booster = lgb.train(
        {"objective": "l1", "verbose": -1, "seed": 1},
        lgb.Dataset(x, x[features[0]] * 2),
        num_boost_round=5,
    )
    return FittedModel(booster, features, 5, np.zeros(1))


def test_save_writes_models_and_a_card_and_never_overwrites(tmp_path: Path) -> None:
    features = ["a", PROFILE]
    models = [freeze.FrozenModel("lgbm_q50", 0.5, tiny_model(features))]
    frame = pd.DataFrame(
        {
            "settlement_date": pd.to_datetime(["2026-01-01", "2026-01-02"]),
            "target_price": [10.0, np.nan],
            PROFILE: [9.0, 9.0],
        }
    )
    data = freeze.TrainingData(frame=frame, placeholder_zeros=1, run_types={"RF": 2})
    folder = tmp_path / "2026-11-29"
    freeze.save(models, data, ForecastSettings(), date(2026, 11, 29), date(2026, 11, 27), folder)

    card = json.loads((folder / "model_card.json").read_text(encoding="utf-8"))
    assert card["features"] == features
    assert card["training"]["half_hours_learned_from"] == 1
    assert card["training"]["placeholder_zeros_blanked"] == 1
    assert card["models"]["lgbm_q50"]["trees"] == 5
    reloaded = lgb.Booster(model_file=str(folder / "lgbm_q50.txt"))
    assert reloaded.feature_name() == features
    with pytest.raises(FileExistsError):
        freeze.save(models, data, ForecastSettings(), date(2026, 11, 29), date(2026, 11, 27),
                    folder)  # fmt: skip


def test_saved_files_use_linux_line_endings_so_fingerprints_match_git(tmp_path: Path) -> None:
    features = ["a", PROFILE]
    models = [freeze.FrozenModel("lgbm_q50", 0.5, tiny_model(features))]
    frame = pd.DataFrame(
        {"settlement_date": pd.to_datetime(["2026-01-01"]), "target_price": [1.0], PROFILE: [1.0]}
    )
    data = freeze.TrainingData(frame=frame, placeholder_zeros=0, run_types={})
    folder = freeze.save(
        models, data, ForecastSettings(), date(2026, 11, 29), date(2026, 11, 27), tmp_path / "f"
    )
    model_bytes = (folder / "lgbm_q50.txt").read_bytes()
    card = json.loads((folder / "model_card.json").read_text(encoding="utf-8"))
    assert b"\r" not in model_bytes and b"\r" not in (folder / "model_card.json").read_bytes()
    assert card["models"]["lgbm_q50"]["sha256"] == hashlib.sha256(model_bytes).hexdigest()


def test_the_code_changed_flag_only_looks_at_code_and_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []

    def fake_git(*args: str) -> str:
        calls.append(args)
        return ""

    monkeypatch.setattr(freeze, "git_output", fake_git)
    models = [freeze.FrozenModel("lgbm_q50", 0.5, tiny_model(["a", PROFILE]))]
    frame = pd.DataFrame(
        {"settlement_date": pd.to_datetime(["2026-01-01"]), "target_price": [1.0], PROFILE: [1.0]}
    )
    data = freeze.TrainingData(frame=frame, placeholder_zeros=0, run_types={})
    folder = freeze.save(
        models, data, ForecastSettings(), date(2026, 11, 29), date(2026, 11, 27), tmp_path / "f"
    )
    status = next(c for c in calls if c[0] == "status")
    assert status[-len(freeze.CODE_PATHS) :] == freeze.CODE_PATHS and "models" not in status
    card = json.loads((folder / "model_card.json").read_text(encoding="utf-8"))
    assert card["git_code_changed_since_commit"] is False
