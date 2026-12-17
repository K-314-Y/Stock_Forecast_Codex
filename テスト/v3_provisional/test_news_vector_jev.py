"""Fabricated Japanese company news. Zero real Jev requests or price files."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import ModuleType, SimpleNamespace
from unittest.mock import patch
import sys
import unittest

from news_vector_router import (
    JST, NewsCandidate, VectorResult, rank_news, cosine,
    hashed_char_vector, normalized,
)
from news_jev_adapter import (
    KINDS, TONES, MODEL, classify_shortlist,
)

DAY = datetime(2025, 11, 4, 21, tzinfo=JST)


def item(**changes):
    t = DAY - timedelta(minutes=12)
    data = dict(news_id="NEWS_FAKE_A", revision_id="REV_FAKE_A",
                source_id="SRC_FAKE_A", issuer_id="ISSUER_FAKE_A",
                headline="架空A社が業績修正を発表", excerpt="架空企業の業績見通しを更新した。",
                published_at=t, first_seen_at=t + timedelta(minutes=1),
                available_at=t + timedelta(minutes=2), rights_verified=True,
                pit_verified=True, external_transfer_allowed=True, synthetic_only=True)
    data.update(changes)
    return NewsCandidate(**data)


TOPICS = {"ISSUER_FAKE_A": ["架空企業の業績修正 決算発表 自社株買い"]}


def result(candidate=None, topics=None):
    x = rank_news([candidate or item()], topics or TOPICS, DAY)
    assert len(x) == 1
    return x[0]


class FakeQuestion:
    def __init__(self, **kwargs):
        self.kwargs = kwargs


def fake_sdk():
    m = ModuleType("typesafe_sdk")
    m.Choice = m.Score = m.Noul = FakeQuestion
    return m


def distribution(chosen, labels):
    return dict(choice=chosen, confidence=.95,
                probabilities={label: (1.0 if label == chosen else 0.0)
                               for label in labels})


def answers(*, kind="guidance_revision", tone="positive",
            importance=3.8, relevance=.97, confidence=.95):
    k = distribution(kind, KINDS)
    t = distribution(tone, TONES)
    k["confidence"] = t["confidence"] = confidence
    return {"event_type": k, "tone": t,
            "importance": dict(score=importance, confidence=confidence),
            "issuer_relevance": dict(noul=relevance)}


class FakeJev:
    def __init__(self, payload=None, fail=False):
        self.payload = payload or answers()
        self.fail = fail
        self.calls = []
    def system_one(self, *, state, questions, model):
        self.calls.append((state, questions, model))
        if self.fail:
            raise RuntimeError("secret fake upstream exception that must not leak")
        return SimpleNamespace(answers=self.payload)


class VectorTests(unittest.TestCase):
    def test_deterministic_nonzero_dense_vector(self):
        a = hashed_char_vector("架空会社の決算上方修正")
        self.assertEqual(a, hashed_char_vector("架空会社の決算上方修正"))
        self.assertEqual(len(a), 256)
        self.assertAlmostEqual(cosine(a, a), 1.0, places=8)

    def test_japanese_text_shortlisted(self):
        self.assertEqual(result().status, "SHORTLIST")

    def test_below_threshold_is_watch_not_deleted(self):
        r = rank_news([item(headline="架空企業の社員食堂", excerpt="昼食の献立")],
                      TOPICS, DAY, similarity_threshold=.99)[0]
        self.assertEqual(r.status, "WATCH")

    def test_critical_marker_rescues_low_similarity(self):
        x = item(headline="架空企業が株式分割を実施", excerpt="数値や価格は一切含めない")
        r = rank_news([x], TOPICS, DAY, similarity_threshold=1.0)[0]
        self.assertEqual((r.status, r.reason), ("SHORTLIST", "EVENT_MARKER"))

    def test_future_published_block(self):
        self.assertEqual(result(item(published_at=DAY, first_seen_at=DAY,
                                     available_at=DAY)).status, "BLOCKED")

    def test_future_first_seen_block(self):
        x = item(first_seen_at=DAY, available_at=DAY)
        self.assertEqual(result(x).status, "BLOCKED")

    def test_exact_lock_excluded(self):
        x = item(available_at=DAY)
        self.assertEqual(result(x).reason, "NOT_VISIBLE_AT_LOCK")

    def test_timezone_utc_equivalence(self):
        x = item(published_at=item().published_at.astimezone(timezone.utc),
                 first_seen_at=item().first_seen_at.astimezone(timezone.utc),
                 available_at=item().available_at.astimezone(timezone.utc))
        self.assertEqual(result(x).status, result().status)

    def test_naive_datetime_fails(self):
        with self.assertRaises(ValueError):
            item(published_at=datetime(2025, 11, 4, 10))

    def test_chronology_fails(self):
        with self.assertRaises(ValueError):
            item(published_at=item().first_seen_at + timedelta(minutes=1))

    def test_unknown_rights_go_to_review(self):
        self.assertEqual(result(item(rights_verified=False)).status, "REVIEW")

    def test_unknown_pit_go_to_review(self):
        self.assertEqual(result(item(pit_verified=False)).status, "REVIEW")

    def test_unknown_issuer_go_to_review(self):
        self.assertEqual(result(item(issuer_id="ISSUER_FAKE_B")).reason, "ISSUER_TOPIC_UNKNOWN")

    def test_duplicate_news_revision_rejected(self):
        x = item()
        with self.assertRaises(ValueError):
            rank_news([x, x], TOPICS, DAY)

    def test_identical_content_same_issuer_dedup_review(self):
        x = item()
        y = replace(x, news_id="NEWS_FAKE_B", revision_id="REV_FAKE_B")
        z = rank_news([x, y], TOPICS, DAY)
        self.assertEqual({p.status for p in z}, {"SHORTLIST", "REVIEW"})
        self.assertEqual(sum(p.reason == "POTENTIAL_NEAR_DUPLICATE" for p in z), 1)

    def test_same_article_different_issuer_never_dedups(self):
        x = item()
        y = replace(x, news_id="NEWS_FAKE_B", revision_id="REV_FAKE_B", issuer_id="ISSUER_FAKE_B")
        t = dict(TOPICS, ISSUER_FAKE_B=TOPICS["ISSUER_FAKE_A"])
        self.assertEqual([z.status for z in rank_news([x, y], t, DAY)],
                         ["SHORTLIST", "SHORTLIST"])

    def test_same_event_revision_preserved(self):
        x = item()
        y = replace(x, revision_id="REV_FAKE_B")
        self.assertEqual([z.status for z in rank_news([x, y], TOPICS, DAY)],
                         ["SHORTLIST", "SHORTLIST"])

    def test_metadata_does_not_echo_raw_news(self):
        x = result()
        self.assertNotIn(x.candidate.headline, str(x.metadata))
        self.assertNotIn(x.candidate.excerpt, str(x.metadata))
        self.assertNotIn(x.candidate.headline, repr(x))

    def test_fake_ids_only(self):
        with self.assertRaises(ValueError):
            item(news_id="REAL_A")

    def test_text_limit(self):
        with self.assertRaises(ValueError):
            item(excerpt="架" * 4200)

    def test_boolean_flags_strict(self):
        with self.assertRaises(ValueError):
            item(rights_verified=1)

    def test_zero_vector_rejected(self):
        with self.assertRaises(ValueError):
            normalized((0.0, 0.0))

    def test_nan_vector_rejected(self):
        with self.assertRaises(ValueError):
            cosine((float("nan"), 1), (0, 1))

    def test_vector_dimensions_mismatch(self):
        with self.assertRaises(ValueError):
            rank_news([item()], TOPICS, DAY,
                      embedder=lambda text: (1., 0., 0.) if "架空A社" in text else (1., 0.))

    def test_wrong_lock_time_rejected(self):
        with self.assertRaises(ValueError):
            rank_news([item()], TOPICS, DAY - timedelta(minutes=1))


class JevAdapterTests(unittest.TestCase):
    def jev(self, vector=None, *, allow=True, response=None, fail=False):
        client = FakeJev(response, fail)
        with patch.dict(sys.modules, {"typesafe_sdk": fake_sdk()}):
            verdict = classify_shortlist(vector or result(), lock_at=DAY, allow_external=allow, client=client)
        return verdict, client

    def test_opt_in_required_default_blocks_without_call(self):
        verdict, client = self.jev(allow=False)
        self.assertEqual(verdict.route, "BLOCKED")
        self.assertFalse(client.calls)

    def test_external_permission_required(self):
        verdict, client = self.jev(result(item(external_transfer_allowed=False)))
        self.assertEqual(verdict.route, "BLOCKED")
        self.assertFalse(client.calls)

    def test_rights_required(self):
        verdict, client = self.jev(result(item(rights_verified=False)))
        self.assertEqual(verdict.route, "BLOCKED")
        self.assertFalse(client.calls)

    def test_pit_required(self):
        verdict, client = self.jev(result(item(pit_verified=False)))
        self.assertEqual(verdict.route, "BLOCKED")
        self.assertFalse(client.calls)

    def test_manually_forged_shortlist_future_cannot_send(self):
        forged = VectorResult(item(published_at=DAY, first_seen_at=DAY,
                                   available_at=DAY), 1.0, "SHORTLIST", "FORGED")
        verdict, client = self.jev(forged)
        self.assertEqual(verdict.route, "BLOCKED")
        self.assertEqual(verdict.reason, "NOT_VISIBLE_AT_LOCK")
        self.assertFalse(client.calls)

    def test_wrong_lock_rejected_before_provider(self):
        with self.assertRaises(ValueError):
            classify_shortlist(result(), lock_at=DAY - timedelta(minutes=1),
                               allow_external=True, client=FakeJev())

    def test_future_block_no_jev_call(self):
        verdict, client = self.jev(result(item(available_at=DAY)))
        self.assertEqual(verdict.route, "BLOCKED")
        self.assertFalse(client.calls)

    def test_low_vector_relevance_no_call(self):
        v = VectorResult(item(), 0, "WATCH", "LOW_VECTOR_RELEVANCE")
        verdict, client = self.jev(v)
        self.assertEqual(verdict.route, "REVIEW")
        self.assertFalse(client.calls)

    def test_high_importance_sent_once_and_classified(self):
        verdict, client = self.jev()
        self.assertEqual(verdict.route, "HIGH_IMPACT")
        self.assertEqual(verdict.kind, "guidance_revision")
        self.assertEqual(verdict.importance_0_to_4, 3.8)
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(client.calls[0][2], MODEL)
        self.assertEqual(set(client.calls[0][1]), {"event_type", "importance",
                                                   "issuer_relevance", "tone"})

    def test_unverified_provider_type_fail_closed(self):
        verdict, client = self.jev(response=dict(event_type=answers()["event_type"]))
        self.assertEqual(verdict.route, "REVIEW")

    def test_provider_failure_redacted(self):
        verdict, client = self.jev(fail=True)
        self.assertEqual(verdict.route, "REVIEW")
        self.assertNotIn("secret fake upstream", repr(verdict))

    def test_low_confidence_requires_review(self):
        verdict, client = self.jev(response=answers(confidence=.55))
        self.assertEqual(verdict.route, "REVIEW")

    def test_low_issuer_relevance_requires_review(self):
        verdict, client = self.jev(response=answers(relevance=.3))
        self.assertEqual(verdict.route, "REVIEW")

    def test_uncertain_label_requires_review(self):
        verdict, client = self.jev(response=answers(kind="uncertain"))
        self.assertEqual(verdict.route, "REVIEW")

    def test_medium_importance_use(self):
        verdict, client = self.jev(response=answers(importance=2.3))
        self.assertEqual(verdict.route, "USE")

    def test_low_materiality_watch(self):
        verdict, client = self.jev(response=answers(importance=.9))
        self.assertEqual(verdict.route, "WATCH")

    def test_choice_unknown_label_rejected(self):
        verdict, client = self.jev(response=answers(kind="future_up_100pct"))
        self.assertEqual(verdict.route, "REVIEW")

    def test_choice_probabilities_not_normalized(self):
        bad = answers()
        bad["event_type"]["probabilities"] = {k: .5 for k in KINDS}
        verdict, client = self.jev(response=bad)
        self.assertEqual(verdict.route, "REVIEW")

    def test_nonfinite_score_rejected(self):
        verdict, client = self.jev(response=answers(importance=float("nan")))
        self.assertEqual(verdict.route, "REVIEW")

    def test_result_has_no_raw_excerpt(self):
        verdict, client = self.jev()
        self.assertNotIn(item().headline, repr(verdict))
        self.assertNotIn(item().excerpt, repr(verdict))

    def test_no_sdk_import_on_default_disabled(self):
        # SDK isn't installed; import must only occur AFTER external opt-in.
        verdict = classify_shortlist(result(), lock_at=DAY)
        self.assertEqual(verdict.route, "BLOCKED")


if __name__ == "__main__":
    unittest.main()
