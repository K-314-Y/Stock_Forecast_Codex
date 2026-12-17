"""No-network regression tests for optional US diagnostic isolation."""
import contextlib
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

from scripts import optional_us_market as us

DATE = "2026-10-22"
NOW = datetime(2026, 10, 23, 0, 0, tzinfo=timezone.utc)


def observation(symbol="NVDA", session=DATE, **updates):
    data = dict(symbol=symbol, session_date=session, close=145.25,
                currency="USD", available_at="2026-10-22T21:00:00+00:00",
                source="SYNTHETIC_TEST_ONLY")
    data.update(updates)
    return data


def synthetic_fetcher(*, symbol, expected_session):
    return observation(symbol, expected_session)


def failing_fetcher(*, symbol, expected_session):
    raise OSError("private SECRET access token")


class OptionalUSTests(unittest.TestCase):
    def test_unconfigured_is_not_a_failure_and_does_not_fetch(self):
        with patch.object(us, "_probe", side_effect=AssertionError("must not fetch")):
            for execute, key, day in [(False, "tests.test_optional_us_market:synthetic_fetcher", DATE),
                                      (True, None, DATE),
                                      (True, "tests.test_optional_us_market:synthetic_fetcher", None)]:
                report = us.collect(day, fetcher=key, execute=execute)
                self.assertEqual(report["status"], "NOT_CONFIGURED")
                self.assertFalse(report["japan_forecast_blocked"])
                self.assertFalse(report["forward_eligible"])
                self.assertEqual(report["received_count"], 0)

    def test_received_diagnostic_does_not_allow_model_input(self):
        with patch.object(us, "_probe", return_value="RECEIVED_UNVERIFIED") as fetch:
            report = us.collect(DATE, fetcher="tests.test_optional_us_market:synthetic_fetcher",
                                execute=True)
        self.assertEqual(report["status"], "COMPLETE_DIAGNOSTIC")
        self.assertEqual(fetch.call_count, 5)
        self.assertFalse(report["forward_eligible"])
        self.assertFalse(report["market_values_persisted"])
        self.assertFalse(report["japan_forecast_blocked"])

    def test_partial_and_all_failed_keep_japan_unblocked(self):
        with patch.object(us, "_probe", side_effect=[
            "RECEIVED_UNVERIFIED", "TIMEOUT", "UNAVAILABLE", "STALE", "FETCH_ERROR"]):
            report = us.collect(DATE, fetcher="tests.test_optional_us_market:synthetic_fetcher",
                                execute=True)
        self.assertEqual(report["status"], "PARTIAL_DIAGNOSTIC")
        self.assertEqual((report["received_count"],report["missing_count"]),(1,4))
        self.assertEqual(report["symbols"]["MU"], "TIMEOUT")
        self.assertFalse(report["japan_forecast_blocked"])
        with patch.object(us, "_probe", return_value="FETCH_ERROR"):
            failed = us.collect(DATE, fetcher="tests.test_optional_us_market:synthetic_fetcher",
                                execute=True)
        self.assertEqual(failed["status"], "UNAVAILABLE")
        self.assertFalse(failed["japan_forecast_blocked"])

    def test_stale_and_future_sessions_not_mislabeled_current(self):
        self.assertEqual(us.validate_observation("NVDA",DATE,observation(session="2026-10-21"),NOW),"STALE")
        self.assertEqual(us.validate_observation("NVDA",DATE,observation(session="2026-10-23"),NOW),"INVALID")

    def test_null_nan_bool_negative_untrusted_future_are_invalid_or_unavailable(self):
        self.assertEqual(us.validate_observation("NVDA",DATE,None,NOW),"UNAVAILABLE")
        for bad in (float("nan"),float("inf"),0,-5,True,"154"):
            with self.subTest(bad=str(bad)):
                self.assertEqual(us.validate_observation("NVDA",DATE,observation(close=bad),NOW),"INVALID")
        for field, value in (("available_at","2026-10-24T00:00:00+00:00"),
                             ("available_at","2026-10-22T00:00:00"),
                             ("symbol","MU"),("currency","JPY"),("source","")):
            with self.subTest(field=field,value=value):
                self.assertEqual(us.validate_observation("NVDA",DATE,observation(**{field:value}),NOW),"INVALID")
        self.assertEqual(us.validate_observation("NVDA",DATE,observation(),NOW),"RECEIVED_UNVERIFIED")

    def test_api_timeout_and_crash_are_sanitized(self):
        with patch.object(us.subprocess,"run",side_effect=subprocess.TimeoutExpired(["secret"],2)):
            self.assertEqual(us._probe("test.module:fetch","NVDA",DATE,2),"TIMEOUT")
        with patch.object(us.subprocess,"run",side_effect=OSError("SECRET_KEY_TEXT")):
            self.assertEqual(us._probe("test.module:fetch","NVDA",DATE,2),"FETCH_ERROR")
        with patch.object(us.subprocess,"run",return_value=subprocess.CompletedProcess(
                ["worker"],1,b"token secret raw OHLCV",b"PRIVATE")):
            self.assertEqual(us._probe("test.module:fetch","NVDA",DATE,2),"FETCH_ERROR")

    def test_worker_isolated_real_subprocess_uses_only_synthetic_test(self):
        state=us._probe("tests.test_optional_us_market:synthetic_fetcher","NVDA",DATE,5)
        self.assertEqual(state,"RECEIVED_UNVERIFIED")
        state=us._probe("tests.test_optional_us_market:failing_fetcher","NVDA",DATE,5)
        self.assertEqual(state,"FETCH_ERROR")

    def test_worker_output_cannot_become_raw_or_secret(self):
        malicious = subprocess.CompletedProcess([],0,b'{"state":"RECEIVED_UNVERIFIED","token":"SECRET"}',b"")
        with patch.object(us.subprocess,"run",return_value=malicious):
            self.assertEqual(us._probe("x:y","NVDA",DATE,2),"FETCH_ERROR")
        too_large=subprocess.CompletedProcess([],0,b"x"*300,b"")
        with patch.object(us.subprocess,"run",return_value=too_large):
            self.assertEqual(us._probe("x:y","NVDA",DATE,2),"FETCH_ERROR")

    def test_missing_cli_never_imports_provider_and_returns_zero(self):
        stream=io.StringIO()
        with patch.object(us,"_probe",side_effect=AssertionError("must not fetch")),\
                contextlib.redirect_stdout(stream):
            result=us.main(["--expected-us-session",DATE])
        self.assertEqual(result,0)
        report=json.loads(stream.getvalue())
        self.assertEqual(report["status"],"NOT_CONFIGURED")
        self.assertNotIn("close",stream.getvalue())

    def test_invalid_arguments_are_configuration_errors_not_japan_stops(self):
        for option in ({"timeout":0},{"timeout":31},{"fetcher":"bad module:$"},
                       {"expected_session":"tomorrow"}):
            with self.subTest(option=option),self.assertRaises(ValueError):
                us.collect(**option)

    def test_official_and_scanner_frozen_models_do_not_require_us(self):
        project = Path(__file__).resolve().parents[1]
        models=json.loads((project/"config/model_registry.json").read_bytes())["models"]
        self.assertTrue(models)
        for model in models:
            self.assertFalse(any("US_" in name or name in ("US_MARKET","NVDA","NASDAQ")
                                 for name in model["required_inputs"]))
        scanner=(project/"research/scanner/forward_shadow/README.md").read_text(encoding="utf-8")
        self.assertIn("US・Sector",scanner)
        self.assertIn("08:15",scanner)


if __name__ == "__main__":
    unittest.main()
