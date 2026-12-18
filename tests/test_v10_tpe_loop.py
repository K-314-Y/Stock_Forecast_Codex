from dataclasses import replace
import sqlite3

import optuna
import pytest

from engine import v10_tpe_loop as loop
from tests.test_v10_optuna_search import _make_fixture, _cfg, _make_study_dir


@pytest.fixture
def setup(tmp_path):
    manifest, _, _ = _make_fixture(tmp_path, 150)

    def config(name):
        c = _cfg(_make_study_dir(tmp_path, name), 90)
        return replace(c, research=replace(c.research, train_windows=(None,)))

    return manifest, config


def test_legacy_history(setup):
    manifest, cfg = setup
    prior = cfg("legacy")
    loop.old.run_optuna_search(manifest, replace(prior, max_new_trials=2))
    db = prior.study_dir / loop.old.DB_FILENAME
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE trial_values SET value=999")
    conn.close()
    before = db.read_bytes()
    history = prior.study_dir, 0
    current = cfg("fresh")
    result = loop.run_loop(manifest, current, 5, history=history)
    assert result["history_count"] == 2
    assert len(result["trials"]) == 3
    assert all(value < 999 for _, value in result["trials"])
    assert result == loop.run_loop(manifest, cfg("repeat"), 5, history=history)
    with pytest.raises(ValueError, match="no resume"):
        loop.run_loop(manifest, current, 5)
    assert db.read_bytes() == before
    with sqlite3.connect(current.study_dir / loop.old.DB_FILENAME) as conn:
        assert conn.execute("SELECT count(DISTINCT value_json) FROM trial_user_attributes "
                            "WHERE key='validation_row_keys'").fetchone() == (1,)
    conn.close()
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM study_user_attributes WHERE key='identity_sha256'")
    conn.close()
    with pytest.raises(ValueError, match="identity"):
        loop.run_loop(manifest, cfg("bad"), 5, history=history)


def test_loop_history(setup):
    manifest, cfg = setup
    prior = cfg("prior")
    cold = loop.run_loop(manifest, prior, 0)
    assert cold["history_count"] == 0
    history = prior.study_dir, 0
    warm = loop.run_loop(manifest, cfg("later"), 5, history=history)
    assert cold["trials"][0][0] == warm["trials"][0][0]
    with pytest.raises(ValueError, match="boundary"):
        loop.run_loop(manifest, cfg("overlap"), 1, history=history)
    with pytest.raises(ValueError, match="no resume"):
        loop.run_loop(manifest, prior, 5, history=history)
    with pytest.raises(ValueError, match="strictly True"):
        loop.run_loop(manifest, replace(prior, research=replace(prior.research, synthetic_only=False)), 0)
    with pytest.raises(ValueError, match="partial"):
        loop.run_loop(manifest, replace(prior, max_new_trials=1), 0)


def test_sampler_restart():
    def sampler():
        return optuna.samplers.TPESampler(seed=42, n_startup_trials=2)

    def sequence(restart):
        study = optuna.create_study(sampler=sampler())
        for i in range(6):
            if restart and i == 4:
                study.sampler = sampler()
            study.optimize(lambda t: t.suggest_float("x", 0, 1), n_trials=1)
        return [t.params for t in study.trials]

    uninterrupted, restarted = sequence(False), sequence(True)
    assert uninterrupted[:4] == restarted[:4]
    assert uninterrupted[4:] != restarted[4:]


def test_strict_boundary():
    from datetime import date, datetime, timedelta, timezone
    from types import SimpleNamespace

    start = date(2024, 2, 1)
    cutoff = datetime(2024, 2, 1, tzinfo=timezone.utc)
    yesterday = start - timedelta(days=1)
    before = cutoff - timedelta(seconds=1)
    splits = [("inner", [], [SimpleNamespace(prediction_date=start)], cutoff, 0)]
    row = SimpleNamespace(prediction_date=yesterday, target_date=yesterday,
                          prediction_cutoff_utc=before, label_available_utc=before)
    loop._check_boundary([row], splits)
    for field, equal in (("target_date", start), ("prediction_date", start),
                         ("prediction_cutoff_utc", cutoff), ("label_available_utc", cutoff)):
        bad = SimpleNamespace(**{**vars(row), field: equal})
        with pytest.raises(ValueError, match="boundary"):
            loop._check_boundary([bad], splits)


def test_history_guards(setup):
    import fcntl

    manifest, cfg = setup
    prior = cfg("prior")
    loop.run_loop(manifest, prior, 0)
    history = prior.study_dir, 0
    output = cfg("output")
    with (prior.study_dir / loop.old.LOCK_FILENAME).open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with pytest.raises(BlockingIOError):
            loop.run_loop(manifest, output, 5, history=history)
    with pytest.raises(ValueError, match="identity"):
        loop.run_loop(manifest, replace(output, trials_per_fold=4), 5, history=history)
    db = prior.study_dir / loop.old.DB_FILENAME
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE trial_params SET param_value=1000 WHERE param_name='train_window'")
    conn.close()
    with pytest.raises(ValueError):
        loop.run_loop(manifest, output, 5, history=history)
    (prior.study_dir / (db.name + "-wal")).touch()
    with pytest.raises(ValueError, match="sidecars"):
        loop.run_loop(manifest, output, 5, history=history)
    assert not list(output.study_dir.iterdir())


def test_per_trial_seed_restart_matrix(tmp_path):
    """Probe the proposed COMPLETE-count seed and enqueue-only-on-empty policy."""
    state = optuna.trial.TrialState
    seeds = [dict(family="a", x=0.125), dict(family="b", y=4, z=0.875)]

    def objective(t):
        if t.suggest_categorical("family", ["a", "b"]) == "a":
            return t.suggest_float("x", 0, 1)
        return t.suggest_int("y", 1, 5) + t.suggest_float("z", 0, 1)

    def sequence(case):
        url = f"sqlite:///{tmp_path / case}"
        storage = optuna.storages.RDBStorage(url)
        study = optuna.create_study(storage=storage, study_name="probe")

        def step():
            k = len(study.get_trials(states=(state.COMPLETE,)))
            study.sampler = optuna.samplers.TPESampler(
                seed=loop.old.derive_seed(42, "study", f"step_{k}"), n_startup_trials=2)
            study.optimize(objective, n_trials=1, n_jobs=1)

        try:
            for seed in seeds[:1 if case == "partial_enqueue" else 2]:
                study.enqueue_trial(seed)
            if case in ("reload", "running", "fail"):
                for _ in range(3):
                    step()
            if case in ("running", "fail", "running_seed"):
                trial = study.ask()
                objective(trial)
                if case == "fail":
                    study.tell(trial, state=state.FAIL)
            if case != "continuous":
                loop.old._close_storage(storage)
                storage = optuna.storages.RDBStorage(url)
                study = optuna.load_study(storage=storage, study_name="probe")
                for t in study.get_trials(states=(state.RUNNING,)):
                    study.tell(t.number, state=state.FAIL)
            while len(study.get_trials(states=(state.COMPLETE,))) < 6:
                step()
            return [(t.params, t.value) for t in study.trials if t.state == state.COMPLETE], len(study.trials)
        finally:
            loop.old._close_storage(storage)

    reference, count = sequence("continuous")
    assert count == 6 and [p for p, _ in reference[:2]] == seeds
    for case in ("reload", "waiting", "running", "fail", "running_seed", "partial_enqueue"):
        completed, total = sequence(case)
        print(case, completed == reference, total)
        assert (completed == reference) == (case not in ("running_seed", "partial_enqueue"))
        assert total == (7 if case in ("running", "fail", "running_seed") else 6)


def test_crashed_partial_history(setup, monkeypatch):
    manifest, cfg = setup
    prior = replace(cfg("prior"), trials_per_fold=4)
    output = replace(cfg("output"), trials_per_fold=4)
    original = loop.old._fit_and_predict
    calls = 0

    def crash(*args):
        nonlocal calls
        calls += 1
        if calls == 3:
            raise RuntimeError("interrupted")
        return original(*args)

    monkeypatch.setattr(loop.old, "_fit_and_predict", crash)
    with pytest.raises(RuntimeError, match="interrupted"):
        loop.run_loop(manifest, prior, 0)
    assert {p.name for p in prior.study_dir.iterdir()} == {
        loop.old.DB_FILENAME, loop.old.MARKER_FILENAME, loop.old.LOCK_FILENAME}
    with pytest.raises(ValueError, match="Incomplete"):
        loop.run_loop(manifest, output, 5, history=(prior.study_dir, 0))
    assert not list(output.study_dir.iterdir())


def test_history_corruption(setup):
    from contextlib import closing

    manifest, cfg = setup
    prior, output = cfg("prior"), cfg("output")
    loop.run_loop(manifest, prior, 0)
    path = prior.study_dir / loop.old.DB_FILENAME
    original = path.read_bytes()
    mutations = [
        "UPDATE trials SET state='RUNNING' WHERE number=2",
        "UPDATE trials SET state='WAITING' WHERE number=2",
        "UPDATE trials SET state='FAIL' WHERE number=2",
        "UPDATE trials SET number=4 WHERE number=2",
        "DELETE FROM trials WHERE number=2",
        "UPDATE study_user_attributes SET value_json='1' WHERE key='loop_completed'",
        "UPDATE trial_values SET value_type='INF_POS'",
        "UPDATE trial_values SET value=1e999",
        "DELETE FROM trial_values WHERE trial_id=3",
        "UPDATE trial_params SET param_name='extra' WHERE param_name='train_window'",
    ] + [f"UPDATE trial_params SET param_value={raw} WHERE param_name='train_window'"
         for raw in ("-1", "1000", "1e999", "'NaN'", "0.5")]
    for sql in mutations:
        with closing(sqlite3.connect(path)) as db:
            db.execute(sql)
            db.commit()
        before = path.read_bytes()
        with pytest.raises(ValueError):
            loop.run_loop(manifest, output, 5, history=(prior.study_dir, 0))
        assert path.read_bytes() == before
        # Restore only this synthetic fixture between independent mutations.
        path.write_bytes(original)
    assert not list(output.study_dir.iterdir())


def test_fixed_prior_and_outer_isolation(setup):
    manifest, cfg = setup
    prior, output = cfg("prior"), cfg("output")
    for index in (True, -1, 5, 6, 0.0, 3, 1):
        with pytest.raises(ValueError, match="prior"):
            loop.run_loop(manifest, output, 5, history=(prior.study_dir, index))
    with pytest.raises(ValueError, match="lock"):
        loop.run_loop(manifest, output, 5, history=(prior.study_dir, 0))
    with pytest.raises(ValueError, match="evaluate_outer"):
        loop.run_loop(manifest, output, 5, evaluate_outer=1)
    evaluated = loop.run_loop(manifest, prior, 0, evaluate_outer=True)
    assert evaluated["outer_keys"] and evaluated["outer_logloss"] >= 0
    assert evaluated["baseline_logloss"] >= 0
    with pytest.raises(ValueError, match="Outer evaluation"):
        loop.run_loop(manifest, output, 5, history=(prior.study_dir, 0))
    assert not list(output.study_dir.iterdir())


def test_locked_initialization(setup, monkeypatch):
    manifest, cfg = setup
    output = cfg("output")
    path = output.study_dir / loop.old.DB_FILENAME
    flock = loop.fcntl.flock

    def race(stream, flags):
        path.touch(mode=0o600)
        flock(stream, flags)

    monkeypatch.setattr(loop.fcntl, "flock", race)
    with pytest.raises(ValueError, match="no resume"):
        loop.run_loop(manifest, output, 0)
    assert path.stat().st_size == 0
    assert not (output.study_dir / loop.old.MARKER_FILENAME).exists()


def test_rank_and_reevaluate_readonly(setup):
    from contextlib import closing

    manifest, cfg = setup
    prior = replace(cfg("prior"), trials_per_fold=6)
    cold = loop.run_loop(manifest, prior, 0)
    assert not {"outer_keys", "outer_logloss", "baseline_logloss"}.intersection(cold)
    root = prior.study_dir
    path = root / loop.old.DB_FILENAME
    params = [p for p, _ in cold["trials"]]
    later = next(i for i in range(2, 6) if params[i] != params[0])
    with closing(sqlite3.connect(path)) as db:
        db.execute("UPDATE trial_values SET value=999")
        db.execute("UPDATE trial_values SET value=998 WHERE trial_id IN "
                   "(SELECT trial_id FROM trials WHERE number IN (?, 1))", (later,))
        db.execute("DELETE FROM trial_params WHERE trial_id=2")
        db.execute("INSERT INTO trial_params(trial_id,param_name,param_value,distribution_json) "
                   "SELECT 2,param_name,param_value,distribution_json FROM trial_params WHERE trial_id=?",
                   (later + 1,))
        db.commit()
    path.chmod(0o400)

    def snapshot():
        return {p.name: loop._sha(p) for p in root.iterdir()}

    before = snapshot()
    warm = loop.run_loop(manifest, replace(cfg("warm"), trials_per_fold=6), 5, history=(root, 0))
    assert [p for p, _ in warm["trials"][:2]] == [params[later], params[0]]
    assert all(v < 998 for _, v in warm["trials"])
    assert snapshot() == before
    with pytest.raises(ValueError, match="identity"):
        loop.run_loop(manifest, cfg("wrong"), 5, history=(root, 0))
    assert snapshot() == before


def test_reject_before_load(setup, monkeypatch):
    manifest, cfg = setup
    config = cfg("private")
    link = manifest.with_name("link.json")
    link.symlink_to(manifest)
    monkeypatch.setattr(loop.old, "load_and_validate_dataset", lambda *a, **kw: pytest.fail("read"))
    with pytest.raises(ValueError, match="symlink"):
        loop.run_loop(link, config, 0)
    with pytest.raises(ValueError, match="strictly True"):
        loop.run_loop(manifest, replace(config, research=replace(config.research, synthetic_only=False)), 0)
