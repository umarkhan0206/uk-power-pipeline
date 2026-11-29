"""The feature rules, each checked on a tiny example (the full check is the parity script)."""

from __future__ import annotations

from datetime import date, time
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

from ukpower.config import load_settings
from ukpower.features import build

UK = ZoneInfo("Europe/London")
CFG = build.FeatureSettings(
    tz=UK,
    decision_local=time(10, 0),
    wind_locations=["w1", "w2"],
    solar_locations=["s1"],
    temp_locations=["t1"],
)
FETCHED = pd.Timestamp("2026-10-20T00:00Z")


def test_decision_is_10am_uk_the_day_before_in_winter_and_summer() -> None:
    days = pd.Series(pd.to_datetime(["2026-01-15", "2026-07-15"]))
    got = build.decision_times(days, CFG)
    assert list(got) == [pd.Timestamp("2026-01-14T10:00Z"), pd.Timestamp("2026-07-14T09:00Z")]


def forecast_rows(rows: list[tuple[str, str, int, float]]) -> pd.DataFrame:
    """(file day, publish time, period, value) -> raw demand forecast records."""
    return pd.DataFrame(
        {
            "settlementDate": [r[0] for r in rows],
            "settlementPeriod": [r[2] for r in rows],
            "startTime": "2026-01-15T00:00:00Z",
            "publishTime": [r[1] for r in rows],
            "nationalDemand": [r[3] for r in rows],
            "_partition_day": pd.to_datetime([r[0] for r in rows]),
            "_fetched_at": FETCHED,
        }
    )


def test_forecast_keeps_the_newest_issue_published_by_the_decision() -> None:
    raw = forecast_rows(
        [
            ("2026-01-15", "2026-01-14T08:00:00Z", 1, 100.0),
            ("2026-01-15", "2026-01-14T09:30:00Z", 1, 200.0),  # newest in time
            ("2026-01-15", "2026-01-14T10:30:00Z", 1, 999.0),  # after the decision
        ]
    )
    got = build.forecast_asof(raw, CFG)
    assert got["nationalDemand"].tolist() == [200.0]
    assert got["age_at_decision_hours"].tolist() == [0.5]


def test_forecast_ignores_rows_for_another_day_in_the_file() -> None:
    raw = forecast_rows([("2026-01-15", "2026-01-14T08:00:00Z", 1, 100.0)])
    raw["settlementDate"] = "2026-01-14"
    assert build.forecast_asof(raw, CFG).empty


def prices(day: str, published: str, n: int = 48, value: float = 50.0) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "settlement_date": pd.Timestamp(day),
            "settlement_period": range(1, n + 1),
            "value": value,
            "published_at_utc": pd.Timestamp(published),
        }
    )


def targets(day: str = "2026-01-15") -> pd.DataFrame:
    return pd.DataFrame(
        {
            "settlement_date": pd.Timestamp(day),
            "settlement_period": [1, 2],
            "uk_hour": [0.0, 0.5],
            "decision_time_utc": pd.Timestamp("2026-01-14T10:00Z"),
        }
    )


def test_a_lag_is_blank_when_its_version_came_out_after_the_decision() -> None:
    on_time = prices("2026-01-12", "2026-01-13T23:00Z")
    late = prices("2026-01-12", "2026-01-14T11:00Z")
    assert build._lagged(targets(), on_time, 3, "x").tolist() == [50.0, 50.0]
    assert build._lagged(targets(), late, 3, "x").isna().all()


def test_day3_summary_is_blank_with_fewer_than_43_prices_but_keeps_the_count() -> None:
    full = build._day3_summary(targets(), prices("2026-01-12", "2026-01-13T23:00Z", n=43))
    short = build._day3_summary(targets(), prices("2026-01-12", "2026-01-13T23:00Z", n=42))
    assert full["price_d3_mean"].tolist() == [50.0]
    assert np.isnan(short["price_d3_mean"].iloc[0]) and short["price_d3_count"].tolist() == [42]


def test_market_index_uses_only_apx_and_blanks_half_hours_without_trades() -> None:
    raw = pd.DataFrame(
        {
            "dataProvider": ["APXMIDP", "APXMIDP", "N2EXMIDP"],
            "settlementDate": "2026-01-15",
            "settlementPeriod": [1, 2, 3],
            "startTime": ["2026-01-15T00:00Z", "2026-01-15T00:30Z", "2026-01-15T01:00Z"],
            "price": [80.0, 0.0, 70.0],
            "volume": [100.0, 0.0, 5.0],
            "_fetched_at": FETCHED,
        }
    )
    got = build.market_index(raw, UK)
    assert got["settlement_period"].tolist() == [1, 2]
    assert got["mid_price"].iloc[0] == 80.0 and np.isnan(got["mid_price"].iloc[1])
    assert got["uk_hour"].tolist() == [0.0, 0.5]


def mid_days(first: str, last: str, per_day: int) -> pd.DataFrame:
    days = pd.date_range(first, last)
    return pd.DataFrame(
        {
            "settlement_date": np.repeat(days, per_day),
            "settlement_period": np.tile(range(1, per_day + 1), len(days)),
            "uk_hour": np.tile(np.arange(per_day) / 2, len(days)),
            "mid_price": np.repeat(np.arange(len(days), dtype=float), per_day),
        }
    )


def test_market_index_window_is_d_minus_8_to_d_minus_2() -> None:
    mid = mid_days("2026-01-01", "2026-01-14", 48)  # price = days since 1 January
    got = build._market_index_columns(targets("2026-01-15"), mid)
    assert got["mid_lag2"].tolist() == [12.0, 12.0]  # 13 January
    assert got["mid_7d_profile"].tolist() == [9.0, 9.0]  # median of 6 to 12
    assert got["mid_7d_count"].iloc[0] == 7 * 48
    assert got["mid_7d_mean"].iloc[0] == pytest.approx(np.mean(range(6, 13)))  # 7 to 13 Jan


def test_market_index_mean_is_blank_under_300_trades() -> None:
    mid = mid_days("2026-01-07", "2026-01-13", 42)  # 7 x 42 = 294 traded half hours
    got = build._market_index_columns(targets("2026-01-15"), mid)
    assert np.isnan(got["mid_7d_mean"].iloc[0]) and got["mid_7d_count"].iloc[0] == 294


def test_mean_of_is_blank_when_any_part_is_blank() -> None:
    frame = pd.DataFrame({"a": [1.0, 1.0], "b": [3.0, np.nan]})
    got = build._mean_of(frame, ["a", "b"])
    assert got.iloc[0] == 2.0 and np.isnan(got.iloc[1])


def test_feature_settings_take_locations_by_role_in_config_order() -> None:
    cfg = build.FeatureSettings.from_settings(load_settings())
    assert cfg.wind_locations[0] == "wind_off_hornsea" and len(cfg.wind_locations) == 6
    assert cfg.solar_locations == ["solar_cambs", "solar_kent", "solar_somerset"]
    assert cfg.temp_locations == ["temp_london", "temp_birmingham", "temp_manchester"]


def test_build_refuses_days_without_a_demand_forecast() -> None:
    empty = pd.DataFrame()
    demand = forecast_rows([("2026-01-15", "2026-01-14T08:00:00Z", 1, 1.0)])
    raw = build.RawTables(demand, empty, empty, empty, empty, empty, empty, empty)
    with pytest.raises(ValueError, match="no demand forecast"):
        build.build_features(raw, CFG, [date(2026, 2, 1)])


def test_a_blank_in_an_integer_column_still_gives_numbers() -> None:
    frame = pd.DataFrame({"key": ["a", "b"], "demand": pd.Series([27000, None], dtype=object)})
    got = build.as_numbers(frame, ["demand"])
    assert got["demand"].dtype == float and got["demand"].isna().tolist() == [False, True]
    assert got["key"].tolist() == ["a", "b"]


def test_as_numbers_refuses_text_that_is_not_a_number() -> None:
    frame = pd.DataFrame({"demand": ["27000", "oops"]})
    with pytest.raises(ValueError):
        build.as_numbers(frame, ["demand"])
