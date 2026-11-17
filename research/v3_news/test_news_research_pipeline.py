"""New invented fixtures only; no market data, IO, SDK, or environment access."""
from dataclasses import replace
from datetime import datetime, timedelta
import hashlib
import unittest

from news_source_gate import JST, Coverage, Rights, SourceCandidate
from news_research_pipeline import (
    Choice, FakeUsage, FakeResponse, FakeFailure, PipelineConfig, ReplayBudget,
    SyntheticInput, PipelineCache, KINDS, TONES, replay_key, run_pipeline,
    coverage_fingerprint,
)

LOCK = datetime(2040, 1, 2, 21, tzinfo=JST)
T = LOCK - timedelta(hours=1)
START = LOCK.replace(hour=15, minute=30)
SOURCES = ("SRC_FAKE_A",)
COVERAGE = (Coverage(SOURCES[0], START, LOCK, "VERIFIED_OK", T),)
CONFIG = PipelineConfig()


def fixture(event="A", **changes):
    text = "SYNTHETIC_FAKE:INVENTED_EVENT_" + event
    candidate = SourceCandidate(
        source_id=SOURCES[0], event_id="NEWS_FAKE_" + event,
        edition_id="REV_FAKE_A", issuer_ids=("ISSUER_FAKE_A",),
        digest=hashlib.sha256(text.encode()).hexdigest(), published_at=T,
        seen_at=T, available_at=T, recorded_at=T, mapping_known_at=T,
        rights=Rights(True, True, True, known_at=T), pit_edition_id="REV_FAKE_A",
        pit_verified_at=T, category="guidance_revision")
    return SyntheticInput(replace(candidate, **changes), text)


def choice(label, allowed):
    return Choice(label, .95, tuple((v, float(v == label)) for v in allowed))


def response(item, issuer=None, config=CONFIG, **changes):
    key = replay_key(item.candidate, issuer or item.candidate.issuer_ids[0], LOCK, config)
    value = FakeResponse(key, config.model, key.question_hash,
                         choice("guidance_revision", KINDS), choice("mixed", TONES),
                         4, .95, .95, FakeUsage(17, 5))
    return replace(value, **changes)


def replies(*items, config=CONFIG):
    result = {}
    for item in items:
        for issuer in item.candidate.issuer_ids:
            r = response(item, issuer, config)
            result[r.key] = r
    return result


def run(*items, **kwargs):
    options = dict(lock_at=LOCK, required_sources=SOURCES, coverage=COVERAGE)
    options.update(kwargs)
    return run_pipeline(tuple(items), **options)


class PipelineTests(unittest.TestCase):
    def test_default_offline_no_attempt(self):
        r = run(fixture())
        self.assertEqual((r.attempted_replays, r.simulated_calls, r.api_calls), (0, 0, 0))
        self.assertEqual(r.decisions[0].status, "REVIEW")
        self.assertIsNone(r.simulated_input_tokens)

    def test_material_real_gates_and_replay(self):
        i = fixture()
        r = run(i, responses=replies(i))
        self.assertEqual(r.decisions[0].status, "PRIORITY")
        self.assertTrue(r.decisions[0].material_priority)
        self.assertEqual((r.attempted_replays, r.simulated_calls), (1, 1))
        self.assertEqual((r.simulated_input_tokens, r.simulated_output_tokens), (17, 5))
        self.assertEqual(r.production_decision, "NO_GO")

    def test_exact_cache_reuse(self):
        i, cache = fixture(), PipelineCache()
        run(i, responses=replies(i), cache=cache)
        r = run(i, cache=cache)
        self.assertEqual((len(cache), r.cache_hits, r.attempted_replays), (1, 1, 0))
        self.assertIsNone(r.simulated_input_tokens)

    def test_watch_never_absent_or_drop(self):
        i = fixture(category="ordinary")
        p = response(i, event=choice("other", KINDS), importance=0, issuer_relevance=.75)
        d = run(i, responses={p.key: p}).decisions[0]
        self.assertEqual((d.metadata_route, d.status), ("WATCH", "WATCH"))

    def test_unknown_remains_review(self):
        i = fixture(category="unknown")
        d = run(i, responses=replies(i)).decisions[0]
        self.assertEqual((d.metadata_route, d.status), ("REVIEW", "REVIEW"))

    def test_material_other_disagreement(self):
        i = fixture()
        p = response(i, event=choice("other", KINDS), importance=0)
        d = run(i, responses={p.key: p}).decisions[0]
        self.assertEqual(d.status, "REVIEW")
        self.assertTrue(d.material_priority)

    def test_material_low_relevance_disagreement(self):
        i = fixture()
        p = response(i, issuer_relevance=.1)
        self.assertEqual(run(i, responses={p.key: p}).decisions[0].status, "REVIEW")

    def test_material_flag_overrides_category(self):
        i = fixture(category="ordinary", material_disclosure=True)
        self.assertEqual(run(i, responses=replies(i)).decisions[0].metadata_route, "PRIORITY")

    def test_multi_issuer_independent(self):
        i = fixture(issuer_ids=("ISSUER_FAKE_B", "ISSUER_FAKE_A"))
        a = response(i, "ISSUER_FAKE_A")
        b = response(i, "ISSUER_FAKE_B", issuer_relevance=.1)
        cache = PipelineCache()
        r = run(i, responses={a.key: a, b.key: b}, cache=cache)
        self.assertEqual([d.status for d in r.decisions], ["PRIORITY", "REVIEW"])
        self.assertEqual((r.simulated_calls, len(cache)), (2, 2))
        self.assertEqual(run(i, cache=cache).cache_hits, 2)

    def test_missing_second_issuer_not_reused(self):
        i = fixture(issuer_ids=("ISSUER_FAKE_A", "ISSUER_FAKE_B"))
        a = response(i)
        r = run(i, responses={a.key: a})
        self.assertEqual((r.attempted_replays, r.simulated_calls), (2, 1))
        self.assertEqual(r.decisions[1].status, "REVIEW")
        self.assertIsNone(r.simulated_input_tokens)

    def test_exact_lock_timestamp_hold(self):
        i = fixture(recorded_at=LOCK)
        r = run(i, responses=replies(i))
        self.assertEqual((r.status, r.simulated_calls), ("HOLD", 0))

    def test_future_timestamp_hold(self):
        i = fixture(published_at=LOCK + timedelta(seconds=1))
        self.assertEqual(run(i, responses=replies(i)).status, "HOLD")

    def test_last_microsecond_accepted(self):
        t = LOCK - timedelta(microseconds=1)
        i = fixture(recorded_at=t, pit_verified_at=t)
        self.assertEqual(run(i, responses=replies(i)).decisions[0].status, "PRIORITY")

    def test_1530_coverage_gap(self):
        cov = (replace(COVERAGE[0], start=START + timedelta(microseconds=1)),)
        self.assertEqual(run(fixture(), coverage=cov).status, "HOLD")

    def test_split_full_coverage(self):
        mid = START + timedelta(hours=1)
        cov = (replace(COVERAGE[0], end=mid), replace(COVERAGE[0], start=mid))
        i = fixture()
        self.assertEqual(run(i, coverage=cov, responses=replies(i)).status, "COMPLETE_SYNTHETIC_ONLY")

    def test_all_required_sources_checked(self):
        r = run(fixture(), required_sources=SOURCES + ("SRC_FAKE_B",))
        self.assertEqual(r.status, "HOLD")

    def test_empty_batch_coverage_checked(self):
        r = run(coverage=())
        self.assertEqual(r.status, "HOLD")
        self.assertIn("SOURCE_COVERAGE_GAP", r.coverage_reasons)

    def test_outage_not_erased_by_good_span(self):
        r = run(fixture(), coverage=COVERAGE + (replace(COVERAGE[0], status="OUTAGE"),))
        self.assertEqual(r.status, "HOLD")

    def test_unknown_coverage_hold(self):
        self.assertEqual(run(fixture(), coverage=(replace(COVERAGE[0], status="UNKNOWN"),)).status, "HOLD")

    def test_coverage_recorded_at_lock_hold(self):
        self.assertEqual(run(fixture(), coverage=(replace(COVERAGE[0], recorded_at=LOCK),)).status, "HOLD")

    def test_external_rights_separate(self):
        i = fixture(rights=Rights(True, True, False, known_at=T))
        r = run(i, responses=replies(i))
        self.assertEqual(r.decisions[0].metadata_route, "PRIORITY")
        self.assertEqual((r.status, r.attempted_replays), ("HOLD", 0))

    def test_unknown_rights_hold(self):
        i = fixture(rights=Rights(True, True, True))
        self.assertEqual(run(i, responses=replies(i)).status, "HOLD")

    def test_local_rights_not_replaced_by_external(self):
        i = fixture(rights=Rights(False, True, True, known_at=T))
        self.assertEqual(run(i, responses=replies(i)).status, "HOLD")

    def test_digest_mismatch_hold(self):
        i = fixture(digest="f" * 64)
        self.assertEqual(run(i, responses=replies(i)).decisions[0].reasons, ("TEXT_DIGEST_MISMATCH",))

    def test_pit_edition_mismatch_hold(self):
        i = fixture(pit_edition_id="REV_FAKE_B")
        self.assertEqual(run(i, responses=replies(i)).status, "HOLD")

    def test_material_first_even_similarity_low(self):
        material = replace(fixture("B"), similarity=-1)
        ordinary = replace(fixture("A", category="ordinary"), similarity=1)
        r = run(ordinary, material, responses=replies(ordinary, material), budget=ReplayBudget(max_attempts=1))
        self.assertEqual((r.decisions[0].event_id, r.decisions[0].status), ("NEWS_FAKE_B", "PRIORITY"))
        self.assertEqual(r.capped, 1)

    def test_deterministic_tie_order(self):
        a, b = fixture("A"), fixture("B")
        kwargs = dict(responses=replies(a, b), budget=ReplayBudget(max_attempts=1))
        self.assertEqual(run(a, b, **kwargs), run(b, a, **kwargs))

    def test_similarity_ranks_never_filters(self):
        i = replace(fixture(), similarity=-1)
        self.assertEqual(run(i, responses=replies(i)).simulated_calls, 1)

    def test_call_budget_zero(self):
        i = fixture()
        r = run(i, responses=replies(i), budget=ReplayBudget(max_attempts=0))
        self.assertEqual((r.attempted_replays, r.capped, r.simulated_calls), (0, 1, 0))

    def test_token_reservation_cap(self):
        a, b = fixture("A"), fixture("B")
        r = run(a, b, responses=replies(a, b), budget=ReplayBudget(max_tokens=256))
        self.assertEqual((r.attempted_replays, r.capped), (1, 1))
        self.assertEqual(r.simulated_input_tokens, 17)

    def test_fake_failure_sanitized(self):
        i, cache = fixture(), PipelineCache()
        key = response(i).key
        r = run(i, responses={key: FakeFailure("SECRET_FAKE_TEXT")}, cache=cache)
        self.assertNotIn("SECRET_FAKE_TEXT", repr(r) + repr(cache.__dict__))
        self.assertEqual((r.simulated_calls, len(cache)), (1, 0))
        self.assertIsNone(r.simulated_input_tokens)

    def test_no_text_retained(self):
        i, cache = fixture(), PipelineCache()
        r = run(i, responses=replies(i), cache=cache)
        bucket_text = repr([b._entries for b in cache._buckets.values()])
        self.assertNotIn(i.text, repr(r) + repr(i) + bucket_text)

    def test_coverage_hash_order_independent(self):
        cov = COVERAGE + (replace(COVERAGE[0], source_id="SRC_FAKE_B"),)
        required = SOURCES + ("SRC_FAKE_B",)
        self.assertEqual(coverage_fingerprint(required, cov, LOCK),
                         coverage_fingerprint(tuple(reversed(required)), tuple(reversed(cov)), LOCK))

    def test_1000_invented_events(self):
        items = tuple(fixture(str(n)) for n in range(1000))
        r = run(*items, responses=replies(*items), budget=ReplayBudget(max_attempts=1000, max_tokens=256000))
        self.assertEqual((len(r.decisions), r.simulated_calls), (1000, 1000))
        self.assertEqual(r.simulated_input_tokens, 17000)


if __name__ == "__main__":
    unittest.main()
