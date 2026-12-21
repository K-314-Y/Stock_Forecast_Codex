"""Offline personal historical comparison. No publication or prediction interface."""
import errno
import fcntl
import hashlib
import json
import os
import stat
import sys
import warnings
from bisect import bisect_right
from contextlib import ExitStack
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import numpy as np
import optuna
from sklearn.ensemble import RandomForestClassifier
from sklearn.exceptions import ConvergenceWarning
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from engine.v10_scheduled_retraining import FIXED_CLASSES, compute_fixed_label
from . import jquants_incremental_dataset as catalog

DELAY = timedelta(days=85)
BLOCK = 20
SEED = 314
INITIAL = {"kind": "logistic", "strength": 1.0}
HEAD = "user.v10_private_head"
NOTICE = dict(scope="retrospective_private_research_only", is_pit=False,
              restrictions=["RETROSPECTIVE_PRIVATE_ONLY", "PIT_UNVERIFIED",
                            "NO_OFFICIAL_PROMOTION"],
              limitations=["unknown_receipt_85_calendar_day_proxy",
                           "pre_correction_history_unknown", "fixed_universe_selection_survival_bias"])
JST = timezone(timedelta(hours=9))


class RetryLater(Exception):
    pass


class InvalidProbability(ValueError):
    pass


def require(ok):
    if not ok:
        raise ValueError("STOP")


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def encode(value):
    return json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()


def day(value):
    return date.fromisoformat(catalog._validate_date_str(value))


def today():
    return datetime.now(JST).date()


def authorize(cfg):
    require(cfg["private_opt_in"] is True and cfg["contract_confirmed"] is True)
    require(day(cfg["contract_confirmed_on"]) <= today() <= day(cfg["contract_expires_on"]))


def directory(path, output=True):
    require(path.is_absolute() and path.resolve(strict=True) == path)
    require(all(not p.is_symlink() for p in (path, *path.parents)))
    require(".." not in path.parts)
    if not output:
        return
    require(".git" not in path.parts)
    require(not path.is_relative_to(Path(__file__).resolve().parents[2]))
    for p in (path, *path.parents):
        git = p / ".git"
        try:
            git.lstat()
        except FileNotFoundError:
            continue
        require(git.is_dir() and not git.is_symlink() and not (git / "HEAD").exists())
    st = path.lstat()
    require(st.st_uid == os.geteuid() and st.st_mode == stat.S_IFDIR | 0o700)
    return st


def read(fd, name):
    before = os.stat(name, dir_fd=fd, follow_symlinks=False)
    require(stat.S_ISREG(before.st_mode))
    handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    with os.fdopen(handle, "rb") as stream:
        st = os.fstat(handle)
        require(os.path.samestat(before, st) and st.st_uid == os.geteuid() and st.st_nlink == 1
                and st.st_mode == stat.S_IFREG | 0o600)
        return stream.read()


def check_champion(params):
    require(isinstance(params, dict))
    if params["kind"] == "logistic":
        require(set(params) == {"kind", "strength"} and type(params["strength"]) in (int, float)
                and 0.01 <= params["strength"] <= 10)
    else:
        require(params["kind"] == "forest" and set(params) == {"kind", "depth"}
                and type(params["depth"]) is int and 2 <= params["depth"] <= 6)


def check_generation(row, prior):
    status = row["status"]
    require(status in ("RESERVED", "COMPLETED", "HELD", "ANCHORED"))
    require((prior.get("status") == "RESERVED") == (status == "COMPLETED"))
    for key in ("version", "count"):
        require(type(row[key]) is int and row[key] >= prior.get(key, 1))
    for key in ("sha", "history"):
        catalog._validate_sha256_str(row[key])
    check_champion(row["champion"])
    viewed = row["viewed"]
    if viewed is not None:
        day(viewed)
    if status in ("RESERVED", "COMPLETED"):
        require(day(row["start"]) <= day(viewed) < day(row["label_end"]))
        if status == "RESERVED":
            require(prior.get("viewed") is None or row["start"] > prior["viewed"])
        else:
            require(all(row[k] == prior[k] for k in ("start", "viewed", "label_end")))
    else:
        require(viewed == prior.get("viewed"))
    if status in ("COMPLETED", "ANCHORED") or row["version"] == prior.get("version"):
        require(all(row[k] == prior[k] for k in ("version", "sha", "count", "history")))
    if prior and status != "COMPLETED":
        require(row["champion"] == prior["champion"])


def journal(fd, anchor=False, *, notice=NOTICE, audit_row=None, clock=None):
    """Immutable generations. Directory head also detects lost tail files."""
    names = sorted(set(os.listdir(fd)) - {"config.json"})
    initial_head = os.getxattr(fd, HEAD) if names else None
    previous = None
    last = {}
    modern = False
    for index, name in enumerate(names, 1):
        require(name == f"{index:08}.json")
        raw = read(fd, name)
        prior = last
        last = catalog._loads_strict_json(raw)
        require(last["previous"] == previous and last["notice"] == notice)
        previous = digest(raw)
        check_generation(last, prior)
        if audit_row is not None:
            audit_row(last)
        if "calendar_count" in last or "calendar_sha" in last:
            require(type(last["calendar_count"]) is int and last["calendar_count"] >= last["count"])
            catalog._validate_sha256_str(last["calendar_sha"])
            require((last["status"] == "ANCHORED") == (bool(prior) and not modern))
            if modern:
                require(last["calendar_count"] >= prior["calendar_count"])
                if last["calendar_count"] == prior["calendar_count"]:
                    require(last["calendar_sha"] == prior["calendar_sha"])
            modern = True
        else:
            require(not modern and last["status"] != "ANCHORED")

    require(not names or initial_head == previous.encode())
    require(anchor == (bool(names) and not modern))

    def check_head():
        if names or HEAD in os.listxattr(fd):
            require(names and os.getxattr(fd, HEAD) == previous.encode())

    check_head()

    def append(status, **fields):
        nonlocal previous
        check_head()
        raw = encode(dict(previous=previous, notice=notice, status=status,
                          recorded_at_jst=(clock() if clock else datetime.now(JST)).isoformat(), **fields))
        name = f"{len(names)+1:08}.json"
        handle = os.open(".pending", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=fd)
        with os.fdopen(handle, "wb") as stream:
            os.fchmod(handle, 0o600)
            stream.write(raw)
            stream.flush()
            os.fsync(handle)
        os.link(".pending", name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
        os.unlink(".pending", dir_fd=fd)
        os.fsync(fd)
        previous = digest(raw)
        os.setxattr(fd, HEAD, previous.encode())
        os.fsync(fd)
        names.append(name)
        check_head()

    return last, append, check_head


def unqualified(item):
    for key in ("rights_verified", "pit_verified", "forward_eligible", "live_forward_eligible"):
        require(item[key] is False)
    require(item["qualification"] == catalog.EXPECTED_QUALIFICATION
            and item.get("available_at") is None)


def validate(rows, codes, sessions, last, *, light=False):
    require(len(rows) == len(codes) * len(sessions))
    allowed = set(sessions)
    bars = {}
    for row in rows:
        unqualified(row)
        code, session = row["Code"], row["Date"]
        require(code in codes and (session, code) not in bars)
        bar = catalog._parse_bar_row({k: row[k] for k in catalog.EXACT_ROW_KEYS},
                                     expected_code=code, allowed_sessions=allowed)
        require((light is True or bar["AdjFactor"] == 1) and bar["Vo"] > 0)
        bars[session, code] = bar

    history = hashlib.sha256()
    for i, session in enumerate(sessions, 1):
        for code in codes:
            bar = bars[session, code]
            values = bar["_value_key"]
            ex = bar["ExRT"]
            ex_key = (("number", catalog._format_normalized_decimal(Decimal(ex)))
                      if type(ex) in (int, Decimal) else values[-1])
            history.update(encode([code, session, *values[:-1], ex_key]))
        if i == last.get("count"):
            require(history.hexdigest() == last["history"])
    return bars, history.hexdigest()


def snapshot(root, cfg, last, anchor_stack=None, *, through=None, light=False):
    codes = catalog._normalize_codes_arg(cfg["codes"])
    calendar = cfg["contract_sessions"]
    require(calendar == catalog._normalize_sessions_arg(calendar))
    require(all(day(s).weekday() < 5 for s in calendar))
    if last and anchor_stack is None:
        count = last["calendar_count"]
        require(len(calendar) >= count and digest(encode(calendar[:count])) == last["calendar_sha"])
    before = root.stat()
    catalog._verify_root_git_ignored(root)
    with ExitStack() as local:
        stack = anchor_stack if anchor_stack is not None else local
        fd = stack.enter_context(catalog._locked_root(root, exclusive=False))
        require(os.path.samestat(before, os.fstat(fd)))
        record = catalog._read_and_validate_version_chain(fd)
        if record is None and not last:
            raise RetryLater
        require(record is not None)
        state = record["state"]
        unqualified(state)
        require(state["available_at"] is None and (light is True or state["has_non_unit_adj_factor"] is False))
        sessions = state["expected_sessions"]
        n = len(sessions)
        require(n and sessions == calendar[:n] and day(sessions[-1]) <= (today() if through is None else through))
        require(state["codes"] == codes and state["row_count"] == n * len(codes))
        version, sha = record["version"], record["version_sha256"]
        if last:
            if anchor_stack is not None:
                require((version, sha, n) == (last["version"], last["sha"], last["count"]))
                require(last["viewed"] is None or last["viewed"] in sessions[:-1])
            else:
                require(n >= last["count"] and version >= last["version"])
            versions = catalog._open_sub_dir(fd, catalog.VERSIONS_DIR_NAME)
            try:
                old = catalog._read_regular_file(versions, f"v{last['version']:06}.json")
                require(digest(old) == last["sha"])
            finally:
                os.close(versions)
            require(version != last["version"] or sha == last["sha"])
        rows = catalog.load(root, codes=codes, expected_sessions=sessions, light=light)
        require(os.path.samestat(before, root.stat()))
        after = catalog._read_and_validate_version_chain(fd)
        require((after["version"], after["version_sha256"]) == (version, sha))
    bars, history = validate(rows, codes, sessions, last, light=light)
    require(state["has_non_unit_adj_factor"] is any(b["AdjFactor"] != 1 for b in bars.values()))
    if version == last.get("version"):
        require(n == last["count"] and history == last["history"])
    return codes, sessions, bars, dict(version=version, sha=sha, count=n, history=history)


def cutoff(days, i):
    return bisect_right(days, days[i] - DELAY, hi=i)


def eligible(days, indices, start):
    return [i for i in indices if days[i+1] + DELAY < days[start]]


def split(days, viewed):
    usable = [i for i in range(len(days)-1) if cutoff(days, i) >= 20]
    unused = [i for i in usable if not viewed or days[i] > day(viewed)]
    if len(unused) < BLOCK:
        return None
    outer = unused[:BLOCK] if viewed else unused[-BLOCK:]
    train = eligible(days, usable, outer[0])
    if len(train) < BLOCK:
        return None
    inner = train[-BLOCK:]
    early = eligible(days, train, inner[0])
    return (early, inner, train, outer) if len(early) >= BLOCK else None


def _light_window(window):
    """Rebase validated raw bars to the last session, without mutating history."""
    require(len(window) == 20)
    scale = Fraction(1)
    adjusted = []
    for bar in reversed(window):
        factor = Fraction(bar["AdjFactor"])
        require(factor > 0 and bar["Vo"] > 0)
        row = {key: Fraction(bar[key]) * scale for key in ("O", "H", "L", "C")}
        row["Vo"] = Fraction(bar["Vo"]) / scale
        adjusted.append(row)
        # The ex-date itself is already on the new basis.
        scale *= factor
    return adjusted[::-1]


def dataset(indices, days, sessions, codes, bars, feature_end=cutoff, light=False):
    x, y = [], []
    for i in indices:
        end = feature_end(days, i)
        if light is True:
            require(20 <= end <= i)
        for code in codes:
            window = [bars[s, code] for s in sessions[end-20:end]]
            if light is True:
                window = _light_window(window)
            else:
                require(all(b.get("AdjFactor", 1) == 1 for b in window))
            first, latest = window[0], window[-1]
            x.append([latest["C"]/first["C"], latest["C"]/window[-6]["C"],
                      latest["C"]/latest["O"], latest["H"]/latest["L"],
                      latest["Vo"]*20/sum(b["Vo"] for b in window)])
            label = bars[sessions[i+1], code]
            y.append(FIXED_CLASSES.index(compute_fixed_label(float(label["O"]), float(label["C"]))))
    features = np.asarray(x, dtype=float)
    if light is True:
        require(np.isfinite(features).all() and (features > 0).all())
    return features, np.asarray(y)


def probabilities(params, train, x):
    features, y = train
    require(set(y) == {0, 1, 2})
    if params["kind"] == "logistic":
        model = make_pipeline(StandardScaler(), LogisticRegression(
            C=params["strength"], random_state=SEED, max_iter=500))
    else:
        require(params["kind"] == "forest")
        model = RandomForestClassifier(n_estimators=48, max_depth=params["depth"],
                                       min_samples_leaf=10, random_state=SEED, n_jobs=1)
    model.fit(features, y)
    if params["kind"] == "logistic" and np.any(model[-1].n_iter_ >= model[-1].max_iter):
        raise ConvergenceWarning
    require(list(model.classes_) == [0, 1, 2])
    return model.predict_proba(x)


def score(y, p):
    if (p.shape != (len(y), 3) or not np.isfinite(p).all()
            or (p < 0).any() or (p > 1).any() or not np.allclose(p.sum(axis=1), 1)):
        raise InvalidProbability
    losses = -np.log(np.maximum(p[np.arange(len(y)), y], 1e-15))
    daily = losses.reshape(BLOCK, -1).mean(axis=1)
    correct = p.argmax(axis=1) == y
    recalls = [float(correct[y == c].mean()) for c in range(3) if (y == c).any()]
    return dict(log_loss=float(daily.mean()), daily_loss=daily.tolist(),
                balanced_accuracy=float(np.mean(recalls)), classes=len(recalls))


def candidate_score(params, fit, x, y):
    try:
        with warnings.catch_warnings(), np.errstate(over="raise", invalid="raise", divide="raise"):
            warnings.simplefilter("error", ConvergenceWarning)
            warnings.simplefilter("error", RuntimeWarning)
            result = score(y, probabilities(params, fit, x))
            if not np.isfinite(result["log_loss"]):
                raise InvalidProbability
            return result
    except (ConvergenceWarning, RuntimeWarning, FloatingPointError, OverflowError,
            InvalidProbability):
        return None


def select(early, inner):
    def objective(trial):
        if trial.suggest_categorical("kind", ["logistic", "forest"]) == "logistic":
            trial.suggest_float("strength", 0.01, 10, log=True)
        else:
            trial.suggest_int("depth", 2, 6)
        result = candidate_score(trial.params, early, *inner)
        if result is None:
            raise optuna.TrialPruned()
        return result["log_loss"]

    verbosity = optuna.logging.get_verbosity()
    try:
        optuna.logging.set_verbosity(optuna.logging.CRITICAL)
        sampler = optuna.samplers.TPESampler(seed=SEED, n_startup_trials=4)
        study = optuna.create_study(sampler=sampler)
        study.enqueue_trial(INITIAL)
        study.enqueue_trial({"kind": "forest", "depth": 3})
        study.optimize(objective, n_trials=8, n_jobs=1)
    finally:
        optuna.logging.set_verbosity(verbosity)
    trials = [(t.params, t.value) for t in study.trials]
    return (study.best_params if any(v is not None for _, v in trials) else None), trials


def improves(candidate, base):
    wins = sum(a < b for a, b in zip(candidate["daily_loss"], base["daily_loss"]))
    return (candidate["classes"] == 3 and wins >= 14
            and candidate["log_loss"] + 0.01 <= base["log_loss"]
            and candidate["balanced_accuracy"] >= base["balanced_accuracy"])


def prepare(parts, days, sessions, codes, bars, *, feature_end=cutoff, light=False):
    early, inner, train, outer = parts
    fits = []
    for indices in (early, train):
        try:
            with np.errstate(all="raise"):
                x, y = dataset(indices, days, sessions, codes, bars, feature_end, light)
        except (FloatingPointError, OverflowError):
            return None
        if not (np.isfinite(x).all() and np.isfinite(y).all() and set(y) == {0, 1, 2}):
            return None
        fits.append((x, y))
    return fits[0], inner, fits[1], outer


def evaluate(parts, days, sessions, codes, bars, champion, *, feature_end=cutoff, light=False):
    early, inner, fit, outer = parts
    candidate, trials = select(early, dataset(inner, days, sessions, codes, bars, feature_end, light))
    x, y = dataset(outer, days, sessions, codes, bars, feature_end, light)
    prior = np.bincount(fit[1], minlength=3) / len(fit[1])
    frequency = score(y, np.tile(prior, (len(y), 1)))
    base = candidate_score(champion, fit, x, y)
    result = candidate_score(candidate, fit, x, y) if candidate else None
    reasons = []
    if base is None:
        reasons.append("INCUMBENT_INVALID")
    if result is None:
        reasons.append("CANDIDATE_INVALID" if candidate else "NO_VALID_TRIAL")
    if frequency["classes"] < 3:
        reasons.append("OUTER_CLASS_MISSING")
    accepted = not reasons and improves(result, base) and improves(result, frequency)
    return dict(champion=candidate if accepted else champion, candidate=candidate,
                incumbent=champion, accepted=accepted, trials=trials, seed=SEED,
                reasons=reasons, frequency=frequency, baseline=base, challenger=result)


def check_output(home, fd, probe=False):
    st = os.fstat(fd)
    require(os.path.samestat(st, home.lstat()) and st.st_uid == os.geteuid()
            and st.st_mode == stat.S_IFDIR | 0o700)
    if probe:
        key = HEAD + "_probe"
        os.setxattr(fd, key, b"0"*64, os.XATTR_CREATE)
        try:
            require(os.getxattr(fd, key) == b"0"*64)
        finally:
            os.removexattr(fd, key)


CONTENTION = (errno.EAGAIN, errno.EWOULDBLOCK)


def catalog_busy(exc, anchor):
    if isinstance(exc, catalog.DatasetLockError):
        cause = exc.__cause__
        return (exc.code == "root_lock_unavailable" and isinstance(cause, OSError)
                and cause.errno in CONTENTION)
    cause = exc.__cause__ if isinstance(exc, catalog.DatasetError) else exc
    return not anchor and isinstance(cause, OSError) and cause.errno == errno.EINTR


def run(home, execute, anchor=False):
    require(not (execute and anchor))
    before = directory(home)
    fd = os.open(home, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in CONTENTION:
                raise RetryLater from exc
            raise
        require(os.path.samestat(before, os.fstat(fd)))
        check_output(home, fd)
        config = read(fd, "config.json")
        cfg = catalog._loads_strict_json(config)
        authorize(cfg)
        last, append, check_head = journal(fd, anchor)
        require(not last or last["status"] in ("COMPLETED", "HELD", "ANCHORED"))
        audit = dict(config_sha=digest(config))

        def publish(status, **fields):
            check_output(home, fd, probe=True)
            authorize(cfg)
            require(read(fd, "config.json") == config)
            append(status, **audit, **fields)

        try:
            calendar = cfg["contract_sessions"]
            require(isinstance(calendar, list))
            audit.update(calendar_count=len(calendar), calendar_sha=digest(encode(calendar)))
            root = Path(cfg["catalog_root"])
            directory(root, output=False)
            require(not root.is_relative_to(home) and not home.is_relative_to(root))
            if anchor:
                with ExitStack() as locks:
                    _, _, _, meta = snapshot(root, cfg, last, locks)
                    publish("ANCHORED", **meta, viewed=last["viewed"], champion=last["champion"])
                return "ANCHORED"
            codes, sessions, bars, meta = snapshot(root, cfg, last)
            check_head()
        except RetryLater:
            raise
        except Exception as exc:
            if catalog_busy(exc, anchor):
                raise RetryLater from exc
            if execute:
                publish("STOPPED", reason="CATALOG_INTEGRITY")
            raise ValueError("STOP") from exc
        if meta["version"] == last.get("version"):
            if len(calendar) == last["calendar_count"]:
                return "NOOP"
            if execute:
                publish("HELD", **meta, viewed=last.get("viewed"), champion=last["champion"],
                        reason="CALENDAR_EXTENDED")
            return "HELD"
        viewed = last.get("viewed")
        champion = last.get("champion", INITIAL)
        days = list(map(day, sessions))
        parts = split(days, viewed)
        reason = "INSUFFICIENT_HISTORY"
        if parts:
            reason = "TRAINING_DATA_INVALID"
            parts = prepare(parts, days, sessions, codes, bars)
        if not execute:
            return "READY" if parts else "HELD"
        if not parts:
            publish("HELD", reason=reason, **meta, viewed=viewed, champion=champion)
            return "HELD"
        outer = parts[-1]
        meta.update(start=sessions[outer[0]], viewed=sessions[outer[-1]],
                    label_end=sessions[outer[-1]+1])
        publish("RESERVED", **meta, champion=champion)
        result = evaluate(parts, days, sessions, codes, bars, champion)
        publish("COMPLETED", **meta, **result)
        return "COMPLETED"
    finally:
        os.close(fd)


def main(args):
    if len(args) != 2 or args[0] not in ("plan", "run", "anchor-calendar"):
        print("USAGE")
        return 2
    try:
        print(run(Path(args[1]), args[0] == "run", args[0] == "anchor-calendar"))
        return 0
    except RetryLater:
        print("BUSY")
        return 3
    except Exception:
        print("STOP")
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
