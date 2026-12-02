"""Freeze the forecaster for the live test: train once, save the models and a model card.

The same five models as the backtest's headline (docs/experiments.md, variants 2, 3 and 5):
the residual median and the 10, 25, 75 and 90% levels. Not calibrated: variant 4 (monthly
calibration) was not adopted, and the published ranges are the plain levels, sorted per half
hour. Same settings, same code (fit_gbm), trained once on every day allowed.

Features come from the Python builder (src/ukpower/features), which reproduces Gold exactly,
so days after the Gold export can be used. Labels are the newest settled price per half hour,
except an exact £0.00 from the BM or II run, which is a placeholder (docs/data_sources.md).

Run (after an incremental download):
    python -m ukpower.forecast.freeze
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import lightgbm as lgb
import pandas as pd

from ukpower.config import PROJECT_ROOT, ForecastSettings, Settings, load_settings
from ukpower.features.build import FeatureSettings, build_features
from ukpower.features.raw import read_landing
from ukpower.forecast.data import TARGET, feature_columns
from ukpower.forecast.evaluate import PROFILE, RESIDUAL, add_profile
from ukpower.forecast.models import FittedModel, fit_gbm
from ukpower.forecast.ranges import QUANTILES, qcol
from ukpower.logging_setup import setup_logging

logger = logging.getLogger(__name__)

#: Runs whose exact £0.00 is a placeholder, not a price (all 18 checked were replaced by SF).
EARLY_RUNS = ("BM", "II")
ZERO = 0.005
FROZEN_DIR = PROJECT_ROOT / "models" / "frozen"
#: What can change a model: code, settings and dependencies (not the models folder itself).
CODE_PATHS = ("src", "config", "scripts", "pyproject.toml")


@dataclass(frozen=True)
class FrozenModel:
    """One trained level: its name, the level and the model."""

    name: str
    level: float
    model: FittedModel


@dataclass
class TrainingData:
    """The training table and what went into it, for the model card."""

    frame: pd.DataFrame
    placeholder_zeros: int
    run_types: dict[str, int] = field(default_factory=dict)


def settled_labels(raw: pd.DataFrame) -> tuple[pd.DataFrame, int]:
    """Newest settled price per half hour (03_silver cell 22), placeholder zeros made blank.

    Returns the labels and how many placeholder zeros were blanked.
    """
    newest = raw.sort_values("_fetched_at", ascending=False, kind="mergesort").drop_duplicates(
        ["settlementDate", "settlementPeriod"]
    )
    labels = pd.DataFrame(
        {
            "settlement_date": pd.to_datetime(newest["settlementDate"]),
            "settlement_period": newest["settlementPeriod"].astype(int),
            TARGET: newest["systemSellPrice"].astype(float),
            "target_run_type": newest["runType"],
        }
    )
    placeholder = labels["target_run_type"].isin(EARLY_RUNS) & (labels[TARGET].abs() < ZERO)
    labels.loc[placeholder, TARGET] = float("nan")
    return labels.reset_index(drop=True), int(placeholder.sum())


def training_data(
    settings: Settings, last_label_day: date, landing: Path | None = None
) -> TrainingData:
    """Features for every day from the backfill start, with labels up to last_label_day.

    Days after last_label_day keep no label, so they can never be learned from.
    """
    names = [loc.name for loc in settings.open_meteo.locations]
    raw = read_landing(landing or settings.data_path / "landing", names)
    days = list(pd.date_range(settings.backfill_start_date, last_label_day).date)
    features = build_features(raw, FeatureSettings.from_settings(settings), days)
    labels, zeros = settled_labels(raw.settled_prices)
    frame = features.merge(
        labels, on=["settlement_date", "settlement_period"], how="left", validate="one_to_one"
    )
    frame = frame[frame["settlement_date"].dt.date <= last_label_day]
    cfg = settings.forecast
    frame = add_profile(frame, cfg.label_gap_days, cfg.profile_days)
    runs = frame["target_run_type"].value_counts().to_dict()
    return TrainingData(frame=frame, placeholder_zeros=zeros, run_types=runs)


def model_features(frame: pd.DataFrame) -> list[str]:
    """The residual variant's inputs: every allowed feature, with the typical price last."""
    base = [c for c in feature_columns(frame) if c != PROFILE]
    return [*base, PROFILE]


def train(frame: pd.DataFrame, cfg: ForecastSettings) -> list[FrozenModel]:
    """The median (l1) and the quantile levels, each fitted as in the walk forward test."""
    features = model_features(frame)
    train_rows = frame.assign(**{RESIDUAL: frame[TARGET] - frame[PROFILE]})
    out = []
    for level in QUANTILES:
        objective, alpha = ("l1", None) if level == 0.5 else ("quantile", level)
        model = fit_gbm(train_rows, features, cfg.lightgbm, objective, alpha, target=RESIDUAL)
        out.append(FrozenModel(qcol("lgbm", level), level, model))
        logger.info("Trained %s: %d trees", out[-1].name, model.best_iteration)
    return out


def git_output(*args: str) -> str:
    """A git command's output in the project folder, or "unknown" if git is unavailable."""
    try:
        result = subprocess.run(  # noqa: S603 - fixed git command, no user input
            ["git", *args],  # noqa: S607 - git from PATH, as in any developer setup
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def save(
    models: list[FrozenModel],
    data: TrainingData,
    cfg: ForecastSettings,
    freeze_day: date,
    last_label_day: date,
    folder: Path,
) -> Path:
    """Write each model as LightGBM text and a model card. Never overwrites a frozen model.

    Raises:
        FileExistsError: if the folder already exists.
    """
    if folder.exists():
        raise FileExistsError(f"{folder} already exists: a frozen model is never overwritten")
    # Read git before writing anything, so the new files are not counted as changes.
    commit = git_output("rev-parse", "HEAD")
    changed = git_output("status", "--porcelain", "--untracked-files=no", "--", *CODE_PATHS)
    folder.mkdir(parents=True)
    frame = data.frame
    learnable = frame[TARGET].notna() & frame[PROFILE].notna()
    files = {}
    for m in models:
        path = folder / f"{m.name}.txt"
        # Written with Linux line endings on every machine, so the fingerprint below matches
        # the file in git (which stores LF) wherever the model is checked.
        text = m.model.booster.model_to_string(num_iteration=m.model.best_iteration)
        path.write_bytes(text.replace("\r\n", "\n").encode("utf-8"))
        files[m.name] = {
            "file": path.name,
            "level": m.level,
            "trees": m.model.best_iteration,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        }
    card = {
        "freeze_day": freeze_day.isoformat(),
        "created_at_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "git_commit": commit,
        "git_code_changed_since_commit": changed not in ("", "unknown"),
        "lightgbm_version": lgb.__version__,
        "pandas_version": pd.__version__,
        "training": {
            "first_day": frame["settlement_date"].min().date().isoformat(),
            "last_label_day": last_label_day.isoformat(),
            "half_hours_learned_from": int(learnable.sum()),
            "label_run_types": {k: int(v) for k, v in data.run_types.items()},
            "placeholder_zeros_blanked": data.placeholder_zeros,
        },
        "settings": {
            "label_gap_days": cfg.label_gap_days,
            "profile_days": cfg.profile_days,
            "lightgbm": cfg.lightgbm.model_dump(),
        },
        "features": models[0].model.features,
        "models": files,
    }
    (folder / "model_card.json").write_bytes((json.dumps(card, indent=2) + "\n").encode("utf-8"))
    return folder


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ukpower-freeze", description=__doc__)
    parser.add_argument(
        "--freeze-day",
        type=date.fromisoformat,
        default=date.today(),
        help="the decision day the freeze stands in for (default: today)",
    )
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)

    settings = load_settings()
    setup_logging(PROJECT_ROOT / "logs", args.log_level)
    cfg = settings.forecast
    # As in the walk forward test: newest label = decision day minus the label gap.
    last_label_day = args.freeze_day - timedelta(days=cfg.label_gap_days)
    data = training_data(settings, last_label_day)
    models = train(data.frame, cfg)
    folder = save(
        models, data, cfg, args.freeze_day, last_label_day, FROZEN_DIR / args.freeze_day.isoformat()
    )

    card = json.loads((folder / "model_card.json").read_text(encoding="utf-8"))
    print(f"\nFrozen model saved in {folder.relative_to(PROJECT_ROOT)}")
    print(
        f"Trained on {card['training']['first_day']} to {card['training']['last_label_day']}: "
        f"{card['training']['half_hours_learned_from']:,} half hours"
    )
    print(
        f"Label runs: {card['training']['label_run_types']} | placeholder zeros blanked: "
        f"{card['training']['placeholder_zeros_blanked']}"
    )
    for name, m in card["models"].items():
        print(f"  {name}: {m['trees']} trees")
    print(f"Git commit: {card['git_commit']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
