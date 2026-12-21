from __future__ import annotations

import argparse
import contextlib
import decimal
import errno
import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
import subprocess
import sys
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterator, NoReturn

CATALOG_FORMAT = "jquants_incremental_catalog_v1"
VERSIONS_DIR_NAME = "jquants_incremental_versions"
SNAPSHOT_PREFIX = "jquants_history_"

EXPECTED_STATUS = "COMPLETE"
EXPECTED_SOURCE_API = "https://api.jquants.com/v2/equities/bars/daily"
EXPECTED_SOURCE_SPEC = "https://jpx-jquants.com/ja/spec/eq-bars-daily"
EXPECTED_USAGE = "USER_PERSONAL_PRIVATE_ONLY; NO_ACADEMIC_THIRD_PARTY_COMMERCIAL"
EXPECTED_CODE_USAGE = "OWN_RESEARCH_MATERIAL_ONLY"
EXPECTED_DELETION_OBLIGATION = "DELETE_RESEARCH_DATA_ON_CONTRACT_TERMINATION"
EXPECTED_QUALIFICATION = "PENDING_SEPARATE_REVIEW"

REQUIRED_MANIFEST_KEYS = frozenset(
    {
        "status",
        "rights_verified",
        "pit_verified",
        "forward_eligible",
        "live_forward_eligible",
        "source_api",
        "source_spec",
        "retrieved_at",
        "usage",
        "code_usage",
        "deletion_obligation",
        "qualification",
        "available_at",
        "start",
        "end",
        "expected_sessions",
        "files",
        "sources",
        "diagnostics",
    }
)

EXACT_ROW_KEYS = frozenset(
    {"Code", "Date", "O", "H", "L", "C", "Vo", "AdjFactor", "ExRT"}
)
EXACT_SOURCE_ENTRY_KEYS = frozenset({"response_body_sha256", "retrieved_at"})
EXACT_CATALOG_TOP_KEYS = frozenset(
    {
        "catalog_format",
        "version",
        "previous_version",
        "previous_version_sha256",
        "state_sha256",
        "state",
    }
)
EXACT_STATE_KEYS = frozenset(
    {
        "codes",
        "expected_sessions",
        "rights_verified",
        "pit_verified",
        "forward_eligible",
        "live_forward_eligible",
        "qualification",
        "usage",
        "code_usage",
        "deletion_obligation",
        "source_api",
        "source_spec",
        "available_at",
        "has_non_unit_adj_factor",
        "row_count",
        "snapshots",
        "row_provenance",
    }
)

_CODE_RE = re.compile(r"^[0-9][0-9A-Z]{3}[0-9]$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_VERSION_FILE_RE = re.compile(r"^v([0-9]{6})\.json$")
_ERROR_CODE_RE = re.compile(r"^[a-z0-9_]+$")
_MAX_DECIMAL_ABS_EXPONENT = 30
_MAX_DECIMAL_DIGITS = 38


class DatasetError(Exception):
    """Dataset error carrying only a fixed error code (never paths or raw data)."""

    def __init__(self, code: str) -> None:
        if not isinstance(code, str) or not _ERROR_CODE_RE.fullmatch(code):
            code = "internal_error"
        self.code = code
        super().__init__(code)


class DatasetValidationError(DatasetError):
    pass


class DatasetLockError(DatasetError):
    pass


class DatasetNotFoundError(DatasetError):
    pass


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical_json_bytes(obj: Any) -> bytes:
    return (
        json.dumps(
            obj,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        )
        + "\n"
    ).encode("utf-8")


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise DatasetValidationError("duplicate_json_key")
        obj[key] = value
    return obj


def _reject_json_constant(_token: str) -> Any:
    raise DatasetValidationError("invalid_json_constant")


def _loads_strict_json(raw: bytes, *, parse_float_decimal: bool = False) -> Any:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise DatasetValidationError("invalid_utf8") from exc
    kwargs: dict[str, Any] = {
        "object_pairs_hook": _reject_duplicate_keys,
        "parse_constant": _reject_json_constant,
    }
    if parse_float_decimal:
        kwargs["parse_float"] = Decimal
    try:
        return json.loads(text, **kwargs)
    except DatasetValidationError:
        raise
    except Exception as exc:
        raise DatasetValidationError("invalid_json") from exc


def _validate_safe_entry_name(name: str) -> None:
    if (
        not isinstance(name, str)
        or not name
        or name in {".", ".."}
        or "/" in name
        or "\x00" in name
    ):
        raise DatasetValidationError("invalid_entry_name")


def _validate_code(value: Any) -> str:
    if not isinstance(value, str) or not _CODE_RE.fullmatch(value):
        raise DatasetValidationError("invalid_code")
    return value


def _validate_date_str(value: Any) -> str:
    if not isinstance(value, str) or not _DATE_RE.fullmatch(value):
        raise DatasetValidationError("invalid_date")
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise DatasetValidationError("invalid_date") from exc
    return value


def _validate_sha256_str(value: Any, error_code: str = "invalid_sha256") -> str:
    if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
        raise DatasetValidationError(error_code)
    return value


def _validate_aware_not_future_timestamp(value: Any, now_utc: datetime) -> str:
    if not isinstance(value, str) or not value:
        raise DatasetValidationError("invalid_timestamp")
    try:
        dt = datetime.fromisoformat(value)
    except ValueError as exc:
        raise DatasetValidationError("invalid_timestamp") from exc
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise DatasetValidationError("naive_timestamp_rejected")
    if dt.astimezone(timezone.utc) > now_utc:
        raise DatasetValidationError("future_timestamp_rejected")
    return value


def _normalize_codes_arg(codes: list[str]) -> list[str]:
    if not isinstance(codes, list) or not codes:
        raise DatasetValidationError("invalid_codes_argument")
    validated = [_validate_code(c) for c in codes]
    if len(set(validated)) != len(validated):
        raise DatasetValidationError("duplicate_codes_argument")
    return sorted(validated)


def _normalize_sessions_arg(expected_sessions: list[str]) -> list[str]:
    if not isinstance(expected_sessions, list) or not expected_sessions:
        raise DatasetValidationError("invalid_sessions_argument")
    validated = [_validate_date_str(s) for s in expected_sessions]
    if len(set(validated)) != len(validated):
        raise DatasetValidationError("duplicate_sessions_argument")
    return sorted(validated)


def _normalize_decimal(value: Decimal) -> Decimal:
    if not value.is_finite():
        raise DatasetValidationError("non_finite_number")
    if value == 0:
        return Decimal(0)
    tup = value.as_tuple()
    if len(tup.digits) > _MAX_DECIMAL_DIGITS or abs(value.adjusted()) > _MAX_DECIMAL_ABS_EXPONENT:
        raise DatasetValidationError("number_out_of_range")
    with decimal.localcontext() as ctx:
        ctx.prec = 64
        norm = value.normalize()
        _, _, exp = norm.as_tuple()
        if isinstance(exp, int) and exp > 0:
            return norm.quantize(Decimal(1))
        return norm


def _format_normalized_decimal(value: Decimal) -> str:
    norm = _normalize_decimal(value)
    if norm == 0:
        return "0"
    return format(norm, "f")


def _parse_numeric_decimal(raw: Any, *, allow_zero: bool, error_code: str) -> Decimal:
    if isinstance(raw, bool):
        raise DatasetValidationError(error_code)
    if isinstance(raw, int):
        dec = Decimal(raw)
    elif isinstance(raw, Decimal):
        dec = raw
    else:
        raise DatasetValidationError(error_code)
    norm = _normalize_decimal(dec)
    if allow_zero:
        if norm < 0:
            raise DatasetValidationError(error_code)
    else:
        if norm <= 0:
            raise DatasetValidationError(error_code)
    return norm


def _parse_exrt(raw: Any) -> tuple[tuple[str, Any], Any]:
    if raw is None:
        return ("null", None), None
    if isinstance(raw, bool):
        return ("bool", raw), raw
    if isinstance(raw, int):
        return ("int", raw), raw
    if isinstance(raw, Decimal):
        norm = _normalize_decimal(raw)
        return ("float", _format_normalized_decimal(norm)), norm
    if isinstance(raw, str):
        return ("str", raw), raw
    raise DatasetValidationError("invalid_exrt_type")


def _is_pending_snapshot_name(name: str) -> bool:
    suffix = name.removeprefix(SNAPSHOT_PREFIX).lower()
    tokens = [tok for tok in re.split(r"[._-]+", suffix) if tok]
    return "pending" in tokens


def _check_dir_stat(st: os.stat_result, *, require_writable: bool = False) -> None:
    if not stat.S_ISDIR(st.st_mode):
        raise DatasetValidationError("not_a_directory")
    if st.st_uid != os.geteuid():
        raise DatasetValidationError("unsafe_directory_owner")
    if (st.st_mode & 0o077) != 0:
        raise DatasetValidationError("unsafe_directory_permissions")
    needed = 0o700 if require_writable else 0o500
    if (st.st_mode & needed) != needed:
        raise DatasetValidationError("insufficient_directory_permissions")


def _check_file_stat(st: os.stat_result) -> None:
    if not stat.S_ISREG(st.st_mode):
        raise DatasetValidationError("not_a_regular_file")
    if st.st_uid != os.geteuid():
        raise DatasetValidationError("unsafe_file_owner")
    if (st.st_mode & 0o177) != 0:
        raise DatasetValidationError("unsafe_file_permissions")
    if (st.st_mode & 0o400) != 0o400:
        raise DatasetValidationError("unreadable_file")


def _open_root_dir(root: Path, *, require_writable: bool) -> int:
    if not isinstance(root, Path):
        raise DatasetValidationError("invalid_root_type")
    try:
        lst = os.lstat(root)
    except FileNotFoundError as exc:
        raise DatasetNotFoundError("root_not_found") from exc
    except OSError as exc:
        raise DatasetValidationError("root_stat_failed") from exc
    if stat.S_ISLNK(lst.st_mode):
        raise DatasetValidationError("root_is_symlink")
    if not stat.S_ISDIR(lst.st_mode):
        raise DatasetValidationError("root_not_directory")
    try:
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise DatasetValidationError("root_is_symlink") from exc
        raise DatasetValidationError("root_open_failed") from exc
    try:
        st = os.fstat(fd)
        _check_dir_stat(st, require_writable=require_writable)
    except Exception:
        os.close(fd)
        raise
    return fd


def _open_sub_dir(parent_fd: int, name: str, *, require_writable: bool = False) -> int:
    _validate_safe_entry_name(name)
    try:
        lst = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError as exc:
        raise DatasetNotFoundError("directory_not_found") from exc
    except OSError as exc:
        raise DatasetValidationError("directory_stat_failed") from exc
    if stat.S_ISLNK(lst.st_mode):
        raise DatasetValidationError("symlink_rejected")
    if not stat.S_ISDIR(lst.st_mode):
        raise DatasetValidationError("not_a_directory")
    try:
        fd = os.open(
            name,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
            dir_fd=parent_fd,
        )
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise DatasetValidationError("symlink_rejected") from exc
        if exc.errno == errno.ENOTDIR:
            raise DatasetValidationError("not_a_directory") from exc
        if exc.errno == errno.ENOENT:
            raise DatasetNotFoundError("directory_not_found") from exc
        raise DatasetValidationError("directory_open_failed") from exc
    try:
        st = os.fstat(fd)
        _check_dir_stat(st, require_writable=require_writable)
    except Exception:
        os.close(fd)
        raise
    return fd


def _read_regular_file(parent_fd: int, name: str) -> bytes:
    _validate_safe_entry_name(name)
    try:
        lst = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError as exc:
        raise DatasetNotFoundError("file_not_found") from exc
    except OSError as exc:
        raise DatasetValidationError("file_stat_failed") from exc
    if stat.S_ISLNK(lst.st_mode):
        raise DatasetValidationError("symlink_rejected")
    if not stat.S_ISREG(lst.st_mode):
        raise DatasetValidationError("not_a_regular_file")
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent_fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise DatasetValidationError("symlink_rejected") from exc
        if exc.errno == errno.ENOENT:
            raise DatasetNotFoundError("file_not_found") from exc
        raise DatasetValidationError("file_open_failed") from exc
    try:
        st = os.fstat(fd)
        _check_file_stat(st)
    except Exception:
        os.close(fd)
        raise
    with os.fdopen(fd, "rb") as fh:
        return fh.read()


@contextlib.contextmanager
def _locked_root(root: Path, *, exclusive: bool) -> Iterator[int]:
    root_fd = _open_root_dir(root, require_writable=exclusive)
    lock_op = (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB
    locked = False
    try:
        try:
            fcntl.flock(root_fd, lock_op)
            locked = True
        except BlockingIOError as exc:
            raise DatasetLockError("root_lock_unavailable") from exc
        except OSError as exc:
            raise DatasetLockError("root_lock_failed") from exc
        yield root_fd
    finally:
        if locked:
            try:
                fcntl.flock(root_fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(root_fd)


def _validate_qualification_fields(mapping: dict[str, Any]) -> None:
    for flag in (
        "rights_verified",
        "pit_verified",
        "forward_eligible",
        "live_forward_eligible",
    ):
        if type(mapping.get(flag)) is not bool or mapping[flag] is not False:
            raise DatasetValidationError("invalid_qualification_flag")
    if mapping.get("source_api") != EXPECTED_SOURCE_API:
        raise DatasetValidationError("invalid_source_api")
    if mapping.get("source_spec") != EXPECTED_SOURCE_SPEC:
        raise DatasetValidationError("invalid_source_spec")
    if mapping.get("usage") != EXPECTED_USAGE:
        raise DatasetValidationError("invalid_usage_policy")
    if mapping.get("code_usage") != EXPECTED_CODE_USAGE:
        raise DatasetValidationError("invalid_code_usage_policy")
    if mapping.get("deletion_obligation") != EXPECTED_DELETION_OBLIGATION:
        raise DatasetValidationError("invalid_deletion_obligation")
    if mapping.get("qualification") != EXPECTED_QUALIFICATION:
        raise DatasetValidationError("invalid_qualification_status")
    if mapping.get("available_at") is not None:
        raise DatasetValidationError("invalid_available_at")


def _validate_snapshot_manifest(manifest: Any, now_utc: datetime) -> dict[str, Any]:
    if not isinstance(manifest, dict):
        raise DatasetValidationError("invalid_manifest_type")
    if not REQUIRED_MANIFEST_KEYS.issubset(manifest.keys()):
        raise DatasetValidationError("missing_manifest_keys")
    if manifest["status"] != EXPECTED_STATUS:
        raise DatasetValidationError("invalid_manifest_status")
    _validate_qualification_fields(manifest)
    _validate_aware_not_future_timestamp(manifest["retrieved_at"], now_utc)

    start_str = _validate_date_str(manifest["start"])
    end_str = _validate_date_str(manifest["end"])
    if start_str > end_str:
        raise DatasetValidationError("invalid_manifest_date_range")

    raw_sessions = manifest["expected_sessions"]
    if not isinstance(raw_sessions, list) or not raw_sessions:
        raise DatasetValidationError("invalid_manifest_sessions")
    sessions = [_validate_date_str(s) for s in raw_sessions]
    if sessions != sorted(set(sessions)):
        raise DatasetValidationError("unsorted_or_duplicate_manifest_sessions")
    if sessions[0] < start_str or sessions[-1] > end_str:
        raise DatasetValidationError("manifest_sessions_out_of_range")

    raw_files = manifest["files"]
    if not isinstance(raw_files, dict) or not raw_files:
        raise DatasetValidationError("invalid_manifest_files")
    validated_files: dict[str, str] = {}
    file_codes: set[str] = set()
    for fname, digest in raw_files.items():
        if not isinstance(fname, str) or not fname.endswith(".json"):
            raise DatasetValidationError("invalid_manifest_filename")
        _validate_safe_entry_name(fname)
        code = _validate_code(fname[:-5])
        validated_files[fname] = _validate_sha256_str(digest, "invalid_file_sha256")
        file_codes.add(code)

    raw_sources = manifest["sources"]
    if not isinstance(raw_sources, dict) or not raw_sources:
        raise DatasetValidationError("invalid_manifest_sources")
    source_codes: set[str] = set()
    for code_key, entries in raw_sources.items():
        code = _validate_code(code_key)
        source_codes.add(code)
        if not isinstance(entries, list) or not entries:
            raise DatasetValidationError("invalid_manifest_source_entries")
        for entry in entries:
            if not isinstance(entry, dict) or set(entry.keys()) != EXACT_SOURCE_ENTRY_KEYS:
                raise DatasetValidationError("invalid_manifest_source_entry")
            _validate_sha256_str(entry["response_body_sha256"], "invalid_source_sha256")
            _validate_aware_not_future_timestamp(entry["retrieved_at"], now_utc)
    if source_codes != file_codes:
        raise DatasetValidationError("manifest_sources_files_mismatch")

    if not isinstance(manifest["diagnostics"], dict):
        raise DatasetValidationError("invalid_manifest_diagnostics")

    return {
        "expected_sessions": sessions,
        "files": dict(sorted(validated_files.items())),
    }


def _parse_bar_row(
    raw_row: Any,
    *,
    expected_code: str,
    allowed_sessions: set[str],
) -> dict[str, Any]:
    if not isinstance(raw_row, dict) or set(raw_row.keys()) != EXACT_ROW_KEYS:
        raise DatasetValidationError("invalid_row_schema")
    code = _validate_code(raw_row["Code"])
    if code != expected_code:
        raise DatasetValidationError("row_code_mismatch")
    row_date = _validate_date_str(raw_row["Date"])
    if row_date not in allowed_sessions:
        raise DatasetValidationError("row_date_not_in_manifest")

    o_val = _parse_numeric_decimal(raw_row["O"], allow_zero=False, error_code="invalid_ohlc")
    h_val = _parse_numeric_decimal(raw_row["H"], allow_zero=False, error_code="invalid_ohlc")
    l_val = _parse_numeric_decimal(raw_row["L"], allow_zero=False, error_code="invalid_ohlc")
    c_val = _parse_numeric_decimal(raw_row["C"], allow_zero=False, error_code="invalid_ohlc")
    if l_val > h_val or o_val < l_val or o_val > h_val or c_val < l_val or c_val > h_val:
        raise DatasetValidationError("inconsistent_ohlc")

    vo_val = _parse_numeric_decimal(raw_row["Vo"], allow_zero=True, error_code="invalid_volume")
    adj_val = _parse_numeric_decimal(
        raw_row["AdjFactor"], allow_zero=False, error_code="invalid_adj_factor"
    )
    exrt_key, exrt_val = _parse_exrt(raw_row["ExRT"])

    value_key = (
        _format_normalized_decimal(o_val),
        _format_normalized_decimal(h_val),
        _format_normalized_decimal(l_val),
        _format_normalized_decimal(c_val),
        _format_normalized_decimal(vo_val),
        _format_normalized_decimal(adj_val),
        exrt_key,
    )
    return {
        "Code": code,
        "Date": row_date,
        "O": o_val,
        "H": h_val,
        "L": l_val,
        "C": c_val,
        "Vo": vo_val,
        "AdjFactor": adj_val,
        "ExRT": exrt_val,
        "_value_key": value_key,
    }


def _inspect_snapshot(root_fd: int, snap_name: str, now_utc: datetime) -> dict[str, Any]:
    snap_fd = _open_sub_dir(root_fd, snap_name, require_writable=False)
    try:
        entries = set(os.listdir(snap_fd))
        if "manifest.json" not in entries:
            raise DatasetValidationError("missing_snapshot_manifest")
        manifest_bytes = _read_regular_file(snap_fd, "manifest.json")
        manifest_sha = _sha256_hex(manifest_bytes)
        manifest_obj = _loads_strict_json(manifest_bytes, parse_float_decimal=False)
        parsed_manifest = _validate_snapshot_manifest(manifest_obj, now_utc)

        expected_entries = {"manifest.json"} | set(parsed_manifest["files"].keys())
        if entries != expected_entries:
            raise DatasetValidationError("unexpected_snapshot_entries")

        manifest_sessions = parsed_manifest["expected_sessions"]
        manifest_sessions_set = set(manifest_sessions)
        rows_by_key: dict[tuple[str, str], dict[str, Any]] = {}

        for fname, expected_file_sha in parsed_manifest["files"].items():
            raw_file = _read_regular_file(snap_fd, fname)
            actual_file_sha = _sha256_hex(raw_file)
            if actual_file_sha != expected_file_sha:
                raise DatasetValidationError("file_sha256_mismatch")
            parsed_rows = _loads_strict_json(raw_file, parse_float_decimal=True)
            if not isinstance(parsed_rows, list):
                raise DatasetValidationError("invalid_bar_file_type")
            code = fname[:-5]
            seen_dates: set[str] = set()
            for raw_row in parsed_rows:
                row = _parse_bar_row(
                    raw_row,
                    expected_code=code,
                    allowed_sessions=manifest_sessions_set,
                )
                row_date = row["Date"]
                if row_date in seen_dates:
                    raise DatasetValidationError("duplicate_date_in_file")
                seen_dates.add(row_date)
                row["_provenance"] = {
                    "snapshot": snap_name,
                    "manifest_sha256": manifest_sha,
                    "file": fname,
                    "file_sha256": actual_file_sha,
                }
                rows_by_key[(code, row_date)] = row
            if seen_dates != manifest_sessions_set:
                raise DatasetValidationError("file_sessions_manifest_mismatch")

        return {
            "name": snap_name,
            "manifest_sha256": manifest_sha,
            "files": parsed_manifest["files"],
            "expected_sessions": manifest_sessions,
            "rows": rows_by_key,
        }
    finally:
        os.close(snap_fd)


def _discover_completed_snapshot_names(root_fd: int) -> list[str]:
    names: list[str] = []
    for entry in sorted(os.listdir(root_fd)):
        if not entry.startswith(SNAPSHOT_PREFIX):
            continue
        if _is_pending_snapshot_name(entry):
            continue
        names.append(entry)
    return names


def _verify_snapshots_unchanged(
    root_fd: int, expected_snapshots: list[dict[str, Any]]
) -> None:
    current_names = _discover_completed_snapshot_names(root_fd)
    expected_names = [snap["name"] for snap in expected_snapshots]
    if current_names != expected_names:
        raise DatasetValidationError("input_modified_during_update")
    for snap in expected_snapshots:
        snap_fd = _open_sub_dir(root_fd, snap["name"], require_writable=False)
        try:
            entries = set(os.listdir(snap_fd))
            expected_entries = {"manifest.json"} | set(snap["files"].keys())
            if entries != expected_entries:
                raise DatasetValidationError("input_modified_during_update")
            manifest_bytes = _read_regular_file(snap_fd, "manifest.json")
            if _sha256_hex(manifest_bytes) != snap["manifest_sha256"]:
                raise DatasetValidationError("input_modified_during_update")
            for fname, expected_sha in snap["files"].items():
                file_bytes = _read_regular_file(snap_fd, fname)
                if _sha256_hex(file_bytes) != expected_sha:
                    raise DatasetValidationError("input_modified_during_update")
        finally:
            os.close(snap_fd)


def _validate_catalog_state(state: Any) -> dict[str, Any]:
    if not isinstance(state, dict) or set(state.keys()) != EXACT_STATE_KEYS:
        raise DatasetValidationError("invalid_catalog_state_schema")
    _validate_qualification_fields(state)
    if type(state["has_non_unit_adj_factor"]) is not bool:
        raise DatasetValidationError("invalid_catalog_state_schema")
    codes = _normalize_codes_arg(state["codes"])
    if codes != state["codes"]:
        raise DatasetValidationError("non_canonical_catalog_codes")
    sessions = _normalize_sessions_arg(state["expected_sessions"])
    if sessions != state["expected_sessions"]:
        raise DatasetValidationError("non_canonical_catalog_sessions")
    if type(state["row_count"]) is not int or state["row_count"] != len(codes) * len(sessions):
        raise DatasetValidationError("invalid_catalog_row_count")

    snapshots = state["snapshots"]
    if not isinstance(snapshots, list) or not snapshots:
        raise DatasetValidationError("invalid_catalog_snapshots")
    seen_snaps: list[str] = []
    for snap in snapshots:
        if not isinstance(snap, dict) or set(snap.keys()) != {
            "name",
            "manifest_sha256",
            "files",
            "expected_sessions",
        }:
            raise DatasetValidationError("invalid_catalog_snapshot_entry")
        name = snap["name"]
        if (
            not isinstance(name, str)
            or not name.startswith(SNAPSHOT_PREFIX)
            or _is_pending_snapshot_name(name)
        ):
            raise DatasetValidationError("invalid_catalog_snapshot_name")
        _validate_safe_entry_name(name)
        seen_snaps.append(name)
        _validate_sha256_str(snap["manifest_sha256"], "invalid_catalog_manifest_sha")
        snap_files = snap["files"]
        if not isinstance(snap_files, dict) or not snap_files:
            raise DatasetValidationError("invalid_catalog_snapshot_files")
        for fname, fsha in snap_files.items():
            if not isinstance(fname, str) or not fname.endswith(".json"):
                raise DatasetValidationError("invalid_catalog_filename")
            _validate_safe_entry_name(fname)
            _validate_code(fname[:-5])
            _validate_sha256_str(fsha, "invalid_catalog_file_sha")
        snap_sessions = _normalize_sessions_arg(snap["expected_sessions"])
        if snap_sessions != snap["expected_sessions"]:
            raise DatasetValidationError("non_canonical_catalog_sessions")
    if seen_snaps != sorted(set(seen_snaps)):
        raise DatasetValidationError("non_canonical_catalog_snapshots")

    row_prov = state["row_provenance"]
    if not isinstance(row_prov, list) or len(row_prov) != state["row_count"]:
        raise DatasetValidationError("invalid_catalog_provenance")
    expected_pairs = [(c, s) for c in codes for s in sessions]
    actual_pairs: list[tuple[str, str]] = []
    for entry in row_prov:
        if not isinstance(entry, dict) or set(entry.keys()) != {"code", "date", "sources"}:
            raise DatasetValidationError("invalid_catalog_provenance_entry")
        c = _validate_code(entry["code"])
        d = _validate_date_str(entry["date"])
        actual_pairs.append((c, d))
        srcs = entry["sources"]
        if not isinstance(srcs, list) or not srcs:
            raise DatasetValidationError("invalid_catalog_provenance_sources")
        src_keys: list[tuple[str, str, str, str]] = []
        for src in srcs:
            if not isinstance(src, dict) or set(src.keys()) != {
                "snapshot",
                "manifest_sha256",
                "file",
                "file_sha256",
            }:
                raise DatasetValidationError("invalid_catalog_provenance_source")
            _validate_safe_entry_name(src["snapshot"])
            _validate_sha256_str(src["manifest_sha256"], "invalid_catalog_manifest_sha")
            _validate_safe_entry_name(src["file"])
            _validate_sha256_str(src["file_sha256"], "invalid_catalog_file_sha")
            src_keys.append(
                (src["snapshot"], src["manifest_sha256"], src["file"], src["file_sha256"])
            )
        if src_keys != sorted(set(src_keys)):
            raise DatasetValidationError("non_canonical_catalog_provenance")
    if actual_pairs != expected_pairs:
        raise DatasetValidationError("invalid_catalog_provenance_coverage")
    return state


def _read_and_validate_version_chain(root_fd: int) -> dict[str, Any] | None:
    try:
        versions_fd = _open_sub_dir(root_fd, VERSIONS_DIR_NAME, require_writable=False)
    except DatasetNotFoundError:
        return None
    try:
        entries = sorted(os.listdir(versions_fd))
        if not entries:
            return None
        parsed_versions: list[tuple[int, str]] = []
        for name in entries:
            match = _VERSION_FILE_RE.fullmatch(name)
            if match is None:
                raise DatasetValidationError("unexpected_versions_dir_entry")
            parsed_versions.append((int(match.group(1)), name))
        parsed_versions.sort(key=lambda item: item[0])
        expected_nums = list(range(1, len(parsed_versions) + 1))
        if [num for num, _ in parsed_versions] != expected_nums:
            raise DatasetValidationError("non_contiguous_catalog_versions")

        prev_sha: str | None = None
        latest_record: dict[str, Any] | None = None
        for num, fname in parsed_versions:
            raw = _read_regular_file(versions_fd, fname)
            file_sha = _sha256_hex(raw)
            doc = _loads_strict_json(raw, parse_float_decimal=False)
            if not isinstance(doc, dict) or set(doc.keys()) != EXACT_CATALOG_TOP_KEYS:
                raise DatasetValidationError("invalid_catalog_schema")
            if doc["catalog_format"] != CATALOG_FORMAT:
                raise DatasetValidationError("invalid_catalog_format")
            if type(doc["version"]) is not int or doc["version"] != num:
                raise DatasetValidationError("invalid_catalog_version_number")
            if num == 1:
                if doc["previous_version"] is not None or doc["previous_version_sha256"] is not None:
                    raise DatasetValidationError("invalid_initial_catalog_link")
            else:
                if (
                    type(doc["previous_version"]) is not int
                    or doc["previous_version"] != num - 1
                    or doc["previous_version_sha256"] != prev_sha
                ):
                    raise DatasetValidationError("broken_catalog_version_chain")
            state = _validate_catalog_state(doc["state"])
            computed_state_sha = _sha256_hex(_canonical_json_bytes(state))
            if doc["state_sha256"] != computed_state_sha:
                raise DatasetValidationError("catalog_state_sha256_mismatch")
            if raw != _canonical_json_bytes(doc):
                raise DatasetValidationError("non_canonical_catalog_file")
            prev_sha = file_sha
            latest_record = {
                "version": num,
                "version_sha256": file_sha,
                "state_sha256": computed_state_sha,
                "state": state,
            }
        return latest_record
    finally:
        os.close(versions_fd)


def _merge_snapshots(
    snapshots: list[dict[str, Any]],
    *,
    codes: list[str],
    expected_sessions: list[str],
) -> tuple[dict[tuple[str, str], dict[str, Any]], dict[tuple[str, str], list[dict[str, str]]]]:
    all_rows: dict[tuple[str, str], dict[str, Any]] = {}
    all_prov: dict[tuple[str, str], list[dict[str, str]]] = {}
    for snap in snapshots:
        for key, row in snap["rows"].items():
            prov = row["_provenance"]
            if key in all_rows:
                if all_rows[key]["_value_key"] != row["_value_key"]:
                    raise DatasetValidationError("duplicate_row_conflict")
                all_prov[key].append(prov)
            else:
                all_rows[key] = row
                all_prov[key] = [prov]

    selected_rows: dict[tuple[str, str], dict[str, Any]] = {}
    selected_prov: dict[tuple[str, str], list[dict[str, str]]] = {}
    for code in codes:
        for session in expected_sessions:
            key = (code, session)
            if key not in all_rows:
                raise DatasetValidationError("incomplete_coverage")
            selected_rows[key] = all_rows[key]
            selected_prov[key] = sorted(
                all_prov[key],
                key=lambda item: (
                    item["snapshot"],
                    item["manifest_sha256"],
                    item["file"],
                    item["file_sha256"],
                ),
            )
    return selected_rows, selected_prov


def _build_catalog_state(
    snapshots: list[dict[str, Any]],
    *,
    codes: list[str],
    expected_sessions: list[str],
    selected_rows: dict[tuple[str, str], dict[str, Any]],
    selected_prov: dict[tuple[str, str], list[dict[str, str]]],
) -> dict[str, Any]:
    has_non_unit_adj = any(
        row["AdjFactor"] != Decimal(1) for row in selected_rows.values()
    )
    snapshot_records = [
        {
            "name": snap["name"],
            "manifest_sha256": snap["manifest_sha256"],
            "files": dict(sorted(snap["files"].items())),
            "expected_sessions": list(snap["expected_sessions"]),
        }
        for snap in snapshots
    ]
    row_provenance = [
        {
            "code": code,
            "date": session,
            "sources": selected_prov[(code, session)],
        }
        for code in codes
        for session in expected_sessions
    ]
    return {
        "codes": list(codes),
        "expected_sessions": list(expected_sessions),
        "rights_verified": False,
        "pit_verified": False,
        "forward_eligible": False,
        "live_forward_eligible": False,
        "qualification": EXPECTED_QUALIFICATION,
        "usage": EXPECTED_USAGE,
        "code_usage": EXPECTED_CODE_USAGE,
        "deletion_obligation": EXPECTED_DELETION_OBLIGATION,
        "source_api": EXPECTED_SOURCE_API,
        "source_spec": EXPECTED_SOURCE_SPEC,
        "available_at": None,
        "has_non_unit_adj_factor": has_non_unit_adj,
        "row_count": len(row_provenance),
        "snapshots": snapshot_records,
        "row_provenance": row_provenance,
    }


def _verify_previous_catalog_preserved(
    prev_state: dict[str, Any],
    *,
    new_codes: list[str],
    new_sessions: list[str],
    current_snapshots: list[dict[str, Any]],
) -> None:
    if not set(prev_state["codes"]).issubset(set(new_codes)):
        raise DatasetValidationError("shrink_codes_not_allowed")
    if not set(prev_state["expected_sessions"]).issubset(set(new_sessions)):
        raise DatasetValidationError("shrink_sessions_not_allowed")
    by_name = {snap["name"]: snap for snap in current_snapshots}
    for prev_snap in prev_state["snapshots"]:
        name = prev_snap["name"]
        if name not in by_name:
            raise DatasetValidationError("previous_snapshot_missing")
        cur = by_name[name]
        if (
            cur["manifest_sha256"] != prev_snap["manifest_sha256"]
            or cur["files"] != prev_snap["files"]
            or cur["expected_sessions"] != prev_snap["expected_sessions"]
        ):
            raise DatasetValidationError("previous_snapshot_tampered")


def _publish_version(root_fd: int, version: int, payload_bytes: bytes) -> None:
    created_versions_dir = False
    try:
        versions_fd = _open_sub_dir(root_fd, VERSIONS_DIR_NAME, require_writable=True)
    except DatasetNotFoundError:
        try:
            os.mkdir(VERSIONS_DIR_NAME, 0o700, dir_fd=root_fd)
            created_versions_dir = True
        except FileExistsError:
            pass
        except OSError as exc:
            raise DatasetValidationError("versions_dir_create_failed") from exc
        versions_fd = _open_sub_dir(root_fd, VERSIONS_DIR_NAME, require_writable=True)
        try:
            os.fchmod(versions_fd, 0o700)
        except OSError:
            pass
    try:
        final_name = f"v{version:06d}.json"
        tmp_name = f".tmp.{os.getpid()}.{secrets.token_hex(12)}"
        try:
            tmp_fd = os.open(
                tmp_name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=versions_fd,
            )
        except OSError as exc:
            raise DatasetValidationError("temp_file_create_failed") from exc
        try:
            try:
                os.fchmod(tmp_fd, 0o600)
                view = memoryview(payload_bytes)
                written = 0
                while written < len(view):
                    n = os.write(tmp_fd, view[written:])
                    if n <= 0:
                        raise DatasetValidationError("short_write")
                    written += n
                os.fsync(tmp_fd)
            finally:
                os.close(tmp_fd)
            try:
                os.link(
                    tmp_name,
                    final_name,
                    src_dir_fd=versions_fd,
                    dst_dir_fd=versions_fd,
                )
            except FileExistsError as exc:
                raise DatasetValidationError("version_already_exists") from exc
            except OSError as exc:
                raise DatasetValidationError("version_publish_failed") from exc
        finally:
            try:
                os.unlink(tmp_name, dir_fd=versions_fd)
            except OSError:
                pass
        os.fsync(versions_fd)
        if created_versions_dir:
            os.fsync(root_fd)
    finally:
        os.close(versions_fd)


def _prepare_update_locked(
    root_fd: int,
    *,
    codes: list[str],
    expected_sessions: list[str],
) -> dict[str, Any]:
    now_utc = datetime.now(timezone.utc)
    prev_record = _read_and_validate_version_chain(root_fd)
    snapshot_names = _discover_completed_snapshot_names(root_fd)
    if not snapshot_names:
        raise DatasetValidationError("no_completed_snapshots")
    snapshots = [_inspect_snapshot(root_fd, name, now_utc) for name in snapshot_names]
    if prev_record is not None:
        _verify_previous_catalog_preserved(
            prev_record["state"],
            new_codes=codes,
            new_sessions=expected_sessions,
            current_snapshots=snapshots,
        )
    selected_rows, selected_prov = _merge_snapshots(
        snapshots, codes=codes, expected_sessions=expected_sessions
    )
    new_state = _build_catalog_state(
        snapshots,
        codes=codes,
        expected_sessions=expected_sessions,
        selected_rows=selected_rows,
        selected_prov=selected_prov,
    )
    new_state_sha = _sha256_hex(_canonical_json_bytes(new_state))
    unchanged = (
        prev_record is not None
        and prev_record["state_sha256"] == new_state_sha
        and prev_record["state"] == new_state
    )
    return {
        "prev_record": prev_record,
        "snapshots": snapshots,
        "new_state": new_state,
        "new_state_sha": new_state_sha,
        "unchanged": unchanged,
    }


def _summary_payload(
    *,
    status: str,
    changed: bool,
    version: int,
    version_sha256: str | None,
    state_sha256: str,
    state: dict[str, Any],
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "status": status,
        "changed": changed,
        "version": version,
        "state_sha256": state_sha256,
        "snapshot_count": len(state["snapshots"]),
        "code_count": len(state["codes"]),
        "session_count": len(state["expected_sessions"]),
        "row_count": state["row_count"],
        "has_non_unit_adj_factor": state["has_non_unit_adj_factor"],
        "rights_verified": False,
        "pit_verified": False,
        "forward_eligible": False,
        "live_forward_eligible": False,
        "qualification": EXPECTED_QUALIFICATION,
    }
    if version_sha256 is not None:
        out["version_sha256"] = version_sha256
    return out


def plan(
    root: Path,
    *,
    codes: list[str],
    expected_sessions: list[str],
) -> dict[str, Any]:
    """Read-only dry run validating inputs and reporting whether update would publish."""
    norm_codes = _normalize_codes_arg(codes)
    norm_sessions = _normalize_sessions_arg(expected_sessions)
    with _locked_root(root, exclusive=False) as root_fd:
        prep = _prepare_update_locked(
            root_fd, codes=norm_codes, expected_sessions=norm_sessions
        )
        prev_record = prep["prev_record"]
        if prep["unchanged"]:
            assert prev_record is not None
            return _summary_payload(
                status="PLAN_NO_OP",
                changed=False,
                version=prev_record["version"],
                version_sha256=prev_record["version_sha256"],
                state_sha256=prep["new_state_sha"],
                state=prep["new_state"],
            )
        next_version = 1 if prev_record is None else prev_record["version"] + 1
        return _summary_payload(
            status="PLAN_UPDATE",
            changed=True,
            version=next_version,
            version_sha256=None,
            state_sha256=prep["new_state_sha"],
            state=prep["new_state"],
        )


def update(
    root: Path,
    *,
    codes: list[str],
    expected_sessions: list[str],
) -> dict[str, Any]:
    """Validate all completed snapshots and append an immutable catalog version if changed."""
    norm_codes = _normalize_codes_arg(codes)
    norm_sessions = _normalize_sessions_arg(expected_sessions)
    with _locked_root(root, exclusive=True) as root_fd:
        prep = _prepare_update_locked(
            root_fd, codes=norm_codes, expected_sessions=norm_sessions
        )
        _verify_snapshots_unchanged(root_fd, prep["snapshots"])
        prev_record = prep["prev_record"]
        if prep["unchanged"]:
            assert prev_record is not None
            return _summary_payload(
                status="NO_OP",
                changed=False,
                version=prev_record["version"],
                version_sha256=prev_record["version_sha256"],
                state_sha256=prep["new_state_sha"],
                state=prep["new_state"],
            )
        new_version = 1 if prev_record is None else prev_record["version"] + 1
        catalog_doc = {
            "catalog_format": CATALOG_FORMAT,
            "version": new_version,
            "previous_version": None if prev_record is None else prev_record["version"],
            "previous_version_sha256": (
                None if prev_record is None else prev_record["version_sha256"]
            ),
            "state_sha256": prep["new_state_sha"],
            "state": prep["new_state"],
        }
        payload_bytes = _canonical_json_bytes(catalog_doc)
        version_sha = _sha256_hex(payload_bytes)
        _publish_version(root_fd, new_version, payload_bytes)
        return _summary_payload(
            status="UPDATED",
            changed=True,
            version=new_version,
            version_sha256=version_sha,
            state_sha256=prep["new_state_sha"],
            state=prep["new_state"],
        )


def load(
    root: Path,
    *,
    codes: list[str],
    expected_sessions: list[str],
    light: bool = False,
) -> list[dict[str, Any]]:
    """Load rows strictly from the latest cataloged version without ingesting new sources."""
    norm_codes = _normalize_codes_arg(codes)
    norm_sessions = _normalize_sessions_arg(expected_sessions)
    now_utc = datetime.now(timezone.utc)
    with _locked_root(root, exclusive=False) as root_fd:
        latest = _read_and_validate_version_chain(root_fd)
        if latest is None:
            raise DatasetNotFoundError("catalog_not_found")
        state = latest["state"]
        if not set(norm_codes).issubset(set(state["codes"])) or not set(
            norm_sessions
        ).issubset(set(state["expected_sessions"])):
            raise DatasetValidationError("requested_scope_not_in_catalog")

        cataloged_snapshots: list[dict[str, Any]] = []
        for expected_snap in state["snapshots"]:
            try:
                snap = _inspect_snapshot(root_fd, expected_snap["name"], now_utc)
            except DatasetNotFoundError as exc:
                raise DatasetValidationError("cataloged_snapshot_missing") from exc
            if (
                snap["manifest_sha256"] != expected_snap["manifest_sha256"]
                or snap["files"] != expected_snap["files"]
                or snap["expected_sessions"] != expected_snap["expected_sessions"]
            ):
                raise DatasetValidationError("cataloged_snapshot_tampered")
            cataloged_snapshots.append(snap)

        full_rows, full_prov = _merge_snapshots(
            cataloged_snapshots,
            codes=state["codes"],
            expected_sessions=state["expected_sessions"],
        )
        recomputed_prov = [
            {
                "code": code,
                "date": session,
                "sources": full_prov[(code, session)],
            }
            for code in state["codes"]
            for session in state["expected_sessions"]
        ]
        if recomputed_prov != state["row_provenance"]:
            raise DatasetValidationError("catalog_provenance_mismatch")

        result: list[dict[str, Any]] = []
        for code in norm_codes:
            for session in norm_sessions:
                row = full_rows[(code, session)]
                if light is not True and row["AdjFactor"] != Decimal(1):
                    raise DatasetValidationError("non_unit_adj_factor_rejected_in_load")
                result.append(
                    {
                        "Code": row["Code"],
                        "Date": row["Date"],
                        "O": row["O"],
                        "H": row["H"],
                        "L": row["L"],
                        "C": row["C"],
                        "Vo": row["Vo"],
                        "AdjFactor": row["AdjFactor"],
                        "ExRT": row["ExRT"],
                        "provenance": list(full_prov[(code, session)]),
                        "rights_verified": False,
                        "pit_verified": False,
                        "forward_eligible": False,
                        "live_forward_eligible": False,
                        "qualification": EXPECTED_QUALIFICATION,
                    }
                )
        return result


def _verify_root_git_ignored(root: Path) -> None:
    # Ensure root itself is validated before resolving.
    root_fd = _open_root_dir(root, require_writable=False)
    os.close(root_fd)
    resolved_root = root.resolve(strict=True)
    if ".git" in resolved_root.parts:
        raise DatasetValidationError("root_inside_git_dir")
    env = os.environ.copy()
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_CEILING_DIRECTORIES", "GIT_INDEX_FILE",
                "GIT_COMMON_DIR"):
        env.pop(key, None)
    marker = False
    for parent in (resolved_root, *resolved_root.parents):
        git = parent / ".git"
        try:
            st = git.lstat()
        except FileNotFoundError:
            continue
        # An empty sandbox mount has no Git metadata. Keep checking ancestors.
        if not stat.S_ISDIR(st.st_mode) or any(git.iterdir()):
            marker = True
            break
    try:
        inside = subprocess.run(
            ["git", "-C", str(resolved_root), "rev-parse", "--is-inside-work-tree"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except FileNotFoundError:
        if marker:
            raise DatasetValidationError("git_binary_unavailable")
        return
    except (subprocess.SubprocessError, OSError) as exc:
        raise DatasetValidationError("git_check_failed") from exc

    if inside.returncode != 0 or inside.stdout.strip() != "true":
        if marker:
            raise DatasetValidationError("git_check_failed")
        return

    try:
        top = subprocess.run(
            ["git", "-C", str(resolved_root), "rev-parse", "--show-toplevel"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        raise DatasetValidationError("git_check_failed") from exc
    if top.returncode != 0 or not top.stdout.strip():
        raise DatasetValidationError("git_check_failed")
    toplevel = Path(top.stdout.strip()).resolve(strict=True)
    if resolved_root == toplevel:
        raise DatasetValidationError("root_is_git_repository")
    try:
        rel_path = resolved_root.relative_to(toplevel).as_posix()
    except ValueError as exc:
        raise DatasetValidationError("git_check_failed") from exc

    try:
        chk = subprocess.run(
            ["git", "-C", str(toplevel), "check-ignore", "--no-index", "-q", "--", rel_path],
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        raise DatasetValidationError("git_check_failed") from exc
    if chk.returncode != 0:
        raise DatasetValidationError("root_not_git_ignored")

    try:
        tracked = subprocess.run(
            ["git", "-C", str(toplevel), "--literal-pathspecs", "ls-files", "--", rel_path],
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        raise DatasetValidationError("git_check_failed") from exc
    if tracked.returncode != 0:
        raise DatasetValidationError("git_check_failed")
    if tracked.stdout.strip():
        raise DatasetValidationError("root_contains_git_tracked_files")


class _SafeArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise DatasetValidationError("invalid_cli_arguments")


def _parse_csv_arg(value: str, error_code: str) -> list[str]:
    if not isinstance(value, str) or not value.strip():
        raise DatasetValidationError(error_code)
    parts = [part.strip() for part in value.split(",")]
    if any(not part for part in parts):
        raise DatasetValidationError(error_code)
    return parts


def _build_cli_parser() -> _SafeArgumentParser:
    parser = _SafeArgumentParser(
        prog="jquants_incremental_dataset",
        add_help=True,
    )
    parser.add_argument("--root", required=True)
    parser.add_argument("--codes", required=True)
    parser.add_argument("--sessions", required=True)
    parser.add_argument("--private-personal-study", action="store_true", default=False)
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--execute", action="store_true", default=False)
    mode_group.add_argument("--load", action="store_true", default=False)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_cli_parser()
    try:
        args = parser.parse_args(argv)
        if not args.private_personal_study:
            raise DatasetValidationError("private_personal_study_flag_required")
        root = Path(args.root)
        codes = _parse_csv_arg(args.codes, "invalid_codes_argument")
        sessions = _parse_csv_arg(args.sessions, "invalid_sessions_argument")
        _verify_root_git_ignored(root)

        if args.execute:
            res = update(root, codes=codes, expected_sessions=sessions)
            cli_out = {
                "status": res["status"],
                "version": res["version"],
                "snapshot_count": res["snapshot_count"],
                "code_count": res["code_count"],
                "session_count": res["session_count"],
                "row_count": res["row_count"],
                "rights_verified": False,
                "pit_verified": False,
                "forward_eligible": False,
                "live_forward_eligible": False,
            }
        elif args.load:
            rows = load(root, codes=codes, expected_sessions=sessions)
            cli_out = {
                "status": "LOADED",
                "code_count": len(set(codes)),
                "session_count": len(set(sessions)),
                "row_count": len(rows),
                "rights_verified": False,
                "pit_verified": False,
                "forward_eligible": False,
                "live_forward_eligible": False,
            }
        else:
            res = plan(root, codes=codes, expected_sessions=sessions)
            cli_out = {
                "status": res["status"],
                "version": res["version"],
                "snapshot_count": res["snapshot_count"],
                "code_count": res["code_count"],
                "session_count": res["session_count"],
                "row_count": res["row_count"],
                "rights_verified": False,
                "pit_verified": False,
                "forward_eligible": False,
                "live_forward_eligible": False,
            }
        sys.stdout.write(json.dumps(cli_out, sort_keys=True, separators=(",", ":")) + "\n")
        return 0
    except DatasetError as exc:
        err_out = {"status": "ERROR", "error_code": exc.code}
        sys.stderr.write(json.dumps(err_out, sort_keys=True, separators=(",", ":")) + "\n")
        return 2 if exc.code == "invalid_cli_arguments" else 1
    except Exception:
        err_out = {"status": "ERROR", "error_code": "internal_error"}
        sys.stderr.write(json.dumps(err_out, sort_keys=True, separators=(",", ":")) + "\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
