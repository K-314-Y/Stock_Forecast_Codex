"""Synthetic fake-API budget tests. No network calls and no financial data."""
from dataclasses import replace
from datetime import timedelta
from types import ModuleType, SimpleNamespace
from unittest.mock import patch
import sys
import unittest

from news_budget_benchmark import benchmark, fixtures, ISSUERS, TOPIC_BASE, LOCK
from news_budget_router import classify_batch, shortlist
from news_vector_router import NewsCandidate
from news_jev_adapter import MODEL, KINDS, TONES


class FakeQuestion:
    def __init__(self, **kwargs):
        self.kwargs = kwargs


def sdk_stub():
    m = ModuleType("typesafe_sdk")
    m.Choice = m.Score = m.Noul = FakeQuestion
    return m


def choice(label, names):
    return dict(choice=label, confidence=.95,
                probabilities={x: float(x == label) for x in names})


class MockJev:
    def __init__(self, *, token_usage=True, drop=False):
        self.calls = 0
        self.token_usage = token_usage
        self.drop = drop

    def system_one(self, *, state, questions, model):
        self.calls += 1
        k = "other" if self.drop else "guidance_revision"
        a = {
            "event_type": choice(k, KINDS),
            "tone": choice("unknown", TONES),
            "importance": dict(score=.2 if self.drop else 3.3, confidence=.95),
            "issuer_relevance": dict(noul=.78 if self.drop else .95),
        }
        obj = dict(answers=a, model=MODEL)
        if self.token_usage:
            obj["usage"] = dict(input_tokens=600, output_tokens=150)
        return SimpleNamespace(**obj)


TOPICS = {issuer: [TOPIC_BASE] for issuer in ISSUERS}


class CrossBudgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rows = [x.candidate for x in fixtures()]

    def classify(self, *, strategy="guarded", max_calls=60,
                 client=None, allow=True, candidates=None):
        current = client or MockJev()
        with patch.dict(sys.modules, {"typesafe_sdk": sdk_stub()}):
            r = classify_batch(candidates if candidates is not None else self.rows,
                               TOPICS, LOCK, strategy=strategy,
                               max_calls=max_calls, client=current,
                               allow_external=allow)
        return r, current

    def test_all_48_mock_calls(self):
        x, c = self.classify(strategy="all")
        self.assertEqual((x.provider_calls, c.calls), (48, 48))
        self.assertEqual(x.provider_input_tokens, 28800)

    def test_guarded_28_mock_calls(self):
        x, c = self.classify()
        self.assertEqual(x.provider_calls, 28)
        self.assertEqual(x.provider_input_tokens, 16800)
        self.assertEqual(x.source_count, 48)

    def test_guarded_saves_20_mock_calls_and_12000_mock_input_tokens(self):
        all_, _ = self.classify(strategy="all")
        safe, _ = self.classify()
        self.assertEqual(all_.provider_calls-safe.provider_calls, 20)
        self.assertEqual(all_.provider_input_tokens-safe.provider_input_tokens, 12000)

    def test_real_jev_usage_is_not_inferred_from_mock(self):
        report, _ = self.classify()
        # Numeric usage was fabricated by the fake provider, not paid usage.
        self.assertNotEqual(report.token_source, "MEASURED_LIVE_JEV")
        self.assertTrue(report.synthetic_only)
        self.assertFalse(report.forward_authorized)

    def test_default_disabled_zero_calls(self):
        x, c = self.classify(allow=False)
        self.assertEqual(x.provider_calls, 0)
        self.assertEqual(c.calls, 0)
        self.assertIsNone(x.provider_input_tokens)

    def test_budget_enforced(self):
        x, c = self.classify(max_calls=7)
        self.assertEqual(x.provider_calls, 7)
        self.assertEqual(x.capped_by_calls, 21)
        self.assertEqual(x.provider_input_tokens, 4200)

    def test_zero_budget_never_calls(self):
        x, c = self.classify(max_calls=0)
        self.assertEqual(x.provider_calls, 0)
        self.assertEqual(c.calls, 0)

    def test_unknown_usage_does_not_fake_zero(self):
        x, c = self.classify(client=MockJev(token_usage=False))
        self.assertEqual(x.provider_calls, 28)
        self.assertIsNone(x.provider_input_tokens)

    def test_jev_drop_is_review_not_news_absence(self):
        x, c = self.classify(client=MockJev(drop=True), max_calls=1)
        self.assertGreaterEqual(x.status_counts.get("REVIEW", 0), 1)
        self.assertEqual(x.provider_calls, 1)

    def test_metadata_does_not_include_any_candidate_text(self):
        x, c = self.classify(max_calls=2)
        for row in self.rows:
            self.assertNotIn(row.headline, repr(x))
            self.assertNotIn(row.excerpt, repr(x))

    def test_future_candidates_not_sent_even_all_mode(self):
        candidate = replace(self.rows[0],
                            available_at=LOCK)
        x, c = self.classify(strategy="all", candidates=[candidate])
        self.assertEqual((x.provider_calls, c.calls), (0, 0))

    def test_unlicensed_candidates_not_sent(self):
        candidate = replace(self.rows[0], rights_verified=False)
        x, c = self.classify(strategy="all", candidates=[candidate])
        self.assertEqual((x.provider_calls, c.calls), (0, 0))

    def test_issuer_unknown_never_sent(self):
        candidate = replace(self.rows[0], issuer_id="ISSUER_FAKE_Z")
        x, c = self.classify(strategy="all", candidates=[candidate])
        self.assertEqual((x.provider_calls, c.calls), (0, 0))

    def test_lexical_alone_misses_fixture_material_news(self):
        results = benchmark()
        a = results["alternatives"]["lexical_0.12_only"]
        self.assertGreater(a["missed_material"], 0)

    def test_keyword_rescue_still_misses_fixture_material_news(self):
        a = benchmark()["alternatives"]["lexical_0.12_rescue"]
        self.assertGreater(a["missed_material"], 0)

    def test_canary_rules_cover_authored_fixture_but_no_general_claim(self):
        result = benchmark()
        x = result["guarded_canary_overfit_diagnostic"]
        self.assertEqual(x["missed_material"], 0)
        self.assertEqual(x["jev_calls"], 28)
        self.assertFalse(result["actual_jev_usage_tokens_measured"])

    def test_pit_synthetic_flags_not_source_proof(self):
        x, c = self.classify(max_calls=1)
        self.assertFalse(x.causal_news_effect_proven)

    def test_token_budget_requires_integer_calls(self):
        with self.assertRaises(ValueError):
            self.classify(max_calls=1.0)
        with self.assertRaises(ValueError):
            self.classify(max_calls=-1)

    def test_invalid_strategy_rejected(self):
        with self.assertRaises(ValueError):
            self.classify(strategy="real-live")

    def test_candidate_immutability(self):
        candidate = self.rows[0]
        old = candidate.digest
        self.classify(max_calls=2)
        self.assertEqual(candidate.digest, old)


if __name__ == "__main__":
    unittest.main()
