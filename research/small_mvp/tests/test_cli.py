import contextlib
import io
import json
import shutil
import socket
import subprocess
import sys
from unittest.mock import patch

from research.small_mvp import CONTRACT_VERSION
from research.small_mvp.artifacts import (PACKAGE, RESULTS, append_forward, confined, immutable_bytes,
                                         immutable_json, named_folder, sha256_file)
from research.small_mvp.cli import main
from research.small_mvp.data import ContractError, read_json
from .helpers import LocalCase


class ArtifactTests(LocalCase):
    def test_create_only_idempotent_preserves_bytes_and_mtime(self):
        path = self.folder / "record.json"
        self.assertTrue(immutable_json(path, {"x": 1}))
        before = path.stat()
        self.assertFalse(immutable_json(path, {"x": 1}))
        self.assertEqual(path.stat().st_mtime_ns, before.st_mtime_ns)
        with self.assertRaises(ContractError):
            immutable_json(path, {"x": 2})
        self.assertEqual(read_json(path), {"x": 1})

    def test_path_traversal_and_absolute_names_rejected(self):
        for name in ("../outside", "/tmp/outside", "a/b", "..", "x.json", "-start", ""):
            with self.subTest(name=name), self.assertRaises(ContractError):
                named_folder("runs", name, create=True)
        with self.assertRaises(ContractError):
            immutable_bytes(PACKAGE / "outside.txt", b"never written")

    def test_symlink_parent_and_file_rejected(self):
        actual = self.folder / "actual"
        actual.mkdir()
        link = self.folder / "link"
        link.symlink_to(actual, target_is_directory=True)
        with self.assertRaises(ContractError):
            immutable_json(link / "bad.json", {})
        actual_file = actual / "real.json"
        immutable_json(actual_file, {})
        file_link = self.folder / "file.json"
        file_link.symlink_to(actual_file)
        with self.assertRaises(ContractError):
            immutable_json(file_link, {})
        with self.assertRaises(ContractError):
            read_json(file_link)

    def record(self, target="2024-10-01", **kwargs):
        return {"contract_version": CONTRACT_VERSION, "target_session": target, "freeze_id": "freeze1", **kwargs}

    def test_forward_key_session_contract_idempotent_and_conflicting_freeze_rejected(self):
        record = self.record()
        self.assertTrue(append_forward(self.folder, record))
        path = self.folder / "forward" / f"2024-10-01__{CONTRACT_VERSION}.json"
        before = path.read_bytes(), path.stat().st_mtime_ns
        self.assertFalse(append_forward(self.folder, record))
        with self.assertRaises(ContractError):
            append_forward(self.folder, self.record(freeze_id="other-freeze"))
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)

    def test_forward_new_sessions_append_in_order_and_invalid_dates_cannot_escape(self):
        append_forward(self.folder, self.record())
        append_forward(self.folder, self.record("2024-10-03"))
        with self.assertRaises(ContractError):
            append_forward(self.folder, self.record("2024-10-02"))
        with self.assertRaises(ContractError):
            append_forward(self.folder, self.record("../../bad"))
        self.assertEqual(len(list((self.folder / "forward").glob("*.json"))), 2)

    def test_concurrent_identical_forward_appends_create_one_file(self):
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=4) as workers:
            results = list(workers.map(lambda _: append_forward(self.folder, self.record()), range(4)))
        self.assertEqual(sorted(results), [False, False, False, True])
        self.assertEqual(len(list((self.folder / "forward").glob("*.json"))), 1)


class CLITests(LocalCase):
    def setUp(self):
        super().setUp()
        self.name = self.folder.name
        for kind in ("datasets", "runs"):
            path = RESULTS / kind / self.name
            self.addCleanup(lambda p=path: shutil.rmtree(p) if p.exists() else None)

    def cli(self, *args):
        completed = subprocess.run([sys.executable, "-B", "-m", "research.small_mvp.cli", *args],
                                   cwd=PACKAGE.parents[1], capture_output=True, text=True, timeout=30)
        return completed

    def demo(self):
        result = self.cli("demo", "--name", self.name)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout), named_folder("runs", self.name)

    def test_full_cli_demo_writes_auditable_freeze_report_manifest_and_replay(self):
        summary, output = self.demo()
        self.assertTrue(summary["holdout_conservative"]["complete"])
        report, freeze, manifest = (read_json(output / n) for n in ("report.json", "freeze.json", "manifest.json"))
        self.assertEqual(summary["freeze_id"], report["freeze_id"])
        self.assertEqual(summary["freeze_id"], freeze["freeze_id"])
        self.assertEqual(manifest["config"]["initial_cash_jpy"], 150000)
        self.assertFalse(manifest["holdout_used_for_selection_or_refit"])
        self.assertEqual(manifest["network_calls"], 0)
        dataset = named_folder("datasets", self.name)
        for name, expected in manifest["input_sha256"].items():
            self.assertEqual(sha256_file(dataset / name), expected)
        for name, expected in manifest["outputs_sha256"].items():
            self.assertEqual(sha256_file(output / name), expected)
        self.assertEqual(len(list((output / "forward").glob("*.json"))), 1)
        self.assertEqual(report["folds"]["holdout"]["sessions"], 50)
        self.assertIn("holdout_naive_first_affordable", report)
        self.assertIn("holdout_no_trade", report)

    def test_demo_retry_does_not_rewrite_any_artifact(self):
        summary, output = self.demo()
        paths = list(output.rglob("*.json"))
        before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in paths}
        second = self.cli("demo", "--name", self.name)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertFalse(json.loads(second.stdout)["forward_record_created"])
        self.assertEqual(json.loads(second.stdout)["freeze_id"], summary["freeze_id"])
        self.assertEqual({p: (p.read_bytes(), p.stat().st_mtime_ns) for p in paths}, before)

    def test_completed_run_retry_never_retrains_or_reevaluates_holdout(self):
        self.demo()
        with patch("research.small_mvp.cli.develop", side_effect=AssertionError("retraining forbidden")), \
                patch("research.small_mvp.cli.evaluate_holdout", side_effect=AssertionError("reevaluation forbidden")), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["demo", "--name", self.name]), 0)

    def test_changed_input_or_corrupt_report_cannot_reuse_completed_run(self):
        _, output = self.demo()
        path = output / "report.json"
        original = path.read_bytes()
        path.write_bytes(original + b" ")
        result = self.cli("demo", "--name", self.name)
        self.assertEqual(result.returncode, 2)
        self.assertIn("integrity conflict", result.stderr)

    def test_partial_frozen_run_fails_closed_without_retraining(self):
        _, output = self.demo()
        (output / "manifest.json").unlink()
        with patch("research.small_mvp.cli.develop", side_effect=AssertionError("retraining forbidden")), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as error:
            self.assertEqual(main(["demo", "--name", self.name]), 2)
        self.assertIn("incomplete immutable run", error.getvalue())

    def test_generate_then_explicit_split_run_and_forward_cli(self):
        generated = self.cli("generate", "--dataset", self.name, "--sessions", "120")
        self.assertEqual(generated.returncode, 0, generated.stderr)
        info = json.loads(generated.stdout)
        run = self.cli("run", "--dataset", self.name, "--run", self.name,
                       "--train-end", info["train_end"], "--validation-end", info["validation_end"])
        self.assertEqual(run.returncode, 0, run.stderr)
        source = read_json(named_folder("datasets", self.name) / "source.json")
        target = source["sessions"][100]
        args = ("forward", "--dataset", self.name, "--run", self.name,
                "--as-of", info["validation_end"], "--target-session", target)
        first = self.cli(*args)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertTrue(json.loads(first.stdout)["created"])
        second = self.cli(*args)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertFalse(json.loads(second.stdout)["created"])

    def test_changed_fees_cannot_overwrite_frozen_run(self):
        _, output = self.demo()
        before = (output / "freeze.json").read_bytes()
        config = read_json(output / "freeze.json")["config"]
        changed = self.cli("run", "--dataset", self.name, "--run", self.name,
                           "--train-end", config["train_end"], "--validation-end", config["validation_end"],
                           "--fee-per-side", "1")
        self.assertEqual(changed.returncode, 2)
        self.assertIn("immutable output conflict", changed.stderr)
        self.assertEqual((output / "freeze.json").read_bytes(), before)

    def test_bad_names_missing_inputs_and_nonfinite_flags_return_clear_errors(self):
        for args in (("demo", "--name", "../escape"), ("run", "--dataset", self.name, "--run", self.name,
                      "--train-end", "2024-01-01", "--validation-end", "2024-02-01"),
                     ("generate", "--dataset", self.name, "--tickers", "9")):
            with self.subTest(args=args):
                result = self.cli(*args)
                self.assertEqual(result.returncode, 2)
                self.assertNotIn("Traceback", result.stderr)

    def test_help_has_no_side_effect_or_network_requirement(self):
        result = self.cli("--help")
        self.assertEqual(result.returncode, 0)
        self.assertIn("Offline CLI", result.stdout)
        self.assertFalse((RESULTS / "runs" / self.name).exists())

    def test_demo_in_process_cannot_open_network_and_imports_no_existing_engine(self):
        before = set(sys.modules)
        with patch.object(socket.socket, "connect", side_effect=AssertionError("network forbidden")), \
                patch.object(socket, "create_connection", side_effect=AssertionError("network forbidden")), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["demo", "--name", self.name]), 0)
        imported = set(sys.modules) - before
        self.assertFalse(any(m.startswith(("engine.", "research.scanner.", "providers.")) for m in imported))

    def test_holdout_is_not_called_until_freeze_is_on_disk(self):
        from research.small_mvp import cli
        original = cli.evaluate_holdout
        def checked(data, freeze, development):
            on_disk = read_json(named_folder("runs", self.name) / "freeze.json")
            self.assertEqual(on_disk, freeze)
            return original(data, freeze, development)
        with patch.object(cli, "evaluate_holdout", side_effect=checked), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["demo", "--name", self.name]), 0)
