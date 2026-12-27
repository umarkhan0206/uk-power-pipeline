"""Read landed API responses into tables, the same way databricks/02_bronze.ipynb does.

Every row keeps the day folder it came from (`_partition_day`) and when it was downloaded
(`_fetched_at`, from the file name), because the Silver rules depend on both.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import pandas as pd

from ukpower.ingestion.landing import META_SUFFIX

#: A data file: <fetched_at>Z_<sha8>.json, never the .meta.json sidecar.
DATA_FILE = re.compile(r"^(\d{8}T\d{12})Z_[0-9a-f]{8}\.json$")
FETCHED_FORMAT = "%Y%m%dT%H%M%S%f"

SOURCES = {
    "demand_forecast": "elexon_demand_forecast",
    "wind_forecast": "elexon_wind_forecast",
    "system_prices": "elexon_system_prices",
    "demand_outturn": "elexon_demand_outturn",
    "generation_by_fuel": "elexon_generation_by_fuel",
    "market_index": "elexon_market_index",
    "settled_prices": "elexon_settled_prices",
    # Since 18 December 2026 the live forecast reads these instead of demand_forecast
    "ndf": "elexon_ndf",
    "tsdf": "elexon_tsdf",
}
WEATHER_SOURCE = "open_meteo_ecmwf"


@dataclass(frozen=True)
class RawTables:
    """Everything the features are built from, one table per source."""

    demand_forecast: pd.DataFrame
    wind_forecast: pd.DataFrame
    system_prices: pd.DataFrame
    demand_outturn: pd.DataFrame
    generation_by_fuel: pd.DataFrame
    market_index: pd.DataFrame
    settled_prices: pd.DataFrame
    weather: pd.DataFrame
    #: National and transmission demand forecasts as raw datasets (empty for past days).
    ndf: pd.DataFrame = field(default_factory=pd.DataFrame)
    tsdf: pd.DataFrame = field(default_factory=pd.DataFrame)


def _data_files(
    root: Path,
    source: str,
    first: date | None,
    last: date | None,
    fetched_before: pd.Timestamp | None = None,
) -> Iterator[tuple[date, pd.Timestamp, Path]]:
    """(day folder, download time, path) for every data file of a source, oldest day first.

    `fetched_before` keeps only files downloaded before that moment, to rebuild exactly what
    an earlier snapshot (such as the Gold export) could have seen.
    """
    folder = root / source
    if not folder.is_dir():
        return
    for day_dir in sorted(folder.iterdir()):
        try:
            day = date.fromisoformat(day_dir.name)
        except ValueError:
            continue
        if (first and day < first) or (last and day > last):
            continue
        for path in sorted(day_dir.iterdir()):
            match = DATA_FILE.match(path.name)
            if match:
                fetched = pd.to_datetime(match.group(1), format=FETCHED_FORMAT, utc=True)
                if fetched_before is None or fetched < fetched_before:
                    yield day, fetched, path


def read_source(
    root: Path,
    source: str,
    first: date | None = None,
    last: date | None = None,
    fetched_before: pd.Timestamp | None = None,
) -> pd.DataFrame:
    """All records of a source whose files hold {"data": [records]}, with file details.

    Empty files add no rows, as in Bronze (explode drops them).
    """
    parts = []
    for day, fetched, path in _data_files(root, source, first, last, fetched_before):
        records = json.loads(path.read_text(encoding="utf-8")).get("data") or []
        if records:
            part = pd.DataFrame.from_records(records)
            part["_partition_day"] = pd.Timestamp(day)
            part["_fetched_at"] = fetched
            part["_source_file"] = path.name
            parts.append(part)
    return pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()


def read_weather(
    root: Path,
    location_names: list[str],
    first: date | None = None,
    last: date | None = None,
    fetched_before: pd.Timestamp | None = None,
) -> pd.DataFrame:
    """Open-Meteo files: one row per location and hour, with the run time from the sidecar.

    Locations come back in the order they were requested (the config order). A one location
    reply is a single object, not a list.
    """
    parts = []
    for day, fetched, path in _data_files(root, WEATHER_SOURCE, first, last, fetched_before):
        payload = json.loads(path.read_text(encoding="utf-8"))
        replies = payload if isinstance(payload, list) else [payload]
        meta_path = path.with_name(path.name.removesuffix(".json") + META_SUFFIX)
        run = json.loads(meta_path.read_text(encoding="utf-8"))["params"]["run"]
        for index, reply in enumerate(replies):
            hourly = reply["hourly"]
            part = pd.DataFrame(hourly)
            part["location"] = location_names[index]
            part["_partition_day"] = pd.Timestamp(day)
            part["_fetched_at"] = fetched
            part["run_time_utc"] = pd.to_datetime(run, format="%Y-%m-%dT%H:%M", utc=True)
            parts.append(part)
    return pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()


def read_landing(
    root: Path,
    location_names: list[str],
    first: date | None = None,
    last: date | None = None,
    fetched_before: pd.Timestamp | None = None,
) -> RawTables:
    """Every source the features need, from a landing zone folder."""
    tables = {
        name: read_source(root, source, first, last, fetched_before)
        for name, source in SOURCES.items()
    }
    weather = read_weather(root, location_names, first, last, fetched_before)
    return RawTables(**tables, weather=weather)
