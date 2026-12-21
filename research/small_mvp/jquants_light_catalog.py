"""Stage 3. Temporary synthetic accounts only, without any live adapter."""
from contextlib import contextmanager, ExitStack
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta
import fcntl
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from . import jquants_auto_acquisition as auto
from . import jquants_history_collector as collector
from . import jquants_incremental_dataset as dataset
from . import jquants_light_policy as policy
from . import jquants_light_rehearsal as fixture
from .private_history_loop import digest, encode, read, require

PROFILE = "LIGHT_FAKE_CATALOG_V1"


@dataclass(frozen=True)
class Account:
    root: Path
    identities: tuple
    contract: policy.Contract
    codes: tuple
    start: date
    free: tuple
    profile: str = PROFILE

    def config(self):
        contract = asdict(self.contract)
        for key in ("confirmed_on", "expires_on"):
            contract[key] = str(contract[key])
        return encode(dict(profile=self.profile, contract=contract, codes=self.codes,
                           start=str(self.start), free=list(map(str, self.free)),
                           identities=self.identities))


def _paths(account):
    root = account.root
    require(root.parent == Path("/tmp") and root.name.startswith("v10-light-catalog-"))
    require(account.profile == PROFILE and type(account.contract) is policy.Contract)
    require(account.free and type(account.start) is date)
    for path in (collector.BASE, *account.free):
        require(path.is_absolute() and ".." not in path.parts and path.anchor == "/")
        require(not root.is_relative_to(path) and not path.is_relative_to(root))
    return root, root / "dataset", root / "journal"


def _codes(codes):
    codes = dataset._normalize_codes_arg(codes)
    require(len(codes) <= 15 and all(collector.TICKER.fullmatch(c) for c in codes))
    return codes


@contextmanager
def create_fixture(contract, codes, start, *, free_roots):
    """Pin the synthetic scope. Free paths are exclusions only, never opened."""
    codes = _codes(codes)
    require(isinstance(free_roots, (tuple, list)))
    with TemporaryDirectory(prefix="v10-light-catalog-", dir="/tmp") as tmp:
        root = Path(tmp)
        free = tuple(map(Path, free_roots))
        paths = _paths(Account(root, (), contract, tuple(codes), start, free))
        for path in paths[1:]:
            path.mkdir(mode=0o700)
        ids = tuple(map(fixture._identity, paths))
        account = Account(root, ids, contract, tuple(codes), start, free)
        with ExitStack() as stack:
            fixture._write(fixture._open(stack, root), "config.json", account.config())
        yield account


@dataclass(slots=True)
class FakeClient:
    """Scripted (expected params, payload or HTTP error number) in request order."""
    pages: list
    calls: list = field(default_factory=list, init=False)


def rehearse(account, *, client, clock, calendar, expected_sessions):
    require(type(client) is FakeClient and type(client.pages) is list)
    require(type(account) is Account and len(set(account.identities)) == 3)
    paths = _paths(account)
    root, raw, journal = paths
    require(tuple(map(fixture._identity, paths)) == account.identities)
    with ExitStack() as stack:
        base = fixture._open(stack, root)
        job = fixture._open(stack, "journal", base)
        fcntl.flock(job, fcntl.LOCK_EX | fcntl.LOCK_NB)
        now = policy._local(clock())
        today = now.date()
        end = today - (1 if now.hour >= 6 else 2) * policy.DAY
        days_open = auto.calendar_days(calendar, account.start, end, now)
        sessions = [s for s, opened in days_open.items()
                    if opened and str(account.start) <= s <= str(end)]
        require(sessions and sessions == expected_sessions)

        def authorize(at):
            current = policy._local(clock())
            require(current >= now and current.date() == at.date() == today)
            require(tuple(map(fixture._identity, paths)) == account.identities)
            require(os.path.samestat(os.fstat(base), root.lstat()))
            require(os.path.samestat(os.fstat(job), journal.lstat()))
            require(read(base, "config.json") == account.config())
            policy.check_contract(account.contract, at, metadata=(root / "config.json").lstat(),
                                  owner_uid=os.geteuid())

        authorize(now)
        require(not os.listdir(job))
        codes = _codes(list(account.codes))
        scope = dict(codes=codes, expected_sessions=sessions)
        with dataset._locked_root(raw, exclusive=True) as fd:
            require(os.path.samestat(os.fstat(fd), raw.lstat()))
            seen = []
            names = dataset._discover_completed_snapshot_names(fd)
            require(set(os.listdir(fd)) <= {*names, dataset.VERSIONS_DIR_NAME})

            def inspect(handle, name):
                snap = dataset._inspect_snapshot(handle, name, now)
                days = snap["expected_sessions"]
                require((date.fromisoformat(days[-1]) - date.fromisoformat(days[0])).days < 730)
                require(set(snap["files"]) == {c + ".json" for c in codes})
                require(all(r["AdjFactor"] > 0 and r["Vo"] > 0 for r in snap["rows"].values()))
                return days

            for name in names:
                days = inspect(fd, name)
                require(name == f"jquants_history_light_{days[0]}_{days[-1]}")
                seen.extend(days)
            require(seen == sessions[:len(seen)])
            previous = dataset._read_and_validate_version_chain(fd)
            if previous:
                state = previous["state"]
                require(state["expected_sessions"] == seen[:len(state["expected_sessions"])])
                dataset._prepare_update_locked(fd, codes=codes, expected_sessions=seen)
            missing = sessions[len(seen):]
            if missing:
                first = date.fromisoformat(missing[0])
                require(first >= policy.rolling_floor(today))
                for left, right in policy.chunks(first, end):
                    days = [s for s in missing if str(left) <= s <= str(right)]
                    if days:
                        _collect(fd, codes, days, client, now, authorize, inspect)
        # Keep the journal lock across the catalog API's own root locks.
        authorize(now)
        plan = dataset.plan(raw, **scope)
        authorize(now)
        result = dataset.update(raw, **scope)
        authorize(now)
        rows = dataset.load(raw, light=True, **scope)
        return dict(fixture.NOTICE, profile=PROFILE, available_at=None,
                    plan=plan, result=result, rows=rows)


def _collect(fd, codes, days, client, now, authorize, inspect):

    class Pages:
        def _page(self, params):
            slot = now
            if client.calls:
                slot = max(now, client.calls[-1] + timedelta(seconds=15))
            authorize(slot)
            require(bool(client.pages))
            expected, body = client.pages.pop(0)
            require(params == expected)
            client.calls.append(slot)
            if type(body) is int:
                raise collector.CollectionError("FAKE_HTTP_ERROR")
            return body, dict(response_body_sha256=digest(encode(body)), retrieved_at=now.isoformat())

    publish_chunk(fd, codes, days, Pages(), now, authorize, inspect)


def publish_chunk(fd, codes, days, pages, now, authorize, inspect, *, clock=None):
    start, end = days[0], days[-1]
    acquired = []
    for code in codes:
        rows, sources = collector.fetch_code(pages, code, start, end, days)
        parsed = dataset._loads_strict_json(encode(rows), parse_float_decimal=True)
        policy.check_rows(parsed, code, tuple(map(date.fromisoformat, days)))
        acquired.append((code, rows, sources))

    def verify(handle, name):
        authorize(now)
        require(inspect(handle, name) == days)

    target = Path(f"/proc/self/fd/{fd}") / f"jquants_history_light_{start}_{end}"
    collector._publish(fd, target, start, end, days, acquired, clock() if clock else now, verify=verify)
