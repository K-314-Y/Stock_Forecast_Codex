"""One retrospective comparison on the first sealed Light block. Linux CLI only."""
from contextlib import ExitStack, closing
import fcntl
import hashlib
import re
import math
import os
from pathlib import Path
import pwd
import sqlite3
import stat
import sys

import numpy as np
import optuna
from threadpoolctl import threadpool_limits

from engine import v10_five_model_compare as five
from research.small_mvp import jquants_light_activation as light
from research.small_mvp import jquants_light_cli as cli
from research.small_mvp.jquants_light_activation import (
    _hash, catalog, day, digest, encode, loop, policy, read, require,
)

BUDGET = 100
DB = "study.sqlite3"
STARTED = "started.json"
RESERVED = "reserved.json"
ACCEPT = "accepted.sha256"
FLAGS = dict(study_only=True, forward_eligible=False, live_forward_eligible=False,
             is_pit=False, adoption_allowed=False)


def _stopped():
    require("JQUANTS_API_KEY" not in os.environ)
    state = cli.system()
    require(type(state) is tuple and state == light.STOPPED)
    require("JQUANTS_API_KEY" not in os.environ)


def _private_file(fd, name, *, readonly=False):
    st = os.stat(name, dir_fd=fd, follow_symlinks=False)
    modes = (0o400, 0o600) if readonly else (0o600,)
    require(stat.S_ISREG(st.st_mode) and stat.S_IMODE(st.st_mode) in modes
            and st.st_nlink == 1 and st.st_uid == os.geteuid())
    return st.st_dev, st.st_ino


def _read_accept(fd):
    inode = _private_file(fd, ACCEPT, readonly=True)
    with os.fdopen(os.open(ACCEPT, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                           dir_fd=fd), "rb") as stream:
        st = os.fstat(stream.fileno())
        require((st.st_dev, st.st_ino) == inode and st.st_size == 64)
        value = stream.read(65)
    require(_private_file(fd, ACCEPT, readonly=True) == inode)
    return value


def _checkpoint(fd):
    """Non-data digest for independent, append-only operator checkpoints."""
    names = sorted(os.listdir(fd))
    require(DB in names and set(names) <= {DB, STARTED, RESERVED})
    entries = []
    for name in names:
        inode = _private_file(fd, name)
        with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                               dir_fd=fd), "rb") as stream:
            st = os.fstat(stream.fileno())
            require((st.st_dev, st.st_ino) == inode)
            sha = hashlib.file_digest(stream, "sha256").hexdigest()
            after = os.fstat(stream.fileno())
            require((st.st_size, st.st_mtime_ns, st.st_ctime_ns) ==
                    (after.st_size, after.st_mtime_ns, after.st_ctime_ns))
        require(_private_file(fd, name) == inode)
        entries.append([name, list(inode), st.st_size, sha])
    require(sorted(os.listdir(fd)) == names)
    return _hash(entries)


def _trusted_parents(path):
    """Reject writable ancestors and same-device mount aliases."""
    for parent in (path, *path.parents):
        st = parent.lstat()
        require(stat.S_ISDIR(st.st_mode) and st.st_uid in (0, os.geteuid()))
        # A root-owned sticky temporary directory cannot rename another owner's
        # private child. This also permits the isolated synthetic fixtures.
        sticky_root = st.st_uid == 0 and bool(st.st_mode & stat.S_ISVTX)
        require(not (st.st_mode & 0o022) or sticky_root)
        if parent != Path("/") and _mount_change(parent):
            require(st.st_dev != parent.parent.stat().st_dev)


def _chain(path):
    return {(p.stat().st_dev, p.stat().st_ino)
            for p in (path, *path.parents) if p.exists()}


def _overlap(a, b):
    if a.is_relative_to(b) or b.is_relative_to(a):
        return True
    for first, second in ((a, b), (b, a)):
        if first.exists():
            st = first.stat()
            if (st.st_dev, st.st_ino) in _chain(second):
                return True
    return False


def _paths(home, free, ledger, study, authority):
    base = light.bridge.collector.BASE
    require(base.is_absolute() and base.resolve(strict=False) == base
            and all(not p.is_symlink() for p in (base, *base.parents)))
    for path in (home/"dataset", home/"journal"):
        require(not _mount_change(path))
    seen = []
    for path in (home, free, ledger, study, authority):
        loop.directory(path)
        _trusted_parents(path)
        for other in seen:
            require(not _overlap(path, other))
        seen.append(path)
        if path == free and path.is_relative_to(base) and path != base:
            # Free journal may be a descendant of the legacy collector tree.
            # Existing loop.directory and policy.check_paths still apply.
            continue
        require(not _overlap(base, path))


def _mount_change(path):
    def mount(p):
        fd = os.open(p, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            return next(line for line in Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines()
                        if line.startswith("mnt_id:"))
        finally:
            os.close(fd)
    return mount(path) != mount(path.parent)


def _inventory(fd):
    # snapshot validates contents. Pin each leaf under the retained shared lock.
    result = []
    light._storage(fd)
    for name in sorted(os.listdir(fd)):
        child = catalog._open_sub_dir(fd, name)
        try:
            require(os.fstat(child).st_mode == stat.S_IFDIR | 0o700)
            for leaf in sorted(os.listdir(child)):
                st = os.stat(leaf, dir_fd=child, follow_symlinks=False)
                catalog._check_file_stat(st)
                require(st.st_nlink == 1)
                result.append((name, leaf, st.st_dev, st.st_ino, st.st_size, st.st_ctime_ns))
        finally:
            os.close(child)
    return _hash(result)


def _code():
    return _hash([digest(Path(p).read_bytes()) for p in (
        __file__, cli.__file__, five.__file__, five.research.__file__,
        five.search.__file__, five.shared.__file__)])


def _session(stack, home, receipt, limit, expected_checkpoint):
    _stopped()
    require(os.getuid() == os.geteuid())
    owner = Path(pwd.getpwuid(os.geteuid()).pw_dir)
    study, authority = owner/".v10-five-study", owner/".v10-five-acceptance"
    root, job = home/"dataset", home/"journal"
    account = light._open(stack, home.parent, fcntl.LOCK_EX)
    base = light._open(stack, home, fcntl.LOCK_EX)
    require(set(os.listdir(base)) == {"config.json", "dataset", "journal"})
    raw = read(base, "config.json")
    cfg = catalog._loads_strict_json(raw)
    require(set(cfg) == light.FIELDS and cfg["profile"] == light.PROFILE
            and cfg["approved"] is True and type(cfg["contract"]) is dict)
    codes = light.bridge._codes(cfg["codes"])
    require(codes == cfg["codes"])
    fields = dict(cfg["contract"])
    for key in ("confirmed_on", "expires_on"):
        fields[key] = day(fields[key])
    contract = policy.Contract(**fields)
    now = latest = policy._local(cli.clock())

    def check_time():
        nonlocal latest
        current = policy._local(cli.clock())
        require(current >= latest and current.date() == now.date())
        latest = current
        policy.check_contract(contract, current, metadata=(home/"config.json").lstat(),
                              owner_uid=os.geteuid())

    _stopped()
    check_time()
    free = cli.absolute(cfg["free_journal"])
    ledger = cli.Ledger(stack, receipt, None)
    _paths(home, free, ledger.directory, study, authority)
    data = light._open(stack, root, fcntl.LOCK_SH)
    collector = light.bridge.collector.BASE
    # Raw snapshot directories and the catalog are siblings within dataset.
    snapshots = set(os.listdir(data)) - {catalog.VERSIONS_DIR_NAME}
    require(snapshots)
    for name in snapshots:
        require(not _mount_change(root/name))
        policy.check_paths(
            policy.Paths(str(root/name), str(root/catalog.VERSIONS_DIR_NAME), str(job)),
            policy.Paths(str(collector), str(collector/catalog.VERSIONS_DIR_NAME), str(free)))
    require(not _mount_change(root/catalog.VERSIONS_DIR_NAME))
    output = light._open(stack, job, fcntl.LOCK_EX)
    old = light._open(stack, free, fcntl.LOCK_SH)
    handles = [(home.parent, account), (home, base), (root, data), (job, output), (free, old)]
    seal = ledger.prepare(home, free, handles)
    ids = [light._identity(*pair) for pair in handles]
    auth = light._open(stack, authority, fcntl.LOCK_SH)
    dest = light._open(stack, study, fcntl.LOCK_EX)
    handles.extend([(ledger.directory, ledger.fd), (authority, auth), (study, dest)])
    identities = [light._identity(*pair) for pair in handles]
    require(len({tuple(i[1:]) for i in identities}) == len(handles))
    db_id = _private_file(dest, DB)
    acceptance = _hash([digest(ledger.raw), ledger.identity, ledger.source.name,
                        identities[-1], db_id]).encode()
    auth_id = _private_file(auth, ACCEPT, readonly=True)
    require(type(expected_checkpoint) is str and re.fullmatch(r"[0-9a-f]{64}", expected_checkpoint)
            and _checkpoint(dest) == expected_checkpoint)
    code = _code()

    def gate():
        check_time()
        _stopped()
        ledger.check()
        require([light._identity(*pair) for pair in handles] == identities)
        require(read(base, "config.json") == raw and set(os.listdir(base)) ==
                {"config.json", "dataset", "journal"})
        require("config.json" not in os.listdir(output))
        require(_private_file(auth, ACCEPT, readonly=True) == auth_id and _read_accept(auth) == acceptance)
        require(_private_file(dest, DB) == db_id and set(os.listdir(dest)) <= {DB, STARTED, RESERVED})
        require(_code() == code)
        check_time()

    gate()
    through = now.date() - (1 if now.hour >= 6 else 2) * policy.DAY
    sessions = light._calendar(cfg["calendar"], now)
    _, _, _, floor, evidence, stamp = light._history(old, loop.NOTICE)
    require(floor and day(floor) <= through and stamp <= now)
    pin = dict(profile=light.PROFILE, identities=ids, config_sha=digest(raw), source=light._source(),
               floor=floor, free_head=evidence, calendar_sha=_hash(sessions),
               features=20, block=20, label_gap=1, exclusive_floor=True)
    notice = dict(scope=loop.NOTICE["scope"], restrictions=loop.NOTICE["restrictions"],
                  is_pit=False, limitations=loop.NOTICE["limitations"][1:], **pin)
    anchor = _hash(notice)
    require(os.getxattr(base, light.ANCHOR) == encode(notice))
    last, _, _, end, head, stamp = light._history(output, notice, floor)
    require(last["status"] == "COMPLETED" and stamp <= now and seal == _hash([anchor, head]))
    require(ledger.raw == cli.receipt(dict(status="COMPLETED", anchor=anchor, seal=seal,
                                          free_head=evidence, head=head, floor=floor)))
    rows = [catalog._loads_strict_json(read(output, n)) for n in sorted(os.listdir(output))]
    require([r["status"] for r in rows] == ["HELD"] * (len(rows)-2) + ["RESERVED", "COMPLETED"])
    require(all(r["calendar_count"] == len(sessions) for r in rows))
    require(rows[-2]["champion"] == loop.INITIAL)
    require(all(r["version"] < last["version"] for r in rows[:-2]))
    inventory = _inventory(data)

    def verify():
        gate()
        _paths(home, free, ledger.directory, study, authority)
        require(os.getxattr(base, light.ANCHOR) == encode(notice) and light._source() == pin["source"])
        require(light._history(old, loop.NOTICE)[3:5] == (floor, evidence))
        require(light._history(output, notice, floor)[3:5] == (end, head))
        require(_inventory(data) == inventory)
        check_time()

    verify()
    scope = dict(codes=codes, contract_sessions=sessions)
    codes, dates, bars, meta = loop.snapshot(root, scope, last, anchor_stack=stack,
                                             through=through, light=True)
    verify()
    days = tuple(map(day, dates))
    pinned = policy.EvaluationPolicy(day(floor))
    split = policy.split(days, pinned=pinned, requested=pinned, free_label_end=pinned.floor)
    require(split and len(split.outer) == len(split.inner) == 20)
    index = {d: i for i, d in enumerate(days)}
    groups = tuple([index[s.prediction] for s in group] for group in
                   (split.early, split.inner, split.train, split.outer))
    outer = groups[-1]
    meta.update(start=dates[outer[0]], viewed=dates[outer[-1]], label_end=dates[outer[-1]+1])
    require(all(row[k] == v for row in rows[-2:] for k, v in meta.items()))
    plan = dict(**FLAGS, **meta, seal=seal, acceptance=acceptance.decode(), code=code,
                dependencies=five._dependencies(), models=list(five.MODELS), budget=BUDGET,
                seed=42, bounds=[[dates[g[0]], dates[g[-1]], dates[g[-1]+1]] for g in groups])
    verify()

    def prepare():
        args = (days, dates, codes, bars)
        opts = dict(feature_end=light._before, light=True)
        parts = loop.prepare(groups, *args, **opts)
        require(parts is not None)
        early, inner, train, test = parts
        validation = loop.dataset(inner, *args, **opts)
        require(set(validation[1]) == {0, 1, 2})
        return early, validation, train, lambda: loop.dataset(test, *args, **opts)

    with threadpool_limits(limits=1):
        result = _study(dest, plan, verify, prepare, limit)
    verify()
    return dict(result, checkpoint_sha=_checkpoint(dest))


def _score(name, seed, params, fit, validation):
    options = dict(params)
    require(options.pop("window") is None)
    x, y = fit
    vx, vy = validation
    require(set(y) == set(vy) == {0, 1, 2})
    model = five._model(name, seed, options)
    model.fit(x, y)
    kwargs = {"thread_count": 1} if name == "catboost" else {}
    raw = model.predict_proba(vx, **kwargs)
    require(set(model.classes_) == {0, 1, 2})
    probs = five.research._align_and_validate_probs(raw, model.classes_)
    result = loop.score(vy, probs)
    return {key: result[key] for key in ("log_loss", "balanced_accuracy")}


def _ask(study, name, number):
    seed = five.research.derive_seed(42, name, str(number))
    study.sampler = optuna.samplers.TPESampler(seed=seed, n_startup_trials=five.TPE_STARTUP)
    trial = study.ask()
    require(trial.number == number)
    five._suggest(trial, name, (None,))
    return trial, seed


def _record(name, trial, loss):
    if loss is not None:
        require(type(loss) is float and math.isfinite(loss) and loss >= 0)
    return dict(name=name, number=trial.number, params=trial.params, loss=loss,
                checksum=five._trial_digest(name, trial.number, trial.params, loss))


def _tell(study, trial, loss):
    if loss is None:
        study.tell(trial, state=five.TrialState.FAIL)
    else:
        study.tell(trial, loss)


def _restore(records):
    require(len(records) <= BUDGET * len(five.MODELS))
    studies = {name: optuna.create_study(direction="minimize") for name in five.MODELS}
    for i, row in enumerate(records):
        name = five.MODELS[i // BUDGET]
        study = studies[name]
        trial, _ = _ask(study, name, i % BUDGET)
        require(encode(row) == encode(_record(name, trial, row["loss"])))
        _tell(study, trial, row["loss"])
    return studies


def _save(db, state):
    raw = encode(state)
    with db:
        db.execute("REPLACE INTO checkpoint VALUES (1, ?, ?)", (raw, digest(raw)))


def _load(db, plan, fresh):
    require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)])
    schema = "CREATE TABLE checkpoint (id INTEGER PRIMARY KEY, payload BLOB, sha TEXT)"
    if fresh:
        db.execute(schema)
        _save(db, dict(plan=plan, records=[]))
    require(db.execute("SELECT sql FROM sqlite_master").fetchall() == [(schema,)])
    (row,) = db.execute("SELECT * FROM checkpoint").fetchall()
    key, raw, sha = row
    require(key == 1 and digest(raw) == sha)
    state = catalog._loads_strict_json(raw)
    require(encode(state) == raw and encode(state["plan"]) == encode(plan))
    require({"plan", "records"} <= state.keys() <= {"plan", "records", "reserved", "metrics"})
    return state


def _study(fd, plan, verify, prepare, limit):
    verify()
    fresh = os.stat(DB, dir_fd=fd, follow_symlinks=False).st_size == 0
    started = encode(dict(plan_sha=_hash(plan), label_end=plan["label_end"], **FLAGS))
    prepared = None
    if fresh:
        require(set(os.listdir(fd)) == {DB})
        prepared = prepare()
        verify()
        cli.create(fd, STARTED, started)
    require(read(fd, STARTED) == started)
    uri = f"file:/proc/self/fd/{fd}/{DB}?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, timeout=0)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA synchronous=FULL")
        require(db.execute("PRAGMA journal_mode").fetchone() == ("delete",))
        state = _load(db, plan, fresh)
        if fresh:
            os.fsync(fd)
        records = state["records"]
        studies = _restore(records)
        spent = RESERVED in os.listdir(fd)
        total = BUDGET * len(studies)
        report = dict(**FLAGS, label_end=plan["label_end"], attempted=len(records))
        verify()
        if spent or "reserved" in state or "metrics" in state:
            require(spent and len(records) == total and all(
                five._qualified(s.trials, BUDGET) for s in studies.values()))
            key = _hash([plan, records])
            require(read(fd, RESERVED) == encode(dict(key=key, label_end=plan["label_end"], **FLAGS)))
            if "reserved" not in state:
                require("metrics" not in state)
                return dict(report, status="FAILED")
            require(state["reserved"] == key)
            if "metrics" not in state:
                return dict(report, status="FAILED")
            require(set(state["metrics"]) == set(studies))
            for name, metrics in state["metrics"].items():
                require(set(metrics) == {"log_loss", "balanced_accuracy", "trial"}
                        and metrics["trial"] == studies[name].best_trial.number
                        and 0 <= metrics["balanced_accuracy"] <= 1 and metrics["log_loss"] >= 0)
            return dict(report, status="COMPLETE", metrics=state["metrics"])

        early, inner, train, outer = prepared if prepared is not None else prepare()
        for i in range(len(records), min(total, len(records) + limit)):
            verify()
            name = five.MODELS[i // BUDGET]
            study = studies[name]
            trial, seed = _ask(study, name, i % BUDGET)
            # Charge before fit. An interruption leaves a deterministic FAIL.
            records.append(_record(name, trial, None))
            _save(db, state)
            try:
                loss = _score(name, seed, trial.params, early, inner)["log_loss"]
            except Exception as exc:
                if not (isinstance(exc, ValueError) or five._candidate_error(name, exc)):
                    raise
                loss = None
            verify()
            records[-1] = _record(name, trial, loss)
            _tell(study, trial, loss)
            _save(db, state)
        report["attempted"] = len(records)
        verify()
        if len(records) < total:
            return dict(report, status="PARTIAL")
        if not all(five._qualified(s.trials, BUDGET) for s in studies.values()):
            return dict(report, status="FAILED")
        require(read(fd, STARTED) == started)
        require(encode(_load(db, plan, False)) == encode(state))
        key = _hash([plan, records])
        verify()
        marker = encode(dict(key=key, label_end=plan["label_end"], **FLAGS))
        cli.create(fd, RESERVED, marker)
        state["reserved"] = key
        _save(db, state)
        verify()
        require(read(fd, RESERVED) == marker)
        test = outer()
        require(set(test[1]) == {0, 1, 2})
        metrics = {}
        for name, study in studies.items():
            verify()
            best = study.best_trial
            seed = five.research.derive_seed(42, "final", name)
            require(read(fd, RESERVED) == marker)
            metrics[name] = dict(_score(name, seed, best.params, train, test), trial=best.number)
        verify()
        require(read(fd, RESERVED) == marker)
        state["metrics"] = metrics
        _save(db, state)
        verify()
        return dict(report, status="COMPLETE", metrics=metrics)


def main(argv=None):
    mask = os.umask(0o077)
    try:
        home, receipt, budget, expected_checkpoint = sys.argv[1:] if argv is None else argv
        limit = int(budget)
        require(0 <= limit <= 500)
        with ExitStack() as stack:
            # Also silence native libraries, including candidate diagnostics.
            sink = stack.enter_context(open(os.devnull, "w"))
            for fd in (1, 2):
                saved = os.dup(fd)
                stack.callback(os.close, saved)
                stack.callback(os.dup2, saved, fd)
                os.dup2(sink.fileno(), fd)
            stack.callback(sys.stdout.flush)
            stack.callback(sys.stderr.flush)
            result = _session(stack, cli.absolute(home), receipt, limit, expected_checkpoint)
    except (Exception, KeyboardInterrupt, SystemExit):
        print("BLOCKED")
        return 2
    finally:
        os.umask(mask)
    print(encode(result).decode())
    return int(result["status"] == "FAILED")


if __name__ == "__main__":
    sys.exit(main())
