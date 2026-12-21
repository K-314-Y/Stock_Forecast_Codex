"""Synthetic research only. No publication, adoption or trained model export."""

from dataclasses import asdict, dataclass
import importlib
import json
import os
from pathlib import Path
import platform
import stat

import numpy as np
import optuna
from optuna.trial import TrialState
from sklearn.ensemble import RandomForestClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from threadpoolctl import threadpool_limits

from engine import v10_model_research as research
from engine import v10_optuna_search as search
from engine import v10_scheduled_retraining as shared

MODELS = ("logistic", "random_forest", "lightgbm", "catboost", "xgboost")


TPE_STARTUP = 10
FINAL_KEYS = {"final_reserved", "final", "final_failed"}


@dataclass(frozen=True)
class CompareConfig:
    study_dir: Path
    synthetic_only: bool = False
    trials_per_model: int = 100
    holdout_days: int = 20
    inner_folds: int = 2
    inner_test_days: int = 20
    train_windows: tuple[int | None, ...] = research.DEFAULT_TRAIN_WINDOWS
    master_seed: int = 42
    max_new_trials: int | None = None

    def validate(self):
        if self.synthetic_only is not True:
            raise ValueError("synthetic_only must be strictly True")
        research.ResearchConfig(
            synthetic_only=self.synthetic_only, outer_test_days=self.holdout_days,
            inner_folds=self.inner_folds, inner_test_days=self.inner_test_days,
            train_windows=self.train_windows,
        ).validate()
        if type(self.master_seed) is not int:
            raise ValueError("integer master_seed required")
        if type(self.trials_per_model) is not int or not 1 <= self.trials_per_model <= 100:
            raise ValueError("trials_per_model must be 1..100")
        if self.max_new_trials is not None and (
            type(self.max_new_trials) is not int or self.max_new_trials < 0
        ):
            raise ValueError("invalid max_new_trials")


def _dependencies():
    versions = {"python": platform.python_version()}
    errors = []
    for name in (*MODELS[2:], "numpy", "scipy", "sklearn", "joblib", "threadpoolctl",
                 "optuna", "sqlalchemy"):
        try:
            versions[name] = importlib.import_module(name).__version__
        except (ImportError, OSError) as exc:
            errors.append(f"{name} ({exc})")
    if errors:
        raise ImportError("Required dependencies unavailable: " + ", ".join(errors))
    if int(versions["xgboost"].split(".")[0]) < 2:
        raise ImportError("xgboost >= 2 required for CPU device selection")
    return versions


def _load(path, cfg):
    path = Path(path).absolute()
    if (path.suffix != ".json" or path.resolve() != path
            or set(map(str.lower, path.parts)) & research._FORBIDDEN_PATH_SEGMENTS):
        raise ValueError("unsafe manifest path")
    directory = os.open(path.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        return _load_inputs(path, cfg, directory)
    finally:
        os.close(directory)


def _load_inputs(path, cfg, directory):
    def read_regular(name):
        def opener(filename, flags):
            return os.open(filename, flags | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)

        with open(name, "rb", opener=opener) as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("unsafe synthetic input")
            return stream.read()

    manifest = read_regular(path.name)
    raw = json.loads(manifest)
    if not isinstance(raw, dict) or not isinstance(raw.get("csv_path"), str):
        raise ValueError("invalid manifest csv_path")
    csv = Path(raw["csv_path"])
    if csv.name != str(csv) or csv.suffix != ".csv" or (path.parent / csv).is_symlink():
        raise ValueError("expected a sibling synthetic CSV")

    def read_input(p):
        if p == path:
            return manifest
        if p != path.parent / csv:
            raise ValueError("unexpected CSV path")
        return read_regular(csv.name)

    dataset = shared.load_and_validate_dataset(
        path, max_retries=0, backoff_seconds=0, retry_counter=[0],
        read_bytes_fn=read_input,
    )
    research._validate_synthetic_only(path, dataset, cfg.synthetic_only)
    return dataset


def _split(dataset, cfg):
    rows = sorted(dataset.rows, key=lambda r: (r.prediction_date, r.symbol, r.row_key))
    dates = sorted({r.prediction_date for r in rows})
    if len(dates) <= cfg.holdout_days:
        raise ValueError("insufficient history for holdout")
    test = [r for r in rows if r.prediction_date >= dates[-cfg.holdout_days]]
    train, _, _, purged = research._purge_train_rows(rows, test)
    dates = sorted({r.prediction_date for r in train})
    start = len(dates) - cfg.inner_folds * cfg.inner_test_days
    if start < 1:
        raise ValueError("insufficient purged history for inner CV")
    splits = []
    for i in range(cfg.inner_folds):
        block = set(dates[start:start + cfg.inner_test_days])
        val = [r for r in train if r.prediction_date in block]
        fit, _, cutoff, dropped = research._purge_train_rows(train, val)
        splits.append((f"inner_{i}", fit, val, cutoff, dropped))
        start += cfg.inner_test_days
    windows, excluded = search._eligible_windows_for_fold(cfg.train_windows, "final", train, splits)
    return train, test, splits, windows, excluded, purged


def _suggest(trial, name, windows):
    trial.suggest_categorical("window", windows)
    integer, real, choice = trial.suggest_int, trial.suggest_float, trial.suggest_categorical
    if name == "logistic":
        real("C", 1e-4, 1e3, log=True)
        choice("class_weight", [None, "balanced"])
        choice("solver", ["lbfgs", "newton-cg"])
        real("tol", 1e-6, 1e-3, log=True)
    elif name == "random_forest":
        integer("n_estimators", 64, 384, step=32)
        integer("max_depth", 3, 24)
        integer("min_samples_leaf", 1, 32, log=True)
        real("max_features", 0.25, 1.0)
        choice("class_weight", [None, "balanced"])
        choice("criterion", ["gini", "entropy"])
    else:
        integer("iterations" if name == "catboost" else "n_estimators", 50, 350, step=25)
        real("learning_rate", 0.01, 0.3, log=True)
        if name == "catboost":
            integer("depth", 3, 8)
            real("l2_leaf_reg", 0.1, 30, log=True)
            real("random_strength", 0.01, 5, log=True)
            real("bagging_temperature", 0, 5)
        else:
            depth = integer("max_depth", 3, 9)
            real("colsample_bytree", 0.5, 1)
            real("subsample", 0.6, 1)
            real("reg_alpha", 1e-6, 10, log=True)
            real("reg_lambda", 1e-4, 30, log=True)
            if name == "lightgbm":
                integer("num_leaves", 4, min(128, 2**depth))
                integer("min_child_samples", 3, 40)
            else:
                real("min_child_weight", 0.1, 20, log=True)
                real("gamma", 1e-5, 5, log=True)


def _model(name, seed, params):
    if name == "logistic":
        return make_pipeline(StandardScaler(), LogisticRegression(
            random_state=seed, max_iter=2000, **params))
    if name == "random_forest":
        return RandomForestClassifier(random_state=seed, n_jobs=1, **params)
    if name == "lightgbm":
        from lightgbm import LGBMClassifier
        return LGBMClassifier(random_state=seed, n_jobs=1, objective="multiclass",
                              deterministic=True, force_col_wise=True, verbosity=-1,
                              subsample_freq=1, **params)
    if name == "catboost":
        from catboost import CatBoostClassifier
        return CatBoostClassifier(random_seed=seed, thread_count=1, task_type="CPU",
                                  allow_writing_files=False, verbose=False,
                                  bootstrap_type="Bayesian", loss_function="MultiClass", **params)
    if name == "xgboost":
        from xgboost import XGBClassifier
        return XGBClassifier(random_state=seed, n_jobs=1, device="cpu", tree_method="hist",
                             objective="multi:softprob", num_class=len(shared.FIXED_CLASSES),
                             **params)
    raise ValueError(name)


def _predict(name, seed, params, columns, pool, val):
    options = dict(params)
    rows, error = research._apply_window(pool, options.pop("window"), name)
    if error:
        raise ValueError(error)
    model = _model(name, seed, options)
    y = np.array([research.CLASS_TO_IDX[r.label] for r in rows])
    model.fit(research._extract_features(rows, columns), y)
    kwargs = {"thread_count": 1} if name == "catboost" else {}
    probs = model.predict_proba(research._extract_features(val, columns), **kwargs)
    if len(probs) != len(val) or set(model.classes_) != set(range(len(shared.FIXED_CLASSES))):
        raise ValueError("invalid model output")
    return research._align_and_validate_probs(probs, model.classes_)


def _metrics(rows, probs):
    return shared.evaluate_predictions([r.label for r in rows], probs, eps=research.PROB_EPS)


def _plans(cfg, dataset, versions):
    settings = asdict(cfg)
    for key in ("study_dir", "max_new_trials"):
        del settings[key]
    payload = research._to_jsonable({
        "config": settings, "dependencies": versions,
        "manifest": dataset.manifest_sha256, "csv": dataset.csv_sha256,
        "code": {Path(p).name: shared._sha256_file(Path(p))
                 for p in (__file__, research.__file__, search.__file__, shared.__file__)},
    })
    plans = []
    for name in MODELS:
        identity = dict(payload, model=name)
        digest = research._canonical_sha256(identity)
        plans.append(dict(study_name=f"five_synthetic_{name}_{digest}", outer_id="final",
                          identity_sha256=digest, identity_payload=identity))
    return plans


def _trial_digest(name, number, params, value):
    return research._canonical_sha256([name, number, params, value])


def _qualified(trials, budget):
    # PRUNED is forbidden and FAIL does not count toward TPE startup.
    # The eleventh completion therefore used at least ten completed observations.
    minimum = (4 * budget + 4) // 5
    if budget > TPE_STARTUP:
        minimum = max(minimum, TPE_STARTUP + 1)
    return sum(t.state == TrialState.COMPLETE for t in trials) >= minimum


def _open_studies(storage, plans, budget):
    existing = search._preflight_studies(storage, plans, budget)
    studies = {}
    blocked = False
    for name, plan in zip(MODELS, plans):
        study = existing.get(plan["study_name"]) or search._create_study(storage, **plan)
        if study.direction != optuna.study.StudyDirection.MINIMIZE:
            raise ValueError("unexpected study direction")
        trials = study.trials
        attrs = study.user_attrs
        if (blocked and trials) or attrs.get("attempted", 0) > len(trials):
            raise ValueError("unexpected trial history")
        if name != MODELS[0] and FINAL_KEYS.intersection(attrs):
            raise ValueError("unexpected final owner")
        for number, trial in enumerate(trials):
            if trial.number != number or trial.state == TrialState.PRUNED:
                raise ValueError("unexpected trial history")
            if trial.state == TrialState.RUNNING and number != len(trials) - 1:
                raise ValueError("unexpected running trial")
            # A crash between writing the checksum and tell can leave it on
            # a recovered trial, but only COMPLETE can have a stored loss.
            if trial.state != TrialState.COMPLETE and (
                trial.values is not None or (trial.state == TrialState.RUNNING
                                             and trial.datetime_complete is not None)
            ):
                raise ValueError("unexpected trial state")
            if trial.state == TrialState.COMPLETE and trial.user_attrs.get("checksum") != (
                _trial_digest(name, number, trial.params, trial.value)
            ):
                raise ValueError("invalid trial checksum")
        blocked = len(trials) < budget or trials[-1].state == TrialState.RUNNING
        studies[name] = study
    if FINAL_KEYS.intersection(studies[MODELS[0]].user_attrs) and any(
        len(study.trials) != budget or any(not t.state.is_finished() for t in study.trials)
        or not _qualified(study.trials, budget)
        for study in studies.values()
    ):
        raise ValueError("incomplete history after final evaluation")
    for study in studies.values():
        search._recover_running_trials(study)
    return studies


def _candidate_error(name, exc):
    # RuntimeError subclasses include lock and storage errors.
    if type(exc) in (ValueError, RuntimeError, FloatingPointError, OverflowError,
                     np.linalg.LinAlgError):
        return True
    if name == "lightgbm":
        from lightgbm.basic import LightGBMError
        return isinstance(exc, LightGBMError)
    if name == "catboost":
        from catboost import CatBoostError
        return isinstance(exc, CatBoostError)
    if name == "xgboost":
        from xgboost.core import XGBoostError
        return isinstance(exc, XGBoostError)
    return False


def _attempt(study, name, seed, columns, splits, windows):
    # A fresh sampler per attempt makes SQLite history sufficient for resume.
    study.sampler = optuna.samplers.TPESampler(seed=seed, n_startup_trials=TPE_STARTUP)
    trial = study.ask()
    study.set_user_attr("attempted", trial.number + 1)
    trial.set_user_attr("seed", seed)
    _suggest(trial, name, windows)
    params = trial.params
    try:
        predictions = [_predict(name, research.derive_seed(seed, fid, name),
                                params, columns, fit, val)
                       for fid, fit, val, _, _ in splits]
        pooled = [row for _, _, val, _, _ in splits for row in val]
        loss = research._extract_logloss(_metrics(pooled, np.vstack(predictions)))
    except Exception as exc:
        if not _candidate_error(name, exc):
            raise
        trial.set_user_attr("error", f"{type(exc).__name__}: {exc}")
        study.tell(trial, state=TrialState.FAIL)
        return
    trial.set_user_attr("checksum", _trial_digest(name, trial.number, params, loss))
    study.tell(trial, loss)


class _FinalCandidateError(Exception):
    pass


def _final(studies, columns, train, test, seed):
    baseline, _ = research._baseline_probs(train, len(test))
    scores = {"class_frequency": _metrics(test, baseline)}
    for name, study in studies.items():
        best = study.best_trial
        try:
            probs = _predict(name, research.derive_seed(seed, "final", name),
                             best.params, columns, train, test)
            scores[name] = dict(_metrics(test, probs), trial=best.number, inner_loss=best.value)
        except Exception as exc:
            if not _candidate_error(name, exc):
                raise
            raise _FinalCandidateError(f"{name}: {type(exc).__name__}: {exc}") from exc
    return scores


def run_compare(manifest_path, config: CompareConfig):
    config.validate()
    dataset = _load(manifest_path, config)
    train, test, splits, windows, excluded, purged = _split(dataset, config)
    plans = _plans(config, dataset, _dependencies())
    with search._locked_study_dir(config.study_dir) as (_, db), threadpool_limits(limits=1):
        storage = optuna.storages.RDBStorage(url=f"sqlite:///{db}")
        try:
            studies = _open_studies(storage, plans, config.trials_per_model)
            remaining = config.max_new_trials
            summary = {}
            for name, study in studies.items():
                for number in range(len(study.trials), config.trials_per_model):
                    if remaining == 0:
                        break
                    seed = research.derive_seed(config.master_seed, name, str(number))
                    _attempt(study, name, seed, dataset.feature_columns, splits, windows)
                    if remaining is not None:
                        remaining -= 1
                trials = study.trials
                summary[name] = {
                    "attempted": len(trials), "counts": search._state_counts(trials),
                    "trials": [dict(number=t.number, state=t.state.name, params=t.params,
                                    loss=t.value, seed=t.user_attrs.get("seed"),
                                    error=t.user_attrs.get("error", "interrupted")
                                    if t.state == TrialState.FAIL else None) for t in trials],
                }
            report = dict(synthetic=True, official=False, adoption_allowed=False,
                          status="PARTIAL", models=summary, holdout=research._date_bounds(test),
                          purged=purged, windows=windows, excluded_windows=excluded)
            if any(s["attempted"] < config.trials_per_model for s in summary.values()):
                return report
            if any(not _qualified(study.trials, config.trials_per_model)
                   for study in studies.values()):
                return dict(report, status="FAILED")
            owner = studies[MODELS[0]]
            key = research._canonical_sha256([plans, summary])
            attrs = owner.user_attrs
            markers = FINAL_KEYS.intersection(attrs)
            if not markers:
                # Commit before even the baseline. A crash leaves a spent reservation.
                owner.set_user_attr("final_reserved", key)
                try:
                    scores = _final(studies, dataset.feature_columns, train, test, config.master_seed)
                except _FinalCandidateError as exc:
                    error = str(exc)
                    owner.set_user_attr("final_failed", dict(
                        error=error, checksum=research._canonical_sha256([key, error])))
                    return dict(report, status="FAILED", error=error)
                owner.set_user_attr("final", dict(scores=scores,
                                    checksum=research._canonical_sha256([key, scores])))
            elif attrs.get("final_reserved") != key or len(markers) > 2:
                raise ValueError("invalid final reservation")
            elif "final_failed" in attrs:
                failed = attrs["final_failed"]
                if (not isinstance(failed, dict) or set(failed) != {"error", "checksum"}
                        or not isinstance(failed["error"], str) or not failed["error"]
                        or failed["checksum"] != research._canonical_sha256([key, failed["error"]])):
                    raise ValueError("invalid final failure")
                return dict(report, status="FAILED", error=failed["error"])
            elif "final" in attrs:
                cached = attrs["final"]
                if (not isinstance(cached, dict) or set(cached) != {"scores", "checksum"}
                        or not isinstance(cached["scores"], dict)
                        or set(cached["scores"]) != {*MODELS, "class_frequency"}
                        or cached["checksum"] != research._canonical_sha256([key, cached["scores"]])):
                    raise ValueError("invalid final checksum")
                scores = cached["scores"]
            else:
                return dict(report, status="FAILED", error="final evaluation interrupted")
            return dict(report, status="COMPLETE", metrics=scores)
        finally:
            search._close_storage(storage)
