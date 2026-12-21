"""Synthetic dates, file metadata and bars. No credentials or filesystem fixtures."""
from dataclasses import FrozenInstanceError, replace
from datetime import date, datetime, timezone
from decimal import Decimal
import socket
from types import SimpleNamespace

import pytest

from research.small_mvp import jquants_light_policy as p
from research.small_mvp.jquants_incremental_dataset import DatasetValidationError

NOW = datetime(2024, 2, 28, 21, tzinfo=timezone.utc)
TODAY = date(2024, 2, 29)
META = dict(st_mode=0o100600, st_uid=123, st_nlink=1)
GOOD = p.Contract(TODAY, TODAY+p.DAY, True, True, True, True)
FREE = p.Paths("/free/raw", "/free/catalog", "/free/journal")
LIGHT = p.Paths("/light/raw", "/light/catalog", "/light/journal")


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("network attempted")

    for name in ("socket", "getaddrinfo", "create_connection"):
        monkeypatch.setattr(socket, name, forbidden)


def check(contract, **changes):
    p.check_contract(contract, NOW, metadata=SimpleNamespace(**(META | changes)), owner_uid=123)


def test_plan_without_contract_and_even_valid_contract_has_no_execution():
    with pytest.raises(PermissionError):
        check(None)
    before = p.plan(NOW)
    check(GOOD)
    assert before == p.plan(NOW)
    assert before.profile == "LIGHT_OFFLINE_V1"
    assert before.rpm == 4
    assert before.chunks[0][0] == date(2019, 3, 15)
    assert before.chunks[-1][1] == TODAY-p.DAY
    assert len(before.chunks) == 3
    assert all(1 <= (b-a).days+1 <= 730 for a, b in before.chunks)
    assert all(b+p.DAY == c for (_, b), (c, _) in zip(before.chunks, before.chunks[1:]))
    assert p.plan(NOW.replace(hour=20, minute=59)).chunks[-1][1] == TODAY-2*p.DAY
    assert p.plan(datetime(2026, 1, 1, 6, tzinfo=p.JST), 1).chunks[0][0] == date(2021, 1, 15)
    with pytest.raises(ValueError):
        p.plan(NOW.replace(tzinfo=None))
    for rpm in (False, 0, 5, 4.0):
        with pytest.raises(ValueError):
            p.plan(NOW, rpm)


@pytest.mark.parametrize("field", ["confirmed", "private_use", "direct", "exclusive"])
@pytest.mark.parametrize("bad", [False, 1, "true", None])
def test_strict_flags(field, bad):
    with pytest.raises(PermissionError):
        check(replace(GOOD, **{field: bad}))


@pytest.mark.parametrize("change", [dict(expires_on=TODAY), dict(confirmed_on=TODAY+p.DAY),
                                    dict(confirmed_on=None), dict(expires_on="2099-01-01")])
def test_contract_dates(change):
    with pytest.raises(PermissionError):
        check(replace(GOOD, **change))


@pytest.mark.parametrize("change", [dict(st_uid=124), dict(st_nlink=2), dict(st_mode=0o100640),
                                    dict(st_mode=0o120600), dict(st_mode=0o040600)])
def test_owner_only(change):
    with pytest.raises(PermissionError):
        check(GOOD, **change)


@pytest.mark.parametrize("path", ["/free/raw", "/free/catalog/child", "/free", "/light/raw",
                                  "/light/catalog/sub", "/a/../free", "relative", "//free", "/"])
def test_storage(path):
    p.check_paths(LIGHT, FREE)
    with pytest.raises(ValueError):
        p.check_paths(replace(LIGHT, journal=path), FREE)


START = date(2020, 1, 1)
DAYS = tuple(START+i*p.DAY for i in range(180) if (START+i*p.DAY).weekday() < 5)
PIN = p.EvaluationPolicy(DAYS[-22])


def evaluate(days=DAYS, **changes):
    args = dict(pinned=PIN, requested=PIN, free_label_end=PIN.floor)
    return p.split(days, **(args | changes))


def test_nested_boundaries_and_previous_session_proxy():
    result = evaluate()
    assert len(result.outer) == len(result.inner) == 20
    assert result.outer[0].prediction > PIN.floor
    assert result.train[-1].label_end < result.outer[0].prediction
    assert result.early[-1].label_end < result.inner[0].prediction
    for sample in result.train + result.outer:
        i = DAYS.index(sample.prediction)
        assert sample.features == DAYS[i-20:i]
        assert sample.label_end == DAYS[i+1]
    assert evaluate(DAYS[:-1]) is None
    assert evaluate(previous_light_end=result.outer[-1].label_end) is None
    old = p.EvaluationPolicy(DAYS[0])
    assert evaluate(DAYS[:82], pinned=old, requested=old, free_label_end=old.floor) is None


def test_floor_and_calendar_fail_closed():
    with pytest.raises(FrozenInstanceError):
        PIN.floor = DAYS[0]
    with pytest.raises(ValueError):
        evaluate(requested=p.EvaluationPolicy(DAYS[0]))
    with pytest.raises(ValueError):
        evaluate(free_label_end=DAYS[-21])
    with pytest.raises(ValueError):
        evaluate(previous_light_end=PIN.floor)
    with pytest.raises(ValueError):
        evaluate(DAYS + DAYS[-1:])


def test_pre_append():
    row = dict(Code="12340", Date=TODAY.isoformat(), O=10, H=12, L=9, C=11,
               Vo=100, AdjFactor=1, ExRT=None)
    p.check_rows([row], "12340", (TODAY,))
    for bad in (0, -1, None, Decimal("NaN"), Decimal("Infinity"), 10**31, Decimal("1e-31")):
        with pytest.raises(DatasetValidationError):
            p.check_rows([dict(row, AdjFactor=bad)], "12340", (TODAY,))
    missing = row.copy()
    del missing["AdjFactor"]
    for rows in ([], [row, row], [missing], [dict(row, Vo=0)], [dict(row, Vo=-1)],
                 [dict(row, C=None)], [dict(row, H=9)], [dict(row, AdjFactor=True)]):
        with pytest.raises((ValueError, DatasetValidationError)):
            p.check_rows(rows, "12340", (TODAY,))


def test_five_year_rehearsal_with_fake_pages():
    from research.small_mvp.tests.test_jquants_history_collector import FakeClient, ROW, c

    chunks = p.plan(NOW).chunks
    days = ()
    for start, stop in chunks:
        dates = tuple(start+i*p.DAY for i in range((stop-start).days+1))
        sessions = tuple(d for d in dates if d.weekday() < 5)
        names = [d.isoformat() for d in sessions]
        client = FakeClient([{"data": [dict(ROW, Date=name) for name in names]}])
        rows, _ = c.fetch_code(client, "12340", names[0], names[-1], names)
        assert len(client.calls) == 1
        p.check_rows(rows, "12340", sessions)
        days += sessions
    assert 1250 < len(days) < 1320
    pinned = p.EvaluationPolicy(days[-43])
    args = dict(pinned=pinned, requested=pinned, free_label_end=pinned.floor)
    first = p.split(days[:-21], **args)
    last = first.outer[-1].label_end
    second = p.split(days, previous_light_end=last, **args)
    assert pinned.floor < first.outer[0].prediction < last < second.outer[0].prediction
    assert second.outer[-1].label_end == days[-1]
    print(f"synthetic chunks={len(chunks)} sessions={len(days)} "
          f"first_label_end={last} next_outer={second.outer[0].prediction}")
