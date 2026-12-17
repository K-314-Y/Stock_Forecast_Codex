"""Independent invented cases only; no files, external inputs or network."""
import unittest
from dataclasses import FrozenInstanceError, replace
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import event_challenger as challenger
from event_challenger import (ALLOW, VETO_NEWS, HOLD_COVERAGE_UNKNOWN, JST,
                              EventEvidence, REQUIRED_RISK_KINDS,
                              compare_price_vs_event, decide_event)
from event_contract import (CONFIRMED, CoverageWindow, EventVersion,
                            IssuerMappingVersion, LockContext)
from pipeline_v3 import (INITIAL_CASH, Row, build_rows, execute, select_candidate,
                         split_rows)
from synthetic_fixtures import Bar, make_bars

DAY = date(2025, 11, 4)


def evidence(kind="earnings_release", *, day=DAY, symbol="SYN001", event=False,
             status=None):
    lock_at = datetime.combine(day, datetime.min.time(), JST) + timedelta(hours=21)
    start = lock_at - timedelta(hours=6)
    lock = LockContext(lock_at, "invented-event-" + kind, "invented-issuer-" + symbol,
                       "invented-source", kind, symbol)
    mapping = IssuerMappingVersion("invented-mapping", lock.issuer_id, symbol,
                                   start-timedelta(days=1), None, start, CONFIRMED, True)
    window = CoverageWindow(lock.source_id, lock.issuer_id, kind, start, lock_at,
                            lock_at, status or ("observed" if event else "verified_empty"),
                            CONFIRMED, True)
    versions = ()
    if event:
        versions = (EventVersion(lock.event_id, "invented-r1", 1, lock.issuer_id,
                                 lock.source_id, kind, "released", mapping.mapping_version_id,
                                 start, start, start, CONFIRMED, True),)
    return EventEvidence(lock.issuer_id, symbol, lock.source_id, kind, lock.event_id,
                         versions, (mapping,), (window,), day, start, lock)


def bundle(*, day=DAY, symbol="SYN001", event_kind=None):
    return tuple(evidence(k, day=day, symbol=symbol, event=(k == event_kind))
                 for k in sorted(REQUIRED_RISK_KINDS))


def change(items, changed):
    return tuple(changed if e.kind == changed.kind else e for e in items)


def row(day=DAY, symbol="SYN001", opening=500, close=510, volume=10000,
        previous=500, feature=1):
    label = day + timedelta(days=1)
    while label.weekday() >= 5:
        label += timedelta(days=1)
    bar = Bar(symbol, label, opening, max(opening, close)+5,
              min(opening, close)-5, close, volume)
    return Row(symbol, day, label, (feature, 0., 0.), previous,
               close/previous-1, close/opening-1, bar)


def score(features):
    return features[0]


class EventGateTests(unittest.TestCase):
    def decide(self, items):
        return decide_event("SYN001", DAY, items)

    def test_post_close_observation_window_cannot_shrink_to_last_microsecond(self):
        e = evidence()
        with self.assertRaisesRegex(ValueError, 'INCOMPLETE_POST_CLOSE_OBSERVATION'):
            replace(e, window_start=e.lock.lock_at - timedelta(microseconds=1))
        with self.assertRaisesRegex(ValueError, 'INCOMPLETE_POST_CLOSE_OBSERVATION'):
            replace(e, window_start=e.lock.lock_at - timedelta(hours=1))

    def test_unknown_mapping_cannot_hide_beside_valid_mapping(self):
        for event in (False, True):
            with self.subTest(event=event):
                e = evidence(event=event)
                uncertain = replace(e.mappings[0],
                                    mapping_version_id="unobserved-mapping",
                                    observed_at=None, verified_pit=False)
                decision = self.decide(change(bundle(), replace(
                    e, mappings=e.mappings+(uncertain,))))
                self.assertEqual(decision.status, HOLD_COVERAGE_UNKNOWN)

    def test_future_mapping_observed_only_after_lock_does_not_poison(self):
        e = evidence()
        future = replace(e.mappings[0], mapping_version_id="future-mapping",
                         observed_at=e.lock.lock_at+timedelta(seconds=1))
        self.assertEqual(self.decide(change(bundle(), e)),
                         self.decide(change(bundle(), replace(
                             e, mappings=e.mappings+(future,)))))

    def test_all_four_verified_empty_allow(self):
        self.assertEqual(self.decide(bundle()).status, ALLOW)

    def test_each_material_kind_vetoes(self):
        for kind in REQUIRED_RISK_KINDS:
            with self.subTest(kind=kind):
                self.assertEqual(self.decide(bundle(event_kind=kind)).status, VETO_NEWS)

    def test_missing_kind_holds(self):
        self.assertEqual(self.decide(bundle()[:-1]).status, HOLD_COVERAGE_UNKNOWN)

    def test_observed_without_event_is_unknown(self):
        e = evidence(status="observed")
        self.assertEqual(self.decide(change(bundle(), e)).status, HOLD_COVERAGE_UNKNOWN)

    def test_unknown_does_not_become_news_credit(self):
        items = bundle(event_kind="buyback")
        e = evidence(status="unknown")
        self.assertEqual(self.decide(change(items, e)).status, HOLD_COVERAGE_UNKNOWN)

    def test_duplicate_kind_holds_even_if_identical(self):
        self.assertEqual(self.decide(bundle() + (bundle()[0],)).status, HOLD_COVERAGE_UNKNOWN)

    def test_wrong_ticket_symbol_holds(self):
        self.assertEqual(self.decide(bundle(symbol="SYN002")).status, HOLD_COVERAGE_UNKNOWN)

    def test_wrong_ticket_day_holds(self):
        self.assertEqual(self.decide(bundle(day=DAY+timedelta(days=1))).status,
                         HOLD_COVERAGE_UNKNOWN)

    def test_lock_outage_event_and_empty_hold(self):
        for event in (False, True):
            e = evidence(event=event)
            outage = replace(e.coverage_windows[0], window_start=e.lock.lock_at,
                             window_end=e.lock.lock_at+timedelta(hours=1),
                             status="unavailable")
            e = replace(e, coverage_windows=e.coverage_windows+(outage,))
            self.assertEqual(self.decide(change(bundle(), e)).status, HOLD_COVERAGE_UNKNOWN)

    def test_after_lock_backfill_cannot_prove_empty(self):
        e = evidence()
        e = replace(e, coverage_windows=(replace(e.coverage_windows[0],
                    checked_at=e.lock.lock_at+timedelta(seconds=1)),))
        self.assertEqual(self.decide(change(bundle(), e)).status, HOLD_COVERAGE_UNKNOWN)

    def test_future_correction_does_not_change_decision(self):
        e = evidence(event=True)
        before = self.decide(change(bundle(), e))
        future = e.lock.lock_at+timedelta(seconds=1)
        correction = replace(e.versions[0], revision_id="invented-r2", version=2,
                             published_at=future, first_seen_at=future, available_at=future,
                             verified_pit=False, state="cancelled")
        self.assertEqual(before, self.decide(change(bundle(), replace(
            e, versions=e.versions+(correction,)))))

    def test_future_only_event_unknown(self):
        e = evidence(event=True)
        v = replace(e.versions[0], available_at=e.lock.lock_at+timedelta(seconds=1))
        self.assertEqual(self.decide(change(bundle(), replace(e, versions=(v,)))).status,
                         HOLD_COVERAGE_UNKNOWN)

    def test_exactly_2100_event_is_not_available_in_exclusive_window(self):
        e = evidence(event=True)
        v = replace(e.versions[0], published_at=e.lock.lock_at,
                    first_seen_at=e.lock.lock_at, available_at=e.lock.lock_at)
        # The feed reports 'observed' for the other preceding interval,
        # so after the exact-boundary edition is excluded we HOLD, not veto.
        self.assertEqual(self.decide(change(bundle(), replace(e, versions=(v,)))).status,
                         HOLD_COVERAGE_UNKNOWN)

    def test_exactly_2100_future_event_does_not_poison_empty_coverage(self):
        e = evidence()
        before = self.decide(bundle())
        future = evidence(event=True)
        v = replace(future.versions[0], published_at=e.lock.lock_at,
                    first_seen_at=e.lock.lock_at, available_at=e.lock.lock_at)
        later = replace(e, versions=(v,))
        self.assertEqual(before, self.decide(change(bundle(), later)))

    def test_last_microsecond_before_2100_is_in_news_window(self):
        e = evidence(event=True)
        stamp = e.lock.lock_at-timedelta(microseconds=1)
        v = replace(e.versions[0], published_at=stamp,
                    first_seen_at=stamp, available_at=stamp)
        self.assertEqual(self.decide(change(bundle(), replace(e, versions=(v,)))).status,
                         VETO_NEWS)

    def test_correction_at_boundary_does_not_override_prelock_edition(self):
        e = evidence(event=True)
        at_lock = e.lock.lock_at
        correction = replace(e.versions[0], revision_id="edit-at-lock", version=2,
                             state="cancelled", published_at=at_lock,
                             first_seen_at=at_lock, available_at=at_lock)
        original_decision = self.decide(change(bundle(), e))
        amended = self.decide(change(bundle(), replace(
            e, versions=e.versions + (correction,))))
        self.assertEqual(amended, original_decision)

    def test_utc_and_jst_equivalent(self):
        e = evidence(event=True)
        lock = replace(e.lock, lock_at=datetime(2025, 11, 4, 12, tzinfo=timezone.utc))
        self.assertEqual(self.decide(change(bundle(), e)),
                         self.decide(change(bundle(), replace(e, lock=lock))))

    def test_non_2100_and_wrong_local_date_rejected(self):
        e = evidence()
        for stamp in (e.lock.lock_at+timedelta(seconds=1),
                      e.lock.lock_at+timedelta(days=1)):
            with self.assertRaises(ValueError):
                replace(e, lock=replace(e.lock, lock_at=stamp))

    def test_naive_timestamp_rejected(self):
        with self.assertRaises(ValueError):
            replace(evidence(), window_start=datetime(2025, 11, 4, 15))

    def test_wrong_lock_scopes_rejected(self):
        e = evidence()
        for field, value in (("event_id", "wrong"), ("issuer_id", "wrong"),
                             ("source_id", "wrong"), ("kind", "buyback"),
                             ("symbol", "SYN002")):
            with self.subTest(field=field), self.assertRaises(ValueError):
                replace(e, lock=replace(e.lock, **{field: value}))

    def test_wrong_nested_scopes_rejected(self):
        e = evidence(event=True)
        for field, value in (("event_id", "wrong"), ("source_id", "wrong"),
                             ("issuer_id", "wrong")):
            with self.assertRaises(ValueError):
                replace(e, versions=(replace(e.versions[0], **{field: value}),))
        with self.assertRaises(ValueError):
            replace(e, mappings=(replace(e.mappings[0], symbol="SYN002"),))
        with self.assertRaises(ValueError):
            replace(e, coverage_windows=(replace(e.coverage_windows[0], source_id="wrong"),))

    def test_rights_and_pit_fail_closed(self):
        for event in (False, True):
            for field, value in (("rights_class", "unverified"), ("verified_pit", False)):
                e = evidence(event=event)
                for collection in ("coverage_windows", "mappings") + (("versions",) if event else ()):
                    changed = replace(getattr(e, collection)[0], **{field: value})
                    bad = replace(e, **{collection: (changed,)})
                    self.assertEqual(self.decide(change(bundle(), bad)).status,
                                     HOLD_COVERAGE_UNKNOWN)

    def test_cancelled_event_has_separate_conservative_reason(self):
        e = evidence(event=True)
        e = replace(e, versions=(replace(e.versions[0], state="cancelled"),))
        d = self.decide(change(bundle(), e))
        self.assertEqual(d.status, VETO_NEWS)
        self.assertIn((e.kind, "CANCELLED_EVENT_CONSERVATIVE_VETO"), d.reasons)

    def test_schedule_is_never_confirmed_release(self):
        with self.assertRaises(ValueError):
            evidence("earnings_schedule", event=True)
        e = evidence(event=True)
        e = replace(e, versions=(replace(e.versions[0], state="scheduled"),))
        self.assertEqual(self.decide(change(bundle(), e)).status, HOLD_COVERAGE_UNKNOWN)

    def test_conflicting_revision_holds(self):
        e = evidence(event=True)
        conflict = replace(e.versions[0], state="cancelled")
        e = replace(e, versions=e.versions+(conflict,))
        self.assertEqual(self.decide(change(bundle(), e)).status, HOLD_COVERAGE_UNKNOWN)

    def test_event_with_empty_coverage_contradiction_holds(self):
        self.assertEqual(self.decide(change(bundle(), evidence(event=True,
                         status="verified_empty"))).status, HOLD_COVERAGE_UNKNOWN)

    def test_immutable_and_no_mutable_containers(self):
        e = evidence()
        with self.assertRaises(FrozenInstanceError):
            e.symbol = "SYN002"
        with self.assertRaises(ValueError):
            replace(e, versions=[])

    def test_holdout_evidence_rejected(self):
        with self.assertRaises(ValueError):
            evidence(day=date(2026, 4, 1))


class ComparisonTests(unittest.TestCase):
    def run_case(self, rows, events=None):
        if events is None:
            events = {r.asof: bundle(day=r.asof, symbol=r.symbol) for r in rows}
        return compare_price_vs_event(rows, score, events)

    def test_invalid_price_score_nan_inf_bool_or_string_rejected(self):
        for value in (float('nan'), float('inf'), True, "1"):
            with self.subTest(type=type(value).__name__), self.assertRaises(ValueError):
                compare_price_vs_event([row()], lambda _x: value, {DAY: bundle()})

    def test_veto_not_credited_when_b_cannot_afford_a_ticket(self):
        d2 = DAY+timedelta(days=1)
        rows = [row(opening=500, close=1000),
                row(day=d2, opening=1600, close=1200, previous=1400)]
        result = self.run_case(rows, {DAY: bundle(event_kind="buyback"),
                                      d2: bundle(day=d2, event_kind="buyback")})
        self.assertEqual(result["paired"][1]["a_status"], "FILLED")
        self.assertEqual(result["paired"][1]["b_skipped_counterfactual_status"],
                         "NO_FILL_FUNDING")
        self.assertEqual(result["news_veto"]["a_filled"], 2)
        self.assertEqual(result["news_veto"]["b_counterfactual_unfillable"], 1)
        self.assertEqual(result["news_veto"]["avoided_loss_count"], 0)

    def test_b_only_counterfactual_gain_counted_even_when_a_unfillable(self):
        d2 = DAY+timedelta(days=1)
        rows = [row(opening=500, close=200),
                row(day=d2, opening=1300, close=1350, previous=1000)]
        result = self.run_case(rows, {DAY: bundle(event_kind="buyback"),
                                      d2: bundle(day=d2, event_kind="buyback")})
        self.assertEqual(result["paired"][1]["a_status"], "NO_FILL_FUNDING")
        self.assertEqual(result["paired"][1]["b_skipped_counterfactual_status"], "FILLED")
        self.assertEqual(result["news_veto"]["missed_gain_count"], 1)
        self.assertGreater(result["news_veto"]["missed_gain_amount"], 0)

    def test_empty_coverage_paths_identical_and_baseline_unchanged(self):
        rows = [row(), row(day=DAY+timedelta(days=1), close=490)]
        snapshot = tuple(rows)
        result = self.run_case(rows)
        cash = INITIAL_CASH
        for r in rows:
            chosen = select_candidate([r], cash, score)
            cash, _, _ = execute(chosen, cash)
        self.assertEqual(result["a"]["cash"], cash)
        self.assertEqual(result["a"], result["b"])
        self.assertEqual(tuple(rows), snapshot)
        self.assertIs(challenger.select_candidate, select_candidate)
        self.assertIs(challenger.execute, execute)

    def test_veto_exact_ticket_no_alternative_and_score_only_once_per_row(self):
        rows = [row(feature=10, close=490), row(symbol="SYN002", feature=2)]
        calls = []
        def scoring(features):
            calls.append(features)
            return score(features)
        result = compare_price_vs_event(rows, scoring,
                    {DAY: bundle(event_kind="buyback")})
        paired = result["paired"][0]
        self.assertEqual(paired["symbol"], "SYN001")
        self.assertEqual(paired["b_status"], VETO_NEWS)
        self.assertEqual(result["b"]["trades"], 0)
        self.assertEqual(len(calls), 2)

    def test_news_loss_and_missed_gain_counted_separately(self):
        rows = [row(close=490), row(day=DAY+timedelta(days=1), close=510)]
        result = self.run_case(rows, {r.asof: bundle(day=r.asof, event_kind="buyback")
                                      for r in rows})
        metrics = result["news_veto"]
        self.assertEqual(metrics["avoided_loss_count"], 1)
        self.assertEqual(metrics["missed_gain_count"], 1)
        self.assertAlmostEqual(metrics["avoided_loss_amount"], -result["paired"][0]["a_profit"])
        self.assertAlmostEqual(metrics["missed_gain_amount"], result["paired"][1]["a_profit"])

    def test_unknown_metrics_not_news_avoidance(self):
        result = self.run_case([row(close=490)], {})
        self.assertEqual(result["news_veto"]["skips"], 0)
        self.assertEqual(result["news_veto"]["avoided_loss_count"], 0)
        self.assertEqual(result["coverage_hold"]["negative_a_outcome_count"], 1)
        self.assertNotIn("avoided_loss_count", result["coverage_hold"])

    def test_unknown_missed_gain_reported_separately(self):
        result = self.run_case([row(close=510)], {})
        self.assertEqual(result["coverage_hold"]["missed_gain_count"], 1)
        self.assertEqual(result["news_veto"]["missed_gain_count"], 0)

    def test_b_funding_failure_after_a_gains(self):
        d2 = DAY+timedelta(days=1)
        rows = [row(close=800), row(day=d2, opening=1600, close=1610, previous=1400)]
        result = self.run_case(rows, {DAY: bundle(event_kind="buyback"), d2: bundle(day=d2)})
        self.assertEqual(result["paired"][1]["a_status"], "FILLED")
        self.assertEqual(result["paired"][1]["b_status"], "NO_FILL_FUNDING")
        self.assertNotEqual(result["a"]["cash"], result["b"]["cash"])

    def test_b_can_fill_same_ticket_when_a_cannot(self):
        d2 = DAY+timedelta(days=1)
        rows = [row(close=200), row(day=d2, opening=1300, close=1310, previous=1000)]
        result = self.run_case(rows, {DAY: bundle(event_kind="buyback"), d2: bundle(day=d2)})
        self.assertEqual(result["paired"][1]["a_status"], "NO_FILL_FUNDING")
        self.assertEqual(result["paired"][1]["b_status"], "FILLED")

    def test_a_no_candidate_b_must_not_substitute_with_more_cash(self):
        d2 = DAY+timedelta(days=1)
        rows = [row(close=200), row(day=d2, previous=1300)]
        result = self.run_case(rows, {DAY: bundle(event_kind="buyback"), d2: bundle(day=d2)})
        self.assertEqual(result["paired"][1]["a_status"], "NO_CANDIDATE")
        self.assertEqual(result["paired"][1]["b_status"], "NO_CANDIDATE")

    def test_zero_volume_no_fill_never_credited_as_avoided_loss(self):
        result = self.run_case([row(volume=0, close=200)], {DAY: bundle(event_kind="buyback")})
        self.assertEqual(result["a"]["reasons"], {"NO_FILL_ZERO_VOLUME": 1})
        self.assertEqual(result["news_veto"]["a_unfilled"], 1)
        self.assertEqual(result["news_veto"]["avoided_loss_count"], 0)

    def test_b_no_fill_causes_preserved(self):
        for volume in (0, 100):
            result = self.run_case([row(volume=volume)])
            self.assertEqual(result["a"]["reasons"], result["b"]["reasons"])
            self.assertEqual(result["b"]["trades"], 0)

    def test_holdout_and_train_days_rejected(self):
        for day in (date(2026, 4, 1), date(2025, 10, 30)):
            with self.assertRaises(ValueError):
                self.run_case([row(day=day)], {})

    def test_duplicate_real_source_and_label_misalignment_rejected(self):
        r = row()
        bad_rows = ([r, r], [replace(r, next_bar=replace(r.next_bar, source="REAL"))],
                    [replace(r, label_day=r.asof)],
                    [replace(r, next_bar=replace(r.next_bar, symbol="SYN002"))],
                    [replace(r, label_day=date(2026, 4, 1),
                             next_bar=replace(r.next_bar, session=date(2026, 4, 1)))],
                    [replace(r, label_day=DAY+timedelta(days=2),
                             next_bar=replace(r.next_bar, session=DAY+timedelta(days=2)))])
        for rows in bad_rows:
            with self.assertRaises(ValueError):
                self.run_case(rows, {})

    def test_future_ohlc_and_labels_do_not_change_event_decision(self):
        e = {DAY: bundle(event_kind="buyback")}
        first = self.run_case([row(close=200)], e)
        other = replace(row(close=900, volume=0), r_cc=123, r_oc=-987)
        second = self.run_case([other], e)
        self.assertEqual(first["paired"][0]["decision"], second["paired"][0]["decision"])
        self.assertEqual(first["paired"][0]["symbol"], second["paired"][0]["symbol"])

    def test_max_end_of_day_drawdown_each_path(self):
        d2 = DAY+timedelta(days=1)
        result = self.run_case([row(close=200), row(day=d2, close=510)],
                              {DAY: bundle(event_kind="buyback"), d2: bundle(day=d2)})
        self.assertGreater(result["a"]["max_eod_drawdown_jpy"], 0)
        self.assertEqual(result["b"]["max_eod_drawdown_jpy"], 0)
        self.assertAlmostEqual(result["a"]["max_eod_drawdown_pct"],
                               result["a"]["max_eod_drawdown_jpy"]/INITIAL_CASH)

    def test_paired_counts_and_cash_reconcile(self):
        rows = [row(), row(day=DAY+timedelta(days=1))]
        result = self.run_case(rows)
        self.assertEqual(sum(result["paired_counts"].values()), len(rows))
        for side in ("a", "b"):
            self.assertAlmostEqual(INITIAL_CASH+sum(p[side+"_profit"] for p in result["paired"]),
                                   result[side]["cash"])
            self.assertEqual(result[side]["trades"]+result[side]["no_trade"], len(rows))

    def test_generated_validation_fixtures_without_model_fit(self):
        _, validation = split_rows(build_rows(make_bars()))
        result = compare_price_vs_event(validation, score, {})
        self.assertGreater(result["sessions"], 20)
        self.assertEqual(result["b"]["trades"], 0)
        self.assertEqual(result["news_veto"]["skips"], 0)

    def test_no_io_and_no_authorization_or_proof_claims(self):
        with patch("builtins.open", side_effect=AssertionError("NO IO")):
            result = self.run_case([row()])
        for key in ("synthetic_only", "holdout_untouched"):
            self.assertIs(result[key], True)
        for key in ("rights_verified", "pit_verified", "forward_authorized",
                    "forward_eligible", "official", "causal_effect_estimated", "predictive_proof"):
            self.assertIs(result[key], False)
        self.assertFalse(any("mse" in key.lower() for key in result))

    def test_extra_evidence_day_rejected(self):
        with self.assertRaises(ValueError):
            self.run_case([row()], {date(2026, 4, 1): ()})


if __name__ == "__main__":
    unittest.main()
