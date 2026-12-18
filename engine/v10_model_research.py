"""Conservative synthetic-only development research engine for v10 models."""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
import dataclasses
from datetime import date, datetime, timezone
import hashlib
import importlib
import json
import math
from pathlib import Path
import platform
import re
from typing import Any

import numpy as np
import sklearn
from sklearn.ensemble import RandomForestClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

from engine.v10_scheduled_retraining import (
    DatasetRow,
    FIXED_CLASSES,
    ValidatedDataset,
    evaluate_predictions,
    load_and_validate_dataset,
)

ENGINE_VERSION = "0.1.0-dev-synthetic"
STATUS_DEV_SYNTHETIC = "DEVELOPMENT_ONLY_SYNTHETIC"
PROB_EPS = 1e-6
DEFAULT_TRAIN_WINDOWS: tuple[int | None, ...] = (60, 120, 240, None)
CLASS_TO_IDX = {cls: idx for idx, cls in enumerate(FIXED_CLASSES)}
SYNTHETIC_SYMBOL_RE = re.compile(
    r"^(SYNTH|SYN|SIM|MOCK|DUMMY|TEST|FAKE|ARTIFICIAL)([_-]?[A-Z0-9]+)*$",
    re.IGNORECASE,
)
_REAL_TOKENS = frozenset({
    "real", "live", "prod", "production", "official", "market", "jquants",
    "yfinance", "yahoo", "stooq", "edinet", "bloomberg", "polygon", "alpaca",
    "actual", "frozen", "broker",
})
_SYNTHETIC_TOKENS = frozenset({
    "synthetic", "synth", "sim", "simulated", "mock", "dummy", "test", "fake", "artificial",
})
_FORBIDDEN_PATH_SEGMENTS = frozenset({
    "official", "frozen", "production", "prod", "real_data", "market_data", "jquants", "yfinance", "live",
})


@dataclasses.dataclass(frozen=True)
class ResearchConfig:
    outer_min_train_days: int = 320
    outer_test_days: int = 20
    inner_test_days: int = 20
    inner_folds: int = 2
    train_windows: tuple[int | None, ...] = DEFAULT_TRAIN_WINDOWS
    master_seed: int = 42
    prob_eps: float = PROB_EPS
    synthetic_only: bool = False

    def validate(self) -> None:
        if self.synthetic_only is not True:
            raise ValueError("synthetic_only runtime flag must be strictly True")
        for name in ("outer_min_train_days", "outer_test_days", "inner_test_days", "inner_folds"):
            val = getattr(self, name)
            if isinstance(val, bool) or not isinstance(val, int) or val < 1:
                raise ValueError(f"{name} must be a positive integer")
        if len(set(self.train_windows)) != len(self.train_windows):
            raise ValueError("Duplicate train windows")
        if not self.train_windows:
            raise ValueError("train_windows must be non-empty")
        for win in self.train_windows:
            if win is not None and (isinstance(win, bool) or not isinstance(win, int) or win < 1):
                raise ValueError(f"Invalid train window: {win!r}")
        if self.prob_eps != PROB_EPS:
            raise ValueError("Use the common fixed probability clip epsilon")
        if not (0.0 < float(self.prob_eps) < 0.5):
            raise ValueError("prob_eps must be in (0, 0.5)")


def _parse_date(val: Any) -> date:
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    return date.fromisoformat(str(val))


def _parse_utc(val: Any) -> datetime:
    dt = val if isinstance(val, datetime) else datetime.fromisoformat(str(val).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError(f"Timestamp must be timezone-aware UTC: {val!r}")
    return dt.astimezone(timezone.utc)


def _to_jsonable(obj: Any) -> Any:
    if dataclasses.is_dataclass(obj):
        return _to_jsonable(dataclasses.asdict(obj))
    if isinstance(obj, Mapping):
        return {str(k): _to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_jsonable(v) for v in obj]
    if isinstance(obj, np.ndarray):
        return _to_jsonable(obj.tolist())
    if isinstance(obj, (np.floating, float)):
        fval = float(obj)
        if not math.isfinite(fval):
            raise ValueError(f"Non-finite float in output: {fval!r}")
        return fval
    if isinstance(obj, (np.integer, int)) and not isinstance(obj, bool):
        return int(obj)
    if isinstance(obj, (date, datetime)):
        return obj.isoformat()
    return obj


def _canonical_sha256(payload: Any) -> str:
    raw = json.dumps(_to_jsonable(payload), sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def derive_seed(master_seed: int, fold_id: str, candidate_id: str) -> int:
    digest = hashlib.sha256(f"{int(master_seed)}|{fold_id}|{candidate_id}".encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "big") % (2**31 - 1)


def _tokenize(text: str) -> set[str]:
    return {t for t in re.split(r"[^a-z0-9]+", text.lower()) if t}


def _validate_synthetic_only(manifest_path: Path, dataset: ValidatedDataset, synthetic_only: bool) -> None:
    if synthetic_only is not True:
        raise ValueError("synthetic_only runtime flag must be strictly True")
    if not dataset.rows:
        raise ValueError("Dataset contains no rows")
    raw_manifest = dataset.manifest_raw
    if not isinstance(raw_manifest, dict):
        raise ValueError("Manifest JSON must be an object")
    for key in ("synthetic", "is_synthetic"):
        if key in raw_manifest and raw_manifest[key] is not True:
            raise ValueError(f"Manifest field {key!r} is not True; non-synthetic data rejected")
    for key in ("official", "is_official", "production", "is_production", "real", "is_real", "real_data", "live"):
        if raw_manifest.get(key) is True:
            raise ValueError(f"Manifest field {key!r} indicates non-synthetic data")
    source_keys = {
        "source", "data_source", "dataset_source", "dataset_kind", "kind",
        "data_kind", "origin", "data_origin", "dataset_type", "provider", "feed",
    }
    for key in (*source_keys, "environment", "env", "tier", "data_tier", "universe", "version", "name", "dataset_id"):
        val = raw_manifest.get(key)
        if isinstance(val, str):
            tokens = _tokenize(val)
            if tokens & _REAL_TOKENS:
                raise ValueError(f"Manifest field {key!r}={val!r} rejected as non-synthetic")
            if key in source_keys and not (tokens & _SYNTHETIC_TOKENS):
                raise ValueError(f"Manifest field {key!r}={val!r} is not explicitly synthetic")
    paths = [manifest_path.resolve(), dataset.csv_path.resolve()]
    for pkey in ("csv_path", "dataset_path", "data_path"):
        if isinstance(raw_manifest.get(pkey), str):
            paths.append(Path(raw_manifest[pkey]))
    for path in paths:
        if {part.lower() for part in path.parts} & _FORBIDDEN_PATH_SEGMENTS:
            raise ValueError(f"Path {str(path)!r} contains forbidden non-synthetic segment")
    bad_symbols = sorted({str(r.symbol) for r in dataset.rows if not SYNTHETIC_SYMBOL_RE.match(str(r.symbol))})
    if bad_symbols:
        raise ValueError(f"Non-synthetic symbols rejected: {bad_symbols[:5]}")


def _import_lightgbm() -> tuple[Any | None, str | None]:
    try:
        mod = importlib.import_module("lightgbm")
    except ModuleNotFoundError as exc:
        if exc.name == "lightgbm":
            return None, None
        raise
    return mod, str(getattr(mod, "__version__", "unknown"))


def _build_candidate_grid(train_windows: Sequence[int | None]) -> list[dict[str, Any]]:
    specs = [
        ("logistic", "c_0.1", {"C": 0.1}),
        ("logistic", "c_1.0", {"C": 1.0}),
        ("random_forest", "d_3", {"max_depth": 3, "n_estimators": 50, "min_samples_leaf": 5, "n_jobs": 1}),
        ("random_forest", "d_6", {"max_depth": 6, "n_estimators": 50, "min_samples_leaf": 5, "n_jobs": 1}),
        ("lightgbm", "d_3", {"max_depth": 3, "num_leaves": 8, "n_estimators": 50, "min_child_samples": 10, "n_jobs": 1, "verbosity": -1, "deterministic": True}),
        ("lightgbm", "d_6", {"max_depth": 6, "num_leaves": 31, "n_estimators": 50, "min_child_samples": 10, "n_jobs": 1, "verbosity": -1, "deterministic": True}),
    ]
    grid: list[dict[str, Any]] = []
    for family, tag, params in specs:
        for win in train_windows:
            w_tag = "all" if win is None else str(win)
            grid.append({
                "candidate_id": f"{family}__{tag}__w_{w_tag}",
                "model_family": family,
                "params": dict(params),
                "train_window_days": win,
            })
    return grid


def _extract_features(rows: Sequence[DatasetRow], feature_columns: Sequence[str]) -> np.ndarray:
    matrix = []
    for row in rows:
        feats = row.features
        if isinstance(feats, Mapping):
            vec = [float(feats[col]) for col in feature_columns]
        else:
            vec = [float(v) for v in feats]
            if len(vec) != len(feature_columns):
                raise ValueError(f"Feature length mismatch for row {row.row_key}")
        matrix.append(vec)
    arr = np.asarray(matrix, dtype=np.float64)
    if arr.ndim != 2 or not np.all(np.isfinite(arr)):
        raise ValueError("Feature matrix must be 2D and finite")
    return arr


def _align_and_validate_probs(raw_probs: Any, model_classes: Sequence[Any]) -> np.ndarray:
    probs = np.asarray(raw_probs, dtype=np.float64)
    if probs.ndim != 2 or probs.shape[1] != len(model_classes):
        raise ValueError(f"Invalid probability shape {probs.shape} for classes {list(model_classes)}")
    if not np.all(np.isfinite(probs)):
        raise ValueError("Predicted probabilities contain non-finite values")
    if np.any(probs < 0.0) or np.any(probs > 1.0):
        raise ValueError("Predicted probabilities out of [0, 1] bounds")
    if not np.allclose(probs.sum(axis=1), 1.0, atol=1e-5, rtol=0.0):
        raise ValueError("Predicted probability rows do not sum to 1")
    cls_list = list(model_classes)
    if all(isinstance(c, (int, np.integer)) for c in cls_list):
        cls_list = [FIXED_CLASSES[int(c)] for c in cls_list]
    if set(cls_list) != set(FIXED_CLASSES) or len(cls_list) != len(FIXED_CLASSES):
        raise ValueError(f"Model classes {cls_list} do not match FIXED_CLASSES {list(FIXED_CLASSES)}")
    order = [cls_list.index(c) for c in FIXED_CLASSES]
    return np.ascontiguousarray(probs[:, order], dtype=np.float64)


def _fit_and_predict(
    spec: Mapping[str, Any],
    X_train: np.ndarray,
    y_train: list[str],
    X_eval: np.ndarray,
    seed: int,
    lgb_mod: Any | None,
) -> np.ndarray:
    family = spec["model_family"]
    params = spec["params"]
    if family == "logistic":
        model = Pipeline([
            ("scaler", StandardScaler()),
            ("model", LogisticRegression(C=params["C"], solver="lbfgs", max_iter=1000, random_state=seed)),
        ])
        model.fit(X_train, y_train)
        return _align_and_validate_probs(model.predict_proba(X_eval), model.classes_)
    if family == "random_forest":
        model = RandomForestClassifier(
            max_depth=params["max_depth"],
            n_estimators=params["n_estimators"],
            min_samples_leaf=params["min_samples_leaf"],
            n_jobs=1,
            random_state=seed,
        )
        model.fit(X_train, y_train)
        return _align_and_validate_probs(model.predict_proba(X_eval), model.classes_)
    if family == "lightgbm":
        if lgb_mod is None:
            raise RuntimeError("lightgbm module is unavailable")
        y_idx = np.asarray([CLASS_TO_IDX[lbl] for lbl in y_train], dtype=np.int64)
        model = lgb_mod.LGBMClassifier(
            objective="multiclass",
            num_class=len(FIXED_CLASSES),
            max_depth=params["max_depth"],
            num_leaves=params["num_leaves"],
            n_estimators=params["n_estimators"],
            min_child_samples=params["min_child_samples"],
            n_jobs=1,
            verbosity=-1,
            deterministic=True,
            force_col_wise=True,
            random_state=seed,
        )
        model.fit(X_train, y_idx)
        return _align_and_validate_probs(model.predict_proba(X_eval), model.classes_)
    raise ValueError(f"Unsupported model family: {family}")


def _serialize_metrics(metrics: Any) -> dict[str, Any]:
    raw = dataclasses.asdict(metrics) if dataclasses.is_dataclass(metrics) else dict(metrics)
    return _to_jsonable(raw)


def _extract_logloss(metrics: Mapping[str, Any]) -> float:
    for key in ("logloss", "log_loss", "multiclass_logloss", "multiclass_log_loss", "nll"):
        if key in metrics:
            val = float(metrics[key])
            if not math.isfinite(val):
                raise ValueError(f"Non-finite logloss: {val}")
            return val
    raise KeyError(f"Logloss key missing from evaluate_predictions output: {sorted(metrics)}")


def _purge_train_rows(
    pool_rows: Sequence[DatasetRow],
    eval_rows: Sequence[DatasetRow],
) -> tuple[list[DatasetRow], date, datetime, int]:
    eval_start = min(_parse_date(r.prediction_date) for r in eval_rows)
    min_cutoff = min(_parse_utc(r.prediction_cutoff_utc) for r in eval_rows)
    before = [r for r in pool_rows if _parse_date(r.prediction_date) < eval_start]
    eligible = [
        r for r in before
        if _parse_date(r.target_date) < eval_start and _parse_utc(r.label_available_utc) < min_cutoff
    ]
    return eligible, eval_start, min_cutoff, len(before) - len(eligible)


def _apply_window(
    eligible_rows: Sequence[DatasetRow],
    window_days: int | None,
    scope: str,
) -> tuple[list[DatasetRow] | None, str | None]:
    if not eligible_rows:
        return None, f"empty_eligible_train:{scope}"
    if window_days is None:
        selected = list(eligible_rows)
    else:
        dates = sorted({_parse_date(r.prediction_date) for r in eligible_rows})
        if len(dates) < window_days:
            return None, f"insufficient_window_dates:{scope}:required={window_days},available={len(dates)}"
        keep = set(dates[-window_days:])
        selected = [r for r in eligible_rows if _parse_date(r.prediction_date) in keep]
    present = {r.label for r in selected}
    missing = [c for c in FIXED_CLASSES if c not in present]
    if missing:
        return None, f"missing_classes:{scope}:missing={','.join(missing)}"
    return selected, None


def _date_bounds(rows: Sequence[DatasetRow]) -> list[str]:
    dates = sorted({_parse_date(r.prediction_date) for r in rows})
    return [dates[0].isoformat(), dates[-1].isoformat()]


def _baseline_probs(train_rows: Sequence[DatasetRow], n_eval: int) -> tuple[np.ndarray, dict[str, float]]:
    total = float(len(train_rows))
    freqs = {cls: sum(1 for r in train_rows if r.label == cls) / total for cls in FIXED_CLASSES}
    vec = np.asarray([freqs[cls] for cls in FIXED_CLASSES], dtype=np.float64)
    probs = _align_and_validate_probs(np.tile(vec, (n_eval, 1)), FIXED_CLASSES)
    return probs, freqs


def run_research(manifest_path: str | Path, config: ResearchConfig) -> dict[str, Any]:
    config.validate()
    mpath = Path(manifest_path)
    dataset = load_and_validate_dataset(mpath, max_retries=0, backoff_seconds=0, retry_counter=[0])
    _validate_synthetic_only(mpath, dataset, config.synthetic_only)

    rows = sorted(dataset.rows, key=lambda r: (_parse_date(r.prediction_date), str(r.symbol), str(r.row_key)))
    feature_columns = list(dataset.feature_columns)
    unique_dates = sorted({_parse_date(r.prediction_date) for r in rows})
    if len(unique_dates) < config.outer_min_train_days + config.outer_test_days:
        raise ValueError("Insufficient unique prediction dates for at least one outer test block")

    outer_blocks: list[list[date]] = []
    pos = config.outer_min_train_days
    while pos + config.outer_test_days <= len(unique_dates):
        outer_blocks.append(unique_dates[pos : pos + config.outer_test_days])
        pos += config.outer_test_days
    excluded_tail_dates = unique_dates[pos:]
    excluded_tail_set = set(excluded_tail_dates)
    excluded_tail_rows = [r for r in rows if _parse_date(r.prediction_date) in excluded_tail_set]

    lgb_mod, lgb_ver = _import_lightgbm()
    candidates = _build_candidate_grid(config.train_windows)
    outer_results: list[dict[str, Any]] = []
    pooled_y_true: list[str] = []
    pooled_model_probs: list[np.ndarray] = []
    pooled_base_probs: list[np.ndarray] = []
    pooled_predictions: list[dict[str, Any]] = []
    pooled_row_keys: list[str] = []

    for outer_idx, test_dates in enumerate(outer_blocks):
        outer_id = f"outer_{outer_idx}"
        test_date_set = set(test_dates)
        outer_test_rows = [r for r in rows if _parse_date(r.prediction_date) in test_date_set]
        outer_train, _, outer_min_cutoff, outer_purged = _purge_train_rows(rows, outer_test_rows)
        missing_full = [c for c in FIXED_CLASSES if c not in {r.label for r in outer_train}]
        if not outer_train or missing_full:
            raise ValueError(f"{outer_id}: full-period eligible train missing required classes: {missing_full}")

        outer_train_dates = sorted({_parse_date(r.prediction_date) for r in outer_train})
        inner_needed = config.inner_folds * config.inner_test_days
        if len(outer_train_dates) <= inner_needed:
            raise ValueError(f"{outer_id}: insufficient outer train dates ({len(outer_train_dates)}) for inner CV")
        inner_start_idx = len(outer_train_dates) - inner_needed
        inner_splits = []
        for k in range(config.inner_folds):
            vdates = set(outer_train_dates[inner_start_idx + k * config.inner_test_days : inner_start_idx + (k + 1) * config.inner_test_days])
            val_rows = [r for r in outer_train if _parse_date(r.prediction_date) in vdates]
            tr_rows, _, min_cut, purged = _purge_train_rows(outer_train, val_rows)
            inner_splits.append((f"{outer_id}_inner_{k}", tr_rows, val_rows, min_cut, purged))

        inner_trials: list[dict[str, Any]] = []
        eligible_trials: list[dict[str, Any]] = []
        for spec in candidates:
            cid = spec["candidate_id"]
            win = spec["train_window_days"]
            if spec["model_family"] == "lightgbm" and lgb_mod is None:
                inner_trials.append({
                    **spec, "status": "skipped", "exclusion_reason": "optional_dependency_missing:lightgbm",
                    "inner_pooled_logloss": None, "inner_pooled_metrics": None, "folds": [],
                })
                continue
            fold_logs: list[dict[str, Any]] = []
            validation_keys: list[str] = []
            y_acc: list[str] = []
            p_acc: list[np.ndarray] = []
            excl_reason: str | None = None
            for fid, tr_eligible, val_rows, min_cut, purged in inner_splits:
                tr_win, reason = _apply_window(tr_eligible, win, fid)
                if reason is not None or tr_win is None:
                    excl_reason = reason
                    fold_logs.append({
                        "inner_fold_id": fid, "status": "excluded", "reason": reason,
                        "val_date_range": _date_bounds(val_rows), "val_row_count": len(val_rows),
                        "purged_row_count": purged, "min_val_cutoff_utc": min_cut.isoformat(),
                    })
                    break
                seed = derive_seed(config.master_seed, fid, cid)
                probs = _fit_and_predict(
                    spec, _extract_features(tr_win, feature_columns), [r.label for r in tr_win],
                    _extract_features(val_rows, feature_columns), seed, lgb_mod,
                )
                y_val = [r.label for r in val_rows]
                if probs.shape[0] != len(val_rows):
                    raise ValueError("Prediction row count mismatch")
                validation_keys.extend(str(r.row_key) for r in val_rows)
                fmetrics = _serialize_metrics(evaluate_predictions(y_val, probs, eps=config.prob_eps))
                y_acc.extend(y_val)
                p_acc.append(probs)
                fold_logs.append({
                    "inner_fold_id": fid, "status": "evaluated", "reason": None, "seed": seed,
                    "train_date_range": _date_bounds(tr_win), "train_row_count": len(tr_win),
                    "val_date_range": _date_bounds(val_rows), "val_row_count": len(val_rows),
                    "purged_row_count": purged, "min_val_cutoff_utc": min_cut.isoformat(), "metrics": fmetrics,
                    "val_row_keys": [str(r.row_key) for r in val_rows],
                    "train_max_target_date": max(r.target_date for r in tr_win).isoformat(),
                    "train_max_label_available_utc": max(r.label_available_utc for r in tr_win).isoformat(),
                })
            if excl_reason is None:
                _, outer_win_reason = _apply_window(outer_train, win, f"{outer_id}_train")
                if outer_win_reason is not None:
                    excl_reason = outer_win_reason
            if excl_reason is not None:
                inner_trials.append({
                    **spec, "status": "excluded", "exclusion_reason": excl_reason,
                    "inner_pooled_logloss": None, "inner_pooled_metrics": None, "folds": fold_logs,
                })
                continue
            expected_keys = [str(r.row_key) for _, _, vs, _, _ in inner_splits for r in vs]
            if validation_keys != expected_keys or len(set(validation_keys)) != len(validation_keys):
                raise ValueError("Inner evaluation row mismatch")
            pooled_inner_metrics = _serialize_metrics(
                evaluate_predictions(y_acc, np.vstack(p_acc), eps=config.prob_eps)
            )
            trial = {
                **spec, "status": "evaluated", "exclusion_reason": None,
                "inner_pooled_logloss": _extract_logloss(pooled_inner_metrics),
                "inner_pooled_metrics": pooled_inner_metrics, "folds": fold_logs,
            }
            inner_trials.append(trial)
            eligible_trials.append(trial)

        if not eligible_trials:
            raise ValueError(f"{outer_id}: no eligible candidates completed all inner folds")
        best = min(eligible_trials, key=lambda c: (c["inner_pooled_logloss"], c["candidate_id"]))
        sel_train, sel_err = _apply_window(outer_train, best["train_window_days"], f"{outer_id}_train")
        if sel_err is not None or sel_train is None:
            raise ValueError(f"{outer_id}: selected candidate failed outer train window: {sel_err}")
        outer_seed = derive_seed(config.master_seed, outer_id, best["candidate_id"])
        model_probs = _fit_and_predict(
            best, _extract_features(sel_train, feature_columns), [r.label for r in sel_train],
            _extract_features(outer_test_rows, feature_columns), outer_seed, lgb_mod,
        )
        base_probs, base_freqs = _baseline_probs(outer_train, len(outer_test_rows))
        y_test = [r.label for r in outer_test_rows]
        row_keys = [str(r.row_key) for r in outer_test_rows]
        if model_probs.shape[0] != len(row_keys) or base_probs.shape[0] != len(row_keys):
            raise ValueError("Outer evaluation row count mismatch")
        if set(row_keys).intersection(pooled_row_keys) or len(set(row_keys)) != len(row_keys):
            raise ValueError("Outer evaluation rows overlap")
        model_metrics = _serialize_metrics(evaluate_predictions(y_test, model_probs, eps=config.prob_eps))
        base_metrics = _serialize_metrics(evaluate_predictions(y_test, base_probs, eps=config.prob_eps))

        fold_preds = [
            {"outer_fold_id": outer_id, "row_key": rk, "label": label, "model_probs": mp.tolist(), "baseline_probs": bp.tolist()}
            for rk, label, mp, bp in zip(row_keys, y_test, model_probs, base_probs, strict=True)
        ]
        pooled_y_true.extend(y_test)
        pooled_model_probs.append(model_probs)
        pooled_base_probs.append(base_probs)
        pooled_row_keys.extend(row_keys)
        pooled_predictions.extend(fold_preds)
        outer_results.append({
            "outer_fold_id": outer_id,
            "outer_test_date_range": _date_bounds(outer_test_rows),
            "outer_test_day_count": len(test_dates),
            "outer_test_row_count": len(outer_test_rows),
            "outer_eligible_train_date_range": _date_bounds(outer_train),
            "outer_eligible_train_day_count": len(outer_train_dates),
            "outer_eligible_train_row_count": len(outer_train),
            "outer_purged_row_count": outer_purged,
            "outer_min_eval_cutoff_utc": outer_min_cutoff.isoformat(),
            "selected_candidate_id": best["candidate_id"],
            "selected_candidate_inner_pooled_logloss": best["inner_pooled_logloss"],
            "selected_outer_seed": outer_seed,
            "selected_outer_train_date_range": _date_bounds(sel_train),
            "selected_outer_train_row_count": len(sel_train),
            "selected_outer_train_max_target_date": max(r.target_date for r in sel_train).isoformat(),
            "selected_outer_train_max_label_available_utc": max(r.label_available_utc for r in sel_train).isoformat(),
            "outer_test_metrics": model_metrics,
            "baseline_class_frequencies": base_freqs,
            "baseline_test_metrics": base_metrics,
            "test_row_keys": row_keys,
            "baseline_test_row_keys": list(row_keys),
            "predictions": fold_preds,
            "inner_trials": inner_trials,
        })

    cfg_dict = _to_jsonable(dataclasses.asdict(config))
    code_sha256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    return _to_jsonable({
        "status": STATUS_DEV_SYNTHETIC,
        "promoted_to_official": False,
        "synthetic_only": True,
        "evaluation_scope": "development_selection_rule_estimate_synthetic_only",
        "classes": list(FIXED_CLASSES),
        "dataset": {
            "version": dataset.version,
            "dataset_fingerprint": dataset.dataset_fingerprint,
            "manifest_sha256": dataset.manifest_sha256,
            "csv_sha256": dataset.csv_sha256,
            "feature_columns": feature_columns,
            "row_count": len(rows),
            "unique_prediction_dates": len(unique_dates),
            "date_range": [unique_dates[0].isoformat(), unique_dates[-1].isoformat()],
            "symbols": sorted({str(r.symbol) for r in rows}),
        },
        "config": cfg_dict,
        "config_sha256": _canonical_sha256({"config": cfg_dict, "candidate_grid": candidates, "lightgbm": lgb_ver}),
        "candidate_grid": candidates,
        "code": {"module": __name__, "version": ENGINE_VERSION, "code_sha256": code_sha256, "shared_engine_sha256": hashlib.sha256(Path(__file__).with_name("v10_scheduled_retraining.py").read_bytes()).hexdigest()},
        "dependencies": {
            "python": platform.python_version(),
            "numpy": np.__version__,
            "scikit_learn": sklearn.__version__,
            "lightgbm": lgb_ver,
        },
        "outer_split_summary": {
            "outer_fold_count": len(outer_results),
            "excluded_tail_dates": [d.isoformat() for d in excluded_tail_dates],
            "excluded_tail_day_count": len(excluded_tail_dates),
            "excluded_tail_row_count": len(excluded_tail_rows),
        },
        "outer_folds": outer_results,
        "outer_pooled": {
            "total_test_rows": len(pooled_y_true),
            "test_row_keys": pooled_row_keys,
            "model_metrics": _serialize_metrics(
                evaluate_predictions(pooled_y_true, np.vstack(pooled_model_probs), eps=config.prob_eps)
            ),
            "baseline_metrics": _serialize_metrics(
                evaluate_predictions(pooled_y_true, np.vstack(pooled_base_probs), eps=config.prob_eps)
            ),
            "predictions": pooled_predictions,
        },
    })


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Synthetic-only v10 model research engine (stdout JSON only)")
    parser.add_argument("--manifest", required=True, help="Path to synthetic dataset manifest JSON")
    parser.add_argument("--synthetic-only", action="store_true", default=False, help="Required explicit synthetic-only flag")
    parser.add_argument("--outer-min-train-days", type=int, default=320)
    parser.add_argument("--outer-test-days", type=int, default=20)
    parser.add_argument("--inner-test-days", type=int, default=20)
    parser.add_argument("--inner-folds", type=int, default=2)
    parser.add_argument("--master-seed", type=int, default=42)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    cfg = ResearchConfig(
        outer_min_train_days=args.outer_min_train_days,
        outer_test_days=args.outer_test_days,
        inner_test_days=args.inner_test_days,
        inner_folds=args.inner_folds,
        master_seed=args.master_seed,
        synthetic_only=args.synthetic_only,
    )
    report = run_research(args.manifest, cfg)
    print(json.dumps(report, sort_keys=True, ensure_ascii=False, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
