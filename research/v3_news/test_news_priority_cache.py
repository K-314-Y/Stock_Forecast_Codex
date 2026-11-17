"""RAM-only synthetic cache and conservative priority tests."""
from dataclasses import replace
from datetime import timedelta
import unittest
from test_news_source_gate import candidate, coverage, LOCK, SOURCES, T
from news_source_gate import Rights
from news_priority_cache import (prioritize, cache_key, Classification,
                                 ExactClassificationCache, question_digest)

QUESTIONS = (("event", "Classify fake event."), ("tone", "Classify fake tone."))


def key(item=None, issuer="ISSUER_FAKE_A", **changes):
    args = dict(model="jev-FAKE-A", questions=QUESTIONS, question_version="FAKE-Q1",
                lock_at=LOCK, required_sources=SOURCES, coverage=(coverage(),))
    args.update(changes)
    return cache_key(item or candidate(), issuer, **args)


def priority(item=None, **changes):
    return prioritize(item or candidate(), lock_at=LOCK, required_sources=SOURCES,
                      coverage=(coverage(),), **changes)


def value(k=None, **changes):
    k = k or key()
    args = dict(route="PRIORITY", category="guidance_revision", model=k.model,
                question_hash=k.question_hash, question_version=k.question_version)
    args.update(changes)
    return Classification(**args)


class PriorityCacheTests(unittest.TestCase):
    def test_material_always_prioritized(self):
        self.assertEqual(priority(auxiliary_similarity=-1).route, "PRIORITY")

    def test_explicit_material_disclosure_unknown_category(self):
        self.assertEqual(priority(candidate(category="unseen", material_disclosure=True)).route, "PRIORITY")

    def test_unknown_review(self):
        self.assertEqual(priority(candidate(category="unseen")).route, "REVIEW")

    def test_ordinary_watch_even_high_similarity(self):
        self.assertEqual(priority(candidate(category="ordinary"), auxiliary_similarity=1).route, "WATCH")

    def test_material_near_duplicate_retains_priority_and_review_flag(self):
        p = priority(near_duplicate=True)
        self.assertEqual(p.route, "PRIORITY")
        self.assertIn("CLUSTER_REVIEW", p.reasons)

    def test_ordinary_near_duplicate_review(self):
        self.assertEqual(priority(candidate(category="ordinary"), near_duplicate=True).route, "REVIEW")

    def test_material_cannot_bypass_gate(self):
        self.assertEqual(priority(candidate(recorded_at=LOCK)).route, "HOLD")

    def test_exact_hit(self):
        cache = ExactClassificationCache()
        cache.put(key(), value())
        self.assertEqual(cache.get(key()), value())

    def test_company_isolation(self):
        x = candidate(issuer_ids=("ISSUER_FAKE_A", "ISSUER_FAKE_B"))
        cache = ExactClassificationCache()
        cache.put(key(x), value())
        self.assertIsNone(cache.get(key(x, issuer="ISSUER_FAKE_B")))

    def test_revision_isolation(self):
        x = candidate(edition_id="REV_FAKE_B", pit_edition_id="REV_FAKE_B")
        cache = ExactClassificationCache()
        cache.put(key(), value())
        self.assertIsNone(cache.get(key(x)))

    def test_event_digest_model_questions_versions_isolate(self):
        cache = ExactClassificationCache()
        cache.put(key(), value())
        keys = [key(candidate(event_id="NEWS_FAKE_B")), key(candidate(digest="b" * 64)),
                key(model="jev-FAKE-B"), key(question_version="FAKE-Q2"),
                key(questions=(("event", "Changed fake instruction."),))]
        for k in keys:
            self.assertIsNone(cache.get(k))

    def test_source_isolation(self):
        k = key(candidate(source_id="SRC_FAKE_B"), required_sources=("SRC_FAKE_B",),
                coverage=(coverage(source_id="SRC_FAKE_B"),))
        self.assertNotEqual(k, key())

    def test_asof_isolation(self):
        tomorrow = LOCK + timedelta(days=1)
        k = key(lock_at=tomorrow, coverage=(coverage(start=tomorrow.replace(hour=15, minute=30), end=tomorrow),))
        self.assertNotEqual(k, key())

    def test_rights_version_isolation(self):
        k = key(candidate(rights=Rights(True, True, True, version="RIGHTS_FAKE_B", known_at=T)))
        self.assertNotEqual(k, key())

    def test_current_rights_revoked_cannot_make_key(self):
        with self.assertRaisesRegex(ValueError, "CACHE_GATE_REJECTED"):
            key(candidate(rights=Rights(True, True, False, known_at=T)))

    def test_coverage_loss_cannot_make_key(self):
        with self.assertRaises(ValueError):
            key(coverage=())

    def test_unknown_issuer_cannot_make_key(self):
        with self.assertRaises(ValueError):
            key(issuer="ISSUER_FAKE_B")

    def test_changed_metadata_invalidates_key(self):
        self.assertNotEqual(key(), key(candidate(category="ordinary")))
        self.assertNotEqual(key(), key(candidate(mapping_known_at=T - timedelta(seconds=1))))

    def test_provider_model_drift_rejected(self):
        cache = ExactClassificationCache()
        with self.assertRaisesRegex(ValueError, "DRIFT"):
            cache.put(key(), value(model="jev-FAKE-B"))
        self.assertEqual(len(cache), 0)

    def test_question_drift_rejected(self):
        with self.assertRaises(ValueError):
            ExactClassificationCache().put(key(), value(question_version="FAKE-Q2"))

    def test_raw_text_and_drop_never_stored(self):
        cache = ExactClassificationCache()
        with self.assertRaises(ValueError) as caught:
            cache.put(key(), "SECRET_FAKE_RAW_ARTICLE")
        self.assertNotIn("SECRET_FAKE_RAW_ARTICLE", str(caught.exception))
        with self.assertRaises(ValueError):
            value(route="DROP")

    def test_near_duplicate_no_cache_lookup(self):
        cache = ExactClassificationCache()
        cache.put(key(), value())
        priority(near_duplicate=True)
        self.assertIsNone(cache.get(key(candidate(digest="c" * 64))))

    def test_clear(self):
        cache = ExactClassificationCache()
        cache.put(key(), value())
        cache.clear()
        self.assertEqual(len(cache), 0)

    def test_invalid_vector_cannot_affect_routing(self):
        with self.assertRaises(ValueError):
            priority(auxiliary_similarity=float("nan"))

    def test_mutable_questions_rejected(self):
        with self.assertRaises(ValueError):
            question_digest(list(QUESTIONS))


if __name__ == "__main__":
    unittest.main()
