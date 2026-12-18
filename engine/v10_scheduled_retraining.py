"""Isolated synthetic-only scheduled retraining pipeline for v10 daily 3-class labels.

This module is strictly isolated from engine/parallel_training.py (which uses a
different label specification) and from all official/production training or
promotion gates. Real/production data is explicitly rejected (fail-closed).
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import csv
from dataclasses import dataclass
from datetime import date, datetime, timezone
import errno
import fcntl
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import shutil
import sys
import time
from typing import Any, Callable
import uuid

import numpy as np
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import (
    accuracy_score,
    balanced_accuracy_score,
    confusion_matrix,
    log_loss,
)
from sklearn.preprocessing import PolynomialFeatures, StandardScaler

FIXED_CLASSES: tuple[str, str, str] = ("DOWN", "FLAT", "UP")
FIXED_CLASS_SET: frozenset[str] = frozenset(FIXED_CLASSES)
LABEL_UP_THRESHOLD: float = 1.002
LABEL_DOWN_THRESHOLD: float = 0.998
REQUIRED_LABEL_FORMULA: str = "next_business_day_close / next_business_day_open"
REQUIRED_HORIZON: int = 1
REQUIRED_GATES: tuple[str, ...] = (
    "rights",
    "pit",
    "corporate_actions",
    "training_eligibility",
)
RESERVED_COLUMNS: frozenset[str] = frozenset(
    {
        "symbol",
        "prediction_date",
        "target_date",
        "feature_available_utc",
        "prediction_cutoff_utc",
        "label_available_utc",
        "label",
        "next_business_day_open",
        "next_business_day_close",
    }
)
SENTINEL_FILENAME: str = ".v10_synthetic_retraining_root.json"
SENTINEL_MARKER: str = "v10_synthetic_retraining_isolated_output"
LEDGER_FILENAME: str = "ledger.json"
LOCK_FILENAME: str = ".retraining.lock"
COMMITTED_FILENAME: str = "COMMITTED.json"
STAGING_DIRNAME: str = ".staging"
RUNS_DIRNAME: str = "runs"
SAFE_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
GIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
RETRYABLE_ERRNOS: frozenset[int] = frozenset(
    err
    for err in (
        errno.EAGAIN,
        errno.EBUSY,
        errno.EINTR,
        errno.EIO,
        errno.ETIMEDOUT,
        getattr(errno, "ESTALE", None),
    )
    if err is not None
)


class RetrainingError(Exception):
    """Base error for v10 synthetic scheduled retraining."""


class PermanentRetrainingError(RetrainingError):
    """Non-retryable permanent error (fail closed, never retried)."""


class RetrainingDisabledError(PermanentRetrainingError):
    """Raised when retraining is disabled by config or missing runtime enablement."""


class ContractViolationError(PermanentRetrainingError):
    """Raised when manifest, CSV, config, or split contracts are violated."""


class SingleClassDataError(ContractViolationError):
    """Raised when a required split contains fewer than 2 classes."""


class InsufficientUnseenEvaluationError(ContractViolationError):
    """Raised when unseen post-viewed evaluation dates are insufficient."""


class VersionCollisionError(PermanentRetrainingError):
    """Raised when an existing version is re-submitted with a different hash."""


class HistoryTamperingError(PermanentRetrainingError):
    """Raised when historical rows were modified, deleted, or rolled back."""


class UnsafeOutputDirectoryError(PermanentRetrainingError):
    """Raised when output_dir is non-empty without the isolated sentinel marker."""


class ConcurrentRunLockError(PermanentRetrainingError):
    """Raised when another process holds the exclusive output directory lock."""


class IntegrityError(PermanentRetrainingError):
    """Raised when committed artifacts, models, or ledger fail integrity checks."""


class TransientIOError(RetrainingError):
    """Retryable transient I/O error subject to bounded retries."""


@dataclass(frozen=True)
class DatasetRow:
    symbol: str
    prediction_date: date
    target_date: date
    feature_available_utc: datetime
    prediction_cutoff_utc: datetime
    label_available_utc: datetime
    features: tuple[float, ...]
    label: str
    row_key: str
    row_hash: str


@dataclass(frozen=True)
class ValidatedDataset:
    version: str
    as_of_utc: datetime
    as_of_utc_str: str
    schema_version: str
    feature_columns: tuple[str, ...]
    label_column: str
    label_definition: dict[str, Any]
    symbols: tuple[str, ...]
    date_range: dict[str, str]
    gates: dict[str, Any]
    csv_path: Path
    csv_sha256: str
    manifest_sha256: str
    dataset_fingerprint: str
    manifest_raw: dict[str, Any]
    rows: tuple[DatasetRow, ...]


@dataclass(frozen=True)
class SplitResult:
    train_rows: tuple[DatasetRow, ...]
    dev_rows: tuple[DatasetRow, ...]
    eval_rows: tuple[DatasetRow, ...]
    train_dates: tuple[date, ...]
    dev_dates: tuple[date, ...]
    eval_dates: tuple[date, ...]
    horizon_purged_dates_train_dev: tuple[date, ...]
    horizon_purged_dates_dev_eval: tuple[date, ...]
    train_purged_target_overlap: int
    train_purged_label_availability: int
    dev_purged_target_overlap: int
    dev_purged_label_availability: int
    previously_viewed_max_date: date | None
    previously_viewed_dates_count: int
    unseen_dates_count: int
    evaluation_independence_status: str


def compute_fixed_label(next_open: float, next_close: float) -> str:
    if not (math.isfinite(next_open) and math.isfinite(next_close)):
        raise ContractViolationError("next_open and next_close must be finite.")
    if next_open <= 0.0 or next_close <= 0.0:
        raise ContractViolationError("next_open and next_close must be strictly positive.")
    ratio = next_close / next_open
    if ratio >= LABEL_UP_THRESHOLD:
        return "UP"
    if ratio <= LABEL_DOWN_THRESHOLD:
        return "DOWN"
    return "FLAT"


def _canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_utc_timestamp(value: Any, field_name: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ContractViolationError(f"{field_name} must be a non-empty ISO-8601 UTC string.")
    raw = value.strip()
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ContractViolationError(f"{field_name} is not a valid ISO-8601 timestamp: {raw}") from exc
    if dt.tzinfo is None:
        raise ContractViolationError(f"{field_name} must include timezone information (UTC).")
    return dt.astimezone(timezone.utc)


def _parse_iso_date(value: Any, field_name: str) -> date:
    if not isinstance(value, str) or len(value.strip()) != 10:
        raise ContractViolationError(f"{field_name} must be a YYYY-MM-DD date string.")
    try:
        return date.fromisoformat(value.strip())
    except ValueError as exc:
        raise ContractViolationError(f"{field_name} is not a valid ISO date: {value}") from exc


def _fsync_dir(path: Path) -> None:
    flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    fd = os.open(str(path), flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_file_fsync(path: Path, data: bytes) -> None:
    with path.open("wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    tmp_name = f".{path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    tmp_path = path.parent / tmp_name
    try:
        _write_file_fsync(tmp_path, data)
        os.replace(tmp_path, path)
        _fsync_dir(path.parent)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def _retry_transient_io(
    fn: Callable[[], Any],
    *,
    max_retries: int,
    backoff_seconds: float,
    retry_counter: list[int],
) -> Any:
    attempt = 0
    while True:
        try:
            return fn()
        except PermanentRetrainingError:
            raise
        except TransientIOError:
            if attempt >= max_retries:
                raise
            attempt += 1
            retry_counter[0] += 1
            if backoff_seconds > 0.0:
                time.sleep(backoff_seconds * attempt)
        except OSError as exc:
            if exc.errno not in RETRYABLE_ERRNOS:
                raise
            if attempt >= max_retries:
                raise TransientIOError(f"Transient I/O failed after {attempt} retries: {exc}") from exc
            attempt += 1
            retry_counter[0] += 1
            if backoff_seconds > 0.0:
                time.sleep(backoff_seconds * attempt)


def _resolve_git_commit(start_path: Path) -> str:
    try:
        cur = start_path.resolve()
        if cur.is_file():
            cur = cur.parent
        for parent in (cur, *cur.parents):
            git_entry = parent / ".git"
            if not git_entry.exists():
                continue
            if git_entry.is_file():
                text = git_entry.read_text(encoding="utf-8").strip()
                if not text.startswith("gitdir:"):
                    continue
                git_dir = (parent / text.split(":", 1)[1].strip()).resolve()
            else:
                git_dir = git_entry
            head_path = git_dir / "HEAD"
            if not head_path.is_file():
                return "unknown"
            head = head_path.read_text(encoding="utf-8").strip()
            if head.startswith("ref:"):
                ref_name = head.split(":", 1)[1].strip()
                ref_file = git_dir / ref_name
                if ref_file.is_file():
                    return ref_file.read_text(encoding="utf-8").strip()
                packed = git_dir / "packed-refs"
                if packed.is_file():
                    for line in packed.read_text(encoding="utf-8").splitlines():
                        if not line or line.startswith("#") or line.startswith("^"):
                            continue
                        parts = line.split(" ", 1)
                        if len(parts) == 2 and parts[1].strip() == ref_name:
                            return parts[0].strip()
                return "unknown"
            if GIT_SHA_RE.fullmatch(head):
                return head
            return "unknown"
    except OSError:
        return "unknown"
    return "unknown"


def validate_and_load_config(
    config_path: Path,
    *,
    runtime_enable_synthetic: bool,
    runtime_synthetic_only: bool,
) -> tuple[dict[str, Any], str]:
    if not runtime_synthetic_only:
        raise RetrainingDisabledError("Runtime flag --synthetic-only is required.")
    if not runtime_enable_synthetic:
        raise RetrainingDisabledError("Runtime flag --enable-synthetic-retraining is required.")
    if not config_path.is_file():
        raise ContractViolationError(f"Config file not found: {config_path}")
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ContractViolationError(f"Invalid config JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise ContractViolationError("Config root must be a JSON object.")

    if type(raw.get("synthetic_only")) is not bool or raw["synthetic_only"] is not True:
        raise RetrainingDisabledError("Config must explicitly set synthetic_only=true.")
    if "allow_official_promotion" in raw and raw["allow_official_promotion"] is not False:
        raise ContractViolationError("Official promotion is strictly forbidden (allow_official_promotion must be false).")
    if type(raw.get("enabled")) is not bool or raw["enabled"] is not True:
        raise RetrainingDisabledError("Retraining is disabled by config (enabled != true).")

    seed = raw.get("random_seed")
    if type(seed) is not int or seed < 0:
        raise ContractViolationError("random_seed must be a non-negative integer.")

    eps = raw.get("probability_clip_eps")
    if not isinstance(eps, (int, float)) or isinstance(eps, bool) or not (0.0 < float(eps) < 0.1):
        raise ContractViolationError("probability_clip_eps must be in (0, 0.1).")

    split = raw.get("split")
    if not isinstance(split, dict):
        raise ContractViolationError("split section is required.")
    if type(split.get("horizon_days")) is not int or split["horizon_days"] != REQUIRED_HORIZON:
        raise ContractViolationError("split.horizon_days must be integer 1.")
    for ratio_key in ("train_ratio", "dev_ratio", "eval_ratio"):
        val = split.get(ratio_key)
        if not isinstance(val, (int, float)) or isinstance(val, bool) or not (0.0 < float(val) < 1.0):
            raise ContractViolationError(f"split.{ratio_key} must be in (0, 1).")
    ratio_sum = float(split["train_ratio"]) + float(split["dev_ratio"]) + float(split["eval_ratio"])
    if abs(ratio_sum - 1.0) > 1e-6:
        raise ContractViolationError("split ratios must sum to 1.0.")
    for min_key in (
        "min_train_dates",
        "min_dev_dates",
        "min_eval_dates",
        "min_train_rows",
        "min_dev_rows",
        "min_eval_rows",
    ):
        val = split.get(min_key)
        if type(val) is not int or val < 1:
            raise ContractViolationError(f"split.{min_key} must be a positive integer.")

    cand = raw.get("candidate_model")
    if not isinstance(cand, dict):
        raise ContractViolationError("candidate_model section is required.")
    if cand.get("model_family") not in ("poly_logistic", "legacy_logistic"):
        raise ContractViolationError("candidate_model.model_family must be poly_logistic or legacy_logistic.")
    poly_degree = cand.get("poly_degree", 2 if cand["model_family"] == "poly_logistic" else 1)
    if type(poly_degree) is not int or poly_degree not in (1, 2):
        raise ContractViolationError("candidate_model.poly_degree must be 1 or 2.")
    c_grid = cand.get("c_grid")
    if not isinstance(c_grid, list) or not c_grid:
        raise ContractViolationError("candidate_model.c_grid must be a non-empty list.")
    for c_item in c_grid:
        if not isinstance(c_item, (int, float)) or isinstance(c_item, bool) or float(c_item) <= 0.0:
            raise ContractViolationError("candidate_model.c_grid values must be positive numbers.")
    if type(cand.get("max_iter")) is not int or cand["max_iter"] < 10:
        raise ContractViolationError("candidate_model.max_iter must be an integer >= 10.")

    inc = raw.get("initial_incumbent_model")
    if not isinstance(inc, dict) or inc.get("model_family") != "legacy_logistic":
        raise ContractViolationError("initial_incumbent_model must specify model_family=legacy_logistic.")
    if not isinstance(inc.get("c"), (int, float)) or isinstance(inc.get("c"), bool) or float(inc["c"]) <= 0.0:
        raise ContractViolationError("initial_incumbent_model.c must be a positive number.")
    if type(inc.get("max_iter")) is not int or inc["max_iter"] < 10:
        raise ContractViolationError("initial_incumbent_model.max_iter must be an integer >= 10.")

    crit = raw.get("acceptance_criteria")
    if not isinstance(crit, dict) or crit.get("primary_metric") != "log_loss":
        raise ContractViolationError("acceptance_criteria.primary_metric must be log_loss.")
    for k in ("min_log_loss_improvement", "max_balanced_accuracy_drop", "max_accuracy_drop"):
        v = crit.get(k)
        if not isinstance(v, (int, float)) or isinstance(v, bool) or float(v) < 0.0:
            raise ContractViolationError(f"acceptance_criteria.{k} must be a non-negative number.")
    if type(crit.get("require_beat_baseline_log_loss")) is not bool:
        raise ContractViolationError("acceptance_criteria.require_beat_baseline_log_loss must be boolean.")

    io_retry = raw.get("io_retry", {"max_retries": 3, "backoff_seconds": 0.05})
    if not isinstance(io_retry, dict):
        raise ContractViolationError("io_retry must be an object.")
    max_retries = io_retry.get("max_retries")
    backoff = io_retry.get("backoff_seconds")
    if type(max_retries) is not int or not (0 <= max_retries <= 10):
        raise ContractViolationError("io_retry.max_retries must be integer in [0, 10].")
    if not isinstance(backoff, (int, float)) or isinstance(backoff, bool) or not (0.0 <= float(backoff) <= 5.0):
        raise ContractViolationError("io_retry.backoff_seconds must be in [0.0, 5.0].")

    config_hash = _sha256_bytes(_canonical_json_bytes(raw))
    return raw, config_hash


def load_and_validate_dataset(
    manifest_path: Path,
    *,
    max_retries: int,
    backoff_seconds: float,
    retry_counter: list[int],
    read_bytes_fn: Callable[[Path], bytes] | None = None,
) -> ValidatedDataset:
    reader = read_bytes_fn or (lambda p: p.read_bytes())
    if not manifest_path.is_file():
        raise ContractViolationError(f"Manifest file not found: {manifest_path}")
    manifest_bytes: bytes = _retry_transient_io(
        lambda: reader(manifest_path),
        max_retries=max_retries,
        backoff_seconds=backoff_seconds,
        retry_counter=retry_counter,
    )
    manifest_sha256 = _sha256_bytes(manifest_bytes)
    try:
        manifest = json.loads(manifest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ContractViolationError(f"Invalid manifest JSON: {exc}") from exc
    if not isinstance(manifest, dict):
        raise ContractViolationError("Manifest root must be a JSON object.")

    # Explicitly reject real/production data (synthetic-only isolation).
    if type(manifest.get("synthetic")) is not bool or manifest["synthetic"] is not True:
        raise ContractViolationError(
            "Real/non-synthetic data is explicitly rejected; manifest.synthetic must be boolean true."
        )
    if manifest.get("real_data") is True:
        raise ContractViolationError("Real data flag is explicitly rejected in synthetic-only pipeline.")
    source_type = manifest.get("data_source_type")
    if source_type is not None and source_type != "synthetic":
        raise ContractViolationError(
            f"Non-synthetic data_source_type rejected: {source_type!r}."
        )

    version = manifest.get("version")
    if not isinstance(version, str) or not SAFE_VERSION_RE.fullmatch(version):
        raise ContractViolationError("manifest.version must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$.")

    as_of_utc = _parse_utc_timestamp(manifest.get("as_of_utc"), "manifest.as_of_utc")
    as_of_utc_str = as_of_utc.isoformat().replace("+00:00", "Z")

    schema_version = manifest.get("schema_version")
    if not isinstance(schema_version, str) or not schema_version.strip():
        raise ContractViolationError("manifest.schema_version must be a non-empty string.")

    feature_columns = manifest.get("feature_columns")
    if (
        not isinstance(feature_columns, list)
        or not feature_columns
        or not all(isinstance(c, str) and c.strip() for c in feature_columns)
    ):
        raise ContractViolationError("manifest.feature_columns must be a non-empty list of strings.")
    if len(set(feature_columns)) != len(feature_columns):
        raise ContractViolationError("manifest.feature_columns contains duplicates.")
    if any(c in RESERVED_COLUMNS for c in feature_columns):
        raise ContractViolationError("manifest.feature_columns must not overlap reserved columns.")

    label_column = manifest.get("label_column", "label")
    if not isinstance(label_column, str) or not label_column.strip() or label_column in feature_columns:
        raise ContractViolationError("manifest.label_column is invalid.")

    label_def = manifest.get("label_definition")
    if not isinstance(label_def, dict):
        raise ContractViolationError("manifest.label_definition must be an object.")
    if type(label_def.get("horizon")) is not int or label_def["horizon"] != REQUIRED_HORIZON:
        raise ContractViolationError("manifest.label_definition.horizon must be integer 1.")
    if label_def.get("formula") != REQUIRED_LABEL_FORMULA:
        raise ContractViolationError(
            f"manifest.label_definition.formula must equal {REQUIRED_LABEL_FORMULA!r}."
        )
    up_thr = label_def.get("up_threshold")
    down_thr = label_def.get("down_threshold")
    if (
        not isinstance(up_thr, (int, float))
        or isinstance(up_thr, bool)
        or abs(float(up_thr) - LABEL_UP_THRESHOLD) > 1e-12
    ):
        raise ContractViolationError("manifest.label_definition.up_threshold must be 1.002.")
    if (
        not isinstance(down_thr, (int, float))
        or isinstance(down_thr, bool)
        or abs(float(down_thr) - LABEL_DOWN_THRESHOLD) > 1e-12
    ):
        raise ContractViolationError("manifest.label_definition.down_threshold must be 0.998.")
    if label_def.get("classes") != list(FIXED_CLASSES):
        raise ContractViolationError(f"manifest.label_definition.classes must be {list(FIXED_CLASSES)}.")

    symbols = manifest.get("symbols")
    if (
        not isinstance(symbols, list)
        or not symbols
        or not all(isinstance(s, str) and s.strip() for s in symbols)
    ):
        raise ContractViolationError("manifest.symbols must be a non-empty list of strings.")
    if len(set(symbols)) != len(symbols):
        raise ContractViolationError("manifest.symbols contains duplicates.")
    symbol_set = set(symbols)

    date_range = manifest.get("date_range")
    if not isinstance(date_range, dict):
        raise ContractViolationError("manifest.date_range must be an object.")
    range_start = _parse_iso_date(date_range.get("start_date"), "manifest.date_range.start_date")
    range_end = _parse_iso_date(date_range.get("end_date"), "manifest.date_range.end_date")
    if range_start > range_end:
        raise ContractViolationError("manifest.date_range.start_date must be <= end_date.")

    gates = manifest.get("gates")
    if not isinstance(gates, dict):
        raise ContractViolationError("manifest.gates must be an object.")
    for gate_name in REQUIRED_GATES:
        gate = gates.get(gate_name)
        if not isinstance(gate, dict):
            raise ContractViolationError(f"Required gate missing: {gate_name}")
        if gate.get("status") != "verified":
            raise ContractViolationError(f"Gate {gate_name} must have status='verified'.")
        evidence = gate.get("evidence")
        has_evidence = (
            (isinstance(evidence, str) and bool(evidence.strip()))
            or (isinstance(evidence, dict) and bool(evidence))
            or (isinstance(evidence, list) and bool(evidence))
        )
        if not has_evidence:
            raise ContractViolationError(f"Gate {gate_name} requires non-empty evidence.")
        if "checked_at_utc" in gate:
            checked_dt = _parse_utc_timestamp(gate["checked_at_utc"], f"gates.{gate_name}.checked_at_utc")
            if checked_dt > as_of_utc:
                raise ContractViolationError(f"gates.{gate_name}.checked_at_utc exceeds as_of_utc.")

    expected_sha256 = manifest.get("csv_sha256")
    if not isinstance(expected_sha256, str) or not HEX64_RE.fullmatch(expected_sha256):
        raise ContractViolationError("manifest.csv_sha256 must be a 64-character lowercase hex SHA-256.")

    csv_path_raw = manifest.get("csv_path")
    if not isinstance(csv_path_raw, str) or not csv_path_raw.strip():
        raise ContractViolationError("manifest.csv_path must be a non-empty string.")
    manifest_dir = manifest_path.resolve().parent
    candidate_csv_path = Path(csv_path_raw)
    if not candidate_csv_path.is_absolute():
        csv_path = (manifest_dir / candidate_csv_path).resolve()
        try:
            csv_path.relative_to(manifest_dir)
        except ValueError as exc:
            raise ContractViolationError("Relative manifest.csv_path escapes manifest directory.") from exc
    else:
        csv_path = candidate_csv_path.resolve()
    if not csv_path.is_file():
        raise ContractViolationError(f"CSV file not found: {csv_path}")

    csv_bytes: bytes = _retry_transient_io(
        lambda: reader(csv_path),
        max_retries=max_retries,
        backoff_seconds=backoff_seconds,
        retry_counter=retry_counter,
    )
    actual_sha256 = _sha256_bytes(csv_bytes)
    if not hmac.compare_digest(actual_sha256, expected_sha256):
        raise ContractViolationError(
            f"CSV SHA-256 mismatch: expected {expected_sha256}, actual {actual_sha256}."
        )

    try:
        csv_text = csv_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ContractViolationError(f"CSV is not valid UTF-8: {exc}") from exc

    rows_reader = csv.DictReader(csv_text.splitlines())
    if rows_reader.fieldnames is None:
        raise ContractViolationError("CSV file is empty or missing header.")
    required_header = {
        "symbol",
        "prediction_date",
        "target_date",
        "feature_available_utc",
        "prediction_cutoff_utc",
        "label_available_utc",
        label_column,
        *feature_columns,
    }
    missing_cols = sorted(required_header - set(rows_reader.fieldnames))
    if missing_cols:
        raise ContractViolationError(f"CSV missing required columns: {missing_cols}")
    has_price_audit = (
        "next_business_day_open" in rows_reader.fieldnames
        and "next_business_day_close" in rows_reader.fieldnames
    )

    seen_keys: set[str] = set()
    parsed_rows: list[DatasetRow] = []
    for idx, raw_row in enumerate(rows_reader, start=2):
        if None in raw_row or any(v is None for v in raw_row.values()):
            raise ContractViolationError(f"Malformed CSV row at line {idx}.")
        sym = raw_row["symbol"].strip()
        if sym not in symbol_set:
            raise ContractViolationError(f"Row line {idx} symbol {sym!r} not in manifest.symbols.")
        pred_date = _parse_iso_date(raw_row["prediction_date"], f"line {idx} prediction_date")
        tgt_date = _parse_iso_date(raw_row["target_date"], f"line {idx} target_date")
        if tgt_date <= pred_date:
            raise ContractViolationError(
                f"Row line {idx} target_date ({tgt_date}) must be strictly after prediction_date ({pred_date})."
            )
        if not (range_start <= pred_date <= range_end):
            raise ContractViolationError(
                f"Row line {idx} prediction_date ({pred_date}) outside manifest date_range."
            )
        feat_avail = _parse_utc_timestamp(raw_row["feature_available_utc"], f"line {idx} feature_available_utc")
        pred_cutoff = _parse_utc_timestamp(raw_row["prediction_cutoff_utc"], f"line {idx} prediction_cutoff_utc")
        label_avail = _parse_utc_timestamp(raw_row["label_available_utc"], f"line {idx} label_available_utc")
        if not (feat_avail <= pred_cutoff < label_avail <= as_of_utc):
            raise ContractViolationError(
                f"Row line {idx} violates availability contract "
                f"(feature_available <= prediction_cutoff < label_available <= as_of)."
            )

        row_key = f"{sym}|{pred_date.isoformat()}"
        if row_key in seen_keys:
            raise ContractViolationError(f"Duplicate key detected: {row_key}")
        seen_keys.add(row_key)

        feat_vals: list[float] = []
        for col in feature_columns:
            raw_val = raw_row[col].strip()
            if not raw_val:
                raise ContractViolationError(f"Row line {idx} missing feature {col}.")
            try:
                fval = float(raw_val)
            except ValueError as exc:
                raise ContractViolationError(f"Row line {idx} non-numeric feature {col}: {raw_val!r}") from exc
            if not math.isfinite(fval):
                raise ContractViolationError(f"Row line {idx} non-finite feature {col}: {raw_val!r}")
            feat_vals.append(fval)

        label = raw_row[label_column].strip()
        if label not in FIXED_CLASS_SET:
            raise ContractViolationError(f"Row line {idx} invalid label {label!r}; expected one of {FIXED_CLASSES}.")

        if has_price_audit:
            try:
                n_open = float(raw_row["next_business_day_open"].strip())
                n_close = float(raw_row["next_business_day_close"].strip())
            except ValueError as exc:
                raise ContractViolationError(f"Row line {idx} invalid next open/close price.") from exc
            expected_lbl = compute_fixed_label(n_open, n_close)
            if label != expected_lbl:
                raise ContractViolationError(
                    f"Row line {idx} label {label!r} mismatches fixed ratio label {expected_lbl!r}."
                )

        row_canonical = {
            "symbol": sym,
            "prediction_date": pred_date.isoformat(),
            "target_date": tgt_date.isoformat(),
            "feature_available_utc": feat_avail.isoformat().replace("+00:00", "Z"),
            "prediction_cutoff_utc": pred_cutoff.isoformat().replace("+00:00", "Z"),
            "label_available_utc": label_avail.isoformat().replace("+00:00", "Z"),
            "features": [repr(v) for v in feat_vals],
            "label": label,
        }
        row_hash = _sha256_bytes(_canonical_json_bytes(row_canonical))
        parsed_rows.append(
            DatasetRow(
                symbol=sym,
                prediction_date=pred_date,
                target_date=tgt_date,
                feature_available_utc=feat_avail,
                prediction_cutoff_utc=pred_cutoff,
                label_available_utc=label_avail,
                features=tuple(feat_vals),
                label=label,
                row_key=row_key,
                row_hash=row_hash,
            )
        )

    if not parsed_rows:
        raise ContractViolationError("CSV contains zero data rows.")

    parsed_rows.sort(key=lambda r: (r.prediction_date, r.symbol))
    dataset_fingerprint = _sha256_bytes(
        _canonical_json_bytes(
            {
                "version": version,
                "manifest_sha256": manifest_sha256,
                "csv_sha256": actual_sha256,
            }
        )
    )
    return ValidatedDataset(
        version=version,
        as_of_utc=as_of_utc,
        as_of_utc_str=as_of_utc_str,
        schema_version=schema_version,
        feature_columns=tuple(feature_columns),
        label_column=label_column,
        label_definition=dict(label_def),
        symbols=tuple(symbols),
        date_range={"start_date": range_start.isoformat(), "end_date": range_end.isoformat()},
        gates=dict(gates),
        csv_path=csv_path,
        csv_sha256=actual_sha256,
        manifest_sha256=manifest_sha256,
        dataset_fingerprint=dataset_fingerprint,
        manifest_raw=manifest,
        rows=tuple(parsed_rows),
    )


def split_and_purge_dataset(
    dataset: ValidatedDataset,
    split_cfg: dict[str, Any],
    *,
    previously_viewed_max_date: date | None,
) -> SplitResult:
    horizon = int(split_cfg["horizon_days"])
    min_train_dates = int(split_cfg["min_train_dates"])
    min_dev_dates = int(split_cfg["min_dev_dates"])
    min_eval_dates = int(split_cfg["min_eval_dates"])
    min_train_rows = int(split_cfg["min_train_rows"])
    min_dev_rows = int(split_cfg["min_dev_rows"])
    min_eval_rows = int(split_cfg["min_eval_rows"])
    train_ratio = float(split_cfg["train_ratio"])
    dev_ratio = float(split_cfg["dev_ratio"])
    eval_ratio = float(split_cfg["eval_ratio"])

    unique_dates = sorted({r.prediction_date for r in dataset.rows})
    if previously_viewed_max_date is None:
        previously_viewed_dates: list[date] = []
        unseen_dates = list(unique_dates)
        total_dates = len(unique_dates)
        available = total_dates - 2 * horizon
        if available < min_train_dates + min_dev_dates + min_eval_dates:
            raise ContractViolationError(
                "Insufficient unique prediction dates for train/dev/eval split with horizon purge."
            )
        eval_count = max(min_eval_dates, int(round(available * eval_ratio)))
        dev_count = max(min_dev_dates, int(round(available * dev_ratio)))
        train_count = available - eval_count - dev_count
        while train_count < min_train_dates and eval_count > min_eval_dates:
            eval_count -= 1
            train_count += 1
        while train_count < min_train_dates and dev_count > min_dev_dates:
            dev_count -= 1
            train_count += 1
        if train_count < min_train_dates:
            raise ContractViolationError("Insufficient training dates after split allocation.")
        train_dates_raw = unique_dates[:train_count]
        gap1_dates = unique_dates[train_count : train_count + horizon]
        dev_dates_raw = unique_dates[train_count + horizon : train_count + horizon + dev_count]
        gap2_dates = unique_dates[train_count + horizon + dev_count : train_count + 2 * horizon + dev_count]
        eval_dates_raw = unique_dates[train_count + 2 * horizon + dev_count :]
    else:
        previously_viewed_dates = [d for d in unique_dates if d <= previously_viewed_max_date]
        unseen_dates = [d for d in unique_dates if d > previously_viewed_max_date]
        if len(unseen_dates) < min_eval_dates:
            raise InsufficientUnseenEvaluationError(
                f"Only {len(unseen_dates)} unseen dates after previously_viewed_max_date "
                f"({previously_viewed_max_date.isoformat()}); refusing to reuse viewed period as independent."
            )
        target_eval = max(min_eval_dates, int(round(max(1, len(unique_dates) - 2 * horizon) * eval_ratio)))
        eval_count = min(len(unseen_dates), target_eval)
        eval_dates_raw = unseen_dates[-eval_count:]
        eval_start = eval_dates_raw[0]
        pre_eval_dates = [d for d in unique_dates if d < eval_start]
        if len(pre_eval_dates) < min_train_dates + min_dev_dates + 2 * horizon:
            raise ContractViolationError(
                "Insufficient pre-eval dates for train/dev split with horizon purge."
            )
        gap2_dates = pre_eval_dates[-horizon:]
        train_dev_pool = pre_eval_dates[:-horizon]
        avail_td = len(train_dev_pool) - horizon
        dev_share = dev_ratio / (train_ratio + dev_ratio)
        dev_count = max(min_dev_dates, int(round(avail_td * dev_share)))
        train_count = avail_td - dev_count
        while train_count < min_train_dates and dev_count > min_dev_dates:
            dev_count -= 1
            train_count += 1
        if train_count < min_train_dates:
            raise ContractViolationError("Insufficient training dates after pre-eval split allocation.")
        train_dates_raw = train_dev_pool[:train_count]
        gap1_dates = train_dev_pool[train_count : train_count + horizon]
        dev_dates_raw = train_dev_pool[train_count + horizon :]

    eval_date_set = set(eval_dates_raw)
    dev_date_set = set(dev_dates_raw)
    train_date_set = set(train_dates_raw)

    eval_rows = [r for r in dataset.rows if r.prediction_date in eval_date_set]
    if not eval_rows:
        raise ContractViolationError("Evaluation split is empty.")
    eval_min_date = min(r.prediction_date for r in eval_rows)
    eval_min_cutoff = min(r.prediction_cutoff_utc for r in eval_rows)

    dev_rows: list[DatasetRow] = []
    dev_purged_target = 0
    dev_purged_label_avail = 0
    for r in dataset.rows:
        if r.prediction_date not in dev_date_set:
            continue
        if r.target_date >= eval_min_date:
            dev_purged_target += 1
            continue
        if r.label_available_utc > eval_min_cutoff:
            dev_purged_label_avail += 1
            continue
        dev_rows.append(r)

    if not dev_rows:
        raise ContractViolationError("Development split is empty after horizon and label-availability purge.")
    dev_min_date = min(r.prediction_date for r in dev_rows)
    dev_min_cutoff = min(r.prediction_cutoff_utc for r in dev_rows)

    train_rows: list[DatasetRow] = []
    train_purged_target = 0
    train_purged_label_avail = 0
    for r in dataset.rows:
        if r.prediction_date not in train_date_set:
            continue
        if r.target_date >= dev_min_date or r.target_date >= eval_min_date:
            train_purged_target += 1
            continue
        if r.label_available_utc > dev_min_cutoff or r.label_available_utc > eval_min_cutoff:
            train_purged_label_avail += 1
            continue
        train_rows.append(r)

    final_train_dates = tuple(sorted({r.prediction_date for r in train_rows}))
    final_dev_dates = tuple(sorted({r.prediction_date for r in dev_rows}))
    final_eval_dates = tuple(sorted({r.prediction_date for r in eval_rows}))

    if len(train_rows) < min_train_rows or len(final_train_dates) < min_train_dates:
        raise ContractViolationError("Training split below minimum row/date threshold after purge.")
    if len(dev_rows) < min_dev_rows or len(final_dev_dates) < min_dev_dates:
        raise ContractViolationError("Development split below minimum row/date threshold after purge.")
    if len(eval_rows) < min_eval_rows or len(final_eval_dates) < min_eval_dates:
        if previously_viewed_max_date is not None:
            raise InsufficientUnseenEvaluationError(
                "Unseen evaluation rows/dates below minimum threshold; refusing to reuse viewed period."
            )
        raise ContractViolationError("Evaluation split below minimum row/date threshold.")

    if len({r.label for r in train_rows}) < 2:
        raise SingleClassDataError("Training split contains fewer than 2 classes.")
    if len({r.label for r in dev_rows}) < 2:
        raise SingleClassDataError("Development split contains fewer than 2 classes.")
    if len({r.label for r in eval_rows}) < 2:
        raise SingleClassDataError("Independent evaluation split contains fewer than 2 classes.")

    if previously_viewed_max_date is not None and min(final_eval_dates) <= previously_viewed_max_date:
        raise InsufficientUnseenEvaluationError("Evaluation split overlaps previously viewed period.")

    return SplitResult(
        train_rows=tuple(train_rows),
        dev_rows=tuple(dev_rows),
        eval_rows=tuple(eval_rows),
        train_dates=final_train_dates,
        dev_dates=final_dev_dates,
        eval_dates=final_eval_dates,
        horizon_purged_dates_train_dev=tuple(gap1_dates),
        horizon_purged_dates_dev_eval=tuple(gap2_dates),
        train_purged_target_overlap=train_purged_target,
        train_purged_label_availability=train_purged_label_avail,
        dev_purged_target_overlap=dev_purged_target,
        dev_purged_label_availability=dev_purged_label_avail,
        previously_viewed_max_date=previously_viewed_max_date,
        previously_viewed_dates_count=len(previously_viewed_dates),
        unseen_dates_count=len(unseen_dates),
        evaluation_independence_status="UNSEEN_INDEPENDENT",
    )


def clip_and_renormalize(probs: np.ndarray, eps: float) -> np.ndarray:
    arr = np.asarray(probs, dtype=np.float64)
    if arr.ndim != 2 or arr.shape[1] != len(FIXED_CLASSES):
        raise IntegrityError("Probability matrix must have shape (n_samples, 3).")
    clipped = np.clip(arr, eps, 1.0 - eps)
    row_sums = clipped.sum(axis=1, keepdims=True)
    return clipped / row_sums


def evaluate_predictions(
    y_true: list[str],
    raw_probs: np.ndarray,
    *,
    eps: float,
) -> dict[str, Any]:
    probs = clip_and_renormalize(raw_probs, eps)
    pred_indices = np.argmax(probs, axis=1)
    y_pred = [FIXED_CLASSES[int(i)] for i in pred_indices]
    return {
        "log_loss": float(log_loss(y_true, probs, labels=list(FIXED_CLASSES))),
        "balanced_accuracy": float(balanced_accuracy_score(y_true, y_pred)),
        "accuracy": float(accuracy_score(y_true, y_pred)),
        "confusion_matrix": confusion_matrix(y_true, y_pred, labels=list(FIXED_CLASSES)).tolist(),
        "classes": list(FIXED_CLASSES),
        "sample_count": len(y_true),
        "probability_clip_eps": float(eps),
    }


def _rows_to_xy(rows: tuple[DatasetRow, ...]) -> tuple[np.ndarray, list[str]]:
    X = np.asarray([r.features for r in rows], dtype=np.float64)
    y = [r.label for r in rows]
    return X, y


def _class_counts(rows: tuple[DatasetRow, ...]) -> dict[str, int]:
    counts = {cls: 0 for cls in FIXED_CLASSES}
    for r in rows:
        counts[r.label] += 1
    return counts


def predict_proba_from_model_dict(model: dict[str, Any], X: np.ndarray) -> np.ndarray:
    X_arr = np.asarray(X, dtype=np.float64)
    if X_arr.ndim != 2:
        raise IntegrityError("Feature matrix must be 2D.")
    scaler = model["scaler"]
    mean = np.asarray(scaler["mean"], dtype=np.float64)
    scale = np.asarray(scaler["scale"], dtype=np.float64)
    if X_arr.shape[1] != mean.shape[0] or scale.shape[0] != mean.shape[0]:
        raise IntegrityError("Feature dimension mismatch against model scaler.")
    X_scaled = (X_arr - mean) / scale
    poly_degree = int(model["poly_degree"])
    if poly_degree == 1:
        X_design = X_scaled
    elif poly_degree == 2:
        poly = PolynomialFeatures(degree=2, include_bias=False)
        poly.fit(np.zeros((1, X_scaled.shape[1]), dtype=np.float64))
        X_design = poly.transform(X_scaled)
    else:
        raise IntegrityError(f"Unsupported poly_degree in model artifact: {poly_degree}")
    clf = model["classifier"]
    classes = list(clf["classes"])
    coef = np.asarray(clf["coef"], dtype=np.float64)
    intercept = np.asarray(clf["intercept"], dtype=np.float64)
    if coef.shape[1] != X_design.shape[1]:
        raise IntegrityError("Design matrix feature count mismatch against model coef.")
    if len(classes) == 2:
        z = X_design @ coef[0] + intercept[0]
        p1 = 1.0 / (1.0 + np.exp(-np.clip(z, -500.0, 500.0)))
        probs_sub = np.column_stack([1.0 - p1, p1])
    elif len(classes) == 3:
        logits = X_design @ coef.T + intercept
        logits = logits - np.max(logits, axis=1, keepdims=True)
        exp_logits = np.exp(logits)
        probs_sub = exp_logits / np.sum(exp_logits, axis=1, keepdims=True)
    else:
        raise IntegrityError(f"Invalid class count in model artifact: {len(classes)}")
    out = np.zeros((X_arr.shape[0], len(FIXED_CLASSES)), dtype=np.float64)
    class_to_idx = {c: i for i, c in enumerate(FIXED_CLASSES)}
    for col_idx, cls_name in enumerate(classes):
        if cls_name not in class_to_idx:
            raise IntegrityError(f"Unknown class in model artifact: {cls_name}")
        out[:, class_to_idx[cls_name]] = probs_sub[:, col_idx]
    return out


def fit_model_on_train(
    X_train: np.ndarray,
    y_train: list[str],
    *,
    model_family: str,
    poly_degree: int,
    c_value: float,
    max_iter: int,
    random_seed: int,
    dataset: ValidatedDataset,
    split: SplitResult,
    config_hash: str,
) -> dict[str, Any]:
    scaler = StandardScaler()
    X_train_scaled = scaler.fit_transform(X_train)
    if int(scaler.n_samples_seen_) != int(X_train.shape[0]):
        raise IntegrityError("Scaler sample count mismatch with train split.")
    if poly_degree == 1:
        X_design = X_train_scaled
    elif poly_degree == 2:
        poly = PolynomialFeatures(degree=2, include_bias=False)
        X_design = poly.fit_transform(X_train_scaled)
    else:
        raise ContractViolationError(f"Unsupported poly_degree: {poly_degree}")

    clf = LogisticRegression(
        C=float(c_value),
        max_iter=int(max_iter),
        solver="lbfgs",
        random_state=int(random_seed),
    )
    clf.fit(X_design, y_train)

    train_max_label_avail = max(r.label_available_utc for r in split.train_rows)
    model_dict: dict[str, Any] = {
        "artifact_type": "v10_synthetic_retraining_model",
        "synthetic_only": True,
        "model_family": model_family,
        "poly_degree": int(poly_degree),
        "c_value": float(c_value),
        "max_iter": int(max_iter),
        "random_seed": int(random_seed),
        "config_hash": config_hash,
        "dataset_version": dataset.version,
        "schema_version": dataset.schema_version,
        "feature_columns": list(dataset.feature_columns),
        "label_definition": dict(dataset.label_definition),
        "horizon": REQUIRED_HORIZON,
        "classes": list(FIXED_CLASSES),
        "trained_start_date": split.train_dates[0].isoformat(),
        "trained_end_date": split.train_dates[-1].isoformat(),
        "trained_max_label_available_utc": train_max_label_avail.isoformat().replace("+00:00", "Z"),
        "viewed_max_prediction_date": split.eval_dates[-1].isoformat(),
        "train_row_count": len(split.train_rows),
        "scaler_n_samples_seen": int(scaler.n_samples_seen_),
        "scaler": {
            "mean": [float(v) for v in scaler.mean_.tolist()],
            "scale": [float(v) for v in scaler.scale_.tolist()],
            "n_samples_seen": int(scaler.n_samples_seen_),
            "n_features_in": int(scaler.n_features_in_),
        },
        "classifier": {
            "classes": [str(c) for c in clf.classes_.tolist()],
            "coef": [[float(v) for v in row] for row in clf.coef_.tolist()],
            "intercept": [float(v) for v in clf.intercept_.tolist()],
        },
    }
    # Verify serialized prediction reproduces fitted sklearn model bit-closely.
    sk_probs_sub = clf.predict_proba(X_design)
    sk_full = np.zeros((X_train.shape[0], len(FIXED_CLASSES)), dtype=np.float64)
    class_to_idx = {c: i for i, c in enumerate(FIXED_CLASSES)}
    for idx_col, cls_name in enumerate(clf.classes_.tolist()):
        sk_full[:, class_to_idx[str(cls_name)]] = sk_probs_sub[:, idx_col]
    ser_probs = predict_proba_from_model_dict(model_dict, X_train)
    if not np.allclose(sk_full, ser_probs, atol=1e-9, rtol=1e-7):
        raise IntegrityError("Serialized model probability verification failed.")
    return model_dict


def _verify_frozen_incumbent(
    incumbent_model: dict[str, Any],
    dataset: ValidatedDataset,
    split: SplitResult,
) -> None:
    if incumbent_model.get("artifact_type") != "v10_synthetic_retraining_model":
        raise IntegrityError("Incumbent artifact_type mismatch.")
    if incumbent_model.get("synthetic_only") is not True:
        raise IntegrityError("Incumbent artifact must be synthetic_only=true.")
    if incumbent_model.get("schema_version") != dataset.schema_version:
        raise ContractViolationError("Incumbent schema_version does not match current dataset.")
    if incumbent_model.get("feature_columns") != list(dataset.feature_columns):
        raise ContractViolationError("Incumbent feature_columns do not match current dataset.")
    if incumbent_model.get("label_definition") != dataset.label_definition:
        raise ContractViolationError("Incumbent label_definition does not match current dataset.")
    if incumbent_model.get("horizon") != REQUIRED_HORIZON:
        raise ContractViolationError("Incumbent horizon does not match horizon=1.")
    if incumbent_model.get("classes") != list(FIXED_CLASSES):
        raise ContractViolationError("Incumbent classes do not match fixed 3 classes.")

    eval_min_date = split.eval_dates[0]
    eval_min_cutoff = min(r.prediction_cutoff_utc for r in split.eval_rows)
    inc_trained_end = _parse_iso_date(incumbent_model.get("trained_end_date"), "incumbent.trained_end_date")
    inc_viewed_max = _parse_iso_date(
        incumbent_model.get("viewed_max_prediction_date"),
        "incumbent.viewed_max_prediction_date",
    )
    inc_max_label_avail = _parse_utc_timestamp(
        incumbent_model.get("trained_max_label_available_utc"),
        "incumbent.trained_max_label_available_utc",
    )
    if inc_trained_end >= eval_min_date:
        raise ContractViolationError(
            "Frozen incumbent trained_end_date overlaps current independent evaluation split."
        )
    if inc_viewed_max >= eval_min_date:
        raise ContractViolationError(
            "Frozen incumbent viewed_max_prediction_date overlaps current independent evaluation split."
        )
    if inc_max_label_avail > eval_min_cutoff:
        raise ContractViolationError(
            "Frozen incumbent trained_max_label_available_utc exceeds current eval cutoff."
        )


def _empty_ledger() -> dict[str, Any]:
    return {
        "schema_version": "v10.ledger.v1",
        "synthetic_only": True,
        "next_commit_seq": 1,
        "versions": {},
        "latest_data_version": None,
        "viewed_max_prediction_date": None,
        "viewed_eval_windows": [],
        "active_incumbent": None,
        "recovery_events": [],
    }


def _validate_sentinel_or_safe_empty(output_dir: Path) -> bool:
    """Return True if sentinel already exists, False if safe empty/new dir."""
    if not output_dir.exists():
        return False
    if not output_dir.is_dir():
        raise UnsafeOutputDirectoryError(f"Output path exists and is not a directory: {output_dir}")
    sentinel_path = output_dir / SENTINEL_FILENAME
    if sentinel_path.is_file():
        try:
            sentinel = json.loads(sentinel_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise UnsafeOutputDirectoryError(f"Invalid sentinel file: {exc}") from exc
        if (
            isinstance(sentinel, dict)
            and sentinel.get("marker") == SENTINEL_MARKER
            and sentinel.get("synthetic_only") is True
        ):
            return True
        raise UnsafeOutputDirectoryError("Existing sentinel marker is invalid.")
    other_entries = [p.name for p in output_dir.iterdir() if p.name != LOCK_FILENAME]
    if other_entries:
        raise UnsafeOutputDirectoryError(
            "Refusing to use non-empty output directory without isolated synthetic sentinel marker."
        )
    return False


def _ensure_sentinel_under_lock(output_dir: Path) -> None:
    has_sentinel = _validate_sentinel_or_safe_empty(output_dir)
    if not has_sentinel:
        sentinel_obj = {
            "marker": SENTINEL_MARKER,
            "synthetic_only": True,
            "created_at_utc": _utc_now_iso(),
        }
        _atomic_write_bytes(output_dir / SENTINEL_FILENAME, _canonical_json_bytes(sentinel_obj))
    for name in (RUNS_DIRNAME, STAGING_DIRNAME):
        directory = output_dir / name
        if directory.is_symlink():
            raise IntegrityError("Unsafe scheduler directory")
        directory.mkdir(mode=0o700, exist_ok=True)


class _OutputDirLock:
    def __init__(self, output_dir: Path) -> None:
        self.output_dir = output_dir
        self.fd: int | None = None

    def __enter__(self) -> _OutputDirLock:
        _validate_sentinel_or_safe_empty(self.output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        lock_path = self.output_dir / LOCK_FILENAME
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                raise ConcurrentRunLockError(
                    f"Exclusive lock already held on output directory: {self.output_dir}"
                ) from exc
            raise
        try:
            _ensure_sentinel_under_lock(self.output_dir)
        except BaseException:
            os.close(fd)
            raise
        self.fd = fd
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self.fd is not None:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_UN)
            finally:
                os.close(self.fd)
                self.fd = None


def _apply_commit_to_ledger(ledger: dict[str, Any], committed: dict[str, Any]) -> None:
    ver = committed["version"]
    ledger["versions"][ver] = dict(committed["ledger_entry"])
    commit_seq = int(committed["commit_seq"])
    if commit_seq >= int(ledger["next_commit_seq"]):
        ledger["next_commit_seq"] = commit_seq + 1
    if committed.get("updates_latest_data_version") is True:
        ledger["latest_data_version"] = ver
    new_viewed = committed.get("new_viewed_max_prediction_date")
    if new_viewed is not None:
        prev_viewed = ledger.get("viewed_max_prediction_date")
        if prev_viewed is None or new_viewed > prev_viewed:
            ledger["viewed_max_prediction_date"] = new_viewed
    eval_window = committed.get("new_viewed_eval_window")
    if eval_window is not None:
        existing = ledger["viewed_eval_windows"]
        if not any(w.get("version") == ver for w in existing):
            existing.append(dict(eval_window))
    if committed.get("updates_active_incumbent") is True:
        ledger["active_incumbent"] = dict(committed["new_active_incumbent"])


def _verify_committed_run_dir(run_dir: Path) -> dict[str, Any]:
    committed_path = run_dir / COMMITTED_FILENAME
    if run_dir.is_symlink() or committed_path.is_symlink() or not committed_path.is_file():
        raise IntegrityError(f"Committed marker missing in run directory: {run_dir.name}")
    try:
        committed = json.loads(committed_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise IntegrityError(f"Corrupted {COMMITTED_FILENAME} in {run_dir.name}: {exc}") from exc
    if not isinstance(committed, dict) or committed.get("schema_version") != "v10.commit.v1":
        raise IntegrityError(f"Invalid {COMMITTED_FILENAME} schema in {run_dir.name}.")
    checksums = committed.get("file_checksums")
    if not isinstance(checksums, dict) or not checksums:
        raise IntegrityError(f"Missing file_checksums in {run_dir.name}/{COMMITTED_FILENAME}.")
    for rel_name, expected_hash in checksums.items():
        file_path = run_dir / rel_name
        if file_path.is_symlink() or not file_path.is_file():
            raise IntegrityError(f"Committed file missing: {run_dir.name}/{rel_name}")
        actual_hash = _sha256_file(file_path)
        if not hmac.compare_digest(actual_hash, str(expected_hash)):
            raise IntegrityError(f"Committed file checksum mismatch: {run_dir.name}/{rel_name}")
    return committed


def _candidate_result(root: Path, version: str, entry: dict[str, Any]) -> dict[str, Any]:
    path = root / ("tpe-" + version) / "result.json"
    if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
        raise IntegrityError("Missing or unsafe candidate result")
    payload = path.read_bytes()
    if _sha256_bytes(payload) != entry.get("result_sha256"):
        raise IntegrityError("Inconsistent candidate result hash")
    result = json.loads(payload)
    if (result["version"] != version or result["decision"] != entry["decision"]
            or result["dataset_fingerprint"] != entry["dataset_fingerprint"]):
        raise IntegrityError("Inconsistent candidate result or ledger")
    return result


def _recover_under_lock(output_dir: Path) -> tuple[dict[str, Any], list[str]]:
    staging_root = (output_dir / STAGING_DIRNAME).resolve()
    if staging_root.is_dir():
        for child in list(staging_root.iterdir()):
            if child.resolve().parent != staging_root:
                raise IntegrityError("Unsafe staging entry detected.")
            if child.is_dir():
                shutil.rmtree(child)
            else:
                child.unlink()

    for tmp_file in list(output_dir.iterdir()):
        if tmp_file.is_file() and tmp_file.name.startswith(f".{LEDGER_FILENAME}.tmp."):
            tmp_file.unlink()

    ledger_path = output_dir / LEDGER_FILENAME
    if ledger_path.is_file():
        try:
            ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise IntegrityError(f"Corrupted ledger.json: {exc}") from exc
        if not isinstance(ledger, dict) or ledger.get("schema_version") != "v10.ledger.v1":
            raise IntegrityError("Invalid ledger.json schema.")
    else:
        ledger = _empty_ledger()

    runs_dir = output_dir / RUNS_DIRNAME
    committed_runs: list[dict[str, Any]] = []
    if runs_dir.is_dir():
        for entry in sorted(runs_dir.iterdir(), key=lambda p: p.name):
            if not entry.is_dir():
                raise IntegrityError(f"Unexpected non-directory in runs/: {entry.name}")
            committed_runs.append(_verify_committed_run_dir(entry))

    committed_by_ver = {c["version"]: c for c in committed_runs}
    for ver, rec in ledger["versions"].items():
        if ver not in committed_by_ver:
            raise IntegrityError(f"Ledger version {ver!r} missing committed run directory.")
        if committed_by_ver[ver]["dataset_fingerprint"] != rec.get("dataset_fingerprint"):
            raise IntegrityError(f"Ledger fingerprint mismatch for committed version {ver!r}.")

    committed_runs.sort(key=lambda c: int(c["commit_seq"]))
    recovered_versions: list[str] = []
    for committed in committed_runs:
        ver = committed["version"]
        if committed.get("candidate_tpe") is True and committed["status"] == "COMPLETED":
            entry = ledger["versions"].get(ver, {})
            pending = ledger.get("pending_tpe") or {}
            if pending.get("version") != ver:
                _candidate_result(output_dir, ver, entry)
                if ((ledger.get("viewed_max_prediction_date") or "")
                        < committed["new_viewed_max_prediction_date"]):
                    raise IntegrityError("Missing or inconsistent candidate result or ledger")
        if ver not in ledger["versions"]:
            _apply_commit_to_ledger(ledger, committed)
            recovered_versions.append(ver)

    active_inc = ledger.get("active_incumbent")
    if active_inc is not None:
        inc_path = output_dir / active_inc["relative_path"]
        if not inc_path.is_file():
            raise IntegrityError(f"Active incumbent artifact missing: {inc_path}")
        if not hmac.compare_digest(_sha256_file(inc_path), str(active_inc["artifact_sha256"])):
            raise IntegrityError("Active incumbent artifact SHA-256 mismatch.")

    if recovered_versions:
        ledger["recovery_events"].append(
            {
                "recovered_at_utc": _utc_now_iso(),
                "recovered_versions": recovered_versions,
            }
        )
        _atomic_write_bytes(ledger_path, _canonical_json_bytes(ledger))

    return ledger, recovered_versions


def recover_output_directory(output_dir: Path) -> dict[str, Any]:
    with _OutputDirLock(output_dir):
        ledger, recovered = _recover_under_lock(output_dir)
        return {
            "status": "RECOVERED",
            "recovered_versions": recovered,
            "committed_versions": sorted(ledger["versions"].keys()),
            "active_incumbent": ledger.get("active_incumbent"),
            "viewed_max_prediction_date": ledger.get("viewed_max_prediction_date"),
        }


def _check_history_integrity(
    dataset: ValidatedDataset,
    ledger: dict[str, Any],
    output_dir: Path,
) -> int:
    latest_ver = ledger.get("latest_data_version")
    if latest_ver is None:
        return len(dataset.rows)
    prev_row_index_path = output_dir / RUNS_DIRNAME / latest_ver / "row_index.json"
    if not prev_row_index_path.is_file():
        raise IntegrityError(f"Missing row_index.json for latest committed version {latest_ver!r}.")
    prev_idx = json.loads(prev_row_index_path.read_text(encoding="utf-8"))
    prev_as_of = _parse_utc_timestamp(prev_idx["as_of_utc"], "previous.as_of_utc")
    if dataset.as_of_utc < prev_as_of:
        raise HistoryTamperingError(
            f"Rollback detected: new as_of_utc ({dataset.as_of_utc_str}) precedes "
            f"previous version {latest_ver!r} ({prev_idx['as_of_utc']})."
        )
    prev_max_date = _parse_iso_date(prev_idx["max_prediction_date"], "previous.max_prediction_date")
    new_max_date = max(r.prediction_date for r in dataset.rows)
    if new_max_date < prev_max_date:
        raise HistoryTamperingError(
            f"Rollback detected: new max_prediction_date ({new_max_date}) precedes "
            f"previous version {latest_ver!r} ({prev_max_date})."
        )
    prev_rows: dict[str, str] = prev_idx["rows"]
    new_rows = {r.row_key: r.row_hash for r in dataset.rows}
    for key, prev_hash in prev_rows.items():
        if key not in new_rows:
            raise HistoryTamperingError(f"Historical row deleted/rolled back: {key}")
        if not hmac.compare_digest(new_rows[key], prev_hash):
            raise HistoryTamperingError(f"Historical row modified: {key}")
    return len(new_rows) - len(prev_rows)


def _publish_run_atomically(
    *,
    output_dir: Path,
    ledger: dict[str, Any],
    version: str,
    files_to_write: dict[str, bytes],
    committed_template: dict[str, Any],
    fail_point: str | None,
) -> None:
    staging_root = output_dir / STAGING_DIRNAME
    staging_dir = staging_root / f"{version}.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    staging_dir.mkdir(mode=0o700, parents=True, exist_ok=False)

    file_checksums: dict[str, str] = {}
    for rel_name, payload in sorted(files_to_write.items()):
        _write_file_fsync(staging_dir / rel_name, payload)
        file_checksums[rel_name] = _sha256_bytes(payload)
        if fail_point == "during_staging":
            raise RuntimeError("Injected failure during staging.")

    committed_meta = dict(committed_template)
    committed_meta["file_checksums"] = file_checksums
    _write_file_fsync(staging_dir / COMMITTED_FILENAME, _canonical_json_bytes(committed_meta))
    _fsync_dir(staging_dir)

    if fail_point == "before_publish":
        raise RuntimeError("Injected failure before atomic directory publish.")

    runs_dir = output_dir / RUNS_DIRNAME
    final_run_dir = runs_dir / version
    if final_run_dir.exists():
        raise VersionCollisionError(f"Run directory already exists for version {version!r}.")
    os.replace(staging_dir, final_run_dir)
    _fsync_dir(runs_dir)

    if fail_point == "after_publish_before_ledger":
        raise RuntimeError("Injected failure after atomic publish before ledger update.")

    _apply_commit_to_ledger(ledger, committed_meta)
    _atomic_write_bytes(output_dir / LEDGER_FILENAME, _canonical_json_bytes(ledger))


def run_scheduled_retraining(
    *,
    manifest_path: Path,
    config_path: Path,
    output_dir: Path,
    runtime_enable_synthetic: bool,
    runtime_synthetic_only: bool,
    read_bytes_fn: Callable[[Path], bytes] | None = None,
    fail_point: str | None = None,
    candidate_tpe: bool = False,
) -> dict[str, Any]:
    config, config_hash = validate_and_load_config(
        config_path,
        runtime_enable_synthetic=runtime_enable_synthetic,
        runtime_synthetic_only=runtime_synthetic_only,
    )
    io_retry_cfg = config.get("io_retry", {"max_retries": 3, "backoff_seconds": 0.05})
    max_retries = int(io_retry_cfg["max_retries"])
    backoff_seconds = float(io_retry_cfg["backoff_seconds"])
    retry_counter = [0]
    git_commit = _resolve_git_commit(Path(__file__))

    if candidate_tpe:
        from engine import v10_scheduled_tpe as pipeline
        pipeline.validate_paths(manifest_path, output_dir)

    with _OutputDirLock(output_dir), ExitStack() as stack:
        ledger, recovered_versions = _recover_under_lock(output_dir)
        dataset = load_and_validate_dataset(
            manifest_path,
            max_retries=max_retries,
            backoff_seconds=backoff_seconds,
            retry_counter=retry_counter,
            read_bytes_fn=read_bytes_fn,
        )

        if candidate_tpe:
            pipeline.validate_input(manifest_path, dataset)
        if ledger.get("pending_tpe") is not None:
            raise IntegrityError("Interrupted candidate run quarantined, refusing restart")
        existing_entry = ledger["versions"].get(dataset.version)
        if existing_entry is not None:
            if hmac.compare_digest(existing_entry["dataset_fingerprint"], dataset.dataset_fingerprint):
                committed = _verify_committed_run_dir(output_dir / RUNS_DIRNAME / dataset.version)
                if committed.get("candidate_tpe", False) is not candidate_tpe:
                    raise IntegrityError("Candidate TPE mode mismatch for committed version")
                final = {}
                if candidate_tpe and committed["status"] == "COMPLETED":
                    final = _candidate_result(output_dir, dataset.version, existing_entry)
                    # JSON object keys are strings. Restore the gate's Python fold indices.
                    for key in ("fold_delta", "diagnostics"):
                        final["gate"][key] = {int(k): v for k, v in final["gate"][key].items()}
                return {
                    **final,
                    "status": "NOOP_ALREADY_SUCCEEDED",
                    "version": dataset.version,
                    "previous_status": existing_entry["status"],
                    "decision": existing_entry["decision"],
                    "promoted_to_official": False,
                    "synthetic_only": True,
                    "recovered_versions": recovered_versions,
                    "io_retry_count": retry_counter[0],
                    "active_incumbent": ledger.get("active_incumbent"),
                }
            raise VersionCollisionError(
                f"Version {dataset.version!r} already committed with a different dataset hash."
            )

        added_row_count = _check_history_integrity(dataset, ledger, output_dir)
        max_pred_date_str = max(r.prediction_date for r in dataset.rows).isoformat()
        row_index_payload = _canonical_json_bytes(
            {
                "version": dataset.version,
                "as_of_utc": dataset.as_of_utc_str,
                "max_prediction_date": max_pred_date_str,
                "row_count": len(dataset.rows),
                "rows": {r.row_key: r.row_hash for r in dataset.rows},
            }
        )
        manifest_snapshot_payload = _canonical_json_bytes(dataset.manifest_raw)
        commit_seq = int(ledger["next_commit_seq"])

        if added_row_count == 0:
            skip_report: dict[str, Any] = {
                "schema_version": "v10.run_report.v1",
                "synthetic_only": True,
                "promoted_to_official": False,
                "status": "SKIPPED_NO_NEW_ROWS",
                "decision": "SKIPPED_NO_NEW_ROWS",
                "version": dataset.version,
                "csv_sha256": dataset.csv_sha256,
                "manifest_sha256": dataset.manifest_sha256,
                "dataset_fingerprint": dataset.dataset_fingerprint,
                "as_of_utc": dataset.as_of_utc_str,
                "total_rows": len(dataset.rows),
                "added_row_count": 0,
                "random_seed": int(config["random_seed"]),
                "config_hash": config_hash,
                "git_commit": git_commit,
                "io_retry_count": retry_counter[0],
                "recovered_versions": recovered_versions,
                "active_incumbent": ledger.get("active_incumbent"),
                "created_at_utc": _utc_now_iso(),
            }
            committed_template = {
                "schema_version": "v10.commit.v1",
                "commit_seq": commit_seq,
                "version": dataset.version,
                "status": "SKIPPED_NO_NEW_ROWS",
                "decision": "SKIPPED_NO_NEW_ROWS",
                "manifest_sha256": dataset.manifest_sha256,
                "csv_sha256": dataset.csv_sha256,
                "dataset_fingerprint": dataset.dataset_fingerprint,
                "as_of_utc": dataset.as_of_utc_str,
                "max_prediction_date": max_pred_date_str,
                "row_count": len(dataset.rows),
                **({"candidate_tpe": True} if candidate_tpe else {}),
                "ledger_entry": {
                    "version": dataset.version,
                    "status": "SKIPPED_NO_NEW_ROWS",
                    "decision": "SKIPPED_NO_NEW_ROWS",
                    "csv_sha256": dataset.csv_sha256,
                    "manifest_sha256": dataset.manifest_sha256,
                    "dataset_fingerprint": dataset.dataset_fingerprint,
                    "row_count": len(dataset.rows),
                    "added_row_count": 0,
                    "commit_seq": commit_seq,
                },
                "new_viewed_max_prediction_date": None,
                "new_viewed_eval_window": None,
                "new_active_incumbent": None,
                "updates_active_incumbent": False,
                "updates_latest_data_version": True,
            }
            _publish_run_atomically(
                output_dir=output_dir,
                ledger=ledger,
                version=dataset.version,
                files_to_write={
                    "manifest_snapshot.json": manifest_snapshot_payload,
                    "row_index.json": row_index_payload,
                    "report.json": _canonical_json_bytes(skip_report),
                },
                committed_template=committed_template,
                fail_point=fail_point,
            )
            return skip_report

        prev_viewed_str = ledger.get("viewed_max_prediction_date")
        prev_viewed_date = (
            _parse_iso_date(prev_viewed_str, "ledger.viewed_max_prediction_date")
            if prev_viewed_str is not None
            else None
        )
        split = split_and_purge_dataset(
            dataset,
            config["split"],
            previously_viewed_max_date=prev_viewed_date,
        )

        snapshots = {}
        if candidate_tpe:
            snapshots = stack.enter_context(pipeline.reserve(
                output_dir, manifest_path, dataset, split, ledger
            ))

        X_train, y_train = _rows_to_xy(split.train_rows)
        X_dev, y_dev = _rows_to_xy(split.dev_rows)
        X_eval, y_eval = _rows_to_xy(split.eval_rows)
        eps = float(config["probability_clip_eps"])
        seed = int(config["random_seed"])

        # Fit candidate configurations on train only; select strictly on development split.
        cand_cfg = config["candidate_model"]
        cand_family = str(cand_cfg["model_family"])
        cand_poly_degree = int(cand_cfg.get("poly_degree", 2 if cand_family == "poly_logistic" else 1))
        cand_max_iter = int(cand_cfg["max_iter"])
        dev_trials: list[dict[str, Any]] = []
        best_candidate_model: dict[str, Any] | None = None
        best_sort_key: tuple[float, float, float, float] | None = None
        for c_val in [float(x) for x in cand_cfg["c_grid"]]:
            fitted = fit_model_on_train(
                X_train,
                y_train,
                model_family=cand_family,
                poly_degree=cand_poly_degree,
                c_value=c_val,
                max_iter=cand_max_iter,
                random_seed=seed,
                dataset=dataset,
                split=split,
                config_hash=config_hash,
            )
            dev_probs = predict_proba_from_model_dict(fitted, X_dev)
            dev_metrics = evaluate_predictions(y_dev, dev_probs, eps=eps)
            dev_trials.append({"c_value": c_val, "dev_metrics": dev_metrics})
            sort_key = (
                dev_metrics["log_loss"],
                -dev_metrics["balanced_accuracy"],
                -dev_metrics["accuracy"],
                c_val,
            )
            if best_sort_key is None or sort_key < best_sort_key:
                best_sort_key = sort_key
                best_candidate_model = fitted
        assert best_candidate_model is not None

        # Prepare incumbent: frozen prior incumbent or initial fixed train-only legacy logistic.
        active_inc_ref = ledger.get("active_incumbent")
        if active_inc_ref is None:
            inc_cfg = config["initial_incumbent_model"]
            incumbent_model = fit_model_on_train(
                X_train,
                y_train,
                model_family="legacy_logistic",
                poly_degree=1,
                c_value=float(inc_cfg["c"]),
                max_iter=int(inc_cfg["max_iter"]),
                random_seed=seed,
                dataset=dataset,
                split=split,
                config_hash=config_hash,
            )
            incumbent_source = "initial_fixed_legacy_logistic"
            incumbent_version = None
            incumbent_artifact_sha256 = None
        else:
            inc_path = output_dir / active_inc_ref["relative_path"]
            if not inc_path.is_file():
                raise IntegrityError(f"Frozen incumbent artifact not found: {inc_path}")
            inc_bytes = _retry_transient_io(
                lambda: inc_path.read_bytes(),
                max_retries=max_retries,
                backoff_seconds=backoff_seconds,
                retry_counter=retry_counter,
            )
            inc_sha = _sha256_bytes(inc_bytes)
            if not hmac.compare_digest(inc_sha, str(active_inc_ref["artifact_sha256"])):
                raise IntegrityError("Frozen incumbent artifact SHA-256 verification failed.")
            incumbent_model = json.loads(inc_bytes.decode("utf-8"))
            _verify_frozen_incumbent(incumbent_model, dataset, split)
            incumbent_source = "frozen_prior_incumbent"
            incumbent_version = str(active_inc_ref["version"])
            incumbent_artifact_sha256 = inc_sha

        # Simple train class-frequency / majority baseline on identical eval rows and clip.
        train_counts = _class_counts(split.train_rows)
        train_total = float(len(split.train_rows))
        prior_probs = np.asarray(
            [train_counts[cls] / train_total for cls in FIXED_CLASSES],
            dtype=np.float64,
        )
        majority_class = FIXED_CLASSES[int(np.argmax(prior_probs))]
        baseline_raw_probs = np.tile(prior_probs, (len(split.eval_rows), 1))

        candidate_eval_probs = predict_proba_from_model_dict(best_candidate_model, X_eval)
        incumbent_eval_probs = predict_proba_from_model_dict(incumbent_model, X_eval)

        candidate_metrics = evaluate_predictions(y_eval, candidate_eval_probs, eps=eps)
        incumbent_metrics = evaluate_predictions(y_eval, incumbent_eval_probs, eps=eps)
        baseline_metrics = evaluate_predictions(y_eval, baseline_raw_probs, eps=eps)

        criteria = config["acceptance_criteria"]
        log_loss_improvement = incumbent_metrics["log_loss"] - candidate_metrics["log_loss"]
        bal_acc_delta = candidate_metrics["balanced_accuracy"] - incumbent_metrics["balanced_accuracy"]
        acc_delta = candidate_metrics["accuracy"] - incumbent_metrics["accuracy"]
        passes_primary = log_loss_improvement >= float(criteria["min_log_loss_improvement"])
        passes_baseline = (
            (not bool(criteria["require_beat_baseline_log_loss"]))
            or (candidate_metrics["log_loss"] < baseline_metrics["log_loss"])
        )
        passes_bal_acc = bal_acc_delta >= -float(criteria["max_balanced_accuracy_drop"])
        passes_acc = acc_delta >= -float(criteria["max_accuracy_drop"])
        passes_schedule = bool(passes_primary and passes_baseline and passes_bal_acc and passes_acc)
        accepted = passes_schedule and not candidate_tpe
        decision = "CANDIDATE_ACCEPTED_SYNTHETIC_ONLY" if accepted else "NO_IMPROVEMENT"
        if candidate_tpe:
            decision = "SCHEDULE_PASSED_PENDING_TPE" if passes_schedule else "SCHEDULE_FAILED_PENDING_TPE"

        candidate_model_bytes = _canonical_json_bytes(best_candidate_model)
        candidate_model_sha256 = _sha256_bytes(candidate_model_bytes)
        new_incumbent_ref: dict[str, Any] | None = None
        if accepted:
            new_incumbent_ref = {
                "version": dataset.version,
                "relative_path": f"{RUNS_DIRNAME}/{dataset.version}/candidate_model.json",
                "artifact_sha256": candidate_model_sha256,
                "model_family": best_candidate_model["model_family"],
                "trained_end_date": best_candidate_model["trained_end_date"],
                "viewed_max_prediction_date": best_candidate_model["viewed_max_prediction_date"],
            }

        eval_window = {
            "version": dataset.version,
            "start_date": split.eval_dates[0].isoformat(),
            "end_date": split.eval_dates[-1].isoformat(),
            "row_count": len(split.eval_rows),
            "independence_status": split.evaluation_independence_status,
        }

        report: dict[str, Any] = {
            "schema_version": "v10.run_report.v1",
            "synthetic_only": True,
            "promoted_to_official": False,
            "status": "COMPLETED",
            "decision": decision,
            "version": dataset.version,
            "as_of_utc": dataset.as_of_utc_str,
            "csv_sha256": dataset.csv_sha256,
            "manifest_sha256": dataset.manifest_sha256,
            "dataset_fingerprint": dataset.dataset_fingerprint,
            "random_seed": seed,
            "config_hash": config_hash,
            "git_commit": git_commit,
            "io_retry_count": retry_counter[0],
            "recovered_versions": recovered_versions,
            "counts": {
                "total_rows": len(dataset.rows),
                "added_row_count": added_row_count,
                "train_rows": len(split.train_rows),
                "dev_rows": len(split.dev_rows),
                "eval_rows": len(split.eval_rows),
                "train_dates": len(split.train_dates),
                "dev_dates": len(split.dev_dates),
                "eval_dates": len(split.eval_dates),
                "scaler_n_samples_seen": best_candidate_model["scaler_n_samples_seen"],
                "train_purged_target_overlap": split.train_purged_target_overlap,
                "train_purged_label_availability": split.train_purged_label_availability,
                "dev_purged_target_overlap": split.dev_purged_target_overlap,
                "dev_purged_label_availability": split.dev_purged_label_availability,
                "class_counts": {
                    "train": train_counts,
                    "dev": _class_counts(split.dev_rows),
                    "eval": _class_counts(split.eval_rows),
                },
            },
            "boundaries": {
                "train_date_range": [split.train_dates[0].isoformat(), split.train_dates[-1].isoformat()],
                "dev_date_range": [split.dev_dates[0].isoformat(), split.dev_dates[-1].isoformat()],
                "eval_date_range": [split.eval_dates[0].isoformat(), split.eval_dates[-1].isoformat()],
                "horizon_purged_dates_train_dev": [d.isoformat() for d in split.horizon_purged_dates_train_dev],
                "horizon_purged_dates_dev_eval": [d.isoformat() for d in split.horizon_purged_dates_dev_eval],
                "train_max_label_available_utc": best_candidate_model["trained_max_label_available_utc"],
                "dev_min_prediction_cutoff_utc": min(
                    r.prediction_cutoff_utc for r in split.dev_rows
                ).isoformat().replace("+00:00", "Z"),
                "dev_max_label_available_utc": max(
                    r.label_available_utc for r in split.dev_rows
                ).isoformat().replace("+00:00", "Z"),
                "eval_min_prediction_cutoff_utc": min(
                    r.prediction_cutoff_utc for r in split.eval_rows
                ).isoformat().replace("+00:00", "Z"),
                "previously_viewed_max_date": prev_viewed_str,
                "previously_viewed_dates_count": split.previously_viewed_dates_count,
                "unseen_dates_count": split.unseen_dates_count,
                "evaluation_independence_status": split.evaluation_independence_status,
            },
            "candidate": {
                "model_family": best_candidate_model["model_family"],
                "poly_degree": best_candidate_model["poly_degree"],
                "selected_c": best_candidate_model["c_value"],
                "artifact_sha256": candidate_model_sha256,
                "dev_trials": dev_trials,
                "eval_metrics": candidate_metrics,
            },
            "incumbent": {
                "source": incumbent_source,
                "version": incumbent_version,
                "artifact_sha256": incumbent_artifact_sha256,
                "model_family": incumbent_model["model_family"],
                "trained_end_date": incumbent_model["trained_end_date"],
                "viewed_max_prediction_date": incumbent_model["viewed_max_prediction_date"],
                "eval_metrics": incumbent_metrics,
            },
            "baseline": {
                "type": "train_class_frequency_and_majority",
                "train_class_frequencies": {
                    cls: float(prior_probs[i]) for i, cls in enumerate(FIXED_CLASSES)
                },
                "majority_class": majority_class,
                "eval_metrics": baseline_metrics,
            },
            "acceptance": {
                "criteria": dict(criteria),
                "log_loss_improvement": float(log_loss_improvement),
                "balanced_accuracy_delta": float(bal_acc_delta),
                "accuracy_delta": float(acc_delta),
                "passes_primary": passes_primary,
                "passes_baseline": passes_baseline,
                "passes_balanced_accuracy": passes_bal_acc,
                "passes_accuracy": passes_acc,
                "accepted_synthetic_only": accepted,
            },
            "active_incumbent_after_run": new_incumbent_ref if accepted else active_inc_ref,
            "created_at_utc": _utc_now_iso(),
        }

        committed_template = {
            "schema_version": "v10.commit.v1",
            "commit_seq": commit_seq,
            "version": dataset.version,
            "status": "COMPLETED",
            "decision": decision,
            "manifest_sha256": dataset.manifest_sha256,
            "csv_sha256": dataset.csv_sha256,
            "dataset_fingerprint": dataset.dataset_fingerprint,
            "as_of_utc": dataset.as_of_utc_str,
            "max_prediction_date": max_pred_date_str,
            "row_count": len(dataset.rows),
            "ledger_entry": {
                "version": dataset.version,
                "status": "COMPLETED",
                "decision": decision,
                "csv_sha256": dataset.csv_sha256,
                "manifest_sha256": dataset.manifest_sha256,
                "dataset_fingerprint": dataset.dataset_fingerprint,
                "row_count": len(dataset.rows),
                "added_row_count": added_row_count,
                "commit_seq": commit_seq,
                "promoted_to_official": False,
            },
            "new_viewed_max_prediction_date": split.eval_dates[-1].isoformat(),
            "new_viewed_eval_window": eval_window,
            "new_active_incumbent": new_incumbent_ref,
            **({"candidate_tpe": True} if candidate_tpe else {}),
            "updates_active_incumbent": accepted,
            "updates_latest_data_version": True,
        }

        _publish_run_atomically(
            output_dir=output_dir,
            ledger=ledger,
            version=dataset.version,
            files_to_write={
                "manifest_snapshot.json": manifest_snapshot_payload,
                "row_index.json": row_index_payload,
                **snapshots,
                "candidate_model.json": candidate_model_bytes,
                "report.json": _canonical_json_bytes(report),
            },
            committed_template=committed_template,
            fail_point=fail_point,
        )
        if candidate_tpe:
            return pipeline.finish(output_dir, dataset, split, ledger, passes_schedule)
        return report


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Isolated synthetic-only v10 scheduled retraining runner."
    )
    parser.add_argument("--candidate-tpe", action="store_true",
                        help="Run one-shot synthetic TPE gate without updating the incumbent.")
    parser.add_argument("--config", type=Path, help="Path to fixed JSON retraining config.")
    parser.add_argument("--manifest", type=Path, help="Path to provisional synthetic dataset manifest JSON.")
    parser.add_argument("--output-dir", type=Path, required=True, help="Dedicated isolated output directory.")
    parser.add_argument(
        "--enable-synthetic-retraining",
        action="store_true",
        help="Explicit runtime opt-in required to execute synthetic retraining.",
    )
    parser.add_argument(
        "--synthetic-only",
        action="store_true",
        help="Explicit runtime acknowledgement that only synthetic data is allowed.",
    )
    parser.add_argument(
        "--recover-only",
        action="store_true",
        help="Only acquire lock and reconcile committed artifacts with ledger.json.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    try:
        if args.recover_only:
            res = recover_output_directory(args.output_dir)
        else:
            if args.config is None or args.manifest is None:
                raise ContractViolationError("--config and --manifest are required unless --recover-only is set.")
            res = run_scheduled_retraining(
                manifest_path=args.manifest,
                config_path=args.config,
                output_dir=args.output_dir,
                runtime_enable_synthetic=bool(args.enable_synthetic_retraining),
                runtime_synthetic_only=bool(args.synthetic_only),
                candidate_tpe=args.candidate_tpe,
            )
        sys.stdout.write(json.dumps(res, sort_keys=True) + "\n")
        return 0
    except RetrainingError as exc:
        sys.stderr.write(
            json.dumps({"error_type": type(exc).__name__, "message": str(exc)}, sort_keys=True) + "\n"
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
