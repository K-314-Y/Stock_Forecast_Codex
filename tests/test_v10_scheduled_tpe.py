from datetime import date
import json
import os
import stat

import numpy as np
import pytest

from engine import v10_scheduled_retraining as s
from engine import v10_tpe_gate as gate
from tests.test_v10_optuna_search import SYNTH_SYMBOLS, _make_study_dir
from tests.test_v10_scheduled_retraining import (
    _build_synthetic_rows, _write_dataset, _write_enabled_config,
)


def fixture(tmp, version, days=170, seed=101, **changes):
    rows, asof = _build_synthetic_rows(start_date=date(2024, 1, 1), num_days=days,
                                      symbols=SYNTH_SYMBOLS, seed=seed)
    return _write_dataset(_make_study_dir(tmp, f"{version}-{days}-{seed}"),
                          version=version, rows=rows, symbols=SYNTH_SYMBOLS,
                          as_of_utc=asof, manifest_overrides=changes)


@pytest.fixture
def job(tmp_path):
    root = _make_study_dir(tmp_path, "results")
    config = _write_enabled_config(tmp_path)

    def run(path, target=root, enabled=True, **kwargs):
        return s.run_scheduled_retraining(
            manifest_path=path, config_path=config, output_dir=target,
            runtime_enable_synthetic=True, runtime_synthetic_only=True,
            candidate_tpe=enabled, **kwargs)

    return root, run


def ledger(root):
    return json.loads((root / s.LEDGER_FILENAME).read_text())


def snapshot(root):
    return {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}


@pytest.mark.parametrize("marker,levels", [
    (s.COMMITTED_FILENAME, 0), (s.SENTINEL_FILENAME, 0), (s.SENTINEL_FILENAME, 2),
])
@pytest.mark.parametrize("dangling", [False, True])
def test_managed_fixture_rejected_before_reservation(tmp_path, job, marker, levels, dangling):
    root, run = job
    source = tmp_path / "managed" / "nested"
    source.mkdir(parents=True)
    path = fixture(source, "v1")
    flag = path.parents[levels] / marker
    if dangling:
        flag.symlink_to("missing")
    else:
        flag.touch()
    before = snapshot(source)
    for invoke in (run, gate.run_gate):
        with pytest.raises(ValueError, match="reserved"):
            invoke(path, root)
        assert not list(root.iterdir())
        assert snapshot(source) == before
        assert flag.is_symlink() == dangling


def test_append_once(tmp_path, job):
    root, run = job
    base = fixture(tmp_path, "base", 150)
    run(base, enabled=False)
    with pytest.raises(s.IntegrityError, match="mode mismatch"):
        run(base)
    old = ledger(root)["active_incumbent"]
    assert old
    original = snapshot(root / "runs" / "base")
    for version, days in [("v1", 170), ("v2", 190)]:
        path = fixture(tmp_path, version, days)
        result = run(path)
        assert not result["promoted_to_official"]
        assert result["decision"] == "NO_IMPROVEMENT"
        assert not result["gate"]["candidate_eligible"]
        assert result["status"] == gate.old.STATUS_DEV_SYNTHETIC
        assert set(result["gate"]["fold_delta"]) == {days // 10 - 11, days // 10 - 10}
        assert ledger(root)["active_incumbent"] == old
        assert snapshot(root / "runs" / "base") == original
        directory = root / "runs" / version
        committed = s._verify_committed_run_dir(directory)
        assert {p.name for p in directory.iterdir()} == set(committed["file_checksums"]) | {s.COMMITTED_FILENAME}
        assert json.loads((directory / "report.json").read_text())["decision"].endswith("_PENDING_TPE")
        for private in (directory, directory.parent, root / s.STAGING_DIRNAME, root / f"tpe-{version}"):
            assert stat.S_IMODE(private.stat().st_mode) == 0o700
        with pytest.raises(ValueError, match="reserved"):
            gate.run_gate(directory / "fixture.json", _make_study_dir(tmp_path, "retry-" + version))
        before = snapshot(root)
        other = _make_study_dir(tmp_path, "other-" + version)
        with pytest.raises(ValueError, match="reserved"):
            run(directory / "fixture.json", target=other)
        assert not list(other.iterdir())
        assert snapshot(root) == before
        with pytest.raises(s.IntegrityError, match="mode mismatch"):
            run(path, enabled=False)
        again = run(path)
        assert again["status"] == "NOOP_ALREADY_SUCCEEDED"
        assert again["decision"] == result["decision"]
        assert again["candidate_eligible"] is False
        assert again["gate"] == result["gate"]
        assert before == snapshot(root)
    same = fixture(tmp_path, "same", 190)
    assert run(same)["status"] == "SKIPPED_NO_NEW_ROWS"
    assert run(same)["previous_status"] == "SKIPPED_NO_NEW_ROWS"
    with pytest.raises(s.IntegrityError, match="mode mismatch"):
        run(same, enabled=False)
    with pytest.raises(s.VersionCollisionError):
        run(fixture(tmp_path, "v2", 200))
    with pytest.raises(s.HistoryTamperingError):
        run(fixture(tmp_path, "bad", 210, seed=3))
    with pytest.raises(ValueError, match="fresh"):
        run(fixture(tmp_path, "short", 200))
    assert len(list(root.glob("tpe-*"))) == 2
    for target in (root / "tpe-v2/result.json", root / "tpe-v2"):
        saved = target.rename(tmp_path / "saved")
        target.symlink_to(saved)
        with pytest.raises(s.IntegrityError, match="candidate result"):
            run(path)
        target.unlink()
        saved.rename(target)
    (root / "tpe-v2/result.json").write_text("{}")
    with pytest.raises(s.IntegrityError, match="candidate result"):
        run(path)


@pytest.mark.parametrize("point", ["before_publish", "after_publish_before_ledger", "loop"])
def test_stop(tmp_path, job, point, monkeypatch):
    root, run = job
    run(fixture(tmp_path, "base", 150), enabled=False)
    original = snapshot(root / "runs/base")
    old = ledger(root)["active_incumbent"]
    assert old
    path = fixture(tmp_path, "v1")

    def crash(*args, **kwargs):
        assert ledger(root)["versions"]["v1"]["status"] == "COMPLETED"
        assert (root / "runs/v1/COMMITTED.json").is_file()
        raise RuntimeError("interrupted")

    monkeypatch.setattr(gate.old, "_fit_and_predict", crash)
    with pytest.raises(RuntimeError):
        run(path, fail_point=point)
    state = ledger(root)
    assert state["pending_tpe"]["status"] == "FAILED"
    assert state["viewed_max_prediction_date"] == state["pending_tpe"]["viewed_max_prediction_date"]
    assert state["active_incumbent"] == old
    assert snapshot(root / "runs/base") == original
    interrupted = snapshot(root / "tpe-v1")
    if point == "loop":
        assert any(p.name == gate.old.DB_FILENAME for p in interrupted)
    assert (root / "tpe-v1").exists() == (point == "loop")
    with pytest.raises(s.IntegrityError, match="quarantined"):
        run(path)
    assert snapshot(root / "tpe-v1") == interrupted
    with pytest.raises(FileExistsError):
        run(path, _make_study_dir(tmp_path, "other"))


def test_guards(tmp_path, job):
    root, run = job
    path = fixture(tmp_path, "v1")
    with s._OutputDirLock(root), pytest.raises(s.ConcurrentRunLockError):
        run(path)
    for key in [False, 1]:
        with pytest.raises(s.ContractViolationError):
            run(fixture(tmp_path, f"bad{key}", synthetic=key))
    raw = json.loads(path.read_text())
    for name in s.REQUIRED_GATES:
        gates = json.loads(json.dumps(raw["gates"]))
        gates[name]["evidence"] = " "
        with pytest.raises(s.ContractViolationError):
            run(fixture(tmp_path, name, gates=gates))
    assert not (root / s.LEDGER_FILENAME).exists()


def test_default_boundaries():
    cfg = gate._Protocol()

    def check(a, b):
        return gate._gate({i: (np.full(4, x), np.ones(4)) for i, x in [(6, a), (7, b)]}, cfg)

    tie = check(.001, .001)
    assert tie == check(.001, .001)
    assert tie["ci95"][0] == cfg.minimum and not tie["candidate_eligible"]
    assert tie["worst_fold"] == 6
    assert check(.01, -.002)["candidate_eligible"]

def test_first_pass_and_umask(tmp_path, job):
    root, run = job
    path = fixture(tmp_path, "v1")
    previous = os.umask(0o022)
    try:
        result = run(path)
        assert result["schedule_passed"] and not result["candidate_eligible"]
        assert run(path)["decision"] == "NO_IMPROVEMENT"
        assert run(fixture(tmp_path, "v2", 190), enabled=False)["status"] == "COMPLETED"
    finally:
        os.umask(previous)
    for name in ("runs", s.STAGING_DIRNAME):
        assert stat.S_IMODE((root / name).stat().st_mode) == 0o700


def test_path_aliases(tmp_path):
    from engine import v10_scheduled_tpe as pipeline

    manifest = fixture(tmp_path, "v1")
    folder = manifest.parent
    link = tmp_path / "alias"
    link.symlink_to(folder)
    for output in (folder, folder / ".." / folder.name, tmp_path, link,
                   _make_study_dir(folder, "nested")):
        for check in (pipeline.validate_paths, gate.run_gate):
            with pytest.raises(ValueError):
                check(manifest, output)
    assert not (folder / ".v10-outer-used.json").exists()
