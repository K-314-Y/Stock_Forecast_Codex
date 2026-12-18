"""One-shot synthetic comparison. No promotion or resume API."""
from dataclasses import asdict, dataclass, replace
import json
import math
import os
from pathlib import Path

import numpy as np

from engine import v10_scheduled_retraining as schedule
from engine import v10_tpe_loop as loop
from engine.v10_model_research import ResearchConfig
from engine.v10_optuna_search import OptunaSearchConfig

old = loop.old


@dataclass(frozen=True)
class _Protocol:
    folds: tuple = (6, 7)
    minimum: float = 0.001
    tolerance: float = 0.002
    block: int = 3
    draws: int = 5000
    seed: int = 314
    budget: int = 3


def _daily(plan, cold, warm, cfg):
    keys, dates = plan["keys"], plan["dates"]
    if not keys or len(set(keys)) != len(keys) or len(keys) != len(dates):
        raise ValueError("Invalid evaluation rows")
    losses = []
    for arm, result in enumerate((cold, warm)):
        if (result["outer_keys"] != keys or result["outer_dates"] != dates
                or result["outer_hash"] != plan["outer_hash"]
                or result["plan_hash"] != loop.digest(plan["identity"])
                or len(result["trials"]) != cfg.budget
                or result["history_count"] not in ((1, 2) if arm else (0,))):
            raise ValueError("Unpaired runs")
        values = np.asarray(result["outer_losses"], dtype=float)
        if (values.shape != (len(keys),) or not np.isfinite(values).all()
                or (values < 0).any()
                or not math.isclose(values.mean(), result["outer_logloss"], abs_tol=1e-14)):
            raise ValueError("Invalid row losses")
        losses.append(values)
    days, idx, counts = np.unique(dates, return_inverse=True, return_counts=True)
    return np.bincount(idx, weights=losses[0] - losses[1]), counts


def _gate(series, cfg):
    if tuple(series) != cfg.folds or len(series) < 2 or cfg.block < 1:
        raise ValueError("Invalid folds or block")
    rng = np.random.default_rng(cfg.seed)
    numerator = np.zeros(cfg.draws)
    denominator = np.zeros(cfg.draws)
    total = weight = 0
    deltas = {}
    for fold, (sums, counts) in series.items():
        n = len(counts)
        if (n <= cfg.block or sums.shape != (n,) or counts.shape != (n,)
                or not np.isfinite(sums).all() or not np.isfinite(counts).all()
                or (counts <= 0).any()):
            raise ValueError("Invalid daily series")
        # Circular moving blocks within each fold, preserving its day count.
        starts = rng.integers(n, size=(cfg.draws, math.ceil(n / cfg.block), 1))
        idx = ((starts + np.arange(cfg.block)) % n).reshape(cfg.draws, -1)[:, :n]
        numerator += sums[idx].sum(axis=1)
        denominator += counts[idx].sum(axis=1)
        total += sums.sum()
        weight += counts.sum()
        deltas[fold] = float(sums.sum() / counts.sum())
    low, high = np.percentile(numerator / denominator, [2.5, 97.5]).tolist()
    worst = min(deltas, key=deltas.get)
    return dict(delta=float(total / weight), ci95=[low, high], fold_delta=deltas,
                worst_fold=worst, candidate_eligible=low > cfg.minimum
                and deltas[worst] >= -cfg.tolerance)


def scheduled_folds(data, scheduled_dates):
    """Last two complete blocks, both inside the scheduler's fresh holdout."""
    dates = sorted({r.prediction_date for r in data.rows})
    end = (len(dates) - 90) // 10
    if end < 8 or not set(dates[90 + 10 * (end - 2):90 + 10 * end]) <= set(scheduled_dates):
        raise ValueError("Need two fresh complete outer folds after 150 training dates")
    return end - 2, end - 1


def _validate_external_fixture(fixture):
    # A dangling marker still identifies a reserved location.
    if os.path.lexists(fixture / schedule.COMMITTED_FILENAME) or any(
        os.path.lexists(directory / schedule.SENTINEL_FILENAME)
        for directory in (fixture, *fixture.parents)
    ):
        raise ValueError("Managed fixture reserved for scheduler")


def run_gate(manifest, output, *, scheduled_dates=None):
    """Use a dedicated private fixture directory and a fresh external output."""
    return _run_gate(manifest, output, scheduled_dates, committed=False)


def _run_gate(manifest, output, scheduled_dates, *, committed):
    cfg = _Protocol()
    path = Path(manifest)
    fixture = old._validate_study_dir_path(path.parent)
    root = old._validate_study_dir_path(output)
    if fixture.is_relative_to(root) or root.is_relative_to(fixture):
        raise ValueError("Require separate fixture and output directories")
    if path.is_symlink() or any(root.iterdir()):
        raise ValueError("Require regular manifest and fresh output")
    if not committed:
        _validate_external_fixture(fixture)
    elif not (fixture / schedule.COMMITTED_FILENAME).is_file():
        raise ValueError("Committed fixture reserved for scheduler")
    rc = ResearchConfig(synthetic_only=True, outer_min_train_days=90,
                        outer_test_days=10, inner_test_days=10, inner_folds=2,
                        train_windows=(None,), master_seed=42)
    config = OptunaSearchConfig(root, rc, cfg.budget)
    config.validate()
    data = old.load_and_validate_dataset(path, max_retries=0, backoff_seconds=0, retry_counter=[0])
    old._validate_synthetic_only(path, data, True)
    if scheduled_dates is not None:
        cfg = replace(cfg, folds=scheduled_folds(data, scheduled_dates))
    lgb, version = old._import_lightgbm()
    families = ["logistic", "random_forest"] + (["lightgbm"] if lgb is not None else [])
    plans = {}
    seen = set()
    for fold in cfg.folds:
        identity, _, splits, test = loop._plan(data, config, fold, families, version)
        prior = fold - loop.PRIOR_LAG
        past_id, train, _, past_test = loop._plan(data, config, prior, families, version)
        loop._check_boundary(train + past_test, splits)
        keys = [r.row_key for r in test]
        dates = [str(r.prediction_date) for r in test]
        if (len(set(keys)) != len(keys) or seen.intersection(dates)
                or set(keys).intersection(r.row_key for _, _, val, _, _ in splits for r in val)
                or past_id["valid_windows"] != identity["valid_windows"]):
            raise ValueError("Invalid fold alignment")
        seen.update(dates)
        plans[fold] = dict(identity=identity, prior=prior, prior_identity=past_id,
                           keys=keys, dates=dates, outer_hash=old._rows_digest(test))

    frozen = dict(protocol=asdict(cfg), plans=plans, gate=loop._sha(__file__),
                  loop=loop._sha(loop.__file__))
    sha = loop.digest(frozen)
    # The scheduler has already reserved the source fixture under its lock.
    # Only its verified snapshot uses an output-side protocol marker.
    marker_dir = root if committed else fixture
    marker = marker_dir / ".v10-outer-used.json"
    try:
        fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as exc:
        raise ValueError("Outer evaluation already reserved") from exc
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(dict(sha256=sha, frozen=frozen), stream, allow_nan=False)
        stream.flush()
        os.fsync(stream.fileno())
    schedule._fsync_dir(marker_dir)

    series, diagnostics = {}, {}
    for fold, plan in plans.items():
        def run(name, index, history=None):
            directory = root / f"{fold}-{name}"
            directory.mkdir(mode=0o700)
            return loop.run_loop(path, replace(config, study_dir=directory), index,
                                 history=history, evaluate_outer=name != "prior")

        run("prior", plan["prior"])
        cold = run("cold", fold)
        warm = run("warm", fold, (root / f"{fold}-prior", plan["prior"]))
        series[fold] = _daily(plan, cold, warm, cfg)
        diagnostics[fold] = dict(cold=cold["outer_logloss"], warm=warm["outer_logloss"],
                                 baseline=cold["baseline_logloss"])
    return dict(status=old.STATUS_DEV_SYNTHETIC, protocol_sha256=sha,
                diagnostics=diagnostics, **_gate(series, cfg))
