"""外部営業日情報・実データを使わない合成入力テスト。"""

import copy
import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from research.scanner.rss_calendar_gate import evaluate_calendar_gate


# 合成の宣言列。日本の実営業日としての真正性・完全性は主張しない。
SESSIONS = [
    f"2025-{month:02d}-{day:02d}"
    for month in range(1, 6) for day in range(1, 15)
]


class CalendarGateTests(unittest.TestCase):
    def setUp(self):
        self.sessions = SESSIONS.copy()
        self.rows = [dict(date=d, open=100, high=110, low=90, close=105,
                          volume=1000) for d in self.sessions]
        self.last = self.sessions[-1]

    def evaluate(self):
        result = evaluate_calendar_gate(self.rows, self.sessions, self.last)
        self.assertIs(result["forward_eligible"], False)
        self.assertIs(result["production_certified"], False)
        for count in result["counts"].values():
            self.assertIs(type(count), int)
            self.assertGreaterEqual(count, 0)
            self.assertLessEqual(count, max(len(self.rows), len(self.sessions)))
        return result

    def rejects(self, code):
        result = self.evaluate()
        self.assertIn(result["status"], ("FAIL", "INVALID_INPUT"))
        self.assertIn(code, result["reason_codes"])
        return result

    def test_success_70(self):
        result = self.evaluate()
        self.assertEqual(result["status"], "SYNTHETIC_CHECK_PASS")
        self.assertEqual(result["reason_codes"], [])
        self.assertTrue(result["last_date_matches"])
        self.assertTrue(result["dates_match_calendar"])
        self.assertEqual(result["counts"]["row_count"], 70)
        for key in ("calendar_verified", "calendar_completeness_verified",
                    "raw_basis_verified", "pit_verified"):
            self.assertIs(result[key], False)
        for key in ("price_basis", "volume_basis", "license_status"):
            self.assertEqual(result[key], "UNKNOWN")

    def test_missing_session(self):
        del self.rows[10]
        result = self.rejects("MISSING_SESSION")
        self.assertEqual(result["counts"]["missing_session_count"], 1)
        self.assertIn("ROW_COUNT_NOT_70", result["reason_codes"])

    def test_swapped_dates(self):
        self.rows[10], self.rows[11] = self.rows[11], self.rows[10]
        self.rejects("DATE_ORDER_INVALID")

    def test_duplicate_hides_missing_session_in_70_rows(self):
        self.rows[10] = self.rows[11].copy()
        result = self.rejects("DUPLICATE_DATE")
        self.assertIn("MISSING_SESSION", result["reason_codes"])
        self.assertEqual(result["counts"]["row_count"], 70)

    def test_unique_70_rows_with_missing_session(self):
        self.rows[10]["date"] = "2025-01-20"
        result = self.rejects("MISSING_SESSION")
        self.assertIn("UNEXPECTED_SESSION", result["reason_codes"])
        self.assertEqual(result["counts"]["duplicate_date_count"], 0)

    def test_zero_volume_valid(self):
        self.rows[0]["volume"] = 0
        result = self.evaluate()
        self.assertEqual(result["status"], "SYNTHETIC_CHECK_PASS")
        self.assertEqual(result["counts"]["zero_volume_count"], 1)

    def test_invalid_volume(self):
        for value in (-1, 1.0, 1.5, True, "1000", None, float("nan"), float("inf")):
            with self.subTest(kind=type(value).__name__):
                self.rows[0]["volume"] = value
                self.rejects("INVALID_VOLUME")

    def test_invalid_ohlc(self):
        for key in ("open", "high", "low", "close"):
            for value in (float("nan"), float("inf"), float("-inf"), 0, -1, True, "100", None):
                with self.subTest(field=key, kind=type(value).__name__):
                    saved = self.rows[0][key]
                    self.rows[0][key] = value
                    self.rejects("INVALID_OHLC")
                    self.rows[0][key] = saved

    def test_inconsistent_ohlc(self):
        for values in ((100, 99, 90, 95), (100, 104, 90, 105),
                       (100, 110, 101, 105), (100, 110, 96, 95),
                       (100, 90, 110, 100)):
            self.rows[0].update(zip(("open", "high", "low", "close"), values))
            self.rejects("INCONSISTENT_OHLC")

    def test_flat_prices_and_large_integers(self):
        for key in ("open", "high", "low", "close", "volume"):
            self.rows[0][key] = 10 ** 400
        self.assertEqual(self.evaluate()["status"], "SYNTHETIC_CHECK_PASS")

    def test_duplicate_calendar(self):
        self.sessions[10] = self.sessions[11]
        self.rejects("DUPLICATE_CALENDAR_DATE")

    def test_unordered_calendar(self):
        self.sessions.reverse()
        self.rejects("CALENDAR_ORDER_INVALID")

    def test_expected_previous_session_mismatch(self):
        self.last = "2025-05-15"
        result = self.rejects("LAST_DATE_MISMATCH")
        self.assertFalse(result["last_date_matches"])
        self.assertFalse(result["calendar_last_date_matches"])

    def test_future_dates_in_rows_and_calendar(self):
        self.last = self.sessions[-2]
        result = self.rejects("FUTURE_DATE")
        self.assertIn("FUTURE_CALENDAR_DATE", result["reason_codes"])
        self.assertEqual(result["counts"]["future_row_count"], 1)

    def test_72_rows_not_truncated_or_deduplicated(self):
        self.rows.extend(copy.deepcopy(self.rows[-2:]))
        result = self.rejects("ROW_COUNT_NOT_70")
        self.assertEqual(result["counts"]["row_count"], 72)
        self.assertEqual(result["counts"]["duplicate_date_count"], 2)

    def test_72_matching_rows_and_calendar_fail(self):
        for d in ("2025-05-15", "2025-05-16"):
            self.sessions.append(d)
            self.rows.append(dict(self.rows[-1], date=d))
        self.last = self.sessions[-1]
        result = self.rejects("CALENDAR_COUNT_NOT_70")
        self.assertIn("ROW_COUNT_NOT_70", result["reason_codes"])

    def test_invalid_date_formats(self):
        for value in ("2025-1-01", "20250101", "2025-02-30", "2025-01-01T00:00:00",
                      "２０２５-０１-０１", "0000-01-01", None, [], True):
            self.rows[0]["date"] = value
            self.rejects("INVALID_DATE")

    def test_invalid_calendar_date(self):
        self.sessions[0] = "2025-02-30"
        self.rejects("INVALID_CALENDAR_DATE")

    def test_invalid_expected_date(self):
        self.last = "2025-02-30"
        self.rejects("INVALID_EXPECTED_LAST_SESSION")

    def test_empty_inputs(self):
        self.rows.clear()
        self.sessions.clear()
        result = self.rejects("ROW_COUNT_NOT_70")
        self.assertFalse(result["last_date_matches"])

    def test_invalid_schema_safe_return(self):
        cases = ((None, self.sessions, self.last), (self.rows, (), self.last),
                 (self.rows, [None], self.last), ([None], self.sessions, self.last),
                 ([{}], self.sessions, self.last), (self.rows, self.sessions, None),
                 ([dict(self.rows[0], ticker="SECRET_SYMBOL")], self.sessions, self.last))
        for args in cases:
            result = evaluate_calendar_gate(*args)
            self.assertEqual(result["status"], "INVALID_INPUT")
            self.assertEqual(result["reason_codes"], ["INVALID_SCHEMA"])
            self.assertNotIn("SECRET_SYMBOL", json.dumps(result))

    def test_pure_deterministic_no_io_or_output(self):
        before = copy.deepcopy((self.rows, self.sessions))
        output = io.StringIO()
        with patch("builtins.open", side_effect=AssertionError("IO_FORBIDDEN")), \
                redirect_stdout(output), redirect_stderr(output):
            first = self.evaluate()
            second = self.evaluate()
        self.assertEqual(first, second)
        self.assertEqual(before, (self.rows, self.sessions))
        self.assertEqual(output.getvalue(), "")
        serialized = json.dumps(first)
        self.assertNotIn(self.last, serialized)
        self.assertNotIn('"open"', serialized)
        self.assertNotIn("1000", serialized)

    def test_failure_does_not_reflect_raw_values(self):
        self.rows[0]["date"] = "SECRET_DATE"
        self.rows[0]["open"] = "SECRET_PRICE"
        self.rows[0]["volume"] = "SECRET_VOLUME"
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            result = self.rejects("INVALID_DATE")
        self.assertNotIn("SECRET", json.dumps(result))
        self.assertEqual(output.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
