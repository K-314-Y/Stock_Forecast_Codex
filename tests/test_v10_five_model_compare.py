"""Synthetic orchestration tests. Doubles do not certify optional libraries."""

from dataclasses import replace
import json
import sqlite3
from contextlib import closing
from importlib.util import find_spec
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import optuna

from engine import v10_five_model_compare as five

try:
    from tests.test_v10_optuna_search import _make_fixture, _make_study_dir
except ModuleNotFoundError:
    from test_v10_optuna_search import _make_fixture, _make_study_dir


def uniform(name, seed, params, columns, pool, val):
    return np.full((len(val), 3), 1 / 3)


class TestCompare(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path, _, self.dates = _make_fixture(self.root / "data", 100)
        self.dates = [five.research._parse_date(day) for day in self.dates]
        self.cfg = five.CompareConfig(_make_study_dir(self.root), synthetic_only=True,
                                      trials_per_model=2, inner_test_days=5)
        self.data = five._load(self.path, self.cfg)

    def compare(self, **changes):
        with patch.object(five, "_dependencies", return_value={"test": "double"}):
            return five.run_compare(self.path, replace(self.cfg, **changes))

    def test_budget_and_gate(self):
        default = five.CompareConfig(self.cfg.study_dir, synthetic_only=True)
        default.validate()
        with self.assertRaisesRegex(ValueError, "synthetic_only"):
            five.run_compare(self.path, five.CompareConfig(self.cfg.study_dir))
        self.assertEqual(default.trials_per_model * len(set(five.MODELS)), 500)
        for changes in (dict(trials_per_model=101), dict(trials_per_model=0),
                        dict(trials_per_model=True), dict(synthetic_only=False),
                        dict(synthetic_only=1)):
            with self.assertRaises(ValueError):
                self.compare(**changes)
        raw = json.loads(self.path.read_bytes())
        self.path.write_text(json.dumps(dict(raw, synthetic=False)))
        with self.assertRaisesRegex(five.shared.ContractViolationError, "non-synthetic"):
            self.compare()
        self.path.write_text(json.dumps(dict(raw, official=True)))
        with self.assertRaisesRegex(ValueError, "non-synthetic"):
            self.compare()
        self.path.write_text(json.dumps(dict(raw, csv_path="../escape.csv")))
        with self.assertRaisesRegex(ValueError, "sibling"):
            self.compare()
        self.assertFalse(list(self.cfg.study_dir.iterdir()))

    def test_order_purge_and_cutoff_equality(self):
        data = replace(self.data, rows=tuple(reversed(self.data.rows)))
        train, test, splits, windows, _, _ = five._split(data, self.cfg)
        self.assertEqual(sorted({r.prediction_date for r in test}), self.dates[-20:])
        self.assertIn(None, windows)
        for fit, val in [(train, test)] + [(s[1], s[2]) for s in splits]:
            start = min(r.prediction_date for r in val)
            cutoff = min(r.prediction_cutoff_utc for r in val)
            self.assertTrue(all(r.target_date < start and r.label_available_utc < cutoff
                                for r in fit))
            late = replace(fit[0], label_available_utc=cutoff)
            self.assertFalse(five.research._purge_train_rows([late], val)[0])
        self.assertTrue(all(r in train for s in splits for r in s[2]))

    def test_pause_resume_and_final_cache(self):
        with patch.object(five, "_predict", side_effect=uniform) as predict:
            partial = self.compare(max_new_trials=9)
            self.assertEqual(partial["status"], "PARTIAL")
            self.assertNotIn("metrics", partial)
            self.assertEqual(len(predict.call_args_list), 18)
            self.assertTrue(all(max(r.prediction_date for r in c.args[-1]) < self.dates[-20]
                                for c in predict.call_args_list))
            done = self.compare()
            self.assertEqual(len(predict.call_args_list), 25)
            self.assertEqual(done, self.compare())
            self.assertEqual(len(predict.call_args_list), 25)
            fresh = self.compare(study_dir=_make_study_dir(self.root, "other"))
            self.assertEqual(done, fresh)
        self.assertEqual(done["status"], "COMPLETE")
        self.assertTrue(done["synthetic"])
        self.assertFalse(done["official"] or done["adoption_allowed"])
        self.assertEqual(set(done["metrics"]), {*five.MODELS, "class_frequency"})
        for metrics in done["metrics"].values():
            self.assertIn("log_loss", metrics)
            self.assertIn("balanced_accuracy", metrics)
        self.assertLessEqual({p.name for p in self.cfg.study_dir.iterdir()},
                             five.search.ALLOWED_STUDY_ENTRIES)
        json.dumps(done, allow_nan=False)

    def test_500_resume_and_failure_budget(self):
        def first_failure(*args):
            if predict.call_count == 1:
                raise ValueError("invalid probabilities")
            return uniform(*args)

        with patch.object(five, "_predict", side_effect=first_failure) as predict:
            partial = self.compare(trials_per_model=100, max_new_trials=251)
            self.assertEqual(partial["status"], "PARTIAL")
            self.assertEqual([m["attempted"] for m in partial["models"].values()],
                             [100, 100, 51, 0, 0])
            done = self.compare(trials_per_model=100)
            self.assertEqual(done["status"], "COMPLETE")
            self.assertEqual(done["models"]["logistic"]["counts"], {"FAIL": 1, "COMPLETE": 99})
            for model in done["models"].values():
                self.assertEqual([t["number"] for t in model["trials"]], list(range(100)))
            predict.reset_mock()
            self.assertEqual(done, self.compare(trials_per_model=100))
            predict.assert_not_called()

    def test_minimum_success(self):
        for budget, minimum in [(5, 4), (10, 8), (11, 11), (12, 11), (16, 13), (100, 80)]:
            for count in (minimum - 1, minimum):
                trials = [optuna.trial.create_trial(value=1.)] * count
                trials += [optuna.trial.create_trial(state=five.TrialState.FAIL)] * (budget - count)
                self.assertEqual(five._qualified(trials, budget), count == minimum)

    def test_99_failures_block_final(self):
        def predict(name, *args):
            if name == "logistic" and mock.call_count <= 99:
                raise ValueError("bad fit")
            return uniform(name, *args)

        with patch.object(five, "_predict", side_effect=predict) as mock, patch.object(
                five, "_final") as final:
            report = self.compare(trials_per_model=100)
            final.assert_not_called()
        self.assertEqual(report["status"], "FAILED")
        self.assertNotIn("metrics", report)
        model = report["models"]["logistic"]
        self.assertEqual(model["counts"], {"FAIL": 99, "COMPLETE": 1})
        self.assertIn("bad fit", model["trials"][98]["error"])

    def test_failed_and_abandoned_attempts(self):
        with patch.object(five, "_predict", side_effect=RuntimeError("fit failed")):
            self.assertEqual(self.compare(max_new_trials=1)["status"], "PARTIAL")
        with five.search._locked_study_dir(self.cfg.study_dir) as (_, db):
            storage = optuna.storages.RDBStorage(url=f"sqlite:///{db}")
            try:
                plans = five._plans(self.cfg, self.data, {"test": "double"})
                studies = five._open_studies(storage, plans, 2)
                studies["logistic"].ask()
            finally:
                five.search._close_storage(storage)
        with patch.object(five, "_predict", side_effect=uniform), patch.object(five, "_final") as final:
            report = self.compare()
            final.assert_not_called()
        self.assertEqual(report["status"], "FAILED")
        logistic = report["models"]["logistic"]
        self.assertEqual(logistic["counts"], {"FAIL": 2})
        self.assertIn("fit failed", logistic["trials"][0]["error"])
        self.assertEqual(logistic["trials"][1]["error"], "interrupted")

    def test_failed_model_does_not_stop_others(self):
        def predict(name, *args):
            if name == "logistic":
                raise RuntimeError("fit failed")
            return uniform(name, *args)

        with patch.object(five, "_predict", side_effect=predict), patch.object(five, "_final") as final:
            report = self.compare()
            final.assert_not_called()
        self.assertEqual(report["status"], "FAILED")
        for name, model in report["models"].items():
            self.assertEqual(model["counts"], {"FAIL" if name == "logistic" else "COMPLETE": 2})

    def test_fatal_errors_leave_running(self):
        for i, error in enumerate((KeyboardInterrupt, SystemExit, MemoryError, PermissionError,
                                   sqlite3.OperationalError, optuna.exceptions.StorageInternalError,
                                   five.search.StudyLockError)):
            directory = _make_study_dir(self.root, f"fatal{i}")
            with self.subTest(error=error), patch.object(five, "_predict", side_effect=error):
                with self.assertRaises(error):
                    self.compare(study_dir=directory)
                with closing(sqlite3.connect(directory / five.search.DB_FILENAME)) as db:
                    self.assertEqual(db.execute("SELECT state FROM trials").fetchall(), [("RUNNING",)])
                report = self.compare(study_dir=directory, max_new_trials=0)
                self.assertEqual(report["models"]["logistic"]["counts"], {"FAIL": 1})

    def test_suggestion_and_storage_errors_propagate(self):
        with patch.object(five, "_suggest", side_effect=ValueError("distribution")):
            with self.assertRaisesRegex(ValueError, "distribution"):
                self.compare()
        self.compare(max_new_trials=0)
        with patch.object(five, "_predict", side_effect=ValueError("candidate")), \
                patch.object(optuna.Study, "tell", side_effect=RuntimeError("storage")):
            with self.assertRaisesRegex(RuntimeError, "storage"):
                self.compare()

    def test_tpe_resume_matches_fresh(self):
        def varying(name, seed, params, columns, pool, val):
            x = params.get("C", params.get("learning_rate", params.get("max_features")))
            return np.tile([x, 1., 2.], (len(val), 1)) / (x + 3)

        sampler = optuna.samplers.TPESampler
        calls = []

        class TracedTPE(sampler):
            def _sample(self, study, trial, search_space, *args, **kwargs):
                calls.append((study.study_name, trial.number, tuple(search_space)))
                return super()._sample(study, trial, search_space, *args, **kwargs)

        with patch.object(five, "_predict", side_effect=varying), patch.object(
                optuna.samplers, "TPESampler", TracedTPE):
            self.compare(trials_per_model=15, max_new_trials=42)
            done = self.compare(trials_per_model=15)
            resumed = calls.copy()
            calls.clear()
            fresh = self.compare(trials_per_model=15, study_dir=_make_study_dir(self.root, "fresh"))
        self.assertEqual(done, fresh)
        self.assertEqual(resumed, calls)
        for name, model in done["models"].items():
            self.assertGreater(len({t["loss"] for t in model["trials"]}), 1)
            self.assertEqual({n for study, n, _ in calls if study.startswith(f"five_synthetic_{name}_")},
                             set(range(10, 15)))
        self.assertEqual({n for _, n, keys in calls if "num_leaves" in keys}, set(range(10, 15)))
        for trial in done["models"]["lightgbm"]["trials"]:
            params = trial["params"]
            self.assertLessEqual(params["num_leaves"], min(128, 2 ** params["max_depth"]))

    def test_invalid_final_never_reopens_holdout(self):
        with patch.object(five, "_predict", side_effect=uniform):
            self.compare()
        with patch.object(five, "_final") as final:
            for value in ("null", "[]", "{}"):
                with closing(sqlite3.connect(self.cfg.study_dir / five.search.DB_FILENAME)) as db:
                    db.execute("UPDATE study_user_attributes SET value_json=? WHERE key='final'", (value,))
                    db.commit()
                with self.assertRaisesRegex(ValueError, "final checksum"):
                    self.compare()
            final.assert_not_called()

    def test_invalid_history(self):
        for i, sql in enumerate(("UPDATE trials SET state='FAIL' WHERE number=0",
                                 "UPDATE trials SET state='RUNNING' WHERE number=0",
                                 "DELETE FROM trials WHERE number=1")):
            directory = _make_study_dir(self.root, f"broken{i}")
            with self.subTest(sql=sql), patch.object(five, "_predict", side_effect=uniform):
                self.compare(study_dir=directory, max_new_trials=2)
                with closing(sqlite3.connect(directory / five.search.DB_FILENAME)) as db:
                    db.execute(sql)
                    db.commit()
                with self.assertRaisesRegex(ValueError, "trial"):
                    self.compare(study_dir=directory)

    def test_invalid_inputs(self):
        csv = self.path.parent / json.loads(self.path.read_bytes())["csv_path"]
        for path in (csv, self.path):
            alias = self.root / path.name
            alias.hardlink_to(path)
            with self.assertRaisesRegex(ValueError, "unsafe"):
                self.compare()
            alias.unlink()
        for raw in ([], {}, {"csv_path": 1}):
            self.path.write_text(json.dumps(raw))
            with self.assertRaises(ValueError):
                self.compare()
        self.assertFalse(list(self.cfg.study_dir.iterdir()))

    def test_missing_eval_classes(self):
        _, test, splits, *_ = five._split(self.data, self.cfg)
        for rows in (splits[0][2], test):
            metrics = five._metrics(rows[:1], np.full((1, 3), 1 / 3))
            self.assertAlmostEqual(metrics["log_loss"], np.log(3))
            json.dumps(metrics, allow_nan=False)

    def test_identity_lock_and_paths(self):
        with self.assertRaises(ValueError):
            self.compare(study_dir=Path("relative"))
        alias = self.root / "alias"
        alias.symlink_to(self.cfg.study_dir)
        with self.assertRaises(ValueError):
            self.compare(study_dir=alias)
        self.compare(max_new_trials=0)
        with five.search._locked_study_dir(self.cfg.study_dir):
            with self.assertRaises(five.search.StudyLockError):
                self.compare()
        with self.assertRaisesRegex(ValueError, "identity"):
            self.compare(master_seed=43)
        with patch.object(five, "_dependencies", return_value={"test": "changed"}):
            with self.assertRaisesRegex(ValueError, "identity"):
                five.run_compare(self.path, self.cfg)
        self.path.write_bytes(self.path.read_bytes() + b" ")
        with self.assertRaisesRegex(ValueError, "identity"):
            self.compare()

    def test_missing_dependencies_before_storage(self):
        original = five.importlib.import_module

        def missing(name, *args):
            if name in ("catboost", "xgboost"):
                raise ModuleNotFoundError(name)
            return original(name, *args)

        with patch.object(five.importlib, "import_module", side_effect=missing):
            with self.assertRaisesRegex(ImportError, "catboost.*xgboost"):
                five.run_compare(self.path, self.cfg)
        self.assertFalse(list(self.cfg.study_dir.iterdir()))

    def test_class_gate_and_alignment(self):
        train, test, *_ = five._split(self.data, self.cfg)
        with patch.object(five, "_model") as factory:
            with self.assertRaisesRegex(ValueError, "missing_classes"):
                five._predict("logistic", 0, dict(window=None), self.data.feature_columns,
                              train[:1], test)
            factory.assert_not_called()
            model = factory.return_value
            model.classes_ = [2, 0, 1]
            model.predict_proba.return_value = [[0.6, 0.1, 0.3]]
            probs = five._predict("catboost", 0, dict(window=None), self.data.feature_columns,
                                  train, test[:1])
            np.testing.assert_allclose(probs, [[0.1, 0.3, 0.6]])
            self.assertEqual(model.predict_proba.call_args.kwargs["thread_count"], 1)

    def test_real_sklearn_and_lightgbm(self):
        train, test, *rest = five._split(self.data, self.cfg)
        for name in five.MODELS[:3]:
            with self.subTest(name=name):
                study = optuna.create_study(sampler=optuna.samplers.TPESampler(seed=1))
                trial = study.ask()
                five._suggest(trial, name, rest[1])
                probs = five._predict(name, 1, trial.params, self.data.feature_columns, train, test)
                self.assertEqual(probs.shape, (len(test), 3))

    def test_trial_tampering(self):
        with patch.object(five, "_predict", side_effect=uniform):
            self.compare(max_new_trials=1)
        with closing(sqlite3.connect(self.cfg.study_dir / five.search.DB_FILENAME)) as db:
            db.execute("UPDATE trial_values SET value = 999")
            db.commit()
        with self.assertRaisesRegex(ValueError, "trial checksum"):
            self.compare()

    def test_real_five_model_integration(self):
        missing = [name for name in five.MODELS[2:] if find_spec(name) is None]
        if missing:
            self.skipTest("UNVERIFIED real integration, missing " + ", ".join(missing))
        cfg = replace(self.cfg, trials_per_model=1)
        report = five.run_compare(self.path, cfg)
        self.assertEqual(report["status"], "COMPLETE")
        self.assertEqual(len(report["metrics"]), 6)
        self.assertEqual(report, five.run_compare(self.path, cfg))

    def test_gbdt_candidate_errors_and_terminal_failure(self):
        from lightgbm.basic import LightGBMError
        from catboost import CatBoostError
        from xgboost.core import XGBoostError

        for name, error in zip(five.MODELS[2:], (LightGBMError, CatBoostError, XGBoostError)):
            directory = _make_study_dir(self.root, name)
            self.assertTrue(five._candidate_error(name, error("fit")))
            self.assertFalse(five._candidate_error(name, sqlite3.OperationalError()))
            self.assertFalse(five._candidate_error(name, MemoryError()))

            def predict(model, *args):
                if name == model and args[-1][0].prediction_date == self.dates[-20]:
                    raise error("holdout failure")
                return uniform(model, *args)

            with self.subTest(name=name), patch.object(five, "_predict", side_effect=predict):
                report = self.compare(study_dir=directory)
                self.assertEqual(report["status"], "FAILED")
                self.assertNotIn("metrics", report)
                self.assertIn(name, report["error"])
                self.assertIn("holdout failure", report["error"])
                with patch.object(five, "_final") as final:
                    self.assertEqual(report, self.compare(study_dir=directory))
                    final.assert_not_called()

    def test_final_interrupt_and_database_error(self):
        for i, error in enumerate((KeyboardInterrupt, MemoryError, sqlite3.OperationalError)):
            directory = _make_study_dir(self.root, f"interrupt{i}")

            def predict(*args):
                if args[-1][0].prediction_date == self.dates[-20]:
                    raise error()
                return uniform(*args)

            with patch.object(five, "_predict", side_effect=predict):
                with self.assertRaises(error):
                    self.compare(study_dir=directory)
            with patch.object(five, "_final") as final:
                report = self.compare(study_dir=directory)
                self.assertEqual(report["status"], "FAILED")
                self.assertIn("interrupted", report["error"])
                final.assert_not_called()

    def test_inconsistent_final_markers(self):
        for i, sql in enumerate((
            "DELETE FROM study_user_attributes WHERE key='final_reserved'",
            "UPDATE study_user_attributes SET value_json='null' WHERE key='final_reserved'",
            "INSERT INTO study_user_attributes(study_id,key,value_json) "
            "SELECT study_id,'final_failed','{}' FROM study_user_attributes WHERE key='final'",
            "UPDATE study_user_attributes SET key='final_failed' WHERE key='final'",
        )):
            directory = _make_study_dir(self.root, f"markers{i}")
            with patch.object(five, "_predict", side_effect=uniform):
                self.compare(study_dir=directory)
            with closing(sqlite3.connect(directory / five.search.DB_FILENAME)) as db:
                db.execute(sql)
                db.commit()
            with patch.object(five, "_final") as final:
                with self.assertRaisesRegex(ValueError, "invalid final"):
                    self.compare(study_dir=directory)
                final.assert_not_called()

    def test_final_storage_failure(self):
        write = optuna.Study.set_user_attr
        for key in ("final_reserved", "final"):
            directory = _make_study_dir(self.root, key)

            def fail_write(study, attr, value):
                if attr == key:
                    raise sqlite3.OperationalError("write failed")
                return write(study, attr, value)

            with patch.object(five, "_predict", side_effect=uniform), patch.object(
                    five, "_final", wraps=five._final) as final:
                with patch.object(optuna.Study, "set_user_attr", fail_write):
                    with self.assertRaisesRegex(sqlite3.OperationalError, "write failed"):
                        self.compare(study_dir=directory)
                self.assertEqual(final.call_count, int(key == "final"))
                report = self.compare(study_dir=directory)
                self.assertEqual(report["status"], "FAILED" if key == "final" else "COMPLETE")
                self.assertEqual(final.call_count, 1)
