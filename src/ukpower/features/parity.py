"""Compare features built in Python with the Gold table, value by value."""

from __future__ import annotations

import numpy as np
import pandas as pd

KEYS = ["settlement_date", "settlement_period"]
TIME_COLUMNS = ["start_time_utc", "decision_time_utc"]
#: Numbers closer than this count as equal (sums in a different order differ by ~1e-12).
TOLERANCE = 1e-6


def _as_utc(values: pd.Series) -> pd.Series:
    """Gold stores UTC times without a timezone label; label them so they compare."""
    times = pd.to_datetime(values)
    return times.dt.tz_localize("UTC") if times.dt.tz is None else times.dt.tz_convert("UTC")


def compare(gold: pd.DataFrame, built: pd.DataFrame) -> tuple[pd.DataFrame, dict[str, int]]:
    """One row per built column: how many half hours differ from Gold, and how.

    Returns the per column table and row counts (in both, only in Gold, only built).
    """
    gold = gold.assign(settlement_date=pd.to_datetime(gold["settlement_date"]))
    built = built.assign(settlement_date=pd.to_datetime(built["settlement_date"]))
    for column in TIME_COLUMNS:
        gold[column] = _as_utc(gold[column])
        built[column] = _as_utc(built[column])

    merged = gold.merge(built, on=KEYS, how="outer", suffixes=("_gold", "_built"), indicator=True)
    rows = {
        "both": int((merged["_merge"] == "both").sum()),
        "only_gold": int((merged["_merge"] == "left_only").sum()),
        "only_built": int((merged["_merge"] == "right_only").sum()),
    }
    both = merged[merged["_merge"] == "both"]

    result = []
    for column in [c for c in built.columns if c not in KEYS]:
        if column not in gold.columns:
            result.append({"column": column, "differ": len(both), "missing_in_gold": True})
            continue
        g, b = both[f"{column}_gold"], both[f"{column}_built"]
        blank_g, blank_b = g.isna(), b.isna()
        if column in TIME_COLUMNS:
            equal = g == b
        else:
            equal = pd.Series(
                np.isclose(g.astype(float), b.astype(float), rtol=0, atol=TOLERANCE),
                index=g.index,
            )
        same = (blank_g & blank_b) | (~blank_g & ~blank_b & equal)
        result.append(
            {
                "column": column,
                "differ": int((~same).sum()),
                "gold_blank_built_value": int((blank_g & ~blank_b).sum()),
                "gold_value_built_blank": int((~blank_g & blank_b).sum()),
                "missing_in_gold": False,
            }
        )
    return pd.DataFrame(result).set_index("column"), rows
