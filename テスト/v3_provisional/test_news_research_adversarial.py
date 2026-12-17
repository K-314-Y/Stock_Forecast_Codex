"""Adversarial offline contract tests using invented fixtures only."""
from dataclasses import replace
from datetime import timedelta
import unittest

from news_source_gate import Rights
from news_research_pipeline import (
    Choice, FakeUsage, PipelineConfig, PipelineCache, ReplayBudget,
    SyntheticInput, KINDS, replay_key,
)
from test_news_research_pipeline import (
    LOCK, T, COVERAGE, SOURCES, CONFIG, fixture, response, replies, choice, run,
)


class AdversarialTests(unittest.TestCase):
    def assert_invalid(self, **changes):
        i, cache = fixture(), PipelineCache()
        p = response(i, **changes)
        r = run(i, responses={response(i).key: p}, cache=cache)
        self.assertEqual(r.decisions[0].status, "REVIEW")
        self.assertEqual(len(cache), 0)
        self.assertIsNone(r.simulated_input_tokens)
        self.assertIsNone(r.simulated_output_tokens)
        return r

    def test_invalid_usage_boolean(self):
        self.assert_invalid(usage=FakeUsage(True, 5))

    def test_invalid_usage_negative(self):
        self.assert_invalid(usage=FakeUsage(17, -1))

    def test_invalid_usage_float(self):
        self.assert_invalid(usage=FakeUsage(17.0, 5))

    def test_invalid_usage_missing(self):
        self.assert_invalid(usage=None)

    def test_usage_above_per_replay_cap(self):
        self.assert_invalid(usage=FakeUsage(257, 0))

    def test_valid_zero_usage(self):
        i = fixture()
        p = response(i, usage=FakeUsage(0, 0))
        self.assertEqual(run(i, responses={p.key: p}).simulated_input_tokens, 0)

    def test_bad_choice_sum(self):
        self.assert_invalid(event=Choice("other", .9, tuple((v, .5) for v in KINDS)))

    def test_duplicate_choice_labels(self):
        self.assert_invalid(event=Choice("other", .9, (("other", 1),) * len(KINDS)))

    def test_nan_confidence(self):
        self.assert_invalid(importance_confidence=float("nan"))

    def test_infinite_importance(self):
        self.assert_invalid(importance=float("inf"))

    def test_boolean_relevance(self):
        self.assert_invalid(issuer_relevance=True)

    def test_negative_probability(self):
        self.assert_invalid(event=Choice("other", .9, tuple((v, -1 if v == "other" else 0) for v in KINDS)))

    def test_model_mismatch_response(self):
        self.assert_invalid(model="jev-FAKE-other")

    def test_question_mismatch_response(self):
        self.assert_invalid(question_hash="f" * 64)

    def test_edition_mismatch_response(self):
        key = replace(response(fixture()).key, edition_id="REV_FAKE_B")
        self.assert_invalid(key=key)

    def test_issuer_mismatch_response(self):
        key = replace(response(fixture()).key, issuer_id="ISSUER_FAKE_B")
        self.assert_invalid(key=key)

    def test_source_mismatch_response(self):
        key = replace(response(fixture()).key, source_id="SRC_FAKE_B")
        self.assert_invalid(key=key)

    def test_event_mismatch_response(self):
        key = replace(response(fixture()).key, event_id="NEWS_FAKE_B")
        self.assert_invalid(key=key)

    def test_digest_mismatch_response(self):
        key = replace(response(fixture()).key, digest="f" * 64)
        self.assert_invalid(key=key)

    def test_asof_mismatch_response(self):
        key = replace(response(fixture()).key, asof=LOCK - timedelta(days=1))
        self.assert_invalid(key=key)

    def test_one_bad_reply_poisons_all_usage(self):
        a, b = fixture("A"), fixture("B")
        mapping = replies(a, b)
        p = response(b, usage=FakeUsage(-1, 5))
        mapping[p.key] = p
        r = run(a, b, responses=mapping)
        self.assertEqual(r.simulated_calls, 2)
        self.assertIsNone(r.simulated_input_tokens)

    def warm(self):
        i, cache = fixture(), PipelineCache()
        run(i, responses=replies(i), cache=cache)
        return i, cache

    def test_reverify_hit_after_rights_revocation(self):
        i, cache = self.warm()
        revoked = replace(i, candidate=replace(i.candidate, rights=Rights(True, True, False, known_at=T)))
        r = run(revoked, cache=cache, responses=replies(revoked))
        self.assertEqual((r.status, r.cache_hits, r.simulated_calls), ("HOLD", 0, 0))

    def test_reverify_hit_after_coverage_outage(self):
        i, cache = self.warm()
        r = run(i, cache=cache, coverage=(replace(COVERAGE[0], status="OUTAGE"),))
        self.assertEqual((r.status, r.cache_hits), ("HOLD", 0))

    def test_reverify_hit_digest_each_time(self):
        i, cache = self.warm()
        changed = replace(i, text="SYNTHETIC_FAKE:DIFFERENT_TEXT")
        r = run(changed, cache=cache)
        self.assertEqual((r.status, r.cache_hits), ("HOLD", 0))

    def test_changed_coverage_provenance_misses(self):
        i, cache = self.warm()
        r = run(i, cache=cache, responses=replies(i),
                coverage=(replace(COVERAGE[0], recorded_at=T - timedelta(seconds=1)),))
        self.assertEqual((r.cache_hits, r.simulated_calls, len(cache)), (0, 1, 2))

    def test_changed_coverage_interval_misses(self):
        i, cache = self.warm()
        r = run(i, cache=cache, responses=replies(i),
                coverage=(replace(COVERAGE[0], start=COVERAGE[0].start - timedelta(seconds=1)),))
        self.assertEqual((r.cache_hits, r.simulated_calls), (0, 1))

    def test_changed_required_sources_misses(self):
        i, cache = self.warm()
        cov = COVERAGE + (replace(COVERAGE[0], source_id="SRC_FAKE_B"),)
        r = run(i, cache=cache, responses=replies(i), required_sources=SOURCES + ("SRC_FAKE_B",), coverage=cov)
        self.assertEqual((r.cache_hits, r.simulated_calls), (0, 1))

    def test_rights_version_change_misses(self):
        i, cache = self.warm()
        j = replace(i, candidate=replace(i.candidate, rights=replace(i.candidate.rights, version="RIGHTS_FAKE_B")))
        r = run(j, cache=cache, responses=replies(j))
        self.assertEqual((r.cache_hits, r.simulated_calls), (0, 1))

    def test_model_change_misses(self):
        i, cache = self.warm()
        config = replace(CONFIG, model="jev-FAKE-v2")
        r = run(i, config=config, cache=cache, responses=replies(i, config=config))
        self.assertEqual((r.cache_hits, r.simulated_calls), (0, 1))

    def test_questions_change_misses(self):
        i, cache = self.warm()
        config = replace(CONFIG, questions=(("event", "Changed invented question."),))
        r = run(i, config=config, cache=cache, responses=replies(i, config=config))
        self.assertEqual((r.cache_hits, r.simulated_calls), (0, 1))

    def test_question_version_change_misses(self):
        i, cache = self.warm()
        config = replace(CONFIG, question_version="questions-FAKE-v2")
        self.assertEqual(run(i, config=config, cache=cache).cache_hits, 0)

    def test_revision_change_misses(self):
        i, cache = self.warm()
        j = replace(i, candidate=replace(i.candidate, edition_id="REV_FAKE_B", pit_edition_id="REV_FAKE_B"))
        self.assertEqual(run(j, cache=cache).cache_hits, 0)

    def test_candidate_provenance_change_misses(self):
        i, cache = self.warm()
        j = replace(i, candidate=replace(i.candidate, pit_verified_at=T + timedelta(seconds=1)))
        self.assertEqual(run(j, cache=cache).cache_hits, 0)

    def test_asof_change_misses(self):
        i, cache = self.warm()
        later = LOCK + timedelta(days=1)
        cov = (replace(COVERAGE[0], start=COVERAGE[0].start + timedelta(days=1), end=later),)
        self.assertEqual(run(i, cache=cache, lock_at=later, coverage=cov).cache_hits, 0)

    def test_changed_digest_misses(self):
        import hashlib
        i, cache = self.warm()
        text = "SYNTHETIC_FAKE:NEW_INVENTED_TEXT"
        j = replace(i, text=text, candidate=replace(i.candidate, digest=hashlib.sha256(text.encode()).hexdigest()))
        self.assertEqual(run(j, cache=cache, responses=replies(j)).simulated_calls, 1)

    def test_changed_event_misses(self):
        i, cache = self.warm()
        j = replace(i, candidate=replace(i.candidate, event_id="NEWS_FAKE_B"))
        self.assertEqual(run(j, cache=cache, responses=replies(j)).simulated_calls, 1)

    def test_changed_source_misses(self):
        i, cache = self.warm()
        j = replace(i, candidate=replace(i.candidate, source_id="SRC_FAKE_B"))
        cov = COVERAGE + (replace(COVERAGE[0], source_id="SRC_FAKE_B"),)
        r = run(j, cache=cache, responses=replies(j), coverage=cov, required_sources=SOURCES + ("SRC_FAKE_B",))
        self.assertEqual((r.cache_hits, r.simulated_calls), (0, 1))

    def test_mapping_known_at_lock_hold(self):
        i = fixture(mapping_known_at=LOCK)
        self.assertEqual(run(i, responses=replies(i)).attempted_replays, 0)

    def test_pit_verified_at_lock_hold(self):
        self.assertEqual(run(fixture(pit_verified_at=LOCK)).status, "HOLD")

    def test_rights_known_at_lock_hold(self):
        self.assertEqual(run(fixture(rights=Rights(True, True, True, known_at=LOCK))).status, "HOLD")

    def test_invalid_tone_distribution(self):
        self.assert_invalid(tone=Choice("mixed", .9, (("mixed", 1),)))

    def test_choice_confidence_invalid(self):
        self.assert_invalid(event=replace(choice("other", KINDS), confidence=1.1))

    def test_missing_replay_old_key_cannot_supply_new_edition(self):
        i = fixture()
        j = replace(i, candidate=replace(i.candidate, edition_id="REV_FAKE_B", pit_edition_id="REV_FAKE_B"))
        r = run(j, responses=replies(i))
        self.assertEqual((r.attempted_replays, r.simulated_calls, r.decisions[0].status), (1, 0, "REVIEW"))

    def test_arbitrary_client_not_accepted(self):
        class Client:
            def system_one(self, **kwargs):
                raise AssertionError("MUST_NEVER_EXECUTE")
        with self.assertRaisesRegex(ValueError, "CANNED_TYPED_MAPPING_ONLY"):
            run(fixture(), responses=Client())
        with self.assertRaises(TypeError):
            run(fixture(), client=Client())

    def test_hostile_response_field_not_executed(self):
        class Hostile:
            def __eq__(self, other):
                raise AssertionError("SECRET_FAKE_EXCEPTION")
        r = self.assert_invalid(model=Hostile())
        self.assertNotIn("SECRET_FAKE", repr(r))

    def test_duplicate_conflicting_input_rejected(self):
        a = fixture()
        b = replace(a, candidate=replace(a.candidate, category="ordinary"))
        with self.assertRaisesRegex(ValueError, "DUPLICATE_SOURCE_EVENT_EDITION"):
            run(a, b)

    def test_empty_issuer_mapping_hold(self):
        r = run(fixture(issuer_ids=()))
        self.assertEqual((r.status, r.decisions[0].issuer_id), ("HOLD", None))

    def test_non_synthetic_text_rejected(self):
        with self.assertRaisesRegex(ValueError, "INVENTED_FIXTURE_TEXT_REQUIRED"):
            SyntheticInput(fixture().candidate, "arbitrary input")

    def test_missing_response_consumes_budget(self):
        r = run(fixture("A"), fixture("B"), responses={}, budget=ReplayBudget(max_attempts=1))
        self.assertEqual((r.attempted_replays, r.simulated_calls, r.capped), (1, 0, 1))

    def test_invalid_never_cached_then_valid_replay(self):
        i, cache = fixture(), PipelineCache()
        p = response(i, usage=None)
        run(i, responses={p.key: p}, cache=cache)
        self.assertEqual(run(i, responses=replies(i), cache=cache).simulated_calls, 1)

    def test_budget_types_rejected(self):
        for v in (True, -1, 1.5):
            with self.assertRaises(ValueError):
                ReplayBudget(max_attempts=v)

    def test_cache_does_not_preserve_raw_response(self):
        i, cache = self.warm()
        for bucket in cache._buckets.values():
            for value in bucket._entries.values():
                self.assertFalse(hasattr(value, "usage"))
                self.assertFalse(hasattr(value, "text"))


if __name__ == "__main__":
    unittest.main()
