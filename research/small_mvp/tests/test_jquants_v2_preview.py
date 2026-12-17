import copy
import unittest
from unittest.mock import patch

from research.small_mvp.jquants_v2_preview import NOTICE, preview


class PreviewTests(unittest.TestCase):
    def setUp(self):
        self.row = dict(Code="12340", Date="2024-01-04", O=100, H=110,
                        L=90, C=105, Vo=1000, AdjFactor=1, ExRT="synthetic")
        self.evidence = {
            "rights_verified": True, "storage_use_rights": "synthetic:rights",
            "bars": {("12340", "2024-01-04"): {
                "raw_price": "independent:price", "tick": "independent:tick",
                "split_coverage": "independent:events", "exrt": "independent:exrt",
                "exrt_value": "synthetic"}},
        }

    def run_preview(self, rows=None, evidence=None):
        return preview([self.row] if rows is None else rows,
                       allowed_tickers={"12340", "56780"},
                       evidence=self.evidence if evidence is None else evidence)

    def test_clean_candidate_is_pure_and_never_verified(self):
        before = copy.deepcopy((self.row, self.evidence))
        with patch("builtins.open", side_effect=AssertionError("I/O")), \
                patch("socket.socket", side_effect=AssertionError("network")):
            result = self.run_preview()
        self.assertEqual(result["reason_codes"], [])
        self.assertEqual(result["notice"], NOTICE)
        for flag in ("rights_verified", "pit_verified", "live_forward_eligible"):
            self.assertIs(result[flag], False)
        self.assertEqual((self.row, self.evidence), before)

    def test_duplicates_are_per_ticker_and_date(self):
        self.assertIn("DUPLICATE_CODE_DATE",
                      self.run_preview([self.row, dict(self.row)])["reason_codes"])
        other = dict(self.row, Code="56780")
        self.assertNotIn("DUPLICATE_CODE_DATE",
                         self.run_preview([self.row, other])["reason_codes"])

    def test_raw_invalid_never_filled_from_adjusted_fields(self):
        for field in ("O", "H", "L", "C", "Vo"):
            for value in (None, "", "NaN", "Infinity", -1, True, [], "1e999999"):
                with self.subTest(field=field, value=value):
                    row = dict(self.row, **{field: value, "Adj" + field: 100})
                    self.assertIn("RAW_MISSING_OR_INVALID",
                                  self.run_preview([row])["reason_codes"])
        row = dict(self.row)
        del row["O"]
        row["AdjO"] = 100
        self.assertIn("RAW_MISSING_OR_INVALID", self.run_preview([row])["reason_codes"])

    def test_ticker_and_date_rejected_without_normalization(self):
        for code in ("1234", "99990", None, []):
            self.assertIn("INELIGIBLE_TICKER",
                          self.run_preview([dict(self.row, Code=code)])["reason_codes"])
        for session in ("2024-02-30", "2024-1-04", None):
            self.assertIn("INVALID_DATE",
                          self.run_preview([dict(self.row, Date=session)])["reason_codes"])

    def test_ohlc_zero_volume_and_factor_diagnostics(self):
        result = self.run_preview([dict(self.row, H=99, Vo=0, AdjFactor=0.5)])
        self.assertTrue({"OHLC_INCONSISTENT", "ZERO_VOLUME", "ADJ_FACTOR_NOT_ONE"}
                        <= set(result["reason_codes"]))
        for factor in (None, 0, "NaN"):
            self.assertIn("ADJ_FACTOR_MISSING_OR_INVALID", self.run_preview(
                [dict(self.row, AdjFactor=factor)])["reason_codes"])

    def test_independent_evidence_required_even_with_factor_one(self):
        result = self.run_preview(evidence={})
        self.assertEqual(set(result["reason_codes"]), {
            "STORAGE_USE_RIGHTS_UNCONFIRMED", "EXRT_UNCONFIRMED",
            "RAW_PRICE_EVIDENCE_MISSING", "TICK_EVIDENCE_MISSING",
            "SPLIT_EVIDENCE_MISSING"})
        evidence = copy.deepcopy(self.evidence)
        evidence["bars"] = {("12340", "2024-01-05"):
                            self.evidence["bars"][("12340", "2024-01-04")]}
        self.assertIn("SPLIT_EVIDENCE_MISSING",
                      self.run_preview(evidence=evidence)["reason_codes"])
        for rights in (False, 1, "true"):
            self.assertIn("STORAGE_USE_RIGHTS_UNCONFIRMED", self.run_preview(
                evidence=dict(self.evidence, rights_verified=rights))["reason_codes"])

    def test_exrt_missing_or_different_is_unconfirmed(self):
        for value in (None, "", False, "unknown"):
            self.assertIn("EXRT_UNCONFIRMED",
                          self.run_preview([dict(self.row, ExRT=value)])["reason_codes"])

    def test_null_exrt_requires_explicit_independent_no_exright_evidence(self):
        evidence = copy.deepcopy(self.evidence)
        bar = evidence['bars'][(self.row['Code'], self.row['Date'])]
        bar['exrt_value'] = None
        result = self.run_preview([dict(self.row, ExRT=None)], evidence=evidence)
        self.assertNotIn('EXRT_UNCONFIRMED', result['reason_codes'])
        self.assertFalse(result['pit_verified'])
        self.assertFalse(result['rights_verified'])
        self.assertFalse(result['live_forward_eligible'])
        for field in ('exrt', 'exrt_value'):
            missing = copy.deepcopy(evidence)
            del missing['bars'][(self.row['Code'], self.row['Date'])][field]
            self.assertIn('EXRT_UNCONFIRMED', self.run_preview(
                [dict(self.row, ExRT=None)], evidence=missing)['reason_codes'])
        row = dict(self.row)
        del row['ExRT']
        self.assertIn('EXRT_UNCONFIRMED', self.run_preview([row], evidence=evidence)['reason_codes'])

    def test_empty_malformed_and_bulk_samples(self):
        for rows in ([], None, iter([self.row])):
            self.assertIn("INVALID_OR_EMPTY_ROWS", preview(
                rows, allowed_tickers={"12340"}, evidence={})["reason_codes"])
        self.assertIn("INVALID_ROW", self.run_preview([None])["reason_codes"])
        self.assertIn("PREVIEW_LIMIT_EXCEEDED",
                      self.run_preview([self.row] * 1001)["reason_codes"])
