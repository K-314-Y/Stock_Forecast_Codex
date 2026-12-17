"""Synthetic safety/correctness checks. No real-data performance claims."""
import copy
import csv
import gzip
import json
import math
import statistics as stats
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from . import holdout as h, holdout_data as hd, holdout_metrics as hm
from .test_scanner import fixture


def raw_fixture(tickers=12, length=180):
    ds = fixture(tickers, length)
    ds['metadata'].update(volume_basis='RAW_SHARES', turnover_basis='RAW_CLOSE_TIMES_RAW_VOLUME_PROXY')
    return ds


def write_input(root, ds):
    manifest = dict(provider='SYNTHETIC_NOT_REAL_MARKET', retrieved_at='2026-10-16T18:00:00+09:00',
        price_basis='RAW_OHLC', volume_basis='RAW_SHARES', raw_basis_evidence='SYNTHETIC_GENERATOR',
        turnover_basis=ds['metadata']['turnover_basis'], universe_point_in_time_status='FIXED_CURRENT_UNIVERSE',
        session_calendar_status='SYNTHETIC_WEEKDAYS_NOT_JPX', members=ds['members'], sessions=ds['sessions'])
    (root/'manifest.json').write_text(json.dumps(manifest))
    with (root/'bars.csv').open('w', newline='') as stream:
        fields = ['ticker', 'session_date', 'open', 'high', 'low', 'close', 'volume', 'trading_value',
                  'split', 'dividend', 'available_at', 'adjusted_close']
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for (ticker, day), bar in sorted(ds['bars'].items()):
            writer.writerow(dict({k:bar.get(k) for k in fields if k not in ('ticker', 'adjusted_close')},
                                 ticker=ticker, adjusted_close='1'))
    return root/'bars.csv', root/'manifest.json'


class CausalHoldoutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ds = raw_fixture()
        cls.panel = hd.Panel(cls.ds, h.config())

    def test_split_is_calendar_based_65_then_60_40(self):
        split = hd.split_sessions(self.ds['sessions'])
        self.assertEqual([len(split[k]) for k in ('burn_in', 'dev', 'test')], [65, 69, 46])
        self.assertLess(split['dev'][-1], split['test'][0])
        self.assertEqual(sum((split[k] for k in ('burn_in', 'dev', 'test')), []), self.ds['sessions'])

    def test_exact_scale_previous_abnormal_volume_range_and_turnover_boundaries(self):
        i = 100
        p = self.panel.tickers['1000']
        raw = self.panel.scales('1000', i)
        self.assertAlmostEqual(raw['A'], stats.stdev(p['oc'][i-20:i]))
        self.assertAlmostEqual(raw['B'], stats.median(abs(v) for v in p['oc'][i-65:i-5]))
        q = sorted(abs(v) for v in p['oc'][i-65:i-5])
        pos = 59*.67
        expected_c = q[math.floor(pos)] + (q[math.ceil(pos)]-q[math.floor(pos)])*(pos-math.floor(pos))
        self.assertAlmostEqual(raw['C'], expected_c)
        row = h.session_rows(self.panel, i, 'B')[0]
        self.assertAlmostEqual(row['features']['previous_abnormal'], abs(p['oc'][i-1])/max(stats.median(abs(v) for v in p['oc'][i-66:i-6]), .001))
        self.assertAlmostEqual(row['features']['volume_ratio'], p['volumes'][i-1]/stats.median(p['volumes'][i-21:i-1]))
        self.assertAlmostEqual(row['features']['range_abnormal'], p['ranges'][i-1]/max(stats.median(p['ranges'][i-66:i-6]), .001))
        self.assertAlmostEqual(row['median_turnover_20d'], stats.median(p['turnover'][i-20:i]))

    def test_universe_uses_raw_close_and_exact_liquidity_boundaries(self):
        ds = copy.deepcopy(self.ds)
        i = 100
        for j in range(i-20, i):
            row = ds['bars']['1000', ds['sessions'][j]]
            row.update(open=500., high=500., low=500., close=500., volume=1_000_000.)
        panel = hd.Panel(ds, h.config())
        row = h.universe_row(panel, '1000', i)
        self.assertEqual(row['universe_status'], 'ELIGIBLE')
        ds['bars']['1000', ds['sessions'][i-1]]['close'] = 499.99
        row = h.universe_row(hd.Panel(ds, h.config()), '1000', i)
        self.assertIn('RAW_CLOSE_BELOW_500', row['universe_reasons'])

    def test_future_ohlcv_and_future_splits_do_not_change_today_selection(self):
        ds = copy.deepcopy(self.ds)
        i = 100
        for (ticker, day), row in ds['bars'].items():
            if day >= ds['sessions'][i]:
                row.update(open=600., close=650., low=590., high=700., volume=1., split=10.)
        altered = hd.Panel(ds, h.config())
        before, after = h.session_rows(self.panel, i, 'B'), h.session_rows(altered, i, 'B')
        hm.daily_metrics(before, ds['sessions'][i], 'Test', 1)
        hm.daily_metrics(after, ds['sessions'][i], 'Test', 1)
        fields = ('universe_status', 'universe_reasons', 'median_turnover_20d', 'visible_history_count',
                  'features', 'scale', 'previous_abnormal_scale', 'scorable', 'scores', 'ranks')
        for a, b in zip(before, after):
            for key in fields:
                self.assertEqual(a[key], b[key], key)
        self.assertNotEqual(before[0]['intraday_return'], after[0]['intraday_return'])

    def test_today_missing_keeps_membership_and_selection_no_replacement(self):
        ds = copy.deepcopy(self.ds)
        i = 100
        del ds['bars']['1000', ds['sessions'][i]]
        before, after = h.session_rows(self.panel, i, 'B'), h.session_rows(hd.Panel(ds, h.config()), i, 'B')
        metrics = hm.daily_metrics(after, ds['sessions'][i], 'Test', 1)
        self.assertEqual(before[0]['universe_status'], after[0]['universe_status'])
        self.assertEqual(before[0]['scores'], after[0]['scores'])
        self.assertIsNone(after[0]['abnormal_move'])
        self.assertTrue(any(r['selected_missing_n'] for r in metrics))

    def test_listing_age_and_first_post_burn_in_missing_previous_scale(self):
        self.assertIn('LESS_THAN_65_OBSERVED_LISTED_SESSIONS', h.universe_row(self.panel, '1000', 64)['universe_reasons'])
        first = h.session_rows(self.panel, 65, 'B')[0]
        self.assertEqual(first['universe_status'], 'ELIGIBLE')
        self.assertFalse(first['scorable'])
        self.assertTrue(h.session_rows(self.panel, 66, 'B')[0]['scorable'])

    def test_missing_past_slot_is_not_compressed_or_replaced_in_liquidity(self):
        ds = copy.deepcopy(self.ds)
        del ds['bars']['1000', ds['sessions'][95]]
        panel = hd.Panel(ds, h.config())
        row = h.session_rows(panel, 100, 'B')[0]
        self.assertIn('TURNOVER_WINDOW_INCOMPLETE_OR_UNAVAILABLE', row['universe_reasons'])
        self.assertIsNone(row['features']['volume_ratio'])
        self.assertIsNone(row['median_turnover_20d'])

    def test_available_at_cutoff_exact_versus_one_second_late(self):
        ds = copy.deepcopy(self.ds)
        i = 100
        b = ds['bars']['1000', ds['sessions'][i-1]]
        b['available_at'] = ds['sessions'][i]+'T08:15:00+09:00'
        self.assertEqual(h.universe_row(hd.Panel(ds, h.config()), '1000', i)['universe_status'], 'ELIGIBLE')
        b['available_at'] = ds['sessions'][i]+'T08:15:01+09:00'
        row = h.universe_row(hd.Panel(ds, h.config()), '1000', i)
        self.assertIn('PREVIOUS_RAW_CLOSE_MISSING_OR_UNAVAILABLE', row['universe_reasons'])

    def test_session_alignment_does_not_bridge_a_missing_day_for_gap(self):
        ds = copy.deepcopy(self.ds)
        del ds['bars']['1000', ds['sessions'][99]]
        row = h.session_rows(hd.Panel(ds, h.config()), 100, 'B')[0]
        self.assertIsNone(row['gap'])
        self.assertIsNotNone(row['intraday_return'])

    def test_split_reverse_split_raw_gap_flag_and_intraday_invariance(self):
        for factor in (5., .1):
            ds = copy.deepcopy(self.ds)
            day = ds['sessions'][100]
            b = ds['bars']['1000', day]
            for key in ('open', 'high', 'low', 'close'):
                b[key] /= factor
            b['volume'] *= factor
            b['split'] = factor
            row = h.session_rows(hd.Panel(ds, h.config()), 100, 'B')[0]
            original = h.session_rows(self.panel, 100, 'B')[0]
            self.assertAlmostEqual(row['intraday_return'], original['intraday_return'])
            self.assertIsNone(row['gap'])
            self.assertIsNone(row['close_to_close_return'])
            self.assertIsNotNone(row['raw_gap'])
            self.assertEqual(row['flags']['split_event'], 'TRUE')

    def test_zero_scales_volume_denominator_and_zero_trading_outcome(self):
        ds = copy.deepcopy(self.ds)
        for (ticker, day), row in ds['bars'].items():
            if ticker == '1000':
                row.update(open=1000., close=1000., low=1000., high=1000.)
        row = h.session_rows(hd.Panel(ds, h.config()), 100, 'B')[0]
        self.assertEqual((row['scale_raw'], row['scale'], row['abnormal_move']), (0., .001, 0.))
        self.assertEqual(row['features']['range_abnormal'], 0.)
        for j in range(79, 99):
            ds['bars']['1000', ds['sessions'][j]]['volume'] = 0.
        panel = hd.Panel(ds, h.config())
        self.assertTrue(math.isfinite(h.session_rows(panel, 100, 'B')[0]['features']['volume_ratio']))
        ds['bars']['1000', ds['sessions'][100]]['volume'] = 0.
        self.assertIsNone(h.session_rows(hd.Panel(ds, h.config()), 100, 'B')[0]['intraday_return'])

    def test_simple_three_percentiles_equal_weights_and_random_stable(self):
        rows = h.session_rows(self.panel, 100, 'B')
        cohort = [r for r in rows if r['universe_status'] == 'ELIGIBLE' and r['scorable']]
        for j, row in enumerate(cohort):
            expected = sum(h.percentiles([r['features'][b] for r in cohort])[j] for b in hm.BASELINES)/3
            self.assertAlmostEqual(row['scores']['simple'], expected)
        ds = copy.deepcopy(self.ds)
        ds['members'].reverse()
        other = h.session_rows(hd.Panel(ds, h.config()), 100, 'B')
        self.assertEqual([r['scores'] for r in rows], [r['scores'] for r in other])

    def test_raw_native_input_contract_and_adjusted_close_ignored(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            bars, manifest = write_input(root, self.ds)
            panel = hd.Panel(hd.load_raw(bars, manifest), h.config())
            self.assertEqual(h.session_rows(panel, 100, 'B')[0]['previous_raw_close'], self.ds['bars']['1000', self.ds['sessions'][99]]['close'])
            meta = json.loads(manifest.read_text())
            for bad in ('SPLIT_NORMALIZED_OHLC', 'TOTAL_RETURN_REFERENCE', 'UNKNOWN', 'RECONSTRUCTED_RAW'):
                meta['price_basis'] = bad
                manifest.write_text(json.dumps(meta))
                with self.assertRaisesRegex(ValueError, 'NATIVE_RAW'):
                    hd.load_raw(bars, manifest)
            meta['price_basis'] = 'RAW_OHLC'
            meta['volume_basis'] = 'ADJUSTED_SHARES'
            manifest.write_text(json.dumps(meta))
            with self.assertRaisesRegex(ValueError, 'RAW_VOLUME'):
                hd.load_raw(bars, manifest)

    def test_actual_trading_value_is_required_and_not_silently_filled(self):
        ds = copy.deepcopy(self.ds)
        ds['metadata']['turnover_basis'] = 'ACTUAL_RAW_JPY'
        row = h.universe_row(hd.Panel(ds, h.config()), '1000', 100)
        self.assertIn('TURNOVER_WINDOW_INCOMPLETE_OR_UNAVAILABLE', row['universe_reasons'])

    def test_test_prices_are_not_parsed_by_dev_calibration(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            bars, manifest = write_input(root, self.ds)
            split = hd.split_sessions(self.ds['sessions'])
            with bars.open(newline='') as stream:
                records = list(csv.DictReader(stream))
            for row in records:
                if row['session_date'] in split['test']:
                    row['open'] = 'TEST_VALUES_MUST_NOT_BE_PARSED'
                    row['available_at'] = 'INVALID_TEST_TIMESTAMP'
            with bars.open('w', newline='') as stream:
                writer = csv.DictWriter(stream, fieldnames=list(records[0]))
                writer.writeheader()
                writer.writerows(records)
            dev = hd.load_raw(bars, manifest, through=split['dev'][-1])
            self.assertEqual(dev['sessions'][-1], split['dev'][-1])
            with self.assertRaises(ValueError):
                hd.load_raw(bars, manifest)

    def test_health_choice_does_not_call_or_consume_scanner_performance(self):
        split = hd.split_sessions(self.ds['sessions'])
        with patch.object(h, 'session_rows', side_effect=AssertionError('SCANNER_MUST_NOT_RUN')), patch.object(h, 'run_phase', side_effect=AssertionError('NO_PERFORMANCE')):
            health = h.health_diagnostics(self.panel, split['dev'])
        self.assertFalse(health['used_scanner_performance'])
        self.assertFalse(health['used_test_values'])
        self.assertEqual(health['scale_floor'], .001)
        ds = copy.deepcopy(self.ds)
        for (_, day), row in ds['bars'].items():
            if day in split['test']:
                row.update(open=500., high=10000., low=1., close=9000., volume=0.)
        self.assertEqual(health, h.health_diagnostics(hd.Panel(ds, h.config()), split['dev']))

    def test_top500_cap_before_feature_missingness_no_backfill(self):
        ds = raw_fixture(505, 70)
        # All turnover equal, so cap ties use ticker order.
        for row in ds['bars'].values():
            row['trading_value'] = 1_000_000_000.
        ds['metadata']['turnover_basis'] = 'ACTUAL_RAW_JPY'
        del ds['bars']['1000', ds['sessions'][5]]
        rows = h.session_rows(hd.Panel(ds, h.config()), 69, 'B')
        chosen = [r for r in rows if r['universe_status'] == 'ELIGIBLE']
        self.assertEqual(len(chosen), 500)
        self.assertEqual(chosen[0]['ticker'], '1000')
        self.assertFalse(chosen[0]['scorable'])
        self.assertEqual(chosen[-1]['ticker'], '1499')
        metrics = hm.daily_metrics(rows, ds['sessions'][69], 'Test', 1)
        self.assertEqual({r['requested_n'] for r in metrics if r['top_k'] == 'Top5pct'}, {25})
        self.assertEqual({r['selected_n'] for r in metrics if r['top_k'] == 'Top10'}, {10})

    def test_duplicates_keep_invalid_slot_and_false_pit_declaration_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            bars, manifest = write_input(root, self.ds)
            lines = bars.read_text().splitlines()
            with bars.open('a') as stream:
                stream.write(lines[101]+'\n')
            ds = hd.load_raw(bars, manifest)
            self.assertEqual(len(ds['metadata']['duplicate_keys']), 1)
            meta = json.loads(manifest.read_text())
            meta['universe_point_in_time_status'] = 'VERIFIED_PIT'
            manifest.write_text(json.dumps(meta))
            with self.assertRaisesRegex(ValueError, 'CANNOT_CERTIFY'):
                hd.load_raw(bars, manifest)


class MetricAndLockTests(unittest.TestCase):
    def metrics(self, simple=3., period_fail=None, n=80):
        rows = []
        sessions = [str(i).zfill(4) for i in range(n)]
        labels = hm.period_labels(sessions)
        for session in sessions:
            period = labels[session]
            for method in h.METHODS:
                for top in hm.TOP:
                    value = (simple if period_fail != period else .5) if method == 'simple' else 1.
                    rows.append(dict(session_date=session, phase='Test', period=period, method=method, top_k=top,
                        universe_n=500, scorable_n=500, selected_n=10, selected_missing_n=0, unfilled_n=0,
                        abnormal_mean=value, abnormal_median=value, realized_rank_mean=100.,
                        realized_percentile_mean=.8, large_move_recall=.1))
        return rows

    def verdict(self, rows):
        return hm.decision(rows, hm.paired_differences(rows, 'volume_ratio'), 'volume_ratio', h.config()['policy'])

    def test_adoption_requires_both_top10_top5pct_and_all_baselines(self):
        rows = self.metrics()
        self.assertTrue(self.verdict(rows)['simple_adoption_candidate'])
        for row in rows:
            if row['method'] == 'simple' and row['top_k'] == 'Top5pct':
                row.update(abnormal_mean=.9, abnormal_median=.9)
        self.assertFalse(self.verdict(rows)['simple_adoption_candidate'])

    def test_small_positive_mean_alone_does_not_pass(self):
        self.assertFalse(self.verdict(self.metrics(simple=1.001))['simple_adoption_candidate'])
        rows = self.metrics()
        for row in rows:
            if row['method'] == 'simple':
                row['abnormal_median'] = .9
        self.assertFalse(self.verdict(rows)['simple_adoption_candidate'])

    def test_fallback_is_strongest_single_test_baseline_with_dev_reference_preserved(self):
        rows = self.metrics(simple=.9)
        for row in rows:
            if row['method'] == 'range_abnormal':
                row.update(abnormal_mean=4., abnormal_median=4.)
        verdict = self.verdict(rows)
        self.assertEqual(verdict['candidate'], 'range_abnormal')
        self.assertEqual(verdict['prospective_dev_locked_baseline'], 'volume_ratio')

    def test_majority_periods_required_and_strongest_baseline_excludes_random(self):
        rows = self.metrics(period_fail=1)
        verdict = self.verdict(rows)
        self.assertTrue(verdict['simple_adoption_candidate'])
        self.assertEqual(verdict['comparisons'][0]['periods_won'], 3)
        for row in rows:
            if row['method'] == 'simple' and row['period'] == 2:
                row.update(abnormal_mean=.5, abnormal_median=.5)
            if row['method'] == 'random':
                row['abnormal_mean'] = 1000.
        self.assertFalse(self.verdict(rows)['simple_adoption_candidate'])
        self.assertIn(hm.strongest_baseline(rows)[0], hm.BASELINES)

    def test_pair_differences_and_daily_median_interpretations(self):
        rows = self.metrics()
        verdict = self.verdict(rows)
        for row in verdict['comparisons']:
            for field in ('daily_mean_difference', 'median_daily_mean_difference',
                          'daily_median_metric_difference', 'median_daily_median_difference'):
                self.assertEqual(row[field], 2.)

    def test_block_bootstrap_keeps_missing_calendar_slots_and_requires_two_blocks(self):
        values = [None if i%3 else float(i%7) for i in range(120)]
        self.assertEqual(hm.block_interval(values, replicates=60), hm.block_interval(values, replicates=60))
        self.assertIsNone(hm.block_interval([1.] * 39))
        self.assertIsNone(hm.block_interval([None]*100))
        self.assertEqual(hm.block_interval([2.]*80, replicates=40), [2., 2.])

    def test_hand_calculated_realized_rank_recall_missing_and_ties(self):
        rows = []
        for j, value in enumerate((3., 2., 2., 1., None)):
            rows.append(dict(ticker=str(j), universe_status='ELIGIBLE', scorable=True,
                scores={m:float(5-j) for m in h.METHODS}, ranks={}, abnormal_move=value,
                intraday_return=.01, realized_rank=None, realized_percentile=None))
        metrics = hm.daily_metrics(rows, '2024-05-01', 'Test', 1)
        top = next(r for r in metrics if r['method'] == 'simple' and r['top_k'] == 'Top3')
        self.assertAlmostEqual(top['abnormal_mean'], 7/3)
        self.assertEqual(top['abnormal_median'], 2.)
        self.assertEqual(top['large_move_recall'], 1.)
        self.assertAlmostEqual(top['realized_rank_mean'], 2.)
        self.assertEqual(rows[1]['realized_rank'], 2.5)
        all_rows = next(r for r in metrics if r['method'] == 'simple' and r['top_k'] == 'Top10')
        self.assertEqual(all_rows['selected_missing_n'], 1)
        for row in rows:
            row['abnormal_move'] = 0.
        metrics = hm.daily_metrics(rows, '2024-05-01', 'Test', 1)
        self.assertTrue(all(r['large_move_recall'] is None for r in metrics))

    def test_create_only_lock_source_code_tampering_and_single_test_read(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            bars, manifest = write_input(root, raw_fixture(4, 180))
            target = root/'run'
            with patch.object(h, 'destination', return_value=target):
                h.calibrate('test', bars, manifest)
                lock = json.loads((target/'spec_lock.json').read_text())
                self.assertFalse(lock['test_outcomes_read'])
                with self.assertRaises(FileExistsError):
                    h.calibrate('test', bars, manifest)
                with patch.object(h, 'code_hashes', return_value={}):
                    with self.assertRaisesRegex(ValueError, 'SPEC_OR_CODE_CHANGED'):
                        h.evaluate('test')
                original = bars.read_bytes()
                bars.write_bytes(original+b'\n')
                with self.assertRaisesRegex(ValueError, 'FROZEN_INPUT_CHANGED'):
                    h.evaluate('test')
                bars.write_bytes(original)
                result = h.evaluate('test')
                self.assertFalse(result['decision']['simple_adoption_candidate'])  # only four stocks
                self.assertEqual(result['candidate_tickers'], 4)
                self.assertTrue((target/'report.md').exists())
                with gzip.open(target/'test'/'stock_dates.jsonl.gz', 'rt') as stream:
                    records = [json.loads(line) for line in stream]
                self.assertEqual(len(records), len(result['split']['test'])*4)
                self.assertTrue(all(r['feature_latest_session'] < r['session_date'] for r in records))
                self.assertEqual({r['phase'] for r in records}, {'Test'})
                with self.assertRaises(FileExistsError):
                    h.evaluate('test')

    def test_output_cannot_escape_research_or_overwrite_official(self):
        for value in ('', '../data', '/tmp/output', 'a/b', 'a.b'):
            with self.assertRaises(ValueError):
                h.destination(value)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            elsewhere = root/'elsewhere'
            elsewhere.mkdir()
            (root/'runs').symlink_to(elsewhere, target_is_directory=True)
            with patch.object(h, 'HERE', root):
                with self.assertRaisesRegex(ValueError, 'SYMLINK'):
                    h.destination('unsafe')


if __name__ == '__main__':
    unittest.main()
