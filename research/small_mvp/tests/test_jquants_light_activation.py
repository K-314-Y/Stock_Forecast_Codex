import fcntl
import os
import socket
from datetime import datetime
from unittest.mock import Mock

import pytest

from research.small_mvp import jquants_light_activation as light
from research.small_mvp.tests.test_private_history_loop import SESSIONS, add, files, record
from research.small_mvp.tests.test_jquants_history_collector import ROW

loop = light.loop
CODES = ["12340", "56780"]
NOW = datetime(2021, 2, 10, 6, tzinfo=loop.JST)


def save(home, cfg):
    path = home/"config.json"
    path.write_bytes(loop.encode(cfg))
    path.chmod(0o600)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr("research.small_mvp.tests.test_private_history_loop.CODES", CODES)
    monkeypatch.setattr(socket.socket, "connect", lambda *a: pytest.fail("network"))
    monkeypatch.setattr(light.bridge.auto, "load_env", Mock(side_effect=AssertionError))
    home, old = tmp_path/"light", tmp_path/"old"
    for path in (home, old, home/"dataset", home/"journal"):
        path.mkdir(mode=0o700)
    fd = os.open(old, os.O_DIRECTORY)
    try:
        _, append, _ = loop.journal(fd, clock=lambda: NOW)
        for i in (220, 240):
            meta = dict(config_sha="a"*64, calendar_sha="b"*64, calendar_count=400,
                        count=i+1, version=i, history="d"*64, sha="e"*64,
                        champion=loop.INITIAL, start=SESSIONS[i-20], viewed=SESSIONS[i-1],
                        label_end=SESSIONS[i])
            append("RESERVED", **meta)
            append("COMPLETED", **meta)
    finally:
        os.close(fd)
    first = loop.day(SESSIONS[0])
    days = [first + i*light.policy.DAY for i in range(420)]
    calendar = dict(source=light.bridge.auto.CALENDAR_SOURCE, retrieved_at=NOW.isoformat(),
                    days=[dict(Date=str(d), HolDiv=str(int(d.weekday() < 5))) for d in days],
                    **{"from": str(first), "to": str(days[-1])})
    cfg = dict(profile=light.PROFILE, codes=CODES, approved=True, free_journal=str(old),
               calendar=calendar, contract=dict(confirmed=True, confirmed_on="2021-01-01",
               expires_on="2021-03-01", private_use=True, direct=True, exclusive=True))
    save(home, cfg)
    return home, old, cfg


def run(home, action="plan", seal=None, **kw):
    kw.setdefault("clock", lambda: NOW)
    kw.setdefault("system", lambda: light.STOPPED)
    return light.run(home, action, seal=seal, **kw)


def init(home):
    return run(home, "init", run(home)["seal"])["seal"]


def test_real_loop(setup):
    home, old, _ = setup
    before = files(old)
    root = home/"dataset"
    add(root, 261)
    seal = init(home)
    held = run(home, "learn", seal)
    assert held["status"] == "HELD"
    add(root, 262, 261)
    done = run(home, "learn", held["seal"])
    assert done["status"] == "COMPLETED"
    row = record(home/"journal", 3)
    assert row["notice"]["floor"] == SESSIONS[240]
    assert row["start"] == SESSIONS[241] and row["label_end"] == SESSIONS[261]
    assert len(row["trials"]) == 8 and not row["notice"]["is_pit"]
    assert run(home, "learn", done["seal"])["status"] == "NOOP"
    with pytest.raises(ValueError):
        run(home, "learn", held["seal"])
    add(root, 283, 262)
    assert run(home, "learn", done["seal"])["status"] == "COMPLETED"
    assert record(home/"journal", 5)["start"] == SESSIONS[262]
    assert files(old) == before


def test_crash(setup, monkeypatch):
    home, _, _ = setup
    add(home/"dataset", 270)
    seal = init(home)
    monkeypatch.setattr(loop, "evaluate", Mock(side_effect=RuntimeError))
    with pytest.raises(RuntimeError):
        run(home, "learn", seal)
    assert record(home/"journal", 1)["status"] == "RESERVED"
    with pytest.raises(ValueError):
        run(home)


@pytest.mark.parametrize("fault", ["approved", "confirmed", "direct", "exclusive", "private_use",
                                   "expires_on", "confirmed_on", "mode", "identity", "head",
                                   "lock", "timer", "enabled", "service", "clock", "config",
                                   "account_lock", "pending", "free_lock", "seal", "anchor", "link"])
def test_before_credentials(setup, fault, monkeypatch):
    home, old, cfg = setup
    seal = init(home)
    options = {}
    fd = None
    if fault in cfg["contract"]:
        cfg["contract"][fault] = str(NOW.date()) if fault == "expires_on" else (
            "2021-02-11" if fault == "confirmed_on" else False)
        save(home, cfg)
    elif fault == "approved":
        cfg["approved"] = 1
        save(home, cfg)
    elif fault == "mode":
        (home/"config.json").chmod(0o400)
    elif fault == "identity":
        (home/"dataset").rename(home/"backup")
        (home/"backup").rename(old.parent/"backup")
        (home/"dataset").mkdir(mode=0o700)
    elif fault == "head":
        os.setxattr(old, loop.HEAD, b"0"*64)
    elif fault == "anchor":
        os.removexattr(home, light.ANCHOR)
    elif fault == "link":
        os.link(home/"config.json", old.parent/"alias")
    elif fault == "pending":
        (old/".pending").touch()
    elif fault in ("lock", "free_lock", "account_lock"):
        fd = os.open(home if fault == "lock" else old if fault == "free_lock" else home.parent, os.O_DIRECTORY)
        fcntl.flock(fd, fcntl.LOCK_EX)
    elif fault in ("timer", "enabled", "service"):
        state = list(light.STOPPED)
        state[["enabled", "timer", "service"].index(fault)] = "active"
        options["system"] = lambda: tuple(state)
    elif fault == "clock":
        options["clock"] = lambda: NOW.replace(tzinfo=None)
    elif fault == "config":
        save(home, dict(cfg, codes=CODES[:1]))
    else:
        seal = "0"*64
    factory = Mock(side_effect=AssertionError)
    monkeypatch.setattr(light.bridge.auto, "DailyConnection", factory)
    try:
        with pytest.raises((ValueError, OSError)):
            run(home, "acquire", seal, connect=light.daily_connection, **options)
    finally:
        if fd is not None:
            os.close(fd)
    light.bridge.auto.load_env.assert_not_called()
    factory.assert_not_called()


def fake_client(cfg, calls):
    class Client:
        def _page(self, params, **kw):
            calls.append(params)
            rows = [r for r in cfg["calendar"]["days"] if params["from"] <= r["Date"] <= params["to"]]
            if not kw:
                rows = [dict(ROW, Date=r["Date"], Code=params["code"], Vo=101.5,
                             O=100.1, H=110.2, L=90.3, C=99+i%3, AdjFactor=1.0)
                        for i, r in enumerate(rows) if r["HolDiv"] == "1"]
            return dict(data=rows), dict(response_body_sha256="a"*64, response_body_bytes=42,
                                         retrieved_at=NOW.isoformat())

    return Client()


def test_acquire(setup):
    home, _, cfg = setup
    calls = []
    seal = init(home)
    run(home, "acquire", seal, connect=lambda _: fake_client(cfg, calls))
    assert len(calls) == 3
    assert run(home, "acquire", seal, connect=lambda _: fake_client(cfg, calls))["status"] == "NO_OP"
    assert len(calls) == 3
    assert run(home, "learn", seal)["status"] == "COMPLETED"


@pytest.mark.parametrize("fault", ["reserved", "stop", "broken", "duplicate", "rollback"])
def test_free_chain(setup, fault):
    home, old, _ = setup
    path = old/"00000004.json"
    if fault == "reserved":
        path.unlink()
        os.setxattr(old, loop.HEAD, loop.digest((old/"00000003.json").read_bytes()).encode())
    elif fault == "broken":
        (old/"00000001.json").write_bytes(b"{}")
    else:
        row = record(old, 4)
        if fault == "stop":
            row["status"] = "STOPPED"
        else:
            row["label_end"] = SESSIONS[220 if fault == "duplicate" else 219]
        path.write_bytes(loop.encode(row))
        os.setxattr(old, loop.HEAD, loop.digest(path.read_bytes()).encode())
    with pytest.raises((ValueError, KeyError)):
        run(home)


def test_latched_stop(setup):
    home, _, _ = setup
    add(home/"dataset", 270, Vo=0)
    seal = init(home)
    with pytest.raises(ValueError):
        run(home, "learn", seal)
    assert record(home/"journal", 1)["status"] == "STOPPED"
    with pytest.raises(ValueError):
        run(home)


def test_time_boundary(setup):
    home, _, _ = setup
    assert run(home)["through"] == "2021-02-09"
    assert run(home, clock=lambda: NOW.replace(day=11, hour=5))["through"] == "2021-02-09"


def test_hardlinked_bar(setup):
    home, _, _ = setup
    add(home/"dataset", 265)
    seal = init(home)
    bar = next((home/"dataset").glob("jquants_history_*/12340.json"))
    os.link(bar, home.parent/"copy")
    with pytest.raises(ValueError):
        run(home, "learn", seal)


def test_adapter_with_stub(setup, monkeypatch):
    home, _, cfg = setup
    seal = init(home)
    events = []

    class Stub:
        def __init__(self, key, **kw):
            assert kw == dict(rpm=4, max_attempts=1)
            events.append("open")

        def _wait_for_request(self):
            events.append("wait")

        def _page(self, params, **kw):
            self._wait_for_request()
            events.append("request")
            # A contrary official calendar must stop before bars.
            rows = [dict(r, HolDiv="0") for r in cfg["calendar"]["days"]
                    if params["from"] <= r["Date"] <= params["to"]]
            return dict(data=rows), dict(response_body_sha256="b"*64, response_body_bytes=12,
                                         retrieved_at=NOW.isoformat())

    monkeypatch.setattr(light.bridge.auto, "DailyConnection", Stub)
    monkeypatch.setattr(light.bridge.auto, "load_env", lambda: events.append("stub"))
    monkeypatch.setattr(light, "sleep", lambda seconds: events.append(seconds))
    with pytest.raises(ValueError):
        run(home, "acquire", seal, connect=light.daily_connection)
    assert events == [15, "stub", "open", "wait", "request"]
    assert not files(home/"dataset")


def test_generated_free_journal(setup, monkeypatch):
    home, _, cfg = setup
    old, root = home.parent/"free_job", home.parent/"free_data"
    for path in (old, root):
        path.mkdir(mode=0o700)
    now = NOW.replace(month=5)

    class Fixed(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(loop, "datetime", Fixed)
    save(old, dict(contract_confirmed=True, private_opt_in=True, contract_confirmed_on="2020-01-01",
                   contract_expires_on="2022-01-01", codes=CODES, catalog_root=str(root),
                   contract_sessions=SESSIONS))
    add(root, 320)
    assert loop.run(old, True) == "COMPLETED"
    add(root, 340, 320)
    assert loop.run(old, True) == "COMPLETED"
    add(root, 341, 340)
    assert loop.run(old, True) == "HELD"
    before = files(old)
    cfg["contract"]["expires_on"] = "2021-06-01"
    save(home, dict(cfg, free_journal=str(old)))
    assert run(home, clock=lambda: now)["floor"] == SESSIONS[339]
    assert files(old) == before


def test_external_seal_rejects_local_rollback(setup):
    home, _, _ = setup
    add(home/"dataset", 261)
    seal = init(home)
    held = run(home, "learn", seal)
    job = home/"journal"
    (job/"00000001.json").unlink()
    os.removexattr(job, loop.HEAD)
    with pytest.raises(ValueError):
        run(home, "learn", held["seal"])
    with pytest.raises(ValueError):
        run(home)


def test_clock_reversal(setup):
    home, _, _ = setup
    seal = init(home)
    ticks = iter([NOW, NOW.replace(hour=5)])
    with pytest.raises(ValueError):
        run(home, "acquire", seal, connect=light.daily_connection, clock=lambda: next(ticks))
    light.bridge.auto.load_env.assert_not_called()


def test_five_year_adjusted_resume(setup):
    from decimal import Decimal

    home, old, cfg = setup
    before = files(old)
    start = light.policy.rolling_floor(NOW.date())
    stop = NOW.date() - light.policy.DAY
    days = [start + i*light.policy.DAY for i in range((stop-start).days+1)]
    calendar = cfg["calendar"]
    calendar.update({"from": str(start), "to": str(stop)}, days=[
        dict(Date=str(d), HolDiv=str(int(d.weekday() < 5 and i % 31 != 0)))
        for i, d in enumerate(days)])
    sessions = [r["Date"] for r in calendar["days"] if r["HolDiv"] == "1"]
    assert 1240 <= len(sessions) <= 1270
    save(home, cfg)
    seal = init(home)
    calls = []
    client = fake_client(cfg, calls)
    page = client._page
    boundary = next(s for s in sessions if loop.day(s) >= start + 730*light.policy.DAY)
    events = {boundary: .5, sessions[-50]: 3, sessions[-12]: .04}
    fault = "missing"

    def adjusted(params, **kw):
        body, receipt = page(params, **kw)
        if params.get("code") == CODES[0]:
            for row in body["data"]:
                row["AdjFactor"] = events.get(row["Date"], 1)
                if row["Date"] == boundary and fault:
                    if fault == "missing":
                        body["data"].remove(row)
                        break
                    row["Vo"] = 0
        return body, receipt

    client._page = adjusted
    root = home/"dataset"
    for fault, error in [("missing", light.bridge.collector.CollectionError), ("zero", ValueError)]:
        with pytest.raises(error):
            run(home, "acquire", seal, connect=lambda _: client)
        assert len(list(root.glob("jquants_history_light_*"))) == 1
    fault = None
    run(home, "acquire", seal, connect=lambda _: client)
    assert len(list(root.glob("jquants_history_light_*"))) == 3
    scope = dict(codes=CODES, contract_sessions=sessions)
    with pytest.raises(ValueError):
        loop.snapshot(root, scope, {}, through=stop)
    codes, dates, bars, meta = loop.snapshot(root, scope, {}, through=stop, light=True)
    assert dates == sessions
    raw = bars[boundary, codes[0]]
    assert (raw["O"], raw["Vo"], raw["AdjFactor"]) == tuple(map(Decimal, ("100.1", "101.5", ".5")))
    assert bars[sessions[-12], codes[0]]["AdjFactor"] == Decimal(".04")
    i = dates.index(boundary)+1
    x, _ = loop.dataset([i], tuple(map(loop.day, dates)), dates, codes, bars, light._before, light=True)
    assert x[0, 0] == 2*x[1, 0] and x[0, 4] == 20/39 and x[1, 4] == 1
    done = run(home, "learn", seal)
    assert done["status"] == "COMPLETED"
    row = record(home/"journal", 2)
    assert row["history"] == meta["history"] and row["sha"] == meta["sha"]
    assert len(row["trials"]) == 8 and len(row["baseline"]["daily_loss"]) == 20
    assert run(home, "acquire", done["seal"], connect=lambda _: client)["status"] == "NO_OP"
    assert run(home, "learn", done["seal"])["status"] == "NOOP"
    assert files(old) == before


@pytest.mark.parametrize("count", [16, 100])
def test_large_light_loop(setup, count):
    home, old, cfg = setup
    before = files(old)
    cfg["codes"] = [f"{1000+i}0" for i in range(count)]
    save(home, cfg)
    seal = init(home)
    calls = []
    client = fake_client(cfg, calls)
    run(home, "acquire", seal, connect=lambda _: client)
    assert len(calls) == count + 1
    assert [p["code"] for p in calls if "code" in p] == cfg["codes"]
    stop = NOW.date() - light.policy.DAY
    sessions = [r["Date"] for r in cfg["calendar"]["days"]
                if r["HolDiv"] == "1" and r["Date"] <= str(stop)]
    scope = dict(codes=cfg["codes"], contract_sessions=sessions)
    codes, dates, bars, meta = loop.snapshot(home/"dataset", scope, {}, through=stop, light=True)
    assert codes == cfg["codes"] and dates == sessions
    assert len(bars) == count * len(sessions)
    assert all((d, c) in bars for d in sessions for c in codes)
    done = run(home, "learn", seal)
    assert done["status"] == "COMPLETED"
    row = record(home/"journal", 2)
    assert row["history"] == meta["history"] and row["sha"] == meta["sha"]
    assert not row["notice"]["is_pit"]
    assert row["notice"]["restrictions"] == loop.NOTICE["restrictions"]
    assert run(home, "acquire", done["seal"], connect=lambda _: client)["status"] == "NO_OP"
    assert len(calls) == count + 1
    assert run(home, "learn", done["seal"])["status"] == "NOOP"
    assert files(old) == before


METADATA = ("config_sha", "calendar_sha", "calendar_count", "recorded_at_jst")


def legacy_row(row):
    return {k: v for k, v in row.items() if k not in METADATA}


def anchored_rows(old):
    rows = [record(old, i) for i in range(1, 5)]
    anchor = dict(rows[-1], status="ANCHORED")
    del anchor["start"], anchor["label_end"]
    return [*map(legacy_row, rows), legacy_row(dict(anchor, status="HELD")), anchor]


def write_rows(path, rows):
    for file in path.glob("[0-9]*.json"):
        file.unlink()
    previous = None
    for i, row in enumerate(rows, 1):
        raw = loop.encode(dict(row, previous=previous))
        file = path/f"{i:08}.json"
        file.write_bytes(raw)
        file.chmod(0o600)
        previous = loop.digest(raw)
    os.setxattr(path, loop.HEAD, previous.encode())


@pytest.mark.parametrize("modern_block", [False, True])
def test_legacy_free_activation(setup, modern_block):
    home, old, _ = setup
    rows = anchored_rows(old)
    if modern_block:
        rows.extend(dict(rows[5], status=status, version=250, count=251,
                         start=SESSIONS[240], viewed=SESSIONS[249], label_end=SESSIONS[250])
                    for status in ("RESERVED", "COMPLETED"))
        rows.append(dict(rows[5], status="HELD", version=250, count=251, viewed=SESSIONS[249]))
    write_rows(old, rows)
    before, head = files(old), os.getxattr(old, loop.HEAD)
    index = 250 if modern_block else 240
    add(home/"dataset", index+22)
    plan = run(home)
    ready = run(home, "init", plan["seal"])
    done = run(home, "learn", ready["seal"])
    assert done["status"] == "COMPLETED"
    assert plan["floor"] == ready["floor"] == done["floor"] == SESSIONS[index]
    assert record(home/"journal", 1)["start"] == SESSIONS[index+1] > done["floor"]
    assert files(old) == before and os.getxattr(old, loop.HEAD) == head


@pytest.mark.parametrize("fault", [*METADATA, "partial", "pair", "time_type",
                                   "unanchored", "after",
                                   "pending", "duplicate", "overlap", "reverse", "utc",
                                   "future", "no_completion", "light", "append", "truncate"])
def test_invalid_legacy_history(setup, fault):
    home, old, _ = setup
    rows = anchored_rows(old)
    anchor = rows[-1]
    held = dict(anchor, status="HELD")
    seal = None
    if fault in ("light", "append", "truncate"):
        write_rows(old, rows + [held])
        seal = init(home)
        if fault == "light":
            notice = loop.catalog._loads_strict_json(os.getxattr(home, light.ANCHOR))
            write_rows(home/"journal", [dict(legacy_row(held), notice=notice, viewed=None)])
        elif fault == "append":
            rows.extend([held, held])
    elif fault in METADATA:
        del anchor[fault]
    elif fault in ("partial", "pair"):
        rows[0]["config_sha"] = anchor["config_sha"]
        if fault == "pair":
            rows[0]["recorded_at_jst"] = NOW.isoformat()
    elif fault == "time_type":
        anchor["recorded_at_jst"] = 1
    elif fault == "unanchored":
        rows.pop()
    elif fault == "after":
        rows.append(legacy_row(held))
    elif fault == "pending":
        rows.append(dict(anchor, status="RESERVED", start=SESSIONS[240],
                         viewed=SESSIONS[241], label_end=SESSIONS[242]))
    elif fault == "duplicate":
        rows[2:4] = rows[:2]
    elif fault == "overlap":
        for row in rows[2:4]:
            row["viewed"] = SESSIONS[235]
        rows[4]["viewed"] = anchor["viewed"] = SESSIONS[235]
        rows.extend(dict(anchor, status=status, start=SESSIONS[239], viewed=SESSIONS[242],
                         label_end=SESSIONS[243]) for status in ("RESERVED", "COMPLETED"))
    elif fault == "reverse":
        rows.append(dict(held, recorded_at_jst=NOW.replace(hour=5).isoformat()))
    elif fault == "utc":
        anchor["recorded_at_jst"] = "2021-02-09T21:00:00+00:00"
    elif fault == "future":
        anchor["recorded_at_jst"] = NOW.replace(hour=7).isoformat()
    elif fault == "no_completion":
        rows = [dict(row, viewed=None) for row in rows[-2:]]
    if fault != "light":
        write_rows(old, rows)
    with pytest.raises(ValueError):
        if seal is None:
            run(home)
        else:
            run(home, "acquire", seal, connect=light.daily_connection)
    light.bridge.auto.load_env.assert_not_called()
