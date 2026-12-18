"""Offline, fixed synthetic V10 comparison. No model selection or persistence."""

import argparse
from contextlib import redirect_stdout
import hashlib
from importlib.metadata import version
import json
import os
from pathlib import Path
import sys
from time import perf_counter

import numpy as np

from engine import v10_model_research as research

MANIFEST_SHA = "c90c1c828641333d09b95ce9e2dac40d446e3d6bc0b2005f4be281b8e1756fb8"
CSV_SHA = "52faa0b12a03823a08c67e42f2f2521e8b549f6ba1b1c245148835d5ee39f480"
V2_SHA = "cf8c519c01eaf1613ee91239006d57b1c806ff5f23ac1aeb1315ba1015210e49"
CSV_NAME = "research-fixture-v1_features.csv"
SYMBOLS = tuple(f"SYN_{i:02}" for i in range(10))
SEED = 42


def _regular(path):
    if not path or path.is_symlink() or not path.is_file():
        raise ValueError("Expected an existing local regular file")


def _load(path, synthetic_only):
    if synthetic_only is not True:
        raise ValueError("Explicit synthetic_only=True required")
    _regular(path)
    path = path.resolve()
    manifest = path.read_bytes()
    if hashlib.sha256(manifest).hexdigest() != MANIFEST_SHA:
        raise ValueError("Manifest SHA mismatch")
    meta = json.loads(manifest)
    if (meta.get("synthetic") is not True or meta.get("data_source_type") != "synthetic"
            or meta.get("csv_path") != CSV_NAME or meta.get("csv_sha256") != CSV_SHA):
        raise ValueError("Unapproved synthetic manifest")
    csv = path.with_name(CSV_NAME)
    _regular(csv)
    data = csv.read_bytes()
    if hashlib.sha256(data).hexdigest() != CSV_SHA:
        raise ValueError("CSV SHA mismatch")
    # Parse only the verified bytes, even if a file changes after preflight.
    dataset = research.load_and_validate_dataset(
        path, max_retries=0, backoff_seconds=0, retry_counter=[0],
        read_bytes_fn={path: manifest, csv: data}.__getitem__,
    )
    research._validate_synthetic_only(path, dataset, synthetic_only)
    if (dataset.manifest_sha256, dataset.csv_sha256) != (MANIFEST_SHA, CSV_SHA):
        raise ValueError("Loaded SHA mismatch")
    return dataset


def _check(rows, days):
    dates = sorted({r.prediction_date for r in rows})
    if len(dates) != days or len(rows) != days * 10:
        raise ValueError("Incomplete date window")
    if [(r.prediction_date, r.symbol) for r in rows] != [(d, s) for d in dates for s in SYMBOLS]:
        raise ValueError("Invalid daily symbol panel or order")
    if len({r.row_key for r in rows}) != len(rows) or any(
        r.row_key != f"{r.symbol}|{r.prediction_date.isoformat()}" for r in rows
    ):
        raise ValueError("Duplicate or invalid row_key")
    if {r.label for r in rows} != set(research.FIXED_CLASSES):
        raise ValueError("Incomplete classes")


def _fold(rows, offset):
    test = rows[offset * 10:(offset + 20) * 10]
    _check(test, 20)
    eligible, start, cutoff, purged = research._purge_train_rows(rows, test)
    train, reason = research._apply_window(eligible, 120, "external")
    if train is None:
        raise ValueError(reason)
    eval_start = min(r.prediction_date for r in test)
    min_cutoff = min(r.prediction_cutoff_utc for r in test)
    if (start, cutoff) != (eval_start, min_cutoff):
        raise ValueError("Inconsistent evaluation boundaries")
    if any(r.prediction_date >= eval_start for r in train):
        raise ValueError("Train prediction_date reaches evaluation")
    if any(r.target_date >= eval_start for r in train):
        raise ValueError("Train target_date reaches evaluation")
    if any(r.label_available_utc >= min_cutoff for r in train):
        raise ValueError("Train label_available_utc reaches cutoff")
    _check(train, 120)
    if {r.row_key for r in train}.intersection(r.row_key for r in test):
        raise ValueError("Overlapping train/test")
    return train, test, dict(
        train_dates=research._date_bounds(train), test_dates=research._date_bounds(test),
        train_row_keys=[r.row_key for r in train], test_row_keys=[r.row_key for r in test],
        eval_start=start.isoformat(), min_cutoff_utc=cutoff.isoformat(), purged_rows=purged,
        last_target=max(r.target_date for r in train).isoformat(),
        last_label_utc=max(r.label_available_utc for r in train).isoformat(),
    )


def _verify_weights(path):
    _regular(path)
    with path.open("rb") as file:
        if hashlib.file_digest(file, "sha256").hexdigest() != V2_SHA:
            raise ValueError("V2 SHA mismatch")


def _gpu(path, versions):
    _verify_weights(path)
    versions["tabpfn"] = version("tabpfn")
    if versions["tabpfn"] != "10.5.0":
        raise RuntimeError("TabPFN 10.5.0 required")
    import torch
    if not torch.cuda.is_available() or str(torch.empty(1, device="cuda:0").device) != "cuda:0":
        raise RuntimeError("CUDA device 0 required")
    versions.update(torch=torch.__version__, cuda=torch.version.cuda,
                    gpu=torch.cuda.get_device_name(0))
    from tabpfn import TabPFNClassifier
    return TabPFNClassifier


def _dependencies(mode, weights):
    if mode not in ("cpu", "gpu") or (mode == "cpu" and weights is not None):
        raise ValueError("Invalid mode or unexpected weights")
    if mode == "gpu" and weights is None:
        raise ValueError("--mode gpu requires --weights")
    versions = {p: version(p) for p in ("numpy", "scikit-learn", "lightgbm", "catboost")}
    if versions["catboost"] != "1.2.10":
        raise RuntimeError("CatBoost 1.2.10 required")
    import lightgbm
    from catboost import CatBoostClassifier
    external = {"catboost": CatBoostClassifier}
    settings = {"catboost": dict(task_type="CPU", iterations=50, depth=6, learning_rate=0.1,
                                 thread_count=1, allow_writing_files=False, verbose=False,
                                 random_seed=SEED)}
    if mode == "gpu":
        external["tabpfn_v2"] = _gpu(weights, versions)
        settings["tabpfn_v2"] = dict(model_path=str(weights.resolve()), device="cuda:0",
                                     n_estimators=4, random_state=SEED,
                                     ignore_pretraining_limits=False)
    return versions, lightgbm, external, settings


def _check_device(model):
    devices = getattr(model, "devices_", ())
    if not devices or any(str(d) != "cuda:0" for d in devices):
        raise RuntimeError("Cannot confirm fitted TabPFN on cuda:0")


def _metrics(labels, probs):
    return research._serialize_metrics(
        research.evaluate_predictions(labels, probs, eps=research.PROB_EPS)
    )


def _run(path, *, mode, synthetic_only, smoke=False, weights=None):
    started = perf_counter()
    versions, lgb, external, settings = _dependencies(mode, weights)
    dataset = _load(path, synthetic_only)
    rows = sorted(dataset.rows, key=lambda r: (r.prediction_date, r.symbol))
    _check(rows, 487)
    minimum, count = (467, 1) if smoke else (320, 8)
    specs = {s["model_family"]: s for s in research._build_candidate_grid([120])
             if s["params"].get("C") == 1 or s["params"].get("max_depth") == 6}
    if set(specs) != {"logistic", "random_forest", "lightgbm"}:
        raise RuntimeError("Missing fixed candidate")
    display_settings = {name: dict(params) for name, params in settings.items()}
    if mode == "gpu":
        display_settings["tabpfn_v2"]["model_path"] = weights.name
    display_settings.update(specs, frequency={"window_days": 120})
    models = (*external, *specs, "frequency")
    pooled = {name: [] for name in models}
    labels, folds = [], []
    for i in range(count):
        train, test, info = _fold(rows, minimum + 20 * i)
        x = research._extract_features(train, dataset.feature_columns)
        xt = research._extract_features(test, dataset.feature_columns)
        y = [r.label for r in train]
        yt = [r.label for r in test]
        labels.extend(yt)
        info.update(fold=i + 1, metrics={}, seconds={})
        for name in models:
            tick = perf_counter()
            if name == "frequency":
                probs, info["frequencies"] = research._baseline_probs(train, len(test))
            elif name in specs:
                probs = research._fit_and_predict(specs[name], x.copy(), y.copy(), xt.copy(), SEED, lgb)
            else:
                if name == "tabpfn_v2":
                    if weights.resolve() != Path(settings[name]["model_path"]):
                        raise ValueError("V2 path changed")
                    _verify_weights(weights)
                model = external[name](**settings[name])
                model.fit(x.copy(), y.copy())
                if name == "tabpfn_v2":
                    _check_device(model)
                raw = model.predict_proba(xt.copy())
                if name == "tabpfn_v2":
                    _check_device(model)
                    info["devices"] = list(map(str, model.devices_))
                probs = research._align_and_validate_probs(raw, model.classes_)
            if len(probs) != len(test):
                raise ValueError("Prediction count mismatch")
            info["seconds"][name] = perf_counter() - tick
            info["metrics"][name] = _metrics(yt, probs)
            pooled[name].append(probs)
        folds.append(info)
    return dict(synthetic_only=True, exploratory=True, promoted_to_official=False,
                mode=mode, smoke=smoke, seed=SEED, versions=versions, settings=display_settings,
                manifest_sha256=MANIFEST_SHA, csv_sha256=CSV_SHA,
                weights_sha256=V2_SHA if mode == "gpu" else None,
                feature_columns=dataset.feature_columns, classes=research.FIXED_CLASSES,
                outer_min_days=minimum, train_days=120, test_days=20, eps=research.PROB_EPS,
                folds=folds, pooled={k: _metrics(labels, np.vstack(v)) for k, v in pooled.items()},
                seconds=perf_counter() - started)


def _deny_network(event, args):
    if event in {"socket.connect", "socket.getaddrinfo", "socket.sendto"}:
        raise PermissionError("Offline benchmark")


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--mode", choices=("cpu", "gpu"), required=True)
    parser.add_argument("--synthetic-only", action="store_true", required=True)
    parser.add_argument("--smoke", action="store_true")
    parser.add_argument("--weights", type=Path)
    args = parser.parse_args()
    with redirect_stdout(sys.stderr):
        result = _run(args.manifest, mode=args.mode, synthetic_only=args.synthetic_only,
                      smoke=args.smoke, weights=args.weights)
    print(json.dumps(result, allow_nan=False))


if __name__ == "__main__":
    sys.addaudithook(_deny_network)
    os.environ.update(HF_HUB_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1",
                      TABPFN_DISABLE_TELEMETRY="1", DO_NOT_TRACK="1")
    main()
