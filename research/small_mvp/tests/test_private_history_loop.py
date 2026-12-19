import fcntl
import json
import os
import socket
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from research.small_mvp import private_history_loop as loop
from research.small_mvp.tests.test_jquants_incremental_dataset import _create_snapshot, _make_bar

CODES = ["000A0", "000B0"]
DAYS = [date(2020, 1, 6) + timedelta(days=i) for i in range(600)]
SESSIONS = [d.isoformat() for d in DAYS if d.weekday() < 5]


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(socket.socket, "connect", lambda *a: pytest.fail("network"))
    home, root = tmp_path/"job", tmp_path/"input"
    home.mkdir(mode=0o700)
    root.mkdir(mode=0o700)
    config = dict(contract_confirmed=True, private_opt_in=True, contract_confirmed_on="2020-01-01",
                  contract_expires_on="2099-01-01", codes=CODES, catalog_root=str(root),
                  contract_sessions=SESSIONS)
    path = home/"config.json"
    path.write_bytes(loop.encode(config))
    path.chmod(0o600)
    return home, root


def add(root, end, start=0, **changes):
    rows = {c: [_make_bar(c, s, c=99+i%3, vo=10+i) for i, s in
                enumerate(SESSIONS[start:end])] for c in CODES}
    rows[CODES[0]][0].update(changes)
    _create_snapshot(root, f"jquants_history_{end:03}", rows_by_code=rows,
                     expected_sessions=SESSIONS[start:end])
    loop.catalog.update(root, codes=CODES, expected_sessions=SESSIONS[:end])


def files(root):
    return {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}


def record(home, index):
    path = home/f"{index:08}.json"
    assert path.stat().st_mode & 0o777 == 0o600
    return json.loads(path.read_bytes())


def test_full_cycle(env, capsys):
    home, root = env
    add(root, 320)
    before = files(root)
    assert loop.run(home, False) == "READY"
    assert len(files(home)) == 1 and not os.listxattr(home)
    assert loop.run(home, True) == "COMPLETED"
    first = record(home, 2)
    assert first["start"] == SESSIONS[299] and first["viewed"] == SESSIONS[318]
    assert first["notice"]["is_pit"] is False
    assert len(first["trials"]) == 8 and len(first["frequency"]["daily_loss"]) == 20
    saved = files(home)
    assert loop.main(["run", str(home)]) == 0
    assert capsys.readouterr() == ("NOOP\n", "")
    assert saved == files(home) and files(root) == before
    add(root, 339, 320)
    assert loop.run(home, True) == "HELD"
    assert record(home, 3)["viewed"] == first["viewed"]
    assert loop.run(home, True) == "NOOP"
    add(root, 340, 339)
    assert loop.run(home, True) == "COMPLETED"
    second = record(home, 5)
    assert second["incumbent"] == first["champion"]
    assert second["start"] == SESSIONS[319] and second["label_end"] == SESSIONS[339]
    assert all(p.read_bytes() == data for p, data in saved.items())


def test_reservation(env, monkeypatch):
    home, root = env
    add(root, 320)

    def crash(*args):
        assert record(home, 1)["status"] == "RESERVED"
        raise RuntimeError

    monkeypatch.setattr(loop, "evaluate", crash)
    with pytest.raises(RuntimeError):
        loop.run(home, True)
    before = files(home)
    add(root, 340, 320)
    with pytest.raises(ValueError):
        loop.run(home, True)
    assert before == files(home)


@pytest.mark.parametrize("change", [dict(Vo=0), dict(AdjFactor=2)])
def test_invalid_catalog_latches(env, change):
    home, root = env
    add(root, 3, **change)
    assert loop.main(["run", str(home)]) == 1
    assert record(home, 1)["status"] == "STOPPED"
    assert loop.main(["run", str(home)]) == 1


@pytest.mark.parametrize("change", ["missing", "duplicate", "C", "H", "Vo", "ExRT",
                                    "rights_verified", "pit_verified", "forward_eligible",
                                    "live_forward_eligible", "available_at"])
def test_history(env, change):
    home, root = env
    add(root, 3)
    assert loop.run(home, True) == "HELD"
    last = record(home, 1)
    rows = loop.catalog.load(root, codes=CODES, expected_sessions=SESSIONS[:3])
    rows[0].update(provenance=[], O=Decimal("100.00"))
    loop.validate(rows, CODES, SESSIONS[:3], last)
    if change == "missing":
        rows.pop()
    elif change == "duplicate":
        rows[0] = rows[1]
    else:
        rows[0][change] = {"C": 100, "H": None, "Vo": Decimal("NaN"), "ExRT": 1}.get(change, True)
    with pytest.raises((ValueError, loop.catalog.DatasetError)):
        loop.validate(rows, CODES, SESSIONS[:3], last)


@pytest.mark.parametrize("case", ["codes", "calendar", "sha", "rollback", "correction"])
def test_persistent_stop(env, case, monkeypatch):
    home, root = env
    add(root, 3)
    assert loop.run(home, True) == "HELD"
    add(root, 5, 3)
    if case in ("codes", "calendar"):
        path = home/"config.json"
        cfg = json.loads(path.read_bytes())
        cfg["codes" if case == "codes" else "contract_sessions"].pop(1)
        path.write_bytes(loop.encode(cfg))
    elif case == "correction":
        load = loop.catalog.load

        def changed(*args, **kwargs):
            rows = load(*args, **kwargs)
            rows[0]["Vo"] += 1
            return rows

        monkeypatch.setattr(loop.catalog, "load", changed)
    else:
        chain = loop.catalog._read_and_validate_version_chain
        calls = []

        def changed(fd):
            r = chain(fd)
            if case == "rollback":
                r["version"] = 0
            elif len(calls) == 2:
                r["version_sha256"] = "a"*64
            calls.append(1)
            return r

        monkeypatch.setattr(loop.catalog, "_read_and_validate_version_chain", changed)
    assert loop.main(["run", str(home)]) == 1
    assert record(home, 2)["status"] == "STOPPED"


def test_delay():
    assert loop.cutoff(DAYS, 110) == 26
    assert loop.eligible(DAYS, [23, 24, 25], 110) == [23]
    early, inner, train, outer = loop.split(DAYS, None)
    for fit, val in [(early, inner), (inner, outer), (train, outer)]:
        assert DAYS[fit[-1]+1] + loop.DELAY < DAYS[val[0]]
    assert loop.split(DAYS, DAYS[500].isoformat())[-1] == list(range(501, 521))
    bars = {(s, "x"): dict(C=100, O=100, H=110, L=90, Vo=1)
            for s in DAYS[6:26]+[DAYS[111]]}
    for c, label in [(99.8, 0), (100, 1), (100.2, 2)]:
        bars[DAYS[111], "x"]["C"] = c
        assert loop.dataset([110], DAYS, DAYS, ["x"], bars)[1].item() == label


@pytest.mark.parametrize("key,value", [("contract_confirmed", False), ("private_opt_in", 1),
                                       ("contract_expires_on", "2021-01-01"),
                                       ("contract_confirmed_on", "2098-01-01"),
                                       ("contract_expires_on", None)])
def test_contract(env, key, value, monkeypatch):
    home, root = env
    path = home/"config.json"
    path.write_bytes(loop.encode({**json.loads(path.read_bytes()), key: value}))
    monkeypatch.setattr(loop, "snapshot", lambda *a: pytest.fail("unauthorized"))
    assert loop.main(["run", str(home)]) == 1 and len(files(home)) == 1


def test_paths_lock(env):
    home, root = env
    assert loop.main([]) == 2
    with pytest.raises(ValueError):
        loop.directory(Path.cwd())
    link = home.parent/"link"
    link.symlink_to(home)
    assert loop.main(["run", str(link)]) == 1
    home.chmod(0o755)
    assert loop.main(["run", str(home)]) == 1
    home.chmod(0o700)
    fd = os.open(home, os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        assert loop.main(["run", str(home)]) == 3
    finally:
        os.close(fd)
    cfg = home/"config.json"
    cfg.chmod(0o644)
    assert loop.main(["run", str(home)]) == 1
    cfg.chmod(0o600)
    cfg.rename(root/"other")
    cfg.symlink_to(root/"other")
    assert loop.main(["run", str(home)]) == 1
    assert len(list(home.iterdir())) == 1


@pytest.mark.parametrize("case", ["truncate", "lost", "permissions", "collision"])
def test_output_protection(env, case):
    home, root = env
    add(root, 3)
    assert loop.run(home, True) == "HELD"
    path = home/"00000001.json"
    if case == "truncate":
        path.write_bytes(b"{}")
    elif case == "lost":
        path.unlink()
    elif case == "permissions":
        path.chmod(0o644)
    else:
        (home/"00000002.json").write_bytes(b"existing")
    before = files(home)
    assert loop.main(["run", str(home)]) == 1
    assert before == files(home)


def test_margin():
    base = dict(classes=3, daily_loss=[1]*20, log_loss=1, balanced_accuracy=0.5)
    assert not loop.improves(base, base)
    candidate = dict(base, daily_loss=[0.9]*14+[1]*6, log_loss=0.93)
    assert loop.improves(candidate, base)
    assert not loop.improves(dict(candidate, log_loss=0.995), base)
    assert not loop.improves(dict(candidate, daily_loss=[0.8]*13+[1]*7), base)


def test_publish_failure(env, monkeypatch, capsys):
    home, root = env
    add(root, 320)
    link = os.link

    def fail_final(src, dst, **kwargs):
        if dst == "00000002.json":
            raise OSError("sensitive details")
        link(src, dst, **kwargs)

    monkeypatch.setattr(os, "link", fail_final)
    assert loop.main(["run", str(home)]) == 1
    assert capsys.readouterr() == ("STOP\n", "")
    assert record(home, 1)["status"] == "RESERVED"
    assert (home/".pending").stat().st_mode & 0o777 == 0o600
    saved = files(home)
    assert loop.main(["run", str(home)]) == 1
    assert files(home) == saved


def test_plan_and_catalog_busy(env):
    home, root = env
    add(root, 3, AdjFactor=2)
    before = files(home)
    fd = os.open(root, os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        assert loop.main(["run", str(home)]) == 3
    finally:
        os.close(fd)
    assert loop.main(["plan", str(home)]) == 1
    assert before == files(home)


def test_expiry_during_evaluation(env, monkeypatch):
    home, root = env
    add(root, 320)

    def expired(*args):
        monkeypatch.setattr(loop, "today", lambda: date(2100, 1, 1))
        return {}

    monkeypatch.setattr(loop, "evaluate", expired)
    assert loop.main(["run", str(home)]) == 1
    assert record(home, 1)["status"] == "RESERVED"
    assert len(files(home)) == 2


def test_other_repository(env):
    home, _ = env
    (home.parent/".git").write_text("gitdir: elsewhere")
    with pytest.raises(ValueError):
        loop.directory(home)


@pytest.mark.parametrize("position", [0, 1])
@pytest.mark.parametrize("bad", ["classes", "nan", "inf"])
def test_training_gate(env, monkeypatch, position, bad):
    home, root = env
    add(root, 320)
    original = loop.dataset
    parts = loop.split(list(map(loop.day, SESSIONS[:320])), None)

    def altered(indices, *args):
        assert indices in (parts[0], parts[2])
        x, y = original(indices, *args)
        if indices == parts[position*2]:
            if bad == "classes":
                y[y == 2] = 1
            else:
                x[0, 0] = float(bad)
        return x, y

    monkeypatch.setattr(loop, "dataset", altered)
    assert loop.run(home, False) == "HELD"
    assert len(files(home)) == 1
    assert loop.run(home, True) == "HELD"
    assert record(home, 1)["viewed"] is None
    assert record(home, 1)["reason"] == "TRAINING_DATA_INVALID"


def test_candidate_failures_are_local(monkeypatch):
    np = loop.np
    data = np.ones((20, 5)), np.arange(20) % 3
    calls = iter(range(8))

    def predict(*args):
        i = next(calls)
        if i == 0:
            loop.warnings.warn("failed", loop.ConvergenceWarning)
        if i == 1:
            raise FloatingPointError
        if i == 2:
            return np.full((20, 3), np.nan)
        if i == 3:
            return np.tile([-1., 1., 1.], (20, 1))
        return np.full((20, 3), 1/3)

    monkeypatch.setattr(loop, "probabilities", predict)
    best, trials = loop.select(data, data)
    assert best and len(trials) == 8
    assert [v is None for _, v in trials] == [True]*4 + [False]*4
    monkeypatch.setattr(loop, "probabilities", lambda *args: np.zeros((20, 3)))
    assert loop.select(data, data)[0] is None

    def crash(*args):
        raise ValueError("unexpected")

    monkeypatch.setattr(loop, "probabilities", crash)
    with pytest.raises(ValueError):
        loop.select(data, data)


def test_uninitialized_then_lost_catalog(env):
    home, root = env
    assert loop.main(["run", str(home)]) == 3
    assert len(files(home)) == 1 and not os.listxattr(home)
    add(root, 3)
    assert loop.run(home, True) == "HELD"
    versions = root/loop.catalog.VERSIONS_DIR_NAME
    versions.rename(root/"saved")
    assert loop.main(["run", str(home)]) == 1
    versions.parent.joinpath("saved").rename(versions)
    assert record(home, 2)["reason"] == "CATALOG_INTEGRITY"
    assert loop.main(["run", str(home)]) == 1


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("err", [loop.errno.EINTR, loop.errno.EAGAIN, loop.errno.EIO])
def test_retry_allowlist(env, monkeypatch, wrapped, err, capsys):
    home, root = env
    add(root, 3)

    def fail(*args):
        exc = OSError(err, "private")
        if wrapped:
            raise loop.catalog.DatasetValidationError("private") from exc
        raise exc

    with monkeypatch.context() as patch:
        patch.setattr(loop.catalog, "_read_and_validate_version_chain", fail)
        retry = err == loop.errno.EINTR
        assert loop.main(["run", str(home)]) == (3 if retry else 1)
        assert capsys.readouterr() == ("BUSY\n" if retry else "STOP\n", "")
    if retry:
        assert len(files(home)) == 1
        assert loop.run(home, True) == "HELD"
    else:
        assert loop.main(["run", str(home)]) == 1
        assert b"private" not in loop.encode(record(home, 1)["reason"])


def test_calendar_prefix_including_future(env):
    home, root = env
    add(root, 3)
    path = home/"config.json"
    cfg = json.loads(path.read_bytes())
    cfg["contract_sessions"] = SESSIONS[:10]
    path.write_bytes(loop.encode(cfg))
    assert loop.run(home, True) == "HELD"
    first = record(home, 1)
    assert first["calendar_count"] == 10
    assert first["calendar_sha"] == loop.digest(loop.encode(SESSIONS[:10]))
    assert first["config_sha"] == loop.digest(path.read_bytes())
    assert first["recorded_at_jst"].endswith("+09:00")
    cfg["contract_sessions"] = SESSIONS[:20]
    path.write_bytes(loop.encode(cfg))
    assert loop.run(home, True) == "HELD"
    assert record(home, 2)["calendar_count"] == 20
    cfg["contract_sessions"].pop(15)
    path.write_bytes(loop.encode(cfg))
    before = files(home)
    assert loop.main(["plan", str(home)]) == 1
    assert files(home) == before
    assert loop.main(["run", str(home)]) == 1
    assert record(home, 3)["status"] == "STOPPED"


@pytest.mark.parametrize("missing", ["calendar_count", "calendar_sha"])
def test_legacy_journal_preserved(env, missing, monkeypatch):
    home, root = env
    add(root, 3)
    assert loop.run(home, True) == "HELD"
    old = record(home, 1)
    del old[missing]
    raw = loop.encode(old)
    (home/"00000001.json").write_bytes(raw)
    head = loop.digest(raw).encode()
    os.setxattr(home, loop.HEAD, head)
    before = files(home)
    monkeypatch.setattr(loop, "snapshot", lambda *a: pytest.fail("legacy read"))
    for mode in ("plan", "run"):
        assert loop.main([mode, str(home)]) == 1
        assert files(home) == before
        assert os.getxattr(home, loop.HEAD) == head


def test_git_guard_before_load(env, monkeypatch):
    home, root = env
    def reject(path):
        assert path == root
        raise loop.catalog.DatasetValidationError("root_not_git_ignored")

    monkeypatch.setattr(loop.catalog, "_verify_root_git_ignored", reject)
    monkeypatch.setattr(loop.catalog, "_locked_root", lambda *a, **k: pytest.fail("read"))
    assert loop.main(["plan", str(home)]) == 1
    assert len(files(home)) == 1
    assert loop.main(["run", str(home)]) == 1
    assert record(home, 1)["status"] == "STOPPED"


@pytest.mark.parametrize("failure", ["stat", "xattr"])
def test_output_preflight(env, monkeypatch, failure):
    home, root = env
    add(root, 3)
    original = loop.snapshot

    def changed(*args):
        result = original(*args)
        home.chmod(0o755)
        return result

    def unsupported(*args):
        raise OSError(loop.errno.ENOTSUP, "unsupported")

    if failure == "stat":
        monkeypatch.setattr(loop, "snapshot", changed)
    else:
        monkeypatch.setattr(os, "setxattr", unsupported)
    before = files(home)
    assert loop.main(["run", str(home)]) == 1
    assert before == files(home) and not os.listxattr(home)


@pytest.mark.parametrize("invalid", ["inner", "outer", "incumbent"])
def test_invalid_predictions_never_promote(env, monkeypatch, invalid):
    home, root = env
    add(root, 320)
    calls = []

    def predict(params, train, x):
        calls.append(params)
        i = len(calls)
        if ((invalid == "inner" and i <= 8) or (invalid == "outer" and i == 10)
                or (invalid == "incumbent" and i == 9)):
            return loop.np.full((len(x), 3), loop.np.nan)
        return loop.np.full((len(x), 3), 1/3)

    monkeypatch.setattr(loop, "probabilities", predict)
    assert loop.run(home, True) == "COMPLETED"
    final = record(home, 2)
    assert final["champion"] == loop.INITIAL and final["accepted"] is False
    assert (final["baseline"] is None) == (invalid == "incumbent")
    assert (final["challenger"] is None) == (invalid != "incumbent")
    assert final["reasons"] == [{"inner": "NO_VALID_TRIAL", "outer": "CANDIDATE_INVALID",
                                "incumbent": "INCUMBENT_INVALID"}[invalid]]
    assert len(calls) == (9 if invalid == "inner" else 10)
    loop.encode(final)
    assert (final["candidate"] is None) == (invalid == "inner")
    assert loop.run(home, True) == "NOOP"


def test_head_change_during_snapshot(env, monkeypatch):
    home, root = env
    add(root, 3)
    assert loop.run(home, True) == "HELD"
    add(root, 5, 3)
    original = loop.snapshot

    def changed(*args):
        result = original(*args)
        os.setxattr(home, loop.HEAD, b"changed")
        return result

    monkeypatch.setattr(loop, "snapshot", changed)
    before = files(home)
    assert loop.main(["run", str(home)]) == 1
    assert files(home) == before
    assert os.getxattr(home, loop.HEAD) == b"changed"


def rewrite_chain(home, edit):
    previous = None
    for i, path in enumerate(sorted(home.glob("[0-9]*.json")), 1):
        row = record(home, i)
        edit(i, row)
        row["previous"] = previous
        raw = loop.encode(row)
        path.write_bytes(raw)
        previous = loop.digest(raw)
    os.setxattr(home, loop.HEAD, previous.encode())


def legacy(home):
    def strip(i, row):
        del row["calendar_sha"], row["calendar_count"]
    rewrite_chain(home, strip)


def preserved(home):
    return files(home), {k: os.getxattr(home, k) for k in os.listxattr(home)}


@pytest.mark.parametrize("end", [3, 320, 325])
def test_anchor_cycle(env, monkeypatch, end):
    home, root = env
    add(root, min(end, 320))
    assert loop.run(home, True) == ("HELD" if end == 3 else "COMPLETED")
    if end > 320:
        add(root, end, 320)
        assert loop.run(home, True) == "HELD"
    legacy(home)
    n = len(files(home))-1
    last = record(home, n)
    before = preserved(home)
    source = files(root)
    with monkeypatch.context() as patch:
        for name in ("split", "prepare", "select", "evaluate", "dataset"):
            patch.setattr(loop, name, lambda *a: pytest.fail("unexpected training path"))
        for mode in ("plan", "run"):
            assert loop.main([mode, str(home)]) == 1
            assert preserved(home) == before
        assert loop.main(["anchor-calendar", str(home)]) == 0
        anchor = record(home, n+1)
        assert anchor["status"] == "ANCHORED"
        assert all(anchor[k] == last[k] for k in
                   ("version", "sha", "count", "history", "viewed", "champion"))
        assert anchor["calendar_count"] == len(SESSIONS)
        assert anchor["calendar_sha"] == loop.digest(loop.encode(SESSIONS))
        assert anchor["previous"].encode() == before[1][loop.HEAD]
        assert all(p.read_bytes() == b for p, b in before[0].items())
        assert files(root) == source
        anchored = preserved(home)
        assert loop.main(["anchor-calendar", str(home)]) == 1
        assert loop.run(home, True) == "NOOP"
        assert preserved(home) == anchored
    add(root, 340, end)
    assert loop.run(home, True) == "COMPLETED"
    final = record(home, n+3)
    assert final["incumbent"] == last["champion"]
    assert not last["viewed"] or final["start"] > last["viewed"]
    assert loop.run(home, True) == "NOOP"


@pytest.mark.parametrize("case", [
    "empty", "modern", "RESERVED", "STOPPED", "ahead", "sha", "history", "count",
    "calendar", "contract", "permissions", "head", "partial", "champion", "depth",
    "broken", "empty_catalog", "qualification", "config_changed", "busy", "eintr",
])
def test_anchor_refusal(env, monkeypatch, case):
    home, root = env
    if case != "empty":
        add(root, 3)
        assert loop.run(home, True) == "HELD"
        if case != "modern":
            legacy(home)
    if case == "ahead":
        add(root, 4, 3)
    elif case == "empty_catalog":
        (root/loop.catalog.VERSIONS_DIR_NAME).rename(root/"saved")
    elif case in ("calendar", "contract"):
        path = home/"config.json"
        cfg = json.loads(path.read_bytes())
        if case == "calendar":
            cfg["contract_sessions"].pop(1)
        else:
            cfg["contract_confirmed"] = False
        path.write_bytes(loop.encode(cfg))
    elif case == "permissions":
        home.chmod(0o755)
    elif case == "head":
        os.setxattr(home, loop.HEAD, b"x")
    elif case == "broken":
        (home/"00000001.json").write_bytes(b"{}")
    elif case in ("qualification", "config_changed", "eintr"):
        load = loop.catalog.load

        def changed(*a, **kw):
            rows = load(*a, **kw)
            if case == "qualification":
                rows[0]["rights_verified"] = True
            elif case == "eintr":
                raise InterruptedError(loop.errno.EINTR, "interrupted")
            else:
                path = home/"config.json"
                path.write_bytes(path.read_bytes()+b" ")
            return rows
        monkeypatch.setattr(loop.catalog, "load", changed)
    elif case == "busy":
        def busy(*a, **kw):
            raise loop.catalog.DatasetLockError("root_lock_unavailable") from BlockingIOError(
                loop.errno.EAGAIN, "busy")
        monkeypatch.setattr(loop.catalog, "_locked_root", busy)
    elif case not in ("empty", "modern"):
        changes = {
            "sha": dict(sha="0"*64), "history": dict(history="0"*64), "count": dict(count=2),
            "partial": dict(calendar_count=3), "champion": dict(champion=True),
            "depth": dict(champion=dict(kind="forest", depth=7)),
            "STOPPED": dict(status="STOPPED"),
            "RESERVED": dict(status="RESERVED", start=SESSIONS[0], viewed=SESSIONS[1],
                             label_end=SESSIONS[2]),
        }
        rewrite_chain(home, lambda i, row: row.update(changes[case]))
    before, attrs = preserved(home)
    assert loop.main(["anchor-calendar", str(home)]) == (3 if case == "busy" else 1)
    if case == "config_changed":
        before[home/"config.json"] += b" "
    assert preserved(home) == (before, attrs)


@pytest.mark.parametrize("case", ["none", "back", "invalid", "outside", "overlap", "chain"])
def test_anchor_timeline(env, case):
    home, root = env
    add(root, 320)
    assert loop.run(home, True) == "COMPLETED"
    end = 340 if case == "overlap" else 321
    add(root, end, 320)
    assert loop.run(home, True) == ("COMPLETED" if end == 340 else "HELD")
    legacy(home)

    def change(i, row):
        if case in ("none", "back") and i == 3:
            row["viewed"] = None if case == "none" else SESSIONS[317]
        if case in ("invalid", "outside"):
            row["viewed"] = "2021-02-30" if case == "invalid" else SESSIONS[320]
            if i < 3:
                row["label_end"] = SESSIONS[321]
        if case == "overlap" and i >= 3:
            row["start"] = SESSIONS[318]
    rewrite_chain(home, change)
    if case == "chain":
        path = home/"00000001.json"
        path.write_bytes(path.read_bytes()+b" ")
    before = preserved(home)
    assert loop.main(["anchor-calendar", str(home)]) == 1
    assert preserved(home) == before


@pytest.mark.parametrize("case", ["old_again", "double", "no_anchor"])
def test_schema_transition(env, case):
    home, root = env
    add(root, 3)
    assert loop.run(home, True) == "HELD"
    legacy(home)
    assert loop.main(["anchor-calendar", str(home)]) == 0
    add(root, 4, 3)
    assert loop.run(home, True) == "HELD"

    def change(i, row):
        if i == 3 and case == "old_again":
            del row["calendar_sha"], row["calendar_count"]
        if i == 3 and case == "double":
            row.update(record(home, 2))
        if i == 2 and case == "no_anchor":
            row["status"] = "HELD"
    rewrite_chain(home, change)
    before = preserved(home)
    for mode in ("plan", "run", "anchor-calendar"):
        assert loop.main([mode, str(home)]) == 1
        assert preserved(home) == before


@pytest.mark.parametrize("failure", ["outer_classes", "convergence", "max_iter", "future", "inf"])
def test_model_boundaries(env, monkeypatch, failure):
    home, root = env
    add(root, 320)
    dataset = loop.dataset
    predict = loop.probabilities
    calls = []

    def altered(indices, *args):
        x, y = dataset(indices, *args)
        if indices[0] == 299:
            assert record(home, 1)["status"] == "RESERVED"
            if failure == "outer_classes":
                y[y == 2] = 1
        return x, y

    def predictions(params, train, x):
        calls.append(params)
        if failure == "inf":
            return loop.np.full((len(x), 3), loop.np.inf)
        if failure == "convergence" and len(calls) == 9:
            loop.warnings.warn("failed", loop.ConvergenceWarning)
        return predict(params, train, x)

    monkeypatch.setattr(loop, "dataset", altered)
    monkeypatch.setattr(loop, "probabilities", predictions)
    if failure == "max_iter":
        fit = loop.LogisticRegression.fit

        def capped(self, *args, **kwargs):
            result = fit(self, *args, **kwargs)
            self.n_iter_[:] = self.max_iter
            return result
        monkeypatch.setattr(loop.LogisticRegression, "fit", capped)
    if failure == "future":
        select = loop.select

        def noisy(*args):
            loop.warnings.warn("deprecated", FutureWarning)
            loop.warnings.warn("deprecated", DeprecationWarning)
            return select(*args)
        monkeypatch.setattr(loop, "select", noisy)
        with pytest.warns((FutureWarning, DeprecationWarning)) as caught:
            assert loop.run(home, True) == "COMPLETED"
        assert len(caught) >= 2
    else:
        assert loop.run(home, True) == "COMPLETED"
    final = record(home, 2)
    loop.encode(final)
    if failure != "future":
        assert final["champion"] == loop.INITIAL and final["accepted"] is False
        if failure == "outer_classes":
            assert final["baseline"]["classes"] == 2
            assert final["reasons"] == ["OUTER_CLASS_MISSING"]
        else:
            assert final["baseline"] is None and "INCUMBENT_INVALID" in final["reasons"]
        if failure == "inf":
            assert final["challenger"] is None and final["candidate"] is None
            assert all(v is None for _, v in final["trials"])
    n = len(calls)
    assert loop.run(home, True) == "NOOP" and len(calls) == n


@pytest.mark.parametrize("where,err,expected", [
    ("home", loop.errno.ENOLCK, 1), ("home", loop.errno.EWOULDBLOCK, 3),
    ("catalog", loop.errno.ENOLCK, 1), ("catalog", loop.errno.EAGAIN, 3),
    ("wrong_code", loop.errno.EAGAIN, 1), ("file", loop.errno.EAGAIN, 1),
])
def test_contention_only(env, monkeypatch, where, err, expected):
    home, root = env
    add(root, 3)

    def fail(*args, **kwargs):
        if where in ("home", "file"):
            raise OSError(err, "failure")
        code = "root_lock_failed" if where == "wrong_code" else "root_lock_unavailable"
        raise loop.catalog.DatasetLockError(code) from OSError(err, "failure")

    if where == "home":
        monkeypatch.setattr(fcntl, "flock", fail)
    elif where == "file":
        monkeypatch.setattr(loop.catalog, "_read_regular_file", fail)
    else:
        monkeypatch.setattr(loop.catalog, "_locked_root", fail)
    assert loop.main(["run", str(home)]) == expected
    if expected == 3 or where == "home":
        assert len(files(home)) == 1 and not os.listxattr(home)
    else:
        assert record(home, 1)["status"] == "STOPPED"


@pytest.mark.parametrize("target", ["input", "output"])
def test_directory_replaced_before_open(env, monkeypatch, target):
    home, root = env
    add(root, 3)
    path = root if target == "input" else home
    original = os.open
    moved = path.parent/"moved"

    def swap(name, *args, **kwargs):
        if name == path and not moved.exists():
            path.rename(moved)
            path.mkdir(mode=0o700)
            if path == home:
                config = path/"config.json"
                config.write_bytes((moved/"config.json").read_bytes())
                config.chmod(0o600)
        return original(name, *args, **kwargs)

    monkeypatch.setattr(os, "open", swap)
    monkeypatch.setattr(loop.catalog, "_read_and_validate_version_chain",
                        lambda *a: pytest.fail("read after replacement"))
    assert loop.main(["run", str(home)]) == 1
    assert moved.exists()
    if target == "input":
        assert record(home, 1)["status"] == "STOPPED"
    else:
        assert preserved(home)[1] == preserved(moved)[1] == {}


@pytest.mark.parametrize("result", [(1, ""), (0, "false")])
def test_git_discovery_failure(env, monkeypatch, result):
    _, root = env
    git = loop.catalog.subprocess
    git.run(["git", "init", "-q", str(root.parent)], check=True)
    monkeypatch.setattr(git, "run", lambda *a, **kw: git.CompletedProcess(a, *result))
    with pytest.raises(loop.catalog.DatasetValidationError, match="git_check_failed"):
        loop.catalog._verify_root_git_ignored(root)


def test_git_ignored_and_untracked_only(env, monkeypatch):
    _, root = env
    repo = root.parent
    git = loop.catalog.subprocess
    run = git.run
    run(["git", "init", "-q", str(repo)], check=True)
    (repo/".gitignore").write_text("input/\n")
    loop.catalog._verify_root_git_ignored(root)
    (root/"synthetic").write_text("fixture")
    run(["git", "-C", str(repo), "add", "-f", "--", "input/synthetic"], check=True)
    keys = {"GIT_DIR", "GIT_WORK_TREE", "GIT_CEILING_DIRECTORIES", "GIT_INDEX_FILE",
            "GIT_COMMON_DIR"}
    for key in keys:
        monkeypatch.setenv(key, str(repo/"fake"))

    def checked(*args, **kwargs):
        assert keys.isdisjoint(kwargs["env"])
        return run(*args, **kwargs)
    monkeypatch.setattr(git, "run", checked)
    with pytest.raises(loop.catalog.DatasetValidationError, match="root_contains_git_tracked_files"):
        loop.catalog._verify_root_git_ignored(root)


@pytest.mark.parametrize("case", ["expiry", "probe", "head_change", "old_version"])
def test_anchor_preflight(env, monkeypatch, case):
    home, root = env
    add(root, 3)
    assert loop.run(home, True) == "HELD"
    legacy(home)
    load = loop.catalog.load
    if case == "old_version":
        read = loop.catalog._read_regular_file

        def changed(fd, name, *args, **kwargs):
            raw = read(fd, name, *args, **kwargs)
            return raw+b" " if name == "v000001.json" else raw
        monkeypatch.setattr(loop.catalog, "_read_regular_file", changed)
    elif case == "probe":
        def fail(*args):
            raise OSError(loop.errno.ENOTSUP, "unsupported")
        monkeypatch.setattr(os, "setxattr", fail)
    else:
        def altered(*args, **kwargs):
            rows = load(*args, **kwargs)
            if case == "expiry":
                monkeypatch.setattr(loop, "today", lambda: date(2100, 1, 1))
            else:
                os.setxattr(home, loop.HEAD, b"external change")
            return rows
        monkeypatch.setattr(loop.catalog, "load", altered)
    before, attrs = preserved(home)
    assert loop.main(["anchor-calendar", str(home)]) == 1
    if case == "head_change":
        attrs[loop.HEAD] = b"external change"
    assert preserved(home) == (before, attrs)
