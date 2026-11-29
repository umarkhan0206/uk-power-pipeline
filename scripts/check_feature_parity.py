"""Does the Python feature builder give exactly the Gold table the model was trained on?

Builds every Gold target day from the landing zone with src/ukpower/features and compares
each value with data/gold/price_features.parquet. Exits with 1 if anything differs.

Gold is a snapshot, but the landing zone keeps growing: a later download can fill a gap Gold
had (on 29 November 2026 Open-Meteo returned the missing weather runs for 8 and 9 August
2025). So only files downloaded before --fetched-before are used, to rebuild what Gold saw.

Run (needs data/landing and data/gold/price_features.parquet):
    python scripts/check_feature_parity.py
"""

from __future__ import annotations

import argparse
import sys
import time
from collections.abc import Sequence

import pandas as pd

from ukpower.config import load_settings
from ukpower.features.build import FeatureSettings, build_features
from ukpower.features.parity import compare
from ukpower.features.raw import read_landing

#: Gold was exported before this day; the first parity run, on every file downloaded up to
#: 2 November 2026, matched it exactly.
GOLD_SNAPSHOT = "2026-11-03"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--fetched-before",
        default=GOLD_SNAPSHOT,
        help="use only files downloaded before this UTC day (default: %(default)s)",
    )
    args = parser.parse_args(argv)
    cutoff = pd.Timestamp(args.fetched_before, tz="UTC")
    settings = load_settings()
    gold = pd.read_parquet(settings.gold_path)
    days = sorted(pd.to_datetime(gold["settlement_date"]).dt.date.unique())

    started = time.monotonic()
    names = [loc.name for loc in settings.open_meteo.locations]
    raw = read_landing(settings.data_path / "landing", names, fetched_before=cutoff)
    built = build_features(raw, FeatureSettings.from_settings(settings), days)
    print(
        f"Built {len(built):,} half hours of {len(days)} days from files downloaded before "
        f"{cutoff.date()}, in {time.monotonic() - started:.0f} s"
    )

    table, rows = compare(gold, built)
    print(
        f"Half hours in both: {rows['both']:,} | only in Gold: {rows['only_gold']:,} "
        f"| only built: {rows['only_built']:,}"
    )
    in_gold_order = [c for c in gold.columns if c in built.columns] == list(built.columns)
    print(f"Columns in Gold's order: {in_gold_order}")
    differing = table[table["differ"] > 0]
    identical = len(table) - len(differing)
    print(f"Columns compared: {len(table)} | identical in every half hour: {identical}")
    if in_gold_order and differing.empty and rows["only_gold"] == 0 and rows["only_built"] == 0:
        print("PASS: the builder reproduces Gold exactly.")
        return 0
    print("\nFAIL. Columns that differ:\n" + differing.to_string())
    return 1


if __name__ == "__main__":
    sys.exit(main())
