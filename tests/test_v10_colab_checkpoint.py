"""Tests for scripts/v10_colab_checkpoint.py using real synthetic v10 Optuna runs."""

from __future__ import annotations

import dataclasses
import hashlib
import importlib
import inspect
import io
import json
import os
import platform
import shutil
import sqlite3
import stat
import subprocess
import sys
import urllib.parse
import zipfile
from datetime import date
from pathlib import Path
from typing import Any, get_type_hints

import pytest

from engine import v10_optuna_search
from engine.v10_optuna_search import DB_FILENAME, MARKER_FILENAME
from scripts import v10_colab_checkpoint as ckpt

BUNDLE_SHA = "a" * 64
ALT_BUNDLE_SHA = "b" * 64
SYMBOLS_5 = ["SYN01", "SYN02", "SYN03", "SYN04", "SYN05"]


def _mkdir_0700(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _load_synthetic_fixture_helpers():
    from test_v10_scheduled_retraining import _build_synthetic_rows, _write_dataset
    return _build_synthetic_rows, _write_dataset


def _run_existing_optuna_runner(dataset_path, study_dir, *, trials_per_fold, max_new_trials, work_dir):
    from engine.v10_model_research import ResearchConfig
    study_dir.mkdir(mode=0o700, exist_ok=True)
    cfg = v10_optuna_search.OptunaSearchConfig(
        study_dir=study_dir,
        research=ResearchConfig(outer_min_train_days=110, outer_test_days=10,
                                inner_test_days=10, inner_folds=2, synthetic_only=True),
        trials_per_fold=trials_per_fold, max_new_trials=max_new_trials)
    return v10_optuna_search.run_optuna_search(dataset_path, cfg)


def _completed_trials_by_study(db_path: Path) -> dict[str, int]:
    encoded = urllib.parse.quote(os.fspath(db_path), safe="/")
    conn = sqlite3.connect(f"file://{encoded}?mode=ro", uri=True, timeout=0.0)
    try:
        rows = conn.execute(
            "SELECT s.study_name, "
            "SUM(CASE WHEN UPPER(CAST(t.state AS TEXT)) IN ('COMPLETE', '1') THEN 1 ELSE 0 END) "
            "FROM studies s LEFT JOIN trials t ON t.study_id = s.study_id "
            "GROUP BY s.study_id, s.study_name ORDER BY s.study_name"
        ).fetchall()
        return {str(name): int(count or 0) for name, count in rows}
    finally:
        conn.close()


def _repack_zip(
    src_zip: Path,
    dst_zip: Path,
    *,
    replacements: dict[str, bytes] | None = None,
    extra_entries: list[tuple[str | zipfile.ZipInfo, bytes]] | None = None,
    drop_names: set[str] | None = None,
) -> Path:
    replacements = replacements or {}
    extra_entries = extra_entries or []
    drop_names = drop_names or set()
    with zipfile.ZipFile(src_zip, "r") as zin:
        with zipfile.ZipFile(dst_zip, "w", compression=zipfile.ZIP_DEFLATED) as zout:
            for info in zin.infolist():
                if info.filename in drop_names:
                    continue
                data = replacements.get(info.filename, zin.read(info.filename))
                new_info = zipfile.ZipInfo(filename=info.filename, date_time=info.date_time)
                new_info.compress_type = zipfile.ZIP_DEFLATED
                new_info.create_system = info.create_system
                new_info.external_attr = info.external_attr
                zout.writestr(new_info, data)
            for target, data in extra_entries:
                zout.writestr(target, data)
    return dst_zip


def _copy_study_dir(src_study_dir: Path, dst_study_dir: Path) -> Path:
    _mkdir_0700(dst_study_dir)
    for fname in (MARKER_FILENAME, DB_FILENAME):
        target = dst_study_dir / fname
        shutil.copyfile(src_study_dir / fname, target)
        os.chmod(target, 0o600)
    return dst_study_dir


@pytest.fixture(scope="module")
def seeded_study(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    root = _mkdir_0700(tmp_path_factory.mktemp("v10_ckpt_seed"))
    build_rows, write_dataset = _load_synthetic_fixture_helpers()
    rows, as_of = build_rows(
        start_date=date(2024, 1, 1),
        num_days=120,
        symbols=list(SYMBOLS_5),
        seed=42,
    )
    dataset_path = write_dataset(
        root / "dataset",
        version="v10_ckpt_synth_120d_5sym",
        rows=rows,
        symbols=list(SYMBOLS_5),
        as_of_utc=as_of,
    )
    study_parent = _mkdir_0700(root / "studies")
    study_dir = study_parent / "source_study"
    _run_existing_optuna_runner(
        dataset_path,
        study_dir,
        trials_per_fold=3,
        max_new_trials=1,
        work_dir=root / "run_step1",
    )
    os.chmod(study_dir, 0o700)
    counts_step1 = _completed_trials_by_study(study_dir / DB_FILENAME)
    assert counts_step1, "Expected at least one study after initial fit"
    assert sum(counts_step1.values()) == 1

    archive_path = root / "baseline_checkpoint.zip"
    meta = ckpt.export_checkpoint(study_dir, archive_path, bundle_sha256=BUNDLE_SHA)
    return {
        "dataset_path": dataset_path,
        "study_dir": study_dir,
        "archive_path": archive_path,
        "export_meta": meta,
        "counts_step1": counts_step1,
        "marker_sha": _sha256_file(study_dir / MARKER_FILENAME),
        "db_sha": _sha256_file(study_dir / DB_FILENAME),
    }


def test_environment_fingerprint_contains_strict_versions_and_engine_hashes() -> None:
    fp = ckpt.environment_fingerprint()
    assert fp["python_version"] == sys.version
    assert fp["platform_machine"] == platform.machine()
    assert set(fp["packages"].keys()) == {
        "numpy",
        "sklearn",
        "lightgbm",
        "optuna",
        "scipy",
        "sqlalchemy",
        "joblib",
    }
    assert all(isinstance(v, str) and v for v in fp["packages"].values())
    engine_hashes = fp["engine_hashes"]
    assert "engine/v10_optuna_search.py" in engine_hashes
    assert set(engine_hashes) == {"engine/v10_optuna_search.py", "engine/v10_model_research.py", "engine/v10_scheduled_retraining.py"}
    for digest in engine_hashes.values():
        assert len(digest) == 64
        assert digest == digest.lower()
        int(digest, 16)


def test_real_runner_export_restore_resume_and_repeat0(
    seeded_study: dict[str, Any],
    tmp_path: Path,
) -> None:
    src_study = seeded_study["study_dir"]
    dataset_path = seeded_study["dataset_path"]
    counts_step1 = seeded_study["counts_step1"]

    out_zip = tmp_path / "exported_study.zip"
    ckpt.export_checkpoint(src_study, out_zip, bundle_sha256=BUNDLE_SHA)
    assert stat.S_IMODE(os.lstat(out_zip).st_mode) == 0o600
    assert _sha256_file(src_study / MARKER_FILENAME) == seeded_study["marker_sha"]
    assert _sha256_file(src_study / DB_FILENAME) == seeded_study["db_sha"]

    with zipfile.ZipFile(out_zip, "r") as zf:
        assert set(zf.namelist()) == {MARKER_FILENAME, DB_FILENAME, ckpt.CHECKPOINT_FILENAME}

    restore_parent = _mkdir_0700(tmp_path / "restore_parent")
    restored_dir = restore_parent / "restored_study"
    ckpt.restore_checkpoint(out_zip, restored_dir, bundle_sha256=BUNDLE_SHA)

    assert stat.S_IMODE(os.lstat(restored_dir).st_mode) == 0o700
    assert {p.name for p in restored_dir.iterdir()} == {MARKER_FILENAME, DB_FILENAME}
    for fname in (MARKER_FILENAME, DB_FILENAME):
        st = os.lstat(restored_dir / fname)
        assert stat.S_ISREG(st.st_mode)
        assert st.st_nlink == 1
        assert stat.S_IMODE(st.st_mode) == 0o600

    counts_restored = _completed_trials_by_study(restored_dir / DB_FILENAME)
    assert counts_restored == counts_step1

    n_studies = len(counts_step1)
    total_step1 = sum(counts_step1.values())
    remaining_for_step2 = (3 * n_studies - total_step1) if (n_studies > 1 and total_step1 == 1) else 2

    resumed = _run_existing_optuna_runner(
        dataset_path,
        restored_dir,
        trials_per_fold=3,
        max_new_trials=remaining_for_step2,
        work_dir=tmp_path / "run_step2",
    )
    assert resumed["budget_summary"]["new_trials_executed"] == 2
    assert resumed["outer_evaluated"] is True
    counts_step2 = _completed_trials_by_study(restored_dir / DB_FILENAME)
    assert sum(counts_step2.values()) == 3 * n_studies
    assert all(cnt == 3 for cnt in counts_step2.values())

    repeated = _run_existing_optuna_runner(
        dataset_path,
        restored_dir,
        trials_per_fold=3,
        max_new_trials=2,
        work_dir=tmp_path / "run_repeat0",
    )
    assert repeated["budget_summary"]["new_trials_executed"] == 0
    assert repeated["outer_pooled"] == resumed["outer_pooled"]
    counts_repeat0 = _completed_trials_by_study(restored_dir / DB_FILENAME)
    assert counts_repeat0 == counts_step2

    assert _completed_trials_by_study(src_study / DB_FILENAME) == counts_step1
    assert _sha256_file(src_study / DB_FILENAME) == seeded_study["db_sha"]


def test_sqlite_uri_handles_special_characters_in_paths(
    seeded_study: dict[str, Any],
    tmp_path: Path,
) -> None:
    special_root = _mkdir_0700(tmp_path / "研究 space")
    src_copy = _copy_study_dir(seeded_study["study_dir"], special_root / "src space")
    out_zip = special_root / "ckpt?a#b%20c.zip"
    ckpt.export_checkpoint(src_copy, out_zip, bundle_sha256=BUNDLE_SHA)

    restore_parent = _mkdir_0700(special_root / "dst parent")
    dst_dir = restore_parent / "restored space"
    ckpt.restore_checkpoint(out_zip, dst_dir, bundle_sha256=BUNDLE_SHA)
    assert _completed_trials_by_study(dst_dir / DB_FILENAME) == seeded_study["counts_step1"]
    # Match existing runner policy for reserved SQLite path characters.
    for bad in ("?", "#", "%"):
        with pytest.raises(ckpt.CheckpointError):
            ckpt.restore_checkpoint(out_zip, restore_parent / ("reserved"+bad), bundle_sha256=BUNDLE_SHA)


def test_tampering_bundle_sha_and_marker_validation_rejected(
    seeded_study: dict[str, Any],
    tmp_path: Path,
) -> None:
    base_zip = seeded_study["archive_path"]
    restore_parent = _mkdir_0700(tmp_path / "restore_parent")

    with zipfile.ZipFile(base_zip, "r") as zf:
        db_bytes = zf.read(DB_FILENAME)
        marker_bytes = zf.read(MARKER_FILENAME)
        ckpt_doc = json.loads(zf.read(ckpt.CHECKPOINT_FILENAME).decode("utf-8"))

    tampered_db_zip = _repack_zip(
        base_zip,
        tmp_path / "tampered_db.zip",
        replacements={DB_FILENAME: db_bytes[:-1] + bytes([db_bytes[-1] ^ 0xFF])},
    )
    with pytest.raises(ckpt.CheckpointError):
        ckpt.restore_checkpoint(tampered_db_zip, restore_parent / "d1", bundle_sha256=BUNDLE_SHA)
    assert not (restore_parent / "d1").exists()

    tampered_marker_zip = _repack_zip(
        base_zip,
        tmp_path / "tampered_marker.zip",
        replacements={MARKER_FILENAME: marker_bytes + b" "},
    )
    with pytest.raises(ckpt.CheckpointError):
        ckpt.restore_checkpoint(
            tampered_marker_zip, restore_parent / "d2", bundle_sha256=BUNDLE_SHA
        )
    assert not (restore_parent / "d2").exists()

    with pytest.raises(ckpt.CheckpointError):
        ckpt.restore_checkpoint(base_zip, restore_parent / "d3", bundle_sha256=ALT_BUNDLE_SHA)
    assert not (restore_parent / "d3").exists()

    for bad_sha in ("A" * 64, "a" * 63, "g" * 64, ""):
        with pytest.raises(ckpt.CheckpointError):
            ckpt.restore_checkpoint(base_zip, restore_parent / "d_bad", bundle_sha256=bad_sha)
        with pytest.raises(ckpt.CheckpointError):
            ckpt.export_checkpoint(
                seeded_study["study_dir"], tmp_path / "bad_out.zip", bundle_sha256=bad_sha
            )

    bad_marker_payload = json.dumps({"kind": "unrelated_artifact", "schema": 1}).encode("utf-8")
    bad_marker_ckpt = json.loads(json.dumps(ckpt_doc))
    bad_marker_ckpt["files"][MARKER_FILENAME] = {
        "sha256": hashlib.sha256(bad_marker_payload).hexdigest(),
        "size": len(bad_marker_payload),
    }
    bad_marker_zip = _repack_zip(
        base_zip,
        tmp_path / "bad_marker_kind.zip",
        replacements={
            MARKER_FILENAME: bad_marker_payload,
            ckpt.CHECKPOINT_FILENAME: json.dumps(bad_marker_ckpt).encode("utf-8"),
        },
    )
    with pytest.raises(ckpt.CheckpointError):
        ckpt.restore_checkpoint(bad_marker_zip, restore_parent / "d4", bundle_sha256=BUNDLE_SHA)
    assert not (restore_parent / "d4").exists()


def test_zip_security_duplicate_extra_traversal_absolute_symlink_and_size_limit(
    seeded_study: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base_zip = seeded_study["archive_path"]
    restore_parent = _mkdir_0700(tmp_path / "restore_parent")

    dup_zip = _repack_zip(
        base_zip,
        tmp_path / "dup.zip",
        drop_names={MARKER_FILENAME},
        extra_entries=[(DB_FILENAME, b"duplicate")],
    )
    with pytest.raises(ckpt.CheckpointError):
        ckpt.restore_checkpoint(dup_zip, restore_parent / "dup", bundle_sha256=BUNDLE_SHA)

    extra_zip = _repack_zip(
        base_zip,
        tmp_path / "extra.zip",
        extra_entries=[("unexpected.txt", b"noise")],
    )
    with pytest.raises(ckpt.CheckpointError):
        ckpt.restore_checkpoint(extra_zip, restore_parent / "extra", bundle_sha256=BUNDLE_SHA)

    trav_zip = _repack_zip(
        base_zip,
        tmp_path / "traversal.zip",
        drop_names={MARKER_FILENAME},
        extra_entries=[(f"../{MARKER_FILENAME}", b"{}")],
    )
    with pytest.raises(ckpt.CheckpointError):
        ckpt.restore_checkpoint(trav_zip, restore_parent / "trav", bundle_sha256=BUNDLE_SHA)

    abs_zip = _repack_zip(
        base_zip,
        tmp_path / "absolute.zip",
        drop_names={MARKER_FILENAME},
        extra_entries=[(f"/{MARKER_FILENAME}", b"{}")],
    )
    with pytest.raises(ckpt.CheckpointError):
        ckpt.restore_checkpoint(abs_zip, restore_parent / "abs", bundle_sha256=BUNDLE_SHA)

    sym_info = zipfile.ZipInfo(MARKER_FILENAME)
    sym_info.create_system = 3
    sym_info.external_attr = (stat.S_IFLNK | 0o777) << 16
    sym_zip = _repack_zip(
        base_zip,
        tmp_path / "symlink_entry.zip",
        drop_names={MARKER_FILENAME},
        extra_entries=[(sym_info, b"/etc/passwd")],
    )
    with pytest.raises(ckpt.CheckpointError):
        ckpt.restore_checkpoint(sym_zip, restore_parent / "sym", bundle_sha256=BUNDLE_SHA)

    monkeypatch.setattr(ckpt, "MAX_ARCHIVE_BYTES", 128)
    with pytest.raises(ckpt.CheckpointError):
        ckpt.restore_checkpoint(base_zip, restore_parent / "oversize", bundle_sha256=BUNDLE_SHA)
    assert list(restore_parent.iterdir()) == []


def test_environment_fingerprint_mismatch_rejected(
    seeded_study: dict[str, Any],
    tmp_path: Path,
) -> None:
    base_zip = seeded_study["archive_path"]
    restore_parent = _mkdir_0700(tmp_path / "restore_parent")
    with zipfile.ZipFile(base_zip, "r") as zf:
        ckpt_doc = json.loads(zf.read(ckpt.CHECKPOINT_FILENAME).decode("utf-8"))
    ckpt_doc["environment_fingerprint"]["packages"]["optuna"] = "0.0.0-mismatch"
    mismatch_zip = _repack_zip(
        base_zip,
        tmp_path / "env_mismatch.zip",
        replacements={ckpt.CHECKPOINT_FILENAME: json.dumps(ckpt_doc).encode("utf-8")},
    )
    with pytest.raises(ckpt.CheckpointError):
        ckpt.restore_checkpoint(mismatch_zip, restore_parent / "env", bundle_sha256=BUNDLE_SHA)
    assert not (restore_parent / "env").exists()


def test_existing_destination_permissions_symlinks_protected_and_hardlinks_rejected(
    seeded_study: dict[str, Any],
    tmp_path: Path,
) -> None:
    base_zip = seeded_study["archive_path"]
    src_study = seeded_study["study_dir"]
    restore_parent = _mkdir_0700(tmp_path / "restore_parent")

    with pytest.raises(ckpt.CheckpointError):
        ckpt.restore_checkpoint(base_zip, Path("relative_dest"), bundle_sha256=BUNDLE_SHA)

    existing_empty = _mkdir_0700(restore_parent / "existing_empty")
    with pytest.raises(ckpt.CheckpointError):
        ckpt.restore_checkpoint(base_zip, existing_empty, bundle_sha256=BUNDLE_SHA)
    assert existing_empty.is_dir() and list(existing_empty.iterdir()) == []

    existing_file = restore_parent / "existing_file"
    existing_file.write_bytes(b"keep-me")
    with pytest.raises(ckpt.CheckpointError):
        ckpt.restore_checkpoint(base_zip, existing_file, bundle_sha256=BUNDLE_SHA)
    assert existing_file.read_bytes() == b"keep-me"

    loose_parent = tmp_path / "loose_parent"
    loose_parent.mkdir()
    os.chmod(loose_parent, 0o755)
    with pytest.raises(ckpt.CheckpointError):
        ckpt.restore_checkpoint(base_zip, loose_parent / "dest", bundle_sha256=BUNDLE_SHA)

    sym_parent = tmp_path / "sym_parent"
    os.symlink(restore_parent, sym_parent)
    with pytest.raises(ckpt.CheckpointError):
        ckpt.restore_checkpoint(base_zip, sym_parent / "dest", bundle_sha256=BUNDLE_SHA)

    sym_archive = tmp_path / "sym_archive.zip"
    os.symlink(base_zip, sym_archive)
    with pytest.raises(ckpt.CheckpointError):
        ckpt.restore_checkpoint(sym_archive, restore_parent / "from_sym", bundle_sha256=BUNDLE_SHA)

    with pytest.raises((ckpt.CheckpointError, ValueError)):
        ckpt.restore_checkpoint(base_zip, Path("/etc/v10_ckpt_forbidden"), bundle_sha256=BUNDLE_SHA)

    existing_out = tmp_path / "already_exists.zip"
    existing_out.write_bytes(b"original")
    with pytest.raises(ckpt.CheckpointError):
        ckpt.export_checkpoint(src_study, existing_out, bundle_sha256=BUNDLE_SHA)
    assert existing_out.read_bytes() == b"original"

    with pytest.raises(ckpt.CheckpointError):
        ckpt.export_checkpoint(src_study, src_study / "inside.zip", bundle_sha256=BUNDLE_SHA)
    assert not (src_study / "inside.zip").exists()

    hl_zip_a = tmp_path / "hl_a.zip"
    hl_zip_b = tmp_path / "hl_b.zip"
    shutil.copyfile(base_zip, hl_zip_a)
    os.link(hl_zip_a, hl_zip_b)
    with pytest.raises(ckpt.CheckpointError):
        ckpt.restore_checkpoint(hl_zip_a, restore_parent / "from_hl", bundle_sha256=BUNDLE_SHA)

    hl_study = _copy_study_dir(src_study, _mkdir_0700(tmp_path / "hl_study"))
    os.link(hl_study / DB_FILENAME, tmp_path / "db_hardlink.sqlite3")
    with pytest.raises(ckpt.CheckpointError):
        ckpt.export_checkpoint(hl_study, tmp_path / "hl_export.zip", bundle_sha256=BUNDLE_SHA)
    assert not (tmp_path / "hl_export.zip").exists()


def test_lock_contention_blocks_export_without_side_effects(
    seeded_study: dict[str, Any],
    tmp_path: Path,
) -> None:
    study_copy = _copy_study_dir(seeded_study["study_dir"], _mkdir_0700(tmp_path / "locked_study"))
    out_dir = _mkdir_0700(tmp_path / "out")
    out_zip = out_dir / "should_fail.zip"
    repo_root = Path(__file__).resolve().parent.parent

    holder_code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from engine.v10_optuna_search import _locked_study_dir\n"
        "with _locked_study_dir(Path(sys.argv[1])):\n"
        "    print('LOCKED', flush=True)\n"
        "    sys.stdin.readline()\n"
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = f"{repo_root}:{repo_root / 'tests'}"
    proc = subprocess.Popen(
        [sys.executable, "-c", holder_code, os.fspath(study_copy)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        assert proc.stdout is not None
        line = proc.stdout.readline().strip()
        assert line == "LOCKED", f"Lock holder failed: {proc.stderr.read() if proc.stderr else ''}"
        with pytest.raises(Exception):
            ckpt.export_checkpoint(study_copy, out_zip, bundle_sha256=BUNDLE_SHA)
        assert not out_zip.exists()
        assert list(out_dir.iterdir()) == []
    finally:
        if proc.stdin is not None:
            try:
                proc.stdin.write("release\n")
                proc.stdin.flush()
                proc.stdin.close()
            except OSError:
                pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def test_sqlite_corruption_rejected_on_export_and_restore(
    seeded_study: dict[str, Any],
    tmp_path: Path,
) -> None:
    corrupt_study = _copy_study_dir(
        seeded_study["study_dir"], _mkdir_0700(tmp_path / "corrupt_study")
    )
    corrupt_db = corrupt_study / DB_FILENAME
    corrupt_bytes = b"not a valid sqlite database" * 64
    corrupt_db.write_bytes(corrupt_bytes)
    os.chmod(corrupt_db, 0o600)
    export_target = tmp_path / "corrupt_export.zip"
    with pytest.raises(ckpt.CheckpointError):
        ckpt.export_checkpoint(corrupt_study, export_target, bundle_sha256=BUNDLE_SHA)
    assert not export_target.exists()

    base_zip = seeded_study["archive_path"]
    with zipfile.ZipFile(base_zip, "r") as zf:
        ckpt_doc = json.loads(zf.read(ckpt.CHECKPOINT_FILENAME).decode("utf-8"))
    ckpt_doc["files"][DB_FILENAME] = {
        "sha256": hashlib.sha256(corrupt_bytes).hexdigest(),
        "size": len(corrupt_bytes),
    }
    corrupt_zip = _repack_zip(
        base_zip,
        tmp_path / "corrupt_db_valid_sha.zip",
        replacements={
            DB_FILENAME: corrupt_bytes,
            ckpt.CHECKPOINT_FILENAME: json.dumps(ckpt_doc).encode("utf-8"),
        },
    )
    restore_parent = _mkdir_0700(tmp_path / "restore_parent")
    with pytest.raises(ckpt.CheckpointError):
        ckpt.restore_checkpoint(corrupt_zip, restore_parent / "corrupt", bundle_sha256=BUNDLE_SHA)
    assert not (restore_parent / "corrupt").exists()
    assert list(restore_parent.iterdir()) == []
