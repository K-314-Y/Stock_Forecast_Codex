"""Synthetic ingestion/integrity checks. No credentials or live API access."""
import csv
import gzip
import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from . import jquants_ingest as ji
from . import jquants_quality as jq


class IngestTests(unittest.TestCase):
    def test_raw_fields_are_preserved_and_adjusted_fields_are_ignored(self):
        raw = dict(Date='2024-07-24', Code='12340', O=1000, H=1020, L=990, C=1010,
                   Vo=12345, Va=12500000, AdjFactor=.5, AdjO=10, AdjC=11, AdjVo=1234500)
        result = ji.converted_bar(raw)
        self.assertEqual([result[f] for f in ('open', 'high', 'low', 'close', 'volume', 'trading_value')],
                         [1000, 1020, 990, 1010, 12345, 12500000])
        self.assertEqual(result['adjustment_factor'], .5)
        self.assertEqual(result['split'], 2)
        self.assertEqual(ji.converted_bar(dict(AdjFactor=2))['split'], .5)

    def test_missing_or_invalid_raw_is_not_repaired(self):
        for factor in (None, 0, -1, float('nan')):
            result = ji.converted_bar(dict(O=None, C=-2, Vo=-4, AdjFactor=factor))
            self.assertIsNone(result['open'])
            self.assertEqual(result['close'], -2)
            self.assertEqual(result['volume'], -4)
            self.assertEqual(result['split'], '')

    def test_historical_market_and_security_classification(self):
        for market in ji.ALLOWED_MARKETS:
            self.assertTrue(ji.is_ordinary_equity(dict(Code='12340', Mkt=market, ProdCat='011')))
        for row in (dict(Code='12341', Mkt='0111', ProdCat='011'),
                    dict(Code='12340', Mkt='0111', ProdCat='014'),
                    dict(Code='12340', Mkt='0105', ProdCat='011')):
            self.assertFalse(ji.is_ordinary_equity(row))

    def test_completed_pages_are_reused_after_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = ji.Client('', 60, Path(tmp))
            with patch.object(client, '_request', side_effect=[dict(data=[dict(n=1)], pagination_key='next'), ji.ApiError(503)]):
                with self.assertRaises(ji.ApiError):
                    client.get('/equities/bars/daily', {'date': '2024-07-24'})
            resumed = ji.Client('', 60, Path(tmp))
            with patch.object(resumed, '_request', return_value=dict(data=[dict(n=2)])) as request:
                self.assertEqual(resumed.get('/equities/bars/daily', {'date': '2024-07-24'}), [dict(n=1), dict(n=2)])
                request.assert_called_once_with('/equities/bars/daily', {'date':'2024-07-24', 'pagination_key':'next'})
            with patch.object(resumed, '_request', side_effect=AssertionError('NETWORK_FORBIDDEN')):
                self.assertEqual(len(resumed.get('/equities/bars/daily', {'date': '2024-07-24'})), 2)
            self.assertEqual(len(list(Path(tmp).glob('*.json.gz'))), 2)
            self.assertFalse(list(Path(tmp).glob('*.tmp')))

    def test_pagination_cycle_is_rejected(self):
        client = ji.Client('', 60)
        with patch.object(client, '_request', return_value=dict(data=[], pagination_key='same')):
            with self.assertRaisesRegex(RuntimeError, 'PAGINATION_CYCLE'):
                client.get('/equities/master')

    def test_compressed_error_only_exposes_status_and_provider_dates(self):
        client = ji.Client('', 60)
        body = json.dumps(dict(message='Your subscription covers the following dates: 2024-07-24 ~ 2026-07-24. private-error-detail'))
        error = urllib.error.HTTPError('https://example.invalid', 400, 'error',
                                      {'Content-Encoding':'gzip'}, io.BytesIO(gzip.compress(body.encode())))
        self.addCleanup(error.close)
        with patch('urllib.request.urlopen', side_effect=error):
            with self.assertRaises(ji.ApiError) as raised:
                client.get('/equities/bars/daily')
        self.assertEqual(raised.exception.allowed_period, ['2024-07-24', '2026-07-24'])
        self.assertNotIn('private-error-detail', str(raised.exception))

    def test_rate_limit_retry_respects_retry_after(self):
        client = ji.Client('', 60)
        error = urllib.error.HTTPError('https://example.invalid', 429, 'rate', {'Retry-After':'15'}, io.BytesIO(b'{}'))
        self.addCleanup(error.close)
        response = io.BytesIO(b'{"data":[]}')
        response.headers = {}
        with patch('urllib.request.urlopen', side_effect=[error, response]), patch('time.sleep') as sleep:
            self.assertEqual(client.get('/equities/master'), [])
        self.assertIn(unittest.mock.call(15.0), sleep.call_args_list)
        self.assertEqual(client.requests, 2)

    def test_range_uses_actual_api_bounds_and_successful_rows(self):
        client = ji.Client('', 60)
        with tempfile.TemporaryDirectory() as tmp, patch.object(client, 'get', side_effect=[
            ji.ApiError(400, ['2024-07-24','2026-07-24']),
            [dict(Date='2024-07-24'),dict(Date='2026-07-24')]]):
            self.assertEqual(ji.discover_range(client, '2021-10-01', '2026-10-16', Path(tmp)),
                             ('2024-07-24','2026-07-24'))
            receipt = json.loads((Path(tmp)/'availability.json').read_text())
            self.assertFalse(receipt['full_five_years_available'])
            self.assertTrue(receipt['confirmed_by_successful_api_response'])

    def test_calendar_includes_cash_half_day_excludes_derivative_holiday(self):
        client = ji.Client('', 60)
        with patch.object(client, 'get', return_value=[dict(Date=f'2024-07-{24+i}',HolDiv=str(i)) for i in range(4)]):
            self.assertEqual(ji.trading_sessions(client, '2024-07-24', '2024-07-27'), ['2024-07-25','2024-07-26'])

    def test_resume_dataset_uses_dated_master_and_midmonth_ipo(self):
        days = ['2024-07-24','2024-07-25']
        def respond(path, params):
            if path == '/markets/calendar':
                return [dict(Date=d,HolDiv='1') for d in days]
            if path == '/equities/master':
                code = params.get('code','12340')
                return [dict(Date=params['date'],Code=code,Mkt='0111',ProdCat='011')]
            codes = ['12340'] if params['date'] == days[0] else ['12340','56780']
            return [dict(Date=params['date'],Code=c,O=1000,H=1020,L=990,C=1010,Vo=1,Va=1000,AdjFactor=1) for c in codes]
        client = ji.Client('', 60)
        with tempfile.TemporaryDirectory() as tmp, patch.object(ji,'input_directory',side_effect=lambda p:p), patch.object(client,'get',side_effect=respond):
            ji.write_dataset(client,days[0],days[-1],Path(tmp))
            manifest = json.loads((Path(tmp)/'manifest.json').read_text())
            self.assertEqual(len(manifest['members']),2)
            self.assertEqual(manifest['raw_bar_count'],3)
            self.assertEqual(manifest['universe_point_in_time_status'],'PARTIAL')
            self.assertIn('UNSEEN_BAR_CODE',[r['kind'] for r in manifest['master_snapshots']])
            before = (Path(tmp)/'manifest.json').read_bytes()
            with patch.object(client, 'get', side_effect=AssertionError('NO_REFETCH')):
                ji.write_dataset(client, days[0], days[-1], Path(tmp))
            self.assertEqual(before, (Path(tmp)/'manifest.json').read_bytes())

    def test_outside_research_and_symlink_output_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                ji.input_directory(Path(tmp))
            target = Path(tmp)/'real';target.mkdir()
            link = Path(tmp)/'link';link.symlink_to(target,target_is_directory=True)
            with patch.object(ji,'INPUTS',Path(tmp)):
                with self.assertRaises(ValueError):
                    ji.input_directory(link)


class QualityTests(unittest.TestCase):
    def fixture(self, root, invalid=False):
        days=['2024-07-24','2024-07-25']
        (root/'raw').mkdir()
        (root/'manifest.json').write_text(json.dumps(dict(sessions=days,members=[dict(ticker='12340')],universe_point_in_time_status='PARTIAL')))
        with gzip.open(root/'raw'/'calendar.json.gz','wt') as stream:
            json.dump(dict(endpoint='/markets/calendar',response=dict(data=[dict(Date=d,HolDiv='1') for d in days])),stream)
        rows=[ji.converted_bar(dict(Date=days[0],Code='12340',O=1000,H=1020,L=990,C=1000,Vo=1000,Va=1000000,AdjFactor=1)),
              ji.converted_bar(dict(Date=days[1],Code='12340',O=500,H=510,L=490,C=505,Vo=2000,Va=1000000,AdjFactor=.5))]
        if invalid:
            rows[1].update(high=400,volume=-1,trading_value=-1,adjustment_factor=0)
            rows.append(dict(rows[1]))
        with (root/'bars.csv').open('w',newline='') as stream:
            writer=csv.DictWriter(stream,fieldnames=rows[0]);writer.writeheader();writer.writerows(rows)

    def test_split_continuity_calendar_and_unchanged_raw_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);self.fixture(root)
            before=(root/'bars.csv').read_bytes()
            result=jq.inspect_dataset(root)
            self.assertTrue(result['passed'])
            self.assertEqual(result['adjustment_events'],1)
            self.assertEqual(result['split_continuity'][0]['raw_gap'],-.5)
            self.assertEqual(result['split_continuity'][0]['factor_normalized_gap_diagnostic'],0)
            self.assertEqual(before,(root/'bars.csv').read_bytes())

    def test_invalid_data_is_flagged_without_repair(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);self.fixture(root,True)
            result=jq.inspect_dataset(root)
            self.assertFalse(result['passed'])
            for issue in ('DUPLICATE_TICKER_SESSION','INVALID_RAW_OHLC','NEGATIVE_VOLUME','NEGATIVE_TRADING_VALUE','MISSING_OR_INVALID_ADJUSTMENT_FACTOR'):
                self.assertGreater(result['issue_counts'][issue],0)
            self.assertFalse(result['repairs_performed'])


if __name__ == '__main__':
    unittest.main()
