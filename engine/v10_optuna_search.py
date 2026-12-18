"""Conservative synthetic-only Optuna hyperparameter search engine for v10 models."""

from __future__ import annotations

import argparse
from collections.abc import Iterator, Mapping, Sequence
import contextlib
import dataclasses
from datetime import date
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import stat
from typing import Any

import numpy as np
import optuna
from optuna.samplers import RandomSampler
from optuna.trial import TrialState
import sklearn

from engine.v10_model_research import (
    DEFAULT_TRAIN_WINDOWS,
    PROB_EPS,
    STATUS_DEV_SYNTHETIC,
    ResearchConfig,
    _FORBIDDEN_PATH_SEGMENTS,
    _apply_window,
    _baseline_probs,
    _canonical_sha256,
    _date_bounds,
    _extract_features,
    _extract_logloss,
    _fit_and_predict,
    _import_lightgbm,
    _parse_date,
    _purge_train_rows,
    _serialize_metrics,
    _to_jsonable,
    _validate_synthetic_only,
    derive_seed,
)
from engine.v10_scheduled_retraining import (
    FIXED_CLASSES,
    evaluate_predictions,
    load_and_validate_dataset,
)

ENGINE_VERSION = "0.1.0-dev-optuna-synthetic"
STATUS_PARTIAL = "PARTIAL"
MIN_TRIALS_PER_FOLD = 1
MAX_TRIALS_PER_FOLD = 100
MARKER_FILENAME = ".v10_optuna_study_dir.json"
LOCK_FILENAME = ".v10_optuna_study.lock"
DB_FILENAME = "optuna_studies.sqlite3"
MARKER_KIND = "v10_optuna_search_study_dir"
MARKER_SCHEMA_VERSION = 1

ALLOWED_STUDY_ENTRIES = frozenset({
    MARKER_FILENAME,
    LOCK_FILENAME,
    DB_FILENAME,
    f"{DB_FILENAME}-journal",
    f"{DB_FILENAME}-wal",
    f"{DB_FILENAME}-shm",
})

_PROTECTED_EXACT_DIRS = frozenset({
    Path("/"),
    Path("/tmp"),
    Path("/var"),
    Path("/var/tmp"),
    Path("/home"),
    Path("/opt"),
    Path("/run"),
    Path("/srv"),
})
_PROTECTED_SUBTREE_DIRS = (
    Path("/etc"),
    Path("/usr"),
    Path("/bin"),
    Path("/sbin"),
    Path("/lib"),
    Path("/lib64"),
    Path("/boot"),
    Path("/dev"),
    Path("/proc"),
    Path("/sys"),
    Path("/root"),
)
_EXTRA_FORBIDDEN_SEGMENTS = frozenset({".git", "local_results"})

SEARCH_SPACE_SPEC: dict[str, Any] = {
    "logistic": {"C": {"type": "loguniform", "low": 0.01, "high": 10.0}},
    "random_forest": {
        "max_depth": {"type": "int", "low": 3, "high": 8},
        "fixed": {"n_estimators": 50, "min_samples_leaf": 5, "n_jobs": 1},
    },
    "lightgbm": {
        "max_depth": {"type": "int", "low": 3, "high": 8},
        "num_leaves_rule": "min(31, 2**max_depth)",
        "fixed": {
            "n_estimators": 50,
            "min_child_samples": 10,
            "n_jobs": 1,
            "verbosity": -1,
            "deterministic": True,
        },
    },
}


class StudyLockError(RuntimeError):
    """Raised when the dedicated study directory lock is held by another process."""


@dataclasses.dataclass(frozen=True)
class OptunaSearchConfig:
    study_dir: Path
    research: ResearchConfig = dataclasses.field(default_factory=ResearchConfig)
    trials_per_fold: int = 30
    max_new_trials: int | None = None

    def validate(self) -> None:
        self.research.validate()
        if (
            isinstance(self.trials_per_fold, bool)
            or not isinstance(self.trials_per_fold, int)
            or not (MIN_TRIALS_PER_FOLD <= self.trials_per_fold <= MAX_TRIALS_PER_FOLD)
        ):
            raise ValueError(
                f"trials_per_fold must be an integer in [{MIN_TRIALS_PER_FOLD}, {MAX_TRIALS_PER_FOLD}]"
            )
        if self.max_new_trials is not None and (
            isinstance(self.max_new_trials, bool)
            or not isinstance(self.max_new_trials, int)
            or self.max_new_trials < 1
        ):
            raise ValueError("max_new_trials must be None or a positive integer")
        if not isinstance(self.study_dir, (str, Path)):
            raise ValueError("study_dir must be a filesystem path")


def _validate_study_dir_path(study_dir: str | Path) -> Path:
    raw_str = os.fspath(study_dir)
    raw_path = Path(raw_str)
    if any(ch in raw_str for ch in ("?", "#", "%")):
        raise ValueError("Unsupported SQLite path characters")
    if not raw_path.is_absolute():
        raise ValueError(f"study_dir must be an absolute path: {raw_str!r}")
    if ".." in raw_path.parts:
        raise ValueError(f"study_dir must not contain parent traversal segments: {raw_str!r}")
    try:
        st = os.lstat(raw_str)
    except FileNotFoundError as exc:
        raise ValueError(f"study_dir must already exist: {raw_str!r}") from exc
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f"study_dir must not be a symlink: {raw_str!r}")
    if not stat.S_ISDIR(st.st_mode):
        raise ValueError(f"study_dir must be a directory: {raw_str!r}")
    norm_path = Path(os.path.normpath(raw_str))
    real_path = Path(os.path.realpath(raw_str))
    if real_path != norm_path:
        raise ValueError(f"study_dir path must not traverse symlinks: {raw_str!r}")
    mode = stat.S_IMODE(st.st_mode)
    if mode != 0o700:
        raise ValueError(f"study_dir permissions must be strictly 0700, got {oct(mode)}")
    if st.st_uid != os.getuid():
        raise ValueError("study_dir must be owned by the current user")

    repo_root = Path(__file__).resolve().parents[1]
    home_dir = Path.home().resolve()
    cwd_dir = Path.cwd().resolve()
    if real_path in _PROTECTED_EXACT_DIRS or real_path in {repo_root, home_dir, cwd_dir}:
        raise ValueError(f"study_dir points to a protected directory: {str(real_path)!r}")
    if repo_root in real_path.parents or real_path in repo_root.parents:
        raise ValueError(f"study_dir must be outside the repository tree: {str(real_path)!r}")
    for protected in _PROTECTED_SUBTREE_DIRS:
        if real_path == protected or protected in real_path.parents:
            raise ValueError(f"study_dir points inside a protected system path: {str(real_path)!r}")
    lowered_parts = {part.lower() for part in real_path.parts}
    if lowered_parts & (_FORBIDDEN_PATH_SEGMENTS | _EXTRA_FORBIDDEN_SEGMENTS):
        raise ValueError(f"study_dir contains a forbidden path segment: {str(real_path)!r}")
    return real_path


def _check_no_symlinks_and_private_mode(path: Path) -> None:
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f"Symlink rejected inside study_dir: {path.name!r}")
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"Non-regular entry rejected inside study_dir: {path.name!r}")
    if st.st_uid != os.getuid() or st.st_nlink != 1:
        raise ValueError(f"Unexpected file owner or hardlink inside study_dir: {path.name!r}")
    if (stat.S_IMODE(st.st_mode) & 0o077) != 0:
        raise ValueError(f"File inside study_dir must be mode 0600: {path.name!r}")


def _validate_or_create_marker(study_dir: Path) -> None:
    entries = set(os.listdir(study_dir))
    unexpected = entries - ALLOWED_STUDY_ENTRIES
    if unexpected:
        raise ValueError(f"study_dir contains unexpected files: {sorted(unexpected)[:5]}")
    for name in sorted(entries):
        _check_no_symlinks_and_private_mode(study_dir / name)

    marker_path = study_dir / MARKER_FILENAME
    if MARKER_FILENAME in entries:
        raw = json.loads(marker_path.read_text(encoding="utf-8"))
        if (
            not isinstance(raw, dict)
            or raw.get("kind") != MARKER_KIND
            or raw.get("schema_version") != MARKER_SCHEMA_VERSION
        ):
            raise ValueError("study_dir marker file is invalid")
        return

    if entries - {LOCK_FILENAME}:
        raise ValueError("study_dir must be empty or contain the dedicated v10 Optuna marker file")

    payload = json.dumps(
        {
            "kind": MARKER_KIND,
            "schema_version": MARKER_SCHEMA_VERSION,
            "engine": "engine.v10_optuna_search",
            "engine_version": ENGINE_VERSION,
        },
        sort_keys=True,
    ).encode("utf-8")
    fd = os.open(marker_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, payload)
    finally:
        os.close(fd)


def _ensure_private_db_file(db_path: Path) -> None:
    if db_path.exists() or db_path.is_symlink():
        _check_no_symlinks_and_private_mode(db_path)
        return
    fd = os.open(db_path, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)


@contextlib.contextmanager
def _locked_study_dir(study_dir: str | Path) -> Iterator[tuple[Path, Path]]:
    validated_dir = _validate_study_dir_path(study_dir)
    pre_entries = set(os.listdir(validated_dir))
    unexpected = pre_entries - ALLOWED_STUDY_ENTRIES
    if unexpected:
        raise ValueError(f"study_dir contains unexpected files: {sorted(unexpected)[:5]}")
    if pre_entries and MARKER_FILENAME not in pre_entries and pre_entries != {LOCK_FILENAME}:
        raise ValueError("study_dir must be empty or contain the dedicated v10 Optuna marker file")

    lock_path = validated_dir / LOCK_FILENAME
    if LOCK_FILENAME in pre_entries:
        _check_no_symlinks_and_private_mode(lock_path)
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    locked = False
    try:
        st_lock = os.fstat(lock_fd)
        if (not stat.S_ISREG(st_lock.st_mode) or st_lock.st_uid != os.getuid()
                or st_lock.st_nlink != 1 or stat.S_IMODE(st_lock.st_mode) != 0o600):
            raise ValueError("Unsafe study lock file")
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise StudyLockError(f"study_dir is locked by another process: {validated_dir}") from exc
        locked = True
        _validate_or_create_marker(validated_dir)
        db_path = validated_dir / DB_FILENAME
        _ensure_private_db_file(db_path)
        yield validated_dir, db_path
    finally:
        try:
            if locked:
                for fname in (DB_FILENAME, f"{DB_FILENAME}-journal", f"{DB_FILENAME}-wal", f"{DB_FILENAME}-shm"):
                    fpath = validated_dir / fname
                    if fpath.exists() or fpath.is_symlink():
                        _check_no_symlinks_and_private_mode(fpath)
        finally:
            os.close(lock_fd)


def _rows_digest(rows: Sequence[Any]) -> str:
    summary = [
        [
            str(r.row_key),
            _parse_date(r.prediction_date).isoformat(),
            _parse_date(r.target_date).isoformat(),
            str(r.label),
            getattr(r, "row_hash", None),
        ]
        for r in rows
    ]
    return _canonical_sha256(summary)


def _eligible_windows_for_fold(
    train_windows: Sequence[int | None],
    outer_id: str,
    outer_train: Sequence[Any],
    inner_splits: Sequence[tuple[str, list[Any], list[Any], Any, int]],
) -> tuple[list[int | None], dict[str, str]]:
    valid_windows: list[int | None] = []
    excluded_windows: dict[str, str] = {}
    for win in train_windows:
        w_label = "all" if win is None else str(win)
        reason: str | None = None
        for fid, tr_eligible, _, _, _ in inner_splits:
            _, inner_err = _apply_window(tr_eligible, win, fid)
            if inner_err is not None:
                reason = inner_err
                break
        if reason is None:
            _, outer_err = _apply_window(outer_train, win, f"{outer_id}_train")
            if outer_err is not None:
                reason = outer_err
        if reason is None:
            valid_windows.append(win)
        else:
            excluded_windows[w_label] = reason
    if not valid_windows:
        raise ValueError(f"{outer_id}: no eligible train windows (reasons: {excluded_windows})")
    return valid_windows, excluded_windows


def _suggest_candidate_spec(
    trial: optuna.Trial,
    model_families: Sequence[str],
    valid_windows: Sequence[int | None],
) -> dict[str, Any]:
    window_labels = ["all" if w is None else str(w) for w in valid_windows]
    model_family = str(trial.suggest_categorical("model_family", list(model_families)))
    window_label = str(trial.suggest_categorical("train_window", window_labels))
    train_window_days = None if window_label == "all" else int(window_label)

    if model_family == "logistic":
        c_val = float(trial.suggest_float("logistic_C", 0.01, 10.0, log=True))
        params: dict[str, Any] = {"C": c_val}
    elif model_family == "random_forest":
        max_depth = int(trial.suggest_int("rf_max_depth", 3, 8))
        params = {
            "max_depth": max_depth,
            "n_estimators": 50,
            "min_samples_leaf": 5,
            "n_jobs": 1,
        }
    elif model_family == "lightgbm":
        max_depth = int(trial.suggest_int("lgbm_max_depth", 3, 8))
        num_leaves = min(31, 2 ** max_depth)
        params = {
            "max_depth": max_depth,
            "num_leaves": num_leaves,
            "n_estimators": 50,
            "min_child_samples": 10,
            "n_jobs": 1,
            "verbosity": -1,
            "deterministic": True,
        }
    else:
        raise ValueError(f"Unsupported model family: {model_family}")

    return {
        "candidate_id": f"{model_family}__w_{window_label}__{_canonical_sha256(params)[:24]}",
        "model_family": model_family,
        "params": params,
        "train_window_days": train_window_days,
    }


def _preflight_studies(
    storage: optuna.storages.RDBStorage,
    fold_plans: Sequence[Mapping[str, Any]],
    trials_per_fold: int,
) -> dict[str, optuna.Study]:
    names = [plan["study_name"] for plan in fold_plans]
    existing = set(optuna.study.get_all_study_names(storage=storage))
    mismatch = "Existing Optuna study identity mismatch; use a new dedicated study_dir"
    # Initialization creates studies in plan order before any trial can start.
    if len(set(names)) != len(names) or existing != set(names[:len(existing)]):
        raise ValueError(mismatch)

    studies = {}
    for plan in fold_plans[:len(existing)]:
        name = plan["study_name"]
        study = optuna.load_study(study_name=name, storage=storage, sampler=RandomSampler(seed=0))
        attrs = study.user_attrs
        if (
            attrs.get("identity_sha256") != plan["identity_sha256"]
            or attrs.get("identity_payload") != plan["identity_payload"]
            or _canonical_sha256(attrs["identity_payload"]) != plan["identity_sha256"]
        ):
            raise ValueError(f"{mismatch} ({name})")
        trials = study.get_trials(deepcopy=False)
        if trials and len(existing) != len(names):
            raise ValueError(mismatch)
        if len(trials) > trials_per_fold:
            raise ValueError("Stored trial budget exceeded")
        if any(t.state == TrialState.WAITING for t in trials):
            raise ValueError("Unexpected queued trial in dedicated study")
        studies[name] = study
    return studies


def _create_study(
    storage: optuna.storages.RDBStorage,
    study_name: str,
    outer_id: str,
    identity_sha256: str,
    identity_payload: Mapping[str, Any],
) -> optuna.Study:
    study = optuna.create_study(
        study_name=study_name,
        storage=storage,
        direction="minimize",
        sampler=RandomSampler(seed=0),
        load_if_exists=False,
    )
    study.set_user_attr("identity_sha256", identity_sha256)
    study.set_user_attr("identity_payload", _to_jsonable(identity_payload))
    study.set_user_attr("outer_fold_id", outer_id)
    study.set_user_attr("schema_version", 1)
    return study


def _recover_running_trials(study: optuna.Study) -> list[int]:
    recovered: list[int] = []
    for trial in study.get_trials(deepcopy=False):
        if trial.state == TrialState.RUNNING:
            study.tell(trial.number, state=TrialState.FAIL)
            recovered.append(int(trial.number))
    return recovered


def _summarize_trial(trial: optuna.trial.FrozenTrial) -> dict[str, Any]:
    attrs = dict(trial.user_attrs)
    return _to_jsonable({
        "trial_number": int(trial.number),
        "state": trial.state.name,
        "value": None if trial.value is None else float(trial.value),
        "optuna_params": dict(trial.params),
        "candidate_id": attrs.get("candidate_id"),
        "model_family": attrs.get("model_family"),
        "train_window_days": attrs.get("train_window_days"),
        "spec_params": attrs.get("spec_params"),
        "sampler_seed": attrs.get("sampler_seed"),
        "inner_pooled_logloss": attrs.get("inner_pooled_logloss"),
        "inner_pooled_metrics": attrs.get("inner_pooled_metrics"),
        "validation_row_keys": attrs.get("validation_row_keys"),
        "inner_folds": attrs.get("inner_folds"),
        "error_type": attrs.get("error_type"),
        "error_message": attrs.get("error_message"),
    })


def _state_counts(trials: Sequence[optuna.trial.FrozenTrial]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for t in trials:
        counts[t.state.name] = counts.get(t.state.name, 0) + 1
    return counts


def _close_storage(storage: optuna.storages.RDBStorage) -> None:
    if hasattr(storage, "remove_session"):
        storage.remove_session()
    engine = getattr(storage, "engine", None)
    if engine is not None and hasattr(engine, "dispose"):
        engine.dispose()


def run_optuna_search(manifest_path: str | Path, config: OptunaSearchConfig) -> dict[str, Any]:
    config.validate()
    rcfg = config.research
    mpath = Path(manifest_path)
    dataset = load_and_validate_dataset(mpath, max_retries=0, backoff_seconds=0, retry_counter=[0])
    _validate_synthetic_only(mpath, dataset, rcfg.synthetic_only)

    rows = sorted(dataset.rows, key=lambda r: (_parse_date(r.prediction_date), str(r.symbol), str(r.row_key)))
    feature_columns = list(dataset.feature_columns)
    unique_dates = sorted({_parse_date(r.prediction_date) for r in rows})
    if len(unique_dates) < rcfg.outer_min_train_days + rcfg.outer_test_days:
        raise ValueError("Insufficient unique prediction dates for at least one outer test block")

    outer_blocks: list[list[date]] = []
    pos = rcfg.outer_min_train_days
    while pos + rcfg.outer_test_days <= len(unique_dates):
        outer_blocks.append(unique_dates[pos : pos + rcfg.outer_test_days])
        pos += rcfg.outer_test_days
    excluded_tail_dates = unique_dates[pos:]
    excluded_tail_set = set(excluded_tail_dates)
    excluded_tail_rows = [r for r in rows if _parse_date(r.prediction_date) in excluded_tail_set]

    lgb_mod, lgb_ver = _import_lightgbm()
    model_families = ["logistic", "random_forest"] + (["lightgbm"] if lgb_mod is not None else [])

    engine_dir = Path(__file__).resolve().parent
    code_info = {
        "module": "engine.v10_optuna_search",
        "version": ENGINE_VERSION,
        "optuna_engine_sha256": hashlib.sha256(Path(__file__).resolve().read_bytes()).hexdigest(),
        "research_engine_sha256": hashlib.sha256((engine_dir / "v10_model_research.py").read_bytes()).hexdigest(),
        "shared_engine_sha256": hashlib.sha256((engine_dir / "v10_scheduled_retraining.py").read_bytes()).hexdigest(),
    }
    dependencies = {
        "python": platform.python_version(),
        "numpy": np.__version__,
        "scikit_learn": sklearn.__version__,
        "lightgbm": lgb_ver,
        "optuna": str(optuna.__version__),
        "scipy": __import__("scipy").__version__,
        "sqlalchemy": __import__("sqlalchemy").__version__,
        "joblib": __import__("joblib").__version__,
    }
    research_cfg_dict = _to_jsonable(dataclasses.asdict(rcfg))
    identity_config = {
        "research": research_cfg_dict,
        "trials_per_fold": config.trials_per_fold,
        "model_families": model_families,
        "search_space": SEARCH_SPACE_SPEC,
    }

    optuna.logging.set_verbosity(optuna.logging.WARNING)

    fold_plans: list[dict[str, Any]] = []
    for outer_idx, test_dates in enumerate(outer_blocks):
        outer_id = f"outer_{outer_idx}"
        test_date_set = set(test_dates)
        outer_test_rows = [r for r in rows if _parse_date(r.prediction_date) in test_date_set]
        outer_train, _, outer_min_cutoff, outer_purged = _purge_train_rows(rows, outer_test_rows)
        missing_full = [c for c in FIXED_CLASSES if c not in {r.label for r in outer_train}]
        if not outer_train or missing_full:
            raise ValueError(f"{outer_id}: full-period eligible train missing required classes: {missing_full}")

        outer_train_dates = sorted({_parse_date(r.prediction_date) for r in outer_train})
        inner_needed = rcfg.inner_folds * rcfg.inner_test_days
        if len(outer_train_dates) <= inner_needed:
            raise ValueError(f"{outer_id}: insufficient outer train dates ({len(outer_train_dates)}) for inner CV")
        inner_start_idx = len(outer_train_dates) - inner_needed
        inner_splits = []
        for k in range(rcfg.inner_folds):
            vdates = set(
                outer_train_dates[
                    inner_start_idx + k * rcfg.inner_test_days :
                    inner_start_idx + (k + 1) * rcfg.inner_test_days
                ]
            )
            val_rows = [r for r in outer_train if _parse_date(r.prediction_date) in vdates]
            tr_rows, _, min_cut, purged = _purge_train_rows(outer_train, val_rows)
            inner_splits.append((f"{outer_id}_inner_{k}", tr_rows, val_rows, min_cut, purged))

        valid_windows, excluded_windows = _eligible_windows_for_fold(
            rcfg.train_windows, outer_id, outer_train, inner_splits
        )
        inner_rows_hash = _canonical_sha256({
            "outer_train_digest": _rows_digest(outer_train),
            "inner_splits": [
                {
                    "inner_fold_id": fid,
                    "train_digest": _rows_digest(tr_rows),
                    "val_digest": _rows_digest(val_rows),
                    "min_val_cutoff_utc": min_cut.isoformat(),
                    "purged_row_count": purged,
                }
                for fid, tr_rows, val_rows, min_cut, purged in inner_splits
            ],
        })
        identity_payload = _to_jsonable({
            "manifest_fingerprint": {
                "dataset_fingerprint": dataset.dataset_fingerprint,
                "manifest_sha256": dataset.manifest_sha256,
                "csv_sha256": dataset.csv_sha256,
                "version": dataset.version,
            },
            "config": identity_config,
            "code": code_info,
            "dependencies": dependencies,
            "outer_fold_id": outer_id,
            "valid_windows": valid_windows,
            "inner_rows_hash": inner_rows_hash,
        })
        identity_sha256 = _canonical_sha256(identity_payload)
        study_name = f"v10_optuna_{outer_id}_{identity_sha256[:32]}"
        fold_plans.append({
            "outer_id": outer_id,
            "test_dates": test_dates,
            "outer_test_rows": outer_test_rows,
            "outer_train": outer_train,
            "outer_train_dates": outer_train_dates,
            "outer_min_cutoff": outer_min_cutoff,
            "outer_purged": outer_purged,
            "inner_splits": inner_splits,
            "valid_windows": valid_windows,
            "excluded_windows": excluded_windows,
            "inner_rows_hash": inner_rows_hash,
            "identity_payload": identity_payload,
            "identity_sha256": identity_sha256,
            "study_name": study_name,
        })

    new_trials_executed = 0
    recovered_total = 0
    with _locked_study_dir(config.study_dir) as (validated_dir, db_path):
        storage = optuna.storages.RDBStorage(url=f"sqlite:///{db_path}")
        try:
            studies = _preflight_studies(storage, fold_plans, config.trials_per_fold)
            fold_studies: list[tuple[dict[str, Any], optuna.Study, list[int]]] = []
            for plan in fold_plans:
                study = studies.get(plan["study_name"]) or _create_study(
                    storage=storage,
                    study_name=plan["study_name"],
                    outer_id=plan["outer_id"],
                    identity_sha256=plan["identity_sha256"],
                    identity_payload=plan["identity_payload"],
                )
                recovered = _recover_running_trials(study)
                recovered_total += len(recovered)
                fold_studies.append((plan, study, recovered))

            for plan, study, _ in fold_studies:
                outer_id = plan["outer_id"]
                outer_train = plan["outer_train"]
                inner_splits = plan["inner_splits"]
                valid_windows = plan["valid_windows"]
                expected_keys = [str(r.row_key) for _, _, vs, _, _ in inner_splits for r in vs]

                consumed = len(study.get_trials(deepcopy=False))
                while consumed < config.trials_per_fold:
                    if config.max_new_trials is not None and new_trials_executed >= config.max_new_trials:
                        break
                    sampler_seed = derive_seed(
                        rcfg.master_seed, outer_id, f"optuna_sampler_trial_{consumed}"
                    )
                    study.sampler = RandomSampler(seed=sampler_seed)
                    trial = study.ask()
                    new_trials_executed += 1
                    consumed += 1
                    try:
                        spec = _suggest_candidate_spec(trial, model_families, valid_windows)
                        cid = spec["candidate_id"]
                        win = spec["train_window_days"]
                        fold_logs: list[dict[str, Any]] = []
                        validation_keys: list[str] = []
                        y_acc: list[str] = []
                        p_acc: list[np.ndarray] = []
                        for fid, tr_eligible, val_rows, min_cut, purged in inner_splits:
                            tr_win, reason = _apply_window(tr_eligible, win, fid)
                            if reason is not None or tr_win is None:
                                raise ValueError(f"{fid}: window failed during trial: {reason}")
                            fit_seed = derive_seed(rcfg.master_seed, fid, cid)
                            probs = _fit_and_predict(
                                spec,
                                _extract_features(tr_win, feature_columns),
                                [r.label for r in tr_win],
                                _extract_features(val_rows, feature_columns),
                                fit_seed,
                                lgb_mod,
                            )
                            y_val = [r.label for r in val_rows]
                            if probs.shape[0] != len(val_rows):
                                raise ValueError("Prediction row count mismatch")
                            val_keys = [str(r.row_key) for r in val_rows]
                            validation_keys.extend(val_keys)
                            fmetrics = _serialize_metrics(
                                evaluate_predictions(y_val, probs, eps=rcfg.prob_eps)
                            )
                            y_acc.extend(y_val)
                            p_acc.append(probs)
                            fold_logs.append({
                                "inner_fold_id": fid,
                                "seed": fit_seed,
                                "train_date_range": _date_bounds(tr_win),
                                "train_row_count": len(tr_win),
                                "val_date_range": _date_bounds(val_rows),
                                "val_row_count": len(val_rows),
                                "purged_row_count": purged,
                                "min_val_cutoff_utc": min_cut.isoformat(),
                                "metrics": fmetrics,
                                "val_row_keys": val_keys,
                                "train_max_target_date": max(r.target_date for r in tr_win).isoformat(),
                                "train_max_label_available_utc": max(
                                    r.label_available_utc for r in tr_win
                                ).isoformat(),
                            })

                        _, outer_win_err = _apply_window(outer_train, win, f"{outer_id}_train")
                        if outer_win_err is not None:
                            raise ValueError(f"{outer_id}: outer train window failed: {outer_win_err}")
                        if validation_keys != expected_keys or len(set(validation_keys)) != len(validation_keys):
                            raise ValueError("Inner evaluation row mismatch")

                        pooled_inner_metrics = _serialize_metrics(
                            evaluate_predictions(y_acc, np.vstack(p_acc), eps=rcfg.prob_eps)
                        )
                        objective = _extract_logloss(pooled_inner_metrics)
                        trial.set_user_attr("candidate_id", cid)
                        trial.set_user_attr("model_family", spec["model_family"])
                        trial.set_user_attr("train_window_days", win)
                        trial.set_user_attr("spec_params", _to_jsonable(spec["params"]))
                        trial.set_user_attr("sampler_seed", sampler_seed)
                        trial.set_user_attr("inner_pooled_logloss", objective)
                        trial.set_user_attr("inner_pooled_metrics", pooled_inner_metrics)
                        trial.set_user_attr("validation_row_keys", validation_keys)
                        trial.set_user_attr("inner_folds", _to_jsonable(fold_logs))
                        study.tell(trial, objective)
                    except Exception as exc:
                        try:
                            trial.set_user_attr("error_type", type(exc).__name__)
                            trial.set_user_attr("error_message", str(exc))
                        except Exception:
                            pass
                        study.tell(trial, state=TrialState.FAIL)
                        raise

            fold_trial_snapshots = [
                (plan, study.get_trials(deepcopy=True), recovered)
                for plan, study, recovered in fold_studies
            ]
        finally:
            _close_storage(storage)

        all_folds_complete = all(
            len(trials) == config.trials_per_fold for _, trials, _ in fold_trial_snapshots
        )
        total_budget = len(fold_trial_snapshots) * config.trials_per_fold
        total_consumed = sum(len(trials) for _, trials, _ in fold_trial_snapshots)

        outer_results: list[dict[str, Any]] = []
        pooled_y_true: list[str] = []
        pooled_model_probs: list[np.ndarray] = []
        pooled_base_probs: list[np.ndarray] = []
        pooled_predictions: list[dict[str, Any]] = []
        pooled_row_keys: list[str] = []

        for plan, trials, recovered in fold_trial_snapshots:
            outer_id = plan["outer_id"]
            outer_train = plan["outer_train"]
            outer_test_rows = plan["outer_test_rows"]
            base_entry: dict[str, Any] = {
                "outer_fold_id": outer_id,
                "study_name": plan["study_name"],
                "study_identity_sha256": plan["identity_sha256"],
                "inner_rows_hash": plan["inner_rows_hash"],
                "valid_windows": ["all" if w is None else w for w in plan["valid_windows"]],
                "excluded_windows": dict(plan["excluded_windows"]),
                "outer_test_date_range": _date_bounds(outer_test_rows),
                "outer_test_day_count": len(plan["test_dates"]),
                "outer_test_row_count": len(outer_test_rows),
                "outer_eligible_train_date_range": _date_bounds(outer_train),
                "outer_eligible_train_day_count": len(plan["outer_train_dates"]),
                "outer_eligible_train_row_count": len(outer_train),
                "outer_purged_row_count": plan["outer_purged"],
                "outer_min_eval_cutoff_utc": plan["outer_min_cutoff"].isoformat(),
                "trials_budget": config.trials_per_fold,
                "consumed_trials": len(trials),
                "remaining_trials": max(0, config.trials_per_fold - len(trials)),
                "trial_state_counts": _state_counts(trials),
                "recovered_running_trials": recovered,
                "trials": [_summarize_trial(t) for t in trials],
            }
            if not all_folds_complete:
                base_entry.update({
                    "selected_trial_number": None,
                    "selected_candidate_id": None,
                    "selected_candidate_inner_pooled_logloss": None,
                    "selected_outer_seed": None,
                    "outer_test_metrics": None,
                    "baseline_test_metrics": None,
                    "predictions": None,
                })
                outer_results.append(base_entry)
                continue

            complete_trials = [t for t in trials if t.state == TrialState.COMPLETE and t.value is not None]
            if not complete_trials:
                raise ValueError(f"{outer_id}: budget exhausted with zero COMPLETE trials")
            best_trial = min(complete_trials, key=lambda t: (float(t.value), int(t.number)))
            best_attrs = dict(best_trial.user_attrs)
            best_spec = {
                "candidate_id": best_attrs["candidate_id"],
                "model_family": best_attrs["model_family"],
                "params": dict(best_attrs["spec_params"]),
                "train_window_days": best_attrs["train_window_days"],
            }
            sel_train, sel_err = _apply_window(
                outer_train, best_spec["train_window_days"], f"{outer_id}_train"
            )
            if sel_err is not None or sel_train is None:
                raise ValueError(f"{outer_id}: selected candidate failed outer train window: {sel_err}")
            outer_seed = derive_seed(rcfg.master_seed, outer_id, best_spec["candidate_id"])
            model_probs = _fit_and_predict(
                best_spec,
                _extract_features(sel_train, feature_columns),
                [r.label for r in sel_train],
                _extract_features(outer_test_rows, feature_columns),
                outer_seed,
                lgb_mod,
            )
            base_probs, base_freqs = _baseline_probs(outer_train, len(outer_test_rows))
            y_test = [r.label for r in outer_test_rows]
            row_keys = [str(r.row_key) for r in outer_test_rows]
            if model_probs.shape[0] != len(row_keys) or base_probs.shape[0] != len(row_keys):
                raise ValueError("Outer evaluation row count mismatch")
            if set(row_keys).intersection(pooled_row_keys) or len(set(row_keys)) != len(row_keys):
                raise ValueError("Outer evaluation rows overlap")
            model_metrics = _serialize_metrics(evaluate_predictions(y_test, model_probs, eps=rcfg.prob_eps))
            base_metrics = _serialize_metrics(evaluate_predictions(y_test, base_probs, eps=rcfg.prob_eps))
            fold_preds = [
                {
                    "outer_fold_id": outer_id,
                    "row_key": rk,
                    "label": label,
                    "model_probs": mp.tolist(),
                    "baseline_probs": bp.tolist(),
                }
                for rk, label, mp, bp in zip(row_keys, y_test, model_probs, base_probs, strict=True)
            ]
            pooled_y_true.extend(y_test)
            pooled_model_probs.append(model_probs)
            pooled_base_probs.append(base_probs)
            pooled_row_keys.extend(row_keys)
            pooled_predictions.extend(fold_preds)
            base_entry.update({
                "selected_trial_number": int(best_trial.number),
                "selected_candidate_id": best_spec["candidate_id"],
                "selected_model_family": best_spec["model_family"],
                "selected_train_window_days": best_spec["train_window_days"],
                "selected_params": best_spec["params"],
                "selected_candidate_inner_pooled_logloss": float(best_trial.value),
                "selected_outer_seed": outer_seed,
                "selected_outer_train_date_range": _date_bounds(sel_train),
                "selected_outer_train_row_count": len(sel_train),
                "selected_outer_train_max_target_date": max(r.target_date for r in sel_train).isoformat(),
                "selected_outer_train_max_label_available_utc": max(
                    r.label_available_utc for r in sel_train
                ).isoformat(),
                "outer_test_metrics": model_metrics,
                "baseline_class_frequencies": base_freqs,
                "baseline_test_metrics": base_metrics,
                "test_row_keys": row_keys,
                "baseline_test_row_keys": list(row_keys),
                "predictions": fold_preds,
            })
            outer_results.append(base_entry)

        outer_pooled: dict[str, Any] | None = None
        if all_folds_complete:
            outer_pooled = {
                "total_test_rows": len(pooled_y_true),
                "test_row_keys": pooled_row_keys,
                "model_metrics": _serialize_metrics(
                    evaluate_predictions(pooled_y_true, np.vstack(pooled_model_probs), eps=rcfg.prob_eps)
                ),
                "baseline_metrics": _serialize_metrics(
                    evaluate_predictions(pooled_y_true, np.vstack(pooled_base_probs), eps=rcfg.prob_eps)
                ),
                "predictions": pooled_predictions,
            }

        return _to_jsonable({
            "status": STATUS_DEV_SYNTHETIC if all_folds_complete else STATUS_PARTIAL,
            "search_status": "COMPLETE" if all_folds_complete else STATUS_PARTIAL,
            "outer_evaluated": all_folds_complete,
            "promoted_to_official": False,
            "synthetic_only": True,
            "evaluation_scope": "development_optuna_search_synthetic_only",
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
            "config": {
                "research": research_cfg_dict,
                "trials_per_fold": config.trials_per_fold,
                "max_new_trials": config.max_new_trials,
                "model_families": model_families,
                "search_space": SEARCH_SPACE_SPEC,
            },
            "study_storage": {
                "study_dir": str(validated_dir),
                "db_path": str(db_path),
                "marker_path": str(validated_dir / MARKER_FILENAME),
            },
            "budget_summary": {
                "trials_per_fold": config.trials_per_fold,
                "max_new_trials": config.max_new_trials,
                "total_budget": total_budget,
                "total_consumed": total_consumed,
                "total_remaining": max(0, total_budget - total_consumed),
                "new_trials_executed": new_trials_executed,
                "recovered_running_trials_count": recovered_total,
            },
            "code": code_info,
            "dependencies": dependencies,
            "outer_split_summary": {
                "outer_fold_count": len(outer_results),
                "excluded_tail_dates": [d.isoformat() for d in excluded_tail_dates],
                "excluded_tail_day_count": len(excluded_tail_dates),
                "excluded_tail_row_count": len(excluded_tail_rows),
            },
            "outer_folds": outer_results,
            "outer_pooled": outer_pooled,
        })


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Synthetic-only Optuna search engine for v10 models (stdout JSON only)"
    )
    parser.add_argument("--manifest", required=True, help="Path to synthetic dataset manifest JSON")
    parser.add_argument(
        "--synthetic-only", action="store_true", default=False, help="Required explicit synthetic-only flag"
    )
    parser.add_argument(
        "--study-dir", required=True, help="Existing 0700 dedicated absolute directory for Optuna SQLite"
    )
    parser.add_argument("--trials-per-fold", type=int, default=30)
    parser.add_argument("--max-new-trials", type=int, default=None)
    parser.add_argument("--outer-min-train-days", type=int, default=320)
    parser.add_argument("--outer-test-days", type=int, default=20)
    parser.add_argument("--inner-test-days", type=int, default=20)
    parser.add_argument("--inner-folds", type=int, default=2)
    parser.add_argument("--master-seed", type=int, default=42)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    cfg = OptunaSearchConfig(
        study_dir=Path(args.study_dir),
        research=ResearchConfig(
            outer_min_train_days=args.outer_min_train_days,
            outer_test_days=args.outer_test_days,
            inner_test_days=args.inner_test_days,
            inner_folds=args.inner_folds,
            master_seed=args.master_seed,
            synthetic_only=args.synthetic_only,
        ),
        trials_per_fold=args.trials_per_fold,
        max_new_trials=args.max_new_trials,
    )
    report = run_optuna_search(args.manifest, cfg)
    print(json.dumps(report, sort_keys=True, ensure_ascii=False, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
