"""Fabricated metadata only; no provider or real news."""
from dataclasses import replace, FrozenInstanceError
from datetime import datetime, timedelta, timezone
import unittest
from news_source_gate import (JST, Rights, SourceCandidate, Coverage, gate,
                              coverage_reasons)

LOCK = datetime(2026, 10, 23, 21, tzinfo=JST)
T = LOCK - timedelta(minutes=30)
SOURCES = ("SRC_FAKE_A",)


def candidate(**changes):
    values = dict(source_id="SRC_FAKE_A", event_id="NEWS_FAKE_A", edition_id="REV_FAKE_A",
                  issuer_ids=("ISSUER_FAKE_A",), digest="a" * 64,
                  published_at=T, seen_at=T + timedelta(seconds=1),
                  available_at=T + timedelta(seconds=2), recorded_at=T + timedelta(seconds=3),
                  mapping_known_at=T, rights=Rights(True, True, True, known_at=T),
                  pit_edition_id="REV_FAKE_A", pit_verified_at=T + timedelta(seconds=2),
                  category="guidance_revision")
    values.update(changes)
    return SourceCandidate(**values)


def coverage(**changes):
    data = dict(source_id="SRC_FAKE_A", start=LOCK.replace(hour=15, minute=30),
                end=LOCK, status="VERIFIED_OK", recorded_at=T)
    data.update(changes)
    return Coverage(**data)


def checked(item=None, **changes):
    data = dict(lock_at=LOCK, required_sources=SOURCES, coverage=(coverage(),))
    data.update(changes)
    return gate(item or candidate(), **data)


class SourceGateTests(unittest.TestCase):
    def test_valid_metadata(self):
        self.assertEqual(checked().status, "VERIFIED_OK")

    def test_each_clock_at_lock(self):
        for clock in ("published_at", "seen_at", "available_at", "recorded_at"):
            with self.subTest(clock=clock):
                self.assertEqual(checked(candidate(**{clock: LOCK})).status, "HOLD")

    def test_microsecond_before_lock(self):
        t = LOCK - timedelta(microseconds=1)
        x = candidate(published_at=t, seen_at=t, available_at=t, recorded_at=t, pit_verified_at=t)
        self.assertEqual(checked(x).status, "VERIFIED_OK")

    def test_after_lock(self):
        self.assertEqual(checked(candidate(recorded_at=LOCK + timedelta(seconds=1))).status, "HOLD")

    def test_non_monotonic_clock(self):
        self.assertIn("INCONSISTENT_TIMELINE", checked(candidate(seen_at=T - timedelta(seconds=1))).reasons)

    def test_naive_clock_rejected(self):
        with self.assertRaisesRegex(ValueError, "AWARE_CLOCK"):
            candidate(recorded_at=T.replace(tzinfo=None))

    def test_utc_lock_equivalent(self):
        self.assertEqual(checked(lock_at=LOCK.astimezone(timezone.utc)), checked())

    def test_wrong_lock(self):
        with self.assertRaises(ValueError):
            checked(lock_at=LOCK - timedelta(minutes=1))

    def test_missing_source_hold(self):
        self.assertEqual(checked(coverage=()).status, "HOLD")

    def test_required_source_missing_even_candidate_source_ok(self):
        self.assertEqual(checked(required_sources=SOURCES + ("SRC_FAKE_B",)).status, "HOLD")

    def test_unregistered_source(self):
        self.assertIn("SOURCE_NOT_REGISTERED", checked(candidate(source_id="SRC_FAKE_B")).reasons)

    def test_coverage_start_gap(self):
        self.assertEqual(checked(coverage=(coverage(start=LOCK.replace(hour=15, minute=31)),)).status, "HOLD")

    def test_coverage_end_gap(self):
        self.assertEqual(checked(coverage=(coverage(end=LOCK - timedelta(microseconds=1)),)).status, "HOLD")

    def test_internal_coverage_gap(self):
        middle = LOCK.replace(hour=18)
        rows = (coverage(end=middle), coverage(start=middle + timedelta(microseconds=1)))
        self.assertIn("SOURCE_COVERAGE_GAP", checked(coverage=rows).reasons)

    def test_contiguous_intervals(self):
        middle = LOCK.replace(hour=18)
        self.assertEqual(checked(coverage=(coverage(end=middle), coverage(start=middle))).status, "VERIFIED_OK")

    def test_overlapping_outage_not_overridden_by_ok(self):
        rows = (coverage(), coverage(start=T, status="OUTAGE"))
        self.assertIn("SOURCE_OUTAGE_OR_UNKNOWN", checked(coverage=rows).reasons)

    def test_unknown_coverage(self):
        self.assertEqual(checked(coverage=(coverage(status="UNKNOWN"),)).status, "HOLD")

    def test_late_coverage_evidence(self):
        self.assertEqual(checked(coverage=(coverage(recorded_at=LOCK),)).status, "HOLD")

    def test_unknown_mapping(self):
        for changes in ({"mapping_known_at": None}, {"mapping_known_at": LOCK}, {"issuer_ids": ()}):
            self.assertEqual(checked(candidate(**changes)).status, "HOLD")

    def test_multiple_issuers_preserved(self):
        x = candidate(issuer_ids=("ISSUER_FAKE_A", "ISSUER_FAKE_B"))
        self.assertEqual(checked(x).status, "VERIFIED_OK")
        self.assertEqual(len(x.issuer_ids), 2)

    def test_local_rights_independent(self):
        r = Rights(True, True, False, known_at=T)
        self.assertEqual(checked(candidate(rights=r)).status, "VERIFIED_OK")
        self.assertFalse(checked(candidate(rights=r)).external_allowed)
        self.assertEqual(checked(candidate(rights=r), require_external=True).status, "HOLD")

    def test_external_rights_never_replace_local_rights(self):
        for r in (Rights(False, True, True, known_at=T), Rights(True, False, True, known_at=T)):
            self.assertEqual(checked(candidate(rights=r)).status, "HOLD")

    def test_rights_known_at_lock_excluded(self):
        self.assertEqual(checked(candidate(rights=Rights(True, True, True, known_at=LOCK))).status, "HOLD")

    def test_rights_without_clock_unknown(self):
        self.assertEqual(checked(candidate(rights=Rights(True, True, True))).status, "HOLD")

    def test_edition_specific_pit(self):
        self.assertEqual(checked(candidate(edition_id="REV_FAKE_B")).status, "HOLD")

    def test_pit_late_missing_or_before_availability(self):
        for t in (None, LOCK, T):
            self.assertEqual(checked(candidate(pit_verified_at=t)).status, "HOLD")

    def test_flags_strict_and_real_ids_rejected(self):
        for values in ({"synthetic_only": 1}, {"source_id": "REAL"}, {"material_disclosure": 1}):
            with self.assertRaises(ValueError):
                candidate(**values)
        with self.assertRaises(ValueError):
            Rights(local_use=1)

    def test_frozen(self):
        with self.assertRaises(FrozenInstanceError):
            candidate().category = "ordinary"

    def test_invalid_coverage_inputs(self):
        with self.assertRaises(ValueError):
            coverage(end=LOCK.replace(hour=15, minute=30))
        with self.assertRaises(ValueError):
            coverage_reasons((), (), LOCK)

    def test_metadata_errors_do_not_echo_payload(self):
        secret = "SECRET_SYNTHETIC_ONLY"
        with self.assertRaises(ValueError) as caught:
            candidate(source_id=secret)
        self.assertNotIn(secret, str(caught.exception))


if __name__ == "__main__":
    unittest.main()
