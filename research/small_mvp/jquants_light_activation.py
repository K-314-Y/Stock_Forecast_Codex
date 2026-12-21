"""Administrator entry point. No implicit paths, scheduler or credential discovery."""
from contextlib import ExitStack
from datetime import datetime
import fcntl
import os
import stat
import sys
from time import sleep
from pathlib import Path

from . import jquants_light_catalog as bridge
from . import jquants_light_policy as policy
from . import private_history_loop as loop
from .private_history_loop import catalog, day, digest, encode, read, require

PROFILE = "LIGHT_PRIVATE_V1"
ANCHOR = "user.v10_light_anchor"
STOPPED = ("disabled", "inactive", "inactive")
MODERN_KEYS = {"config_sha", "calendar_sha", "calendar_count", "recorded_at_jst"}
FIELDS = {"profile", "codes", "calendar", "free_journal", "contract", "approved"}


def _open(stack, path, lock=None):
    before = loop.directory(path)
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    stack.callback(os.close, fd)
    require(os.path.samestat(before, os.fstat(fd)))
    if lock is not None:
        fcntl.flock(fd, lock | fcntl.LOCK_NB)
    return fd


def _identity(path, fd):
    st = loop.directory(path)
    require(os.path.samestat(st, os.fstat(fd)))
    return [str(path), st.st_dev, st.st_ino]


def _storage(fd):
    """The catalog format has only snapshot/version directories and regular leaves."""
    for name in os.listdir(fd):
        child = catalog._open_sub_dir(fd, name)
        try:
            for leaf in os.listdir(child):
                st = os.stat(leaf, dir_fd=child, follow_symlinks=False)
                require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1)
                catalog._check_file_stat(st)
        finally:
            os.close(child)


def _history(fd, notice, floor=None, clock=None):
    """Read every generation, including HELD after the last completed block."""
    end = floor
    stamp = None

    def inspect(row):
        nonlocal end, stamp
        present = MODERN_KEYS & row.keys()
        if present:
            require(present == MODERN_KEYS and isinstance(row["recorded_at_jst"], str))
            catalog._validate_sha256_str(row["config_sha"])
            recorded = datetime.fromisoformat(row["recorded_at_jst"])
            require(recorded.utcoffset() == loop.JST.utcoffset(None))
            require(stamp is None or recorded >= stamp)
            if floor is not None:
                require(row["config_sha"] == notice["config_sha"]
                        and row["calendar_sha"] == notice["calendar_sha"])
                require(row["status"] != "ANCHORED")
                if row["status"] in ("RESERVED", "COMPLETED"):
                    require(row["count"] >= 21)
            stamp = recorded
        else:
            require(floor is None and stamp is None)
        if row["status"] == "RESERVED" and end:
            # Adjacent Free blocks can share the boundary session.
            require(row["start"] > end if floor else row["start"] >= end)
        if row["status"] == "COMPLETED":
            require(not end or row["label_end"] > end)
            end = row["label_end"]
        elif row["status"] != "RESERVED":
            require("label_end" not in row)

    last, append, check = loop.journal(fd, notice=notice, audit_row=inspect, clock=clock)
    require(not last or stamp is not None)
    require(not last or last["status"] in ("HELD", "COMPLETED", "ANCHORED"))
    head = os.getxattr(fd, loop.HEAD).decode() if last else None
    return last, append, check, end, head, stamp


def _calendar(calendar, now):
    start, stop = day(calendar["from"]), day(calendar["to"])
    require(start <= stop)
    days = bridge.auto.calendar_days(calendar, start, stop, now)
    sessions = [s for s, opened in days.items() if opened]
    require(sessions and all(day(s).weekday() < 5 for s in sessions))
    return sessions


def _hash(obj):
    return digest(encode(obj))


def _source():
    modules = (loop, policy, bridge, bridge.fixture, catalog, bridge.auto, bridge.collector,
               sys.modules[loop.compute_fixed_label.__module__],
               sys.modules[bridge.auto.fetch_calendar.__module__],
               sys.modules["research.scanner.jquants_v2_connection"],
               sys.modules[__name__])
    return _hash([digest(Path(module.__file__).read_bytes()) for module in modules])


def run(home, action, *, clock, system, seal=None, connect=None, admin=None):
    """plan is read-only. Supply the independently retained seal on every mutation."""
    require(action in ("plan", "init", "learn", "acquire"))
    require(connect is None or action == "acquire")
    root, job = home / "dataset", home / "journal"
    with ExitStack() as stack:
        account = _open(stack, home.parent, fcntl.LOCK_EX)
        base = _open(stack, home, fcntl.LOCK_EX)
        require(set(os.listdir(base)) == {"config.json", "dataset", "journal"})
        raw = read(base, "config.json")
        cfg = catalog._loads_strict_json(raw)
        require(set(cfg) == FIELDS and cfg["profile"] == PROFILE and cfg["approved"] is True)
        codes = bridge._codes(cfg["codes"])
        require(codes == cfg["codes"])
        require(type(cfg["contract"]) is dict)
        contract = dict(cfg["contract"])
        for key in ("confirmed_on", "expires_on"):
            contract[key] = day(contract[key])
        contract = policy.Contract(**contract)
        now = policy._local(clock())
        policy.check_contract(contract, now, metadata=(home/"config.json").lstat(),
                              owner_uid=os.geteuid())
        free = Path(cfg["free_journal"])
        for excluded in (free, bridge.collector.BASE):
            require(not home.is_relative_to(excluded) and not excluded.is_relative_to(home))
        data = _open(stack, root)
        output = _open(stack, job, fcntl.LOCK_EX)
        require("config.json" not in os.listdir(output))
        old = _open(stack, free, fcntl.LOCK_SH)
        handles = [(home.parent, account), (home, base), (root, data), (job, output), (free, old)]
        ids = [_identity(*pair) for pair in handles]
        require(len({tuple(i[1:]) for i in ids}) == len(ids))
        if admin is not None:
            require(seal is None)
            seal = admin.prepare(home, free, handles)
        latest = now

        def gate():
            nonlocal latest
            current = policy._local(clock())
            require(current >= latest and current.date() == now.date())
            latest = current
            if admin is not None:
                admin.check()
            state = system()
            require(type(state) is tuple and state == STOPPED)
            require([_identity(*pair) for pair in handles] == ids)
            require(read(base, "config.json") == raw)
            policy.check_contract(contract, current, metadata=(home/"config.json").lstat(),
                                  owner_uid=os.geteuid())
            return current

        gate()
        through = now.date() - (1 if now.hour >= 6 else 2) * policy.DAY
        sessions = _calendar(cfg["calendar"], now)
        _, _, check_free, floor, evidence, free_time = _history(old, loop.NOTICE)
        require(floor and day(floor) <= through and free_time <= now)
        pin = dict(profile=PROFILE, identities=ids, config_sha=digest(raw), source=_source(),
                   floor=floor, free_head=evidence, calendar_sha=_hash(sessions),
                   features=20, block=20, label_gap=1, exclusive_floor=True)
        notice = dict(scope=loop.NOTICE["scope"], restrictions=loop.NOTICE["restrictions"],
                      is_pit=False, limitations=loop.NOTICE["limitations"][1:], **pin)
        anchor = _hash(notice)
        initialized = ANCHOR in os.listxattr(base)
        if initialized:
            require(os.getxattr(base, ANCHOR) == encode(notice))
        else:
            require(not os.listdir(output) and action in ("plan", "init"))
        last, append, check, end, head, stamp = _history(output, notice, floor, gate)
        require(stamp is None or stamp <= now)
        expected = _hash([anchor, head])
        if initialized or action != "plan" or seal is not None:
            require(seal == expected)

        def verify():
            at = gate()
            check_free()
            check()
            require(os.getxattr(base, ANCHOR) == encode(notice))
            return at

        def result(status, **extra):
            current = os.getxattr(output, loop.HEAD).decode() if loop.HEAD in os.listxattr(output) else None
            return dict(status=status, seal=_hash([anchor, current]), floor=floor,
                        free_head=evidence, anchor=anchor, head=current, **extra)

        if action == "plan":
            gate()
            _storage(data)
            first = max(day(cfg["calendar"]["from"]), policy.rolling_floor(now.date()))
            windows = [(str(a), str(b)) for a, b in policy.chunks(first, through)]
            return result("PLAN", initialized=initialized, through=str(through),
                          earliest=str(policy.rolling_floor(now.date())), rpm=4, windows=windows)
        if action == "init":
            require(not initialized)
            gate()
            _storage(data)
            os.setxattr(base, ANCHOR, encode(notice), os.XATTR_CREATE)
            os.fsync(base)
            return result("INITIALIZED")
        verify()
        scope = dict(codes=codes, contract_sessions=sessions)
        if action == "acquire":
            _storage(data)
            if last:
                loop.snapshot(root, scope, last, through=through, light=True)
            if admin is not None:
                require(os.environ.get("JQUANTS_API_KEY", "").strip())
            status = _acquire(root, data, cfg, sessions, now, through, verify, connect)
            verify()
            return result(status)

        def publish(status, **fields):
            loop.check_output(job, output, probe=True)
            verify()
            append(status, config_sha=pin["config_sha"], calendar_sha=pin["calendar_sha"],
                   calendar_count=len(sessions), **fields)

        try:
            _storage(data)
            codes, dates, bars, meta = loop.snapshot(root, scope, last, through=through, light=True)
        except loop.RetryLater:
            raise
        except Exception as exc:
            if not loop.catalog_busy(exc, False):
                publish("STOPPED", reason="CATALOG_INTEGRITY")
            raise
        verify()
        if meta["version"] == last.get("version"):
            return result("NOOP")
        days = tuple(map(day, dates))
        pinned = policy.EvaluationPolicy(day(floor))
        split = policy.split(days, pinned=pinned, requested=pinned, free_label_end=day(floor),
                             previous_light_end=day(end) if end != floor else None)
        champion = last.get("champion", loop.INITIAL)
        parts = None
        if split:
            index = {d: i for i, d in enumerate(days)}
            groups = tuple([index[s.prediction] for s in group] for group in
                           (split.early, split.inner, split.train, split.outer))
            parts = loop.prepare(groups, days, dates, codes, bars, feature_end=_before, light=True)
        if not parts:
            publish("HELD", **meta, champion=champion, viewed=last.get("viewed"),
                    reason="TRAINING_DATA_INVALID" if split else "INSUFFICIENT_HISTORY")
            return result("HELD")
        outer = parts[-1]
        meta.update(start=dates[outer[0]], viewed=dates[outer[-1]], label_end=dates[outer[-1]+1])
        publish("RESERVED", **meta, champion=champion)
        scores = loop.evaluate(parts, days, dates, codes, bars, champion, feature_end=_before, light=True)
        publish("COMPLETED", **meta, **scores)
        return result("COMPLETED")


def _before(days, i):
    return i


def daily_connection(verify):
    """Explicit opt-in only. Recheck after DailyConnection's internal rate wait."""
    class Guarded(bridge.auto.DailyConnection):
        def _wait_for_request(self):
            super()._wait_for_request()
            verify()

    verify()
    # A previous cooperating process may have just released the account lock.
    sleep(15)
    verify()
    key = bridge.auto.load_env()
    verify()
    return Guarded(key, rpm=4, max_attempts=1)


def _acquire(root, data, cfg, sessions, now, through, verify, connect):
    require(callable(connect))
    codes = cfg["codes"]
    calendar = cfg["calendar"]
    require(day(calendar["to"]) >= through)
    target = [s for s in sessions if day(s) <= through]
    require(target)
    scope = dict(codes=codes, expected_sessions=target)
    catalog._verify_root_git_ignored(root)
    with catalog._locked_root(root, exclusive=True) as fd:
        require(os.path.samestat(os.fstat(fd), os.fstat(data)))
        _storage(fd)
        names = catalog._discover_completed_snapshot_names(fd)
        require(set(os.listdir(fd)) <= {*names, catalog.VERSIONS_DIR_NAME})

        def inspect(handle, name):
            snap = catalog._inspect_snapshot(handle, name, verify())
            days = snap["expected_sessions"]
            require((day(days[-1]) - day(days[0])).days < 730)
            require(set(snap["files"]) == {c + ".json" for c in codes})
            require(all(r["AdjFactor"] > 0 and r["Vo"] > 0 for r in snap["rows"].values()))
            return days

        seen = []
        for name in names:
            days = inspect(fd, name)
            require(name == f"jquants_history_light_{days[0]}_{days[-1]}")
            seen.extend(days)
        require(seen == target[:len(seen)])
        prior = catalog._read_and_validate_version_chain(fd)
        if prior:
            previous = prior["state"]["expected_sessions"]
            require(previous == seen[:len(previous)])
            catalog._prepare_update_locked(fd, codes=codes, expected_sessions=seen)
        missing = target[len(seen):]
        if missing:
            require(day(missing[0]) >= policy.rolling_floor(now.date()))
            verify()
            client = connect(verify)

            class Pages:
                def _page(self, *args, **kwargs):
                    verify()
                    response = client._page(*args, **kwargs)
                    verify()
                    return response

            pages = Pages()
            expected = {row["Date"]: row["HolDiv"] for row in calendar["days"]}
            first = day(seen[-1]) + policy.DAY if seen else day(calendar["from"])
            first = max(first, policy.rolling_floor(now.date()))
            chunks = list(policy.chunks(first, through))
            for left, right in chunks:
                actual = bridge.auto.fetch_calendar(pages, left, right, verify(), clock=verify)
                require(all(expected[r["Date"]] == r["HolDiv"] for r in actual["days"]))
            for left, right in chunks:
                days = [s for s in missing if str(left) <= s <= str(right)]
                if days:
                    bridge.publish_chunk(fd, codes, days, pages, verify(), lambda _: verify(),
                                         inspect, clock=verify)
    verify()
    catalog.plan(root, **scope)
    verify()
    result = catalog.update(root, **scope)
    verify()
    catalog.load(root, light=True, **scope)
    return result["status"]
