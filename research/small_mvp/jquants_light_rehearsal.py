"""Linux synthetic account only. No credentials, client, production paths or CLI."""
from contextlib import ExitStack
from dataclasses import asdict, dataclass
from datetime import date
import fcntl
import os
from pathlib import Path
import tempfile
from shutil import rmtree

from . import jquants_light_policy as policy
from . import private_history_loop as loop
from .private_history_loop import day, digest, encode, require

HEAD = "user.v10_light_head"
CODE = "12340"
STORES = ("raw", "catalog", "job")
NOTICE = dict(profile="LIGHT_OFFLINE_V1", synthetic=True, execution_eligible=False,
              training_eligible=False, is_pit=False,
              restrictions=["PIT_UNVERIFIED", "NO_OFFICIAL_PROMOTION"])


def _write(fd, name, raw):
    handle = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=fd)
    with os.fdopen(handle, "wb") as out:
        os.fchmod(handle, 0o600)
        out.write(raw)
        out.flush()
        os.fsync(handle)
    os.fsync(fd)
    require(loop.read(fd, name) == raw)


def _open(stack, path, parent=None):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    stack.callback(os.close, fd)
    return fd


def _identity(path):
    st = loop.directory(path)
    return st.st_dev, st.st_ino


@dataclass(frozen=True)
class Account:
    root: Path
    identities: tuple
    pin: str


def create_fixture(contract, requested, free_label_ends, now):
    """One fresh temporary tree per fictitious account. Caller owns cleanup."""
    require(type(requested) is policy.EvaluationPolicy)
    ends = tuple(free_label_ends)
    require(ends and all(type(d) is date for d in ends) and max(ends) == requested.floor)
    require(type(contract) is policy.Contract)
    cfg = dict(notice=NOTICE, floor=str(requested.floor), contract=asdict(contract))
    for key in ("confirmed_on", "expires_on"):
        cfg["contract"][key] = str(cfg["contract"][key])
    raw = encode(cfg)
    evidence = encode([str(d) for d in ends])
    root = Path(tempfile.mkdtemp(prefix="v10-light-fake-", dir="/tmp"))
    with ExitStack() as cleanup, ExitStack() as stack:
        cleanup.callback(rmtree, root)
        fd = _open(stack, root)
        for name in STORES:
            os.mkdir(name, 0o700, dir_fd=fd)
        _write(fd, "config.json", raw)
        _write(fd, "free_fixture.json", evidence)
        policy.check_contract(contract, now, metadata=os.stat("config.json", dir_fd=fd,
                                                             follow_symlinks=False),
                              owner_uid=os.geteuid())
        pin = digest(raw + evidence)
        os.setxattr(fd, HEAD, pin.encode(), os.XATTR_CREATE)
        os.fsync(fd)
        ids = tuple(map(_identity, (root, *(root/n for n in STORES))))
        require(len(set(ids)) == 4)
        cleanup.pop_all()
    return Account(root, ids, pin)


def _authorize(account, fds, requested, now, head):
    root = account.root
    for path, fd, expected in zip((root, *(root/n for n in STORES)), fds,
                                  account.identities, strict=True):
        st = os.fstat(fd)
        require(_identity(path) == expected == (st.st_dev, st.st_ino))
    fd = fds[0]
    require(set(os.listdir(fd)) == {*STORES, "config.json", "free_fixture.json"})
    require(os.getxattr(fd, HEAD) == head.encode())
    raw = loop.read(fd, "config.json")
    evidence = loop.read(fd, "free_fixture.json")
    require(digest(raw + evidence) == account.pin)
    cfg = loop.catalog._loads_strict_json(raw)
    floor = max(map(day, loop.catalog._loads_strict_json(evidence)))
    pinned = policy.EvaluationPolicy(floor)
    require(type(requested) is policy.EvaluationPolicy and requested == pinned
            and cfg["notice"] == NOTICE and day(cfg["floor"]) == floor)
    fields = cfg["contract"]
    for key in ("confirmed_on", "expires_on"):
        fields[key] = day(fields[key])
    policy.check_contract(policy.Contract(**fields), now,
                          metadata=os.stat("config.json", dir_fd=fd, follow_symlinks=False),
                          owner_uid=os.geteuid())
    return pinned


def _history(account, fds, pending=False):
    root, raw, catalog, job = fds
    head, last, champion, prior = account.pin, None, loop.INITIAL, []
    names = sorted(os.listdir(raw))
    require(names == sorted(os.listdir(catalog)))
    expected = []
    for i, name in enumerate(names, 1):
        require(name == f"{i:08}.json")
        source = loop.read(raw, name)
        manifest = loop.read(catalog, name)
        rows = loop.catalog._loads_strict_json(source)
        require(rows[:len(prior)] == prior and len(rows) > len(prior))
        prior = rows
        require(manifest == _manifest(source, rows))
        reserved_only = pending and i == len(names)
        for status in (("RESERVED",) if reserved_only else ("RESERVED", "COMPLETED")):
            filename = name + "." + status
            expected.append(filename)
            data = loop.read(job, filename)
            entry = loop.catalog._loads_strict_json(data)
            require(entry["previous"] == head and entry["status"] == status
                    and entry["notice"] == NOTICE and entry["catalog"] == digest(manifest)
                    and entry["label_end"] == rows[-1]["Date"])
            if status == "RESERVED":
                start = day(entry["start"])
                require(last is None or start > last)
            else:
                require(day(entry["start"]) == start)
                champion = entry["result"]["champion"]
                loop.check_champion(champion)
                last = day(entry["label_end"])
            head = digest(data)
    require(set(os.listdir(job)) == set(expected) and os.getxattr(root, HEAD) == head.encode())
    return head, last, champion, prior, len(names)


def _manifest(source, rows):
    return encode(dict(notice=NOTICE, code=CODE, sha=digest(source),
                       sessions=[r["Date"] for r in rows]))


def _feature_end(days, i):
    return i


def rehearse(account, requested, rows, clock):
    """Complete, increasing integer fake bars. Weekdays are synthetic sessions."""
    root = account.root
    require(root.parent == Path("/tmp") and root.name.startswith("v10-light-fake-"))
    with ExitStack() as stack:
        fd = _open(stack, root)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fds = (fd, *(_open(stack, n, fd) for n in STORES))
        _, raw, catalog, job = fds
        head = os.getxattr(fd, HEAD).decode()
        now = clock()
        pinned = _authorize(account, fds, requested, now, head)
        head, last, champion, prior, count = _history(account, fds)
        source = encode(rows)
        rows = loop.catalog._loads_strict_json(source)
        require(rows and rows[:len(prior)] == prior)
        chunks = policy.plan(now).chunks
        first, end = day(rows[0]["Date"]), day(rows[-1]["Date"])
        require(chunks[0][0] <= first <= end <= chunks[-1][1])
        days = tuple(d for i in range((end-first).days+1)
                     if (d := first+i*policy.DAY).weekday() < 5)
        sessions = [str(d) for d in days]
        policy.check_rows(loop.catalog._loads_strict_json(source, parse_float_decimal=True), CODE, days)
        require([r["Date"] for r in rows] == sessions)
        split = policy.split(days, pinned=pinned, requested=requested,
                             free_label_end=pinned.floor, previous_light_end=last)
        if split is None:
            return "HELD"
        index = {d: i for i, d in enumerate(days)}
        parts = tuple([index[s.prediction] for s in group]
                      for group in (split.early, split.inner, split.train, split.outer))
        end = split.outer[-1].label_end
        rows = rows[:index[end]+1]
        source = encode(rows)
        manifest = _manifest(source, rows)
        name = f"{count+1:08}.json"

        def check():
            current = clock()
            _authorize(account, fds, requested, current, head)
            require(policy.plan(current).chunks == chunks)

        def append(status, **extra):
            nonlocal head
            check()
            require(loop.read(raw, name) == source and loop.read(catalog, name) == manifest)
            data = encode(dict(status=status, previous=head, notice=NOTICE,
                               catalog=digest(manifest), floor=str(pinned.floor),
                               start=str(split.outer[0].prediction), label_end=str(end), **extra))
            _write(job, name+"."+status, data)
            require(os.getxattr(fd, HEAD) == head.encode())
            head = digest(data)
            os.setxattr(fd, HEAD, head.encode(), os.XATTR_REPLACE)
            os.fsync(fd)

        check()
        require(_history(account, fds)[0] == head)
        _write(raw, name, source)
        _write(catalog, name, manifest)
        saved = loop.read(raw, name)
        stored = loop.catalog._loads_strict_json(loop.read(catalog, name))
        require(saved == source and encode(stored) == manifest and stored["sha"] == digest(saved))
        bars = {(r["Date"], CODE): r for r in loop.catalog._loads_strict_json(saved, parse_float_decimal=True)}
        inputs = days, stored["sessions"], [CODE], bars
        fits = loop.prepare(parts, *inputs, feature_end=_feature_end, light=True)
        require(fits is not None)
        append("RESERVED")
        check()
        require(_history(account, fds, pending=True)[0] == head)
        result = loop.evaluate(fits, *inputs, champion, feature_end=_feature_end, light=True)
        require(_history(account, fds, pending=True)[0] == head)
        append("COMPLETED", result=result)
        check()
        _history(account, fds)
        return "COMPLETED"
