"""Fresh market-time boundaries; mock callbacks and temporary history only."""
from datetime import datetime, timedelta, timezone
import itertools
import json
import unittest
from unittest.mock import Mock, patch

from engine import execution_policy as policy
from engine import forward_trial_inputs as inputs
from engine import fresh_bridge as fresh
from engine import minimal_trial as core
from engine.input_resolver import InputResolver, ResolutionContext, utc
from providers.jp.bigdata import forward as adapter
from tests import test_fresh_ephemeral as fixture

TARGET, PREVIOUS = '2026-10-16', '2026-10-15'
EXECUTION = datetime(2026, 10, 16, 8, 25, tzinfo=fresh.JST)
CUTOFF = EXECUTION.replace(hour=8, minute=45)
PROVIDER = datetime(2026, 10, 15, 15, 30, tzinfo=fresh.JST)


class FreshTimezoneTests(unittest.TestCase):
    def consume(self, provider=PROVIDER, execution=EXECUTION, *, started=None,
                completed=None, reference=None, cutoff=CUTOFF, previous=PREVIOUS):
        started = execution.astimezone(timezone.utc) if started is None else started
        completed = started if completed is None else completed
        reference = completed if reference is None else reference
        response = dict(structuredContent=dict(company_overview=dict(
            isin=fresh.CORE_ISINS['6857'], price=123, timestamp=provider.isoformat(),
            currency='JPY', exchange='JPX', source=dict(provider_id='FMP'))))
        fetch = Mock(return_value=response)
        with patch.object(fresh, '_receipt_now', side_effect=[started, completed, reference]):
            ticket = fresh.capture_fresh_close('6857', PREVIOUS, fetch)
            result = fresh.consume_fresh_close(ticket, '6857', previous, execution, cutoff)
        fetch.assert_called_once_with()
        return result

    def test_A_oct16_0825_jst_accepts_oct15_2325_utc_retrieval(self):
        retrieved = EXECUTION.astimezone(timezone.utc)
        self.assertEqual(retrieved.isoformat(), '2026-10-15T23:25:00+00:00')
        self.assertNotEqual(retrieved.date(), EXECUTION.date())
        close, audit = self.consume(started=retrieved)
        self.assertEqual(close, 123)
        self.assertEqual(audit['retrieved_at'], retrieved.isoformat())
        self.assertEqual(audit['PIT_validation'], 'PASS')

    def test_B_1800_previous_close_before_0830_execution(self):
        self.assertEqual(self.consume(PROVIDER.replace(hour=18),
                                     EXECUTION.replace(minute=30))[0], 123)

    def test_C_D_E_F_previous_session_window_boundaries(self):
        for stamp, accepted in (
                (PROVIDER - timedelta(seconds=1), False),
                (PROVIDER, True),
                (PROVIDER.replace(hour=23, minute=59, second=59), True),
                (EXECUTION.replace(hour=0, minute=0), False)):
            for zone in (fresh.JST, timezone.utc):
                with self.subTest(stamp=stamp, zone=zone):
                    if accepted:
                        self.assertEqual(self.consume(stamp.astimezone(zone))[0], 123)
                    else:
                        with self.assertRaisesRegex(ValueError, 'BRIDGE_UNVALIDATED_OR_STALE'):
                            self.consume(stamp.astimezone(zone))

    def test_G_H_cutoff_is_exclusive_in_both_timezones(self):
        for delta, accepted in ((-1, True), (0, False), (1, False)):
            execution = CUTOFF + timedelta(seconds=delta)
            for zone in (fresh.JST, timezone.utc):
                with self.subTest(delta=delta, zone=zone):
                    if accepted:
                        self.assertEqual(self.consume(execution=execution,
                                                      cutoff=CUTOFF.astimezone(zone))[0], 123)
                    else:
                        with self.assertRaisesRegex(ValueError, 'POST_GENERATION_OR_REUSED_FRESH_INPUT'):
                            self.consume(execution=execution, cutoff=CUTOFF.astimezone(zone))

    def test_I_provider_timestamp_after_retrieval_is_rejected(self):
        with self.assertRaisesRegex(ValueError, 'BRIDGE_UNVALIDATED_OR_STALE'):
            self.consume(provider=EXECUTION + timedelta(seconds=1))
        # Isolate PIT from the provider session check: same valid session date,
        # but a timestamp after retrieval is still rejected.
        with self.assertRaisesRegex(ValueError, 'BRIDGE_UNVALIDATED_OR_STALE'):
            self.consume(provider=PROVIDER.replace(hour=18), execution=PROVIDER)

    def test_J_naive_provider_acquisition_execution_and_cutoff_rejected(self):
        cases = (
            dict(provider=PROVIDER.replace(tzinfo=None)),
            dict(started=EXECUTION.replace(tzinfo=None)),
            dict(completed=EXECUTION.replace(tzinfo=None)),
            dict(execution=EXECUTION.replace(tzinfo=None), started=utc(EXECUTION)),
            dict(cutoff=CUTOFF.replace(tzinfo=None)),
        )
        for kwargs in cases:
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(
                    ValueError, 'NAIVE_|BRIDGE_ACQUISITION_CLOCK_INVALID'):
                self.consume(**kwargs)

    def test_equivalent_utc_jst_representations_have_identical_results(self):
        for provider_zone, receipt_zone, execution_zone, cutoff_zone in itertools.product(
                (timezone.utc, fresh.JST), repeat=4):
            with self.subTest(zones=(provider_zone, receipt_zone, execution_zone, cutoff_zone)):
                close, audit = self.consume(
                    provider=PROVIDER.astimezone(provider_zone),
                    started=EXECUTION.astimezone(receipt_zone),
                    execution=EXECUTION.astimezone(execution_zone),
                    cutoff=CUTOFF.astimezone(cutoff_zone))
                self.assertEqual(close, 123)
                self.assertEqual(utc(audit['retrieved_at']), utc(EXECUTION))

    def test_retrieval_must_start_after_execution_and_finish_by_reference(self):
        for kwargs in (
                dict(started=utc(EXECUTION) - timedelta(seconds=1)),
                dict(reference=utc(EXECUTION) - timedelta(seconds=1))):
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(
                    ValueError, 'POST_GENERATION_OR_REUSED_FRESH_INPUT'):
                self.consume(**kwargs)
        self.assertEqual(self.consume(started=utc(EXECUTION) + timedelta(seconds=1))[0], 123)

    def test_different_jst_days_rejected_even_when_utc_dates_match(self):
        midnight = EXECUTION.replace(hour=0, minute=0)
        later = midnight + timedelta(days=1)
        self.assertEqual(utc(later).date(), midnight.date())
        with self.assertRaisesRegex(ValueError, 'POST_GENERATION_OR_REUSED_FRESH_INPUT'):
            self.consume(execution=midnight, started=utc(later), cutoff=later + timedelta(hours=9))

    def test_previous_session_uses_validated_market_calendar(self):
        calendar = policy.validated_calendar()
        self.assertEqual(fresh.expected_previous(calendar, TARGET), PREVIOUS)
        self.assertEqual(fresh.expected_previous(calendar, '2026-10-13'), '2026-10-09')
        self.assertEqual(fresh.expected_previous(calendar, '2026-10-19'), '2026-10-16')
        with self.assertRaisesRegex(ValueError, 'TARGET_NOT_VALIDATED_JPX_SESSION'):
            fresh.expected_previous(calendar, '2026-10-18')
        with self.assertRaisesRegex(ValueError, 'BRIDGE_TICKER_SESSION_MISMATCH'):
            self.consume(previous='2026-10-14')


class FreshTimezoneResolutionTests(unittest.TestCase):
    write = fixture.EphemeralFreshTests.write

    def setUp(self):
        fixture.EphemeralFreshTests.setUp(self)
        self.clock.return_value = utc(EXECUTION)
        # Advance only the temporary signed history fixture to the day before
        # the required Fresh session; no production history is loaded or edited.
        self.calendar['jp_sessions'] += [PREVIOUS, TARGET]
        calendar_path = self.root / 'analysis/calendar_validation_2026-09-12.json'
        self.write(calendar_path, self.calendar)
        for rows in self.history.values():
            rows += [dict(session_date=day, close=125 + i)
                     for i, day in enumerate(('2026-10-13', '2026-10-14'))]
        source = self.root / 'history-preparation.json'
        self.write(source, dict(stocks=self.history))
        preparation_path = self.root / 'preparation.json'
        preparation = json.loads(preparation_path.read_bytes())
        preparation.update(history_through='2026-10-14',
                           validated_close_history_reference=dict(path=str(source), sha256=core.sha256(source)))
        self.write(preparation_path, preparation)
        rules_path = self.root / 'config/forward_trial_execution_policy.json'
        rules = json.loads(rules_path.read_bytes())
        rules.update(historical_through='2026-10-14',
                     historical_snapshot='data/forward_trial_history/2026-10-14/history.json',
                     approved_preparation_sha256=core.sha256(preparation_path),
                     calendar_sha256=core.sha256(calendar_path))
        self.write(rules_path, rules)
        inputs.register_validated_history(preparation_path)
        for response in self.responses.values():
            response['structuredContent']['company_overview']['timestamp'] = utc(PROVIDER).isoformat()
        self.fetcher = Mock(side_effect=lambda *, ticker, isin: self.fetches[ticker]())

    def resolve(self):
        calendar = policy.validated_calendar()
        previous = fresh.expected_previous(calendar, TARGET)
        context = ResolutionContext(TARGET, previous, utc(EXECUTION), utc(CUTOFF), self.clock)
        resolver = InputResolver(adapter.daily_routes(self.fetcher), context)
        before = {p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
        # Input readiness stops at the resolver, before any model calculation.
        with patch('engine.parallel_runner.run_forward', side_effect=AssertionError('FORECAST_FORBIDDEN')):
            resolved = {ticker: resolver.resolve('JP_EQUITY_PRICE_FEATURES', ticker) for ticker in core.CORE}
            tables = {ticker: resolver.resolve('FROZEN_BASELINE_TABLES', ticker) for ticker in core.CORE}
        self.assertTrue(all(result is not None for result in tables.values()))
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()})
        self.assertEqual(self.fetcher.call_count, 6)
        for ticker in core.CORE:
            self.fetcher.assert_any_call(ticker=ticker, isin=fresh.CORE_ISINS[ticker])
        return resolved, resolver

    def test_oct16_core6_mock_fresh_resolves_to_price_features_without_forecast(self):
        resolved, resolver = self.resolve()
        for ticker, result in resolved.items():
            self.assertIsNotNone(result, ticker)
            self.assertEqual(result['item'].session, PREVIOUS)
            self.assertEqual(set(result['item'].value), set(core.REQUIRED_FEATURES))
            self.assertEqual(result['item'].metadata['audit']['PIT_validation'], 'PASS')
            self.assertEqual(result['item'].available_at, utc(EXECUTION).isoformat())
        self.assertEqual([a['status'] for a in resolver.attempts], ['RESOLVED'] * 12)

    def test_invalid_8306_fresh_leaves_other_five_inputs_ready(self):
        self.responses['8306']['structuredContent']['company_overview']['timestamp'] = (
            PROVIDER - timedelta(seconds=1)).isoformat()
        resolved, resolver = self.resolve()
        self.assertEqual([t for t, result in resolved.items() if result is None], ['8306'])
        self.assertEqual(sum(a['status'] == 'RESOLVED' for a in resolver.attempts), 11)
        self.assertEqual(sum(a['status'] == 'UNAVAILABLE' for a in resolver.attempts), 1)


if __name__ == '__main__':
    unittest.main()
