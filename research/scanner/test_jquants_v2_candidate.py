"""Synthetic decoded JSON only; no market data, credentials or file output."""

import copy
import json
import unittest
from unittest.mock import patch

from research.scanner import jquants_v2_candidate as candidate

DAY = "2030-01-04"


def row(code="186A0", **changes):
    return {"Date": DAY, "Code": code, "O": 1000, "H": 1100, "L": 900,
            "C": 1050, "Vo": 10000, "Va": 10200000, "AdjFactor": 1,
            "ExRT": "SYNTHETIC_UNKNOWN", "AdjO": 7, "AdjH": 8,
            "AdjL": 6, "AdjC": 7, "AdjVo": 2, **changes}


def page(rows=None, request=None, next_key=None):
    return {"request_pagination_key": request,
            "response": {"data": [row()] if rows is None else rows,
                         "pagination_key": next_key}}


class CandidateTests(unittest.TestCase):
    def normalize(self, pages):
        result = candidate.normalize_daily_pages(DAY, pages)
        self.assertEqual(result["status"], "CANDIDATE")
        for field in ("price_basis_verified", "volume_basis_verified", "pit_verified",
                      "license_verified", "forward_eligible", "universe_complete_verified"):
            self.assertIs(result[field], False)
        for field in ("source_as_of", "available_at", "calendar", "point_in_time_universe"):
            self.assertIsNone(result[field])
        json.dumps(result, allow_nan=False)
        return result

    def rejected(self, pages, reason):
        with self.assertRaisesRegex(candidate.CandidateError, "^" + reason + "$"):
            candidate.normalize_daily_pages(DAY, pages)

    def test_normal_day_pure_deterministic_no_io_or_forward_imports(self):
        pages = json.loads(json.dumps([page()]))
        before = copy.deepcopy(pages)
        with patch("builtins.open", side_effect=AssertionError("file I/O")), \
                patch("socket.socket", side_effect=AssertionError("network I/O")), \
                patch("subprocess.Popen", side_effect=AssertionError("process I/O")):
            first = self.normalize(pages)
            self.assertEqual(first, self.normalize(pages))
        self.assertEqual(pages, before)
        bar = first["bars"][0]
        self.assertEqual([bar[k] for k in ("open", "high", "low", "close", "volume")],
                         [1000, 1100, 900, 1050, 10000])
        self.assertEqual(bar["trading_value"], 10200000)
        self.assertTrue(bar["raw_ohlcv_usable"])
        self.assertIsNone(bar["split"])
        first["bars"][0]["open"] = 1
        self.assertEqual(pages, before)

    def test_500_codes_in_split_pages(self):
        rows = [row(str(10000 + i)) for i in range(500)]
        result = self.normalize([page(rows[:250], next_key="synthetic-p2"),
                                 page(rows[250:], request="synthetic-p2")])
        self.assertEqual(result["row_count"], 500)
        self.assertEqual(result["page_count"], 2)

    def test_alphanumeric_codes_preserve_native_identity(self):
        codes = ["186A", "186A0", "1301", "13010"]
        result = self.normalize([page([row(code) for code in codes])])
        self.assertEqual([bar["ticker"] for bar in result["bars"]], codes)
        for bad in (1860, "186a", "１８６Ａ", "186A00", "186 A", ""):
            self.rejected([page([row(bad)])], "INVALID_CODE")

    def test_missing_page_or_request_key(self):
        self.rejected([page(next_key="p2")], "MISSING_CONTINUATION_PAGE")
        self.rejected([page(next_key="p2"), page(request=None)],
                      "PAGE_KEY_MISSING_OR_MISMATCH")
        broken = page()
        del broken["request_pagination_key"]
        self.rejected([broken], "PAGE_ENVELOPE_INVALID")
        first = page()
        del first["response"]["pagination_key"]
        self.rejected([first, page(request="p2")], "PREMATURE_TERMINAL_PAGE")
        self.normalize([first])  # Optional terminal field cannot prove completeness.

    def test_duplicate_page_and_cycles(self):
        first = page(next_key="p2")
        self.rejected([first, copy.deepcopy(first)], "PAGE_KEY_MISSING_OR_MISMATCH")
        self.rejected([first, page(request="p2", next_key="p2")],
                      "DUPLICATE_OR_CYCLIC_PAGE")
        self.rejected([first, page([row("186B")], "p2", "p3"),
                       page([], "p3", "p2")], "DUPLICATE_OR_CYCLIC_PAGE")

    def test_duplicate_code_date_across_pages(self):
        self.rejected([page([row(), row()])], "DUPLICATE_CODE_DATE")
        self.rejected([page(next_key="p2"), page(request="p2")], "DUPLICATE_CODE_DATE")

    def test_session_mismatch_and_invalid_date(self):
        self.rejected([page([row(Date="2030-01-03")])], "ROW_DATE_MISMATCH")
        for bad in ("2030-02-30", "20300104", None):
            with self.assertRaises(candidate.CandidateError):
                candidate.normalize_daily_pages(bad, [page()])

    def test_null_no_trade_never_infers_halt(self):
        bar = self.normalize([page([row(O=None, H=None, L=None, C=None, Vo=0, Va=0)])])["bars"][0]
        self.assertEqual(bar["trade_status"], "UNCONFIRMED_NO_TRADE")
        self.assertEqual(bar["halted"], "UNKNOWN")
        self.assertIn("O_NULL", bar["diagnostics"])
        self.assertFalse(bar["raw_ohlcv_usable"])
        self.assertIsNone(bar["open"])

    def test_partial_null_and_missing_reasons_differ(self):
        r = row(H=None)
        del r["O"]
        bar = self.normalize([page([r])])["bars"][0]
        self.assertIn("O_MISSING", bar["diagnostics"])
        self.assertIn("H_NULL", bar["diagnostics"])
        self.assertEqual(bar["trade_status"], "UNKNOWN")

    def test_ohlc_envelope(self):
        for changes in ({"H": 1001}, {"L": 1051}, {"H": 800}, {"L": 1200}):
            bar = self.normalize([page([row(**changes)])])["bars"][0]
            self.assertIn("OHLC_ENVELOPE_INVALID", bar["diagnostics"])
            self.assertFalse(bar["raw_ohlcv_usable"])

    def test_adjusted_only_never_fills_raw(self):
        r = row()
        for field in ("O", "H", "L", "C", "Vo"):
            del r[field]
        bar = self.normalize([page([r])])["bars"][0]
        for field in ("open", "high", "low", "close", "volume"):
            self.assertIsNone(bar[field])
        self.assertFalse(bar["raw_ohlcv_usable"])

    def test_nonfinite_negative_wrong_type_and_zero(self):
        for field, output in candidate._RAW.items():
            for value in (float("nan"), float("inf"), -1, "100", True, (1 << 1024) - 1):
                with self.subTest(field=field, value=value):
                    bar = self.normalize([page([row(**{field: value})])])["bars"][0]
                    self.assertIsNone(bar[output])
        bar = self.normalize([page([row(O=0, Vo=0)])])["bars"][0]
        self.assertIn("O_NON_POSITIVE", bar["diagnostics"])
        self.assertIn("ZERO_VOLUME", bar["diagnostics"])

    def test_native_factor_does_not_become_split_or_adjust_raw(self):
        for factor in (0.5, 1, 2, None, 0, -1, float("inf"), "0.5", True):
            bar = self.normalize([page([row(AdjFactor=factor)])])["bars"][0]
            self.assertEqual(bar["open"], 1000)
            self.assertEqual(bar["volume"], 10000)
            self.assertIsNone(bar["split"])
            if type(factor) in (int, float) and factor in (0.5, 1, 2):
                self.assertEqual(bar["adjustment_factor"], factor)
            else:
                self.assertIsNone(bar["adjustment_factor"])

    def test_exrt_is_opaque_and_not_an_event_certificate(self):
        for value in ("SYNTHETIC_SPLIT", 1, False, None, {"split": 2}, float("nan")):
            bar = self.normalize([page([row(ExRT=value)])])["bars"][0]
            self.assertIsNone(bar["split"])
            self.assertEqual(bar["halted"], "UNKNOWN")
            if type(value) is dict or type(value) is float:
                self.assertIsNone(bar["ex_rights_native"])
                self.assertIn("ExRT_INVALID_SCALAR", bar["diagnostics"])

    def test_trading_value_diagnosed_never_used_as_volume(self):
        for changes, reason in (({"Va": 1}, "TRADING_VALUE_OUTSIDE_RAW_RANGE"),
                                ({"Va": None}, "Va_NULL"),
                                ({"Vo": 0}, "VALUE_WITH_ZERO_VOLUME"),
                                ({"Vo": 0.5}, "VOLUME_UNIT_UNVERIFIED_FRACTIONAL")):
            bar = self.normalize([page([row(**changes)])])["bars"][0]
            self.assertIn(reason, bar["diagnostics"])
            self.assertEqual(bar["volume"], changes.get("Vo", 10000))

    def test_huge_data_rejected_before_row_processing(self):
        self.rejected([page([row()] * (candidate.MAX_PAGE_ROWS + 1))], "PAGE_ROW_LIMIT")
        self.rejected([page()] * (candidate.MAX_PAGES + 1), "PAGE_COUNT_LIMIT")
        self.rejected([page([row(extra="x" * (candidate.MAX_STRING + 1))])], "STRING_LIMIT")
        pages = [page([row()] * 5000, next_key="p2"),
                 page([row()] * 5000, "p2", "p3"), page([row()], "p3")]
        # Lower byte budget tests use full synthetic content, no files.
        with patch.object(candidate, "MAX_ROWS", 4999):
            self.rejected(pages, "TOTAL_ROW_LIMIT")
        with patch.object(candidate, "MAX_PAGE_BYTES", 32):
            self.rejected([page()], "PAGE_BYTE_LIMIT")
        with patch.object(candidate, "MAX_TOTAL_BYTES", 32):
            self.rejected([page()], "TOTAL_BYTE_LIMIT")
        with patch.object(candidate, "MAX_NODES", 2):
            self.rejected([page()], "INPUT_COMPLEXITY_LIMIT")

    def test_nested_hostile_input_and_invalid_structure(self):
        nested = []
        nested.append(nested)
        self.rejected([page([row(extra=nested)])], "INPUT_COMPLEXITY_LIMIT")
        for pages, reason in (([], "PAGE_COUNT_LIMIT"),
                              ([page(next_key="")], "INVALID_PAGINATION_KEY"),
                              ([page([None])], "ROW_OBJECT_REQUIRED"),
                              ([page([row(extra=object())])], "NOT_DECODED_JSON")):
            self.rejected(pages, reason)

    def test_empty_terminal_is_candidate_not_universe_proof(self):
        result = self.normalize([page([])])
        self.assertEqual(result["row_count"], 0)
        self.assertEqual(result["bars"], [])


if __name__ == "__main__":
    unittest.main()
