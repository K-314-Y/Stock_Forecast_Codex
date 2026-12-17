"""Only synthetic connector responses and TemporaryDirectory Forecasts."""
import copy
from datetime import timedelta, timezone
import io
import sys
from unittest import TestCase
from unittest.mock import Mock, patch

from engine import minimal_trial as core
from engine.input_resolver import InputResolver, ResolutionContext, utc, InputRoute
from engine.model_registry import load_registry
from providers.jp.bigdata import forward as adapter
from scripts import run_daily_forward as entry
from tests import test_daily_forecast as fixture
from tests.test_fresh_ephemeral import TARGET, PREVIOUS, NOW


class LiveCallbackTests(TestCase):
    # Reuse the established synthetic signed history and registry fixture.
    write = fixture.DailyForecastTests.write
    write_registry = fixture.DailyForecastTests.write_registry
    records = fixture.DailyForecastTests.records
    assert_run = fixture.DailyForecastTests.assert_run
    shadow = fixture.DailyForecastTests.shadow

    def setUp(self):
        fixture.DailyForecastTests.setUp(self)
        self.fetcher = Mock(side_effect=lambda *, ticker, isin: self.fetches[ticker]())

    def resolve(self, routes):
        context = ResolutionContext(TARGET, PREVIOUS, utc(NOW),
                                    utc(TARGET + 'T08:45:00+09:00'), lambda: utc(NOW))
        resolver = InputResolver(routes, context)
        return {ticker: resolver.resolve('JP_EQUITY_PRICE_FEATURES', ticker)
                for ticker in core.CORE}, resolver

    def execute(self, **kwargs):
        self.write_registry()
        return entry.run_daily(TARGET, self.fetcher, store=self.store, **kwargs)

    def test_six_bound_identities_resolve_without_persisting_provider_content(self):
        before = {p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
        resolved, resolver = self.resolve(adapter.daily_routes(self.fetcher))
        for ticker, result in resolved.items():
            self.assertIsNotNone(result)
            self.assertEqual(result['route'], 'bigdata-fmp-fresh')
            self.assertEqual(result['provider'], 'BIGDATA')
            self.assertEqual(result['item'].session, PREVIOUS)
            self.assertEqual(set(result['item'].value), set(core.REQUIRED_FEATURES))
            self.fetcher.assert_any_call(ticker=ticker, isin=adapter.fresh.CORE_ISINS[ticker])
        self.assertEqual(self.fetcher.call_count, 6)
        self.assertEqual([a['status'] for a in resolver.attempts], ['RESOLVED'] * 6)
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()})

    def test_entry_runner_resolver_callback_and_one_target_exception(self):
        self.fetches['8306'].side_effect = OSError('private provider response')
        run = self.execute()
        self.assert_run(run, 5)
        skipped = next(r for r in run['records'] if r['target'] == '8306')
        self.assertEqual((skipped['status'], skipped['reason']),
                         ('TARGET_SKIP', 'NOT_RUN_INPUT_MISSING'))
        self.assertNotIn('private provider response', str(run))
        self.assertEqual(self.fetcher.call_count, 6)

    def test_resolution_exception_is_one_unavailable_target(self):
        self.fetches['8306'].side_effect = RuntimeError('unavailable')
        resolved, resolver = self.resolve(adapter.daily_routes(self.fetcher))
        self.assertEqual([t for t, value in resolved.items() if value is None], ['8306'])
        self.assertEqual(sum(a['status'] == 'RESOLVED' for a in resolver.attempts), 5)

    def test_optional_fresh_retry_recovers_and_exhaustion_skips_only_one_target(self):
        self.fetches['8306'].side_effect = [OSError('not published'), self.responses['8306']]
        unavailable = next(ticker for ticker in core.CORE if ticker != '8306')
        self.fetches[unavailable].side_effect = OSError('not published')
        run = self.execute(fresh_max_attempts=3)
        self.assert_run(run, 5)
        skipped = next(row for row in run['records'] if row['target'] == unavailable)
        self.assertEqual((skipped['status'], skipped['reason']),
                         ('TARGET_SKIP', 'NOT_RUN_INPUT_MISSING'))
        self.assertEqual(self.fetches['8306'].call_count, 2)
        self.assertEqual(self.fetches[unavailable].call_count, 3)
        recovered = [attempt for attempt in run['attempts']
                     if attempt['target'] == '8306' and attempt['route'] == 'bigdata-fmp-fresh']
        self.assertEqual([(attempt['attempt'], attempt['status']) for attempt in recovered],
                         [(1, 'UNAVAILABLE'), (2, 'RESOLVED')])
        self.assertEqual(len(run['local_results']['canonical_forecast_artifacts']), 5)

    def test_fresh_retry_stops_at_cutoff_before_second_callback_or_forecast(self):
        first = core.CORE[0]
        def unavailable_at_cutoff():
            self.now.return_value = utc(TARGET + 'T08:45:00+09:00')
            raise OSError('not published')
        self.fetches[first].side_effect = unavailable_at_cutoff
        with patch.object(entry.parallel_runner, '_daily_predict') as predict:
            run = self.execute(fresh_max_attempts=3)
        self.assert_run(run, 0)
        self.assertEqual(self.fetcher.call_count, 1)
        self.assertTrue(all(row['reason'] == 'FORWARD_CUTOFF_EXCEEDED' for row in run['records']))
        self.assertTrue(all(row['status'] == 'TARGET_SKIP' for row in run['records']))
        predict.assert_not_called()
        self.assertFalse(any(self.store.rglob('record.json')))

    def test_fresh_attempt_setting_does_not_change_other_routes(self):
        routes = adapter.daily_routes(self.fetcher)
        fallback = InputRoute('fallback', 'TEST', Mock(), max_attempts=2)
        routes['JP_EQUITY_PRICE_FEATURES'].append(fallback)
        with patch.object(entry.adapter, 'daily_routes', return_value=routes), \
                patch.object(entry.parallel_runner, 'run_forward', return_value={'warnings': []}) as runner, \
                patch.object(entry.local_results, 'export_run', return_value={}):
            entry.run_daily(TARGET, self.fetcher, store=self.store, fresh_max_attempts=3)
        configured = runner.call_args.kwargs['routes']
        self.assertEqual(configured['JP_EQUITY_PRICE_FEATURES'][0].max_attempts, 3)
        self.assertEqual(routes['JP_EQUITY_PRICE_FEATURES'][0].max_attempts, 1)
        self.assertIs(configured['JP_EQUITY_PRICE_FEATURES'][1], fallback)
        self.assertIs(configured['FROZEN_BASELINE_TABLES'][0], routes['FROZEN_BASELINE_TABLES'][0])

    def test_fresh_attempt_setting_is_bounded_before_retrieval(self):
        for attempts in (0, 4, True, 1.0, '3'):
            with self.subTest(attempts=attempts), \
                    self.assertRaisesRegex(ValueError, 'FRESH_MAX_ATTEMPTS_INVALID'):
                self.execute(fresh_max_attempts=attempts)
        self.fetcher.assert_not_called()

    def test_official_price_unavailable_unrelated_shadow_still_resolves_and_runs(self):
        self.shadow(list(self.official['required_inputs']))
        self.models[-1]['required_inputs'][0] = 'INDEPENDENT_PRICE_FEATURES'
        # This synthetic Shadow uses identical math but an independent concept.
        self.write_registry()
        routes = adapter.daily_routes(self.fetcher)
        original = routes['JP_EQUITY_PRICE_FEATURES'][0].fetch
        routes['JP_EQUITY_PRICE_FEATURES'] = [InputRoute('unavailable', 'TEST', Mock(side_effect=OSError()))]
        routes['INDEPENDENT_PRICE_FEATURES'] = [InputRoute('independent', 'TEST', original)]
        predict = entry.parallel_runner._daily_predict
        def shadow_predict(model, resolved, refs, context):
            if model['role'] == 'SHADOW':
                resolved = dict(resolved, JP_EQUITY_PRICE_FEATURES=resolved['INDEPENDENT_PRICE_FEATURES'])
            return predict(model, resolved, refs, context)
        with patch.object(entry.adapter, 'daily_routes', return_value=routes), \
                patch.object(entry.parallel_runner, '_daily_predict', side_effect=shadow_predict):
            run = self.execute()
        self.assert_run(run, 0)
        self.assert_run(run, 6, 'SHADOW')
        self.assertTrue(all(r['status'] == 'TARGET_SKIP' for r in self.records(run)))
        self.assertNotEqual(run['status'], 'GLOBAL_STOP')

    def test_existing_shadow_missing_estimators_remain_model_skip(self):
        # The fixture registry contains only Official; load the public metadata.
        from tests.test_daily_forecast import PROJECT
        self.models = [copy.deepcopy(m) for m in load_registry(PROJECT / 'config/model_registry.json')
                       if m['status'] == 'ACTIVE']
        for model in self.models:
            for relative in model['logic_hashes']:
                dest = self.root / relative
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes((PROJECT / relative).read_bytes())
        run = self.execute()
        self.assert_run(run)
        shadows = self.records(run, 'SHADOW')
        self.assertEqual(len(shadows), 12)
        self.assertTrue(all((r['status'], r['reason']) ==
                            ('MODEL_SKIP', 'FROZEN_MODEL_NOT_AVAILABLE') for r in shadows))

    def test_fallback_interface_still_tries_next_route(self):
        routes = adapter.daily_routes(self.fetcher)
        routes['JP_EQUITY_PRICE_FEATURES'].insert(0, InputRoute('failed', 'TEST', Mock(side_effect=OSError())))
        resolved, _ = self.resolve(routes)
        for result in resolved.values():
            self.assertEqual(result['route'], 'bigdata-fmp-fresh')
            self.assertEqual([a['status'] for a in result['attempts']], ['UNAVAILABLE', 'RESOLVED'])

    def test_cutoff_and_backfill_guard_before_callback(self):
        for now in (NOW.replace(minute=45), NOW + timedelta(days=1), NOW - timedelta(days=1)):
            self.now.return_value = now.astimezone(timezone.utc)
            self.assert_run(self.execute(), 0)
        self.fetcher.assert_not_called()

    def test_connector_required_and_cli_execution_explicit(self):
        with self.assertRaisesRegex(ValueError, 'AUTHORIZED_LIVE_CONNECTOR_REQUIRED'):
            adapter.daily_routes(None)
        with patch.object(sys, 'stderr', new=io.StringIO()), patch.object(entry.importlib, 'import_module') as load:
            with self.assertRaises(SystemExit):
                entry.main(['--target-session', TARGET, '--fetcher', 'authorized:fetch'])
            load.assert_not_called()

    def test_cli_passes_authorized_callable_to_entry(self):
        module = Mock(fetch=self.fetcher)
        with patch.object(sys, 'stdout', new=io.StringIO()), \
                patch.object(entry.importlib, 'import_module', return_value=module), \
                patch.object(entry, 'run_daily', return_value={'status': 'NOT_RUN'}) as run:
            self.assertEqual(entry.main(['--target-session', TARGET, '--fetcher', 'authorized:fetch', '--execute']), 1)
        run.assert_called_once_with(TARGET, self.fetcher, fresh_max_attempts=1)

    def test_cli_passes_optional_fresh_attempts(self):
        module = Mock(fetch=self.fetcher)
        with patch.object(sys, 'stdout', new=io.StringIO()), \
                patch.object(entry.importlib, 'import_module', return_value=module), \
                patch.object(entry, 'run_daily', return_value={'status': 'NOT_RUN'}) as run:
            self.assertEqual(entry.main(['--target-session', TARGET, '--fetcher', 'authorized:fetch',
                                         '--fresh-max-attempts', '3', '--execute']), 1)
        run.assert_called_once_with(TARGET, self.fetcher, fresh_max_attempts=3)
