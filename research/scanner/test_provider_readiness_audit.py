"""Fabricated declarations only; no provider, market data, or temporary files."""

import copy
import io
import json
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from research.scanner import provider_readiness_audit as audit


def metadata():
    return {
        "schema_version": "provider-readiness-v1",
        "target_session": "2030-01-07",
        "previous_exchange_session": "2029-12-28",
        "planned_run_at": "2030-01-07T08:14:00+09:00",
        "frozen_cutoff": "08:15:00",
        "provider": {
            "provider_id": "SYNTHETIC_PROVIDER", "product_tier": "SYNTHETIC_TIER",
            "price_basis": "RAW_OHLC", "volume_basis": "RAW_SHARES",
            "capacity_symbols": 500, "previous_session_available": True,
            "split_identifiable": True, "calendar_status": "DECLARED",
            "pit_membership_status": "DECLARED",
            "license_status": "DOCUMENTED_PRIVATE_NONCOMMERCIAL",
        },
        "evidence": {
            "raw_basis_ref": "SELF_ATTESTED_RAW", "license_ref": "SELF_ATTESTED_LICENSE",
            "freshness_observed_at": "2030-01-07T08:00:00+09:00",
            "coverage_observed_symbols": 500, "data_through_session": "2029-12-28",
        },
    }


class ReadinessTests(unittest.TestCase):
    def check_flags(self, result):
        self.assertEqual(result["scanner_action"], "SKIP")
        self.assertEqual(result["official_action"], "UNTOUCHED")
        self.assertIs(result["forward_eligible"], False)
        self.assertIs(result["production_certified"], False)
        self.assertEqual(result["audit_level"], "METADATA_ONLY")
        self.assertEqual(result["frozen_cutoff"], "08:15:00")
        self.assertIsInstance(result["problems"], list)
        self.assertIsInstance(result["next_actions"], list)
        self.assertNotEqual(result["status"], "READY")

    def evaluate(self, payload, status, reason=None):
        result = audit.evaluate_readiness(payload)
        self.check_flags(result)
        self.assertEqual(result["status"], status)
        if reason:
            self.assertIn(reason, result["problems"])
        return result

    def test_self_attestation_is_only_preliminary_and_pure(self):
        p = metadata()
        before = copy.deepcopy(p)
        with patch("builtins.open", side_effect=AssertionError("file I/O")), \
                patch("subprocess.Popen", side_effect=AssertionError("process I/O")), \
                patch("socket.socket", side_effect=AssertionError("network I/O")):
            first = self.evaluate(p, "PRELIMINARY_ONLY", "METADATA_ASSERTIONS_NOT_VERIFIED")
            self.assertEqual(first, audit.evaluate_readiness(p))
        self.assertEqual(before, p)

    def test_cutoff_boundaries(self):
        for clock, status in (("08:14:59", "PRELIMINARY_ONLY"),
                              ("08:15:00", "PRELIMINARY_ONLY"),
                              ("08:15:00.000001", "BLOCKED_CUTOFF_CONFLICT"),
                              ("08:15:01", "BLOCKED_CUTOFF_CONFLICT"),
                              ("08:32:00", "BLOCKED_CUTOFF_CONFLICT")):
            with self.subTest(clock=clock):
                p = metadata()
                p["planned_run_at"] = "2030-01-07T" + clock + "+09:00"
                r = self.evaluate(p, status)
                if status == "BLOCKED_CUTOFF_CONFLICT":
                    self.assertIn("08:15", r["problems"][0])
                    self.assertEqual(r["next_actions"], ["RECONCILE_SCHEDULE_WITH_FROZEN_SPEC",
                                     "EVALUATE_SEPARATE_APPROVED_FREEZE_VERSION"])

    def test_metadata_blockers(self):
        cases = [
            ("provider", "provider_id", "UNSELECTED", "PROVIDER_UNSELECTED"),
            ("provider", "product_tier", "UNSET", "PRODUCT_TIER_UNSET"),
            ("provider", "price_basis", "UNKNOWN", "RAW_PRICE_NOT_DECLARED"),
            ("provider", "price_basis", "ADJUSTED", "RAW_PRICE_NOT_DECLARED"),
            ("provider", "volume_basis", "ADJUSTED", "RAW_VOLUME_NOT_DECLARED"),
            ("provider", "volume_basis", "UNKNOWN", "RAW_VOLUME_NOT_DECLARED"),
            ("provider", "license_status", "UNKNOWN", "LICENSE_NOT_DOCUMENTED"),
            ("provider", "previous_session_available", False, "PREVIOUS_SESSION_UNAVAILABLE"),
            ("provider", "split_identifiable", False, "SPLIT_NOT_IDENTIFIABLE"),
            ("provider", "calendar_status", "UNKNOWN", "CALENDAR_NOT_DECLARED"),
            ("provider", "pit_membership_status", "PARTIAL", "PIT_MEMBERSHIP_INCOMPLETE"),
            ("provider", "pit_membership_status", "UNKNOWN", "PIT_MEMBERSHIP_INCOMPLETE"),
            ("evidence", "raw_basis_ref", None, "RAW_BASIS_REFERENCE_MISSING"),
            ("evidence", "license_ref", None, "LICENSE_REFERENCE_MISSING"),
            ("evidence", "data_through_session", "2030-01-04", "DATA_THROUGH_PREVIOUS_SESSION_MISMATCH"),
            ("evidence", "data_through_session", None, "DATA_THROUGH_PREVIOUS_SESSION_MISMATCH"),
            ("evidence", "freshness_observed_at", None, "FRESHNESS_OBSERVATION_MISSING"),
            ("evidence", "freshness_observed_at", "2029-12-28T15:29:59+09:00",
             "FRESHNESS_BEFORE_PREVIOUS_SESSION_CLOSE"),
            ("evidence", "coverage_observed_symbols", 499, "OBSERVED_COVERAGE_BELOW_500"),
        ]
        for section, key, value, reason in cases:
            with self.subTest(section=section, key=key, value=value):
                p = metadata()
                p[section][key] = value
                self.evaluate(p, "DATA_NOT_READY", reason)

    def test_synthetic_rss_and_free_claims(self):
        p = metadata()
        p["provider"].update(provider_id="SYNTHETIC_RSS", price_basis="ADJUSTED")
        self.evaluate(p, "DATA_NOT_READY", "RAW_PRICE_NOT_DECLARED")
        p = metadata()
        p["provider"].update(provider_id="SYNTHETIC_FREE", previous_session_available=False)
        self.evaluate(p, "DATA_NOT_READY", "PREVIOUS_SESSION_UNAVAILABLE")

    def test_capacity_499_and_500(self):
        p = metadata()
        self.evaluate(p, "PRELIMINARY_ONLY")
        p["provider"]["capacity_symbols"] = 499
        p["evidence"]["coverage_observed_symbols"] = 499
        self.evaluate(p, "DATA_NOT_READY", "CAPACITY_BELOW_500")

    def test_exchange_previous_session_not_weekday_inference(self):
        # Deliberately long synthetic exchange closure; never infer a weekday.
        self.evaluate(metadata(), "PRELIMINARY_ONLY")

    def test_invalid_schema(self):
        cases = [
            (None, "schema_version", "v2"), (None, "frozen_cutoff", "08:32:00"),
            (None, "planned_run_at", "2030-01-07T08:14:00"),
            (None, "planned_run_at", "2030-01-06T23:14:00Z"),
            (None, "planned_run_at", "2030-01-06T23:14:00+00:00"),
            (None, "planned_run_at", "2030-01-08T08:14:00+09:00"),
            (None, "target_session", "2030-02-30"),
            (None, "previous_exchange_session", "2030-01-07"),
            ("provider", "capacity_symbols", True), ("provider", "capacity_symbols", -1),
            ("provider", "capacity_symbols", 10001), ("provider", "capacity_symbols", 500.0),
            ("provider", "previous_session_available", 1),
            ("provider", "coverage", 500), ("provider", "price_basis", []),
            ("provider", "provider_id", "native.csv"),
            ("provider", "product_tier", "x" * 65),
            ("evidence", "coverage_observed_symbols", True),
            ("evidence", "coverage_observed_symbols", 501),
            ("evidence", "raw_basis_ref", "/private/raw.csv"),
            ("evidence", "license_ref", "https://synthetic.invalid"),
            ("evidence", "freshness_observed_at", "2030-01-07T08:00:00"),
            ("evidence", "freshness_observed_at", "2030-01-07T08:00:00+09:99"),
        ]
        for section, key, value in cases:
            with self.subTest(section=section, key=key):
                p = metadata()
                (p if section is None else p[section])[key] = value
                self.evaluate(p, "INVALID_INPUT")
        for section in (None, "provider", "evidence"):
            p = metadata()
            obj = p if section is None else p[section]
            obj.pop(next(iter(obj)))
            self.evaluate(p, "INVALID_INPUT")
        for invalid in (None, [], "secret", 123):
            self.evaluate(invalid, "INVALID_INPUT")

    def test_freshness_utc_and_future(self):
        p = metadata()
        p["evidence"]["freshness_observed_at"] = "2030-01-06T23:00:00Z"
        self.evaluate(p, "PRELIMINARY_ONLY")
        p["evidence"]["freshness_observed_at"] = "2030-01-07T08:14:01+09:00"
        self.evaluate(p, "INVALID_INPUT", "TIMESTAMP_AFTER_PLANNED_RUN")

    def cli(self, raw, args=("--stdin",)):
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        completed = subprocess.run(
            [sys.executable, "-B", "-m", "research.scanner.provider_readiness_audit", *args],
            input=raw, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, check=False)
        self.assertEqual(completed.stderr, b"")
        result = json.loads(completed.stdout)
        self.check_flags(result)
        self.assertEqual(completed.returncode, 2)
        return result, completed.stdout

    def test_cli_does_not_echo_identifiers_or_sensitive_input(self):
        p = metadata()
        result, output = self.cli(json.dumps(p).encode())
        self.assertEqual(result["status"], "PRELIMINARY_ONLY")
        for secret in (b"SYNTHETIC_PROVIDER", b"SYNTHETIC_TIER", b"SELF_ATTESTED"):
            self.assertNotIn(secret, output)
        p["raw_price_password_token"] = "SENSITIVE_SENTINEL"
        result, output = self.cli(json.dumps(p).encode())
        self.assertEqual(result["status"], "INVALID_INPUT")
        self.assertNotIn(b"SENSITIVE_SENTINEL", output)
        self.assertNotIn(b"raw_price", output)

    def test_strict_json_and_unknown_fields(self):
        raw = json.dumps(metadata()).encode()
        nested_duplicate = raw.replace(b'"price_basis": "RAW_OHLC"',
                                       b'"price_basis":"RAW_OHLC","price_basis":"ADJUSTED"')
        for invalid in (b"{", b"[]", b"null", b"\xff", b'{"x":NaN}',
                        b'{"x":Infinity}', b'{"x":1,"x":2}', nested_duplicate,
                        b"[" * 2000 + b"]" * 2000, raw + b" {}"):
            with self.subTest(raw=invalid[:20]):
                self.assertEqual(self.cli(invalid)[0]["status"], "INVALID_INPUT")
        for section in (None, "provider", "evidence"):
            p = metadata()
            (p if section is None else p[section])["bars"] = [{"close": 123}]
            self.assertEqual(self.cli(json.dumps(p).encode())[0]["status"], "INVALID_INPUT")

    def test_bounded_stdin(self):
        raw = json.dumps(metadata()).encode()
        exact = raw + b" " * (audit.MAX_INPUT_BYTES - len(raw))
        self.assertEqual(self.cli(exact)[0]["status"], "PRELIMINARY_ONLY")
        r, _ = self.cli(exact + b" ")
        self.assertEqual(r["problems"], ["INPUT_TOO_LARGE"])
        self.assertEqual(self.cli(b"", args=())[0]["problems"], ["INVALID_CLI"])
        class BoundedStream:
            def read(self, size):
                self.size = size
                return exact + b" "
        stream = BoundedStream()
        with patch.object(sys, "stdin") as stdin, redirect_stdout(io.StringIO()):
            stdin.buffer = stream
            self.assertEqual(audit.main(["--stdin"]), 2)
        self.assertEqual(stream.size, audit.MAX_INPUT_BYTES + 1)


if __name__ == "__main__":
    unittest.main()
