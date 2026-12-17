"""Synthetic-only tests. Run directly with Python -B; no pipeline imports."""

from dataclasses import FrozenInstanceError, replace
from datetime import date, datetime, timezone, timedelta
import unittest
from unittest.mock import patch

from event_contract import (
    CONFIRMED, CoverageWindow, EventVersion, IssuerMappingVersion, LockContext,
    decide_coverage, next_business_day, select_visible_revision, select_actionable_revision,
)


def ts(hour=20, minute=0):
    return datetime(2032, 6, 18, hour, minute, tzinfo=timezone(timedelta(hours=9)))


class ContractTests(unittest.TestCase):
    def setUp(self):
        self.lock = LockContext(ts(21), "event-fixture", "issuer-fixture",
                                "source-fixture", "earnings_release", "SYMBOL_FAKE")
        self.mapping = IssuerMappingVersion(
            "mapping-fixture", "issuer-fixture", "SYMBOL_FAKE", ts(0), None,
            ts(1), CONFIRMED, True)
        self.event = EventVersion(
            "event-fixture", "edition-alpha", 1, "issuer-fixture", "source-fixture",
            "earnings_release", "released", "mapping-fixture", ts(18), ts(19),
            ts(20), CONFIRMED, True)
        self.coverage = CoverageWindow(
            "source-fixture", "issuer-fixture", "earnings_release", ts(17),
            ts(20), ts(21), "verified_empty", CONFIRMED, True)

    def select(self, *events, mappings=None):
        return select_visible_revision(list(events), self.lock,
                                       [self.mapping] if mappings is None else mappings)

    def cover(self, *windows, **kwargs):
        args = dict(source="source-fixture", issuer="issuer-fixture",
                    kind="earnings_release", window_start=ts(17),
                    window_end=ts(20), lock=self.lock)
        args.update(kwargs)
        return decide_coverage(list(windows), **args)

    def revision(self, **kwargs):
        args = dict(revision_id="edition-beta", version=2, state="revised",
                    published_at=ts(20), first_seen_at=ts(20), available_at=ts(20))
        args.update(kwargs)
        return replace(self.event, **args)

    def actionable(self, windows, event=None):
        return select_actionable_revision(
            [self.event if event is None else event], self.lock,
            [self.mapping], windows, ts(17))

    def test_actionable_requires_observed_coverage(self):
        good = replace(self.coverage, window_end=ts(21),
                       checked_at=ts(21), status="observed")
        self.assertEqual(self.actionable([good]).status, "ELIGIBLE")
        self.assertEqual(self.actionable([]).status, "UNKNOWN")
        self.assertIsNone(self.actionable([]).chosen)

    def test_actionable_rejects_outage_at_lock(self):
        good = replace(self.coverage, window_end=ts(21),
                       checked_at=ts(21), status="observed")
        outage = CoverageWindow("source-fixture", "issuer-fixture",
                                "earnings_release", ts(20, 30), ts(22),
                                ts(20, 30), "unavailable", CONFIRMED, True)
        self.assertEqual(self.actionable([good, outage]).status, "UNKNOWN")
        self.assertIsNone(self.actionable([good, outage]).chosen)
        # Version's timestamp alone is not an actionable decision.
        self.assertEqual(self.select(self.event).status, "ELIGIBLE")

    def test_actionable_after_lock_backfill_cannot_repair_outage(self):
        good = replace(self.coverage, window_end=ts(21),
                       checked_at=ts(21), status="observed")
        outage = CoverageWindow("source-fixture", "issuer-fixture",
                                "earnings_release", ts(20, 30), ts(22),
                                ts(20, 30), "unavailable", CONFIRMED, True)
        before = self.actionable([good, outage])
        repair = replace(good, checked_at=ts(22),
                         window_start=ts(17))
        self.assertEqual(before, self.actionable([good, outage, repair]))

    def test_actionable_coverage_scope_and_event_conflict(self):
        good = replace(self.coverage, window_end=ts(21),
                       checked_at=ts(21), status="observed")
        self.assertEqual(self.actionable([replace(good, source_id="wrong")]).status,
                         "UNKNOWN")
        self.assertEqual(self.actionable([replace(good, issuer_id="wrong")]).status,
                         "UNKNOWN")
        self.assertEqual(self.actionable([replace(good, kind="buyback")]).status,
                         "UNKNOWN")
        self.assertEqual(self.actionable([replace(good, status="verified_empty")]).status,
                         "BLOCKED")

    def test_actionable_outage_lock_boundary_half_open(self):
        good = replace(self.coverage, window_end=ts(21),
                       checked_at=ts(21), status="observed")
        starts_at_lock = CoverageWindow("source-fixture", "issuer-fixture",
             "earnings_release", ts(21), ts(22), ts(21),
             "unavailable", CONFIRMED, True)
        self.assertEqual(self.actionable([good, starts_at_lock]).status,
                         "UNKNOWN")
        # Outage ending strictly before observation window is not active now.
        ended = CoverageWindow("source-fixture", "issuer-fixture",
             "earnings_release", ts(15), ts(17), ts(15),
             "unavailable", CONFIRMED, True)
        self.assertEqual(self.actionable([good, ended]).status, "ELIGIBLE")

    def test_normal_edition(self):
        result = self.select(self.event)
        self.assertEqual(result.status, "ELIGIBLE")
        self.assertEqual(result.chosen, self.event)

    def test_publication_after_lock(self):
        self.assertEqual(self.select(replace(self.event, published_at=ts(22))).status,
                         "UNKNOWN")

    def test_seen_after_lock(self):
        self.assertIsNone(self.select(replace(self.event, first_seen_at=ts(22))).chosen)

    def test_available_after_lock(self):
        self.assertEqual(self.select(replace(self.event, available_at=ts(22))).status,
                         "UNKNOWN")

    def test_missing_first_observation(self):
        self.assertEqual(self.select(replace(self.event, first_seen_at=None)).reason,
                         "MISSING_EDITION_TIMESTAMP")

    def test_missing_publication(self):
        self.assertEqual(self.select(replace(self.event, published_at=None)).status,
                         "UNKNOWN")

    def test_missing_availability(self):
        self.assertEqual(self.select(replace(self.event, available_at=None)).status,
                         "UNKNOWN")

    def test_utc_jst_same_instant(self):
        utc = replace(self.event, published_at="2032-06-18T09:00:00+00:00",
                      first_seen_at="2032-06-18T10:00:00Z",
                      available_at="2032-06-18T11:00:00+00:00")
        self.assertEqual(self.select(utc), self.select(self.event))

    def test_naive_datetime_rejected(self):
        with self.assertRaisesRegex(ValueError, "^INVALID_TIMESTAMP$"):
            replace(self.event, published_at=datetime(2032, 6, 18, 18))

    def test_naive_iso_rejected(self):
        with self.assertRaisesRegex(ValueError, "^INVALID_TIMESTAMP$"):
            replace(self.lock, lock_at="2032-06-18T21:00:00")

    def test_date_only_publication_rejected(self):
        with self.assertRaisesRegex(ValueError, "^INVALID_TIMESTAMP$"):
            replace(self.event, published_at="2032-06-18")

    def test_fold_rejected(self):
        with self.assertRaisesRegex(ValueError, "^INVALID_TIMESTAMP$"):
            replace(self.event, first_seen_at=ts().replace(fold=1))

    def test_reversed_observation_order(self):
        result = self.select(replace(self.event, first_seen_at=ts(17)))
        self.assertEqual(result.reason, "INVALID_EDITION_CHRONOLOGY")
        self.assertIsNone(result.chosen)

    def test_reversed_availability_order(self):
        self.assertEqual(self.select(replace(self.event, available_at=ts(18))).status,
                         "BLOCKED")

    def test_inclusive_2100_boundary(self):
        edition = replace(self.event, published_at=ts(21), first_seen_at=ts(21),
                          available_at=ts(21))
        self.assertEqual(self.select(edition).chosen, edition)

    def test_microsecond_after_boundary(self):
        self.assertEqual(self.select(replace(
            self.event, available_at=ts(21) + timedelta(microseconds=1))).status,
            "UNKNOWN")

    def test_post_lock_correction_keeps_old(self):
        correction = self.revision(published_at=ts(22), first_seen_at=ts(22),
                                   available_at=ts(22))
        self.assertEqual(self.select(self.event, correction), self.select(self.event))

    def test_pre_lock_correction_chosen(self):
        correction = self.revision()
        self.assertEqual(self.select(self.event, correction).chosen, correction)

    def test_unverified_correction_cannot_borrow_old_pit(self):
        result = self.select(self.event, self.revision(verified_pit=False))
        self.assertEqual(result.status, "UNKNOWN")
        self.assertIsNone(result.chosen)

    def test_missing_correction_timestamp_cannot_borrow_old(self):
        self.assertEqual(self.select(self.event, self.revision(first_seen_at=None)).status,
                         "UNKNOWN")

    def test_unconfirmed_correction_rights_block(self):
        self.assertEqual(self.select(self.event, self.revision(
            rights_class="unverified")).status, "BLOCKED")

    def test_contradictory_same_revision(self):
        conflict = replace(self.event, state="cancelled")
        self.assertEqual(self.select(self.event, conflict).reason, "REVISION_CONFLICT")

    def test_duplicate_identical_revision_is_idempotent(self):
        self.assertEqual(self.select(self.event, self.event), self.select(self.event))

    def test_future_conflicting_duplicate_does_not_change_lock(self):
        future = replace(self.event, state="cancelled", published_at=ts(22),
                         first_seen_at=ts(22), available_at=ts(22))
        self.assertEqual(self.select(self.event, future), self.select(self.event))

    def test_duplicate_version_rank_conflict(self):
        self.assertEqual(self.select(self.event, self.revision(version=1)).status,
                         "BLOCKED")

    def test_revision_chronology_inconsistent(self):
        bad = self.revision(published_at=ts(17), first_seen_at=ts(19), available_at=ts(20))
        self.assertEqual(self.select(self.event, bad).reason,
                         "INVALID_REVISION_CHRONOLOGY")

    def test_revision_seen_chronology_inconsistent(self):
        old = replace(self.event, first_seen_at=ts(20), available_at=ts(20))
        bad = self.revision(published_at=ts(18), first_seen_at=ts(19), available_at=ts(20))
        self.assertEqual(self.select(old, bad).reason, "INVALID_REVISION_CHRONOLOGY")

    def test_cancelled_is_visible_state_not_no_event(self):
        result = self.select(self.event, self.revision(state="cancelled"))
        self.assertEqual(result.status, "ELIGIBLE")
        self.assertEqual(result.chosen.state, "cancelled")
        self.assertFalse(result.chosen.is_actual_release)

    def test_date_only_schedule_retained(self):
        planned = replace(self.event, kind="earnings_schedule", state="scheduled",
                          scheduled_for=date(2032, 6, 21))
        result = select_visible_revision([planned], replace(self.lock,
            kind="earnings_schedule"), [self.mapping])
        self.assertEqual(result.chosen.scheduled_for, date(2032, 6, 21))
        self.assertIs(type(result.chosen.scheduled_for), date)
        self.assertFalse(result.chosen.is_actual_release)

    def test_schedule_changed_before_lock(self):
        first = replace(self.event, kind="earnings_schedule", state="scheduled",
                        scheduled_for=date(2032, 6, 21))
        later = replace(self.revision(), kind="earnings_schedule",
                        scheduled_for=date(2032, 6, 22))
        result = select_visible_revision([first, later], replace(self.lock,
            kind="earnings_schedule"), [self.mapping])
        self.assertEqual(result.chosen.scheduled_for, date(2032, 6, 22))
        self.assertFalse(result.chosen.is_actual_release)

    def test_schedule_changed_after_lock_keeps_original_date(self):
        first = replace(self.event, kind="earnings_schedule", state="scheduled",
                        scheduled_for=date(2032, 6, 21))
        later = replace(self.revision(published_at=ts(22), first_seen_at=ts(22),
                        available_at=ts(22)), kind="earnings_schedule",
                        scheduled_for=date(2032, 6, 22))
        result = select_visible_revision([first, later], replace(self.lock,
            kind="earnings_schedule"), [self.mapping])
        self.assertEqual(result.chosen.scheduled_for, date(2032, 6, 21))

    def test_planned_state_not_actual_even_with_release_kind(self):
        self.assertFalse(replace(self.event, state="scheduled").is_actual_release)

    def test_injected_holiday_calendar(self):
        calendar = [date(2032, 6, 18), date(2032, 6, 22), date(2032, 6, 23)]
        self.assertEqual(next_business_day(date(2032, 6, 18), calendar),
                         date(2032, 6, 22))

    def test_calendar_unsorted_rejected(self):
        with self.assertRaisesRegex(ValueError, "^INVALID_CALENDAR$"):
            next_business_day(date(2032, 6, 18), [date(2032, 6, 23), date(2032, 6, 22)])

    def test_calendar_duplicates_rejected(self):
        with self.assertRaisesRegex(ValueError, "^INVALID_CALENDAR$"):
            next_business_day(date(2032, 6, 18), [date(2032, 6, 22)] * 2)

    def test_calendar_exhausted(self):
        with self.assertRaisesRegex(ValueError, "^CALENDAR_EXHAUSTED$"):
            next_business_day(date(2032, 6, 18), [])

    def test_mapping_future_observation(self):
        self.assertEqual(self.select(self.event, mappings=[replace(
            self.mapping, observed_at=ts(22))]).status, "UNKNOWN")

    def test_future_conflicting_mapping_id_ignored(self):
        future = replace(self.mapping, observed_at=ts(22), symbol="FAKE_FUTURE")
        self.assertEqual(self.select(self.event, mappings=[self.mapping, future]),
                         self.select(self.event))

    def test_mapping_missing_observation(self):
        self.assertEqual(self.select(self.event, mappings=[replace(
            self.mapping, observed_at=None)]).status, "UNKNOWN")

    def test_mapping_future_validity(self):
        self.assertEqual(self.select(self.event, mappings=[replace(
            self.mapping, valid_from=ts(22))]).status, "UNKNOWN")

    def test_mapping_expiry_exclusive(self):
        self.assertEqual(self.select(self.event, mappings=[replace(
            self.mapping, valid_until=ts(21))]).status, "UNKNOWN")

    def test_ambiguous_mapping(self):
        other = replace(self.mapping, mapping_version_id="mapping-other", symbol="FAKE_OTHER")
        self.assertEqual(self.select(self.event, mappings=[self.mapping, other]).reason,
                         "AMBIGUOUS_MAPPING")

    def test_mapping_duplicate_conflict(self):
        other = replace(self.mapping, observed_at=ts(2))
        self.assertEqual(self.select(self.event, mappings=[other, self.mapping]).reason,
                         "MAPPING_CONFLICT")

    def test_mapping_reference_required(self):
        self.assertEqual(self.select(replace(self.event,
            mapping_version_id="mapping-missing")).status, "UNKNOWN")

    def test_mapping_wrong_symbol(self):
        self.assertEqual(self.select(self.event, mappings=[replace(
            self.mapping, symbol="FAKE_OTHER")]).reason, "MAPPING_MISMATCH")

    def test_mapping_rights(self):
        self.assertEqual(self.select(self.event, mappings=[replace(
            self.mapping, rights_class="unverified")]).status, "BLOCKED")

    def test_mapping_pit(self):
        self.assertEqual(self.select(self.event, mappings=[replace(
            self.mapping, verified_pit=False)]).status, "UNKNOWN")

    def test_verified_empty_exact(self):
        self.assertEqual(self.cover(self.coverage).status, "verified_empty")

    def test_verified_empty_superset(self):
        self.assertEqual(self.cover(replace(self.coverage, window_start=ts(16))).status,
                         "verified_empty")

    def test_coverage_observed(self):
        self.assertEqual(self.cover(replace(self.coverage, status="observed")).status,
                         "observed")

    def test_coverage_scope_limited(self):
        for field, value in [("source_id", "other-source"), ("issuer_id", "other-issuer"),
                             ("kind", "buyback")]:
            with self.subTest(field=field):
                self.assertEqual(self.cover(replace(self.coverage, **{field: value})).status,
                                 "unknown")

    def test_coverage_partial(self):
        self.assertEqual(self.cover(replace(self.coverage, window_start=ts(18))).reason,
                         "INCOMPLETE_COVERAGE")

    def test_coverage_not_stitched(self):
        left = replace(self.coverage, window_end=ts(18))
        right = replace(self.coverage, window_start=ts(18))
        self.assertEqual(self.cover(left, right).status, "unknown")

    def test_source_offline_unknown(self):
        self.assertEqual(self.cover(replace(self.coverage, status="unavailable")).status,
                         "unknown")

    def test_source_unknown(self):
        self.assertEqual(self.cover(replace(self.coverage, status="unknown")).status,
                         "unknown")

    def test_coverage_missing(self):
        self.assertEqual(self.cover().status, "unknown")

    def test_empty_events_not_no_event(self):
        self.assertEqual(self.select().status, "UNKNOWN")
        self.assertEqual(self.cover().status, "unknown")
        self.assertIsNone(self.select().chosen)

    def test_coverage_does_not_rely_on_event_presence(self):
        self.assertEqual(self.select().status, "UNKNOWN")
        self.assertEqual(self.cover(self.coverage).status, "verified_empty")

    def test_coverage_rights_unconfirmed(self):
        self.assertEqual(self.cover(replace(self.coverage, rights_class="unverified")).status,
                         "unknown")

    def test_coverage_pit_false(self):
        self.assertEqual(self.cover(replace(self.coverage, verified_pit=False)).status,
                         "unknown")

    def test_coverage_future_check(self):
        self.assertEqual(self.cover(replace(self.coverage, checked_at=ts(22))).status,
                         "unknown")

    def test_coverage_missing_check(self):
        self.assertEqual(self.cover(replace(self.coverage, checked_at=None)).status,
                         "unknown")

    def test_coverage_check_before_window_end(self):
        self.assertEqual(self.cover(replace(self.coverage, checked_at=ts(19))).status,
                         "unknown")

    def test_coverage_conflicting_status(self):
        self.assertEqual(self.cover(self.coverage, replace(
            self.coverage, status="observed")).reason, "COVERAGE_CONFLICT")

    def test_future_window_cannot_be_empty(self):
        self.assertEqual(self.cover(self.coverage, window_end=ts(22)).status, "unknown")

    def test_event_rights_unconfirmed(self):
        self.assertEqual(self.select(replace(self.event, rights_class="unverified")).status,
                         "BLOCKED")

    def test_event_pit_false(self):
        self.assertEqual(self.select(replace(self.event, verified_pit=False)).status,
                         "UNKNOWN")

    def test_future_additions_preserve_all_locked_results(self):
        baseline = self.select(self.event)
        future = self.revision(published_at=ts(22), first_seen_at=ts(22),
                               available_at=ts(22), rights_class="unverified")
        future_mapping = replace(self.mapping, mapping_version_id="future-mapping",
                                 symbol="FAKE_FUTURE", observed_at=ts(22))
        self.assertEqual(self.select(future, self.event,
            mappings=[future_mapping, self.mapping]), baseline)
        self.assertEqual(self.cover(self.coverage, replace(self.coverage,
            checked_at=ts(22), status="unavailable")), self.cover(self.coverage))

    def test_future_additions_preserve_unknown(self):
        self.assertEqual(self.select(self.revision(available_at=ts(22))), self.select())
        self.assertEqual(self.cover(replace(self.coverage, checked_at=ts(22))), self.cover())

    def test_input_order_deterministic(self):
        correction = self.revision()
        self.assertEqual(self.select(correction, self.event), self.select(self.event, correction))

    def test_foreign_event_not_selected(self):
        self.assertEqual(self.select(replace(self.event, event_id="other-event")).status,
                         "UNKNOWN")

    def test_same_event_scope_conflict(self):
        self.assertEqual(self.select(self.event, replace(self.event,
            issuer_id="other-issuer")).reason, "EVENT_SCOPE_CONFLICT")

    def test_frozen_contracts(self):
        for obj, field, value in [(self.event, "state", "cancelled"),
                                  (self.mapping, "symbol", "FAKE_OTHER"),
                                  (self.lock, "event_id", "other"),
                                  (self.coverage, "status", "unknown")]:
            with self.subTest(contract=type(obj).__name__):
                with self.assertRaises(FrozenInstanceError):
                    setattr(obj, field, value)

    def test_invalid_intervals(self):
        with self.assertRaisesRegex(ValueError, "^INVALID_INTERVAL$"):
            replace(self.coverage, window_end=ts(17))
        with self.assertRaisesRegex(ValueError, "^INVALID_INTERVAL$"):
            replace(self.mapping, valid_until=ts(0))

    def test_invalid_revision_rank(self):
        for rank in (0, -1, True, "2"):
            with self.subTest(rank=rank):
                with self.assertRaisesRegex(ValueError, "^INVALID_VERSION$"):
                    replace(self.event, version=rank)

    def test_invalid_coverage_status_fixed_exception(self):
        with self.assertRaisesRegex(ValueError, "^INVALID_COVERAGE$"):
            replace(self.coverage, status=[])

    def test_boolean_pit_required(self):
        for obj in (self.event, self.coverage, self.mapping):
            with self.subTest(contract=type(obj).__name__):
                with self.assertRaisesRegex(ValueError, "^INVALID_FLAGS$"):
                    replace(obj, verified_pit=1)

    def test_fixed_exception_no_caller_text(self):
        with self.assertRaises(ValueError) as error:
            replace(self.event, published_at="synthetic-sensitive-marker")
        self.assertEqual(str(error.exception), "INVALID_TIMESTAMP")

    def test_nested_input_rejected_without_recursion(self):
        circular = []
        circular.append(circular)
        with self.assertRaisesRegex(ValueError, "^INVALID_INPUT$"):
            select_visible_revision(circular, self.lock, [self.mapping])

    def test_paths_not_treated_as_input_sources(self):
        with self.assertRaisesRegex(ValueError, "^INVALID_INPUT$"):
            select_visible_revision("synthetic-path", self.lock, [self.mapping])
        with self.assertRaisesRegex(ValueError, "^INVALID_INPUT$"):
            decide_coverage("synthetic-path", "s", "i", "other", ts(17), ts(20), ts(21))

    def test_lazy_input_not_executed(self):
        def forbidden_iterator():
            raise AssertionError("ITERATOR_EXECUTED")
            yield self.event
        with self.assertRaisesRegex(ValueError, "^INVALID_INPUT$"):
            select_visible_revision(forbidden_iterator(), self.lock, [self.mapping])

    def test_functions_require_no_file_io(self):
        with patch("builtins.open", side_effect=AssertionError("IO_FORBIDDEN")):
            self.assertEqual(self.select(self.event).status, "ELIGIBLE")
            self.assertEqual(self.cover(self.coverage).status, "verified_empty")
            self.assertEqual(next_business_day(date(2032, 6, 18),
                [date(2032, 6, 22)]), date(2032, 6, 22))


if __name__ == "__main__":
    unittest.main()
