"""Unit tests for engine.v10_model_research."""

from __future__ import annotations

import contextlib
import dataclasses
from datetime import date, datetime, timezone
import io
import json
from pathlib import Path
import sys
import tempfile
import types
from typing import Any
import unittest
from unittest import mock

import numpy as np

from engine.v10_model_research import ResearchConfig, derive_seed, main, run_research, _purge_train_rows
from engine.v10_scheduled_retraining import FIXED_CLASSES, ContractViolationError, load_and_validate_dataset
from test_v10_scheduled_retraining import _build_synthetic_rows, _write_dataset

SYNTH_SYMBOLS = ("SYNTH_01", "SYNTH_02", "SYNTH_03", "SYNTH_04", "SYNTH_05")
REAL_SYMBOLS = ("7203.T", "6758.T", "9984.T", "8306.T", "9432.T")
NON_FEATURE_KEYS = {
    "symbol", "prediction_date", "target_date", "feature_available_utc",
    "prediction_cutoff_utc", "label_available_utc", "label", "row_key", "row_hash",
}


def _get_field(row: Any, key: str) -> Any:
    return row[key] if isinstance(row, dict) else getattr(row, key)


def _clone_row(row: Any, **updates: Any) -> Any:
    if isinstance(row, dict):
        out = dict(row)
        out.update(updates)
        return out
    if dataclasses.is_dataclass(row):
        return dataclasses.replace(row, **updates)
    raise TypeError(f"Unsupported row type: {type(row)}")


def _to_iso_date(val: Any) -> str:
    if isinstance(val, datetime):
        return val.date().isoformat()
    if isinstance(val, date):
        return val.isoformat()
    return str(val)


def _make_rows(num_days: int = 230, symbols: tuple[str, ...] = SYNTH_SYMBOLS) -> list[dict[str, str]]:
    rows, _ = _build_synthetic_rows(start_date=date(2024, 1, 1), num_days=num_days, symbols=list(symbols))
    return rows


def _write_test_dataset(root: Path, rows: list[dict[str, str]]) -> Path:
    as_of = max(datetime.fromisoformat(r["label_available_utc"].replace("Z", "+00:00")) for r in rows)
    return _write_dataset(root, version="research-fixture", rows=rows,
                          symbols=sorted({r["symbol"] for r in rows}), as_of_utc=as_of)


def _snapshot_dir(root: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(root)): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _make_fake_lightgbm(calls: list[dict[str, Any]]) -> types.ModuleType:
    mod = types.ModuleType("lightgbm")
    mod.__version__ = "9.9.9-mock"

    class FakeLGBMClassifier:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = dict(kwargs)
            self.classes_ = np.asarray([0, 1, 2], dtype=np.int64)
            self._probs = np.asarray([0.2, 0.3, 0.5], dtype=np.float64)

        def fit(self, X: np.ndarray, y: np.ndarray) -> FakeLGBMClassifier:
            calls.append(dict(self.kwargs))
            counts = np.bincount(np.asarray(y, dtype=np.int64), minlength=3).astype(np.float64)
            self._probs = (counts + 1.0) / (counts.sum() + 3.0)
            return self

        def predict_proba(self, X: np.ndarray) -> np.ndarray:
            return np.tile(self._probs, (len(X), 1))

    mod.LGBMClassifier = FakeLGBMClassifier
    return mod


class TestV10ModelResearch(unittest.TestCase):
    def test_end_to_end_real_fit_same_rows_governance_and_cli(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rows = _make_rows(num_days=230)
            udates = sorted({_to_iso_date(_get_field(r, "prediction_date")) for r in rows})
            self.assertGreaterEqual(len(udates), 120)
            self.assertLessEqual(len(udates), 400)
            manifest = _write_test_dataset(root, rows)

            outer_min = len(udates) - 45
            cfg = ResearchConfig(
                outer_min_train_days=outer_min,
                outer_test_days=20,
                inner_test_days=15,
                inner_folds=2,
                master_seed=123,
                synthetic_only=True,
            )
            report = run_research(manifest, cfg)
            encoded = json.dumps(report, sort_keys=True, allow_nan=False)
            self.assertNotIn("unseen", encoded.lower())
            self.assertEqual(report["status"], "DEVELOPMENT_ONLY_SYNTHETIC")
            self.assertFalse(report["promoted_to_official"])
            self.assertTrue(report["synthetic_only"])
            self.assertEqual(report["outer_split_summary"]["outer_fold_count"], 2)
            self.assertEqual(report["outer_split_summary"]["excluded_tail_day_count"], 5)
            self.assertTrue(report["dataset"]["manifest_sha256"])
            self.assertTrue(report["dataset"]["csv_sha256"])
            self.assertTrue(report["config_sha256"])
            self.assertTrue(report["code"]["code_sha256"])

            for fold in report["outer_folds"]:
                self.assertEqual(fold["test_row_keys"], fold["baseline_test_row_keys"])
                self.assertEqual(len(fold["predictions"]), fold["outer_test_row_count"])
                evaluated = [t for t in fold["inner_trials"] if t["status"] == "evaluated"]
                self.assertTrue(evaluated)
                reference = [f["val_row_keys"] for f in evaluated[0]["folds"]]
                for trial in evaluated:
                    self.assertEqual([f["val_row_keys"] for f in trial["folds"]], reference)
                    for f in trial["folds"]:
                        self.assertLess(f["train_max_target_date"], f["val_date_range"][0])
                        self.assertLess(f["train_max_label_available_utc"], f["min_val_cutoff_utc"])
                expected_best = min(evaluated, key=lambda t: (t["inner_pooled_logloss"], t["candidate_id"]))
                self.assertEqual(fold["selected_candidate_id"], expected_best["candidate_id"])
                for pred in fold["predictions"]:
                    for key in ("model_probs", "baseline_probs"):
                        arr = np.asarray(pred[key], dtype=np.float64)
                        self.assertEqual(arr.shape, (len(FIXED_CLASSES),))
                        self.assertTrue(np.all(np.isfinite(arr)))
                        self.assertTrue(np.all((arr >= 0.0) & (arr <= 1.0)))
                        self.assertAlmostEqual(float(arr.sum()), 1.0, places=5)

            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                rc = main([
                    "--manifest", str(manifest), "--synthetic-only",
                    "--outer-min-train-days", str(outer_min),
                    "--outer-test-days", "20", "--inner-test-days", "15",
                    "--inner-folds", "2", "--master-seed", "123",
                ])
            self.assertEqual(rc, 0)
            cli_report = json.loads(stdout.getvalue())
            self.assertEqual(cli_report["outer_pooled"], report["outer_pooled"])

    def test_date_boundary_and_late_label_purge(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rows = _make_rows(num_days=200)
            udates = sorted({_to_iso_date(_get_field(r, "prediction_date")) for r in rows})
            outer_min = len(udates) - 25
            eval_start_str = udates[outer_min]
            probe_date = udates[10]
            cfg = ResearchConfig(
                outer_min_train_days=outer_min,
                outer_test_days=20,
                inner_test_days=15,
                inner_folds=2,
                train_windows=(None,),
                master_seed=7,
                synthetic_only=True,
            )

            m_base = _write_test_dataset(root / "base", rows)
            res_base = run_research(m_base, cfg)
            base_fold = res_base["outer_folds"][0]
            outer_cutoff_iso = base_fold["outer_min_eval_cutoff_utc"]

            sample_la = _get_field(rows[0], "label_available_utc")
            late_val = (
                datetime(2026, 6, 1, tzinfo=timezone.utc)
                if isinstance(sample_la, datetime)
                else "2026-06-01T00:00:00Z"
            )
            rows_late = [
                _clone_row(r, label_available_utc=late_val) if _to_iso_date(_get_field(r, "prediction_date")) == probe_date else r
                for r in rows
            ]
            m_late = _write_test_dataset(root / "late", rows_late)
            res_late = run_research(m_late, cfg)
            late_fold = res_late["outer_folds"][0]
            self.assertEqual(late_fold["outer_eligible_train_row_count"], base_fold["outer_eligible_train_row_count"] - 5)
            self.assertEqual(late_fold["outer_purged_row_count"], base_fold["outer_purged_row_count"] + 5)
            base_inner0 = next(t for t in base_fold["inner_trials"] if t["status"] == "evaluated")["folds"][0]
            late_inner0 = next(t for t in late_fold["inner_trials"] if t["status"] == "evaluated")["folds"][0]
            self.assertEqual(late_inner0["train_row_count"], base_inner0["train_row_count"] - 5)
            self.assertEqual(late_inner0["purged_row_count"], base_inner0["purged_row_count"])

            eq_val = (
                datetime.fromisoformat(outer_cutoff_iso.replace("Z", "+00:00"))
                if isinstance(sample_la, datetime)
                else outer_cutoff_iso
            )
            rows_eq_cut = [
                _clone_row(r, label_available_utc=eq_val) if _to_iso_date(_get_field(r, "prediction_date")) == probe_date else r
                for r in rows
            ]
            res_eq = run_research(_write_test_dataset(root / "eq_cut", rows_eq_cut), cfg)
            self.assertEqual(res_eq["outer_folds"][0]["outer_eligible_train_row_count"], base_fold["outer_eligible_train_row_count"] - 5)

            sample_td = _get_field(rows[0], "target_date")
            boundary_td = date.fromisoformat(eval_start_str) if isinstance(sample_td, date) else eval_start_str
            rows_td = [
                _clone_row(r, target_date=boundary_td) if _to_iso_date(_get_field(r, "prediction_date")) == probe_date else r
                for r in rows
            ]
            res_td = run_research(_write_test_dataset(root / "td_eq", rows_td), cfg)
            self.assertEqual(res_td["outer_folds"][0]["outer_eligible_train_row_count"], base_fold["outer_eligible_train_row_count"] - 5)

    def test_inner_and_outer_purge_exact_cutoff(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            manifest = _write_test_dataset(Path(td), _make_rows(num_days=120))
            data = load_and_validate_dataset(manifest, max_retries=0, backoff_seconds=0, retry_counter=[0])
            dates = sorted({r.prediction_date for r in data.rows})
            for position in (60, 100):
                evaluation = [r for r in data.rows if r.prediction_date == dates[position]]
                cutoff = min(r.prediction_cutoff_utc for r in evaluation)
                prior = [r for r in data.rows if r.prediction_date < dates[position]]
                eligible, _, _, _ = _purge_train_rows(prior, evaluation)
                self.assertTrue(eligible)
                probe = eligible[0]
                variants = (dataclasses.replace(probe, label_available_utc=cutoff),
                            dataclasses.replace(probe, target_date=dates[position]))
                for variant in variants:
                    altered = [variant if r.row_key == probe.row_key else r for r in prior]
                    kept, _, _, _ = _purge_train_rows(altered, evaluation)
                    self.assertNotIn(probe.row_key, {r.row_key for r in kept})
                    self.assertEqual(len(kept), len(eligible) - 1)

    def test_missing_class_window_excluded_and_full_train_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rows = _make_rows(num_days=220)
            udates = sorted({_to_iso_date(_get_field(r, "prediction_date")) for r in rows})
            early_dates = set(udates[:30])
            rows_recent_no_flat = [
                _clone_row(r, label="UP", next_business_day_close="100.600000")
                if (_to_iso_date(_get_field(r, "prediction_date")) not in early_dates and _get_field(r, "label") == "FLAT")
                else r
                for r in rows
            ]
            m_partial = _write_test_dataset(root / "partial", rows_recent_no_flat)
            cfg = ResearchConfig(
                outer_min_train_days=len(udates) - 25,
                outer_test_days=20,
                inner_test_days=15,
                inner_folds=2,
                train_windows=(60, None),
                master_seed=11,
                synthetic_only=True,
            )
            report = run_research(m_partial, cfg)
            trials = report["outer_folds"][0]["inner_trials"]
            w60 = [t for t in trials if t["train_window_days"] == 60 and t["status"] != "skipped"]
            self.assertTrue(w60)
            for t in w60:
                self.assertEqual(t["status"], "excluded")
                self.assertIn("missing_classes", t["exclusion_reason"])
            self.assertIsNone(
                next(t for t in trials if t["candidate_id"] == report["outer_folds"][0]["selected_candidate_id"])["train_window_days"]
            )

            rows_no_flat = [_clone_row(r, label="UP", next_business_day_close="100.600000") if _get_field(r, "label") == "FLAT" else r for r in rows]
            m_missing = _write_test_dataset(root / "missing", rows_no_flat)
            with self.assertRaisesRegex(ValueError, "missing required classes"):
                run_research(m_missing, cfg)

    def test_insufficient_window_excluded_with_reason(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rows = _make_rows(num_days=210)
            udates = sorted({_to_iso_date(_get_field(r, "prediction_date")) for r in rows})
            manifest = _write_test_dataset(root, rows)
            cfg = ResearchConfig(
                outer_min_train_days=len(udates) - 25,
                outer_test_days=20,
                inner_test_days=15,
                inner_folds=2,
                train_windows=(60, 240, None),
                master_seed=19,
                synthetic_only=True,
            )
            report = run_research(manifest, cfg)
            trials = report["outer_folds"][0]["inner_trials"]
            w240 = [t for t in trials if t["train_window_days"] == 240 and t["status"] != "skipped"]
            self.assertTrue(w240)
            for t in w240:
                self.assertEqual(t["status"], "excluded")
                self.assertIn("insufficient_window_dates", t["exclusion_reason"])
            w60 = [t for t in trials if t["train_window_days"] == 60 and t["status"] == "evaluated"]
            self.assertTrue(w60)

    def test_deterministic_reproducibility_same_seed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rows = _make_rows(num_days=200)
            udates = sorted({_to_iso_date(_get_field(r, "prediction_date")) for r in rows})
            manifest = _write_test_dataset(Path(td), rows)
            cfg = ResearchConfig(
                outer_min_train_days=len(udates) - 25,
                outer_test_days=20,
                inner_test_days=15,
                inner_folds=2,
                train_windows=(60, None),
                master_seed=2024,
                synthetic_only=True,
            )
            r1 = run_research(manifest, cfg)
            r2 = run_research(manifest, cfg)
            self.assertEqual(r1, r2)
            self.assertNotEqual(derive_seed(2024, "outer_0", "logistic__c_0.1__w_all"), derive_seed(2025, "outer_0", "logistic__c_0.1__w_all"))

    def test_optional_lightgbm_mock_seed_invariance_and_error_propagation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rows = _make_rows(num_days=200)
            udates = sorted({_to_iso_date(_get_field(r, "prediction_date")) for r in rows})
            manifest = _write_test_dataset(Path(td), rows)
            cfg = ResearchConfig(
                outer_min_train_days=len(udates) - 25,
                outer_test_days=20,
                inner_test_days=15,
                inner_folds=2,
                train_windows=(None,),
                master_seed=99,
                synthetic_only=True,
            )
            with mock.patch.dict(sys.modules, {"lightgbm": None}):
                res_without = run_research(manifest, cfg)
            self.assertIsNone(res_without["dependencies"]["lightgbm"])
            lgb_skipped = [t for t in res_without["outer_folds"][0]["inner_trials"] if t["model_family"] == "lightgbm"]
            self.assertEqual(len(lgb_skipped), 2)
            for t in lgb_skipped:
                self.assertEqual(t["status"], "skipped")
                self.assertEqual(t["exclusion_reason"], "optional_dependency_missing:lightgbm")

            calls: list[dict[str, Any]] = []
            fake_lgb = _make_fake_lightgbm(calls)
            with mock.patch.dict(sys.modules, {"lightgbm": fake_lgb}):
                res_with = run_research(manifest, cfg)
            self.assertEqual(res_with["dependencies"]["lightgbm"], "9.9.9-mock")
            self.assertTrue(calls)
            for kw in calls:
                self.assertEqual(kw["n_estimators"], 50)
                self.assertEqual(kw["min_child_samples"], 10)
                self.assertLessEqual(kw["num_leaves"], 2 ** kw["max_depth"])
                self.assertEqual(kw["n_jobs"], 1)
                self.assertEqual(kw["verbosity"], -1)
                self.assertTrue(kw["deterministic"])

            seeds_without = {
                (t["candidate_id"], f["inner_fold_id"]): f["seed"]
                for t in res_without["outer_folds"][0]["inner_trials"]
                if t["model_family"] != "lightgbm"
                for f in t["folds"]
            }
            seeds_with = {
                (t["candidate_id"], f["inner_fold_id"]): f["seed"]
                for t in res_with["outer_folds"][0]["inner_trials"]
                if t["model_family"] != "lightgbm"
                for f in t["folds"]
            }
            self.assertEqual(seeds_without, seeds_with)

            broken_lgb = types.ModuleType("lightgbm")
            broken_lgb.__version__ = "0.0-broken"
            class BrokenLGBM:
                def __init__(self, **kwargs: Any) -> None:
                    pass
                def fit(self, X: np.ndarray, y: np.ndarray) -> None:
                    raise RuntimeError("boom_fit_error")
            broken_lgb.LGBMClassifier = BrokenLGBM
            with mock.patch.dict(sys.modules, {"lightgbm": broken_lgb}):
                with self.assertRaisesRegex(RuntimeError, "boom_fit_error"):
                    run_research(manifest, cfg)

    def test_rejects_disabled_flag_and_real_manifests(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rows = _make_rows(num_days=160)
            manifest = _write_test_dataset(root / "synth", rows)
            with self.assertRaises(ValueError):
                run_research(manifest, ResearchConfig(outer_min_train_days=100, outer_test_days=20, inner_test_days=15, inner_folds=2, synthetic_only=False))
            with self.assertRaises(ValueError):
                run_research(manifest, ResearchConfig(outer_min_train_days=100, outer_test_days=20, inner_test_days=15, inner_folds=2, synthetic_only=1))  # type: ignore[arg-type]
            with self.assertRaises(ValueError):
                main(["--manifest", str(manifest), "--outer-min-train-days", "100", "--outer-test-days", "20"])

            real_rows = _make_rows(num_days=160, symbols=REAL_SYMBOLS)
            real_manifest = _write_test_dataset(root / "real_syms", real_rows)
            strict_cfg = ResearchConfig(outer_min_train_days=100, outer_test_days=20, inner_test_days=15, inner_folds=2, synthetic_only=True)
            with self.assertRaisesRegex(ValueError, "Non-synthetic symbols rejected"):
                run_research(real_manifest, strict_cfg)

            m_flag = _write_test_dataset(root / "real_flag", rows)
            data = json.loads(m_flag.read_text(encoding="utf-8"))
            data["synthetic"] = False
            m_flag.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaises(ContractViolationError):
                run_research(m_flag, strict_cfg)

            m_src = _write_test_dataset(root / "real_src", rows)
            data2 = json.loads(m_src.read_text(encoding="utf-8"))
            data2["data_source"] = "jquants"
            m_src.write_text(json.dumps(data2), encoding="utf-8")
            with self.assertRaises(ValueError):
                run_research(m_src, strict_cfg)

    def test_inputs_immutable_and_no_files_written(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rows = _make_rows(num_days=180)
            udates = sorted({_to_iso_date(_get_field(r, "prediction_date")) for r in rows})
            manifest = _write_test_dataset(root, rows)
            before = _snapshot_dir(root)
            cfg = ResearchConfig(
                outer_min_train_days=len(udates) - 25,
                outer_test_days=20,
                inner_test_days=15,
                inner_folds=2,
                train_windows=(None,),
                master_seed=5,
                synthetic_only=True,
            )
            run_research(manifest, cfg)
            with contextlib.redirect_stdout(io.StringIO()):
                main([
                    "--manifest", str(manifest), "--synthetic-only",
                    "--outer-min-train-days", str(len(udates) - 25),
                    "--outer-test-days", "20", "--inner-test-days", "15", "--inner-folds", "2",
                ])
            after = _snapshot_dir(root)
            self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
