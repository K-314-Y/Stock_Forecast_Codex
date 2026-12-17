"""Confined create-only files. Deliberately no integration with existing storage."""

from __future__ import annotations

import hashlib
import fcntl
import os
import re
from pathlib import Path

from . import CONTRACT_VERSION
from .data import ContractError, canonical, iso_date, read_json

PACKAGE = Path(__file__).resolve().parent
RESULTS = PACKAGE / "local_results"
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")


def confined(path: Path) -> Path:
    path = Path(os.path.abspath(path))
    try:
        relative = path.relative_to(RESULTS)
    except ValueError as exc:
        raise ContractError("outputs must stay inside small_mvp/local_results") from exc
    current = RESULTS
    for part in (None, *relative.parts):
        if part is not None:
            current /= part
        if current.is_symlink():
            raise ContractError("symlink in local_results path prohibited")
    if not path.resolve().is_relative_to(RESULTS.resolve()) or RESULTS.is_symlink():
        raise ContractError("path escaped local_results")
    return path


def named_folder(kind: str, name: str, *, create: bool = False) -> Path:
    if kind not in {"datasets", "runs"} or not isinstance(name, str) or not NAME.fullmatch(name):
        raise ContractError("name must be 1-64 letters/digits/underscore/hyphen, starting with a letter/digit")
    path = confined(RESULTS / kind / name)
    if create:
        path.mkdir(parents=True, exist_ok=True)
    if not path.is_dir():
        raise ContractError("named local dataset/run does not exist")
    return path


def immutable_bytes(path: Path, content: bytes) -> bool:
    """Return True on first create, False on identical retry; reject all conflicts."""
    path = confined(path)
    if not path.parent.is_dir():
        raise ContractError("output parent must already exist")
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        if path.is_symlink() or not path.is_file() or path.read_bytes() != content:
            raise ContractError("immutable output conflict")
        return False
    with os.fdopen(fd, "wb") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    if path.read_bytes() != content:
        raise ContractError("immutable write readback failed")
    directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)
    return True


def immutable_json(path: Path, content: dict) -> bool:
    return immutable_bytes(path, canonical(content))


def implementation_hash() -> str:
    files = sorted(PACKAGE.glob("*.py"))
    return hashlib.sha256(b"".join(p.name.encode() + b"\0" + p.read_bytes() for p in files)).hexdigest()


def append_forward(run: Path, record: dict) -> bool:
    target = iso_date(record["target_session"])
    if record["contract_version"] != CONTRACT_VERSION:
        raise ContractError("forward contract mismatch")
    log = confined(run / "forward")
    log.mkdir(exist_ok=True)
    # Linux advisory directory lock serializes idempotent retries and date checks.
    directory_fd = os.open(log, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(directory_fd, fcntl.LOCK_EX)
        path = confined(log / f"{target}__{CONTRACT_VERSION}.json")
        if not path.exists():
            existing = sorted(log.glob("*.json"))
            for entry in existing:
                prior = read_json(confined(entry))
                if prior.get("target_session", "") >= target:
                    raise ContractError("forward log only permits chronological appends")
        return immutable_json(path, record)
    finally:
        fcntl.flock(directory_fd, fcntl.LOCK_UN)
        os.close(directory_fd)


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()
