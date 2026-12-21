import fcntl
import os
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest

from research.small_mvp import jquants_light_catalog as light
from research.small_mvp.tests.test_jquants_history_collector import ROW

p = light.policy
NOW = datetime(2025, 5, 8, 6, tzinfo=p.JST)
CODES = ["12340", "56780"]
DAYS = ["2023-05-01", "2023-05-02", "2025-05-02", "2025-05-07"]
START = date.fromisoformat(DAYS[0])
CONTRACT = p.Contract(date(2025, 1, 1), date(2026, 1, 1), True, True, True, True)


def account(contract=CONTRACT, start=START):
    return light.create_fixture(contract, CODES, start, free_roots=["/tmp/excluded-free"])


def script(days, codes=CODES):
    pages = []
    for code in codes:
        for i, day in enumerate(days):
            params = {"code": code, "from": days[0], "to": days[-1]}
            if i:
                params["pagination_key"] = str(i)
            body = dict(data=[dict(ROW, Code=code, Date=day, O=100.1, H=110.2,
                                   L=90.3, C=105.4, Vo=101.5, AdjFactor=1.0)])
            if i + 1 < len(days):
                body["pagination_key"] = str(i + 1)
            pages.append((params, body))
    return pages


def args(a, client, now=NOW, days=DAYS):
    end = now.date() - (1 if now.hour >= 6 else 2) * p.DAY
    dates = [a.start + i*p.DAY for i in range((end-a.start).days + 1)]
    calendar = {"from": str(a.start), "to": str(end), "source": light.auto.CALENDAR_SOURCE,
                "retrieved_at": now.isoformat(),
                "days": [{"Date": str(d), "HolDiv": "1" if str(d) in days else "0"}
                         for d in dates]}
    return dict(client=client, clock=lambda: now, calendar=calendar,
                expected_sessions=days)


def run(a, pages, *params):
    return light.rehearse(a, **args(a, light.FakeClient(pages), *params))


def test_catalog():
    with account() as a:
        client = light.FakeClient(script(DAYS[:2]) + script(DAYS[2:]))
        out = light.rehearse(a, **args(a, client))
        assert len(client.calls) == 8 and not client.pages
        assert all(y-x == timedelta(seconds=15) for x, y in zip(client.calls, client.calls[1:]))
        assert out["result"]["snapshot_count"] == 2
        assert out["available_at"] is None and not out["training_eligible"]
        assert out["restrictions"] == ["PIT_UNVERIFIED", "NO_OFFICIAL_PROMOTION"]
        assert len(out["rows"]) == 8
        for row in out["rows"]:
            assert row["O"] == Decimal("100.1") and row["Vo"] == Decimal("101.5")
            assert row["AdjFactor"] == 1 and not row["forward_eligible"]
        same = run(a, [])
        assert same["result"]["status"] == "NO_OP"
        assert same["result"]["version_sha256"] == out["result"]["version_sha256"]
        more = ["2025-05-08"]
        assert run(a, script(more), NOW+p.DAY, DAYS+more)["result"]["version"] == 2
        file = next((a.root/"dataset").glob("jquants_history_*/12340.json"))
        file.write_bytes(file.read_bytes()+b" ")
        with pytest.raises(light.dataset.DatasetError):
            run(a, [], NOW+p.DAY, DAYS+more)


@pytest.mark.parametrize("fault", [429, 500, "missing", "factor", "zero", "price", "string"])
def test_retry(fault):
    with account() as a:
        pages = script(DAYS[:2]) + script(DAYS[2:])
        params, body = pages[-1]
        if type(fault) is int:
            pages[-1] = params, fault
        elif fault == "missing":
            body["data"].clear()
        else:
            body["data"][0].update(dict(factor={"AdjFactor": 0}, zero={"Vo": 0},
                                        price={"H": 1}, string={"C": "105"})[fault])
        with pytest.raises((ValueError, light.dataset.DatasetError)):
            run(a, pages)
        raw = a.root/"dataset"
        assert len(list(raw.iterdir())) == 1
        assert next(raw.iterdir()).name.endswith(DAYS[1])
        assert run(a, script(DAYS[2:]))["result"]["version"] == 1


def test_stage_failure():
    with account() as a:
        with patch.object(light.dataset, "_inspect_snapshot", side_effect=ValueError):
            with pytest.raises(ValueError):
                run(a, script(DAYS[:2]))
        assert not list((a.root/"dataset").iterdir())
        assert run(a, script(DAYS[:2])+script(DAYS[2:]))


def test_cutoff():
    with account(start=date(2025, 5, 2)) as a:
        before = NOW-timedelta(minutes=1)
        assert run(a, script(DAYS[2:3]), before, DAYS[2:3])["result"]["session_count"] == 1
        assert run(a, script(DAYS[3:]), NOW, DAYS[2:])["result"]["session_count"] == 2


@pytest.mark.parametrize("fault", ["absent", "wrong", "calendar", "gap", "lock", "mode",
                                   "link", "swap", "free", "profile", "expired", "bool"])
def test_closed(fault):
    contract = replace(CONTRACT, private_use=1) if fault == "bool" else CONTRACT
    with account(contract) as a:
        raw = a.root/"dataset"
        client = light.FakeClient(script(DAYS[:2]))
        kw = args(a, client)
        if fault == "absent":
            del kw["client"]
        elif fault == "wrong":
            kw["client"] = object()
        elif fault == "calendar":
            kw["calendar"]["days"][-1]["HolDiv"] = "0"
        elif fault == "gap":
            kw["calendar"]["days"].pop(3)
        elif fault == "mode":
            raw.chmod(0o755)
        elif fault in ("swap", "link"):
            raw.rename(a.root/"old")
            if fault == "link":
                raw.symlink_to(a.root/"old")
            else:
                raw.mkdir(mode=0o700)
        elif fault == "free":
            a = replace(a, free=(raw,))
        elif fault == "profile":
            a = replace(a, profile="LIGHT_LIVE")
        elif fault == "expired":
            kw = args(a, client, NOW+365*p.DAY)
        fd = os.open(a.root/"journal", os.O_RDONLY)
        try:
            if fault == "lock":
                fcntl.flock(fd, fcntl.LOCK_EX)
            with pytest.raises((ValueError, TypeError, OSError)):
                light.rehearse(a, **kw)
            assert not client.calls
        finally:
            os.close(fd)


def test_floor():
    floor = p.rolling_floor(NOW.date())
    days = [str(floor)]
    with account(start=floor) as a:
        with pytest.raises(ValueError):
            run(a, script(days), NOW+p.DAY, days)
        run(a, script(days), NOW, days)
        assert run(a, [], NOW+p.DAY, days)["result"]["status"] == "NO_OP"


def test_calendar_golden_week():
    with account(start=date(2025, 5, 2)) as a:
        kw = args(a, light.FakeClient(script(DAYS[2:])), NOW, DAYS[2:])
        # Explicit exchange fixture, including the substitute holiday on May 6.
        kw["calendar"]["days"] = [
            {"Date": f"2025-05-0{i}", "HolDiv": flag}
            for i, flag in enumerate("100001", 2)]
        assert light.rehearse(a, **kw)["result"]["session_count"] == 2
        kw["calendar"]["days"][4]["HolDiv"] = "1"
        with pytest.raises(ValueError):
            light.rehearse(a, **kw)


def test_expiry_during_fetch():
    with account() as a:
        client = light.FakeClient(script(DAYS[:2]))
        kw = args(a, client)
        kw["clock"] = lambda: NOW if not client.calls else NOW + 365*p.DAY
        with pytest.raises(ValueError):
            light.rehearse(a, **kw)
        assert not list((a.root/"dataset").iterdir())


def test_no_live_fallback():
    with account() as a, patch.object(light.auto, "load_env") as env, \
            patch.object(light.auto, "DailyConnection") as connection, \
            patch("socket.socket") as sock:
        for client in (None, object(), light.FakeClient([])):
            with pytest.raises(ValueError):
                light.rehearse(a, **args(a, client))
        env.assert_not_called()
        connection.assert_not_called()
        sock.assert_not_called()


def test_previous_version_survives_failed_append():
    with account() as a:
        first = run(a, script(DAYS[:2])+script(DAYS[2:]))
        more = ["2025-05-08"]
        pages = script(more)
        pages[-1][1]["data"][0]["Vo"] = 0
        with pytest.raises(ValueError):
            run(a, pages, NOW+p.DAY, DAYS+more)
        assert run(a, [])["result"]["version_sha256"] == first["result"]["version_sha256"]


def test_inclusive_chunk_boundary():
    days = [str(START), str(START + 729*p.DAY), str(START + 730*p.DAY)]
    with account() as a:
        pages = script(days[:2]) + script(days[2:])
        assert run(a, pages, NOW, days)["result"]["snapshot_count"] == 2


@pytest.mark.parametrize("flag", ["direct", "exclusive", "confirmed"])
def test_strict_confirmation(flag):
    with account(replace(CONTRACT, **{flag: 1})) as a:
        with pytest.raises(PermissionError):
            run(a, script(DAYS[:2]))


def test_raw_lock_and_free_exclusions():
    with account() as a:
        raw = a.root/"dataset"
        with light.dataset._locked_root(raw, exclusive=True):
            with pytest.raises(light.dataset.DatasetLockError):
                run(a, [])
        for path in (a.root.parent, a.root, raw, raw/"child"):
            with patch.object(light.collector, "BASE", path), pytest.raises(ValueError):
                run(a, [])


def test_split_raw_chain():
    with account() as a:
        pages = script(DAYS[:2]) + script(DAYS[2:])
        pages[-1][1]["data"][0]["AdjFactor"] = .5
        out = run(a, pages)
        assert out["result"]["has_non_unit_adj_factor"]
        assert not out["training_eligible"]
        split = out["rows"][-1]
        assert split["AdjFactor"] == Decimal(".5") and not split["pit_verified"]
        assert run(a, [])["rows"] == out["rows"]
        more = ["2025-05-08"]
        updated = run(a, script(more), NOW+p.DAY, DAYS+more)
        assert updated["result"]["version"] == 2 and split in updated["rows"]
        with pytest.raises(light.dataset.DatasetValidationError, match="non_unit_adj_factor"):
            light.dataset.load(a.root/"dataset", codes=CODES, expected_sessions=DAYS+more)


@pytest.mark.parametrize("count", [16, 100])
def test_light_codes(count):
    codes = [f"{1000+i}0" for i in range(count)]
    assert light._codes(codes) == codes


@pytest.mark.parametrize("codes", [[], ["12340", "12340"], ["12340", "12341"]])
def test_invalid_light_codes(codes):
    with pytest.raises((light.dataset.DatasetValidationError, ValueError)):
        light._codes(codes)


def test_sixteen_code_resume():
    codes = [f"{1000+i}0" for i in range(16)]
    with light.create_fixture(CONTRACT, codes, START, free_roots=["/tmp/excluded-free"]) as a:
        pages = script(DAYS[:2], codes) + script(DAYS[2:], codes)
        # The eighth ticker ends pagination before the last session.
        for params, body in pages:
            if params["code"] == codes[7] and params["from"] == DAYS[2] and "pagination_key" not in params:
                del body["pagination_key"]
                break
        with pytest.raises(light.collector.CollectionError, match="MISSING_SESSIONS"):
            run(a, pages)
        saved, = (a.root/"dataset").iterdir()
        assert saved.name.endswith(DAYS[1])
        client = light.FakeClient(script(DAYS[2:], codes))
        out = light.rehearse(a, **args(a, client))
        assert len(client.calls) == 32 and not client.pages
        assert all(y-x == timedelta(seconds=15) for x, y in zip(client.calls, client.calls[1:]))
        assert len(out["rows"]) == len(codes)*len(DAYS)
        assert out["available_at"] is None and not out["training_eligible"]
        assert all(not row["forward_eligible"] for row in out["rows"])
