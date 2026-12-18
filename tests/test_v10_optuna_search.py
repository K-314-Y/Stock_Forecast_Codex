"""Unit tests for engine.v10_optuna_search."""

from __future__ import annotations

import contextlib
from datetime import date
import fcntl
import io
import json
import os
from pathlib import Path
import sqlite3
import stat
import tempfile
import unittest
from unittest import mock

import numpy as np
import optuna
from optuna.trial import TrialState

from engine import v10_model_research
from engine.v10_model_research import ResearchConfig, run_research
from engine.v10_optuna_search import (
    DB_FILENAME,
    LOCK_FILENAME,
    MARKER_FILENAME,
    STATUS_PARTIAL,
    OptunaSearchConfig,
    StudyLockError,
    main,
    run_optuna_search,
)
from engine.v10_scheduled_retraining import FIXED_CLASSES

try:
    from tests.test_v10_scheduled_retraining import _build_synthetic_rows, _write_dataset
except ModuleNotFoundError:
    from test_v10_scheduled_retraining import _build_synthetic_rows, _write_dataset

SYNTH_SYMBOLS = ["SYN_A", "SYN_B", "SYN_C", "SYN_D", "SYN_E"]
REAL_SYMBOLS = ["7203.T", "6758.T", "9984.T", "8306.T", "9432.T"]


def _make_study_dir(parent: Path, name: str = "study") -> Path:
    path = parent / name
    path.mkdir(mode=0o700)
    os.chmod(path, 0o700)
    return path


def _make_fixture(root: Path, num_days: int = 120, symbols: list[str] | None = None, seed: int = 42) -> tuple[Path, list[dict[str, str]], list[str]]:
    syms = list(SYNTH_SYMBOLS if symbols is None else symbols)
    rows, as_of = _build_synthetic_rows(
        start_date=date(2024, 1, 1),
        num_days=num_days,
        symbols=syms,
        seed=seed,
    )
    manifest = _write_dataset(
        root,
        version="fixture",
        rows=rows,
        symbols=syms,
        as_of_utc=as_of,
    )
    udates = sorted({str(r["prediction_date"]) for r in rows})
    return manifest, rows, udates


def _cfg(
    study_dir: Path,
    outer_min: int,
    *,
    trials_per_fold: int = 3,
    max_new_trials: int | None = None,
    master_seed: int = 42,
    outer_test_days: int = 10,
    inner_test_days: int = 10,
    inner_folds: int = 2,
    synthetic_only: bool = True,
) -> OptunaSearchConfig:
    return OptunaSearchConfig(
        study_dir=study_dir,
        research=ResearchConfig(
            outer_min_train_days=outer_min,
            outer_test_days=outer_test_days,
            inner_test_days=inner_test_days,
            inner_folds=inner_folds,
            master_seed=master_seed,
            synthetic_only=synthetic_only,
        ),
        trials_per_fold=trials_per_fold,
        max_new_trials=max_new_trials,
    )


def _snapshot(study_dir: Path) -> list[str]:
    with contextlib.closing(sqlite3.connect(f"file:{study_dir / DB_FILENAME}?mode=ro", uri=True)) as db:
        return list(db.iterdump())


class TestV10OptunaSearch(unittest.TestCase):
    def test_real_fit_pause_resume_rerun_and_cli_reproducibility(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            manifest, _, udates = _make_fixture(root / "data", num_days=120, seed=42)
            outer_min = len(udates) - 20
            study_dir = _make_study_dir(root, "study_resume")

            rep1 = run_optuna_search(
                manifest, _cfg(study_dir, outer_min, trials_per_fold=3, max_new_trials=2, master_seed=42)
            )
            self.assertEqual(rep1["status"], STATUS_PARTIAL)
            self.assertEqual(rep1["search_status"], STATUS_PARTIAL)
            self.assertFalse(rep1["outer_evaluated"])
            self.assertFalse(rep1["promoted_to_official"])
            self.assertTrue(rep1["synthetic_only"])
            self.assertIsNone(rep1["outer_pooled"])
            self.assertEqual(rep1["budget_summary"]["new_trials_executed"], 2)
            self.assertEqual(rep1["budget_summary"]["total_consumed"], 2)
            self.assertEqual(rep1["outer_split_summary"]["outer_fold_count"], 2)
            for fold in rep1["outer_folds"]:
                self.assertIsNone(fold["outer_test_metrics"])
                self.assertIsNone(fold["baseline_test_metrics"])
                self.assertIsNone(fold["predictions"])
            self.assertEqual(stat.S_IMODE(os.stat(study_dir).st_mode), 0o700)
            for fname in (MARKER_FILENAME, LOCK_FILENAME, DB_FILENAME):
                self.assertEqual(stat.S_IMODE(os.stat(study_dir / fname).st_mode), 0o600)

            rep2 = run_optuna_search(
                manifest, _cfg(study_dir, outer_min, trials_per_fold=3, max_new_trials=2, master_seed=42)
            )
            self.assertEqual(rep2["status"], STATUS_PARTIAL)
            self.assertFalse(rep2["outer_evaluated"])
            self.assertIsNone(rep2["outer_pooled"])
            self.assertEqual(rep2["budget_summary"]["new_trials_executed"], 2)
            self.assertEqual(rep2["budget_summary"]["total_consumed"], 4)
            self.assertEqual(
                [f["study_name"] for f in rep1["outer_folds"]],
                [f["study_name"] for f in rep2["outer_folds"]],
            )

            rep3 = run_optuna_search(
                manifest, _cfg(study_dir, outer_min, trials_per_fold=3, max_new_trials=5, master_seed=42)
            )
            self.assertEqual(rep3["status"], "DEVELOPMENT_ONLY_SYNTHETIC")
            self.assertEqual(rep3["search_status"], "COMPLETE")
            self.assertTrue(rep3["outer_evaluated"])
            self.assertFalse(rep3["promoted_to_official"])
            self.assertTrue(rep3["synthetic_only"])
            self.assertEqual(rep3["budget_summary"]["new_trials_executed"], 2)
            self.assertEqual(rep3["budget_summary"]["total_consumed"], 6)
            self.assertIsNotNone(rep3["outer_pooled"])
            encoded = json.dumps(rep3, sort_keys=True, allow_nan=False)
            self.assertNotIn("unseen", encoded.lower())

            for fold in rep3["outer_folds"]:
                self.assertEqual(fold["consumed_trials"], 3)
                self.assertEqual(fold["test_row_keys"], fold["baseline_test_row_keys"])
                complete = [t for t in fold["trials"] if t["state"] == "COMPLETE"]
                self.assertEqual(len(complete), 3)
                best = min(complete, key=lambda t: (t["inner_pooled_logloss"], t["trial_number"]))
                self.assertEqual(fold["selected_trial_number"], best["trial_number"])
                for tr in complete:
                    self.assertIsNotNone(tr["inner_pooled_metrics"])
                    self.assertTrue(tr["validation_row_keys"])
                    self.assertIsInstance(tr["sampler_seed"], int)
                    self.assertTrue(tr["spec_params"])
                    for inf in tr["inner_folds"]:
                        self.assertLess(inf["train_max_target_date"], inf["val_date_range"][0])
                        self.assertLess(inf["train_max_label_available_utc"], inf["min_val_cutoff_utc"])
                for pred in fold["predictions"]:
                    for key in ("model_probs", "baseline_probs"):
                        arr = np.asarray(pred[key], dtype=np.float64)
                        self.assertEqual(arr.shape, (len(FIXED_CLASSES),))
                        self.assertTrue(np.all(np.isfinite(arr)))
                        self.assertAlmostEqual(float(arr.sum()), 1.0, places=5)

            rep4 = run_optuna_search(
                manifest, _cfg(study_dir, outer_min, trials_per_fold=3, max_new_trials=None, master_seed=42)
            )
            self.assertEqual(rep4["budget_summary"]["new_trials_executed"], 0)
            self.assertEqual(rep4["outer_pooled"], rep3["outer_pooled"])
            self.assertEqual(rep4["outer_folds"], rep3["outer_folds"])

            fresh_dir = _make_study_dir(root, "study_fresh")
            rep_fresh = run_optuna_search(
                manifest, _cfg(fresh_dir, outer_min, trials_per_fold=3, max_new_trials=None, master_seed=42)
            )
            self.assertEqual(rep_fresh["outer_pooled"], rep3["outer_pooled"])
            self.assertEqual(
                [f["selected_trial_number"] for f in rep_fresh["outer_folds"]],
                [f["selected_trial_number"] for f in rep3["outer_folds"]],
            )

            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                rc = main([
                    "--manifest", str(manifest),
                    "--synthetic-only",
                    "--study-dir", str(study_dir),
                    "--trials-per-fold", "3",
                    "--outer-min-train-days", str(outer_min),
                    "--outer-test-days", "10",
                    "--inner-test-days", "10",
                    "--inner-folds", "2",
                    "--master-seed", "42",
                ])
            self.assertEqual(rc, 0)
            cli_rep = json.loads(stdout.getvalue())
            self.assertEqual(cli_rep["outer_pooled"], rep3["outer_pooled"])

    def test_budget_consumes_fail_and_recovers_running_trials(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            manifest, _, udates = _make_fixture(root / "data", num_days=120, seed=42)
            outer_min = len(udates) - 10
            study_dir = _make_study_dir(root, "study_recovery")

            rep_init = run_optuna_search(
                manifest, _cfg(study_dir, outer_min, trials_per_fold=4, max_new_trials=1)
            )
            self.assertEqual(rep_init["status"], STATUS_PARTIAL)
            study_name = rep_init["outer_folds"][0]["study_name"]

            with mock.patch("engine.v10_optuna_search._fit_and_predict", side_effect=RuntimeError("boom")):
                with self.assertRaisesRegex(RuntimeError, "boom"):
                    run_optuna_search(
                        manifest, _cfg(study_dir, outer_min, trials_per_fold=4, max_new_trials=1)
                    )

            storage = optuna.storages.RDBStorage(url=f"sqlite:///{study_dir / DB_FILENAME}")
            try:
                study = optuna.load_study(study_name=study_name, storage=storage)
                trials = study.get_trials(deepcopy=False)
                self.assertEqual(len(trials), 2)
                self.assertEqual(trials[0].state, TrialState.COMPLETE)
                self.assertEqual(trials[1].state, TrialState.FAIL)
                stale = study.ask()
                self.assertEqual(stale.number, 2)
            finally:
                if hasattr(storage, "remove_session"):
                    storage.remove_session()
                if hasattr(storage, "engine"):
                    storage.engine.dispose()

            rep_done = run_optuna_search(
                manifest, _cfg(study_dir, outer_min, trials_per_fold=4, max_new_trials=None)
            )
            self.assertEqual(rep_done["status"], "DEVELOPMENT_ONLY_SYNTHETIC")
            self.assertTrue(rep_done["outer_evaluated"])
            self.assertEqual(rep_done["budget_summary"]["new_trials_executed"], 1)
            self.assertEqual(rep_done["budget_summary"]["recovered_running_trials_count"], 1)
            fold = rep_done["outer_folds"][0]
            self.assertEqual(fold["consumed_trials"], 4)
            self.assertEqual(fold["recovered_running_trials"], [2])
            self.assertEqual([t["state"] for t in fold["trials"]], ["COMPLETE", "FAIL", "FAIL", "COMPLETE"])
            self.assertIn(fold["selected_trial_number"], (0, 3))

    def test_flock_contention_rejected_and_recovers_after_unlock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            manifest, _, udates = _make_fixture(root / "data", num_days=120, seed=42)
            outer_min = len(udates) - 10
            study_dir = _make_study_dir(root, "study_lock")

            lock_path = study_dir / LOCK_FILENAME
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                with self.assertRaises(StudyLockError):
                    run_optuna_search(manifest, _cfg(study_dir, outer_min, trials_per_fold=1))
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)

            rep = run_optuna_search(manifest, _cfg(study_dir, outer_min, trials_per_fold=1))
            self.assertEqual(rep["status"], "DEVELOPMENT_ONLY_SYNTHETIC")

    def test_identity_isolation_preserves_existing_study(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            manifest_a, _, udates = _make_fixture(root / "data_a", num_days=120, seed=42)
            manifest_b, _, _ = _make_fixture(root / "data_b", num_days=120, seed=77)
            outer_min = len(udates) - 10
            study_dir = _make_study_dir(root, "study_iso")

            rep_a = run_optuna_search(
                manifest_a, _cfg(study_dir, outer_min, trials_per_fold=2, master_seed=42)
            )
            study_a = rep_a["outer_folds"][0]["study_name"]
            trials_a_before = rep_a["outer_folds"][0]["trials"]

            before = _snapshot(study_dir)
            for manifest, seed, budget in ((manifest_a, 99, 2), (manifest_a, 42, 3), (manifest_b, 42, 2)):
                with self.subTest(manifest=manifest, seed=seed, budget=budget):
                    with self.assertRaisesRegex(ValueError, "identity mismatch.*study_dir"):
                        run_optuna_search(
                            manifest, _cfg(study_dir, outer_min, trials_per_fold=budget, master_seed=seed)
                        )
                    self.assertEqual(_snapshot(study_dir), before)

            rep_seed = run_optuna_search(
                manifest_a, _cfg(_make_study_dir(root, "seed"), outer_min, trials_per_fold=2, master_seed=99)
            )
            self.assertNotEqual(rep_seed["outer_folds"][0]["study_name"], study_a)
            self.assertEqual(rep_seed["budget_summary"]["new_trials_executed"], 2)

            rep_manifest = run_optuna_search(
                manifest_b, _cfg(_make_study_dir(root, "manifest"), outer_min, trials_per_fold=2, master_seed=42)
            )
            self.assertNotEqual(rep_manifest["outer_folds"][0]["study_name"], study_a)
            self.assertEqual(rep_manifest["budget_summary"]["new_trials_executed"], 2)

            rep_a_again = run_optuna_search(
                manifest_a, _cfg(study_dir, outer_min, trials_per_fold=2, master_seed=42)
            )
            self.assertEqual(rep_a_again["budget_summary"]["new_trials_executed"], 0)
            self.assertEqual(rep_a_again["outer_folds"][0]["trials"], trials_a_before)

            storage = optuna.storages.RDBStorage(url=f"sqlite:///{study_dir / DB_FILENAME}")
            try:
                s_a = optuna.load_study(study_name=study_a, storage=storage)
                s_a.set_user_attr("identity_sha256", "0" * 64)
            finally:
                if hasattr(storage, "remove_session"):
                    storage.remove_session()
                if hasattr(storage, "engine"):
                    storage.engine.dispose()

            with self.assertRaisesRegex(ValueError, "identity mismatch"):
                run_optuna_search(
                    manifest_a, _cfg(study_dir, outer_min, trials_per_fold=2, master_seed=42)
                )

    def test_later_fold_errors_preserve_running_trial(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            manifest, _, dates = _make_fixture(root / "data")
            for error in ("identity mismatch", "queued trial", "budget exceeded"):
                with self.subTest(error=error):
                    directory = _make_study_dir(root, error.replace(" ", "_"))
                    cfg = _cfg(directory, len(dates) - 20, max_new_trials=1)
                    folds = run_optuna_search(manifest, cfg)["outer_folds"]
                    storage = optuna.storages.RDBStorage(url=f"sqlite:///{directory / DB_FILENAME}")
                    try:
                        first, last = [
                            optuna.load_study(study_name=f["study_name"], storage=storage) for f in folds
                        ]
                        first.ask()
                        if error == "identity mismatch":
                            last.set_user_attr("identity_payload", {})
                        elif error == "queued trial":
                            last.enqueue_trial({})
                        else:
                            for _ in range(cfg.trials_per_fold + 1):
                                last.ask()
                    finally:
                        storage.remove_session()
                        storage.engine.dispose()
                    before = _snapshot(directory)
                    with self.assertRaisesRegex(ValueError, error):
                        run_optuna_search(manifest, cfg)
                    self.assertEqual(_snapshot(directory), before)

    def test_interrupted_creation_requires_trial_free_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            manifest, _, dates = _make_fixture(root / "data")
            create = optuna.create_study
            for has_trial in (False, True):
                directory = _make_study_dir(root, str(has_trial))
                cfg = _cfg(directory, len(dates) - 20, max_new_trials=1)
                created = []

                def interrupt(**kwargs):
                    if created:
                        if has_trial:
                            created[0].ask()
                        raise RuntimeError("interrupted")
                    created.append(create(**kwargs))
                    return created[0]

                with mock.patch.object(optuna, "create_study", side_effect=interrupt):
                    with self.assertRaisesRegex(RuntimeError, "interrupted"):
                        run_optuna_search(manifest, cfg)
                if has_trial:
                    before = _snapshot(directory)
                    with self.assertRaisesRegex(ValueError, "identity mismatch"):
                        run_optuna_search(manifest, cfg)
                    self.assertEqual(_snapshot(directory), before)
                else:
                    report = run_optuna_search(manifest, cfg)
                    self.assertEqual(len(report["outer_folds"]), 2)
                    self.assertEqual(report["budget_summary"]["new_trials_executed"], 1)

    def test_study_dir_guards_real_data_rejection_and_missing_class(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            manifest, rows, udates = _make_fixture(root / "data", num_days=120, seed=42)
            outer_min = len(udates) - 10

            with self.assertRaises(ValueError):
                run_optuna_search(manifest, _cfg(Path("relative/study"), outer_min, trials_per_fold=1))

            with self.assertRaises(ValueError):
                run_optuna_search(manifest, _cfg(root / "missing_dir", outer_min, trials_per_fold=1))

            bad_mode = root / "bad_mode"
            bad_mode.mkdir(mode=0o755)
            os.chmod(bad_mode, 0o755)
            with self.assertRaisesRegex(ValueError, "0700"):
                run_optuna_search(manifest, _cfg(bad_mode, outer_min, trials_per_fold=1))

            real_dir = _make_study_dir(root, "real_target")
            sym_dir = root / "sym_study"
            sym_dir.symlink_to(real_dir)
            with self.assertRaisesRegex(ValueError, "symlink"):
                run_optuna_search(manifest, _cfg(sym_dir, outer_min, trials_per_fold=1))

            foreign_dir = _make_study_dir(root, "foreign")
            foreign_file = foreign_dir / "unrelated.txt"
            foreign_file.write_text("keep", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "unexpected files"):
                run_optuna_search(manifest, _cfg(foreign_dir, outer_min, trials_per_fold=1))
            self.assertEqual(os.listdir(foreign_dir), ["unrelated.txt"])

            forbidden_parent = root / "official"
            forbidden_parent.mkdir()
            forbidden_study = _make_study_dir(forbidden_parent, "study")
            with self.assertRaisesRegex(ValueError, "forbidden"):
                run_optuna_search(manifest, _cfg(forbidden_study, outer_min, trials_per_fold=1))

            repo_root = Path(v10_model_research.__file__).resolve().parents[1]
            with self.assertRaises(ValueError):
                run_optuna_search(manifest, _cfg(repo_root, outer_min, trials_per_fold=1))

            valid_dir = _make_study_dir(root, "valid")
            with self.assertRaisesRegex(ValueError, "synthetic_only"):
                run_optuna_search(manifest, _cfg(valid_dir, outer_min, trials_per_fold=1, synthetic_only=False))

            with self.assertRaises(ValueError):
                run_optuna_search(manifest, _cfg(valid_dir, outer_min, trials_per_fold=0))
            with self.assertRaises(ValueError):
                run_optuna_search(manifest, _cfg(valid_dir, outer_min, trials_per_fold=101))
            with self.assertRaises(ValueError):
                run_optuna_search(manifest, _cfg(valid_dir, outer_min, trials_per_fold=2, max_new_trials=0))

            real_manifest, _, _ = _make_fixture(root / "real_syms", num_days=120, symbols=REAL_SYMBOLS, seed=42)
            with self.assertRaisesRegex(ValueError, "Non-synthetic symbols"):
                run_optuna_search(real_manifest, _cfg(valid_dir, outer_min, trials_per_fold=1))

            rows_no_flat = [
                dict(r, label="UP", next_business_day_close="100.600000") if r["label"] == "FLAT" else r
                for r in rows
            ]
            _, as_of = _build_synthetic_rows(
                start_date=date(2024, 1, 1), num_days=120, symbols=list(SYNTH_SYMBOLS), seed=42
            )
            missing_cls_manifest = _write_dataset(
                root / "no_flat", version="fixture", rows=rows_no_flat, symbols=list(SYNTH_SYMBOLS), as_of_utc=as_of
            )
            with self.assertRaisesRegex(ValueError, "missing required classes"):
                run_optuna_search(missing_cls_manifest, _cfg(valid_dir, outer_min, trials_per_fold=1))

    def test_candidate_seed_identity_is_parameter_based(self) -> None:
        from engine.v10_optuna_search import _suggest_candidate_spec
        from engine.v10_model_research import derive_seed
        class Trial:
            def __init__(self, number):
                self.number = number
            def suggest_categorical(self, name, choices):
                return choices[0]
            def suggest_float(self, name, low, high, log=False):
                return 0.5
        a = _suggest_candidate_spec(Trial(1), ["logistic"], [60])
        b = _suggest_candidate_spec(Trial(9), ["logistic"], [60])
        self.assertEqual(a, b)
        self.assertEqual(derive_seed(42, "inner_0", a["candidate_id"]),
                         derive_seed(42, "inner_0", b["candidate_id"]))

    def test_hardlinked_lock_is_rejected_without_changes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            manifest, _, dates = _make_fixture(root / "data")
            study_dir = _make_study_dir(root)
            original = root / "unrelated-file"
            original.write_bytes(b"unchanged")
            os.chmod(original, 0o600)
            os.link(original, study_dir / LOCK_FILENAME)
            with self.assertRaisesRegex(ValueError, "hardlink"):
                run_optuna_search(manifest, _cfg(study_dir, len(dates)-10, trials_per_fold=1))
            self.assertEqual(original.read_bytes(), b"unchanged")
            self.assertEqual(stat.S_IMODE(original.stat().st_mode), 0o600)
            self.assertEqual(set(os.listdir(study_dir)), {LOCK_FILENAME})

    def test_existing_fixed_grid_research_engine_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            manifest, _, udates = _make_fixture(root / "data", num_days=120, seed=42)
            outer_min = len(udates) - 10
            research_path = Path(v10_model_research.__file__).resolve()
            before_bytes = research_path.read_bytes()
            rcfg = ResearchConfig(
                outer_min_train_days=outer_min,
                outer_test_days=10,
                inner_test_days=10,
                inner_folds=2,
                train_windows=(None,),
                master_seed=42,
                synthetic_only=True,
            )
            fixed_before = run_research(manifest, rcfg)

            study_dir = _make_study_dir(root, "study_fixed_check")
            optuna_rep = run_optuna_search(manifest, _cfg(study_dir, outer_min, trials_per_fold=2))
            self.assertEqual(optuna_rep["status"], "DEVELOPMENT_ONLY_SYNTHETIC")

            fixed_after = run_research(manifest, rcfg)
            self.assertEqual(research_path.read_bytes(), before_bytes)
            self.assertEqual(fixed_after["outer_pooled"], fixed_before["outer_pooled"])


if __name__ == "__main__":
    unittest.main()
