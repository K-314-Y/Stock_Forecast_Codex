"""Prospective contracts tested with synthetic data only; no past OOS execution."""
import copy
import json
import statistics as stats
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from research.scanner import holdout
from research.scanner.data import aware
from research.scanner.forward_shadow import contract, engine, metrics, specs, storage
from research.scanner.forward_shadow.__main__ import main

TARGET = '2026-10-19'
FROZEN = aware('2026-10-17T12:00:00+09:00')
MORNING = aware(TARGET+'T08:00:00+09:00')
EVENING = aware(TARGET+'T18:30:00+09:00')


def weekdays(end, n):
    day, result = date.fromisoformat(end), []
    while len(result) < n:
        if day.weekday() < 5:
            result.append(day.isoformat())
        day -= timedelta(days=1)
    return result[::-1]


def raw_bar(ticker, day, j=0, code=0):
    o = 1000.+code*25
    ret = .004+(j % 9)*.001
    return dict(ticker=ticker, session_date=day, source_id='raw',
                open=o, high=o*(1.025+((j*3+code) % 17)*.002), low=o*.99,
                close=o*(1+ret), volume=1_000_000.+code*1000,
                split=1., dividend=0., adjustment_factor=1., open_time=None,
                available_at=day+'T18:00:00+09:00', revision_as_of=day+'T18:00:00+09:00',
                **dict.fromkeys(contract.FLAGS, 'FALSE'))


def snapshot(n=4, history=80):
    days = weekdays(TARGET, history+1)
    members = [dict(ticker=f'{1000+i}', exchange='XTKS', currency='JPY',
                    security_type='ORDINARY_EQUITY') for i in range(n)]
    provider = dict(provider_id='SYNTHETIC_TEST_ONLY', product_tier='TEST', capacity_symbols=500,
                    price_basis='RAW_OHLC', volume_basis='RAW_SHARES', raw_basis_evidence='synthetic',
                    point_in_time_membership='SYNTHETIC', missing_and_halt_status='EXPLICIT',
                    correction_policy='TIMESTAMPED_VINTAGES', rate_limit='TEST', cost='TEST',
                    **dict.fromkeys(contract.PRIORITIES, True))
    source = dict(source_id='raw', provider_id=provider['provider_id'], locator='synthetic://fixture',
                  sha256='a'*64, source_as_of=TARGET+'T07:00:00+09:00',
                  retrieved_at=TARGET+'T07:05:00+09:00')
    return dict(schema_version=contract.SCHEMA, kind='RANKING', target_session=TARGET,
                sessions=days, data_through_session=days[-2], source_as_of=source['source_as_of'],
                provider=provider, sources=[source], calendar_source_id='raw',
                calendar_status='SOURCE_DECLARED_COMPLETE_EXCHANGE_CALENDAR',
                membership_source_id='raw', membership_as_of=source['source_as_of'],
                membership_status='SYNTHETIC_NO_REAL_PIT_CLAIM', members=members,
                bars=[raw_bar(m['ticker'], day, j, i) for i, m in enumerate(members)
                      for j, day in enumerate(days[:-1])])


def outcome_snapshot(ranking_input):
    d = {k: copy.deepcopy(v) for k, v in ranking_input.items() if k not in contract.RANK_FIELDS}
    d.update(kind='OUTCOME', data_through_session=TARGET, source_as_of=TARGET+'T18:10:00+09:00',
             bars=[raw_bar(m['ticker'], TARGET, 81, i) for i, m in enumerate(ranking_input['members'])])
    d['sources'][0].update(source_as_of=d['source_as_of'], retrieved_at=TARGET+'T18:15:00+09:00')
    return d


def synthetic_review(n, differences=None, missing=None):
    """Summary-only synthetic daily entries; never writes or evaluates a historical bar."""
    days = weekdays('2028-12-29', n)
    entries = []
    for i, day in enumerate(days):
        ranking = dict(target_session=day, eligible_n=500, scorable_n=500,
                       input_snapshot={'sessions': days[:i+1]})
        if i == missing:
            entries.append((ranking, None))
            continue
        diff = differences[i] if differences else 1.
        paired = {k: dict(complete_pair=True, **{f+'_difference': diff for f in metrics.METRICS})
                  for k in ('Top10', 'Top5pct', 'Top3')}
        values = {s: {k: dict.fromkeys(metrics.METRICS, 1.+(diff if s == specs.CHALLENGER else 0))
                      for k in ('Top10', 'Top5pct', 'Top3')} for s in specs.SCANNERS}
        entries.append((ranking, dict(rows=[], daily_comparison=dict(paired=paired, metrics=values))))
    return entries


class ShadowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)/'research/scanner'
        self.root.mkdir(parents=True)
        self.root_patch = patch.object(storage, 'SCANNER_ROOT', self.root)
        self.root_patch.start(); self.addCleanup(self.root_patch.stop)
        self.clock_patch = patch.object(engine, 'utc_now', return_value=FROZEN)
        self.clock = self.clock_patch.start(); self.addCleanup(self.clock_patch.stop)
        with patch.object(engine, '_verify_source', return_value={'run_id': 'synthetic_source_only'}):
            engine.create_freezes()
        self.clock.return_value = MORNING
        self.d = snapshot()

    def rank(self, d=None):
        engine.save_ranking(d or self.d)
        return engine.load_ranking(TARGET)

    def finish(self, d=None):
        self.clock.return_value = EVENING
        engine.save_outcome(d or outcome_snapshot(self.d))
        return engine.load_outcome(TARGET)

    def test_freezes_create_only_separate_champion_and_challenger(self):
        f = engine.load_freezes()
        self.assertEqual(f[specs.CHAMPION]['status'], 'RESEARCH_FROZEN_CHAMPION')
        self.assertEqual(f[specs.CHALLENGER]['status'], 'FORWARD_ONLY_CHALLENGER')
        self.assertTrue(f[specs.CHAMPION]['past_oos_validated'])
        self.assertFalse(f[specs.CHALLENGER]['past_oos_validated'])
        self.assertFalse(f[specs.CHALLENGER]['source_is_validation_of_this_scanner'])
        paths = [storage.safe_path('frozen', specs.FILENAMES[s]) for s in specs.SCANNERS]
        before = [p.read_bytes() for p in paths]
        with self.assertRaises(FileExistsError):
            engine.create_freezes()
        self.assertEqual(before, [p.read_bytes() for p in paths])
        self.assertFalse(f[specs.CHAMPION]['official_freeze'])
        self.assertEqual(f[specs.CHAMPION]['oos_conclusion']['comparison'], 'previous_day_range_anomaly > simple')

    def test_each_spec_hash_pinned_and_tampering_rejected_even_if_resealed(self):
        self.assertNotEqual(*specs.spec_hashes().values())
        for scanner in specs.SCANNERS:
            p = storage.safe_path('frozen', specs.FILENAMES[scanner])
            original = p.read_bytes()
            value = json.loads(original); value.pop('artifact_hash')
            value['spec']['range_scale_floor'] = .01
            value['spec_hash'] = specs.digest(value['spec'])
            value['artifact_hash'] = specs.digest(value)
            p.chmod(0o644); p.write_text(json.dumps(value))
            with self.assertRaisesRegex(ValueError, 'FROZEN_SPEC'):
                engine.load_freezes()
            p.write_bytes(original)
        with self.assertRaises(ValueError):
            specs.specification('range-anomaly-3d-v1')

    def test_exact_champion_and_five_daily_own_scales_not_average_range(self):
        for j, b in enumerate(b for b in self.d['bars'] if b['ticker'] == '1000'):
            b['high'] = b['open']*(1.02+j*.001)
        r = self.rank()['rows'][0]
        bars = [b for b in self.d['bars'] if b['ticker'] == r['ticker']]
        ranges = [(b['high']-b['low'])/b['open'] for b in bars]
        i = len(bars)
        values = [ranges[s]/max(stats.median(ranges[s-65:s-5]), .001) for s in range(i-5, i)]
        self.assertAlmostEqual(r['champion_score'], ranges[-1]/stats.median(ranges[i-66:i-6]))
        self.assertAlmostEqual(r['challenger_score'], stats.mean(values))
        self.assertNotAlmostEqual(r['challenger_score'], stats.mean(ranges[-5:])/r['range_anomalies_5d'][-1]['scale'])
        expected_b = max(stats.median(abs(b['close']/b['open']-1) for b in bars[i-65:i-5]), .001)
        self.assertEqual(r['outcome_scale_b'], expected_b)

    def test_champion_matches_existing_holdout_on_synthetic_panel(self):
        from research.scanner.holdout_data import Panel
        from research.scanner.data import assemble, bar
        bars = [(b['ticker'], bar(b, b['session_date'], b['source_id'])) for b in self.d['bars']]
        ds = assemble(bars, self.d['members'], self.d['sessions'], {},
                      {'turnover_basis': 'RAW_CLOSE_TIMES_RAW_VOLUME_PROXY'})
        old = holdout.session_rows(Panel(ds, holdout.config()), len(ds['sessions'])-1, 'B')
        new = self.rank()['rows']
        for a, b in zip(old, new):
            self.assertEqual(a['features']['range_abnormal'], b['champion_score'])
            self.assertEqual(a['scale'], b['outcome_scale_b'])

    def test_input_hash_and_ranking_reproduce_with_reversed_provider_order(self):
        a, bars, h = contract.validate_snapshot(self.d, 'RANKING', MORNING)
        d = copy.deepcopy(self.d)
        for key in ('bars', 'members', 'sources'):
            d[key].reverse()
        b, _, h2 = contract.validate_snapshot(d, 'RANKING', MORNING)
        self.assertEqual(h, h2)
        self.assertEqual(a, b)
        ranking = self.rank(d)
        self.assertEqual(ranking['input_hash'], h)
        self.assertEqual(ranking['scanner_spec_hashes'], specs.spec_hashes())
        self.assertEqual(ranking['rows'], engine._ranking_rows(a, bars)['rows'])

    def test_current_and_future_ohlcv_rejected_before_any_ranking_write(self):
        for day in (TARGET, '2026-10-20'):
            d = copy.deepcopy(self.d); d['bars'].append(raw_bar('1000', day))
            with self.assertRaisesRegex(ValueError, 'OHLCV_LEAKAGE'):
                engine.save_ranking(d)
        self.assertFalse(storage.artifact_path('rankings', TARGET).exists())

    def test_no_backfill_after_cutoff_clock_rollback_or_prefreeze(self):
        for now, error in ((EVENING, 'AFTER_FEATURE_CUTOFF'),
                           (aware('2026-10-20T08:00:00+09:00'), 'NO_BACKFILL')):
            self.clock.return_value = now
            with self.assertRaisesRegex(ValueError, error):
                engine.save_ranking(self.d)
        self.clock.side_effect = [MORNING, aware(TARGET+'T08:16:00+09:00')]
        with self.assertRaisesRegex(ValueError, 'COMMIT_CROSSED_CUTOFF'):
            engine.save_ranking(self.d)
        self.clock.side_effect = [MORNING, aware(TARGET+'T07:59:59+09:00')]
        with self.assertRaisesRegex(ValueError, 'CLOCK_ROLLBACK'):
            engine.save_ranking(self.d)

    def test_publication_guard_after_serialization_and_prefreeze_refusal(self):
        self.clock.side_effect = [MORNING, MORNING, aware(TARGET+'T08:16:00+09:00')]
        with self.assertRaisesRegex(ValueError, 'PUBLICATION_CROSSED_CUTOFF'):
            engine.save_ranking(self.d)
        self.assertFalse(storage.artifact_path('rankings', TARGET).exists())
        self.clock.side_effect = None
        for scanner in specs.SCANNERS:
            p = storage.safe_path('frozen', specs.FILENAMES[scanner])
            value = storage.read_artifact(p); value.pop('artifact_hash')
            value['frozen_at'] = TARGET+'T08:01:00+09:00'
            value['artifact_hash'] = specs.digest(value)
            p.chmod(0o644); p.write_text(json.dumps(value))
        with self.assertRaisesRegex(ValueError, 'PRECEDES_RESEARCH_FREEZE'):
            engine.save_ranking(self.d)

    def test_availability_source_asof_retrieval_and_revision_cutoffs(self):
        mutations = [lambda d: d.update(source_as_of=TARGET+'T08:16:00+09:00'),
                     lambda d: d['sources'][0].update(retrieved_at=TARGET+'T08:16:00+09:00'),
                     lambda d: d['sources'][0].update(source_as_of=TARGET+'T08:16:00+09:00'),
                     lambda d: d['bars'][-1].update(available_at=TARGET+'T08:16:00+09:00'),
                     lambda d: d['bars'][-1].update(revision_as_of=TARGET+'T08:16:00+09:00'),
                     lambda d: d.update(membership_as_of=TARGET+'T08:16:00+09:00')]
        for mutate in mutations:
            d = copy.deepcopy(self.d); mutate(d)
            with self.assertRaises(ValueError):
                engine.save_ranking(d)
        # Exact boundary allowed only when it has actually been observed.
        d = copy.deepcopy(self.d); d['source_as_of'] = TARGET+'T08:15:00+09:00'
        self.clock.return_value = aware(d['source_as_of'])
        self.rank(d)

    def test_raw_basis_provider_priorities_jquants_free_and_stale_provider(self):
        edits = [lambda d: d['provider'].update(price_basis='ADJUSTED'),
                 lambda d: d['provider'].update(volume_basis='ADJUSTED'),
                 lambda d: d['provider'].update(capacity_symbols=6),
                 lambda d: d['provider'].update(provider_id='J-Quants', product_tier='Free'),
                 lambda d: d.update(data_through_session=d['sessions'][-3])]
        edits += [lambda d, k=k: d['provider'].update({k: False}) for k in contract.PRIORITIES]
        for edit in edits:
            d = copy.deepcopy(self.d); edit(d)
            with self.assertRaises(ValueError):
                engine.save_ranking(d)

    def test_provenance_and_raw_schema_required_no_extra_features(self):
        edits = [lambda d: d.update(sources=[]),
                 lambda d: d['sources'][0].update(sha256='bad'),
                 lambda d: d['bars'][0].update(source_id='absent'),
                 lambda d: d['bars'][0].update(adjusted_close=1),
                 lambda d: d['bars'][0].update(close=float('nan')),
                 lambda d: d['bars'].append(copy.deepcopy(d['bars'][0])),
                 lambda d: d['sessions'].pop(-2),
                 lambda d: d['members'].append(copy.deepcopy(d['members'][0]))]
        for edit in edits:
            d = copy.deepcopy(self.d); edit(d)
            with self.assertRaises(ValueError):
                engine.save_ranking(d)
        ranking = self.rank()
        self.assertEqual(ranking['rows'][0]['raw_ohlcv_provenance'], ['raw'])
        self.assertEqual(ranking['source_as_of'], self.d['source_as_of'])

    def test_65_66_69_70_history_keeps_same_universe_no_fill(self):
        for history in (65, 66, 69, 70):
            d = snapshot(history=history)
            d, bars, _ = contract.validate_snapshot(d, 'RANKING', MORNING)
            r = engine._ranking_rows(d, bars)
            self.assertEqual(r['eligible_n'], 4)
            self.assertEqual(r['scorable_n'], 4 if history == 70 else 0)
            self.assertEqual(r['rows'][0]['champion_score'] is not None, history >= 66)
            for s in specs.SCANNERS:
                self.assertEqual(len(r['selections'][s]['Top10']), 4 if history == 70 else 0)

    def test_missing_historical_slot_no_compression_or_scanner_specific_universe(self):
        d = copy.deepcopy(self.d)
        day = d['sessions'][-70]
        d['bars'] = [b for b in d['bars'] if (b['ticker'], b['session_date']) != ('1000', day)]
        r = self.rank(d)
        row = next(r for r in r['rows'] if r['ticker'] == '1000')
        self.assertTrue(row['eligible'])
        self.assertIsNotNone(row['champion_score'])
        self.assertIsNone(row['challenger_score'])
        self.assertEqual(r['eligible_n'], 4); self.assertEqual(r['scorable_n'], 3)
        for s in specs.SCANNERS:
            self.assertNotIn('1000', r['selections'][s]['Top10'])
            self.assertEqual(len(r['selections'][s]['Top10']), 3)

    def test_universe_raw_price_turnover_and_ordinary_stock_filters(self):
        d = copy.deepcopy(self.d)
        for b in d['bars']:
            if b['ticker'] == '1000':
                for k in ('open', 'high', 'low', 'close'):
                    b[k] /= 3
            if b['ticker'] == '1001':
                b['volume'] = 1
        d['members'][2]['security_type'] = 'ETF'
        r = self.rank(d)
        self.assertEqual(r['eligible_tickers'], ['1003'])
        for scanner in specs.SCANNERS:
            self.assertEqual(r['selections'][scanner]['Top10'], ['1003'])

    def test_liquidity_cap_before_shared_scoring_and_top5pct_ceiling(self):
        d = snapshot(n=502, history=70)
        _, bars, _ = contract.validate_snapshot(d, 'RANKING', MORNING)
        r = engine._ranking_rows(d, bars)
        self.assertEqual(r['eligible_n'], 500)
        self.assertEqual(r['scorable_n'], 500)
        for scanner in specs.SCANNERS:
            self.assertEqual(len(r['selections'][scanner]['Top10']), 10)
            self.assertEqual(len(r['selections'][scanner]['Top5pct']), 25)
        d['bars'] = [b for b in d['bars'] if (b['ticker'], b['session_date']) != ('1501', d['sessions'][0])]
        d, bars, _ = contract.validate_snapshot(d, 'RANKING', MORNING)
        incomplete = engine._ranking_rows(d, bars)
        self.assertEqual(incomplete['eligible_n'], 500)
        self.assertEqual(incomplete['scorable_n'], 499)
        self.assertNotIn('1001', incomplete['common_scorable_tickers'])
        self.assertIn('1501', incomplete['eligible_tickers'])
        d = snapshot(n=41)
        _, bars, _ = contract.validate_snapshot(d, 'RANKING', MORNING)
        r = engine._ranking_rows(d, bars)
        self.assertEqual(len(r['selections'][specs.CHAMPION]['Top5pct']), 3)

    def test_ties_deterministic_ticker_order_and_floor(self):
        for b in self.d['bars']:
            b.update(open=1000., high=1000., low=1000., close=1000.)
        r = self.rank()
        for row in r['rows']:
            self.assertEqual(row['champion_score'], 0)
            self.assertEqual(row['challenger_score'], 0)
            self.assertEqual(row['outcome_scale_b'], .001)
            self.assertTrue(row['outcome_scale_floor_applied'])
        self.assertEqual(r['selections'][specs.CHAMPION]['Top10'], ['1000','1001','1002','1003'])

    def test_ranking_duplicate_session_and_outcome_separation_immutable(self):
        r = self.rank(); path = storage.artifact_path('rankings', TARGET)
        before = path.read_bytes()
        self.assertNotIn('abnormal_move', r['rows'][0])
        self.assertNotIn('realized_percentile', r['rows'][0])
        d = copy.deepcopy(self.d); d['bars'][0]['high'] *= 2
        with self.assertRaises(FileExistsError):
            engine.save_ranking(d)
        o = self.finish()
        self.assertEqual(before, path.read_bytes())
        self.assertEqual(o['ranking_artifact_hash'], r['artifact_hash'])
        self.assertEqual(o['ranking_input_hash'], r['input_hash'])
        self.assertEqual(o['scanner_spec_hashes'], r['scanner_spec_hashes'])
        self.assertEqual(o['rows'][0]['large_move_flag'], o['rows'][0]['abnormal_move'] >= 2)
        self.assertEqual(o['rows'][0]['realized_percentile'], .5)  # tied synthetic returns
        with self.assertRaises(FileExistsError):
            engine.save_outcome(outcome_snapshot(self.d))

    def test_outcome_requires_prior_ranking_close_availability_and_binding(self):
        with self.assertRaises(FileNotFoundError):
            self.finish()
        self.clock.return_value = MORNING; self.rank()
        with self.assertRaisesRegex(ValueError, 'BEFORE_SESSION_CLOSE'):
            engine.save_outcome(outcome_snapshot(self.d))
        self.clock.return_value = EVENING
        d = outcome_snapshot(self.d); d['source_as_of'] = TARGET+'T15:00:00+09:00'
        d['sources'][0]['source_as_of'] = d['source_as_of']
        with self.assertRaisesRegex(ValueError, 'OUTCOME_NOT_AVAILABLE'):
            engine.save_outcome(d)
        d = outcome_snapshot(self.d); d['bars'][0]['session_date'] = self.d['sessions'][-2]
        with self.assertRaisesRegex(ValueError, 'OUTCOME_SESSION_MISMATCH'):
            engine.save_outcome(d)

    def test_missing_outcome_keeps_selection_and_precision_bounds(self):
        ranking = self.rank(); d = outcome_snapshot(self.d); d['bars'].pop(0)
        o = self.finish(d)
        missing = next(r for r in o['rows'] if r['ticker'] == '1000')
        self.assertTrue(missing['missing_outcome']); self.assertIsNone(missing['large_move_flag'])
        for s in specs.SCANNERS:
            m = o['daily_comparison']['metrics'][s]['Top10']
            self.assertEqual(m['selected_n'], 4); self.assertEqual(m['missing_n'], 1)
            self.assertLessEqual(m['precision_lower_bound'], m['precision_upper_bound'])
        self.assertFalse(o['daily_comparison']['paired']['Top10']['complete_pair'])
        self.assertEqual(engine.load_ranking(TARGET)['selections'], ranking['selections'])

    def test_zero_volume_and_unknown_halt_flags_are_not_fabricated_labels(self):
        self.rank(); d = outcome_snapshot(self.d)
        d['bars'][0]['volume'] = 0
        d['bars'][1]['halted'] = 'UNKNOWN'
        o = self.finish(d)
        self.assertIsNone(o['rows'][0]['intraday_return'])
        self.assertIsNone(o['rows'][0]['abnormal_move'])
        self.assertEqual(o['rows'][0]['tradability'], 'FALSE')
        self.assertEqual(o['rows'][1]['tradability'], 'UNKNOWN')

    def test_split_reverse_split_and_unknown_split_preserve_raw_intraday(self):
        self.rank(); d = outcome_snapshot(self.d)
        for b, ratio in zip(d['bars'], (2., .1, None, 1.)):
            divisor = ratio or 1.
            for k in ('open', 'high', 'low', 'close'):
                b[k] /= divisor
            b['split'] = ratio
            b['adjustment_factor'] = 1/divisor
        o = self.finish(d)
        for row in o['rows'][:3]:
            self.assertIsNone(row['gap']); self.assertIsNone(row['close_to_close_return'])
            self.assertIsNotNone(row['raw_gap']); self.assertAlmostEqual(row['intraday_return'], .004)
        self.assertAlmostEqual(o['rows'][0]['raw_gap'], 500/self.d['bars'][79]['close']-1)
        self.assertEqual(o['rows'][0]['flags']['split_event'], 'TRUE')
        self.assertEqual(o['rows'][1]['flags']['split_event'], 'TRUE')

    def test_historical_split_same_day_range_ratio_unchanged_no_price_adjustment(self):
        a, bars, _ = contract.validate_snapshot(self.d, 'RANKING', MORNING)
        before = engine._ranking_rows(a, bars)
        d = copy.deepcopy(self.d)
        for b in d['bars']:
            if b['session_date'] >= d['sessions'][-15]:
                for k in ('open', 'high', 'low', 'close'):
                    b[k] /= 2
                b['volume'] *= 2
                b['split'] = 2. if b['session_date'] == d['sessions'][-15] else 1.
        after = self.rank(d)
        for a, b in zip(before['rows'], after['rows']):
            self.assertEqual(a['champion_score'], b['champion_score'])
            self.assertEqual(a['challenger_score'], b['challenger_score'])
            self.assertEqual(a['median_turnover_20d'], b['median_turnover_20d'])

    def test_input_and_artifact_hash_tampering_detected(self):
        self.rank(); p = storage.artifact_path('rankings', TARGET)
        original = p.read_bytes(); p.chmod(0o644)
        d = json.loads(original); d['rows'][0]['champion_score'] += 1
        p.write_text(json.dumps(d))
        with self.assertRaisesRegex(ValueError, 'ARTIFACT_HASH'):
            engine.load_ranking(TARGET)
        d = json.loads(original); d.pop('artifact_hash'); d['input_hash'] = 'b'*64
        d['artifact_hash'] = specs.digest(d); p.write_text(json.dumps(d))
        with self.assertRaisesRegex(ValueError, 'INPUT_HASH'):
            engine.load_ranking(TARGET)
        d = json.loads(original); d.pop('artifact_hash'); d['rows'][0]['champion_rank'] = 999
        d['artifact_hash'] = specs.digest(d); p.write_text(json.dumps(d))
        with self.assertRaisesRegex(ValueError, 'REPRODUCTION'):
            engine.load_ranking(TARGET)

    def test_outcome_tamper_resealed_metrics_and_ranking_binding_rejected(self):
        self.rank(); self.finish()
        p = storage.artifact_path('outcomes', TARGET); original = p.read_bytes(); p.chmod(0o644)
        value = json.loads(original); value.pop('artifact_hash')
        value['ranking_artifact_hash'] = 'b'*64
        value['artifact_hash'] = specs.digest(value); p.write_text(json.dumps(value))
        with self.assertRaisesRegex(ValueError, 'BINDING_MISMATCH'):
            engine.load_outcome(TARGET)
        value = json.loads(original); value.pop('artifact_hash')
        value['daily_comparison']['paired']['Top10']['abnormal_mean_difference'] = 999
        value['artifact_hash'] = specs.digest(value); p.write_text(json.dumps(value))
        with self.assertRaisesRegex(ValueError, 'OUTCOME_REPRODUCTION'):
            engine.load_outcome(TARGET)

    def test_atomic_exclusive_concurrent_writes_and_symlink_path_guard(self):
        p = storage.artifact_path('reviews', 'concurrent')
        def attempt(i):
            try:
                storage.write_once(p, {'n': i}); return True
            except FileExistsError:
                return False
        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(sum(pool.map(attempt, range(10))), 1)
        self.assertIn(storage.read_artifact(p)['n'], range(10))
        with self.assertRaises(ValueError):
            storage.artifact_path('rankings', '../../official')
        folder = storage.safe_path('forward_shadow', 'rankings')
        folder.symlink_to(self.root.parent)
        with self.assertRaisesRegex(ValueError, 'SYMLINK'):
            engine.save_ranking(self.d)

    def test_cli_review_create_only_and_no_provider_fetch_or_replay_option(self):
        self.rank(); self.finish()
        with patch('builtins.print'):
            main(['review', '--review-id', 'pipeline_1'])
        p = storage.artifact_path('reviews', 'pipeline_1')
        r = storage.read_artifact(p)
        self.assertIsNone(r['performance']); self.assertFalse(r['performance_judgment_allowed'])
        self.assertFalse(r['challenger_candidate'])
        self.assertEqual(r['decision'], 'RETAIN_CHAMPION')
        with self.assertRaises(FileExistsError):
            metrics.save_review('pipeline_1')
        with patch('sys.stderr'), self.assertRaises(SystemExit):
            main(['ranking', '--snapshot', 'ignored', '--backdate', TARGET])


class MetricTests(unittest.TestCase):
    def test_daily_metrics_independent_hand_calculation_and_paired_direction(self):
        rows = [dict(ticker=str(i), abnormal_move=float(i), large_move_flag=i >= 2,
                     realized_percentile=i/3) for i in range(4)]
        ranking = dict(target_session=TARGET, eligible_n=4, scorable_n=4, requested_n={'Top10': 2},
                       selections={specs.CHAMPION: {'Top10': ['0','1']},
                                   specs.CHALLENGER: {'Top10': ['2','3']}})
        d = metrics.daily_comparison(ranking, rows)
        m = d['metrics'][specs.CHALLENGER]['Top10']
        self.assertEqual(m['abnormal_mean'], 2.5); self.assertEqual(m['abnormal_median'], 2.5)
        self.assertEqual(m['large_move_precision'], 1)
        self.assertEqual(m['large_move_recall'], 1); self.assertEqual(m['enrichment'], 2)
        self.assertAlmostEqual(m['realized_percentile'], 5/6)
        self.assertEqual(d['paired']['Top10']['abnormal_mean_difference'], 2)
        self.assertTrue(d['paired']['Top10']['complete_pair'])

    def test_30_60_120_249_250_500_review_boundaries_no_early_adoption(self):
        for n in (0, 29, 30, 59, 60, 119, 120, 249, 250, 500):
            r = metrics.summarize(synthetic_review(n))
            self.assertEqual(r['champion'], specs.CHAMPION)
            self.assertEqual(r['performance'] is not None, n >= 60)
            self.assertEqual(r['subperiods'] is not None, n >= 250)
            self.assertEqual(r['performance_judgment_allowed'], n >= 250)
            self.assertEqual(r['challenger_candidate'], n >= 250)
            self.assertFalse(r['automatic_promotion'])

    def test_250_days_criteria_mean_median_winrate_and_consistent_subperiods(self):
        cases = [[-1.]*250, [0.]*250, [-1.]*150+[10.]*100,
                 [-.1]*63+[1.]*187, [1.]*125+[-1.]*125]
        for diff in cases:
            r = metrics.summarize(synthetic_review(250, diff))
            self.assertFalse(r['challenger_candidate'])
            self.assertEqual(r['decision'], 'RETAIN_CHAMPION')
        entries = synthetic_review(250)
        for _, o in entries:
            o['daily_comparison']['paired']['Top5pct']['abnormal_mean_difference'] = -1
        self.assertFalse(metrics.summarize(entries)['challenger_candidate'])

    def test_missing_days_not_counted_as_250_complete_pairs_or_compressed(self):
        r = metrics.summarize(synthetic_review(250, missing=125))
        self.assertEqual(r['complete_paired_sessions'], 249)
        self.assertFalse(r['performance_judgment_allowed'])
        self.assertFalse(r['challenger_candidate'])
        self.assertEqual(len(r['performance']['daily_paired']), 250)
        entries = synthetic_review(251); entries.pop(100)
        r = metrics.summarize(entries)
        self.assertEqual(len(r['pipeline']['missing_ranking_sessions']), 1)
        self.assertFalse(r['challenger_candidate'])


if __name__ == '__main__':
    unittest.main()
