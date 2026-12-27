"""The live forecast: which inputs it asks for, its checks, the frozen models and its files."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path

import lightgbm as lgb
import numpy as np
import pandas as pd
import pytest

from ukpower.config import ForecastSettings, load_settings
from ukpower.forecast import freeze
from ukpower.forecast.evaluate import PROFILE
from ukpower.forecast.models import FittedModel
from ukpower.ingestion.sources import build_live_demand_sources
from ukpower.ingestion.sources.base import ResponseValidationError
from ukpower.ingestion.sources.elexon_forecasts import ElexonDemandForecast
from ukpower.live import forecast as live

SETTINGS = load_settings()
D = date(2026, 12, 3)


def test_input_days_cover_every_window_the_features_use() -> None:
    days = live.input_days(SETTINGS, D)
    assert days["elexon_ndf"] == [D] and days["elexon_tsdf"] == [D]
    assert days["open_meteo_ecmwf"] == [D] and "elexon_demand_forecast" not in days
    assert days["elexon_system_prices"] == [date(2026, 11, 26), *[date(2026, 11, d) for d in
                                                                  range(27, 31)]]  # fmt: skip
    assert days["elexon_demand_outturn"] == [date(2026, 12, 1)]
    assert days["elexon_market_index"][0] == date(2026, 11, 25)
    assert days["elexon_market_index"][-1] == date(2026, 12, 1)
    settled = days["elexon_settled_prices"]
    assert (settled[0], settled[-1], len(settled)) == (date(2026, 11, 3), date(2026, 11, 30), 28)


def test_forecast_requests_are_capped_at_the_run_time() -> None:
    source = ElexonDemandForecast("https://x", SETTINGS.tz, SETTINGS.decision_time_local)
    normal = source.requests_for_day(D)[0].params["publishTime"]
    source.as_of_cap = datetime(2026, 12, 2, 8, 45, tzinfo=UTC)
    capped = source.requests_for_day(D)[0].params["publishTime"]
    assert normal.startswith("2026-12-02T10:00") and capped.startswith("2026-12-02T08:45")
    source.as_of_cap = datetime(2026, 12, 2, 11, 0, tzinfo=UTC)  # late: never after the decision
    assert source.requests_for_day(D)[0].params["publishTime"] == normal


def test_history_labels_know_uk_time_on_the_spring_clock_change() -> None:
    raw = pd.DataFrame(
        {
            "settlementDate": "2026-03-29",
            "settlementPeriod": [1, 2, 3],
            "runType": "RF",
            "systemSellPrice": [10.0, 20.0, 30.0],
            "_fetched_at": pd.Timestamp("2026-11-01", tz="UTC"),
        }
    )
    got = live.history_labels(raw, SETTINGS)
    assert got["uk_hour"].tolist() == [0.0, 0.5, 2.0]  # 01:00 to 02:00 does not exist that day
    assert got["is_weekend"].tolist() == [1, 1, 1]  # a Sunday


def rows(n: int = 48) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "settlement_period": range(1, n + 1),
            "fc_national_demand_mw": 30000.0,
            "fc_wind_mw": 5000.0,
            "w100_mean": 8.0,
            "rad_mean": 0.0,
            "cloud_mean": 50.0,
            "temp_mean": 5.0,
            PROFILE: 100.0,
        }
    )


def test_a_complete_day_has_no_problems() -> None:
    assert live.problems_with(rows(), D, SETTINGS) == []


def test_missing_half_hours_a_missing_input_or_typical_price_skip_the_day() -> None:
    assert live.problems_with(rows(47), D, SETTINGS)[0].startswith(
        "47 half hours built, 48 expected"
    )
    no_weather = rows().assign(w100_mean=np.nan, rad_mean=np.nan, cloud_mean=np.nan,
                               temp_mean=np.nan)  # fmt: skip
    assert live.problems_with(no_weather, D, SETTINGS) == ["no weather forecast for the day"]
    gap = rows()
    gap.loc[5, PROFILE] = np.nan
    assert live.problems_with(gap, D, SETTINGS) == ["typical price missing in 1 half hours"]


def test_one_blank_value_is_allowed_as_in_training() -> None:
    one_blank = rows()
    one_blank.loc[3, "fc_national_demand_mw"] = np.nan
    assert live.problems_with(one_blank, D, SETTINGS) == []


def frozen_folder(tmp_path: Path) -> Path:
    """A tiny frozen model: each level predicts a constant offset from the typical price."""
    features = ["a", PROFILE]
    x = pd.DataFrame({"a": np.arange(100.0), PROFILE: 0.0})
    models = []
    for level, offset in [(0.1, -20.0), (0.25, 30.0), (0.5, 0.0), (0.75, 10.0), (0.9, 20.0)]:
        booster = lgb.train(
            {"objective": "l2", "verbose": -1, "min_data_in_leaf": 1},
            lgb.Dataset(x, np.full(100, offset)),
            num_boost_round=1,
        )
        fitted = FittedModel(booster, features, 1, np.zeros(1))
        models.append(freeze.FrozenModel(f"lgbm_q{round(level * 100)}", level, fitted))
    frame = pd.DataFrame(
        {"settlement_date": pd.to_datetime(["2026-01-01"]), "target_price": [1.0], PROFILE: [1.0]}
    )
    data = freeze.TrainingData(frame=frame, placeholder_zeros=0, run_types={})
    folder = tmp_path / "model"
    freeze.save(models, data, ForecastSettings(), date(2026, 11, 29), date(2026, 11, 27), folder)
    return folder


def test_frozen_forecaster_sorts_the_levels_but_plans_on_the_raw_median(tmp_path: Path) -> None:
    model = live.FrozenForecaster.load(frozen_folder(tmp_path))
    got = model.predict(pd.DataFrame({"a": [1.0, 2.0], PROFILE: [100.0, 100.0]}))
    first = got.iloc[0]
    assert first["lgbm_residual"] == pytest.approx(100.0)
    levels = [first[c] for c in live.LEVELS]
    assert levels == sorted(levels)  # the 25% level (130) was above the 75% (110): sorted
    assert levels == pytest.approx([80.0, 100.0, 110.0, 120.0, 130.0])


def test_a_changed_model_file_is_refused(tmp_path: Path) -> None:
    folder = frozen_folder(tmp_path)
    path = folder / "lgbm_q50.txt"
    path.write_bytes(path.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="fingerprint"):
        live.FrozenForecaster.load(folder)


def test_a_skipped_day_saves_only_its_record_and_runs_are_never_overwritten(
    tmp_path: Path,
) -> None:
    model = live.FrozenForecaster.load(frozen_folder(tmp_path))
    run_at = datetime(2026, 12, 2, 8, 45, tzinfo=UTC)
    decision = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)
    outcome = live.Outcome(D, run_at, decision, "live", model, problems=["no wind forecast"])
    csv_path, json_path = live.save(outcome, tmp_path / "out")
    record = json.loads(json_path.read_text(encoding="utf-8"))
    assert csv_path is None and record["skipped"] is True and record["late"] is False
    assert record["problems"] == ["no wind forecast"]
    assert record["lightgbm_version"] == lgb.__version__
    assert record["lightgbm_version_frozen_with"] == lgb.__version__
    with pytest.raises(FileExistsError):
        live.save(outcome, tmp_path / "out")


def test_the_live_demand_sources_ask_for_one_day_of_issues_up_to_the_run() -> None:
    ndf, tsdf = build_live_demand_sources(SETTINGS)
    assert (ndf.name, tsdf.name) == ("elexon_ndf", "elexon_tsdf")
    ndf.as_of_cap = datetime(2026, 12, 2, 9, 47, tzinfo=UTC)
    params = ndf.requests_for_day(D)[0].params
    assert params["publishDateTimeTo"] == "2026-12-02T09:47:00Z"
    assert params["publishDateTimeFrom"] == "2026-12-01T10:47:00Z"  # Elexon allows 1 day at most


def test_a_dataset_issue_after_the_run_is_refused() -> None:
    ndf, _ = build_live_demand_sources(SETTINGS)
    request = ndf.requests_for_day(D)[0]
    record = {"publishTime": "2026-12-02T10:13:00Z", "settlementDate": "2026-12-03",
              "settlementPeriod": 1, "startTime": "2026-12-03T00:00:00Z", "demand": 1}  # fmt: skip
    with pytest.raises(ResponseValidationError, match="leakage"):
        ndf.validate(request, {"data": [record]})
    with pytest.raises(ResponseValidationError, match="missing"):
        ndf.validate(request, {"data": [{"publishTime": "2026-12-02T09:13:00Z"}]})
