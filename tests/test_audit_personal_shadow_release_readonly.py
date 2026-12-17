"""Bounded synthetic tests for the read-only Personal Shadow release auditor."""
import hashlib
import json
import os
import subprocess
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import importlib.util

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/audit_personal_shadow_release_readonly.py"
SPEC = importlib.util.spec_from_file_location("personal_shadow_release_audit", SCRIPT)
a = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(a)


class ReleaseAuditTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "docs").mkdir()
        (self.root / "scripts").mkdir()
        (self.root / "tests").mkdir()
        self.files = ("docs/guide.md", "scripts/module.py", "tests/test_module.py")
        self.put("docs/guide.md", "# Local-only config\n")
        self.put("scripts/module.py", "import json\n")
        self.put("tests/test_module.py", "import unittest\n")
        patch = mock.patch.object(a, "ALLOWLIST", self.files)
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(a, "IMPORT_TARGETS", self.files[1:])
        patch.start()
        self.addCleanup(patch.stop)

    def put(self, name, data):
        p = self.root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(data, encoding="utf-8")

    def metadata(self, root, staged=(), dirty=(), tracked=(), untracked=None):
        self.assertEqual(Path(root), self.root)
        return dict(head="example-head", staged=set(staged), dirty=set(dirty),
                    tracked=set(tracked), untracked=set(self.files) if untracked is None else set(untracked))

    def run_audit(self, **kwargs):
        return a.audit(self.root, metadata=lambda root: self.metadata(root, **kwargs))

    def codes(self, report):
        return {x["code"] for x in report["findings"]}

    def test_valid_synthetic_manifest(self):
        r = self.run_audit()
        self.assertEqual(r["candidate_count"], 3)
        self.assertEqual(r["status"], "NOT_COMMITTED")
        self.assertTrue(r["read_only"])
        self.assertEqual({f["path"] for f in r["manifest"]}, set(self.files))

    def test_hash_matches_bytes(self):
        r = self.run_audit()
        item = next(x for x in r["manifest"] if x["path"] == "docs/guide.md")
        raw = (self.root / item["path"]).read_bytes()
        self.assertEqual(item["sha256"], hashlib.sha256(raw).hexdigest())
        self.assertEqual(item["bytes"], len(raw))

    def test_no_files_changed(self):
        before = {f: ((self.root / f).read_bytes(), (self.root / f).stat().st_mtime_ns) for f in self.files}
        self.run_audit()
        self.assertEqual(before, {f: ((self.root / f).read_bytes(), (self.root / f).stat().st_mtime_ns) for f in self.files})

    def test_no_glob_or_glob_all(self):
        with mock.patch.object(Path, "rglob", side_effect=AssertionError("NO_RECURSIVE_SCAN")):
            self.run_audit()

    def test_never_read_prohibited_file(self):
        for bad in ("local_results/private.json", ".env", "private_runs/receipt.json"):
            (self.root / bad).parent.mkdir(parents=True, exist_ok=True)
            (self.root / bad).write_text("DO_NOT_READ")
        original = a.read_candidate
        def guarded(root, path):
            self.assertIn(path, self.files)
            return original(root, path)
        with mock.patch.object(a, "read_candidate", side_effect=guarded):
            r = self.run_audit()
        self.assertEqual(len(r["manifest"]), 3)

    def test_forbidden_paths_not_allowlisted(self):
        for p in ("../../.env", "private_runs/key.json", "local_results/profile.json", "/etc/passwd", "docs/../.env"):
            self.assertFalse(a.valid_candidate(p))

    def test_symlink_file_rejected(self):
        (self.root / "docs/guide.md").unlink()
        (self.root / "docs/guide.md").symlink_to(self.root / "scripts/module.py")
        self.assertIn("UNREADABLE_OR_UNSAFE", self.codes(self.run_audit()))

    def test_symlink_directory_rejected(self):
        (self.root / "docs/guide.md").unlink()
        (self.root / "docs").rmdir()
        (self.root / "real").mkdir()
        (self.root / "real/guide.md").write_text("ok")
        (self.root / "docs").symlink_to(self.root / "real")
        self.assertIn("UNREADABLE_OR_UNSAFE", self.codes(self.run_audit()))

    def test_hardlinked_candidate_rejected(self):
        os.link(self.root / 'docs/guide.md', self.root / 'docs/duplicate.md')
        self.assertIn('NOT_REGULAR_OR_HARDLINK', self.codes(self.run_audit()))

    def test_secret_in_json_blocks(self):
        with mock.patch.object(a, 'ALLOWLIST', a.ALLOWLIST + ('config/fake.json',)):
            self.put('config/fake.json', json.dumps({'api_key': 'sk-' + 'B' * 22}))
            report = a.audit(self.root, metadata=lambda _: dict(
                head='x', staged=set(), dirty=set(), tracked=set(), untracked=set(a.ALLOWLIST)))
            self.assertIn('SECRET_LITERAL', self.codes(report))

    def test_unborn_git_branch_supported(self):
        subprocess.run(['git', 'init', '-q'], cwd=self.root, check=True, timeout=5)
        state = a.git_metadata(self.root)
        self.assertEqual(state['head'], 'UNBORN')
        self.assertEqual(state['staged'], set())
        self.assertEqual(state['dirty'], set())

    def test_missing_candidate_blocks(self):
        (self.root / "docs/guide.md").unlink()
        self.assertEqual(self.run_audit()["status"], "BLOCKED")

    def test_oversized_candidate_blocks(self):
        self.put("docs/guide.md", "a" * (a.MAX_BYTES + 1))
        self.assertIn("TOO_LARGE", self.codes(self.run_audit()))

    def test_staged_outside_allowlist_blocks(self):
        r = self.run_audit(staged=("another_project/new_feature.py",))
        self.assertEqual(r["status"], "BLOCKED")
        self.assertEqual(r["stage_outside_allowlist"], 1)
        self.assertIn("STAGED_OUTSIDE_ALLOWLIST", self.codes(r))
        self.assertNotIn("another_project/new_feature.py", json.dumps(r))

    def test_staged_inside_is_not_outside(self):
        self.assertEqual(self.run_audit(staged=("scripts/module.py",))["stage_outside_allowlist"], 0)

    def test_absolute_path_warning(self):
        self.put("docs/guide.md", "See /home/private-user/documents.")
        self.assertIn("PERSONAL_ABSOLUTE_PATH", self.codes(self.run_audit()))

    def test_secret_literal_blocks(self):
        token = "sk-" + "A" * 24
        self.put("docs/guide.md", "api_key = \"" + token + "\"")
        self.assertIn("SECRET_LITERAL", self.codes(self.run_audit()))

    def test_sha256_is_not_secret(self):
        self.put("docs/guide.md", "sha256: " + "a" * 64)
        self.assertNotIn("SECRET_LITERAL", self.codes(self.run_audit()))

    def test_missing_markdown_link(self):
        self.put("docs/guide.md", "[module](../scripts/missing.py)")
        self.assertIn("LINK_OUTSIDE_ALLOWLIST", self.codes(self.run_audit()))

    def test_allowlisted_markdown_link(self):
        self.put("docs/guide.md", "[module](../scripts/module.py)")
        self.assertNotIn("LINK_OUTSIDE_ALLOWLIST", self.codes(self.run_audit()))

    def test_import_stdlib_allowed(self):
        self.put("scripts/module.py", "import json\nfrom pathlib import Path\n")
        self.assertNotIn("IMPORT_OUTSIDE_ALLOWLIST", self.codes(self.run_audit()))

    def test_import_unlisted_dependency_warns(self):
        self.put("scripts/module.py", "import some_thirdparty_not_available\n")
        self.assertIn("IMPORT_OUTSIDE_ALLOWLIST", self.codes(self.run_audit()))

    def test_dynamic_import_unresolved_warns(self):
        self.put("scripts/module.py", "import importlib\nimportlib.import_module('user_supplied')\n")
        self.assertIn("DYNAMIC_IMPORT_UNRESOLVED", self.codes(self.run_audit()))

    def test_ready_factor_flag_blocks(self):
        self.assertIn("READINESS_FIELD_PRESENT",
                      a.json_codes({"factors": [{"ready": True}]}, "config/personal_shadow_factors_v1.json"))

    def test_probability_value_blocks(self):
        self.assertIn("PERSONAL_PROBABILITIES_PRESENT",
                      a.json_codes({"per_user_probabilities": {"UP": 1}}, "examples/personal_shadow_profiles_v2/chart_news.json"))

    def test_invalid_json_rejected(self):
        old = a.ALLOWLIST
        with mock.patch.object(a, "ALLOWLIST", old + ("config/bad.json",)):
            (self.root / "config").mkdir()
            self.put("config/bad.json", "{not json")
            r = a.audit(self.root, metadata=lambda _: dict(
                head="x", staged=set(), dirty=set(), tracked=set(), untracked=set(a.ALLOWLIST)))
            self.assertIn("INVALID_JSON", self.codes(r))


if __name__ == "__main__":
    unittest.main()
