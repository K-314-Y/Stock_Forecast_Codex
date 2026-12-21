"""Only temporary fake accounts. Never invoke the real system or discover a home."""
from contextlib import ExitStack, chdir, closing
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import socket
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np
import optuna

from engine import v10_private_five_model_study as study
from research.small_mvp.tests.test_jquants_incremental_dataset import _create_snapshot, _make_bar

light, loop, cli = study.light, study.loop, study.cli
NOW = datetime(2021, 2, 10, 6, tzinfo=loop.JST)
CODE = "12340"


def write(path, data):
    path.write_bytes(data)
    path.chmod(0o600)


def identity(path):
    st = path.stat()
    return [str(path), st.st_dev, st.st_ino]


def frozen(*roots):
    return {p: (p.stat().st_mode, p.stat().st_ino, p.stat().st_ctime_ns,
                {x: os.getxattr(p, x) for x in os.listxattr(p)},
                p.read_bytes() if p.is_file() else None)
            for root in roots for p in (root, *root.rglob("*"))}


class Private(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext(ExitStack())
        self.owner = Path(stack.enter_context(tempfile.TemporaryDirectory(dir="/tmp")))
        stack.enter_context(chdir(self.owner))
        stack.enter_context(patch.object(socket.socket, "connect", side_effect=AssertionError))
        stack.enter_context(patch.object(study.pwd, "getpwuid",
                                         return_value=SimpleNamespace(pw_dir=str(self.owner))))
        self.clock = stack.enter_context(patch.object(cli, "clock", return_value=NOW))
        self.system = stack.enter_context(patch.object(cli, "system", return_value=light.STOPPED))
        self.assertNotIn("JQUANTS_API_KEY", os.environ)
        level = optuna.logging.get_verbosity()
        stack.callback(optuna.logging.set_verbosity, level)
        optuna.logging.set_verbosity(optuna.logging.ERROR)
        self.home = self.owner/"account"/"light"
        self.free = self.owner/"old"
        self.dest = self.owner/".v10-five-study"
        self.auth = self.owner/".v10-five-acceptance"
        self.receipt = self.owner/"ledger"/"first.json"
        for path in (self.home.parent, self.home, self.home/"dataset", self.home/"journal",
                     self.free, self.dest, self.auth, self.receipt.parent):
            path.mkdir(mode=0o700)
        self.db = self.dest/study.DB
        write(self.db, b"")

    def fixture(self, offset=0):
        first = NOW.date() - timedelta(days=180)
        days = [first + timedelta(days=i) for i in range(180)]
        dates = [str(d) for d in days if d.weekday() < 5]
        self.dates = dates
        with ExitStack() as stack:
            fd = light._open(stack, self.free)
            _, append, _ = loop.journal(fd, clock=cli.clock)
            for status in ("RESERVED", "COMPLETED"):
                append(status, config_sha="a"*64, calendar_sha="b"*64, calendar_count=120,
                       count=71, version=1, history="c"*64, sha="d"*64,
                       champion=loop.INITIAL, start=dates[50], viewed=dates[69], label_end=dates[70])
        calendar = dict(source=light.bridge.auto.CALENDAR_SOURCE, retrieved_at=NOW.isoformat(),
                        days=[dict(Date=str(d), HolDiv=str(int(d.weekday() < 5))) for d in days],
                        **{"from": str(first), "to": str(days[-1])})
        cfg = dict(profile=light.PROFILE, codes=[CODE], approved=True, free_journal=str(self.free),
                   calendar=calendar, contract=dict(confirmed=True, confirmed_on="2021-01-01",
                   expires_on="2021-03-01", private_use=True, direct=True, exclusive=True))
        write(self.home/"config.json", loop.encode(cfg))
        root = self.home/"dataset"
        self.rows = [_make_bar(CODE, s, c=99+(i+(offset if i >= 80 else 0)) % 3, vo=1000+i)
                     for i, s in enumerate(dates)]
        _create_snapshot(root, "jquants_history_001", rows_by_code={CODE: self.rows[:101]},
                         expected_sessions=dates[:101])
        loop.catalog.update(root, codes=[CODE], expected_sessions=dates[:101])
        seal = None
        for action in ("plan", "init", "learn"):
            result = light.run(self.home, action, seal=seal, clock=cli.clock, system=cli.system)
            seal = result["seal"]
        self.assertEqual(result["status"], "COMPLETED")
        write(self.receipt, cli.receipt(result))
        self.accept()

    def accept(self):
        token = light._hash([loop.digest(self.receipt.read_bytes()), identity(self.receipt.parent),
                             self.receipt.name, identity(self.dest), identity(self.db)[1:]])
        write(self.auth/study.ACCEPT, token.encode())

    def checkpoint(self):
        with ExitStack() as stack:
            fd = light._open(stack, self.dest, study.fcntl.LOCK_SH)
            return study._checkpoint(fd)

    def go(self, limit=500, expected=None):
        # Most fixtures exercise the inner invariants independently by supplying
        # the current digest. The rollback tests use an independently kept value.
        with ExitStack() as stack:
            return study._session(stack, self.home, str(self.receipt), limit,
                                  self.checkpoint() if expected is None else expected)

    def state(self):
        with closing(sqlite3.connect(self.db)) as db:
            return json.loads(db.execute("SELECT payload FROM checkpoint").fetchone()[0])

    def test_resume(self):
        self.fixture()
        self.assertEqual(self.go(1)["attempted"], 1)
        self.assertEqual(self.go(1)["attempted"], 2)

    def test_full(self):
        self.fixture()
        roots = (self.home.parent, self.free, self.receipt.parent, self.auth)
        before = frozen(*roots)
        source = light._source()
        calls = []
        original = loop.dataset

        def observe(indices, *args, **kw):
            calls.append((indices[0], indices[-1]))
            if indices[0] == 80:
                self.assertTrue((self.dest/study.RESERVED).is_file())
                self.assertIn("reserved", self.state())
            return original(indices, *args, **kw)

        score = study._score
        fits = []

        def track(name, seed, params, fit, validation):
            fits.append((name, len(fit[1]), len(validation[1])))
            return score(name, seed, params, fit, validation)

        with patch.object(loop, "dataset", observe), patch.object(study, "_score", track):
            self.assertEqual(self.go(11)["status"], "PARTIAL")
            result = self.go()
            self.assertEqual(result["status"], "COMPLETE")
            self.assertEqual(result["attempted"], 500)
            self.assertEqual(set(result["metrics"]), set(study.five.MODELS))
            self.assertEqual(fits, [(n, 38, 20) for n in study.five.MODELS for _ in range(100)]
                             + [(n, 59, 20) for n in study.five.MODELS])
            self.assertEqual(self.go(), result)
            self.assertEqual(len(fits), 505)
        self.assertEqual(calls, [(20, 57), (20, 78), (59, 78)]*2 + [(80, 99)])
        self.assertEqual(before, frozen(*roots))
        self.assertEqual(source, light._source())
        self.assertFalse(Path("catboost_info").exists())
        self.assertEqual(set(os.listdir(self.dest)), {study.DB, study.STARTED, study.RESERVED})
        for path in self.dest.iterdir():
            raw = path.read_bytes()
            for value in (b'"12340"', b'"daily_loss"', b'"Vo"', b'"codes"', b'"bars"',
                          b'"labels"', b'"features"', b'"2020-09-10"'):
                self.assertNotIn(value, raw)

    def test_blocks(self):
        self.fixture()
        with patch.object(loop, "snapshot", side_effect=AssertionError):
            with patch.object(os, "environ", {"JQUANTS_API_KEY": ""}), self.assertRaises(ValueError):
                self.go()
            self.system.return_value = ("enabled", "inactive", "inactive")
            with self.assertRaises(ValueError):
                self.go()
            self.system.return_value = light.STOPPED
            self.clock.return_value = NOW.replace(month=3, day=1)
            with self.assertRaises(PermissionError):
                self.go()
            self.clock.return_value = NOW
            with patch.object(os, "geteuid", return_value=os.getuid()+1), self.assertRaises(ValueError):
                self.go()
            for path in (self.home/"config.json", self.receipt, self.auth/study.ACCEPT, self.db):
                path.chmod(0o644)
                with self.assertRaises(ValueError):
                    self.go()
                path.chmod(0o600)
            self.dest.chmod(0o755)
            with self.assertRaises(ValueError):
                self.go()
            self.dest.chmod(0o700)
            write(self.auth/study.ACCEPT, b"f"*64)
            with self.assertRaises(ValueError):
                self.go()
            # Even a freshly approved CLI-valid NOOP receipt is not the first learn.
            rec = json.loads(self.receipt.read_bytes())
            write(self.receipt, cli.receipt(dict(rec, status="NOOP")))
            self.accept()
            with self.assertRaises(ValueError):
                self.go()
            write(self.receipt, cli.receipt(rec))
            self.accept()
            with patch.object(light, "_source", return_value="a"*64), self.assertRaises(ValueError):
                self.go()
            with ExitStack() as stack:
                light._open(stack, self.home, study.fcntl.LOCK_EX)
                with self.assertRaises(BlockingIOError):
                    self.go()
        self.assertEqual(self.db.stat().st_size, 0)

    def test_new_version_and_other_window(self):
        self.fixture()
        root = self.home/"dataset"
        _create_snapshot(root, "jquants_history_002", rows_by_code={CODE: self.rows[101:122]},
                         expected_sessions=self.dates[101:122])
        loop.catalog.update(root, codes=[CODE], expected_sessions=self.dates[:122])
        with self.assertRaises(ValueError):
            self.go()
        result = light.run(self.home, "learn", clock=cli.clock, system=cli.system,
                           seal=json.loads(self.receipt.read_bytes())["seal"])
        self.assertEqual(result["status"], "COMPLETED")
        write(self.receipt, cli.receipt(result))
        self.accept()
        with self.assertRaises(ValueError):
            self.go()
        self.assertEqual(self.db.stat().st_size, 0)

    def test_corruption(self):
        self.fixture()
        self.go(1)
        with patch.object(study.five, "_dependencies", return_value={}), self.assertRaises(ValueError):
            self.go(0)
        state = self.state()
        original = state["records"][0]
        for change in (dict(number=5), dict(checksum="a"*64), dict(loss=99.0)):
            state["records"][0] = dict(original, **change)
            with closing(sqlite3.connect(self.db)) as db:
                study._save(db, state)
            with self.assertRaises(ValueError):
                self.go(0)
        write(self.db, b"")
        with self.assertRaises(ValueError):
            self.go(0)
        write(self.db, b"corrupt")
        with self.assertRaises(sqlite3.DatabaseError):
            self.go(0)

    def test_interrupt_and_date(self):
        self.fixture()
        with patch.object(study, "_score", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.go(1)
        self.assertIsNone(self.state()["records"][0]["loss"])

        def midnight(*args):
            self.clock.return_value = NOW + timedelta(days=1)
            return dict(log_loss=1.)

        with patch.object(study, "_score", midnight), self.assertRaises(ValueError):
            self.go(1)
        self.assertEqual(self.go(1)["attempted"], 3)
        self.assertFalse((self.dest/study.RESERVED).exists())

    def test_spent(self):
        self.fixture()
        with patch.object(study, "BUDGET", 1):
            with patch.object(study, "_score", side_effect=[dict(log_loss=1.)]*5+[KeyboardInterrupt]):
                with self.assertRaises(KeyboardInterrupt):
                    self.go()
            with patch.object(loop, "dataset", side_effect=AssertionError):
                self.assertEqual(self.go()["status"], "FAILED")
                (self.dest/study.RESERVED).unlink()
                with self.assertRaises(ValueError):
                    self.go()
        self.dest.rename(self.owner/"moved")
        self.dest.mkdir(mode=0o700)
        write(self.db, b"")
        with self.assertRaises(ValueError):
            self.go(0)

    def test_failures(self):
        self.fixture()
        errors = [ValueError("RAW_SECRET")] * 99 + [dict(log_loss=1.)]
        with patch.object(study, "_score", side_effect=errors):
            self.assertEqual(self.go(100)["attempted"], 100)
        trials = study._restore(self.state()["records"])["logistic"].trials
        self.assertFalse(study.five._qualified(trials, 100))
        self.assertNotIn(b"RAW_SECRET", self.db.read_bytes())
        self.assertFalse((self.dest/study.RESERVED).exists())

    def test_outer_substitution(self):
        evidence, actual = [], []
        for delta in (0, 1):
            with ExitStack() as stack:
                case = Private("test_resume")
                stack.callback(case.doCleanups)
                case.setUp()
                case.fixture(delta)
                stack.enter_context(patch.object(study, "BUDGET", 2))
                raw = loop.dataset

                def observe(indices, *args, **kwargs):
                    data = raw(indices, *args, **kwargs)
                    if indices[0] == 80:
                        actual.append(data[1].tolist())
                    return data

                stack.enter_context(patch.object(loop, "dataset", observe))
                self.assertEqual(case.go()["status"], "COMPLETE")
                evidence.append(case.state()["records"])
        self.assertEqual(*evidence)
        self.assertNotEqual(*actual)

    def test_alignment(self):
        fit = np.ones((60, 5)), np.arange(60) % 3
        with patch.object(study.five, "_model") as factory:
            model = factory.return_value
            model.classes_ = np.array([2, 0, 1])
            model.predict_proba.return_value = np.eye(3)[(fit[1]+1) % 3]
            result = study._score("logistic", 7, dict(window=None), fit, fit)
            self.assertEqual(result["balanced_accuracy"], 1.)
            model.classes_ = np.array([2, 0, 0])
            with self.assertRaises(ValueError):
                study._score("logistic", 7, dict(window=None), fit, fit)

    def test_history_during_trial(self):
        self.fixture()

        def change(*args):
            path = self.free/"00000001.json"
            write(path, path.read_bytes()+b" ")
            return dict(log_loss=1.)

        with patch.object(study, "_score", change), self.assertRaises(ValueError):
            self.go(1)
        self.assertIsNone(self.state()["records"][0]["loss"])
        self.assertFalse((self.dest/study.RESERVED).exists())

    def test_alias_and_git(self):
        self.fixture()
        (self.dest/".git").mkdir()
        (self.dest/".git"/"HEAD").touch()
        with self.assertRaises(ValueError):
            self.go(0)
        self.dest.rename(self.owner/"backup")
        self.dest.symlink_to(self.free)
        with self.assertRaises(ValueError):
            self.go(0)

    def test_missing_outer_class(self):
        self.fixture()
        original = loop.dataset

        def missing(indices, *args, **kw):
            x, y = original(indices, *args, **kw)
            if indices[0] == 80:
                y[:] = 1
            return x, y

        with patch.object(study, "BUDGET", 1), patch.object(loop, "dataset", missing), \
                patch.object(study, "_score", return_value=dict(log_loss=1.)) as score:
            with self.assertRaises(ValueError):
                self.go()
            self.assertEqual(score.call_count, 5)
            self.assertEqual(self.go()["status"], "FAILED")

    def test_cli_redaction(self):
        self.fixture()
        with patch.object(cli, "system", side_effect=ValueError("SENSITIVE")), \
                patch("builtins.print") as output:
            self.assertEqual(study.main([str(self.home), str(self.receipt), "1", self.checkpoint()]), 2)
            output.assert_called_once_with("BLOCKED")
        with patch("builtins.print") as output:
            self.assertEqual(study.main([str(self.home), str(self.receipt), "0", self.checkpoint()]), 0)
            self.assertEqual(json.loads(output.call_args.args[0])["status"], "PARTIAL")
        self.assertTrue(self.system.called)

    def test_insufficient_success(self):
        self.fixture()
        with patch.object(study, "BUDGET", 11), patch.object(study, "_score",
                side_effect=[ValueError("hidden")] + [dict(log_loss=1.)]*54):
            self.assertEqual(self.go()["status"], "FAILED")
            self.assertFalse((self.dest/study.RESERVED).exists())

    def test_legacy_free_and_readonly_files(self):
        base = self.owner/"legacy"
        base.mkdir(mode=0o700)
        self.free.rename(base/"old")
        self.free = base/"old"
        with patch.object(light.bridge.collector, "BASE", base):
            self.fixture()
            (self.auth/study.ACCEPT).chmod(0o400)
            leaf = next(p for p in (self.home/"dataset").rglob("*") if p.is_file())
            leaf.chmod(0o400)
            self.assertEqual(self.go(0)["status"], "PARTIAL")

    def test_untrusted_parent_and_collector_alias(self):
        self.fixture()
        self.owner.chmod(0o777)
        try:
            with self.assertRaises(ValueError):
                self.go(0)
        finally:
            self.owner.chmod(0o700)
        alias = self.owner/"collector-alias"
        alias.symlink_to(self.free)
        with patch.object(light.bridge.collector, "BASE", alias), self.assertRaises(ValueError):
            self.go(0)

    def test_external_checkpoint_rejects_rollback(self):
        self.fixture()
        initial = self.checkpoint()
        with patch.object(study, "_score", return_value=dict(log_loss=1.)):
            result = self.go(1, expected=initial)
        kept = result["checkpoint_sha"]
        self.assertNotEqual(initial, kept)
        # Same inode but lost contents and markers: an independent retained
        # checkpoint must stop before any dataset access or model fit.
        write(self.db, b"")
        (self.dest/study.STARTED).unlink()
        with patch.object(loop, "snapshot", side_effect=AssertionError), self.assertRaises(ValueError):
            self.go(1, expected=kept)

    def test_invalid_probability_continues(self):
        self.fixture()
        with patch.object(study, "_score", side_effect=[
                loop.InvalidProbability("hidden"), dict(log_loss=1.)]):
            self.assertEqual(self.go(2)["attempted"], 2)
        records = self.state()["records"]
        self.assertIsNone(records[0]["loss"])
        self.assertEqual(records[1]["loss"], 1.)

    def test_fresh_missing_inner_does_not_spend_study(self):
        self.fixture()
        original = loop.dataset
        def missing(indices, *args, **kw):
            x, y = original(indices, *args, **kw)
            if indices[0] == 59:
                y[:] = 1
            return x, y
        before = self.checkpoint()
        with patch.object(loop, "dataset", missing), self.assertRaises(ValueError):
            self.go(1, expected=before)
        self.assertEqual(self.checkpoint(), before)
        self.assertEqual(set(os.listdir(self.dest)), {study.DB})
