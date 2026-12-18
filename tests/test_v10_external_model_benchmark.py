import contextlib
from dataclasses import replace
from datetime import date, timedelta
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import numpy as np

from engine import v10_external_model_benchmark as b
from test_v10_scheduled_retraining import _build_synthetic_rows, _write_dataset


class BenchmarkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        symbols = [f"SYN_{i:02}" for i in range(10)]
        rows, as_of = _build_synthetic_rows(start_date=date(2024, 1, 1), num_days=487,
                                            symbols=symbols, seed=42)
        cls.path = _write_dataset(Path(tmp.name), version="research-fixture-v1",
                                  rows=rows, symbols=symbols, as_of_utc=as_of)
        cls.data = b._load(cls.path, True)
        cls.rows = sorted(cls.data.rows, key=lambda r: (r.prediction_date, r.symbol))

    def test_guards(self):
        for flag in (False, 1, None):
            with self.assertRaises(ValueError):
                b._load(self.path, flag)
        with patch.object(b.research, "load_and_validate_dataset") as loader:
            with patch.object(b, "MANIFEST_SHA", "bad"), self.assertRaisesRegex(ValueError, "Manifest SHA"):
                b._load(self.path, True)
            with tempfile.TemporaryDirectory() as tmp:
                p = Path(tmp) / self.path.name
                p.write_bytes(self.path.read_bytes())
                p.with_name(b.CSV_NAME).write_bytes(b"changed")
                with self.assertRaisesRegex(ValueError, "CSV SHA"):
                    b._load(p, True)
                meta = json.loads(p.read_bytes())
                meta["synthetic"] = False
                p.write_text(json.dumps(meta))
                with patch.object(b, "MANIFEST_SHA", hashlib.sha256(p.read_bytes()).hexdigest()):
                    with self.assertRaisesRegex(ValueError, "Unapproved"):
                        b._load(p, True)
            loader.assert_not_called()
            loader.return_value = replace(self.data, csv_sha256="bad")
            with self.assertRaisesRegex(ValueError, "Loaded SHA"):
                b._load(self.path, True)
            loader.return_value = replace(self.data, csv_path=Path("/production/data.csv"))
            with self.assertRaisesRegex(ValueError, "forbidden"):
                b._load(self.path, True)

    def test_panel(self):
        rows = self.rows[:1200]
        for bad in (rows[:-1], rows[10:], rows[::-1],
                    [replace(r, label="UP") for r in rows],
                    [replace(rows[0], row_key=rows[1].row_key)] + rows[1:],
                    [replace(rows[0], symbol="SYN00")] + rows[1:],
                    [replace(rows[0], symbol="SYN_01")] + rows[1:]):
            with self.assertRaises(ValueError):
                b._check(bad, 120)
        with self.assertRaises(ValueError):
            b._check(self.rows[:-10], 487)

    def test_purge_and_window(self):
        train, test, info = b._fold(self.rows, 320)
        self.assertEqual(train, self.rows[1990:3190])
        self.assertEqual(test, self.rows[3200:3400])
        self.assertTrue(set(info["train_row_keys"]).isdisjoint(info["test_row_keys"]))
        for field, boundary in (("target_date", test[0].prediction_date),
                                ("label_available_utc", test[0].prediction_cutoff_utc)):
            rows = self.rows.copy()
            rows[3180] = replace(rows[3180], **{field: boundary})
            self.assertNotIn(rows[3180], b.research._purge_train_rows(rows, test)[0])
            with self.assertRaisesRegex(ValueError, "Incomplete"):
                b._fold(rows, 320)

    def test_dependencies_and_no_success(self):
        args = ["bench", "--mode", "cpu", "--manifest", str(self.path), "--synthetic-only"]
        for error in (ImportError("missing"), None):
            out = io.StringIO()
            with patch.object(sys, "argv", args), contextlib.redirect_stdout(out), \
                    patch.object(b, "version", side_effect=error, return_value="wrong"):
                with self.assertRaises(ImportError if error else RuntimeError):
                    b.main()
            self.assertEqual(out.getvalue(), "")

    def test_gpu_gates(self):
        torch = Mock()
        torch.cuda.is_available.return_value = False
        with patch.dict(sys.modules, torch=torch), patch.object(b, "version", return_value="10.5.0"):
            for path in (None, self.path.parent, self.path):
                with self.assertRaises(ValueError):
                    b._gpu(path, {})
            torch.cuda.is_available.assert_not_called()
            with patch.object(b, "V2_SHA", b.MANIFEST_SHA):
                with self.assertRaisesRegex(RuntimeError, "CUDA"):
                    b._gpu(self.path, {})
                torch.cuda.is_available.return_value = True
                torch.empty.return_value.device = "cpu"
                with self.assertRaisesRegex(RuntimeError, "CUDA"):
                    b._gpu(self.path, {})
        for devices in ([], ["cpu"], ["cuda:1"]):
            with self.assertRaises(RuntimeError):
                b._check_device(Mock(devices_=devices))

    def test_mock_gpu_identical_inputs_and_alignment(self):
        train, test, _ = b._fold(self.rows, 467)
        x, xt = [b.research._extract_features(rows, self.data.feature_columns)
                 for rows in (train, test)]
        labels = [r.label for r in train]
        calls = []
        classes = b.research.FIXED_CLASSES

        class Fake:
            classes_ = classes[::-1]
            devices_ = ["cuda:0"]

            def __init__(self, **kwargs):
                pass

            def fit(self, features, y):
                np.testing.assert_array_equal(features, x)
                calls.append(list(y))

            def predict_proba(self, features):
                np.testing.assert_array_equal(features, xt)
                return np.tile([.6, .3, .1], (200, 1))

        def predict(spec, features, y, evaluation, seed, lgb):
            model = Fake()
            model.fit(features, y)
            return b.research._align_and_validate_probs(model.predict_proba(evaluation), model.classes_)

        external = dict(catboost=Fake, tabpfn_v2=Fake)
        deps = {}, None, external, {"catboost": {}, "tabpfn_v2": {"model_path": str(self.path.resolve())}}
        with patch.object(b, "_dependencies", return_value=deps), patch.object(b, "_verify_weights"), \
                patch.object(b.research, "_fit_and_predict", side_effect=predict), \
                patch.object(b.research, "_baseline_probs", wraps=b.research._baseline_probs) as freq, \
                patch.object(b, "_metrics", wraps=b._metrics) as metrics:
            result = b._run(self.path, mode="gpu", synthetic_only=True, smoke=True, weights=self.path)
        self.assertEqual(calls, [labels] * 5)
        freq.assert_called_once_with(train, 200)
        self.assertEqual(len(result["pooled"]), 6)
        for call in metrics.call_args_list[:5]:
            np.testing.assert_allclose(call.args[1], np.tile([.1, .3, .6], (200, 1)))

    def _cpu_runs(self, *flags):
        cmd = [sys.executable, "-B", "-m", b.__name__, "--mode", "cpu", *flags,
               "--synthetic-only", "--manifest", str(self.path)]
        before = {p: p.read_bytes() for p in self.path.parent.iterdir()}
        runs = []
        for _ in range(2):
            proc = subprocess.run(cmd, capture_output=True, text=True, cwd=self.path.parent,
                                  env=dict(os.environ, PYTHONPATH=str(Path(b.__file__).resolve().parents[1])))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            runs.append(json.loads(proc.stdout))
        self.assertEqual(before, {p: p.read_bytes() for p in self.path.parent.iterdir()})
        return runs

    def test_real_cpu_cli_reproducible(self):
        runs = self._cpu_runs("--smoke")
        self.assertEqual(runs[0]["pooled"], runs[1]["pooled"])
        self.assertEqual(len(runs[0]["pooled"]), 5)
        self.assertEqual(runs[0]["pooled"]["catboost"]["sample_count"], 200)
        self.assertEqual(runs[0]["versions"]["catboost"], "1.2.10")

    def test_real_cpu_full_reproducible(self):
        first, second = self._cpu_runs()
        for run in (first, second):
            run.pop("seconds")
            for fold in run["folds"]:
                fold.pop("seconds")
        self.assertEqual(first, second)
        models = {"frequency", "logistic", "random_forest", "lightgbm", "catboost"}
        self.assertEqual(set(first["pooled"]), models)
        for metric in first["pooled"].values():
            self.assertEqual(metric["sample_count"], 1600)
        self.assertEqual(len(first["folds"]), 8)
        seen = set()
        for i, fold in enumerate(first["folds"]):
            index = 3200 + 200 * i
            self.assertEqual(fold["train_row_keys"],
                             [r.row_key for r in self.rows[index-1210:index-10]])
            keys = fold["test_row_keys"]
            self.assertEqual(keys, [r.row_key for r in self.rows[index:index+200]])
            self.assertTrue(seen.isdisjoint(keys))
            seen.update(keys)
            self.assertEqual(set(fold["metrics"]), models)
            for metric in fold["metrics"].values():
                self.assertEqual(metric["sample_count"], 200)
        self.assertEqual(len(seen), 1600)
        self.assertTrue(seen.isdisjoint(r.row_key for r in self.rows[-70:]))

    def test_mixed_purge_boundaries(self):
        rows = self.rows.copy()
        start = rows[3200].prediction_date
        tick = timedelta(microseconds=1)
        cutoff = rows[3200].prediction_cutoff_utc - tick
        rows[3201] = replace(rows[3201], prediction_cutoff_utc=cutoff)
        rows[3180] = replace(rows[3180], target_date=start)
        rows[3181] = replace(rows[3181], target_date=start + timedelta(days=2))
        rows[3182] = replace(rows[3182], label_available_utc=cutoff)
        rows[3183] = replace(rows[3183], label_available_utc=cutoff + tick)
        rows[3184] = replace(rows[3184], label_available_utc=cutoff - tick)
        eligible, _, actual, count = b.research._purge_train_rows(rows, rows[3200:3400])
        self.assertEqual(actual, cutoff)
        self.assertEqual(count, 14)
        self.assertEqual(eligible, rows[:3180] + rows[3184:3190])
        with self.assertRaisesRegex(ValueError, "Incomplete"):
            b._fold(rows, 320)

    def test_fold_rechecks_window_independently(self):
        train, test, info = b._fold(self.rows, 320)
        self.assertEqual(info["purged_rows"], 10)
        for field, limit, step in (
            ("prediction_date", test[0].prediction_date, timedelta(days=1)),
            ("target_date", test[0].prediction_date, timedelta(days=1)),
            ("label_available_utc", test[0].prediction_cutoff_utc, timedelta(microseconds=1)),
        ):
            for value in (limit, limit + step):
                bad = train[:-1] + [replace(train[-1], **{field: value})]
                with self.subTest(field=field, value=value), patch.object(
                    b.research, "_apply_window", return_value=(bad, None)
                ), self.assertRaisesRegex(ValueError, field):
                    b._fold(self.rows, 320)

    def test_socket_audit_without_network(self):
        for event in ("socket.connect", "socket.getaddrinfo", "socket.sendto"):
            with self.subTest(event=event), self.assertRaises(PermissionError):
                b._deny_network(event, ())
        b._deny_network("open", ())

    def test_gpu_requires_weights_before_imports(self):
        args = ["bench", "--mode", "gpu", "--synthetic-only", "--manifest", str(self.path)]
        out = io.StringIO()
        with patch.object(sys, "argv", args), contextlib.redirect_stdout(out), \
                patch.object(b, "version") as version, self.assertRaisesRegex(ValueError, "--weights"):
            b.main()
        version.assert_not_called()
        self.assertEqual(out.getvalue(), "")

    @contextlib.contextmanager
    def _mock_gpu(self, failure=None):
        # No real torch, TabPFN checkpoint or CUDA device is used.
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            weights = Path(tmp) / "mock.ckpt"
            weights.write_bytes(b"mock")
            stack.enter_context(patch.object(b, "V2_SHA", hashlib.sha256(b"mock").hexdigest()))
            torch = Mock(__version__="mock")
            torch.cuda.is_available.return_value = True
            torch.empty.return_value.device = "cuda:0"
            model = Mock(classes_=b.research.FIXED_CLASSES, devices_=["cuda:0"])
            probs = np.tile([.1, .3, .6], (200, 1))

            def fit(x, y):
                if failure == "fit":
                    model.devices_ = ["cpu"]

            def predict(x):
                if failure == "predict":
                    model.devices_ = ["cuda:1"]
                elif failure == "change":
                    weights.write_bytes(b"changed")
                elif failure == "delete":
                    weights.unlink()
                return probs

            model.fit.side_effect = fit
            model.predict_proba.side_effect = predict
            constructor = Mock(return_value=model)
            cat = Mock(classes_=b.research.FIXED_CLASSES)
            cat.predict_proba.return_value = probs
            stack.enter_context(patch.dict(sys.modules, torch=torch,
                tabpfn=Mock(TabPFNClassifier=constructor), catboost=Mock(CatBoostClassifier=Mock(return_value=cat))))
            version = b.version
            stack.enter_context(patch.object(b, "version", side_effect=lambda name:
                                            "10.5.0" if name == "tabpfn" else version(name)))
            stack.enter_context(patch.object(b.research, "_fit_and_predict", return_value=probs))
            verify = stack.enter_context(patch.object(b, "_verify_weights", wraps=b._verify_weights))
            yield weights, constructor, verify

    def test_mock_gpu_execution_and_display_settings(self):
        with self._mock_gpu() as (weights, constructor, verify):
            result = b._run(self.path, mode="gpu", synthetic_only=True, weights=weights)
            self.assertEqual(verify.call_count, 9)
            self.assertEqual(constructor.call_count, 8)
            for call in constructor.call_args_list:
                self.assertEqual(call.kwargs, dict(model_path=str(weights.resolve()), device="cuda:0",
                                                   n_estimators=4, random_state=42,
                                                   ignore_pretraining_limits=False))
            self.assertEqual(result["settings"]["tabpfn_v2"]["model_path"], weights.name)
            self.assertNotIn(str(weights.parent), json.dumps(result["settings"]))

    def test_mock_gpu_weights_rechecked_before_next_constructor(self):
        for failure, message in (("change", "V2 SHA"), ("delete", "regular file")):
            with self.subTest(failure=failure), self._mock_gpu(failure) as (weights, ctor, verify):
                with self.assertRaisesRegex(ValueError, message):
                    b._run(self.path, mode="gpu", synthetic_only=True, weights=weights)
                self.assertEqual(verify.call_count, 3)
                ctor.assert_called_once()
                ctor.return_value.predict_proba.assert_called_once()

    def test_mock_gpu_device_drift(self):
        for failure in ("fit", "predict"):
            with self.subTest(failure=failure), self._mock_gpu(failure) as (weights, ctor, _):
                with self.assertRaisesRegex(RuntimeError, "cuda:0"):
                    b._run(self.path, mode="gpu", synthetic_only=True, weights=weights)
                ctor.assert_called_once()
                ctor.return_value.fit.assert_called_once()
                self.assertEqual(ctor.return_value.predict_proba.call_count, int(failure == "predict"))
