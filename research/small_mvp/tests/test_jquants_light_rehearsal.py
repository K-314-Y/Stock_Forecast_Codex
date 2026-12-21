import fcntl
import json
import os
import shutil
import socket
from dataclasses import replace
from datetime import datetime, date

import pytest

from research.small_mvp import jquants_light_rehearsal as r
from research.small_mvp import jquants_light_policy as p
from research.small_mvp.tests.test_jquants_history_collector import FakeClient, ROW, c

NOW = datetime(2025, 6, 2, 6, tzinfo=p.JST)
CONTRACT = p.Contract(date(2025, 1, 1), NOW.date()+p.DAY, True, True, True, True)
DAYS = [date(2024, 1, 1)+i*p.DAY for i in range(170) if i % 7 < 5]
PIN = p.EvaluationPolicy(DAYS[78])


@pytest.fixture
def account(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("network")
    for name in ("socket", "getaddrinfo", "create_connection"):
        monkeypatch.setattr(socket, name, forbidden)
    obj = r.create_fixture(CONTRACT, PIN, [PIN.floor, DAYS[10]], NOW)
    try:
        yield obj
    finally:
        shutil.rmtree(obj.root)


def fake():
    names = list(map(str, DAYS))
    client = FakeClient([{"data": [dict(ROW, Date=s, C=99+i%3, Vo=10+i)
                                    for i, s in enumerate(names)]}])
    rows, _ = c.fetch_code(client, r.CODE, names[0], names[-1], names)
    return rows


def run(account, rows=None, pin=PIN, clock=lambda: NOW):
    return r.rehearse(account, pin, fake()[:100] if rows is None else rows, clock)


def test_learning(account):
    assert run(account) == "COMPLETED"
    job = account.root/"job"
    first = job/"00000001.json.COMPLETED"
    data = first.read_bytes()
    entry = json.loads(data)
    assert entry["notice"]["execution_eligible"] is False
    assert entry["label_end"] == str(DAYS[99])
    result = entry["result"]
    assert {params["kind"] for params, _ in result["trials"]} == {"logistic", "forest"}
    assert len(result["baseline"]["daily_loss"]) == 20
    assert run(account) == "HELD"
    assert run(account, fake()) == "COMPLETED"
    second = json.loads((job/"00000002.json.COMPLETED").read_bytes())
    assert second["start"] == str(DAYS[100])
    assert first.read_bytes() == data
    assert run(account, fake()) == "HELD"
    first.unlink()
    with pytest.raises(OSError):
        run(account, fake())


@pytest.mark.parametrize("kind", ["mode", "link", "symlink", "floor", "residue", "head",
                                  "profile", "directory", "owner", "expired", "swap"])
def test_refusal(account, kind, monkeypatch):
    root = account.root
    cfg = root/"config.json"
    pin = PIN
    now = NOW
    if kind == "mode":
        cfg.chmod(0o640)
    if kind == "link":
        os.link(cfg, root/"job"/"alias")
    if kind == "symlink":
        cfg.unlink()
        cfg.symlink_to(root/"free_fixture.json")
    if kind == "floor":
        pin = replace(PIN, floor=DAYS[77])
    if kind == "residue":
        (root/"raw"/".pending").touch()
    if kind == "head":
        os.removexattr(root, r.HEAD)
    if kind == "profile":
        cfg.write_bytes(cfg.read_bytes().replace(b"LIGHT_OFFLINE_V1", b"FREE"))
    if kind == "directory":
        (root/"catalog").rmdir()
        (root/"catalog").symlink_to(root/"raw")
    if kind == "owner":
        uid = os.geteuid()
        monkeypatch.setattr(os, "geteuid", lambda: uid+1)
    if kind == "expired":
        now += p.DAY
    if kind == "swap":
        (root/"free_fixture.json").write_bytes(b'["2024-01-01"]')
    with pytest.raises((ValueError, OSError)):
        run(account, pin=pin, clock=lambda: now)


def test_account_lock_and_independent_floor(account):
    with pytest.raises(ValueError):
        r.create_fixture(CONTRACT, PIN, [DAYS[79], DAYS[20]], NOW)
    fd = os.open(account.root, os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        with pytest.raises(BlockingIOError):
            run(account)
    finally:
        os.close(fd)


@pytest.mark.parametrize("change", [None, {"Vo": 0}, {"AdjFactor": -2}, {"AdjFactor": None}, {"AdjFactor": 0}, {"C": None}])
def test_bad_input(account, change):
    rows = fake()
    if change:
        rows[30].update(change)
    else:
        rows.pop(30)
    with pytest.raises((ValueError, r.loop.catalog.DatasetValidationError)):
        run(account, rows)
    assert not list((account.root/"raw").iterdir())


def test_interruption(account, monkeypatch):
    def crash(*args, **kwargs):
        raise RuntimeError
    monkeypatch.setattr(r.loop, "evaluate", crash)
    with pytest.raises(RuntimeError):
        run(account)
    assert (account.root/"job"/"00000001.json.RESERVED").exists()
    with pytest.raises(OSError):
        run(account)


@pytest.mark.parametrize("change", ["mode", "tail", "contract", "extra", "link"])
def test_drift_during_evaluation(account, change, monkeypatch):
    job = account.root/"job"
    reservation = job/"00000001.json.RESERVED"
    now = NOW

    def drift(*args, **kwargs):
        nonlocal now
        if change == "mode":
            reservation.chmod(0o644)
        if change == "tail":
            reservation.write_bytes(reservation.read_bytes()+b" ")
        if change == "contract":
            now += p.DAY
        if change == "extra":
            (job/".pending").touch()
        if change == "link":
            os.link(reservation, account.root/"raw"/"alias")
        return {"champion": r.loop.INITIAL}

    monkeypatch.setattr(r.loop, "evaluate", drift)
    with pytest.raises((ValueError, OSError)):
        run(account, clock=lambda: now)
    assert not (job/"00000001.json.COMPLETED").exists()


def test_calendar_bounds(account):
    rows = fake()
    rows[-1]["Date"] = str(NOW.date())
    with pytest.raises(ValueError):
        run(account, rows)
    rows = fake()
    rows[0]["Date"] = "2020-06-15"
    with pytest.raises(ValueError):
        run(account, rows)
    assert not list((account.root/"job").iterdir())


def test_monday_and_rolling_edge():
    assert p.plan(NOW).chunks[-1][1] == date(2025, 5, 30)
    assert p.plan(NOW).chunks[0][0] == date(2020, 6, 16)


def test_feature_window():
    sessions = [str(d) for d in DAYS]
    bars = {(s, r.CODE): dict(ROW, C=100+i) for i, s in enumerate(sessions)}
    x, _ = r.loop.dataset([30], DAYS, sessions, [r.CODE], bars, r._feature_end)
    assert x[0, 0] == 129/110


def test_exact_light_window():
    from decimal import Decimal, localcontext
    from fractions import Fraction

    rows = [dict(ROW, Vo=1) for _ in range(20)]
    for i, factor in [(0, 7), (4, Decimal(".04")), (8, Decimal(".5")), (10, 2), (19, 3)]:
        rows[i]["AdjFactor"] = factor
    before = [row.copy() for row in rows]
    with localcontext() as ctx:
        ctx.prec = 3
        adjusted = r.loop._light_window(rows)
    assert rows == before
    for i, scale in enumerate([Fraction(3, 25)]*4 + [3]*4 + [6]*2 + [3]*9 + [1]):
        for field in ("O", "H", "L", "C"):
            assert adjusted[i][field] == ROW[field]*scale
        assert adjusted[i]["Vo"] == Fraction(1, scale)


def test_light_features_and_future():
    from decimal import Decimal

    sessions = list(map(str, DAYS))
    bars = {(s, r.CODE): dict(ROW, Vo=Decimal("1.5")) for s in sessions}
    args = [30], DAYS, sessions, [r.CODE], bars, r._feature_end
    x, y = r.loop.dataset(*args, light=True)
    free_x, free_y = r.loop.dataset(*args)
    assert (x == free_x).all() and (y == free_y).all()
    bars[sessions[29], r.CODE]["AdjFactor"] = Decimal(".5")
    with pytest.raises(ValueError):
        r.loop.dataset(*args)
    x, y = r.loop.dataset(*args, light=True)
    assert x.tolist() == [[2, 2, 105/100, 110/90, 20/39]]
    for i in (30, 31, 32):
        bars[sessions[i], r.CODE].update(AdjFactor=3, O=105, C=95, Vo=300)
    later, changed = r.loop.dataset(*args, light=True)
    assert (later == x).all() and changed.item() == 0 and y.item() == 2


def test_fractional_rehearsal(account):
    rows = fake()
    rows[60]["AdjFactor"] = .5
    assert run(account, rows[:100]) == "COMPLETED"
    assert run(account, rows) == "COMPLETED"
