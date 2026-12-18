"""Single-use, single-outer-block synthetic TPE experiment."""
from contextlib import closing, contextmanager
import dataclasses
import fcntl
import hashlib
import json
import math
import os
import stat
from pathlib import Path
import platform
import sqlite3

import numpy as np
import optuna
import sklearn

from engine import v10_optuna_search as old
from engine.v10_model_research import _canonical_sha256 as digest, _parse_utc


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _plan(dataset, config, index, families, lgb_ver):
    """Reconstruct the legacy identity without opening its storage for writing."""
    rcfg = config.research
    rows = sorted(dataset.rows, key=lambda r: (r.prediction_date, r.symbol, r.row_key))
    dates = sorted({r.prediction_date for r in rows})
    if type(index) is not int or index < 0:
        raise ValueError("Invalid fold")
    pos = rcfg.outer_min_train_days + index * rcfg.outer_test_days
    if pos + rcfg.outer_test_days > len(dates):
        raise ValueError("Incomplete outer block")
    block = set(dates[pos:pos + rcfg.outer_test_days])
    test = [r for r in rows if r.prediction_date in block]
    train, _, _, _ = old._purge_train_rows(rows, test)
    dates = sorted({r.prediction_date for r in train})
    start = len(dates) - rcfg.inner_test_days * rcfg.inner_folds
    if start <= 0:
        raise ValueError("Insufficient inner history")
    fid = f"outer_{index}"
    splits = []
    for k in range(rcfg.inner_folds):
        block = set(dates[start:start + rcfg.inner_test_days])
        val = [r for r in train if r.prediction_date in block]
        eligible, _, cutoff, purged = old._purge_train_rows(train, val)
        splits.append((f"{fid}_inner_{k}", eligible, val, cutoff, purged))
        start += rcfg.inner_test_days
    windows, _ = old._eligible_windows_for_fold(rcfg.train_windows, fid, train, splits)
    folder = Path(old.__file__).parent
    payload = old._to_jsonable(dict(
        manifest_fingerprint={key: getattr(dataset, key) for key in
                              ("dataset_fingerprint", "manifest_sha256", "csv_sha256", "version")},
        config=dict(research=dataclasses.asdict(rcfg), trials_per_fold=config.trials_per_fold,
                    model_families=families, search_space=old.SEARCH_SPACE_SPEC),
        code=dict(module=old.__name__, version=old.ENGINE_VERSION,
                  optuna_engine_sha256=_sha(old.__file__),
                  research_engine_sha256=_sha(folder / "v10_model_research.py"),
                  shared_engine_sha256=_sha(folder / "v10_scheduled_retraining.py")),
        dependencies=dict(python=platform.python_version(), numpy=np.__version__,
                          scikit_learn=sklearn.__version__, lightgbm=lgb_ver,
                          optuna=optuna.__version__, **{m: __import__(m).__version__
                          for m in ("scipy", "sqlalchemy", "joblib")}),
        outer_fold_id=fid, valid_windows=windows,
        inner_rows_hash=digest(dict(outer_train_digest=old._rows_digest(train), inner_splits=[
            dict(inner_fold_id=name, train_digest=old._rows_digest(tr),
                 val_digest=old._rows_digest(val), min_val_cutoff_utc=cut.isoformat(),
                 purged_row_count=n) for name, tr, val, cut, n in splits])),
    ))
    return payload, train, splits, test


def _check_boundary(history, splits):
    start = min(r.prediction_date for _, _, val, _, _ in splits for r in val)
    cutoff = min(s[3] for s in splits)
    # Includes all validation labels and all rows used for window eligibility.
    if any(r.prediction_date >= start or r.target_date >= start
           or _parse_utc(r.prediction_cutoff_utc) >= cutoff
           or _parse_utc(r.label_available_utc) >= cutoff for r in history):
        raise ValueError("History overlaps inner boundary")


def _params(db, trial_id, families, windows):
    params, distributions = {}, {}
    for key, raw, encoded in db.execute(
        "SELECT param_name,param_value,distribution_json FROM trial_params WHERE trial_id=?",
        (trial_id,),
    ):
        try:
            dist = optuna.distributions.json_to_distribution(encoded)
            if not math.isfinite(raw) or not dist._contains(raw):
                raise ValueError
            value = dist.to_external_repr(raw)
            if dist.to_internal_repr(value) != raw:
                raise ValueError
        except (ValueError, TypeError, IndexError, OverflowError, KeyError, AttributeError) as exc:
            raise ValueError("Invalid historical parameter") from exc
        params[key], distributions[key] = value, dist
    fixed = optuna.trial.FixedTrial(params)
    old._suggest_candidate_spec(fixed, families, windows)
    if fixed.distributions != distributions:
        raise ValueError("Historical search space mismatch")
    return params


def _read_history(directory, expected, families, budget):
    root = old._validate_study_dir_path(directory)
    names = {old.DB_FILENAME, old.LOCK_FILENAME, old.MARKER_FILENAME}
    if not (root / old.LOCK_FILENAME).exists():
        raise ValueError("Missing history lock")
    old._check_no_symlinks_and_private_mode(root / old.LOCK_FILENAME)
    with (root / old.LOCK_FILENAME).open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        if {p.name for p in root.iterdir()} != names:
            raise ValueError("Expected closed history without sidecars")
        for entry in names:
            old._check_no_symlinks_and_private_mode(root / entry)
        marker = json.loads((root / old.MARKER_FILENAME).read_text())
        if (marker.get("kind") != old.MARKER_KIND
                or marker.get("schema_version") != old.MARKER_SCHEMA_VERSION):
            raise ValueError("Invalid history marker")
        path = root / old.DB_FILENAME
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            fid = expected["outer_fold_id"]
            matches = []
            for sid, name, raw in db.execute(
                "SELECT study_id,study_name,value_json FROM studies JOIN study_user_attributes "
                "USING(study_id) WHERE key='identity_payload'"
            ):
                payload = json.loads(raw)
                if payload.get("outer_fold_id") != fid:
                    continue
                sha = digest(payload)
                prefix = "v10_optuna"
                if "loop" in payload:
                    prefix = "v10_tpe"
                    loop = payload.pop("loop")
                    if loop["code"] != _sha(__file__):
                        raise ValueError("History code mismatch")
                    if loop.get("evaluate_outer") is not False:
                        raise ValueError("Outer evaluation cannot supply history")
                    completed = db.execute(
                        "SELECT value_json FROM study_user_attributes "
                        "WHERE study_id=? AND key='loop_completed'", (sid,)).fetchone()
                    if not completed or json.loads(completed[0]) is not True:
                        raise ValueError("Incomplete loop history")
                stored = db.execute("SELECT value_json FROM study_user_attributes "
                                    "WHERE study_id=? AND key='identity_sha256'", (sid,)).fetchone()
                if (digest(payload) != digest(expected) or name != f"{prefix}_{fid}_{sha[:32]}"
                        or not stored or json.loads(stored[0]) != sha):
                    raise ValueError("History identity mismatch")
                matches.append((sid, sha, prefix))
            if len(matches) != 1:
                raise ValueError("Missing or ambiguous history")
            sid, source, prefix = matches[0]
            trials = db.execute("SELECT trial_id,number,state FROM trials WHERE study_id=? "
                                "ORDER BY number", (sid,)).fetchall()
            # Legacy searches support intentional partial budgets.
            valid_count = len(trials) == budget if prefix == "v10_tpe" else 0 < len(trials) <= budget
            if not valid_count or any(
                n != i or state != "COMPLETE" for i, (_, n, state) in enumerate(trials)
            ):
                raise ValueError("Invalid history budget or state")
            ranked = []
            for tid, number, _ in trials:
                values = db.execute(
                    "SELECT objective,value_type,value FROM trial_values WHERE trial_id=?",
                    (tid,)).fetchall()
                if len(values) != 1 or values[0][:2] != (0, "FINITE"):
                    raise ValueError("Invalid inner objective")
                value = values[0][2]
                if not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                    raise ValueError("Invalid inner loss")
                ranked.append((value, number, _params(db, tid, families, expected["valid_windows"])))
            seeds = []
            for _, _, params in sorted(ranked):
                if params not in seeds:
                    seeds.append(params)
                if len(seeds) == 2:
                    break
            return seeds, source


@contextmanager
def _fresh_db(root):
    # The legacy context creates marker and DB before yielding, hiding stale empty DBs.
    root = old._validate_study_dir_path(root)
    lock = root / old.LOCK_FILENAME
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    except FileExistsError as exc:
        raise ValueError("Existing lock; no resume") from exc
    with os.fdopen(fd, "rb+") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        old._check_no_symlinks_and_private_mode(lock)
        info = os.fstat(fd)
        if (not os.path.samestat(info, lock.lstat()) or stat.S_IMODE(info.st_mode) != 0o600
                or set(root.iterdir()) != {lock}):
            raise ValueError("Fresh empty study directory required; no resume")
        old._validate_or_create_marker(root)
        db = root / old.DB_FILENAME
        with os.fdopen(os.open(db, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW,
                              0o600), "rb+") as handle:
            os.fchmod(handle.fileno(), 0o600)
        try:
            yield db
        finally:
            for entry in root.iterdir():
                old._check_no_symlinks_and_private_mode(entry)


PRIOR_LAG = 5


def run_loop(manifest, config: old.OptunaSearchConfig, fold: int, *, history=None, evaluate_outer=False):
    """history is None or (closed study directory, earlier fold index)."""
    config.validate()
    if type(evaluate_outer) is not bool:
        raise ValueError("Invalid evaluate_outer")
    rc = config.research
    budget = config.trials_per_fold
    if config.max_new_trials is not None or budget < 3:
        raise ValueError("Single run requires at least three trials and no partial budget")
    root = old._validate_study_dir_path(config.study_dir)
    if any(root.iterdir()):
        raise ValueError("Fresh empty study directory required; no resume")
    path = Path(manifest)
    if path.is_symlink() or path.parent.absolute() != path.parent.resolve():
        raise ValueError("Manifest must not traverse symlinks")
    data = old.load_and_validate_dataset(path, max_retries=0, backoff_seconds=0, retry_counter=[0])
    old._validate_synthetic_only(path, data, rc.synthetic_only)
    lgb, version = old._import_lightgbm()
    families = ["logistic", "random_forest"] + (["lightgbm"] if lgb is not None else [])
    payload, train, splits, test = _plan(data, config, fold, families, version)
    windows = payload["valid_windows"]
    seeds, source = [], None
    if history is not None:
        directory, prior = history
        if type(prior) is not int or not 0 <= prior < fold:
            raise ValueError("Invalid prior index")
        if prior != fold - PRIOR_LAG:
            raise ValueError("Fixed prior boundary mismatch")
        expected, past, _, past_test = _plan(data, config, prior, families, version)
        _check_boundary(past + past_test, splits)
        if expected["valid_windows"] != windows:
            raise ValueError("Window space changed")
        seeds, source = _read_history(directory, expected, families, budget)
    payload["loop"] = dict(code=_sha(__file__), source=source, seeds=seeds, startup=2,
                           prior_lag=PRIOR_LAG, evaluate_outer=evaluate_outer)
    sha = digest(payload)
    fid = payload["outer_fold_id"]
    name = f"v10_tpe_{fid}_{sha[:32]}"
    keys = [r.row_key for _, _, rows, _, _ in splits for r in rows]
    if len(set(keys)) != len(keys) or set(keys).intersection(r.row_key for r in test):
        raise ValueError("Overlapping evaluation rows")

    def predict(spec, pool, rows, split):
        selected, reason = old._apply_window(pool, spec["train_window_days"], split)
        if reason:
            raise ValueError(reason)
        probs = old._fit_and_predict(
            spec, old._extract_features(selected, data.feature_columns), [r.label for r in selected],
            old._extract_features(rows, data.feature_columns),
            old.derive_seed(rc.master_seed, split, spec["candidate_id"]), lgb)
        if len(probs) != len(rows):
            raise ValueError("Prediction row mismatch")
        return probs

    def loss(rows, probs):
        return old._extract_logloss(old._serialize_metrics(
            old.evaluate_predictions([r.label for r in rows], probs, eps=rc.prob_eps)))

    def objective(trial):
        spec = old._suggest_candidate_spec(trial, families, windows)
        trial.set_user_attr("validation_row_keys", keys)
        probs = [predict(spec, pool, rows, split) for split, pool, rows, _, _ in splits]
        return loss([r for _, _, rows, _, _ in splits for r in rows], np.vstack(probs))

    with _fresh_db(root) as db:
        if db.stat().st_size:
            raise ValueError("Refusing existing DB")
        storage = optuna.storages.RDBStorage(url=f"sqlite:///{db}")
        try:
            study = old._create_study(storage, name, fid, sha, payload)
            study.sampler = optuna.samplers.TPESampler(seed=rc.master_seed, n_startup_trials=2)
            for params in seeds:
                study.enqueue_trial(params)
            study.optimize(objective, n_trials=budget, n_jobs=1)
            trials = study.trials
            if len(trials) != budget or any(
                t.number != i or t.state != optuna.trial.TrialState.COMPLETE
                or t.value is None or not math.isfinite(t.value)
                for i, t in enumerate(trials)
            ):
                raise ValueError("Invalid loop budget or state")
            result = dict(status=old.STATUS_DEV_SYNTHETIC, identity=sha, history_count=len(seeds),
                          trials=[(t.params, t.value) for t in trials], best_params=study.best_params)
            if evaluate_outer:
                best = old._suggest_candidate_spec(optuna.trial.FixedTrial(study.best_params),
                                                   families, windows)
                candidate = predict(best, train, test, fid)
                baseline, _ = old._baseline_probs(train, len(test))
                from engine.v10_scheduled_retraining import FIXED_CLASSES, clip_and_renormalize

                probs = clip_and_renormalize(candidate, rc.prob_eps)
                result.update(plan_hash=digest({k: v for k, v in payload.items() if k != "loop"}),
                              outer_hash=old._rows_digest(test),
                              outer_dates=[str(r.prediction_date) for r in test],
                              outer_losses=[-math.log(float(p[FIXED_CLASSES.index(r.label)]))
                                            for r, p in zip(test, probs, strict=True)],
                              outer_keys=[r.row_key for r in test],
                              outer_logloss=loss(test, candidate), baseline_logloss=loss(test, baseline))
            study.set_user_attr("loop_completed", True)
            return result
        finally:
            old._close_storage(storage)
