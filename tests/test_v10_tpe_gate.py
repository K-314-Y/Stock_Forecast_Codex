from dataclasses import replace
import json
import os

import numpy as np
import pytest

from engine import v10_tpe_gate as gate
from tests.test_v10_optuna_search import _make_fixture, _make_study_dir


def test_one_shot(tmp_path):
    fixture = _make_study_dir(tmp_path, "fixture")
    manifest, _, _ = _make_fixture(fixture, 170, seed=713)
    report = gate.run_gate(manifest, _make_study_dir(tmp_path, "out"))
    print(report)
    saved = json.loads((fixture / ".v10-outer-used.json").read_text())
    assert gate.loop.digest(saved["frozen"]) == report["protocol_sha256"] == saved["sha256"]
    assert set(report["fold_delta"]) == {6, 7}
    assert report["delta"] == pytest.approx(np.mean([
        d["cold"] - d["warm"] for d in report["diagnostics"].values()]))
    with pytest.raises(ValueError, match="already reserved"):
        gate.run_gate(manifest, _make_study_dir(tmp_path, "other"))


@pytest.mark.parametrize("change", [
    dict(outer_keys=["b", "a", "c"]), dict(outer_keys=["a", "a", "c"]),
    dict(outer_dates=["1", "2", "2"]), dict(plan_hash="other"),
    dict(outer_hash="other"), dict(trials=[1]), dict(history_count=0),
    dict(outer_losses=[1, 1]), dict(outer_losses=[1, np.nan, 1]),
    dict(outer_losses=[1, np.inf, 1]), dict(outer_losses=[1, -1, 3]),
])
def test_pairing(change):
    plan = dict(keys=list("abc"), dates=list("112"), outer_hash="hash", identity={})
    cold = dict(outer_keys=plan["keys"], outer_dates=plan["dates"], outer_hash="hash",
                plan_hash=gate.loop.digest({}), trials=[1, 2, 3], history_count=0,
                outer_losses=[2, 3, 4], outer_logloss=3)
    warm = dict(cold, history_count=2, outer_losses=[1, 1, 1], outer_logloss=1)
    assert [x.tolist() for x in gate._daily(plan, cold, warm, gate._Protocol())] == [[3, 3], [2, 1]]
    with pytest.raises(ValueError):
        gate._daily(plan, cold, dict(warm, **change), gate._Protocol())


def test_boundaries():
    cfg = replace(gate._Protocol(), minimum=0.125, tolerance=0.0625)

    def check(a, b):
        series = {i: (np.full(5, x), np.ones(5)) for i, x in [(6, a), (7, b)]}
        return gate._gate(series, cfg)

    assert not check(0, 0)["candidate_eligible"]
    assert not check(.125, .125)["candidate_eligible"]
    assert not check(.124, .124)["candidate_eligible"]
    assert check(1, -.0625)["candidate_eligible"]
    bad = check(1, -.063)
    assert bad["ci95"][0] > cfg.minimum and bad["worst_fold"] == 7
    assert not bad["candidate_eligible"]


@pytest.mark.parametrize("n,block", [(0, 1), (1, 1), (2, 3), (3, 3), (4, 0), (4, -1)])
def test_short(n, block):
    with pytest.raises(ValueError):
        gate._gate({i: (np.ones(n), np.ones(n)) for i in (6, 7)},
                   replace(gate._Protocol(), block=block))


def test_weighted_reference():
    cfg = replace(gate._Protocol(), draws=200, block=2)
    series = {6: (np.array([9, -2, 1]), np.array([9, 1, 1])),
              7: (np.array([0, 0, 0]), np.ones(3))}
    rng = np.random.default_rng(cfg.seed)
    samples = []
    for a, b in rng.integers(3, size=(cfg.draws, 2)):
        idx = [a, (a + 1) % 3, b]
        samples.append(series[6][0][idx].sum() / (series[6][1][idx].sum() + 3))
    result = gate._gate(series, cfg)
    assert result["delta"] == pytest.approx(8 / 14)
    assert result["ci95"] == pytest.approx(np.percentile(samples, [2.5, 97.5]))
    assert result == gate._gate(series, cfg)


def test_interrupted_consumes_reservation(tmp_path, monkeypatch):
    fixture = _make_study_dir(tmp_path, "fixture")
    manifest, _, _ = _make_fixture(fixture, 170, seed=714)

    synced = []
    fsync = os.fsync

    def observe(fd):
        fsync(fd)
        if os.path.samestat(os.fstat(fd), fixture.stat()):
            assert (fixture / ".v10-outer-used.json").exists()
            synced.append(fixture)

    monkeypatch.setattr(os, "fsync", observe)

    def stop(*args, **kwargs):
        assert synced == [fixture]
        assert (fixture / ".v10-outer-used.json").exists()
        raise RuntimeError("stop")

    monkeypatch.setattr(gate.loop, "run_loop", stop)
    with pytest.raises(RuntimeError, match="stop"):
        gate.run_gate(manifest, _make_study_dir(tmp_path, "out"))
    with pytest.raises(ValueError, match="already reserved"):
        gate.run_gate(manifest, _make_study_dir(tmp_path, "other"))


def test_directory_sync_failure_consumes_fixture(tmp_path, monkeypatch):
    fixture = _make_study_dir(tmp_path, "fixture")
    manifest, _, _ = _make_fixture(fixture, 170, seed=715)
    output = _make_study_dir(tmp_path, "out")

    def fail(directory):
        assert directory == fixture
        raise OSError("sync failed")

    monkeypatch.setattr(gate.schedule, "_fsync_dir", fail)
    with pytest.raises(OSError, match="sync failed"):
        gate.run_gate(manifest, output)
    assert not list(output.iterdir())
    with pytest.raises(ValueError, match="already reserved"):
        gate.run_gate(manifest, output)
