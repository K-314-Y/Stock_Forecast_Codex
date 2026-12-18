"""Safe transport checkpoints for synthetic-data-only v10 Optuna studies.

Security boundary:
- Intended exclusively for synthetic-data Optuna studies.
- SHA-256 digests in ``checkpoint.json`` and ``bundle_sha256`` verify integrity
  and identity binding only; they are NOT cryptographic signatures. Callers
  must independently verify that any archive originates from a trusted
  synthetic-data experiment.
"""

from __future__ import annotations

import ctypes
import errno
import hashlib
import hmac
import importlib
import importlib.metadata
import io
import json
import os
import platform
import re
import secrets
import shutil
import sqlite3
import stat
import sys
import tempfile
import urllib.parse
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

from engine import v10_optuna_search
from engine.v10_optuna_search import (
    DB_FILENAME,
    LOCK_FILENAME,
    MARKER_FILENAME,
    _check_no_symlinks_and_private_mode,
    _locked_study_dir,
    _validate_study_dir_path,
)

CHECKPOINT_FILENAME = "checkpoint.json"
CHECKPOINT_SCHEMA_VERSION = "v10_colab_checkpoint.v1"
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
EXPECTED_ZIP_MEMBERS = frozenset({MARKER_FILENAME, DB_FILENAME, CHECKPOINT_FILENAME})

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_FIXED_ZIP_DATE_TIME = (2024, 1, 1, 0, 0, 0)
_TRACKED_PACKAGES: tuple[tuple[str, str], ...] = (
    ("numpy", "numpy"),
    ("sklearn", "scikit-learn"),
    ("lightgbm", "lightgbm"),
    ("optuna", "optuna"),
    ("scipy", "scipy"),
    ("sqlalchemy", "SQLAlchemy"),
    ("joblib", "joblib"),
)
_AT_FDCWD = -100
_RENAME_NOREPLACE = 1


class CheckpointError(ValueError):
    """Raised when checkpoint export, validation, or restore fails."""


def _validate_sha256_hex(value: Any, *, field_name: str = "bundle_sha256") -> str:
    if not isinstance(value, str) or not _SHA256_HEX_RE.fullmatch(value):
        raise CheckpointError(
            f"{field_name} must be a 64-character lowercase hexadecimal SHA-256 string"
        )
    return value


def _assert_no_nul_or_dotdot(path: Path) -> None:
    raw = os.fspath(path)
    if "\x00" in raw:
        raise CheckpointError("Path must not contain NUL bytes")
    if ".." in path.parts:
        raise CheckpointError(f"Path traversal component rejected: {path}")


def _assert_no_symlinks_on_path(path: Path, *, allow_missing_leaf: bool = False) -> None:
    _assert_no_nul_or_dotdot(path)
    if not path.is_absolute():
        raise CheckpointError(f"Path must be absolute: {path}")
    current = Path(path.anchor)
    parts = path.parts[1:]
    for idx, part in enumerate(parts):
        current = current / part
        try:
            st = os.lstat(current)
        except FileNotFoundError as exc:
            if allow_missing_leaf and idx == len(parts) - 1:
                return
            raise CheckpointError(f"Path component does not exist: {current}") from exc
        if stat.S_ISLNK(st.st_mode):
            raise CheckpointError(f"Symlink component rejected: {current}")


def _call_validate_study_dir_path(path: Path) -> Path:
    try:
        return _validate_study_dir_path(path)
    except (ValueError, OSError) as exc:
        raise CheckpointError(str(exc)) from exc


def _is_same_or_child(candidate: Path, base: Path) -> bool:
    cand_res = candidate.resolve()
    base_res = base.resolve()
    return cand_res == base_res or base_res in cand_res.parents


def _sqlite_file_uri(path: Path, *, mode: str) -> str:
    _assert_no_nul_or_dotdot(path)
    if not path.is_absolute():
        raise CheckpointError(f"SQLite path must be absolute: {path}")
    encoded = urllib.parse.quote(os.fspath(path), safe="/")
    return f"file://{encoded}?mode={mode}"


def _sqlite_quick_check(db_path: Path) -> None:
    uri = _sqlite_file_uri(db_path, mode="ro")
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=0.0)
        rows = conn.execute("PRAGMA quick_check").fetchall()
        if rows == [("ok",)]:
            if conn.execute("SELECT COUNT(*) FROM studies").fetchone()[0] < 1:
                raise CheckpointError("No executed Optuna study")
            if conn.execute("SELECT COUNT(*) FROM trials").fetchone()[0] < 1:
                raise CheckpointError("No trial in checkpoint")
    except sqlite3.Error as exc:
        raise CheckpointError(f"SQLite quick_check failed for {db_path}: {exc}") from exc
    finally:
        if conn is not None:
            conn.close()
    if rows != [("ok",)]:
        raise CheckpointError(f"SQLite quick_check reported integrity errors: {rows!r}")


def _read_regular_file_strict(path: Path, *, max_bytes: int | None = None) -> bytes:
    _assert_no_symlinks_on_path(path, allow_missing_leaf=False)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(os.fspath(path), flags)
    except OSError as exc:
        raise CheckpointError(f"Unable to safely open file {path}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise CheckpointError(f"Expected regular file: {path}")
        if st.st_nlink != 1:
            raise CheckpointError(f"Hardlinked file rejected (st_nlink={st.st_nlink}): {path}")
        if max_bytes is not None and st.st_size > max_bytes:
            raise CheckpointError(
                f"File exceeds maximum size of {max_bytes} bytes: {path} ({st.st_size} bytes)"
            )
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if max_bytes is not None and total > max_bytes:
                raise CheckpointError(
                    f"File exceeds maximum size of {max_bytes} bytes while reading: {path}"
                )
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _write_private_file_strict(path: Path, data: bytes) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(os.fspath(path), flags, 0o600)
    try:
        view = memoryview(data)
        written = 0
        while written < len(view):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise CheckpointError(f"Short write while writing {path}")
            written += n
        os.fchmod(fd, 0o600)
        os.fsync(fd)
    finally:
        os.close(fd)
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or stat.S_IMODE(st.st_mode) != 0o600:
        raise CheckpointError(f"Written file failed strict permission/link check: {path}")


def _fsync_dir_best_effort(directory: Path) -> None:
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(os.fspath(directory), dir_flags)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _package_version(module_name: str, dist_name: str) -> str:
    try:
        version = importlib.metadata.version(dist_name)
        if version:
            return str(version)
    except importlib.metadata.PackageNotFoundError:
        pass
    try:
        mod = importlib.import_module(module_name)
    except ImportError as exc:
        raise CheckpointError(
            f"Required package {dist_name!r} ({module_name!r}) is not installed"
        ) from exc
    version = getattr(mod, "__version__", None)
    if not isinstance(version, str) or not version:
        raise CheckpointError(f"Could not determine exact version for package {module_name!r}")
    return version


def _discover_engine_files() -> list[Path]:
    engine_dir = Path(v10_optuna_search.__file__).resolve().parent
    return [engine_dir / name for name in (
        "v10_scheduled_retraining.py", "v10_model_research.py", "v10_optuna_search.py"
    )]


def environment_fingerprint() -> dict[str, Any]:
    """Return strict environment and v10 engine code fingerprint."""
    packages = {
        key: _package_version(key, dist_name) for key, dist_name in _TRACKED_PACKAGES
    }
    optuna_file = Path(v10_optuna_search.__file__).resolve()
    repo_root = optuna_file.parent.parent.resolve()
    engine_hashes: dict[str, str] = {}
    for engine_file in _discover_engine_files():
        rel = engine_file.relative_to(repo_root).as_posix()
        data = _read_regular_file_strict(engine_file)
        engine_hashes[rel] = hashlib.sha256(data).hexdigest()

    return {
        "python_version": sys.version,
        "platform_machine": platform.machine(),
        "packages": packages,
        "engine_hashes": engine_hashes,
    }


def _validate_marker_bytes(raw: bytes) -> dict[str, Any]:
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CheckpointError("Invalid study marker") from exc
    if (not isinstance(payload, dict)
            or payload.get("kind") != v10_optuna_search.MARKER_KIND
            or type(payload.get("schema_version")) is not int
            or payload["schema_version"] != v10_optuna_search.MARKER_SCHEMA_VERSION):
        raise CheckpointError("Invalid study marker kind or schema")
    return payload


def _make_zip_info(member_name: str) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(filename=member_name, date_time=_FIXED_ZIP_DATE_TIME)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.create_system = 3
    info.external_attr = (stat.S_IFREG | 0o600) << 16
    return info


def _read_zip_member_bounded(
    zf: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    *,
    max_bytes: int,
) -> bytes:
    chunks: list[bytes] = []
    total = 0
    with zf.open(info, mode="r") as stream:
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise CheckpointError(
                    f"Uncompressed archive content exceeds {max_bytes} bytes limit"
                )
            chunks.append(chunk)
    data = b"".join(chunks)
    if len(data) != info.file_size:
        raise CheckpointError(
            f"Archive member size mismatch for {info.filename}: "
            f"header={info.file_size}, actual={len(data)}"
        )
    return data


def _atomic_rename_noreplace(src: Path, dst: Path) -> None:
    if sys.platform.startswith("linux"):
        libc = ctypes.CDLL(None, use_errno=True)
        renameat2 = getattr(libc, "renameat2", None)
        if renameat2 is not None:
            renameat2.argtypes = [
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_uint,
            ]
            renameat2.restype = ctypes.c_int
            rc = renameat2(
                _AT_FDCWD,
                os.fsencode(src),
                _AT_FDCWD,
                os.fsencode(dst),
                _RENAME_NOREPLACE,
            )
            if rc == 0:
                return
            err = ctypes.get_errno()
            if err == errno.EEXIST:
                raise CheckpointError(f"Restore destination already exists: {dst}")
            if err not in (errno.ENOSYS, errno.EINVAL):
                raise OSError(err, os.strerror(err), os.fspath(src), None, os.fspath(dst))
    raise CheckpointError("Atomic no-overwrite directory rename is unavailable")


def export_checkpoint(
    study_dir: Path | str,
    output_zip: Path | str,
    *,
    bundle_sha256: str,
) -> dict[str, Any]:
    """Export an existing locked synthetic-data Optuna study into a new ZIP archive.

    Reads the source DB strictly via SQLite read-only connection + backup API
    while holding ``_locked_study_dir`` and never modifies the source study.
    """
    bundle_sha256 = _validate_sha256_hex(bundle_sha256, field_name="bundle_sha256")

    raw_study = Path(study_dir)
    _assert_no_nul_or_dotdot(raw_study)
    study_abs = raw_study if raw_study.is_absolute() else (Path.cwd() / raw_study)
    _assert_no_symlinks_on_path(study_abs, allow_missing_leaf=False)
    validated_study = _call_validate_study_dir_path(study_abs)
    if not validated_study.is_dir():
        raise CheckpointError(f"Source study directory does not exist: {validated_study}")
    study_stat = os.lstat(validated_study)
    if not stat.S_ISDIR(study_stat.st_mode) or stat.S_IMODE(study_stat.st_mode) != 0o700:
        raise CheckpointError(f"Source study directory must have 0700 mode: {validated_study}")

    pre_marker = validated_study / MARKER_FILENAME
    pre_db = validated_study / DB_FILENAME
    if not os.path.lexists(pre_marker) or not os.path.lexists(pre_db):
        raise CheckpointError(
            f"Source study directory is missing required marker or DB: {validated_study}"
        )

    raw_out = Path(output_zip)
    _assert_no_nul_or_dotdot(raw_out)
    if not raw_out.name or raw_out.name in (".", ".."):
        raise CheckpointError(f"Invalid output_zip path: {output_zip}")
    out_path = raw_out if raw_out.is_absolute() else (Path.cwd() / raw_out)
    _assert_no_symlinks_on_path(out_path, allow_missing_leaf=True)
    if os.path.lexists(out_path):
        raise CheckpointError(f"Output archive already exists (overwrite forbidden): {out_path}")
    out_parent = _call_validate_study_dir_path(out_path.parent)
    if not out_parent.is_dir():
        raise CheckpointError(f"Output parent directory does not exist: {out_parent}")
    if _is_same_or_child(out_path, validated_study) or _is_same_or_child(
        out_parent, validated_study
    ):
        raise CheckpointError(
            f"Output archive must not be written inside source study directory: {out_path}"
        )

    try:
        for entry in (pre_marker, pre_db):
            _check_no_symlinks_and_private_mode(entry)
    except (ValueError, OSError) as exc:
        raise CheckpointError(str(exc)) from exc
    env_fp = environment_fingerprint()

    staging_dir = Path(tempfile.mkdtemp(prefix=".v10_ckpt_export_", dir=out_parent))
    tmp_zip_path: Path | None = None
    try:
        os.chmod(staging_dir, 0o700)
        tmp_db_path = staging_dir / DB_FILENAME

        with _locked_study_dir(validated_study) as (locked_dir_raw, locked_db_raw):
            locked_dir = Path(locked_dir_raw)
            locked_db = Path(locked_db_raw)
            if locked_dir.resolve() != validated_study.resolve():
                raise CheckpointError("Locked study directory path mismatch")
            if locked_db.name != DB_FILENAME or locked_db.parent.resolve() != locked_dir.resolve():
                raise CheckpointError("Locked DB path mismatch")

            marker_path = locked_dir / MARKER_FILENAME
            if not os.path.lexists(marker_path) or not os.path.lexists(locked_db):
                raise CheckpointError("Executed study marker or DB missing under lock")

            marker_bytes = _read_regular_file_strict(marker_path, max_bytes=MAX_ARCHIVE_BYTES)
            _validate_marker_bytes(marker_bytes)

            _assert_no_symlinks_on_path(locked_db, allow_missing_leaf=False)
            db_st = os.lstat(locked_db)
            if not stat.S_ISREG(db_st.st_mode):
                raise CheckpointError(f"Source DB is not a regular file: {locked_db}")
            if db_st.st_nlink != 1:
                raise CheckpointError(
                    f"Hardlinked source DB rejected (st_nlink={db_st.st_nlink}): {locked_db}"
                )
            if db_st.st_size > MAX_ARCHIVE_BYTES:
                raise CheckpointError(
                    f"Source DB exceeds {MAX_ARCHIVE_BYTES} bytes limit: {db_st.st_size}"
                )

            if any(os.path.lexists(str(locked_db) + suffix) for suffix in ("-wal", "-shm", "-journal")):
                raise CheckpointError("Close the SQLite writer and remove no files manually; active sidecars rejected")
            src_uri = _sqlite_file_uri(locked_db, mode="ro")
            dst_uri = _sqlite_file_uri(tmp_db_path, mode="rwc")
            src_conn: sqlite3.Connection | None = None
            dst_conn: sqlite3.Connection | None = None
            try:
                src_conn = sqlite3.connect(src_uri, uri=True, timeout=0.0)
                dst_conn = sqlite3.connect(dst_uri, uri=True, timeout=0.0)
                def progress(status, remaining, total):
                    if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                        raise CheckpointError("SQLite database busy during backup")
                src_conn.backup(dst_conn, progress=progress)
            except sqlite3.Error as exc:
                raise CheckpointError(f"SQLite backup failed: {exc}") from exc
            finally:
                if dst_conn is not None:
                    dst_conn.close()
                if src_conn is not None:
                    src_conn.close()

            os.chmod(tmp_db_path, 0o600)
            _sqlite_quick_check(tmp_db_path)
            db_bytes = _read_regular_file_strict(tmp_db_path, max_bytes=MAX_ARCHIVE_BYTES)

        files_meta = {
            MARKER_FILENAME: {
                "sha256": hashlib.sha256(marker_bytes).hexdigest(),
                "size": len(marker_bytes),
            },
            DB_FILENAME: {
                "sha256": hashlib.sha256(db_bytes).hexdigest(),
                "size": len(db_bytes),
            },
        }
        checkpoint_payload = {
            "schema": CHECKPOINT_SCHEMA_VERSION,
            "synthetic_only": True,
            "integrity_note": (
                "SHA-256 digests verify integrity only and are not cryptographic "
                "signatures; archive provenance must be trusted separately."
            ),
            "bundle_sha256": bundle_sha256,
            "environment_fingerprint": env_fp,
            "files": files_meta,
        }
        checkpoint_bytes = (
            json.dumps(checkpoint_payload, sort_keys=True, indent=2).encode("utf-8") + b"\n"
        )
        if len(marker_bytes) + len(db_bytes) + len(checkpoint_bytes) > MAX_ARCHIVE_BYTES:
            raise CheckpointError(
                f"Total uncompressed checkpoint size exceeds {MAX_ARCHIVE_BYTES} bytes limit"
            )

        tmp_fd: int | None = None
        for _ in range(16):
            candidate = out_parent / f".v10_ckpt_{secrets.token_hex(12)}.zip.tmp"
            try:
                tmp_fd = os.open(
                    os.fspath(candidate),
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                    0o600,
                )
                tmp_zip_path = candidate
                break
            except FileExistsError:
                continue
        if tmp_fd is None or tmp_zip_path is None:
            raise CheckpointError("Unable to create temporary checkpoint archive")

        with os.fdopen(tmp_fd, "wb") as fp:
            with zipfile.ZipFile(fp, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr(_make_zip_info(MARKER_FILENAME), marker_bytes)
                zf.writestr(_make_zip_info(DB_FILENAME), db_bytes)
                zf.writestr(_make_zip_info(CHECKPOINT_FILENAME), checkpoint_bytes)
            fp.flush()
            os.fchmod(fp.fileno(), 0o600)
            os.fsync(fp.fileno())

        zip_st = os.lstat(tmp_zip_path)
        if zip_st.st_size > MAX_ARCHIVE_BYTES:
            raise CheckpointError(
                f"Compressed archive exceeds {MAX_ARCHIVE_BYTES} bytes limit: {zip_st.st_size}"
            )
        if zip_st.st_nlink != 1:
            raise CheckpointError("Unexpected hardlink count on temporary archive")

        try:
            os.link(tmp_zip_path, out_path)
        except FileExistsError as exc:
            raise CheckpointError(
                f"Output archive already exists (overwrite forbidden): {out_path}"
            ) from exc
        _fsync_dir_best_effort(out_parent)

        return {
            "output_zip": os.fspath(out_path),
            "schema": CHECKPOINT_SCHEMA_VERSION,
            "bundle_sha256": bundle_sha256,
            "environment_fingerprint": env_fp,
            "files": files_meta,
        }
    finally:
        if tmp_zip_path is not None:
            try:
                os.unlink(tmp_zip_path)
            except FileNotFoundError:
                pass
        shutil.rmtree(staging_dir, ignore_errors=True)


def restore_checkpoint(
    archive: Path | str,
    destination: Path | str,
    *,
    bundle_sha256: str,
) -> dict[str, Any]:
    """Validate and atomically restore a synthetic-data Optuna checkpoint into a new dir."""
    bundle_sha256 = _validate_sha256_hex(bundle_sha256, field_name="bundle_sha256")

    raw_dest = Path(destination)
    _assert_no_nul_or_dotdot(raw_dest)
    if not raw_dest.is_absolute():
        raise CheckpointError(f"Restore destination must be an absolute path: {destination}")
    if not raw_dest.name or raw_dest.name in (".", ".."):
        raise CheckpointError(f"Invalid restore destination: {destination}")
    if os.path.lexists(raw_dest):
        raise CheckpointError(f"Restore destination already exists: {raw_dest}")

    validated_dest = raw_dest
    _assert_no_symlinks_on_path(validated_dest, allow_missing_leaf=True)
    parent = _call_validate_study_dir_path(validated_dest.parent)
    if (validated_dest.name.lower() in (v10_optuna_search._FORBIDDEN_PATH_SEGMENTS |
            v10_optuna_search._EXTRA_FORBIDDEN_SEGMENTS)
            or any(ch in str(validated_dest) for ch in ("?", "#", "%"))):
        raise CheckpointError("Forbidden destination path")
    parent_st = os.lstat(parent)
    if not stat.S_ISDIR(parent_st.st_mode):
        raise CheckpointError(f"Restore parent is not a directory: {parent}")
    if stat.S_IMODE(parent_st.st_mode) != 0o700:
        raise CheckpointError(
            f"Restore parent directory must have 0700 mode, got {oct(stat.S_IMODE(parent_st.st_mode))}"
        )

    raw_archive = Path(archive)
    _assert_no_nul_or_dotdot(raw_archive)
    archive_path = raw_archive if raw_archive.is_absolute() else (Path.cwd() / raw_archive)
    archive_bytes = _read_regular_file_strict(archive_path, max_bytes=MAX_ARCHIVE_BYTES)
    if not archive_bytes:
        raise CheckpointError("Checkpoint archive is empty")

    members: dict[str, bytes] = {}
    try:
        with zipfile.ZipFile(io.BytesIO(archive_bytes), mode="r") as zf:
            infos = zf.infolist()
            if len(infos) != len(EXPECTED_ZIP_MEMBERS):
                raise CheckpointError(
                    f"Archive must contain exactly {len(EXPECTED_ZIP_MEMBERS)} entries, "
                    f"got {len(infos)}"
                )
            total_uncompressed = 0
            for info in infos:
                name = info.filename
                if name in members:
                    raise CheckpointError(f"Duplicate archive entry rejected: {name!r}")
                if "\x00" in name:
                    raise CheckpointError("Archive entry contains NUL byte")
                if name.startswith("/") or name.startswith("\\") or PurePosixPath(name).is_absolute():
                    raise CheckpointError(f"Absolute archive entry rejected: {name!r}")
                if "/" in name or "\\" in name or ".." in PurePosixPath(name).parts:
                    raise CheckpointError(f"Path traversal or nested entry rejected: {name!r}")
                if info.is_dir():
                    raise CheckpointError(f"Directory entry rejected: {name!r}")
                if info.flag_bits & 0x1:
                    raise CheckpointError(f"Encrypted archive entry rejected: {name!r}")
                unix_mode = info.external_attr >> 16
                file_type = stat.S_IFMT(unix_mode)
                if file_type == stat.S_IFLNK:
                    raise CheckpointError(f"Symlink archive entry rejected: {name!r}")
                if file_type not in (0, stat.S_IFREG):
                    raise CheckpointError(
                        f"Non-regular archive entry type rejected for {name!r}: {oct(file_type)}"
                    )
                if name not in EXPECTED_ZIP_MEMBERS:
                    raise CheckpointError(f"Unexpected archive entry rejected: {name!r}")
                if info.file_size > MAX_ARCHIVE_BYTES:
                    raise CheckpointError(
                        f"Archive entry exceeds {MAX_ARCHIVE_BYTES} bytes limit: {name!r}"
                    )
                remaining = MAX_ARCHIVE_BYTES - total_uncompressed
                data = _read_zip_member_bounded(zf, info, max_bytes=remaining)
                total_uncompressed += len(data)
                members[name] = data
    except zipfile.BadZipFile as exc:
        raise CheckpointError(f"Invalid ZIP archive: {exc}") from exc

    if set(members.keys()) != EXPECTED_ZIP_MEMBERS:
        raise CheckpointError("Archive is missing required checkpoint entries")

    try:
        checkpoint = json.loads(members[CHECKPOINT_FILENAME].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CheckpointError("checkpoint.json is not valid UTF-8 JSON") from exc
    if not isinstance(checkpoint, dict):
        raise CheckpointError("checkpoint.json must be a JSON object")

    if checkpoint.get("schema") != CHECKPOINT_SCHEMA_VERSION:
        raise CheckpointError(
            f"Unsupported checkpoint schema: {checkpoint.get('schema')!r}"
        )
    if checkpoint.get("synthetic_only") is not True:
        raise CheckpointError("Checkpoint must explicitly declare synthetic_only=true")

    ckpt_bundle = _validate_sha256_hex(
        checkpoint.get("bundle_sha256"), field_name="checkpoint.bundle_sha256"
    )
    if not hmac.compare_digest(ckpt_bundle, bundle_sha256):
        raise CheckpointError("bundle_sha256 mismatch between checkpoint and caller argument")

    ckpt_fp = checkpoint.get("environment_fingerprint")
    current_fp = environment_fingerprint()
    if not isinstance(ckpt_fp, dict) or ckpt_fp != current_fp:
        raise CheckpointError("environment_fingerprint mismatch between archive and runtime")

    files_meta = checkpoint.get("files")
    expected_file_keys = {MARKER_FILENAME, DB_FILENAME}
    if not isinstance(files_meta, dict) or set(files_meta.keys()) != expected_file_keys:
        raise CheckpointError("checkpoint.json 'files' must describe exactly marker and DB")

    for fname in (MARKER_FILENAME, DB_FILENAME):
        entry = files_meta.get(fname)
        if not isinstance(entry, dict):
            raise CheckpointError(f"Invalid metadata entry for {fname}")
        expected_sha = _validate_sha256_hex(entry.get("sha256"), field_name=f"files[{fname}].sha256")
        expected_size = entry.get("size")
        if isinstance(expected_size, bool) or not isinstance(expected_size, int) or expected_size < 0:
            raise CheckpointError(f"Invalid size metadata for {fname}")
        content = members[fname]
        if len(content) != expected_size:
            raise CheckpointError(
                f"Size mismatch for {fname}: expected {expected_size}, got {len(content)}"
            )
        actual_sha = hashlib.sha256(content).hexdigest()
        if not hmac.compare_digest(actual_sha, expected_sha):
            raise CheckpointError(f"SHA-256 mismatch for {fname}")

    _validate_marker_bytes(members[MARKER_FILENAME])

    staging_dir = Path(tempfile.mkdtemp(prefix=".v10_ckpt_restore_", dir=parent))
    published = False
    try:
        os.chmod(staging_dir, 0o700)
        staged_marker = staging_dir / MARKER_FILENAME
        staged_db = staging_dir / DB_FILENAME
        _write_private_file_strict(staged_marker, members[MARKER_FILENAME])
        _write_private_file_strict(staged_db, members[DB_FILENAME])

        _sqlite_quick_check(staged_db)

        staged_entries = {p.name for p in staging_dir.iterdir()}
        if staged_entries != {MARKER_FILENAME, DB_FILENAME}:
            raise CheckpointError(
                f"Unexpected files present in staging directory: {sorted(staged_entries)}"
            )
        if LOCK_FILENAME in staged_entries:
            raise CheckpointError("Lock file must not be present in restored study directory")

        os.chmod(staging_dir, 0o700)
        staging_st = os.lstat(staging_dir)
        if stat.S_IMODE(staging_st.st_mode) != 0o700:
            raise CheckpointError("Staging directory does not have 0700 mode")
        _call_validate_study_dir_path(staging_dir)

        _atomic_rename_noreplace(staging_dir, validated_dest)
        published = True
        _fsync_dir_best_effort(parent)
    finally:
        if not published:
            shutil.rmtree(staging_dir, ignore_errors=True)

    return {
        "destination": os.fspath(validated_dest),
        "schema": CHECKPOINT_SCHEMA_VERSION,
        "bundle_sha256": bundle_sha256,
        "environment_fingerprint": ckpt_fp,
        "files": files_meta,
    }
