"""Synthetic offline tests; writes are confined to TemporaryDirectory."""
import copy
import csv
import json
import math
import statistics
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from . import data, evaluation as ev, features as f, harness


def fixture(tickers=4, length=105):
    days, day = [], date(2024, 1, 2)
    while len(days) < length:
        if day.weekday() < 5:
            days.append(day.isoformat())
        day += timedelta(days=1)
    members = [dict(ticker=str(1000+j), exchange='XTKS', currency='JPY', security_type='ORDINARY_EQUITY') for j in range(tickers)]
    rows = []
    for j, member in enumerate(members):
        for i, day in enumerate(days):
            o = 1000 + j*100 + i*.5
            c = o * (1 + ((i*7+j*3) % 23 - 11)*.002)
            fields = dict(open=o, close=c, high=max(o, c)*1.004, low=min(o, c)*.996,
                          volume=1_000_000 + ((i+j*3) % 17)*100000, split=0, dividend=0)
            rows.append((member['ticker'], data.bar(fields, day, 'synthetic')))
    return data.assemble(rows, members, days, {'synthetic': {'provider': 'SYNTHETIC'}},
                         dict(price_basis='RAW_OHLC', universe_point_in_time_status='FIXED_CURRENT_UNIVERSE',
                              session_calendar_status='SYNTHETIC_WEEKDAYS', survivorship_bias_removed=False))


def rule_config():
    cfg = harness.load_config()
    cfg['statistics']['bootstrap_replicates'] = 40
    return cfg


class ScannerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dataset, cls.config = fixture(), rule_config()
        cls.records = f.build_records(cls.dataset, cls.config)
        cls.by_key = {(r['ticker'], r['session_date']): r for r in cls.records}

    def row(self, index, ticker='1000'):
        return self.by_key[ticker, self.dataset['sessions'][index]]

    def test_outcomes_and_multiplicative_identity(self):
        for row in self.records:
            if row['gap'] is not None:
                self.assertAlmostEqual((1+row['gap'])*(1+row['intraday_return'])-1, row['close_to_close_return'], places=13)
        current = data.bar(dict(open=110, high=125, low=105, close=121, volume=100), '2024-01-04', 'x')
        previous = data.bar(dict(open=100, high=100, low=100, close=100, volume=100), '2024-01-03', 'x')
        result = data.outcomes(current, previous, 'RAW_OHLC', self.config)
        self.assertAlmostEqual(result['gap'], .1)
        self.assertAlmostEqual(result['intraday_return'], .1)
        self.assertAlmostEqual(result['close_to_close_return'], .21)

    def test_rolling_A_B_C_exact_boundaries(self):
        i = 90
        rows = [self.dataset['bars']['1000', day] for day in self.dataset['sessions']]
        oc = [r['close']/r['open']-1 for r in rows]
        record = self.row(i)
        self.assertAlmostEqual(record['raw_scales']['A'], statistics.stdev(oc[i-20:i]))
        self.assertAlmostEqual(record['raw_scales']['B'], statistics.median(abs(x) for x in oc[i-65:i-5]))
        ordered = sorted(abs(x) for x in oc[i-65:i-5])
        point = 59*.67
        expected = ordered[math.floor(point)] + (ordered[math.ceil(point)]-ordered[math.floor(point)])*(point-math.floor(point))
        self.assertAlmostEqual(record['raw_scales']['C'], expected)
        self.assertAlmostEqual(record['features']['previous_abnormal']['B'], abs(oc[i-1]) / max(statistics.median(abs(x) for x in oc[i-66:i-6]), .001))

    def test_excluded_recent_five_and_current_not_in_B(self):
        bars = [self.dataset['bars']['1000', day] for day in self.dataset['sessions']]
        cutoff = data.aware(self.dataset['sessions'][90]+'T08:15:00+09:00')
        values = [.01]*105
        baseline = f.raw_scales(values, bars, 90, cutoff, self.config)
        for index in range(85, 105):
            values[index] = 10
        changed = f.raw_scales(values, bars, 90, cutoff, self.config)
        self.assertEqual(baseline['B'], changed['B'])
        self.assertEqual(baseline['C'], changed['C'])
        self.assertNotEqual(baseline['A'], changed['A'])

    def test_volume_and_range_baselines_exact(self):
        i = 90
        bars = [self.dataset['bars']['1000', day] for day in self.dataset['sessions']]
        row = self.row(i)
        expected_volume = bars[i-1]['volume'] / statistics.median(r['volume'] for r in bars[i-21:i-1])
        ranges = [(r['high']-r['low'])/r['open'] for r in bars]
        expected_range = ranges[i-1] / statistics.median(ranges[i-66:i-6])
        self.assertAlmostEqual(row['features']['previous_volume_ratio'], expected_volume)
        self.assertAlmostEqual(row['features']['previous_range_abnormal'], expected_range)
        self.assertEqual(row['scores']['B']['previous_abnormal'], row['features']['previous_abnormal']['B'])

    def test_percentile_ties_singleton_and_target_rank(self):
        self.assertEqual(f.percentiles([10, 20, 20, 40]), [0, .5, .5, 1])
        self.assertEqual(f.percentiles([8]), [.5])
        self.assertEqual(f.percentiles([]), [])
        self.assertEqual(f.percentiles([8, 8]), [.5, .5])
        rows = [r for r in self.records if r['session_date'] == self.dataset['sessions'][90]]
        expected = f.percentiles([r['abnormal_move']['B'] for r in rows])
        self.assertEqual(expected, [r['target_cross_sectional_rank']['B'] for r in rows])

    def test_random_seed_reproducible_order_independent(self):
        first = f.random_score(1729, '2024-01-02', '1000')
        self.assertEqual(first, f.random_score(1729, '2024-01-02', '1000'))
        self.assertNotEqual(first, f.random_score(1730, '2024-01-02', '1000'))
        altered = copy.deepcopy(self.dataset)
        altered['members'].reverse()
        other = f.build_records(altered, self.config)
        self.assertEqual([(r['ticker'],r['scores']) for r in self.records], [(r['ticker'],r['scores']) for r in other])

    def test_simple_is_equal_feature_percentile_average(self):
        rows = [self.row(90, str(t)) for t in range(1000, 1004)]
        components = [f.percentiles([r['features'][name]['B'] if name == 'previous_abnormal' else r['features'][name] for r in rows])
                      for name in ('previous_abnormal', 'previous_range_abnormal', 'previous_volume_ratio')]
        for i, row in enumerate(rows):
            self.assertEqual(row['scores']['B']['simple'], statistics.mean(c[i] for c in components))

    def test_top_k_fraction_ceiling_and_ties(self):
        rows = [dict(ticker=f'{i:04}', scores={'B': {'simple': 1}}) for i in range(41)]
        self.assertEqual(len(ev.select_top(rows,'B','simple',3)),3)
        self.assertEqual(len(ev.select_top(rows,'B','simple',10)),10)
        self.assertEqual(len(ev.select_top(rows,'B','simple',.05)),3)
        self.assertEqual(ev.select_top(rows,'B','simple',3)[0]['ticker'],'0000')
        self.assertEqual(len(ev.select_top(rows[:2],'B','simple',10)),2)
        self.assertEqual(ev.select_top([],'B','simple',.05), [])

    def test_no_future_data_leakage_in_features_scores_selection_direction(self):
        altered = copy.deepcopy(self.dataset)
        target = altered['sessions'][90]
        for (ticker, day), row in altered['bars'].items():
            if day >= target:
                row.update(open=50000., high=60000., low=30000., close=55000., volume=1.)
        other = f.build_records(altered, self.config)
        keys = ('features', 'scales', 'scores', 'ranks', 'universe_status', 'universe_reasons',
                'direction_forecasts', 'direction_training_labels')
        for before, after in zip(self.records, other):
            if before['session_date'] <= target:
                for key in keys:
                    self.assertEqual(before[key], after[key], (key, before['session_date'], before['ticker']))
        self.assertNotEqual(self.row(90)['intraday_return'], next(r for r in other if r['ticker']=='1000' and r['session_date']==target)['intraday_return'])

    def test_missing_current_bar_keeps_eligible_and_rank_and_reports_missing(self):
        altered = copy.deepcopy(self.dataset)
        day = altered['sessions'][90]
        del altered['bars']['1000', day]
        records = f.build_records(altered, self.config)
        row = next(r for r in records if r['ticker']=='1000' and r['session_date']==day)
        self.assertEqual(row['universe_status'], 'ELIGIBLE')
        self.assertEqual(row['scores'], self.row(90)['scores'])
        self.assertIsNone(row['intraday_return'])
        self.assertEqual(row['flags']['special_quote'], 'UNKNOWN')
        daily, _ = ev.daily_evaluation(records, self.config)
        metric = next(r for r in daily if r['session_date']==day and r['variant']=='B' and r['method']=='simple' and r['top_k']=='Top10')
        self.assertEqual(metric['selected_n'],4)
        self.assertEqual(metric['selected_missing_n'],1)
        self.assertLessEqual(metric['precision_lower_bound'], metric['precision_upper_bound'])

    def test_missing_previous_session_never_bridges_rolling(self):
        altered = copy.deepcopy(self.dataset)
        del altered['bars']['1000', altered['sessions'][89]]
        row = f.ticker_records(altered, altered['members'][0], self.config)[90]
        self.assertEqual(row['universe_status'],'INELIGIBLE')
        self.assertIsNone(row['features']['previous_close'])
        self.assertIsNone(row['gap'])

    def test_late_available_price_cannot_enter_feature(self):
        altered = copy.deepcopy(self.dataset)
        altered['bars']['1000', altered['sessions'][89]]['available_at'] = altered['sessions'][90]+'T08:15:01+09:00'
        row = f.ticker_records(altered, altered['members'][0], self.config)[90]
        self.assertEqual(row['universe_status'], 'INELIGIBLE')
        self.assertIsNone(row['features']['previous_close'])
        altered['bars']['1000', altered['sessions'][89]]['available_at'] = altered['sessions'][90]+'T08:15:00+09:00'
        self.assertEqual(f.ticker_records(altered, altered['members'][0], self.config)[90]['universe_status'],'ELIGIBLE')

    def test_corporate_action_raw_vs_adjusted_and_no_double_adjustment(self):
        prev = data.bar(dict(open=2000, high=2000, low=2000, close=2000, volume=1000), '2024-01-03','x')
        cur = data.bar(dict(open=1000, high=1020, low=990, close=1010, volume=2000, split=2),'2024-01-04','x')
        raw = data.outcomes(cur, prev, 'RAW_OHLC',self.config)
        self.assertEqual(raw['raw_gap'],-.5)
        self.assertIsNone(raw['gap'])
        self.assertIsNone(raw['close_to_close_return'])
        self.assertAlmostEqual(raw['intraday_return'], .01)
        prev.update(open=1000, high=1000, low=1000, close=1000)
        adjusted = data.outcomes(cur, prev, 'SPLIT_NORMALIZED_OHLC',self.config)
        self.assertEqual(adjusted['gap'],0)
        self.assertAlmostEqual(adjusted['close_to_close_return'],.01)

    def test_zero_near_zero_scale_floor(self):
        ds = fixture(1)
        for row in ds['bars'].values():
            row['close'] = row['open']*(1+1e-14)
        result = f.ticker_records(ds, ds['members'][0], self.config)[90]
        self.assertTrue(all(result['scale_floor_applied'].values()))
        self.assertEqual(set(result['scales'].values()), {.001})
        self.assertTrue(all(math.isfinite(v) for v in result['abnormal_move'].values()))

    def test_zero_volume_missing_ohlc_and_invalid_ohlc(self):
        row = data.bar(dict(open=10,close=11,high=10,low=9,volume=0),'2024-01-02','x')
        self.assertIn('INVALID_OHLC',row['issues'])
        self.assertIn('ZERO_VOLUME',row['issues'])
        self.assertIsNone(data.outcomes(row,None,'RAW_OHLC',self.config)['intraday_return'])
        row = data.bar(dict(open='',close=11,high=12,low=9,volume=2),'2024-01-02','x')
        self.assertFalse(data.price_valid(row))

    def test_timezone_session_date_and_unknown_open_time(self):
        self.assertEqual(data.session_date('2024-01-01T16:00:00+00:00'),'2024-01-02')
        self.assertEqual(data.aware('2024-01-01T23:15:00Z').isoformat(),'2024-01-02T08:15:00+09:00')
        with self.assertRaisesRegex(ValueError,'NAIVE'):
            data.session_date('2024-01-02T00:00:00')
        with self.assertRaisesRegex(ValueError,'WEEKEND'):
            data.session_date('2024-01-06')
        self.assertEqual(self.row(90)['flags']['open_time'],'UNKNOWN')
        self.assertEqual(self.row(90)['flags']['late_open'],'UNKNOWN')
        row = data.bar(dict(open=10,high=10,low=10,close=10,volume=1,open_time='2024-01-02T01:00:00Z'),'2024-01-02','x')
        flags = data.outcomes(row,None,'RAW_OHLC',self.config)['flags']
        self.assertEqual(flags['late_open'],'TRUE')
        self.assertEqual(flags['open_equals_close'],'TRUE')

    def test_daily_metrics_manual_precision_recall_enrichment_jaccard(self):
        rows = copy.deepcopy([self.row(90, str(t)) for t in range(1000,1004)])
        for i, row in enumerate(rows):
            row['abnormal_move'] = dict.fromkeys(f.VARIANTS, float(i))
            for variant in f.VARIANTS:
                row['scores'][variant] = dict.fromkeys(f.METHODS, float(i))
        next_rows = copy.deepcopy(rows)
        for row in next_rows:
            row['session_date'] = self.dataset['sessions'][91]
        daily, _ = ev.daily_evaluation(rows+next_rows, self.config)
        first = next(r for r in daily if r['method']=='simple' and r['variant']=='B' and r['top_k']=='Top3')
        second = next(r for r in daily if r['method']=='simple' and r['variant']=='B' and r['top_k']=='Top3' and r['session_date']!=first['session_date'])
        self.assertEqual(first['abnormal_mean'],2)
        self.assertEqual(first['precision'],2/3)
        self.assertEqual(first['large_move_recall'],1)
        self.assertEqual(first['top_k_enrichment'],4/3)
        self.assertAlmostEqual(first['universe_rank_correlation'],1)
        self.assertEqual(second['jaccard_previous_session'],1)

    def test_direction_nonflat_conditional_metrics_and_baselines(self):
        rows = [dict(direction_actual_class=a, direction_forecasts={'x': dict(UP=.2, FLAT=.6, DOWN=.2)}) for a in ('UP','FLAT','DOWN')]
        metric = ev.direction_metrics(rows,'x')
        self.assertEqual(metric['nonflat_n'],2)
        self.assertEqual(metric['binary_brier'],.25)
        self.assertAlmostEqual(metric['binary_log_loss'],math.log(2))
        self.assertEqual(metric['binary_accuracy'],.5)
        forecasts = self.row(90)['direction_forecasts']
        self.assertTrue({'base_rate','momentum','ma_trend','binary_50_50','previous_return_momentum','previous_return_reversal'} <= forecasts.keys())
        for p in forecasts.values():
            self.assertAlmostEqual(sum(p.values()),1)
        self.assertLessEqual(self.row(90)['direction_training_labels'],90)

    def test_zero_probability_is_not_silently_clipped(self):
        rows = [dict(direction_actual_class='DOWN',direction_forecasts={'x':dict(UP=1,FLAT=0,DOWN=0)})]
        result = ev.direction_metrics(rows,'x')
        self.assertIsNone(result['binary_log_loss'])
        self.assertEqual(result['binary_log_loss_reason'],'ZERO_ACTUAL_CLASS_PROBABILITY')

    def test_bootstrap_daily_seed_and_short_sample(self):
        result = ev.block_bootstrap([1.]*100,self.config)
        self.assertEqual(result['ci95'],[1.,1.])
        self.assertEqual(result,ev.block_bootstrap([1.]*100,self.config))
        self.assertIsNone(ev.block_bootstrap([1.]*10,self.config)['ci95'])

    def test_bootstrap_preserves_unknown_session_positions(self):
        result = ev.block_bootstrap([1., None]*60, self.config)
        self.assertEqual(result['n'],60)
        self.assertEqual(result['sessions'],120)
        self.assertEqual(result['ci95'],[1.,1.])

    def test_zero_range_and_near_zero_volume_denominator(self):
        ds = fixture(1)
        for row in ds['bars'].values():
            row.update(close=row['open'],high=row['open'],low=row['open'],volume=1e-10)
        row = f.ticker_records(ds,ds['members'][0],self.config)[90]
        self.assertEqual(row['features']['previous_range_scale'],.001)
        self.assertEqual(row['features']['previous_range_abnormal'],0)
        self.assertEqual(row['features']['previous_volume_ratio'],1e-10)

    def test_reverse_split_dividend_flag_and_known_auction_flags(self):
        previous = data.bar(dict(open=100,high=100,low=100,close=100,volume=1000),'2024-01-03','x')
        current = data.bar(dict(open=1000,high=1010,low=990,close=1000,volume=100,split=.1,
                                dividend=10,special_quote='TRUE',limit_up='TRUE',opening_unavailable='FALSE'),
                           '2024-01-04','x')
        result = data.outcomes(current,previous,'RAW_OHLC',self.config)
        self.assertEqual(result['raw_gap'],9.)
        self.assertIsNone(result['gap'])
        self.assertEqual(result['intraday_return'],0)
        self.assertEqual(result['flags']['dividend_event'],'TRUE')
        self.assertEqual(result['flags']['special_quote'],'TRUE')
        self.assertEqual(result['flags']['limit_down'],'UNKNOWN')

    def test_fixed_pit_metadata_and_evidence_gate(self):
        _,_,_,_,summary = harness.analyze(self.dataset,self.config)
        self.assertEqual(summary['decision'],'DEFER_ML_INSUFFICIENT_UNIVERSE_OR_DAYS')
        self.assertFalse(summary['official_integration'])
        self.assertFalse(summary['dataset']['metadata']['survivorship_bias_removed'])

    def test_cap_selection_uses_past_turnover_only(self):
        cfg = copy.deepcopy(self.config)
        cfg['universe']['max_members']=2
        records = f.build_records(self.dataset,cfg)
        daily = [r for r in records if r['session_date']==self.dataset['sessions'][90]]
        eligible = [r for r in daily if r['universe_status']=='ELIGIBLE']
        self.assertEqual(len(eligible),2)
        expected = sorted(daily,key=lambda r:(-r['features']['median_turnover_20d'],r['ticker']))[:2]
        self.assertEqual({r['ticker'] for r in eligible},{r['ticker'] for r in expected})


class InputOutputTests(unittest.TestCase):
    def test_csv_manifest_missing_tail_duplicate_and_pit_verification_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path, manifest_path = root/'bars.csv',root/'manifest.json'
            path.write_text('session_date,ticker,open,high,low,close,volume\n2024-01-02,1000,10,11,9,10,100\n2024-01-02,1000,10,11,9,10,100\n')
            manifest = dict(provider='SYNTHETIC',retrieved_at='2024-01-04T00:00:00Z',price_basis='RAW_OHLC',
                universe_point_in_time_status='FIXED_CURRENT_UNIVERSE', members=[dict(ticker='1000',exchange='XTKS',currency='JPY',security_type='ORDINARY_EQUITY')],sessions=['2024-01-02','2024-01-03'])
            manifest_path.write_text(json.dumps(manifest))
            dataset = data.load_csv(path,manifest_path)
            self.assertEqual(data.coverage(dataset)['missing_slots'],1)
            self.assertIn('DUPLICATE_SESSION',dataset['bars']['1000','2024-01-02']['issues'])
            manifest['universe_point_in_time_status']='VERIFIED'
            manifest_path.write_text(json.dumps(manifest))
            with self.assertRaisesRegex(ValueError,'VERIFIED_PIT'):
                data.load_csv(path,manifest_path)

    def test_research_output_create_only_no_arbitrary_path_or_symlink(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(harness,'HERE',Path(folder)):
            path = harness.destination('synthetic')
            path.mkdir(parents=True)
            with self.assertRaises(FileExistsError):
                harness.destination('synthetic')
            with self.assertRaises(ValueError):
                harness.destination('../../data/forecasts')
            path.rmdir(); path.parent.rmdir()
            (Path(folder)/'runs').symlink_to(Path(folder)/'official')
            with self.assertRaisesRegex(ValueError,'SYMLINK'):
                harness.destination('new')

    def test_cli_offline_outputs_roundtrip_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(harness,'HERE',Path(folder)), patch.object(harness,'load_cache',return_value=fixture()), patch('builtins.print'):
            config_path = Path(folder)/'source_config.json'
            config_path.write_text(json.dumps(rule_config()))
            harness.main(['--run-id','synthetic','--config',str(config_path)])
            path = Path(folder)/'runs/synthetic'
            summary = json.loads((path/'summary.json').read_text())
            self.assertEqual(summary['network_requests'],0)
            self.assertTrue((path/'daily_metrics.csv').exists())
            with (path/'stock_dates.jsonl').open() as stream:
                self.assertEqual(sum(1 for _ in stream),420)
            before = (path/'summary.json').read_bytes()
            with self.assertRaises(FileExistsError):
                harness.main(['--run-id','synthetic','--config',str(config_path)])
            self.assertEqual(before,(path/'summary.json').read_bytes())

    def test_invalid_config_floors_and_time(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'config.json'
            for key, value in (('feature_cutoff','08:15:01'),('timezone','UTC')):
                cfg = rule_config(); cfg[key]=value
                path.write_text(json.dumps(cfg))
                with self.assertRaises(ValueError):
                    harness.load_config(path)
            cfg=rule_config(); cfg['abnormal_move']['scale_floor']=0
            path.write_text(json.dumps(cfg))
            with self.assertRaises(ValueError):
                harness.load_config(path)


if __name__ == '__main__':
    unittest.main()
