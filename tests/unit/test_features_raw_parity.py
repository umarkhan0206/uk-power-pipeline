"""Reading landed files, and the comparison the parity check relies on."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

from ukpower.features.parity import compare
from ukpower.features.raw import read_source, read_weather


def land(
    root: Path, source: str, day: str, name: str, payload: object, meta: dict | None = None
) -> None:
    folder = root / source / day
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(json.dumps(payload), encoding="utf-8")
    if meta is not None:
        (folder / name.replace(".json", ".meta.json")).write_text(json.dumps(meta))


def test_read_source_keeps_day_and_download_time_and_skips_sidecars(tmp_path: Path) -> None:
    rows = [{"settlementDate": "2026-01-15", "settlementPeriod": 1, "price": 5.0}]
    land(tmp_path, "src", "2026-01-15", "20260116T010203000004Z_abcdef12.json", {"data": rows}, {})
    land(tmp_path, "src", "2026-01-16", "20260117T010203000004Z_abcdef12.json", {"data": []})
    got = read_source(tmp_path, "src")
    assert len(got) == 1  # the empty file adds nothing, the sidecar is not read as data
    assert got["_partition_day"].iloc[0] == pd.Timestamp("2026-01-15")
    assert got["_fetched_at"].iloc[0] == pd.Timestamp("2026-01-16T01:02:03.000004Z")


def test_read_source_filters_days(tmp_path: Path) -> None:
    for day in ["2026-01-14", "2026-01-15"]:
        land(tmp_path, "src", day, "20260116T010203000004Z_abcdef12.json", {"data": [{"a": 1}]})
    assert len(read_source(tmp_path, "src", first=date(2026, 1, 15))) == 1
    assert read_source(tmp_path, "missing").empty


def test_read_weather_names_locations_in_request_order_and_reads_the_run(tmp_path: Path) -> None:
    reply = [{"hourly": {"time": ["2026-01-15T00:00"], "temperature_2m": [t]}} for t in (1.0, 2.0)]
    land(
        tmp_path,
        "open_meteo_ecmwf",
        "2026-01-15",
        "20260114T070000000000Z_abcdef12.json",
        reply,
        {"params": {"run": "2026-01-14T00:00"}},
    )
    got = read_weather(tmp_path, ["north", "south"])
    assert got.set_index("location")["temperature_2m"].to_dict() == {"north": 1.0, "south": 2.0}
    assert (got["run_time_utc"] == pd.Timestamp("2026-01-14T00:00Z")).all()


def frame(values: list[float]) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "settlement_date": "2026-01-15",
            "settlement_period": [1, 2],
            "start_time_utc": ["2026-01-15T00:00", "2026-01-15T00:30"],
            "decision_time_utc": "2026-01-14T10:00",
            "x": values,
        }
    )


def test_compare_finds_nothing_when_equal_within_tolerance() -> None:
    table, rows = compare(frame([1.0, np.nan]), frame([1.0 + 1e-9, np.nan]))
    assert rows == {"both": 2, "only_gold": 0, "only_built": 0}
    assert table["differ"].sum() == 0


def test_compare_counts_changed_and_blanked_values() -> None:
    table, _ = compare(frame([1.0, 2.0]), frame([1.1, np.nan]))
    assert table.loc["x", "differ"] == 2
    assert table.loc["x", "gold_value_built_blank"] == 1


def test_read_source_can_leave_out_files_downloaded_after_a_cutoff(tmp_path: Path) -> None:
    rows = {"data": [{"a": 1}]}
    land(tmp_path, "src", "2026-01-15", "20260116T000000000000Z_abcdef12.json", rows)
    land(tmp_path, "src", "2026-01-15", "20261129T000000000000Z_abcdef13.json", rows)
    cutoff = pd.Timestamp("2026-11-03", tz="UTC")
    assert len(read_source(tmp_path, "src")) == 2
    assert len(read_source(tmp_path, "src", fetched_before=cutoff)) == 1
