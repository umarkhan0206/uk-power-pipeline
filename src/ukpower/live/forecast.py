"""Tomorrow's forecast from the frozen model: fetch, build, check, predict, plan, save.

Each run writes two files to live/forecasts/<target day>/, named by the moment it ran
(practice runs and replays go to live/practice/, which git ignores):
  <run>.csv   one row per half hour: the median (what the battery plans on), the 10, 25,
              50, 75 and 90% levels, the 28 day typical price and the battery plan
  <run>.json  when it ran, what it used and any problems, so every number can be traced

Nothing published after the run is asked for: forecast issues are requested as of the run,
and every rule of the feature builder still applies (the 10:00 cut off, D-2 traded prices).
If a whole input is missing, the day is skipped and the reason saved; it never forecasts
around a hole. A run after the decision time is saved but marked late, and does not count.

Run:
    python -m ukpower.live.forecast                       # tomorrow, fetching from the APIs
    python -m ukpower.live.forecast --practice            # the same, kept out of the test
    python -m ukpower.live.forecast --from-landing data/landing --target-day 2026-11-29
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import lightgbm as lgb
import numpy as np
import pandas as pd

from ukpower.backtest.battery import plan_day
from ukpower.backtest.strategies import filled_forecast
from ukpower.config import PROJECT_ROOT, Settings, load_settings
from ukpower.features.build import FeatureSettings, build_features
from ukpower.features.raw import RawTables, read_landing
from ukpower.forecast.baselines import profile_forecast
from ukpower.forecast.evaluate import PROFILE
from ukpower.forecast.freeze import FROZEN_DIR, git_output, settled_labels
from ukpower.forecast.ranges import QUANTILES, qcol, sort_quantiles
from ukpower.ingestion.http_client import HttpClient
from ukpower.ingestion.landing import LandingZone
from ukpower.ingestion.runner import RunSummary, run
from ukpower.ingestion.sources import build_live_demand_sources, build_sources
from ukpower.ingestion.sources.elexon_forecasts import ElexonAsOfForecast
from ukpower.logging_setup import setup_logging
from ukpower.timeutils import (
    SETTLEMENT_PERIOD,
    decision_time_utc,
    settlement_day_bounds_utc,
    settlement_periods_in_day,
)

logger = logging.getLogger(__name__)

LIVE_DIR = PROJECT_ROOT / "live" / "forecasts"
#: Practice runs and replays are tests, never part of the forward test: kept apart, out of git.
PRACTICE_DIR = PROJECT_ROOT / "live" / "practice"
MEDIAN = "lgbm_residual"  # what the battery plans on, as in the backtest
LEVELS = [qcol("lgbm", q) for q in QUANTILES]
#: Inputs that must not be missing for a whole day: without them there is no forecast.
WHOLE_DAY_INPUTS = {
    "demand forecast": ["fc_national_demand_mw"],
    "wind forecast": ["fc_wind_mw"],
    "weather forecast": ["w100_mean", "rad_mean", "cloud_mean", "temp_mean"],
}


def input_days(settings: Settings, target_day: date) -> dict[str, list[date]]:
    """Which days of each source tomorrow's features need, relative to the target day D.

    Forecasts: D itself (demand from the NDF and TSDF datasets since 18 December 2026, when
    the combined endpoint started returning a blank national demand). Feed prices: D-7 to
    D-3 (lags and the D-3 summary). Demand and wind outturn: D-2. Traded prices: D-8 to D-2.
    Settled prices: the typical price window, D-30 to D-3 with the default settings.
    """
    cfg = settings.forecast
    newest_label = 1 + cfg.label_gap_days
    oldest_label = newest_label + cfg.profile_days - 1

    def span(first: int, last: int) -> list[date]:
        return [target_day - timedelta(days=k) for k in range(first, last - 1, -1)]

    return {
        "elexon_ndf": [target_day],
        "elexon_tsdf": [target_day],
        "elexon_wind_forecast": [target_day],
        "open_meteo_ecmwf": [target_day],
        "elexon_system_prices": span(7, 3),
        "elexon_demand_outturn": span(2, 2),
        "elexon_generation_by_fuel": span(2, 2),
        "elexon_market_index": span(8, 2),
        "elexon_settled_prices": span(oldest_label, newest_label),
    }


def fetch_inputs(settings: Settings, target_day: date, as_of: datetime, root: Path) -> RunSummary:
    """Download every input into a landing folder, asking for nothing published after as_of."""
    sources = {s.name: s for s in [*build_sources(settings), *build_live_demand_sources(settings)]}
    landing = LandingZone(root)
    summary = RunSummary()
    with HttpClient(settings.http) as client:
        for name, days in input_days(settings, target_day).items():
            source = sources[name]
            if isinstance(source, ElexonAsOfForecast):
                source.as_of_cap = as_of
            part = run([source], days, client, landing)
            summary.outcomes.extend(part.outcomes)
            summary.seconds += part.seconds
    return summary


def history_labels(raw_settled: pd.DataFrame, settings: Settings) -> pd.DataFrame:
    """Settled prices with the UK time of day and weekend flag the typical price groups by."""
    labels, _ = settled_labels(raw_settled)
    tz = settings.tz
    starts = []
    for day, period in zip(labels["settlement_date"], labels["settlement_period"], strict=True):
        start, _ = settlement_day_bounds_utc(day.date(), tz)
        starts.append(start + (period - 1) * SETTLEMENT_PERIOD)
    local = pd.Series(pd.to_datetime(starts, utc=True), index=labels.index).dt.tz_convert(tz)
    return labels.assign(
        uk_hour=local.dt.hour + local.dt.minute / 60,
        is_weekend=(local.dt.day_of_week >= 5).astype(int),
    )


def build_rows(raw: RawTables, settings: Settings, target_day: date) -> pd.DataFrame:
    """Tomorrow's features plus the 28 day typical price, exactly as in training.

    Raises:
        ValueError: if there is no demand forecast for the day at all.
    """
    cfg = settings.forecast
    rows = build_features(raw, FeatureSettings.from_settings(settings), [target_day])
    history = history_labels(raw.settled_prices, settings)
    rows[PROFILE] = profile_forecast(history, rows, cfg.label_gap_days, cfg.profile_days)
    return rows


def problems_with(rows: pd.DataFrame, target_day: date, settings: Settings) -> list[str]:
    """Reasons the day cannot be forecast. Empty means go ahead."""
    problems = []
    expected = settlement_periods_in_day(target_day, settings.tz)
    periods = sorted(rows["settlement_period"].astype(int))
    if periods != list(range(1, expected + 1)):
        problems.append(
            f"{len(periods)} half hours built, {expected} expected (the day ahead demand forecast "
            "defines the rows; its main issue is published at about 08:45 UK the day before)"
        )
    for name, columns in WHOLE_DAY_INPUTS.items():
        if rows[columns].isna().all().all():
            problems.append(f"no {name} for the day")
    gaps = int(rows[PROFILE].isna().sum())
    if gaps:
        problems.append(f"typical price missing in {gaps} half hours")
    return problems


@dataclass(frozen=True)
class FrozenForecaster:
    """The frozen models, checked against their model card before use."""

    folder: Path
    card: dict[str, Any]
    boosters: dict[str, lgb.Booster]

    @classmethod
    def load(cls, folder: Path) -> FrozenForecaster:
        """Load every model and check it is exactly the file the card describes.

        Raises:
            ValueError: if a file's fingerprint or features differ from the card.
        """
        card = json.loads((folder / "model_card.json").read_text(encoding="utf-8"))
        boosters = {}
        for name, entry in card["models"].items():
            path = folder / entry["file"]
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            if digest != entry["sha256"]:
                raise ValueError(f"{path.name} does not match its model card fingerprint")
            booster = lgb.Booster(model_file=str(path))
            if booster.feature_name() != card["features"]:
                raise ValueError(f"{path.name} expects different features from the card")
            boosters[name] = booster
        return cls(folder=folder, card=card, boosters=boosters)

    def predict(self, rows: pd.DataFrame) -> pd.DataFrame:
        """The median (unsorted, as the battery used it) and the five levels, sorted."""
        x = rows[self.card["features"]].astype(float)
        typical = rows[PROFILE].to_numpy(dtype=float)
        out = pd.DataFrame(index=rows.index)
        for name, booster in self.boosters.items():
            out[name] = booster.predict(x) + typical
        out[MEDIAN] = out[qcol("lgbm", 0.5)]
        out, _ = sort_quantiles(out, "lgbm")
        return out[[MEDIAN, *LEVELS]]


def newest_frozen_model() -> Path:
    """The most recent folder in models/frozen."""
    folders = sorted(p for p in FROZEN_DIR.iterdir() if (p / "model_card.json").exists())
    if not folders:
        raise FileNotFoundError(f"no frozen model in {FROZEN_DIR}")
    return folders[-1]


@dataclass
class Outcome:
    """What one run produced, for the two output files."""

    target_day: date
    run_at: datetime
    decision: datetime
    mode: str
    model: FrozenForecaster
    forecast: pd.DataFrame | None = None
    problems: list[str] = field(default_factory=list)
    notes: dict[str, Any] = field(default_factory=dict)


def forecast_day(
    raw: RawTables, settings: Settings, model: FrozenForecaster, outcome: Outcome
) -> Outcome:
    """Build, check, predict and plan one day; any problem skips it."""
    try:
        rows = build_rows(raw, settings, outcome.target_day)
    except ValueError as exc:
        outcome.problems.append(str(exc))
        return outcome
    outcome.problems.extend(problems_with(rows, outcome.target_day, settings))
    features = model.card["features"]
    blanks = rows[features].isna().sum()
    outcome.notes["blank_inputs"] = {k: int(v) for k, v in blanks[blanks > 0].items()}
    outcome.notes["demand_forecast_source"] = (
        "NDF and TSDF datasets" if not raw.ndf.empty or not raw.tsdf.empty else "combined endpoint"
    )
    outcome.notes["weather_run_age_h"] = _first(rows["weather_run_age_h"])
    outcome.notes["demand_forecast_age_h"] = _first(rows["fc_demand_age_h"])
    if outcome.problems:
        return outcome

    predicted = model.predict(rows)
    table = pd.concat([rows, predicted], axis=1)
    if table[MEDIAN].isna().any():
        outcome.problems.append("the median forecast has gaps")
        return outcome
    battery = settings.backtest.battery
    prices, _ = filled_forecast(table, MEDIAN, PROFILE)
    schedule = plan_day(prices, battery)
    local = table["start_time_utc"].dt.tz_convert(settings.tz)
    outcome.forecast = pd.DataFrame(
        {
            "settlement_date": table["settlement_date"].dt.date,
            "settlement_period": table["settlement_period"].astype(int),
            "start_time_utc": table["start_time_utc"].dt.strftime("%Y-%m-%dT%H:%MZ"),
            "uk_time": local.dt.strftime("%H:%M"),
            **{c: table[c].round(2) for c in [MEDIAN, *LEVELS, PROFILE]},
            "plan_mwh": np.round(schedule.discharge - schedule.charge, 3),
        }
    )
    return outcome


def _first(values: pd.Series) -> float | None:
    clean = values.dropna()
    return None if clean.empty else round(float(clean.iloc[0]), 2)


def save(outcome: Outcome, folder: Path) -> tuple[Path | None, Path]:
    """Write the forecast (if any) and the run record. Never overwrites an earlier run.

    Raises:
        FileExistsError: if this run's files already exist.
    """
    folder.mkdir(parents=True, exist_ok=True)
    stamp = outcome.run_at.strftime("%Y%m%dT%H%M%SZ")
    csv_path, json_path = folder / f"{stamp}.csv", folder / f"{stamp}.json"
    if csv_path.exists() or json_path.exists():
        raise FileExistsError(f"{json_path} already exists")
    card_file = outcome.model.folder / "model_card.json"
    record = {
        "target_day": outcome.target_day.isoformat(),
        "run_at_utc": outcome.run_at.isoformat(timespec="seconds"),
        "decision_time_utc": outcome.decision.isoformat(timespec="seconds"),
        "late": outcome.run_at > outcome.decision,
        "mode": outcome.mode,
        "skipped": outcome.forecast is None,
        "problems": outcome.problems,
        "model": outcome.model.folder.name,
        "model_card_sha256": hashlib.sha256(card_file.read_bytes()).hexdigest(),
        "code_commit": git_output("rev-parse", "HEAD"),
        "lightgbm_version": lgb.__version__,
        "lightgbm_version_frozen_with": outcome.model.card.get("lightgbm_version"),
        **outcome.notes,
    }
    if outcome.forecast is not None:
        csv_text = outcome.forecast.to_csv(index=False, lineterminator="\n")
        csv_path.write_bytes(csv_text.encode("utf-8"))
        record["planned_mwh_sold"] = round(
            float(outcome.forecast["plan_mwh"].clip(lower=0).sum()), 3
        )
    json_path.write_bytes((json.dumps(record, indent=2) + "\n").encode("utf-8"))
    return (csv_path if outcome.forecast is not None else None), json_path


def main(argv: Sequence[str] | None = None) -> int:
    """Forecast one day. Returns 1 if inputs could not be fetched, otherwise 0 (a skipped
    day is a valid, recorded outcome)."""
    parser = argparse.ArgumentParser(prog="ukpower-live", description=__doc__)
    parser.add_argument("--target-day", type=date.fromisoformat, help="default: tomorrow (UK)")
    parser.add_argument("--model", type=Path, help="frozen model folder (default: newest)")
    parser.add_argument(
        "--from-landing",
        type=Path,
        help="replay from a landing folder instead of fetching (for testing)",
    )
    parser.add_argument("--keep-inputs", type=Path, help="keep the fetched files in this folder")
    parser.add_argument(
        "--practice",
        action="store_true",
        help="a test run: saved in live/practice, not part of the forward test",
    )
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)

    settings = load_settings()
    setup_logging(PROJECT_ROOT / "logs", args.log_level)
    run_at = datetime.now(UTC).replace(microsecond=0)
    target = args.target_day or run_at.astimezone(settings.tz).date() + timedelta(days=1)
    decision = decision_time_utc(target, settings.decision_time_local, settings.tz)
    model = FrozenForecaster.load(args.model or newest_frozen_model())
    names = [loc.name for loc in settings.open_meteo.locations]

    if args.from_landing:
        outcome = Outcome(target, run_at, decision, "replay from saved files (test only)", model)
        raw = read_landing(args.from_landing, names, target - timedelta(days=40), target)
    else:
        mode = "practice (not part of the forward test)" if args.practice else "live"
        outcome = Outcome(target, run_at, decision, mode, model)
        with tempfile.TemporaryDirectory() as tmp:
            root = args.keep_inputs or Path(tmp)
            summary = fetch_inputs(settings, target, min(run_at, decision), root)
            summary.log()
            outcome.notes["fetch_failures"] = [
                f"{o.source} {o.day}: {o.error}" for o in summary.failed
            ]
            raw = read_landing(root, names)
    forecast_day(raw, settings, model, outcome)
    out_dir = PRACTICE_DIR if args.from_landing or args.practice else LIVE_DIR
    csv_path, json_path = save(outcome, out_dir / target.isoformat())

    status = "SKIPPED: " + "; ".join(outcome.problems) if outcome.forecast is None else "saved"
    print(
        f"Forecast for {target} ({outcome.mode}), run {run_at:%Y-%m-%d %H:%M} UTC, "
        f"decision {decision:%Y-%m-%d %H:%M} UTC{' LATE' if run_at > decision else ''}: {status}"
    )
    if outcome.forecast is not None:
        f = outcome.forecast
        print(
            f"  median £{f[MEDIAN].min():.2f} to £{f[MEDIAN].max():.2f}, "
            f"typical £{f[PROFILE].min():.2f} to £{f[PROFILE].max():.2f}"
        )
        print(
            f"  battery plan: sells {f['plan_mwh'].clip(lower=0).sum():.2f} MWh, "
            f"buys {-f['plan_mwh'].clip(upper=0).sum():.2f} MWh"
        )
    written = [str(p.relative_to(PROJECT_ROOT)) for p in (csv_path, json_path) if p]
    print(f"  files: {', '.join(written)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
