"""Synthetic code sets only; no provider connection or output files."""

import copy
import unittest
from unittest.mock import patch

from research.scanner import jquants_v2_candidate as candidate
from research.scanner import jquants_v2_coverage as coverage
from research.scanner.jquants_v2_coverage import diagnose_coverage
from research.scanner.test_jquants_v2_candidate import page, row

DAY = "2030-01-04"
TERMINAL = "SUPPLIED_CHAIN_VALIDATED_TERMINAL_CLAIM_ONLY"


class CoverageTests(unittest.TestCase):
    def check(self, codes, expected=None, **kwargs):
        result = diagnose_coverage(DAY, codes, expected, **kwargs)
        for flag in ("forward_eligible", "production_certified", "universe_complete_verified"):
            self.assertIs(result[flag], False)
        return result

    def test_same_count_can_hide_missing_and_extra(self):
        r = self.check(["186A0", "13010"], ["186A0", "186A"], expected_session=DAY)
        self.assertEqual(r["missing_codes"], ["186A"])
        self.assertEqual(r["extra_codes"], ["13010"])
        self.assertEqual(r["unconfirmed_codes"], [])

    def test_duplicates_in_both_lists_are_preserved_as_diagnostics(self):
        r = self.check(["186A0"] * 2, ["186A0"] * 2, expected_session=DAY)
        self.assertEqual(r["duplicate_candidate_codes"], ["186A0"])
        self.assertEqual(r["duplicate_expected_codes"], ["186A0"])
        self.assertIn("DUPLICATE_EXPECTED_CODES", r["problems"])

    def test_unknown_expected_never_means_no_missing(self):
        r = self.check(["186A0"])
        self.assertIsNone(r["missing_codes"])
        self.assertIsNone(r["extra_codes"])
        self.assertEqual(r["unconfirmed_codes"], ["186A0"])
        self.assertIn("EXPECTED_SET_UNKNOWN", r["problems"])

    def test_wrong_or_unknown_expected_session_is_unconfirmed(self):
        for day in (None, "2030-01-03"):
            r = self.check(["186A0"], ["186A0"], expected_session=day)
            self.assertIsNone(r["missing_codes"])
            self.assertEqual(r["unconfirmed_codes"], ["186A0"])
            self.assertIn("EXPECTED_SESSION_UNCONFIRMED", r["problems"])

    def test_empty_expected_is_explicit_but_never_certifies(self):
        r = self.check([], [], expected_session=DAY, calendar_sessions=[])
        self.assertEqual(r["missing_codes"], [])
        self.assertIn("EXPECTED_SET_EMPTY", r["problems"])
        self.assertEqual(r["calendar_status"], "SESSION_ABSENT")
        r = self.check([], ["186A0"], expected_session=DAY)
        self.assertEqual(r["missing_codes"], ["186A0"])

    def test_calendar_unknown_absent_and_present(self):
        for calendar, status in ((None, "UNKNOWN"), ([], "SESSION_ABSENT"),
                                 ([DAY], "SUPPLIED_SESSION_PRESENT")):
            self.assertEqual(self.check([], calendar_sessions=calendar)["calendar_status"], status)

    def test_empty_expected_is_reported_even_when_session_is_unconfirmed(self):
        for day in (None, "2030-01-03"):
            with self.subTest(expected_session=day):
                r = self.check(["186A0"], [], expected_session=day)
                self.assertIn("EXPECTED_SET_EMPTY", r["problems"])
                self.assertIn("EXPECTED_SESSION_UNCONFIRMED", r["problems"])
                self.assertIsNone(r["missing_codes"])
                self.assertIsNone(r["extra_codes"])
                self.assertEqual(r["unconfirmed_codes"], ["186A0"])
        self.assertNotIn("EXPECTED_SET_EMPTY", self.check([])["problems"])

    def test_page_missing_rejected_unknown_and_terminal_claim_differ(self):
        for status, reason in (("MISSING", "PAGE_MISSING"),
                               ("REJECTED", "PAGE_PARSE_REJECTED"),
                               ("UNKNOWN", "PAGE_EVIDENCE_UNKNOWN"),
                               (TERMINAL, "PAGE_TERMINAL_CLAIM_ONLY")):
            r = self.check([], page_status=status)
            self.assertIn(reason, r["problems"])
            self.assertEqual(r["page_status"], status)

    def test_complete_declarations_remain_unverified_and_pure(self):
        codes, calendar = ["186A0", "186A"], [DAY]
        before = copy.deepcopy((codes, calendar))
        kwargs = dict(expected_session=DAY, calendar_sessions=calendar, page_status=TERMINAL,
                      retrieved_at="2030-01-07T08:00:00+09:00")
        with patch("builtins.open", side_effect=AssertionError("file I/O")), \
                patch("socket.socket", side_effect=AssertionError("network I/O")), \
                patch("subprocess.Popen", side_effect=AssertionError("process I/O")):
            r = self.check(codes, codes, **kwargs)
            self.assertEqual(r, self.check(codes, codes, **kwargs))
        self.assertEqual((codes, calendar), before)
        self.assertEqual(r["status"], "DIAGNOSTIC_ONLY")
        self.assertEqual(r["missing_codes"], [])
        self.assertEqual(r["extra_codes"], [])
        self.assertEqual(r["retrieval_evidence_status"], "SUPPLIED_TIMESTAMP_ONLY")
        self.assertIn("INDEPENDENT_EVIDENCE_NOT_AUTHENTICATED", r["problems"])
        self.assertIn("RETRIEVAL_TIME_EVIDENCE_UNKNOWN", self.check([])["problems"])

    def test_existing_parser_terminal_does_not_prove_coverage(self):
        parsed = candidate.normalize_daily_pages(DAY, [
            {"request_pagination_key": None, "response": {"data": []}}])
        r = self.check([b["ticker"] for b in parsed["bars"]], ["186A0"],
                       expected_session=DAY, page_status=parsed["pagination_status"])
        self.assertEqual(r["missing_codes"], ["186A0"])
        with self.assertRaisesRegex(candidate.CandidateError, "MISSING_CONTINUATION_PAGE"):
            candidate.normalize_daily_pages(DAY, [
                {"request_pagination_key": None,
                 "response": {"data": [], "pagination_key": "p2"}}])
        # A rejected parse supplies no successful candidate set; unknown is not [].
        self.assertIn("PAGE_MISSING", self.check([], page_status="MISSING")["problems"])

    def test_invalid_input_is_closed_without_echo(self):
        for kwargs in ({"candidate_codes": "SECRET"}, {"candidate_codes": [True]},
                       {"candidate_codes": ["186a"]}, {"expected_codes": [1]},
                       {"expected_codes": ("186A",)}, {"expected_session": "2030-02-30"},
                       {"calendar_sessions": [DAY, DAY]}, {"calendar_sessions": [None]},
                       {"calendar_sessions": [DAY, "2030-01-03"]},
                       {"page_status": "COMPLETE"}, {"page_status": []},
                       {"retrieved_at": "2030-01-07T08:00:00"},
                       {"retrieved_at": "SECRET"}):
            with self.subTest(kwargs=kwargs):
                args = {"candidate_codes": [], **kwargs}
                r = self.check(args.pop("candidate_codes"), args.pop("expected_codes", None),
                               **args)
                self.assertEqual(r["status"], "INVALID_INPUT")
                self.assertEqual(r["problems"], ["INVALID_INPUT"])
                self.assertNotIn("SECRET", str(r))
        with patch.object(candidate, "MAX_ROWS", 1):
            self.assertEqual(self.check(["186A", "186A0"])["status"], "INVALID_INPUT")
        r = diagnose_coverage("2030-02-30", [])
        self.assertEqual(r["status"], "INVALID_INPUT")
        self.assertIs(r["forward_eligible"], False)
        self.assertIs(r["production_certified"], False)


class PageCoverageJoinTests(unittest.TestCase):
    def join(self, pages, expected=None, **kwargs):
        result = coverage.normalize_and_diagnose_coverage(DAY, pages, expected, **kwargs)
        self.assertEqual(result["candidate"]["status"], "CANDIDATE")
        self.assertEqual(result["coverage"]["status"], "DIAGNOSTIC_ONLY")
        for part in result.values():
            self.assertIs(part["forward_eligible"], False)
            self.assertIs(part["universe_complete_verified"], False)
        self.assertIs(result["coverage"]["production_certified"], False)
        return result

    def test_500_codes_two_pages_use_each_existing_function_once(self):
        codes = [str(10000 + i) for i in range(500)]
        rows = [row(code) for code in codes]
        pages = [page(rows[:250], next_key="p2"), page(rows[250:], request="p2")]
        with patch.object(candidate, "normalize_daily_pages",
                          wraps=candidate.normalize_daily_pages) as parser, \
                patch.object(coverage, "diagnose_coverage",
                             wraps=coverage.diagnose_coverage) as diagnosis:
            result = self.join(pages, codes, expected_session=DAY, calendar_sessions=[DAY])
        parser.assert_called_once_with(DAY, pages)
        diagnosis.assert_called_once_with(
            DAY, codes, codes, expected_session=DAY, calendar_sessions=[DAY],
            page_status=TERMINAL, retrieved_at=None)
        self.assertEqual(result["candidate"]["row_count"], 500)
        self.assertEqual(result["coverage"]["missing_codes"], [])
        self.assertEqual(result["coverage"]["extra_codes"], [])

    def test_same_count_mismatch_and_native_code_identity(self):
        r = self.join([page([row("186A0"), row("13010")])], ["186A0", "186A"],
                      expected_session=DAY)["coverage"]
        self.assertEqual(r["missing_codes"], ["186A"])
        self.assertEqual(r["extra_codes"], ["13010"])

    def test_page_rejections_never_reach_set_diagnosis(self):
        cases = [
            ([page(next_key="p2")], "MISSING_CONTINUATION_PAGE"),
            ([page(next_key="p2"), page([], request="wrong")], "PAGE_KEY_MISSING_OR_MISMATCH"),
            ([page(), page([], request="p2")], "PREMATURE_TERMINAL_PAGE"),
            ([page(next_key="p2"), page([], request="p2", next_key="p2")],
             "DUPLICATE_OR_CYCLIC_PAGE"),
            ([page(next_key="p2"), page(request="p2")], "DUPLICATE_CODE_DATE"),
            ([page([row(Date="2030-01-03")])], "ROW_DATE_MISMATCH"),
            ([], "PAGE_COUNT_LIMIT"),
            ([page([row("SECRET!")])], "INVALID_CODE"),
        ]
        for pages, reason in cases:
            with self.subTest(reason=reason), \
                    patch.object(coverage, "diagnose_coverage") as diagnosis:
                with self.assertRaisesRegex(candidate.CandidateError, "^" + reason + "$"):
                    self.join(pages, ["186A0"], expected_session=DAY)
                diagnosis.assert_not_called()

    def test_unknown_empty_wrong_date_and_duplicate_expectations(self):
        for expected, day, reason in (
                (None, DAY, "EXPECTED_SET_UNKNOWN"),
                ([], None, "EXPECTED_SET_EMPTY"),
                (["186A0"], "2030-01-03", "EXPECTED_SESSION_UNCONFIRMED"),
                (["186A0"] * 2, DAY, "DUPLICATE_EXPECTED_CODES")):
            with self.subTest(expected=expected, day=day):
                r = self.join([page()], expected, expected_session=day)["coverage"]
                self.assertIn(reason, r["problems"])
                if expected is None or day != DAY:
                    self.assertIsNone(r["missing_codes"])
        r = self.join([page([])], ["186A0"], expected_session=DAY)["coverage"]
        self.assertEqual(r["missing_codes"], ["186A0"])
        r = self.join([page([])], [], expected_session=DAY)["coverage"]
        self.assertIn("EXPECTED_SET_EMPTY", r["problems"])

    def test_malformed_evidence_returns_no_partial_result_or_input_echo(self):
        for kwargs in ({"expected_codes": "SECRET"}, {"expected_codes": [True]},
                       {"expected_session": "2030-02-30"},
                       {"calendar_sessions": [DAY, DAY]},
                       {"calendar_sessions": "SECRET"},
                       {"retrieved_at": "SECRET"},
                       {"retrieved_at": "2030-01-07T08:00:00"}):
            with self.subTest(kwargs=kwargs):
                with self.assertRaisesRegex(ValueError, "^INVALID_COVERAGE_INPUT$"):
                    coverage.normalize_and_diagnose_coverage(DAY, [page()], **kwargs)
        with patch.object(candidate, "MAX_ROWS", 1):
            with self.assertRaisesRegex(ValueError, "^INVALID_COVERAGE_INPUT$"):
                self.join([page()], ["186A0", "186A"])

    def test_matching_codes_preserve_unusable_raw_diagnosis(self):
        r = self.join([page([row(O=None, Vo=0)])], ["186A0"], expected_session=DAY)
        self.assertEqual(r["coverage"]["missing_codes"], [])
        self.assertFalse(r["candidate"]["bars"][0]["raw_ohlcv_usable"])
        self.assertIsNone(r["candidate"]["bars"][0]["open"])

    def test_pure_deterministic_inputs_and_independent_result(self):
        pages, codes, calendar = [page()], ["186A0"], [DAY]
        before = copy.deepcopy((pages, codes, calendar))
        kwargs = dict(expected_session=DAY, calendar_sessions=calendar,
                      retrieved_at="2030-01-07T08:00:00+09:00")
        with patch("builtins.open", side_effect=AssertionError("file I/O")), \
                patch("socket.socket", side_effect=AssertionError("network I/O")), \
                patch("subprocess.Popen", side_effect=AssertionError("process I/O")):
            r = self.join(pages, codes, **kwargs)
            self.assertEqual(r, self.join(pages, codes, **kwargs))
        self.assertEqual(r["coverage"]["retrieval_evidence_status"], "SUPPLIED_TIMESTAMP_ONLY")
        r["candidate"]["bars"][0]["open"] = 1
        r["coverage"]["missing_codes"].append("99990")
        self.assertEqual((pages, codes, calendar), before)

    def test_caller_cannot_override_parsed_codes_or_page_status(self):
        for override in ({"page_status": TERMINAL}, {"candidate_codes": []}):
            with self.subTest(override=override), self.assertRaises(TypeError):
                self.join([page()], **override)


if __name__ == "__main__":
    unittest.main()
