"""Comprehensive unittest suite for engine/v10_scheduled_retraining.py."""
from __future__ import annotations

import csv
from datetime import date, datetime, timedelta, timezone
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest

import numpy as np

from engine.v10_scheduled_retraining import (
    COMMITTED_FILENAME,
    FIXED_CLASSES,
    LEDGER_FILENAME,
    LOCK_FILENAME,
    REQUIRED_LABEL_FORMULA,
    RUNS_DIRNAME,
    STAGING_DIRNAME,
    ConcurrentRunLockError,
    ContractViolationError,
    HistoryTamperingError,
    InsufficientUnseenEvaluationError,
    IntegrityError,
    RetrainingDisabledError,
    SingleClassDataError,
    TransientIOError,
    UnsafeOutputDirectoryError,
    VersionCollisionError,
    compute_fixed_label,
    recover_output_directory,
    run_scheduled_retraining,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
TEMPLATE_CONFIG_PATH = REPO_ROOT / "config" / "v10_retraining.template.json"
SERVICE_PATH = REPO_ROOT / "scripts" / "systemd" / "stock-v10-retraining.service"
TIMER_PATH = REPO_ROOT / "scripts" / "systemd" / "stock-v10-retraining.timer"


def _business_days(start: date, count: int) -> list[date]:
    out: list[date] = []
    cur = start
    while len(out) < count:
        if cur.weekday() < 5:
            out.append(cur)
        cur += timedelta(days=1)
    return out


def _build_synthetic_rows(
    *,
    start_date: date,
    num_days: int,
    symbols: list[str],
    seed: int = 101,
    force_label: str | None = None,
    noise_scale: float = 0.25,
    invert_signal: bool = False,
) -> tuple[list[dict[str, str]], datetime]:
    rng = np.random.default_rng(seed)
    days = _business_days(start_date, num_days + 1)
    rows: list[dict[str, str]] = []
    for idx in range(num_days):
        pred_d = days[idx]
        tgt_d = days[idx + 1]
        feat_avail = datetime(pred_d.year, pred_d.month, pred_d.day, 0, 0, 0, tzinfo=timezone.utc)
        pred_cutoff = datetime(pred_d.year, pred_d.month, pred_d.day, 0, 30, 0, tzinfo=timezone.utc)
        label_avail = datetime(tgt_d.year, tgt_d.month, tgt_d.day, 7, 0, 0, tzinfo=timezone.utc)
        for sym in symbols:
            f1 = float(rng.normal(0.0, 1.2))
            f2 = float(rng.normal(0.0, 1.2))
            f3 = float(rng.normal(0.0, 1.0))
            f4 = float(rng.normal(0.0, 1.0))
            sign = -1.0 if invert_signal else 1.0
            score = sign * (2.2 * f1 * f2) + 0.15 * f3 + float(rng.normal(0.0, noise_scale))
            if force_label is not None:
                if force_label == "UP":
                    ratio = 1.006
                elif force_label == "DOWN":
                    ratio = 0.994
                else:
                    ratio = 1.000
            else:
                if score > 0.7:
                    ratio = 1.006
                elif score < -0.7:
                    ratio = 0.994
                else:
                    ratio = 1.000
            next_open = 100.0
            next_close = round(next_open * ratio, 6)
            label = compute_fixed_label(next_open, next_close)
            rows.append(
                {
                    "symbol": sym,
                    "prediction_date": pred_d.isoformat(),
                    "target_date": tgt_d.isoformat(),
                    "feature_available_utc": feat_avail.isoformat().replace("+00:00", "Z"),
                    "prediction_cutoff_utc": pred_cutoff.isoformat().replace("+00:00", "Z"),
                    "label_available_utc": label_avail.isoformat().replace("+00:00", "Z"),
                    "f1": f"{f1:.8f}",
                    "f2": f"{f2:.8f}",
                    "f3": f"{f3:.8f}",
                    "f4": f"{f4:.8f}",
                    "next_business_day_open": f"{next_open:.6f}",
                    "next_business_day_close": f"{next_close:.6f}",
                    "label": label,
                }
            )
    last_tgt = days[num_days]
    as_of_utc = datetime(last_tgt.year, last_tgt.month, last_tgt.day, 23, 59, 0, tzinfo=timezone.utc)
    return rows, as_of_utc


def _write_dataset(
    base_dir: Path,
    *,
    version: str,
    rows: list[dict[str, str]],
    symbols: list[str],
    as_of_utc: datetime,
    manifest_overrides: dict | None = None,
) -> Path:
    base_dir.mkdir(parents=True, exist_ok=True)
    csv_name = f"{version}_features.csv"
    csv_path = base_dir / csv_name
    fieldnames = [
        "symbol",
        "prediction_date",
        "target_date",
        "feature_available_utc",
        "prediction_cutoff_utc",
        "label_available_utc",
        "f1",
        "f2",
        "f3",
        "f4",
        "next_business_day_open",
        "next_business_day_close",
        "label",
    ]
    with csv_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)

    csv_sha256 = hashlib.sha256(csv_path.read_bytes()).hexdigest()
    pred_dates = [r["prediction_date"] for r in rows]
    as_of_str = as_of_utc.isoformat().replace("+00:00", "Z")
    manifest = {
        "version": version,
        "csv_path": csv_name,
        "csv_sha256": csv_sha256,
        "as_of_utc": as_of_str,
        "synthetic": True,
        "data_source_type": "synthetic",
        "schema_version": "v10.synthetic.dataset.v1",
        "feature_columns": ["f1", "f2", "f3", "f4"],
        "label_column": "label",
        "label_definition": {
            "formula": REQUIRED_LABEL_FORMULA,
            "horizon": 1,
            "up_threshold": 1.002,
            "down_threshold": 0.998,
            "classes": list(FIXED_CLASSES),
        },
        "symbols": list(symbols),
        "date_range": {
            "start_date": min(pred_dates),
            "end_date": max(pred_dates),
        },
        "gates": {
            "rights": {
                "status": "verified",
                "evidence": "synthetic_generator_internal_only",
                "checked_at_utc": as_of_str,
            },
            "pit": {
                "status": "verified",
                "evidence": "all_feature_timestamps_strictly_pre_cutoff",
                "checked_at_utc": as_of_str,
            },
            "corporate_actions": {
                "status": "verified",
                "evidence": "synthetic_split_free_adjusted_series",
                "checked_at_utc": as_of_str,
            },
            "training_eligibility": {
                "status": "verified",
                "evidence": "isolated_synthetic_dry_run_approved",
                "checked_at_utc": as_of_str,
            },
        },
    }
    if manifest_overrides:
        manifest.update(manifest_overrides)
    manifest_path = base_dir / f"{version}_manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest_path


def _write_enabled_config(base_dir: Path, overrides: dict | None = None) -> Path:
    cfg = json.loads(TEMPLATE_CONFIG_PATH.read_text(encoding="utf-8"))
    cfg["enabled"] = True
    cfg["io_retry"] = {"max_retries": 2, "backoff_seconds": 0.0}
    if overrides:
        for k, v in overrides.items():
            cfg[k] = v
    base_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = base_dir / "v10_retraining.enabled.json"
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return cfg_path


class TestV10ScheduledRetraining(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data_dir = self.root / "inbox"
        self.out_dir = self.root / "out"
        self.symbols = ["SYN_A", "SYN_B", "SYN_C", "SYN_D", "SYN_E"]

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_two_versions_real_fit_compare_save_and_incumbent_frozen(self) -> None:
        cfg_path = _write_enabled_config(self.root)
        all_rows, as_of_v2 = _build_synthetic_rows(
            start_date=date(2026, 1, 5),
            num_days=40,
            symbols=self.symbols,
            seed=42,
        )
        v1_days = sorted({r["prediction_date"] for r in all_rows})[:24]
        v1_rows = [r for r in all_rows if r["prediction_date"] in set(v1_days)]
        as_of_v1 = datetime(2026, 2, 10, 23, 59, 0, tzinfo=timezone.utc)
        m1 = _write_dataset(
            self.data_dir,
            version="v1",
            rows=v1_rows,
            symbols=self.symbols,
            as_of_utc=as_of_v1,
        )

        res1 = run_scheduled_retraining(
            manifest_path=m1,
            config_path=cfg_path,
            output_dir=self.out_dir,
            runtime_enable_synthetic=True,
            runtime_synthetic_only=True,
        )
        self.assertEqual(res1["status"], "COMPLETED")
        self.assertEqual(res1["decision"], "CANDIDATE_ACCEPTED_SYNTHETIC_ONLY")
        self.assertFalse(res1["promoted_to_official"])
        self.assertTrue(res1["synthetic_only"])
        self.assertEqual(res1["incumbent"]["source"], "initial_fixed_legacy_logistic")
        self.assertEqual(res1["counts"]["scaler_n_samples_seen"], res1["counts"]["train_rows"])
        self.assertLess(res1["counts"]["scaler_n_samples_seen"], res1["counts"]["total_rows"])
        self.assertLess(
            res1["candidate"]["eval_metrics"]["log_loss"],
            res1["incumbent"]["eval_metrics"]["log_loss"],
        )
        self.assertLess(
            res1["candidate"]["eval_metrics"]["log_loss"],
            res1["baseline"]["eval_metrics"]["log_loss"],
        )
        cm_sum = sum(sum(row) for row in res1["candidate"]["eval_metrics"]["confusion_matrix"])
        self.assertEqual(cm_sum, res1["counts"]["eval_rows"])
        self.assertEqual(res1["boundaries"]["evaluation_independence_status"], "UNSEEN_INDEPENDENT")
        self.assertEqual(res1["random_seed"], 42)
        self.assertEqual(len(res1["config_hash"]), 64)
        self.assertTrue(bool(res1["git_commit"]))
        self.assertTrue((self.out_dir / RUNS_DIRNAME / "v1" / COMMITTED_FILENAME).is_file())

        # Version 2 adds 16 strictly unseen days while keeping all v1 rows unchanged.
        m2 = _write_dataset(
            self.data_dir,
            version="v2",
            rows=all_rows,
            symbols=self.symbols,
            as_of_utc=as_of_v2,
        )
        res2 = run_scheduled_retraining(
            manifest_path=m2,
            config_path=cfg_path,
            output_dir=self.out_dir,
            runtime_enable_synthetic=True,
            runtime_synthetic_only=True,
        )
        self.assertEqual(res2["status"], "COMPLETED")
        self.assertFalse(res2["promoted_to_official"])
        self.assertEqual(res2["incumbent"]["source"], "frozen_prior_incumbent")
        self.assertEqual(res2["incumbent"]["version"], "v1")
        self.assertEqual(
            res2["incumbent"]["artifact_sha256"],
            res1["candidate"]["artifact_sha256"],
        )
        self.assertGreater(
            res2["boundaries"]["eval_date_range"][0],
            res1["boundaries"]["eval_date_range"][1],
        )
        self.assertEqual(res2["boundaries"]["previously_viewed_max_date"], res1["boundaries"]["eval_date_range"][1])
        self.assertEqual(res2["boundaries"]["evaluation_independence_status"], "UNSEEN_INDEPENDENT")
        self.assertEqual(res2["counts"]["scaler_n_samples_seen"], res2["counts"]["train_rows"])
        self.assertEqual(
            res2["candidate"]["eval_metrics"]["sample_count"],
            res2["incumbent"]["eval_metrics"]["sample_count"],
        )
        self.assertEqual(
            res2["candidate"]["eval_metrics"]["sample_count"],
            res2["baseline"]["eval_metrics"]["sample_count"],
        )
        self.assertTrue((self.out_dir / RUNS_DIRNAME / "v2" / "report.json").is_file())

    def test_duplicate_version_noop_and_collision_rejected(self) -> None:
        cfg_path = _write_enabled_config(self.root)
        rows, as_of = _build_synthetic_rows(start_date=date(2026, 1, 5), num_days=24, symbols=self.symbols)
        m1 = _write_dataset(self.data_dir, version="v1", rows=rows, symbols=self.symbols, as_of_utc=as_of)
        res1 = run_scheduled_retraining(
            manifest_path=m1,
            config_path=cfg_path,
            output_dir=self.out_dir,
            runtime_enable_synthetic=True,
            runtime_synthetic_only=True,
        )
        self.assertEqual(res1["status"], "COMPLETED")
        report_bytes_before = (self.out_dir / RUNS_DIRNAME / "v1" / "report.json").read_bytes()

        # Exact same version + hash -> idempotent NO-OP.
        res_dup = run_scheduled_retraining(
            manifest_path=m1,
            config_path=cfg_path,
            output_dir=self.out_dir,
            runtime_enable_synthetic=True,
            runtime_synthetic_only=True,
        )
        self.assertEqual(res_dup["status"], "NOOP_ALREADY_SUCCEEDED")
        self.assertEqual(report_bytes_before, (self.out_dir / RUNS_DIRNAME / "v1" / "report.json").read_bytes())

        # Same version name with different CSV hash -> immutable collision rejected.
        altered_rows, altered_as_of = _build_synthetic_rows(
            start_date=date(2026, 1, 5), num_days=24, symbols=self.symbols, seed=999
        )
        m1_collide = _write_dataset(
            self.root / "collide",
            version="v1",
            rows=altered_rows,
            symbols=self.symbols,
            as_of_utc=altered_as_of,
        )
        with self.assertRaises(VersionCollisionError):
            run_scheduled_retraining(
                manifest_path=m1_collide,
                config_path=cfg_path,
                output_dir=self.out_dir,
                runtime_enable_synthetic=True,
                runtime_synthetic_only=True,
            )
        self.assertEqual(report_bytes_before, (self.out_dir / RUNS_DIRNAME / "v1" / "report.json").read_bytes())

    def test_no_new_rows_skips_and_history_tampering_or_rollback_rejected(self) -> None:
        cfg_path = _write_enabled_config(self.root)
        rows, as_of = _build_synthetic_rows(start_date=date(2026, 1, 5), num_days=24, symbols=self.symbols)
        m1 = _write_dataset(self.data_dir, version="v1", rows=rows, symbols=self.symbols, as_of_utc=as_of)
        run_scheduled_retraining(
            manifest_path=m1,
            config_path=cfg_path,
            output_dir=self.out_dir,
            runtime_enable_synthetic=True,
            runtime_synthetic_only=True,
        )
        ledger_v1 = json.loads((self.out_dir / LEDGER_FILENAME).read_text(encoding="utf-8"))

        # New version with zero added rows -> SKIPPED_NO_NEW_ROWS, incumbent unchanged.
        m2 = _write_dataset(
            self.data_dir,
            version="v2",
            rows=rows,
            symbols=self.symbols,
            as_of_utc=as_of + timedelta(hours=1),
        )
        res2 = run_scheduled_retraining(
            manifest_path=m2,
            config_path=cfg_path,
            output_dir=self.out_dir,
            runtime_enable_synthetic=True,
            runtime_synthetic_only=True,
        )
        self.assertEqual(res2["status"], "SKIPPED_NO_NEW_ROWS")
        ledger_v2 = json.loads((self.out_dir / LEDGER_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual(ledger_v2["active_incumbent"], ledger_v1["active_incumbent"])

        # Modify a single past row feature -> HistoryTamperingError.
        tampered = [dict(r) for r in rows]
        tampered[0]["f1"] = "99.12345678"
        m3 = _write_dataset(
            self.data_dir,
            version="v3",
            rows=tampered,
            symbols=self.symbols,
            as_of_utc=as_of + timedelta(hours=2),
        )
        with self.assertRaises(HistoryTamperingError):
            run_scheduled_retraining(
                manifest_path=m3,
                config_path=cfg_path,
                output_dir=self.out_dir,
                runtime_enable_synthetic=True,
                runtime_synthetic_only=True,
            )

        # Delete a past row (rollback) -> HistoryTamperingError.
        m4 = _write_dataset(
            self.data_dir,
            version="v4",
            rows=rows[:-1],
            symbols=self.symbols,
            as_of_utc=as_of + timedelta(hours=3),
        )
        with self.assertRaises(HistoryTamperingError):
            run_scheduled_retraining(
                manifest_path=m4,
                config_path=cfg_path,
                output_dir=self.out_dir,
                runtime_enable_synthetic=True,
                runtime_synthetic_only=True,
            )

        # Earlier as_of_utc rollback -> HistoryTamperingError.
        m5 = _write_dataset(
            self.data_dir,
            version="v5",
            rows=rows,
            symbols=self.symbols,
            as_of_utc=as_of,
        )
        with self.assertRaises(HistoryTamperingError):
            run_scheduled_retraining(
                manifest_path=m5,
                config_path=cfg_path,
                output_dir=self.out_dir,
                runtime_enable_synthetic=True,
                runtime_synthetic_only=True,
            )

    def test_degraded_candidate_rejected_no_improvement_incumbent_unchanged(self) -> None:
        cfg_good = _write_enabled_config(self.root)
        all_rows, as_of_v2 = _build_synthetic_rows(
            start_date=date(2026, 1, 5),
            num_days=40,
            symbols=self.symbols,
            seed=77,
        )
        v1_days = sorted({r["prediction_date"] for r in all_rows})[:24]
        v1_rows = [r for r in all_rows if r["prediction_date"] in set(v1_days)]
        m1 = _write_dataset(
            self.data_dir,
            version="v1",
            rows=v1_rows,
            symbols=self.symbols,
            as_of_utc=datetime(2026, 2, 10, 23, 59, 0, tzinfo=timezone.utc),
        )
        res1 = run_scheduled_retraining(
            manifest_path=m1,
            config_path=cfg_good,
            output_dir=self.out_dir,
            runtime_enable_synthetic=True,
            runtime_synthetic_only=True,
        )
        self.assertEqual(res1["decision"], "CANDIDATE_ACCEPTED_SYNTHETIC_ONLY")
        ledger_before = json.loads((self.out_dir / LEDGER_FILENAME).read_text(encoding="utf-8"))
        inc_path = self.out_dir / ledger_before["active_incumbent"]["relative_path"]
        inc_bytes_before = inc_path.read_bytes()

        # Run v2 with severely over-regularized linear candidate so it degrades vs frozen v1 poly incumbent.
        cfg_bad = _write_enabled_config(
            self.root / "bad_cfg",
            overrides={
                "candidate_model": {
                    "model_family": "legacy_logistic",
                    "poly_degree": 1,
                    "c_grid": [1e-5],
                    "max_iter": 500,
                }
            },
        )
        m2 = _write_dataset(
            self.data_dir,
            version="v2",
            rows=all_rows,
            symbols=self.symbols,
            as_of_utc=as_of_v2,
        )
        res2 = run_scheduled_retraining(
            manifest_path=m2,
            config_path=cfg_bad,
            output_dir=self.out_dir,
            runtime_enable_synthetic=True,
            runtime_synthetic_only=True,
        )
        self.assertEqual(res2["status"], "COMPLETED")
        self.assertEqual(res2["decision"], "NO_IMPROVEMENT")
        self.assertFalse(res2["promoted_to_official"])
        self.assertGreater(
            res2["candidate"]["eval_metrics"]["log_loss"],
            res2["incumbent"]["eval_metrics"]["log_loss"],
        )
        # Incumbent pointer and bytes must be completely unchanged.
        ledger_after = json.loads((self.out_dir / LEDGER_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual(ledger_after["active_incumbent"], ledger_before["active_incumbent"])
        self.assertEqual(inc_path.read_bytes(), inc_bytes_before)
        # Synthetic report for v2 is still saved and viewed_max_prediction_date advances.
        self.assertTrue((self.out_dir / RUNS_DIRNAME / "v2" / "report.json").is_file())
        self.assertGreater(
            ledger_after["viewed_max_prediction_date"],
            ledger_before["viewed_max_prediction_date"],
        )

    def test_refuses_reusing_viewed_period_as_independent(self) -> None:
        cfg_path = _write_enabled_config(self.root)
        all_rows, as_of_v2 = _build_synthetic_rows(
            start_date=date(2026, 1, 5), num_days=26, symbols=self.symbols, seed=55
        )
        all_days = sorted({r["prediction_date"] for r in all_rows})
        v1_rows = [r for r in all_rows if r["prediction_date"] in set(all_days[:24])]
        m1 = _write_dataset(
            self.data_dir,
            version="v1",
            rows=v1_rows,
            symbols=self.symbols,
            as_of_utc=datetime(2026, 2, 10, 23, 59, 0, tzinfo=timezone.utc),
        )
        run_scheduled_retraining(
            manifest_path=m1,
            config_path=cfg_path,
            output_dir=self.out_dir,
            runtime_enable_synthetic=True,
            runtime_synthetic_only=True,
        )
        # v2 adds only 2 unseen days (< min_eval_dates=3): must refuse to reuse viewed period.
        m2 = _write_dataset(
            self.data_dir,
            version="v2",
            rows=all_rows,
            symbols=self.symbols,
            as_of_utc=as_of_v2,
        )
        with self.assertRaises(InsufficientUnseenEvaluationError):
            run_scheduled_retraining(
                manifest_path=m2,
                config_path=cfg_path,
                output_dir=self.out_dir,
                runtime_enable_synthetic=True,
                runtime_synthetic_only=True,
            )

    def test_contract_rejections_real_data_missing_gates_bad_hash_and_duplicates(self) -> None:
        cfg_path = _write_enabled_config(self.root)
        rows, as_of = _build_synthetic_rows(start_date=date(2026, 1, 5), num_days=24, symbols=self.symbols)

        # 1. Real data explicitly rejected (synthetic=False).
        m_real = _write_dataset(
            self.root / "real",
            version="v1",
            rows=rows,
            symbols=self.symbols,
            as_of_utc=as_of,
            manifest_overrides={"synthetic": False, "data_source_type": "real"},
        )
        with self.assertRaises(ContractViolationError):
            run_scheduled_retraining(
                manifest_path=m_real,
                config_path=cfg_path,
                output_dir=self.out_dir,
                runtime_enable_synthetic=True,
                runtime_synthetic_only=True,
            )

        # 2. Missing gate or empty evidence -> rejected.
        m_gate = _write_dataset(
            self.root / "missing_gate",
            version="v1",
            rows=rows,
            symbols=self.symbols,
            as_of_utc=as_of,
            manifest_overrides={
                "gates": {
                    "rights": {"status": "verified", "evidence": "ok"},
                    "pit": {"status": "verified", "evidence": ""},
                    "corporate_actions": {"status": "verified", "evidence": "ok"},
                    "training_eligibility": {"status": "verified", "evidence": "ok"},
                }
            },
        )
        with self.assertRaises(ContractViolationError):
            run_scheduled_retraining(
                manifest_path=m_gate,
                config_path=cfg_path,
                output_dir=self.out_dir,
                runtime_enable_synthetic=True,
                runtime_synthetic_only=True,
            )

        # 3. Bad CSV SHA-256 -> rejected.
        m_hash = _write_dataset(
            self.root / "bad_hash",
            version="v1",
            rows=rows,
            symbols=self.symbols,
            as_of_utc=as_of,
            manifest_overrides={"csv_sha256": "0" * 64},
        )
        with self.assertRaises(ContractViolationError):
            run_scheduled_retraining(
                manifest_path=m_hash,
                config_path=cfg_path,
                output_dir=self.out_dir,
                runtime_enable_synthetic=True,
                runtime_synthetic_only=True,
            )

        # 4. Duplicate key -> rejected.
        dup_rows = list(rows) + [dict(rows[0])]
        m_dup = _write_dataset(
            self.root / "dup",
            version="v1",
            rows=dup_rows,
            symbols=self.symbols,
            as_of_utc=as_of,
        )
        with self.assertRaises(ContractViolationError):
            run_scheduled_retraining(
                manifest_path=m_dup,
                config_path=cfg_path,
                output_dir=self.out_dir,
                runtime_enable_synthetic=True,
                runtime_synthetic_only=True,
            )

        # 5. Non-finite feature -> rejected.
        nan_rows = [dict(r) for r in rows]
        nan_rows[3]["f2"] = "nan"
        m_nan = _write_dataset(
            self.root / "nan",
            version="v1",
            rows=nan_rows,
            symbols=self.symbols,
            as_of_utc=as_of,
        )
        with self.assertRaises(ContractViolationError):
            run_scheduled_retraining(
                manifest_path=m_nan,
                config_path=cfg_path,
                output_dir=self.out_dir,
                runtime_enable_synthetic=True,
                runtime_synthetic_only=True,
            )

    def test_future_leakage_rejected_and_label_availability_purged(self) -> None:
        cfg_path = _write_enabled_config(self.root)
        rows, as_of = _build_synthetic_rows(start_date=date(2026, 1, 5), num_days=25, symbols=self.symbols)

        # Future feature_available_utc > prediction_cutoff_utc -> fail closed.
        bad_feat = [dict(r) for r in rows]
        bad_feat[0]["feature_available_utc"] = bad_feat[0]["label_available_utc"]
        m_bad_feat = _write_dataset(
            self.root / "future_feat",
            version="v1",
            rows=bad_feat,
            symbols=self.symbols,
            as_of_utc=as_of,
        )
        with self.assertRaises(ContractViolationError):
            run_scheduled_retraining(
                manifest_path=m_bad_feat,
                config_path=cfg_path,
                output_dir=self.out_dir,
                runtime_enable_synthetic=True,
                runtime_synthetic_only=True,
            )

        # Label available at or before prediction cutoff -> fail closed.
        bad_lbl = [dict(r) for r in rows]
        bad_lbl[0]["label_available_utc"] = bad_lbl[0]["prediction_cutoff_utc"]
        m_bad_lbl = _write_dataset(
            self.root / "bad_lbl",
            version="v1",
            rows=bad_lbl,
            symbols=self.symbols,
            as_of_utc=as_of,
        )
        with self.assertRaises(ContractViolationError):
            run_scheduled_retraining(
                manifest_path=m_bad_lbl,
                config_path=cfg_path,
                output_dir=self.out_dir,
                runtime_enable_synthetic=True,
                runtime_synthetic_only=True,
            )

        # target_date <= prediction_date -> fail closed.
        bad_tgt = [dict(r) for r in rows]
        bad_tgt[0]["target_date"] = bad_tgt[0]["prediction_date"]
        m_bad_tgt = _write_dataset(
            self.root / "bad_tgt",
            version="v1",
            rows=bad_tgt,
            symbols=self.symbols,
            as_of_utc=as_of,
        )
        with self.assertRaises(ContractViolationError):
            run_scheduled_retraining(
                manifest_path=m_bad_tgt,
                config_path=cfg_path,
                output_dir=self.out_dir,
                runtime_enable_synthetic=True,
                runtime_synthetic_only=True,
            )

        # Valid CSV where late train day has delayed label_available_utc past dev cutoff:
        # must be purged by label-availability purge and excluded from train & scaler.
        delayed_rows = [dict(r) for r in rows]
        unique_days = sorted({r["prediction_date"] for r in delayed_rows})
        # With 25 dates and ratios 0.55/0.20/0.25, train dates are indices 0..11, gap1=12, dev=13..17.
        late_train_day = unique_days[11]
        dev_start_day = unique_days[13]
        delayed_ts = f"{dev_start_day}T06:00:00Z"
        for r in delayed_rows:
            if r["prediction_date"] == late_train_day:
                r["label_available_utc"] = delayed_ts
        m_delayed = _write_dataset(
            self.root / "delayed",
            version="v1",
            rows=delayed_rows,
            symbols=self.symbols,
            as_of_utc=as_of,
        )
        res = run_scheduled_retraining(
            manifest_path=m_delayed,
            config_path=cfg_path,
            output_dir=self.out_dir,
            runtime_enable_synthetic=True,
            runtime_synthetic_only=True,
        )
        self.assertEqual(res["status"], "COMPLETED")
        self.assertEqual(res["counts"]["train_purged_label_availability"], len(self.symbols))
        self.assertEqual(res["counts"]["scaler_n_samples_seen"], res["counts"]["train_rows"])
        self.assertLess(res["boundaries"]["train_date_range"][1], late_train_day)
        self.assertEqual(len(res["boundaries"]["horizon_purged_dates_train_dev"]), 1)
        self.assertEqual(len(res["boundaries"]["horizon_purged_dates_dev_eval"]), 1)

    def test_single_class_rejected_fail_closed(self) -> None:
        cfg_path = _write_enabled_config(self.root)
        rows, as_of = _build_synthetic_rows(
            start_date=date(2026, 1, 5),
            num_days=24,
            symbols=self.symbols,
            force_label="FLAT",
        )
        m1 = _write_dataset(self.data_dir, version="v1", rows=rows, symbols=self.symbols, as_of_utc=as_of)
        with self.assertRaises(SingleClassDataError):
            run_scheduled_retraining(
                manifest_path=m1,
                config_path=cfg_path,
                output_dir=self.out_dir,
                runtime_enable_synthetic=True,
                runtime_synthetic_only=True,
            )

    def test_concurrent_flock_and_unsafe_existing_dir_rejected(self) -> None:
        cfg_path = _write_enabled_config(self.root)
        rows, as_of = _build_synthetic_rows(start_date=date(2026, 1, 5), num_days=24, symbols=self.symbols)
        m1 = _write_dataset(self.data_dir, version="v1", rows=rows, symbols=self.symbols, as_of_utc=as_of)

        # Arbitrary non-empty existing directory without sentinel must be refused untouched.
        foreign_dir = self.root / "existing_user_dir"
        foreign_dir.mkdir()
        keep_file = foreign_dir / "important.txt"
        keep_file.write_text("do-not-touch", encoding="utf-8")
        with self.assertRaises(UnsafeOutputDirectoryError):
            run_scheduled_retraining(
                manifest_path=m1,
                config_path=cfg_path,
                output_dir=foreign_dir,
                runtime_enable_synthetic=True,
                runtime_synthetic_only=True,
            )
        self.assertEqual(keep_file.read_text(encoding="utf-8"), "do-not-touch")
        self.assertFalse((foreign_dir / LOCK_FILENAME).exists())

        # Run v1 to initialize isolated output directory, then hold flock and verify rejection.
        run_scheduled_retraining(
            manifest_path=m1,
            config_path=cfg_path,
            output_dir=self.out_dir,
            runtime_enable_synthetic=True,
            runtime_synthetic_only=True,
        )
        lock_fd = os.open(str(self.out_dir / LOCK_FILENAME), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(ConcurrentRunLockError):
                run_scheduled_retraining(
                    manifest_path=m1,
                    config_path=cfg_path,
                    output_dir=self.out_dir,
                    runtime_enable_synthetic=True,
                    runtime_synthetic_only=True,
                )
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)

    def test_mid_run_failure_recovery_and_retry_policy(self) -> None:
        cfg_path = _write_enabled_config(self.root)
        rows, as_of = _build_synthetic_rows(start_date=date(2026, 1, 5), num_days=24, symbols=self.symbols)
        m1 = _write_dataset(self.data_dir, version="v1", rows=rows, symbols=self.symbols, as_of_utc=as_of)

        # Failure before atomic publish leaves runs/ and ledger untouched; next run cleans .staging and succeeds.
        with self.assertRaises(RuntimeError):
            run_scheduled_retraining(
                manifest_path=m1,
                config_path=cfg_path,
                output_dir=self.out_dir,
                runtime_enable_synthetic=True,
                runtime_synthetic_only=True,
                fail_point="before_publish",
            )
        self.assertFalse((self.out_dir / RUNS_DIRNAME / "v1").exists())
        self.assertFalse((self.out_dir / LEDGER_FILENAME).exists())
        self.assertTrue(any((self.out_dir / STAGING_DIRNAME).iterdir()))

        # Transient I/O error retried up to bounded limit and succeeds on attempt 3.
        transient_calls = {"count": 0}
        def flaky_reader(path: Path) -> bytes:
            if path.name.endswith(".csv") and transient_calls["count"] < 2:
                transient_calls["count"] += 1
                raise OSError(errno.EAGAIN, "temporary read failure")
            return path.read_bytes()

        res = run_scheduled_retraining(
            manifest_path=m1,
            config_path=cfg_path,
            output_dir=self.out_dir,
            runtime_enable_synthetic=True,
            runtime_synthetic_only=True,
            read_bytes_fn=flaky_reader,
        )
        self.assertEqual(res["status"], "COMPLETED")
        self.assertEqual(res["io_retry_count"], 2)
        self.assertEqual(list((self.out_dir / STAGING_DIRNAME).iterdir()), [])

        # Exhausted transient I/O raises TransientIOError after max_retries (2 retries = 3 attempts).
        exhaust_calls = {"count": 0}
        def always_transient(path: Path) -> bytes:
            exhaust_calls["count"] += 1
            raise OSError(errno.EAGAIN, "persistent transient io")

        with self.assertRaises(TransientIOError):
            run_scheduled_retraining(
                manifest_path=m1,
                config_path=cfg_path,
                output_dir=self.root / "out_exhaust",
                runtime_enable_synthetic=True,
                runtime_synthetic_only=True,
                read_bytes_fn=always_transient,
            )
        self.assertEqual(exhaust_calls["count"], 3)

        # Permanent error (bad hash) is NEVER retried (manifest + csv read once each).
        bad_hash_m = _write_dataset(
            self.root / "perm_err",
            version="v1",
            rows=rows,
            symbols=self.symbols,
            as_of_utc=as_of,
            manifest_overrides={"csv_sha256": "f" * 64},
        )
        perm_reads = {"count": 0}
        def counting_reader(path: Path) -> bytes:
            perm_reads["count"] += 1
            return path.read_bytes()

        with self.assertRaises(ContractViolationError):
            run_scheduled_retraining(
                manifest_path=bad_hash_m,
                config_path=cfg_path,
                output_dir=self.root / "out_perm",
                runtime_enable_synthetic=True,
                runtime_synthetic_only=True,
                read_bytes_fn=counting_reader,
            )
        self.assertEqual(perm_reads["count"], 2)

    def test_restart_recovery_reconciles_committed_artifact_and_detects_tamper(self) -> None:
        cfg_path = _write_enabled_config(self.root)
        rows, as_of = _build_synthetic_rows(start_date=date(2026, 1, 5), num_days=24, symbols=self.symbols)
        m1 = _write_dataset(self.data_dir, version="v1", rows=rows, symbols=self.symbols, as_of_utc=as_of)

        # Simulate crash AFTER atomic publish of runs/v1 and BEFORE ledger.json update.
        with self.assertRaises(RuntimeError):
            run_scheduled_retraining(
                manifest_path=m1,
                config_path=cfg_path,
                output_dir=self.out_dir,
                runtime_enable_synthetic=True,
                runtime_synthetic_only=True,
                fail_point="after_publish_before_ledger",
            )
        self.assertTrue((self.out_dir / RUNS_DIRNAME / "v1" / COMMITTED_FILENAME).is_file())
        self.assertFalse((self.out_dir / LEDGER_FILENAME).exists())

        # Restart recovery reconciles committed runs/v1 into ledger.json.
        rec = recover_output_directory(self.out_dir)
        self.assertEqual(rec["status"], "RECOVERED")
        self.assertEqual(rec["recovered_versions"], ["v1"])
        self.assertEqual(rec["committed_versions"], ["v1"])
        self.assertIsNotNone(rec["active_incumbent"])
        self.assertTrue((self.out_dir / LEDGER_FILENAME).is_file())

        # Re-running v1 after recovery is an idempotent NO-OP.
        res_after = run_scheduled_retraining(
            manifest_path=m1,
            config_path=cfg_path,
            output_dir=self.out_dir,
            runtime_enable_synthetic=True,
            runtime_synthetic_only=True,
        )
        self.assertEqual(res_after["status"], "NOOP_ALREADY_SUCCEEDED")

        # Post-commit artifact tampering must fail closed on recovery.
        report_path = self.out_dir / RUNS_DIRNAME / "v1" / "report.json"
        report_path.write_text("{\"tampered\": true}", encoding="utf-8")
        with self.assertRaises(IntegrityError):
            recover_output_directory(self.out_dir)

    def test_disabled_by_default_template_systemd_and_runtime_guards(self) -> None:
        template = json.loads(TEMPLATE_CONFIG_PATH.read_text(encoding="utf-8"))
        self.assertIs(template["enabled"], False)
        self.assertIs(template["synthetic_only"], True)
        self.assertIs(template["allow_official_promotion"], False)

        rows, as_of = _build_synthetic_rows(start_date=date(2026, 1, 5), num_days=24, symbols=self.symbols)
        m1 = _write_dataset(self.data_dir, version="v1", rows=rows, symbols=self.symbols, as_of_utc=as_of)

        # Template config has enabled=false -> must fail closed even with runtime flags.
        with self.assertRaises(RetrainingDisabledError):
            run_scheduled_retraining(
                manifest_path=m1,
                config_path=TEMPLATE_CONFIG_PATH,
                output_dir=self.out_dir,
                runtime_enable_synthetic=True,
                runtime_synthetic_only=True,
            )

        # Enabled config without explicit runtime flags -> must fail closed.
        cfg_enabled = _write_enabled_config(self.root)
        with self.assertRaises(RetrainingDisabledError):
            run_scheduled_retraining(
                manifest_path=m1,
                config_path=cfg_enabled,
                output_dir=self.out_dir,
                runtime_enable_synthetic=False,
                runtime_synthetic_only=True,
            )
        with self.assertRaises(RetrainingDisabledError):
            run_scheduled_retraining(
                manifest_path=m1,
                config_path=cfg_enabled,
                output_dir=self.out_dir,
                runtime_enable_synthetic=True,
                runtime_synthetic_only=False,
            )

        # Verify systemd templates are guarded and disabled by default.
        service_text = SERVICE_PATH.read_text(encoding="utf-8")
        timer_text = TIMER_PATH.read_text(encoding="utf-8")
        self.assertIn("ConditionPathExists=", service_text)
        self.assertIn("--enable-synthetic-retraining", service_text)
        self.assertIn("--synthetic-only", service_text)
        self.assertIn("Restart=no", service_text)
        self.assertIn("ConditionPathExists=", timer_text)
        self.assertIn("Persistent=false", timer_text)


if __name__ == "__main__":
    unittest.main()
