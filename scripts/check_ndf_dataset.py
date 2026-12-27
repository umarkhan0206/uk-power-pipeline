"""Are Elexon's NDF and TSDF datasets the same demand forecasts the model was trained on?

Since 18 December 2026, /forecast/demand/day-ahead/history (the endpoint the pipeline used)
returns a blank nationalDemand. This script checks the replacement, /datasets/NDF, before
anything is switched:

1. Same numbers: for past days in the landing zone, every issue the model was trained on is
   looked up in /datasets/NDF and compared value by value.
2. In time: for the skipped days (20 December onwards), NDF must hold every half hour of the
   day, published before 10:00 UK the day before.
3. The break itself: the old endpoint really is blank for those days.
4. When the NDF issues come out now, against before.
5. The same checks for the transmission demand forecast, from /datasets/TSDF.

Run (needs data/landing and internet access):
    python scripts/check_ndf_dataset.py
"""

from __future__ import annotations

import json
import sys
from datetime import date, timedelta
from typing import Any

import pandas as pd

from ukpower.config import load_settings
from ukpower.features.build import FeatureSettings, decision_times, forecast_asof
from ukpower.features.raw import read_source
from ukpower.ingestion.http_client import HttpClient

NDF_PATH = "/datasets/NDF"
TSDF_PATH = "/datasets/TSDF"
OLD_PATH = "/forecast/demand/day-ahead/history"
#: Past days to compare: spread over two years, both clock changes, and the newest days.
PAST_DAYS = [
    date(2024, 12, 12), date(2025, 3, 30), date(2025, 6, 18), date(2025, 10, 26),
    date(2026, 1, 21), date(2026, 3, 29), date(2026, 7, 8), date(2026, 10, 25),
    date(2026, 11, 20), date(2026, 11, 25), date(2026, 11, 28), date(2026, 11, 29),
]  # fmt: skip
SKIPPED_DAYS = [date(2026, 12, 20) + timedelta(days=k) for k in range(9)]
VALUE_FIELDS = ("nationalDemand", "demand")


def utc(text: str | pd.Timestamp) -> str:
    return pd.Timestamp(text).tz_convert("UTC").strftime("%Y-%m-%dT%H:%M:%SZ")


def ndf_records(
    client: HttpClient, base: str, first: pd.Timestamp, last: pd.Timestamp, path: str = NDF_PATH
) -> list:
    """Every record of a dataset (NDF by default) published between first and last (UTC)."""
    params = {"publishDateTimeFrom": utc(first), "publishDateTimeTo": utc(last), "format": "json"}
    payload = client.get(f"{base}{path}", params).json()
    records = payload.get("data", payload) if isinstance(payload, dict) else payload
    # TSDF also has regional boundaries; the model uses the national one only
    return [r for r in records if r.get("boundary", "N") == "N"]


def ndf_table(records: list[dict[str, Any]]) -> pd.DataFrame:
    """NDF records as (settlement date, period, publish time) -> value."""
    if not records:
        return pd.DataFrame(columns=["day", "period", "published", "value"])
    field = next((f for f in VALUE_FIELDS if f in records[0]), None)
    if field is None:
        raise SystemExit(f"NDF records have no value field I know: {sorted(records[0])}")
    frame = pd.DataFrame.from_records(records)
    return pd.DataFrame(
        {
            "day": pd.to_datetime(frame["settlementDate"]).dt.date,
            "period": frame["settlementPeriod"].astype(int),
            "published": pd.to_datetime(frame["publishTime"], utc=True),
            "value": pd.to_numeric(frame[field], errors="coerce"),
        }
    )


def main() -> int:
    settings = load_settings()
    cfg = FeatureSettings.from_settings(settings)
    base = settings.elexon.base_url
    landing = settings.data_path / "landing"
    problems = 0

    with HttpClient(settings.http) as client:
        # 1. Same numbers on past days
        print("1. Past days: the issue the model used, as stored, against /datasets/NDF")
        shown = False
        for day in PAST_DAYS:
            raw = read_source(landing, "elexon_demand_forecast", day, day)
            if raw.empty:
                print(f"  {day}: not in the landing zone, skipped")
                continue
            old = forecast_asof(raw, cfg)
            records = ndf_records(
                client,
                base,
                old["published_at_utc"].min() - pd.Timedelta(minutes=1),
                old["published_at_utc"].max() + pd.Timedelta(minutes=1),
            )
            if records and not shown:
                print(f"  (first NDF record, as sent: {json.dumps(records[0])})")
                shown = True
            new = ndf_table(records)
            joined = old.merge(
                new,
                left_on=[old["settlement_date"].dt.date, "settlement_period", "published_at_utc"],
                right_on=["day", "period", "published"],
                how="left",
            )
            found = joined["value"].notna()
            same = found & (joined["value"] == joined["nationalDemand"].astype(float))
            worst = (joined["value"] - joined["nationalDemand"].astype(float)).abs().max()
            ok = bool(same.all())
            problems += not ok
            print(
                f"  {day}: {len(old)} half hours | found in NDF {int(found.sum())} | "
                f"identical {int(same.sum())} | largest difference {worst:.0f} MW"
                f"{'' if ok else '   <-- NOT IDENTICAL'}"
            )

        # 2. In time for the skipped days, and 3. the old endpoint is blank
        print(
            "\n2 and 3. Skipped days: NDF as known at 10:00 UK the day before, and the old endpoint"
        )
        for day in SKIPPED_DAYS:
            decision = decision_times(pd.Series([pd.Timestamp(day)]), cfg).iloc[0]
            # Elexon allows at most 1 day of publish times per request; the issues that count are
            # all published on the morning before the decision.
            new = ndf_table(ndf_records(client, base, decision - pd.Timedelta(hours=23), decision))
            new = new[(new["day"] == day) & (new["published"] <= decision)]
            latest = new.sort_values("published").groupby("period").tail(1)
            covered = int(latest["value"].notna().sum())
            main = latest["published"].dt.tz_convert(settings.tz).dt.strftime("%H:%M").mode()
            old = client.get(
                f"{base}{OLD_PATH}",
                {"publishTime": utc(decision), "boundary": "N", "format": "json"},
            ).json()["data"]
            old_day = [r for r in old if r.get("settlementDate") == day.isoformat()]
            blank = sum(r.get("nationalDemand") is None for r in old_day)
            print(
                f"  {day}: NDF has {covered} half hours with a value, main issue at "
                f"{main.iloc[0] if not main.empty else '-'} UK | old endpoint: "
                f"{blank} of {len(old_day)} blank"
            )

        # 4. When NDF issues come out now, compared with training (main issue about 08:45 UK)
        print("\n4. Every NDF issue for the day, published on the morning before (UK time)")
        for day in (*SKIPPED_DAYS[:1], *SKIPPED_DAYS[-1:], date(2026, 11, 29)):
            decision = decision_times(pd.Series([pd.Timestamp(day)]), cfg).iloc[0]
            start = decision - pd.Timedelta(hours=10)  # midnight UK on the day before
            new = ndf_table(ndf_records(client, base, start, decision))
            new = new[(new["day"] == day) & new["value"].notna()]
            issues = new.groupby("published")["period"].agg(["count", "min", "max"])
            listed = ", ".join(
                f"{t.tz_convert(settings.tz):%H:%M} ({n} half hours, {lo} to {hi})"
                for t, (n, lo, hi) in issues.iterrows()
            )
            print(f"  {day}: {listed or 'none'}")

        # 5. The transmission demand forecast (also a model input) from /datasets/TSDF
        print(
            "\n5. Transmission demand: stored issues against /datasets/TSDF, and the skipped days"
        )
        shown = False
        for day in PAST_DAYS:
            raw = read_source(landing, "elexon_demand_forecast", day, day)
            if raw.empty:
                continue
            old = forecast_asof(raw, cfg)
            records = ndf_records(
                client,
                base,
                old["published_at_utc"].min() - pd.Timedelta(minutes=1),
                old["published_at_utc"].max() + pd.Timedelta(minutes=1),
                TSDF_PATH,
            )
            if records and not shown:
                print(f"  (first TSDF record, as sent: {json.dumps(records[0])})")
                shown = True
            new = ndf_table(records)
            joined = old.merge(
                new,
                left_on=[old["settlement_date"].dt.date, "settlement_period", "published_at_utc"],
                right_on=["day", "period", "published"],
                how="left",
            )
            stored = joined["transmissionSystemDemand"].astype(float)
            found = joined["value"].notna()
            same = found & (joined["value"] == stored)
            ok = bool(same.all())
            problems += not ok
            worst = (joined["value"] - stored).abs().max()
            print(
                f"  {day}: {len(old)} half hours | found in TSDF {int(found.sum())} | identical "
                f"{int(same.sum())} | largest difference {worst:.0f} MW"
                f"{'' if ok else '   <-- NOT IDENTICAL'}"
            )
        for day in SKIPPED_DAYS:
            decision = decision_times(pd.Series([pd.Timestamp(day)]), cfg).iloc[0]
            new = ndf_table(
                ndf_records(client, base, decision - pd.Timedelta(hours=23), decision, TSDF_PATH)
            )
            new = new[(new["day"] == day) & (new["published"] <= decision)]
            latest = new.sort_values("published").groupby("period").tail(1)
            when = latest["published"].dt.tz_convert(settings.tz).dt.strftime("%H:%M").mode()
            print(
                f"  {day}: TSDF has {int(latest['value'].notna().sum())} half hours with a value, "
                f"latest issue at {when.iloc[0] if not when.empty else '-'} UK"
            )

    print("\nPASS: NDF and TSDF match the stored issues exactly." if not problems else
          f"\nFAIL: {problems} past day checks differ; do not switch.")  # fmt: skip
    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(main())
