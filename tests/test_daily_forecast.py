"""Synthetic-only daily acceptance tests. All writes stay in TemporaryDirectory."""
import copy
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta, timezone
import json
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from engine import execution_policy as policy
from engine import forward_storage as storage
from engine import forward_trial_inputs as inputs
from engine import forward_trial_forecast as legacy
from engine import minimal_trial as core
from engine import parallel_runner as runner
from engine.input_resolver import InputRoute, InputValue, ResolutionContext, InputResolver
from engine.model_registry import evaluation_label, load_registry
from engine.parallel_data import digest
from tests import test_fresh_ephemeral as fixture

PROJECT = core.ROOT
TARGET, PREVIOUS, NOW = fixture.TARGET, fixture.PREVIOUS, fixture.NOW


class DailyForecastTests(unittest.TestCase):
    write = fixture.EphemeralFreshTests.write

    def setUp(self):
        fixture.EphemeralFreshTests.setUp(self)
        registry = json.loads((PROJECT / 'config/model_registry.json').read_bytes())
        for model in registry['models']:
            for relative in model['logic_hashes']:
                dest = self.root / relative
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes((PROJECT / relative).read_bytes())
        self.registry = self.root / 'config/model_registry.json'
        self.official = next(m for m in registry['models'] if m['role'] == 'OFFICIAL' and m['status'] == 'ACTIVE')
        self.models = [self.official]
        self.write_registry()
        self.store = self.root / 'daily'
        self.now = patch.object(runner, '_now', return_value=NOW.astimezone(timezone.utc)).start()
        self.addCleanup(patch.stopall)

    def write_registry(self):
        self.write(self.registry, dict(schema_version='daily-model-registry-v1', models=self.models))

    def execute(self, **kwargs):
        self.write_registry()
        return runner.run_forward(scope=policy.SCOPE, target_session=TARGET,
                                  fetch_by_ticker=self.fetches, store=self.store, **kwargs)

    def shadow(self, required=None):
        model = dict(copy.deepcopy(self.official), model_id='SHADOW_01', role='SHADOW')
        if required:
            model['required_inputs'] = required
        self.models.append(model)
        return model

    def records(self, run, role='OFFICIAL'):
        return [r for r in run['records'] if r['role'] == role]

    def assert_run(self, run, count=6, role='OFFICIAL'):
        records = self.records(run, role)
        self.assertEqual(sum(r['status'] == 'RUN' for r in records), count, run)
        for row in records:
            if row['status'] == 'RUN':
                record = storage.read_daily_forecast(row['path'])
                self.assertEqual(record['role'], role)
                self.assertEqual(record['record_kind'], 'FORWARD_ORIGINAL')
                self.assertEqual(record['freeze_status'], 'FROZEN')

    def test_real_daily_entry_reuses_formula_and_records_utc_jst_commit(self):
        with patch.dict('os.environ', {'GITHUB_RUN_ID':'42','GITHUB_RUN_ATTEMPT':'2'}):
            run = self.execute()
        self.assert_run(run)
        record = storage.read_daily_forecast(run['records'][0]['path'])
        self.assertEqual(record['percent_probabilities'], {'UP':35,'FLAT':35,'DOWN':30})
        self.assertEqual(record['model_version'], 'equal-linear-pool-v2')
        self.assertEqual(record['executed_at_utc'], '2026-10-13T23:25:00+00:00')
        self.assertEqual(record['executed_at_jst'], NOW.isoformat())
        self.assertEqual(record['cutoff'], '2026-10-13T23:45:00+00:00')
        self.assertEqual(record['git_commit'], 'a'*40)
        self.assertEqual((record['github_run_id'],record['github_run_attempt']), ('42','2'))
        for fetch in self.fetches.values(): fetch.assert_called_once_with()
        text = '\n'.join(p.read_text() for p in self.store.rglob('*.json'))
        for raw in ('secret_body','DO_NOT_PERSIST_PROVIDER_BODY','123.456789','"close":'):
            self.assertNotIn(raw,text)

    def test_case1_target_missing_other_five_run(self):
        self.fetches['8306'] = None
        run = self.execute()
        self.assert_run(run, 5)
        skipped = next(r for r in run['records'] if r['target'] == '8306')
        self.assertEqual((skipped['status'],skipped['reason'],skipped['forecast_status']),
                         ('TARGET_SKIP','NOT_RUN_INPUT_MISSING','NOT_RUN'))

    def test_case2_shadow_input_missing_official_runs(self):
        self.shadow(self.official['required_inputs'] + ['NEWS'])
        routes = inputs.daily_routes(self.fetches)
        routes['NEWS'] = [InputRoute('news', 'TEST', Mock(side_effect=OSError()), target_scoped=False)]
        run = self.execute(routes=routes)
        self.assert_run(run)
        self.assertTrue(all(r['status'] == 'MODEL_SKIP' for r in self.records(run, 'SHADOW')))
        routes['NEWS'][0].fetch.assert_called_once()

    def test_case3_primary_route_failed_fallback_succeeded_and_logged(self):
        routes = inputs.daily_routes(self.fetches)
        failed = Mock(side_effect=OSError('private error must not persist'))
        routes['JP_EQUITY_PRICE_FEATURES'].insert(0, InputRoute('route-a', 'TEST', failed))
        run = self.execute(routes=routes)
        self.assert_run(run)
        ref = storage.read_daily_forecast(run['records'][0]['path'])['input_references']['JP_EQUITY_PRICE_FEATURES']
        self.assertEqual(ref['route'], 'bigdata-fmp-fresh')
        self.assertEqual([a['status'] for a in ref['attempts']], ['UNAVAILABLE','RESOLVED'])
        self.assertNotIn('private error', json.dumps(run))

    def test_case4_all_routes_fail_only_dependent_model_skips(self):
        self.shadow(self.official['required_inputs'] + ['USDJPY'])
        routes = inputs.daily_routes(self.fetches)
        routes['USDJPY'] = [InputRoute(name,'TEST',Mock(side_effect=OSError()),False) for name in ('a','b','c')]
        run = self.execute(routes=routes)
        self.assert_run(run)
        self.assertTrue(all(r['status']=='MODEL_SKIP' for r in self.records(run,'SHADOW')))
        self.assertEqual(len([a for a in run['attempts'] if a['input']=='USDJPY']),3)

    def test_case5_monitor_stop_current_stops_release_retry_ledger_changes_are_irrelevant(self):
        audit = self.root / 'data/jpx_historical_direct'
        audit.mkdir(parents=True)
        monitor = self.root / 'state/jpx_publication_monitor/2026-10-13'
        monitor.mkdir(parents=True)
        for name in ('current_stops_v2.json','generation5.json','retry.json'):
            (audit/name).write_text('corrupt irrelevant audit state')
        for name in ('STOP.json','latest.json','armed.json','context.json'):
            (monitor/name).write_text('changed')
        (self.root/'.forecast_not_run_initialized.json').write_text('changed')
        run=self.execute()
        self.assert_run(run)

    def test_case6_exact_cutoff_no_calls_no_backfill(self):
        for now in (NOW.replace(minute=45), NOW+timedelta(days=1), NOW-timedelta(days=1)):
            self.now.return_value=now.astimezone(timezone.utc)
            run=self.execute()
            self.assert_run(run,0)
            self.assertTrue(all(r['forecast_status']=='NOT_RUN' for r in run['records']))
        for fetch in self.fetches.values(): fetch.assert_not_called()

    def test_case7_frozen_official_unchanged_across_version_and_attempts(self):
        first=self.execute(); self.assert_run(first)
        before={str(p):p.read_bytes() for p in (self.store/TARGET/'OFFICIAL').rglob('*') if p.is_file()}
        for fetch in self.fetches.values(): fetch.reset_mock()
        self.official['version']='equal-linear-pool-v3'
        second=self.execute()
        self.assert_run(second,0)
        self.assertTrue(all(r['reason']=='FORECAST_ALREADY_FROZEN' for r in second['records']))
        self.assertEqual(before,{str(p):p.read_bytes() for p in (self.store/TARGET/'OFFICIAL').rglob('*') if p.is_file()})
        for fetch in self.fetches.values(): fetch.assert_not_called()

    def test_case8_unused_input_never_resolved(self):
        routes=inputs.daily_routes(self.fetches)
        unused=Mock(side_effect=AssertionError('unused input called'))
        routes['NEWS']=[InputRoute('unused','TEST',unused)]
        self.assert_run(self.execute(routes=routes))
        unused.assert_not_called()

    def test_unused_fields_inside_price_input_do_not_affect_model(self):
        routes=inputs.daily_routes(self.fetches)
        fetch=routes['JP_EQUITY_PRICE_FEATURES'][0].fetch
        def with_unused(target,context):
            item=fetch(target,context)
            return replace(item,value=dict(item.value,news=None,unused_candidate=float('nan')))
        routes['JP_EQUITY_PRICE_FEATURES']=[InputRoute('price-with-unused','TEST',with_unused)]
        self.assert_run(self.execute(routes=routes))

    def test_target_nan_wrong_session_and_invalid_timestamp_only_skip_that_target(self):
        for mutation in ('nan','session','timestamp'):
            with self.subTest(mutation=mutation):
                original=copy.deepcopy(self.responses['8306'])
                row=self.responses['8306']['structuredContent']['company_overview']
                if mutation=='nan': row['price']=float('nan')
                elif mutation=='session': row['timestamp']='2026-10-09T15:30:00+09:00'
                else: row['timestamp']='not-a-timestamp'
                self.assert_run(self.execute(targets=['8306','6857']),1)
                self.responses['8306'].clear(); self.responses['8306'].update(original)
                self.store=self.root/('daily-'+mutation)

    def test_official_failure_does_not_promote_or_block_shadow(self):
        self.shadow(self.official['required_inputs'])
        self.official['required_inputs'] = self.official['required_inputs'] + ['UNAVAILABLE']
        run=self.execute()
        self.assert_run(run,0)
        self.assert_run(run,6,'SHADOW')
        self.assertFalse((self.store/TARGET/'OFFICIAL').exists())

    def test_two_shadows_run_without_a_fixed_model_count(self):
        self.shadow(self.official['required_inputs'])
        other=copy.deepcopy(self.models[-1]); other['model_id']='SHADOW_02'; self.models.append(other)
        run=self.execute()
        self.assert_run(run)
        self.assert_run(run,12,'SHADOW')

    def test_one_model_exception_does_not_abort_others(self):
        shadow=self.shadow(); shadow['implementation']='unavailable'
        run=self.execute()
        self.assert_run(run)
        self.assertTrue(all(r['status']=='MODEL_SKIP' for r in self.records(run,'SHADOW')))

    def test_malformed_shadow_registry_row_does_not_block_official(self):
        shadow=self.shadow(); shadow['required_inputs']=[]
        run=self.execute(); self.assert_run(run)
        self.assertTrue(all(r['status']=='MODEL_SKIP' for r in self.records(run,'SHADOW')))

    def test_unhashable_shadow_identity_does_not_abort_official(self):
        for identity in (['broken'], {'broken': 'identity'}):
            with self.subTest(identity=identity):
                self.models = [self.official]
                shadow = self.shadow()
                shadow.update(model_id=identity, implementation='frozen_price9')
                self.models.reverse()
                self.store = self.root / ('daily-' + type(identity).__name__)
                run = self.execute()
                self.assert_run(run)
                self.assertEqual(self.records(run, 'SHADOW')[0]['status'], 'MODEL_SKIP')
                self.assertTrue((self.store / 'runs' / run['run_id'] / 'run.json').exists())

    def test_one_freeze_failure_is_unfrozen_others_continue(self):
        real=storage.seal
        def fail(path,record):
            if path.name=='forecast.json' and record['ticker']=='8306': raise OSError('local failure')
            return real(path,record)
        with patch.object(storage,'seal',side_effect=fail): run=self.execute()
        self.assert_run(run,5)
        row=next(r for r in run['records'] if r['target']=='8306')
        self.assertEqual(row['forecast_status'],'UNFROZEN')
        self.assertFalse((self.store/TARGET/'OFFICIAL/8306').exists())
        self.assertFalse(list(self.store.rglob('.pending-*')))

    def test_failed_parent_sync_after_publish_is_unfrozen_and_preserves_bytes(self):
        real=storage.sync_dir; failed=[False]
        def fail(path):
            if Path(path).name=='OFFICIAL' and not failed[0]:
                failed[0]=True
                raise OSError('injected final sync failure')
            return real(path)
        with patch.object(storage,'sync_dir',side_effect=fail): run=self.execute(targets=['6857','7203'])
        self.assert_run(run,1)
        self.assertEqual(run['records'][0]['forecast_status'],'UNFROZEN')
        self.assertFalse((self.store/TARGET/'OFFICIAL/6857').exists())
        quarantine=list((self.store/TARGET/'OFFICIAL').glob('.unfrozen-*'))
        self.assertEqual(len(quarantine),1)
        with self.assertRaisesRegex(ValueError,'UNFROZEN'): storage.read_daily_forecast(quarantine[0])

    def test_cutoff_during_freeze_refuses_publish_and_no_more_provider_retries(self):
        real=storage.seal
        def late(path,record):
            real(path,record)
            if path.name=='forecast.json': self.now.return_value=NOW.replace(minute=45).astimezone(timezone.utc)
        with patch.object(storage,'seal',side_effect=late): run=self.execute()
        self.assert_run(run,0)
        self.assertEqual(sum(fetch.call_count for fetch in self.fetches.values()),1)
        self.assertTrue(all(r['forecast_status']=='NOT_RUN' for r in run['records']))

    def test_cutoff_during_receipt_write_does_not_freeze(self):
        real = storage.seal
        def late(path, record):
            real(path, record)
            if path.name == 'receipt.json':
                self.now.return_value = NOW.replace(minute=45).astimezone(timezone.utc)
        with patch.object(storage, 'seal', side_effect=late):
            run = self.execute(targets=['6857', '7203'])
        self.assert_run(run, 0)
        self.assertEqual(sum(fetch.call_count for fetch in self.fetches.values()), 1)
        self.assertFalse((self.store / TARGET / 'OFFICIAL/6857').exists())

    def test_rollback_during_final_readback_stops_run(self):
        real = storage.read_daily_forecast
        def rollback(destination):
            record = real(destination)
            self.now.return_value = (NOW - timedelta(seconds=1)).astimezone(timezone.utc)
            return record
        with patch.object(storage, 'read_daily_forecast', side_effect=rollback):
            run = self.execute(targets=['6857'])
        self.assertEqual(run['status'], 'GLOBAL_STOP')
        self.assertEqual(run['reason'], 'SYSTEM_CLOCK_ROLLBACK')
        self.assertFalse((self.store / TARGET / 'OFFICIAL/6857').exists())

    def test_impossible_return_falls_back_to_valid_price_route(self):
        routes = inputs.daily_routes(self.fetches)
        fetch = routes['JP_EQUITY_PRICE_FEATURES'][0].fetch
        def invalid(target, context):
            item = fetch(target, context)
            return replace(item, value=dict(item.value, ret_1d=-2.0))
        routes['JP_EQUITY_PRICE_FEATURES'].insert(0, InputRoute('invalid-return', 'TEST', invalid))
        run = self.execute(routes=routes, targets=['6857'])
        self.assert_run(run, 1)
        record = storage.read_daily_forecast(run['records'][0]['path'])
        self.assertEqual(record['input_references']['JP_EQUITY_PRICE_FEATURES']['route'], 'bigdata-fmp-fresh')

    def test_clock_rollback_is_global_stop(self):
        self.now.side_effect=[NOW.astimezone(timezone.utc), (NOW-timedelta(seconds=1)).astimezone(timezone.utc)]
        run=self.execute()
        self.assertEqual(run['status'],'GLOBAL_STOP')
        self.assertEqual(run['reason'],'SYSTEM_CLOCK_ROLLBACK')
        for fetch in self.fetches.values(): fetch.assert_not_called()

    def test_current_used_input_future_timestamp_skips_only_one_target(self):
        routes=inputs.daily_routes(self.fetches)
        fetch=routes['JP_EQUITY_PRICE_FEATURES'][0].fetch
        def future(target,context):
            item=fetch(target,context)
            return replace(item,available_at=NOW.replace(minute=46).isoformat()) if target=='8306' else item
        routes['JP_EQUITY_PRICE_FEATURES']=[InputRoute('one-future','TEST',future)]
        self.assert_run(self.execute(routes=routes),5)

    def test_naive_clock_is_global_stop(self):
        self.now.return_value=NOW.replace(tzinfo=None)
        run=self.execute()
        self.assertEqual(run['status'],'GLOBAL_STOP')

    def test_run_log_save_failure_does_not_invalidate_forecasts(self):
        real=storage.seal
        def fail(path,record):
            if path.name=='run.json': raise OSError('log failure')
            return real(path,record)
        with patch.object(storage,'seal',side_effect=fail): run=self.execute()
        self.assert_run(run)
        self.assertEqual(run['warnings'],['RUN_AUDIT_SAVE_FAILED'])

    def test_changed_used_input_during_freeze_skips_one_pair(self):
        routes=inputs.daily_routes(self.fetches); real=storage.seal
        target_file=self.root/'target-reference.json'; target_file.write_text('original')
        fetch=routes['JP_EQUITY_PRICE_FEATURES'][0].fetch
        def bound(target,context):
            item=fetch(target,context)
            return replace(item,source_hashes={**item.source_hashes,str(target_file):core.sha256(target_file)}) if target=='6857' else item
        routes['JP_EQUITY_PRICE_FEATURES']=[InputRoute('bound','TEST',bound)]
        def tamper(path,record):
            real(path,record)
            if path.name=='forecast.json' and record['target']=='6857': target_file.write_text('changed')
        with patch.object(storage,'seal',side_effect=tamper): run=self.execute(routes=routes)
        self.assert_run(run,5)

    def test_concurrent_official_attempts_freeze_once_per_target(self):
        self.write_registry()
        def attempt(_):
            return runner.run_forward(scope=policy.SCOPE,target_session=TARGET,fetch_by_ticker=self.fetches,
                                      store=self.store,targets=['6857'])
        with ThreadPoolExecutor(max_workers=2) as pool: runs=list(pool.map(attempt,range(2)))
        self.assertEqual(sum(r['status']=='RUN' for run in runs for r in run['records']),1)
        self.assertEqual(len(list((self.store/TARGET/'OFFICIAL').glob('*/forecast.json'))),1)

    def test_legacy_frozen_forecast_blocks_only_matching_official_target(self):
        cfg=json.loads((self.root/'config/primary_forward_trial_v1.json').read_bytes())
        folder=self.root/cfg['forecast_store']/'old-bundle'; folder.mkdir(parents=True)
        storage.seal(folder/'receipt.json',dict(target_session=TARGET,forecast_ids=['original']))
        storage.seal(folder/'original.json',dict(ticker='8306'))
        before={p.name:p.read_bytes() for p in folder.iterdir()}
        run=self.execute(); self.assert_run(run,5)
        self.assertEqual(before,{p.name:p.read_bytes() for p in folder.iterdir()})

    def test_frozen_record_tamper_is_detected_and_never_overwritten(self):
        run=self.execute(targets=['6857']); self.assert_run(run,1)
        destination=Path(run['records'][0]['path'])
        path=destination/'forecast.json'; path.write_text('{"changed":true}')
        with self.assertRaisesRegex(ValueError,'TAMPER'): storage.read_daily_forecast(destination)
        self.assert_run(self.execute(targets=['6857']),0)
        self.assertEqual(path.read_text(),'{"changed":true}')

    def test_unrelated_history_target_missing_does_not_block_others(self):
        record=core.read_frozen(self.registered)
        del record['stocks']['8306']
        from engine import forward_history as history
        record.pop('hmac_sha256'); record=history._signed(record)
        self.registered.write_bytes(core.canonical_bytes(record))
        self.registered.with_suffix('.sha256').write_text(digest(record)+'\n')
        self.assert_run(self.execute(),5)

    def test_unused_baseline_state_corrupt_does_not_block(self):
        path=self.root/'config/trial_baseline_state_tables_candidate.json'
        value=json.loads(path.read_bytes())
        # All synthetic returns have positive momentum and BULL moving averages.
        value['tables']['6857']['momentum']['NEGATIVE']={'probabilities':None}
        self.write(path,value)
        self.assert_run(self.execute())

    def test_model_logic_hash_change_skips_model_without_stopping_shadow(self):
        self.shadow()
        self.official['logic_hashes']={'models/linear_pool/__init__.py':'0'*64}
        run=self.execute(); self.assert_run(run,0); self.assert_run(run,6,'SHADOW')

    def test_active_official_overlap_skips_officials_shadow_continues(self):
        duplicate=copy.deepcopy(self.official); duplicate['version']='other'; self.models.append(duplicate)
        self.shadow()
        run=self.execute(); self.assert_run(run,0); self.assert_run(run,6,'SHADOW')

    def test_retired_models_are_never_executed(self):
        retired=copy.deepcopy(self.official); retired.update(status='RETIRED',version='older'); self.models.append(retired)
        run=self.execute(); self.assert_run(run); self.assertEqual(len(run['records']),6)

    def test_legacy_entry_and_implicit_replay_are_rejected(self):
        with self.assertRaisesRegex(ValueError,'LEGACY_FORWARD_ENTRY_RETIRED'): legacy.run_forward(None,None,None)
        with self.assertRaisesRegex(ValueError,'SEPARATE_EXPLICIT_API'): self.execute(record_kind='CORRECTED_INPUT_RECALC')

    def test_scheduler_and_production_scope_remain_unchanged(self):
        for flags in (dict(scheduled=True),dict(formal=True)):
            with self.assertRaisesRegex(ValueError,'LOCAL_SCOPE'): self.execute(**flags)
        for fetch in self.fetches.values(): fetch.assert_not_called()

    def test_shadows_missing_frozen_model_skip_before_any_input_call(self):
        registered=json.loads((PROJECT/'config/model_registry.json').read_bytes())['models']
        self.models=[m for m in registered if m['role']=='SHADOW']
        run=self.execute()
        self.assert_run(run,0,'SHADOW')
        self.assertTrue(all(r['reason']=='FROZEN_MODEL_NOT_AVAILABLE' for r in run['records']))
        for fetch in self.fetches.values(): fetch.assert_not_called()

    def test_correction_schema_is_separate_and_metrics_identifiable(self):
        run=self.execute(); self.assert_run(run)
        record=storage.read_daily_forecast(run['records'][0]['path'])
        self.assertIn('original_forecast_id',record)
        self.assertIn('correction_reference',record)
        self.assertEqual(record['primary_evaluation_metric'],'MULTICLASS_BRIER_SUM_NO_DIVISION_BY_3')
        self.assertEqual([evaluation_label(n) for n in (0,19,20,59,60)],
                         ['EXPERIMENTAL','EXPERIMENTAL','EARLY','EARLY','COMPARABLE'])


class ResolverValidationTests(unittest.TestCase):
    def setUp(self):
        self.context=ResolutionContext(TARGET,PREVIOUS,NOW,NOW.replace(minute=45),lambda:NOW)
        self.item=InputValue({'open':100,'high':110,'low':90,'close':105},PREVIOUS,
                             PREVIOUS+'T15:30:00+09:00',NOW.isoformat(),'a'*64,'synthetic')

    def test_invalid_required_inputs_exhaust_route_only(self):
        cases=[replace(self.item,value=None),replace(self.item,value={'open':100,'high':90,'low':95,'close':105}),
               replace(self.item,value=dict(self.item.value,close=float('nan'))),replace(self.item,session='2026-10-09'),
               replace(self.item,observed_at='invalid'),replace(self.item,available_at=NOW.replace(minute=46).isoformat()),
               replace(self.item,observed_at=NOW.replace(tzinfo=None).isoformat())]
        for item in cases:
            with self.subTest(item=item):
                resolver=InputResolver({'JP_EQUITY_OHLC':[InputRoute('bad','TEST',lambda *_:item)]},self.context)
                self.assertIsNone(resolver.resolve('JP_EQUITY_OHLC','6857'))

    def test_price_returns_require_positive_price_ratios(self):
        from tests.test_daily_storage import example_record
        features = example_record()['derived_features']
        for name in ('ret_1d', 'ret_5d', 'momentum_20d', 'momentum_60d'):
            for value in (-2.0, -1.0, -.999, 0., 2.):
                with self.subTest(name=name, value=value):
                    item = replace(self.item, value=dict(features, **{name: value}))
                    resolver = InputResolver({'JP_EQUITY_PRICE_FEATURES': [
                        InputRoute('fixture', 'TEST', lambda *_: item)]}, self.context)
                    resolved = resolver.resolve('JP_EQUITY_PRICE_FEATURES', '6857')
                    self.assertEqual(resolved is not None, value > -1)

    def test_route_retries_are_bounded_and_logged(self):
        fetch=Mock(side_effect=[OSError(),OSError(),self.item])
        resolver=InputResolver({'JP_EQUITY_OHLC':[InputRoute('retry','TEST',fetch,max_attempts=3)]},self.context)
        value=resolver.resolve('JP_EQUITY_OHLC','6857')
        self.assertIsNotNone(value)
        self.assertEqual([a['attempt'] for a in resolver.attempts],[1,2,3])

    def test_invalid_route_then_fallback_valid(self):
        routes=[InputRoute('bad','TEST',lambda *_:replace(self.item,value=None)),InputRoute('good','TEST',lambda *_:self.item)]
        resolver=InputResolver({'JP_EQUITY_OHLC':routes},self.context)
        self.assertEqual(resolver.resolve('JP_EQUITY_OHLC','6857')['route'],'good')


if __name__=='__main__': unittest.main()
