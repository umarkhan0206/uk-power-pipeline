"""Build the Gold model inputs from raw tables, following databricks/03_silver and 04_gold_build.

One row per half hour of each target day, as known at the decision (10:00 UK on the day
before). Each rule names the notebook cell it copies, so the two can be compared line by line.
Target columns (the settled price) are not built here: they only exist after the day.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, time
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from ukpower.config import Settings
from ukpower.features.raw import RawTables

KEYS = ["settlement_date", "settlement_period"]
TIME_COLUMNS = ["start_time_utc", "decision_time_utc"]
MIN_D3_PRICES = 43  # fewer than 90% of a 48 half hour day: daily summary left blank
MIN_MID_TRADES = 300  # traded half hours needed in the 7 day window for its mean
MID_PROVIDER = "APXMIDP"  # the only exchange that reports real trades


@dataclass(frozen=True)
class FeatureSettings:
    """What the rules need: market timezone, decision time, and weather locations by role."""

    tz: ZoneInfo
    decision_local: time
    wind_locations: list[str]
    solar_locations: list[str]
    temp_locations: list[str]

    @classmethod
    def from_settings(cls, settings: Settings) -> FeatureSettings:
        """Locations by role, in config order (the order Gold's columns were built in)."""
        locs = settings.open_meteo.locations
        return cls(
            tz=settings.tz,
            decision_local=settings.decision_time_local,
            wind_locations=[x.name for x in locs if x.group in ("offshore_wind", "onshore_wind")],
            solar_locations=[x.name for x in locs if x.group == "solar"],
            temp_locations=[x.name for x in locs if x.group == "demand"],
        )


def column_order(cfg: FeatureSettings) -> list[str]:
    """Gold's column order (without its target columns). The model sees features in this
    order, and LightGBM samples columns by position, so the order is part of the model."""
    return [
        "settlement_date", "uk_hour", "settlement_period", "start_time_utc",
        "fc_national_demand_mw", "fc_transmission_demand_mw", "fc_demand_age_h",
        "decision_time_utc", "fc_wind_mw",
        *[f"w100_{loc}" for loc in cfg.wind_locations],
        *[f"cloud_{loc}" for loc in cfg.solar_locations],
        *[f"temp_{loc}" for loc in cfg.temp_locations],
        *[f"rad_{loc}" for loc in cfg.solar_locations],
        "weather_run_age_h", "w100_mean", "rad_mean", "cloud_mean", "temp_mean",
        "price_lag3", "price_lag7", "demand_lag2", "wind_actual_lag2",
        "price_d3_mean", "price_d3_min", "price_d3_max", "price_d3_count",
        "day_of_week", "is_weekend", "month",
        "mid_lag2", "mid_7d_mean", "mid_7d_count", "mid_7d_profile",
    ]  # fmt: skip


def decision_times(days: pd.Series, cfg: FeatureSettings) -> pd.Series:
    """The decision for each target day: decision_local on the day before, in UTC."""
    local = (
        pd.to_datetime(days)
        - pd.Timedelta(days=1)
        + pd.Timedelta(hours=cfg.decision_local.hour, minutes=cfg.decision_local.minute)
    )
    return local.dt.tz_localize(cfg.tz).dt.tz_convert("UTC")


def _utc(values: pd.Series) -> pd.Series:
    return pd.to_datetime(values, utc=True)


def _latest(frame: pd.DataFrame, keys: list[str], order: list[str]) -> pd.DataFrame:
    """One row per key: the first after sorting by `order`, newest first (Spark row_number)."""
    ranked = frame.sort_values(order, ascending=False, kind="mergesort")
    return ranked.drop_duplicates(keys, keep="first")


def _uk_hour(start_utc: pd.Series, tz: ZoneInfo) -> pd.Series:
    local = start_utc.dt.tz_convert(tz)
    return local.dt.hour + local.dt.minute / 60


# Silver: forecasts as known at the decision (03_silver cell 10)
def forecast_asof(raw: pd.DataFrame, cfg: FeatureSettings) -> pd.DataFrame:
    """Latest issue published at or before the decision, per half hour of each target day."""
    df = raw.assign(settlement_date=pd.to_datetime(raw["settlementDate"]))
    df = df[df["settlement_date"] == df["_partition_day"]].copy()
    df["published_at_utc"] = _utc(df["publishTime"])
    df["decision_time_utc"] = decision_times(df["settlement_date"], cfg)
    df = df[df["published_at_utc"] <= df["decision_time_utc"]]
    df = _latest(df, ["settlement_date", "settlementPeriod"], ["published_at_utc", "_fetched_at"])
    age = (df["decision_time_utc"] - df["published_at_utc"]).dt.total_seconds() / 3600
    return df.assign(
        settlement_period=df["settlementPeriod"].astype(int),
        start_time_utc=_utc(df["startTime"]),
        age_at_decision_hours=age.round(2),
    )


def demand_forecast_asof(raw: RawTables, cfg: FeatureSettings) -> pd.DataFrame:
    """The day ahead demand forecast as known at the decision, from whichever source exists.

    Past days: the combined endpoint (NDF and TSDF in one record), as Gold was built.
    Since 18 December 2026 that endpoint returns a blank national demand, so the live forecast
    reads the NDF and TSDF datasets instead, each as known at the decision. On 12 past days
    their values match the combined endpoint exactly (scripts/check_ndf_dataset.py). The
    forecast age comes from the TSDF issue, which kept the old timing (main issue about 08:45
    UK), so that input means what it meant in training; national demand is fresher than that.
    """
    if raw.ndf.empty and raw.tsdf.empty:
        return forecast_asof(raw.demand_forecast, cfg)
    national = forecast_asof(raw.ndf.rename(columns={"demand": "nationalDemand"}), cfg)
    tsdf = raw.tsdf
    if "boundary" in tsdf.columns:
        tsdf = tsdf[tsdf["boundary"] == "N"]
    transmission = forecast_asof(tsdf.rename(columns={"demand": "transmissionSystemDemand"}), cfg)
    keep = [*KEYS, "start_time_utc", "decision_time_utc"]
    merged = transmission[[*keep, "age_at_decision_hours", "transmissionSystemDemand"]].merge(
        national[[*keep, "nationalDemand"]],
        on=KEYS,
        how="outer",
        suffixes=("", "_ndf"),
        validate="one_to_one",
    )
    for column in ("start_time_utc", "decision_time_utc"):
        merged[column] = merged[column].fillna(merged.pop(f"{column}_ndf"))
    return merged


# Silver: latest version of measured data (03_silver cells 0 and 2)
def system_prices(raw: pd.DataFrame) -> pd.DataFrame:
    """Feed price per half hour, newest version, with when that version was published."""
    df = raw.assign(published_at_utc=_utc(raw["createdDateTime"]))
    df = _latest(df, ["settlementDate", "settlementPeriod"], ["published_at_utc", "_fetched_at"])
    return pd.DataFrame(
        {
            "settlement_date": pd.to_datetime(df["settlementDate"]),
            "settlement_period": df["settlementPeriod"].astype(int),
            "value": df["systemSellPrice"],
            "published_at_utc": df["published_at_utc"],
        }
    )


def measured(raw: pd.DataFrame, value: str, key_fields: list[str] | None = None) -> pd.DataFrame:
    """Demand outturn or generation: newest version per half hour (and key), by publish time."""
    keys = ["settlementDate", "settlementPeriod", *(key_fields or [])]
    df = raw.assign(published_at_utc=_utc(raw["publishTime"]))
    df = _latest(df, keys, ["published_at_utc", "_fetched_at"])
    return pd.DataFrame(
        {
            "settlement_date": pd.to_datetime(df["settlementDate"]),
            "settlement_period": df["settlementPeriod"].astype(int),
            "value": df[value],
            "published_at_utc": df["published_at_utc"],
        }
    )


def market_index(raw: pd.DataFrame, tz: ZoneInfo) -> pd.DataFrame:
    """APX traded price per half hour, newest download; no trades means no price (cell 23)."""
    df = raw[raw["dataProvider"] == MID_PROVIDER]
    df = _latest(df, ["settlementDate", "settlementPeriod"], ["_fetched_at"])
    start = _utc(df["startTime"])
    return pd.DataFrame(
        {
            "settlement_date": pd.to_datetime(df["settlementDate"]),
            "settlement_period": df["settlementPeriod"].astype(int),
            "uk_hour": _uk_hour(start, tz),
            "mid_price": df["price"].where(df["volume"] > 0),
        }
    )


def weather_asof(raw: pd.DataFrame, cfg: FeatureSettings) -> pd.DataFrame:
    """Hours of the target day plus the first hour of the next, from that day's file (cell 20)."""
    df = raw.assign(
        valid_time_utc=pd.to_datetime(raw["time"], format="%Y-%m-%dT%H:%M").dt.tz_localize("UTC"),
        target_date=raw["_partition_day"],
    )
    local_day = df["valid_time_utc"].dt.tz_convert(cfg.tz).dt.tz_localize(None).dt.normalize()
    next_start = (
        (df["target_date"] + pd.Timedelta(days=1)).dt.tz_localize(cfg.tz).dt.tz_convert("UTC")
    )
    keep = (local_day == df["target_date"]) | (df["valid_time_utc"] == next_start)
    df = df[keep].copy()
    decision = decision_times(df["target_date"], cfg)
    df["run_age_at_decision_hours"] = (decision - df["run_time_utc"]).dt.total_seconds() / 3600
    return df


# Gold (04_gold_build cell 0)
def _lagged(targets: pd.DataFrame, source: pd.DataFrame, days: int, name: str) -> pd.Series:
    """Same period `days` earlier, only if that version was published before the decision."""
    shifted = source.assign(settlement_date=source["settlement_date"] + pd.Timedelta(days=days))
    joined = targets[[*KEYS, "decision_time_utc"]].merge(
        shifted, on=KEYS, how="left", validate="many_to_one"
    )
    in_time = joined["published_at_utc"] <= joined["decision_time_utc"]
    return pd.Series(joined["value"].where(in_time).to_numpy(), index=targets.index, name=name)


def _mean_of(frame: pd.DataFrame, columns: list[str]) -> pd.Series:
    """Plain average, blank if any part is blank (as Spark's a + b + c)."""
    total = frame[columns[0]].astype(float)
    for column in columns[1:]:
        total = total + frame[column]
    return total / len(columns)


def _weather_columns(g: pd.DataFrame, weather: pd.DataFrame, cfg: FeatureSettings) -> pd.DataFrame:
    variables = ["temperature_2m", "shortwave_radiation", "wind_speed_100m", "cloud_cover"]
    wide = (
        weather.groupby(["target_date", "valid_time_utc", "location"])[variables]
        .first()
        .unstack("location")
    )
    flat = pd.DataFrame(index=wide.index)
    for loc in cfg.wind_locations:
        flat[f"w100_{loc}"] = wide[("wind_speed_100m", loc)]
    for loc in cfg.solar_locations:
        flat[f"cloud_{loc}"] = wide[("cloud_cover", loc)]
    for loc in cfg.temp_locations:
        flat[f"temp_{loc}"] = wide[("temperature_2m", loc)]
    snapshots = flat.reset_index().rename(
        columns={"target_date": "settlement_date", "valid_time_utc": "snap_hour"}
    )
    sunshine = pd.DataFrame(
        {f"rad_{loc}": wide[("shortwave_radiation", loc)] for loc in cfg.solar_locations}
    ).reset_index()
    sunshine = sunshine.rename(
        columns={"target_date": "settlement_date", "valid_time_utc": "rad_hour"}
    )
    age = (
        weather.groupby("target_date")["run_age_at_decision_hours"]
        .max()
        .rename("weather_run_age_h")
        .rename_axis("settlement_date")
        .reset_index()
    )

    g = g.assign(
        snap_hour=(g["start_time_utc"] + pd.Timedelta(minutes=30)).dt.floor("h"),
        rad_hour=g["start_time_utc"].dt.floor("h") + pd.Timedelta(hours=1),
    )
    g = g.merge(snapshots, on=["settlement_date", "snap_hour"], how="left", validate="many_to_one")
    g = g.merge(sunshine, on=["settlement_date", "rad_hour"], how="left", validate="many_to_one")
    g = g.merge(age, on="settlement_date", how="left", validate="many_to_one").drop(
        columns=["snap_hour", "rad_hour"]
    )
    return g.assign(
        w100_mean=_mean_of(g, [f"w100_{loc}" for loc in cfg.wind_locations]),
        rad_mean=_mean_of(g, [f"rad_{loc}" for loc in cfg.solar_locations]),
        cloud_mean=_mean_of(g, [f"cloud_{loc}" for loc in cfg.solar_locations]),
        temp_mean=_mean_of(g, [f"temp_{loc}" for loc in cfg.temp_locations]),
    )


def _day3_summary(g: pd.DataFrame, prices: pd.DataFrame) -> pd.DataFrame:
    """Mean, min, max and count of feed prices 3 days earlier, published before the decision."""
    days = g[["settlement_date", "decision_time_utc"]].drop_duplicates()
    src = prices.assign(settlement_date=prices["settlement_date"] + pd.Timedelta(days=3))
    joined = days.merge(src, on="settlement_date", how="inner")
    joined = joined[joined["published_at_utc"] <= joined["decision_time_utc"]]
    stats = joined.groupby("settlement_date")["value"].agg(["mean", "min", "max", "count"])
    stats.columns = ["price_d3_mean", "price_d3_min", "price_d3_max", "price_d3_count"]
    too_few = stats["price_d3_count"] < MIN_D3_PRICES
    stats.loc[too_few, ["price_d3_mean", "price_d3_min", "price_d3_max"]] = np.nan
    return stats.reset_index()


def _market_index_columns(g: pd.DataFrame, mid: pd.DataFrame) -> pd.DataFrame:
    """Traded price 2 days back, and its 7 day level and time of day profile (D-8 to D-2)."""
    lag = mid[[*KEYS, "mid_price"]].assign(
        settlement_date=mid["settlement_date"] + pd.Timedelta(days=2)
    )
    g = g.merge(
        lag.rename(columns={"mid_price": "mid_lag2"}), on=KEYS, how="left", validate="many_to_one"
    )

    traded = mid[mid["mid_price"].notna()]
    windows = []
    for day in g["settlement_date"].drop_duplicates():
        in_window = traded[
            (traded["settlement_date"] >= day - pd.Timedelta(days=8))
            & (traded["settlement_date"] <= day - pd.Timedelta(days=2))
        ]
        windows.append(in_window[["uk_hour", "mid_price"]].assign(settlement_date=day))
    window = pd.concat(windows, ignore_index=True)
    level = window.groupby("settlement_date")["mid_price"].agg(["mean", "count"])
    level.columns = ["mid_7d_mean", "mid_7d_count"]
    profile = (
        window.groupby(["settlement_date", "uk_hour"])["mid_price"]
        .median()
        .rename("mid_7d_profile")
        .reset_index()
    )
    g = g.merge(level.reset_index(), on="settlement_date", how="left", validate="many_to_one")
    g = g.merge(profile, on=["settlement_date", "uk_hour"], how="left", validate="many_to_one")
    g["mid_7d_mean"] = g["mid_7d_mean"].where(g["mid_7d_count"] >= MIN_MID_TRADES)
    return g


def as_numbers(frame: pd.DataFrame, columns: list[str]) -> pd.DataFrame:
    """Every model input as a float. A blank inside an API's integers would otherwise make
    the whole column text (object), which the model cannot read.

    Raises:
        ValueError: if a value is not a number at all.
    """
    out = frame.copy()
    out[columns] = out[columns].apply(pd.to_numeric).astype(float)
    return out


def build_features(
    raw: RawTables, cfg: FeatureSettings, days: list[date] | None = None
) -> pd.DataFrame:
    """Gold's model inputs for the target days (all days with a demand forecast if None).

    Raises:
        ValueError: if the demand forecast, which defines the rows, has nothing for the days.
    """
    # 1. Backbone: every half hour with a demand forecast, plus the wind forecast
    dem = demand_forecast_asof(raw, cfg)
    if days is not None:
        dem = dem[dem["settlement_date"].isin(pd.to_datetime(days))]
    if dem.empty:
        raise ValueError("no demand forecast for the requested days, so no rows to build")
    g = pd.DataFrame(
        {
            "settlement_date": dem["settlement_date"],
            "settlement_period": dem["settlement_period"],
            "start_time_utc": dem["start_time_utc"],
            "fc_national_demand_mw": dem["nationalDemand"],
            "fc_transmission_demand_mw": dem["transmissionSystemDemand"],
            "fc_demand_age_h": dem["age_at_decision_hours"],
            "decision_time_utc": dem["decision_time_utc"],
        }
    ).reset_index(drop=True)
    wind = forecast_asof(raw.wind_forecast, cfg)
    wind = pd.DataFrame({"wind_hour_utc": wind["start_time_utc"], "fc_wind_mw": wind["generation"]})
    g["wind_hour_utc"] = g["start_time_utc"].dt.floor("h")
    g = g.merge(wind, on="wind_hour_utc", how="left", validate="many_to_one").drop(
        columns="wind_hour_utc"
    )

    # 2. Weather
    g = _weather_columns(g, weather_asof(raw.weather, cfg), cfg)

    # 3. Lags, only if published before the decision
    prices = system_prices(raw.system_prices)
    demand = measured(raw.demand_outturn, "initialDemandOutturn")
    fuel = raw.generation_by_fuel
    wind_actual = measured(fuel[fuel["fuelType"] == "WIND"], "generation", ["fuelType"])
    g["price_lag3"] = _lagged(g, prices, 3, "price_lag3")
    g["price_lag7"] = _lagged(g, prices, 7, "price_lag7")
    g["demand_lag2"] = _lagged(g, demand, 2, "demand_lag2")
    g["wind_actual_lag2"] = _lagged(g, wind_actual, 2, "wind_actual_lag2")
    g = g.merge(_day3_summary(g, prices), on="settlement_date", how="left", validate="many_to_one")

    # 4. Calendar (UK time; day_of_week 1 = Sunday, 7 = Saturday, as in Spark)
    local = g["start_time_utc"].dt.tz_convert(cfg.tz)
    g["uk_hour"] = local.dt.hour + local.dt.minute / 60
    g["day_of_week"] = (local.dt.day_of_week + 1) % 7 + 1
    g["is_weekend"] = g["day_of_week"].isin([1, 7]).astype(int)
    g["month"] = local.dt.month

    # 5. Market index (no publish time: only days up to D-2 are used)
    g = _market_index_columns(g, market_index(raw.market_index, cfg.tz))
    order = column_order(cfg)
    if sorted(order) != sorted(g.columns):
        raise ValueError(f"built columns do not match Gold: {sorted(set(order) ^ set(g.columns))}")
    g = g[order].sort_values("start_time_utc").reset_index(drop=True)
    return as_numbers(g, [c for c in order if c not in (*KEYS, *TIME_COLUMNS)])
