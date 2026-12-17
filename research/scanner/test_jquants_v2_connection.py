"""Offline HTTP/CLI integration tests: invented bars, key, responses and clock."""
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import gzip
import hashlib
import io
import json
import traceback
import unittest
import urllib.error
import urllib.parse
from unittest.mock import Mock, patch

from . import jquants_v2_connection as connection
from . import jquants_v2_candidate as candidate

DAY = '2030-01-04'
KEY = 'synthetic-api-key-never-real'


def bar(code='186A0', **changes):
    return dict(Date=DAY, Code=code, O=1000, H=1100, L=900, C=1050,
                Vo=100, Va=102000, AdjFactor=1, ExRT=None, **changes)


def response(payload=None, *, body=None, compressed=False):
    body = json.dumps(payload).encode() if body is None else body
    result = io.BytesIO(gzip.compress(body) if compressed else body)
    result.headers = {'Content-Encoding': 'gzip'} if compressed else {}
    return result


def http_error(status, retry_after=None):
    return urllib.error.HTTPError(connection.ENDPOINT, status, 'private ' + KEY,
        {'Retry-After': retry_after} if retry_after is not None else {}, io.BytesIO(KEY.encode()))


class ConnectionTests(unittest.TestCase):
    def setUp(self):
        self.opener = Mock()
        self.client = connection.DailyConnection(KEY, opener=self.opener)
        self.elapsed = 100.
        self.sleeps = []
        def sleep(seconds):
            self.sleeps.append(seconds)
            self.elapsed += seconds
        self.addCleanup(patch.stopall)
        patch.object(connection.time, 'monotonic', side_effect=lambda: self.elapsed).start()
        patch.object(connection.time, 'sleep', side_effect=sleep).start()
        patch.object(connection, '_utc_now', return_value=datetime(2030, 1, 5, tzinfo=timezone.utc)).start()

    def test_authentication_pagination_gzip_and_candidate_integration(self):
        first = dict(data=[bar()], pagination_key='next+/=& key')
        second = dict(data=[bar('72030')])
        self.opener.open.side_effect = [response(first), response(second, compressed=True)]
        result = self.client.fetch_daily(DAY)
        requests = [call.args[0] for call in self.opener.open.call_args_list]
        self.assertEqual(urllib.parse.parse_qs(urllib.parse.urlsplit(requests[0].full_url).query), {'date': [DAY]})
        self.assertEqual(urllib.parse.parse_qs(urllib.parse.urlsplit(requests[1].full_url).query),
                         {'date': [DAY], 'pagination_key': ['next+/=& key']})
        for request in requests:
            self.assertEqual(request.get_header('X-api-key'), KEY)
            self.assertNotIn(KEY, request.full_url)
        self.assertEqual(self.opener.open.call_args.kwargs['timeout'], 15)
        self.assertEqual(self.sleeps, [12.])
        parsed = result['candidate']
        self.assertEqual([b['ticker'] for b in parsed['bars']], ['186A0', '72030'])
        self.assertEqual(parsed['row_count'], 2)
        for field in ('forward_eligible', 'pit_verified', 'license_verified',
                      'price_basis_verified', 'volume_basis_verified', 'universe_complete_verified'):
            self.assertIs(parsed[field], False)
        self.assertIsNone(parsed['available_at'])
        for field in ('source_as_of', 'calendar', 'point_in_time_universe'):
            self.assertIsNone(parsed[field])
        self.assertFalse(connection.summary(result)['forward_eligible'])
        self.assertEqual(result['acquisition']['request_count'], 2)
        self.assertEqual(result['acquisition']['pages'][1]['response_body_sha256'],
                         hashlib.sha256(json.dumps(second).encode()).hexdigest())
        self.assertNotIn(KEY, json.dumps(result))
        self.assertNotIn('next+/=& key', json.dumps(result))

    def test_calendar_and_daily_share_http_rate_gate(self):
        calendar = {"data": [{"Date": DAY, "HolDiv": "1"}]}
        self.opener.open.side_effect = [response(calendar), response({"data": [bar()]})]
        payload, receipt = self.client._page({"from": DAY, "to": DAY},
                                             endpoint=connection.CALENDAR_ENDPOINT)
        self.assertEqual(payload, calendar)
        self.assertEqual(receipt["response_body_sha256"],
                         hashlib.sha256(json.dumps(calendar).encode()).hexdigest())
        self.client._page({"date": DAY})
        requests = [c.args[0] for c in self.opener.open.call_args_list]
        self.assertEqual([urllib.parse.urlsplit(r.full_url).path for r in requests],
                         ["/v2/markets/calendar", "/v2/equities/bars/daily"])
        self.assertEqual([r.get_header("X-api-key") for r in requests], [KEY, KEY])
        self.assertEqual(self.sleeps, [12.])
        self.assertEqual(self.client.request_count, 2)
        with self.assertRaisesRegex(connection.ConnectionFailure, "ENDPOINT_NOT_ALLOWED"):
            self.client._page({}, endpoint=connection.CALENDAR_ENDPOINT + "/other")
        self.assertEqual(self.opener.open.call_count, 2)

    def test_429_retries_without_changing_query_and_closes_error(self):
        error = http_error(429, '15')
        self.opener.open.side_effect = [error, response(dict(data=[bar()]))]
        result = self.client.fetch_daily(DAY)
        self.assertEqual(result['acquisition']['request_count'], 2)
        self.assertEqual(self.sleeps, [60.])
        self.assertTrue(error.closed)
        self.assertEqual(len({call.args[0].full_url for call in self.opener.open.call_args_list}), 1)

    def test_http_date_retry_after(self):
        self.opener.open.side_effect = [http_error(503, 'Sat, 05 Jan 2030 00:00:30 GMT'),
                                      response(dict(data=[bar()]))]
        self.client.fetch_daily(DAY)
        self.assertEqual(self.sleeps, [30.])

    def test_long_retry_after_stops_instead_of_retrying_early(self):
        for header in ('61', '120', '300', '9' * 400,
                       'Sat, 05 Jan 2030 00:02:00 GMT'):
            with self.subTest(header=header):
                client = connection.DailyConnection(KEY, opener=self.opener)
                self.opener.open.reset_mock()
                error = http_error(429, header)
                self.opener.open.side_effect = error
                with self.assertRaisesRegex(connection.ConnectionFailure, 'EXCEEDS_60_SECONDS'):
                    client.fetch_daily(DAY)
                with self.assertRaisesRegex(connection.ConnectionFailure, 'RATE_LIMIT_STOPPED'):
                    client.fetch_daily(DAY)
                self.assertTrue(error.closed)
                self.assertEqual(self.opener.open.call_count, 1)
        self.assertEqual(self.sleeps, [])

    def test_429_missing_short_and_http_date_headers_wait_at_least_60_seconds(self):
        for header in (None, '', '0', '15', ' 15 ', '59', '60',
                       'Sat, 05 Jan 2030 00:00:15 GMT',
                       'Sat, 05 Jan 2030 00:01:00 GMT',
                       'Fri, 04 Jan 2030 23:59:00 GMT'):
            with self.subTest(header=header):
                self.sleeps.clear()
                client = connection.DailyConnection(KEY, rpm=500, opener=self.opener)
                self.opener.open.side_effect = [http_error(429, header), response(dict(data=[bar()]))]
                client.fetch_daily(DAY)
                self.assertEqual(self.sleeps, [60.])
                self.assertEqual(client.request_count, 2)

    def test_invalid_retry_after_fails_closed_and_redacts_traceback(self):
        for header in (KEY, '-1', 'NaN', 'inf', '120.5', ' ',
                       'Sat, 05 Jan 2030 00:02:00'):
            with self.subTest(header=header):
                client = connection.DailyConnection(KEY, opener=self.opener)
                self.opener.open.reset_mock()
                self.opener.open.side_effect = http_error(429, header)
                try:
                    client.fetch_daily(DAY)
                except connection.ConnectionFailure as error:
                    self.assertEqual(str(error), 'JQUANTS_RETRY_AFTER_INVALID')
                    self.assertNotIn(KEY, traceback.format_exc())
                else:
                    self.fail('invalid Retry-After accepted')
                with self.assertRaisesRegex(connection.ConnectionFailure, 'RATE_LIMIT_STOPPED'):
                    client.fetch_daily(DAY)
                self.assertEqual(self.opener.open.call_count, 1)
        self.assertEqual(self.sleeps, [])

    def test_repeated_429_exhausts_attempts_and_stops_client_reuse(self):
        errors = [http_error(429) for _ in range(3)]
        self.opener.open.side_effect = errors
        with self.assertRaisesRegex(connection.ApiError, '^JQUANTS_HTTP_429$'):
            self.client.fetch_daily(DAY)
        self.assertEqual(self.sleeps, [60., 60.])
        with self.assertRaisesRegex(connection.ConnectionFailure, 'RATE_LIMIT_STOPPED'):
            self.client.fetch_daily(DAY)
        self.assertEqual(self.client.request_count, 3)
        self.assertTrue(all(error.closed for error in errors))

    def test_one_attempt_429_does_not_sleep_or_retry(self):
        client = connection.DailyConnection(KEY, max_attempts=1, opener=self.opener)
        self.opener.open.side_effect = http_error(429)
        with self.assertRaisesRegex(connection.ApiError, '^JQUANTS_HTTP_429$'):
            client.fetch_daily(DAY)
        with self.assertRaisesRegex(connection.ConnectionFailure, 'RATE_LIMIT_STOPPED'):
            client.fetch_daily(DAY)
        self.assertEqual(self.opener.open.call_count, 1)
        self.assertEqual(self.sleeps, [])

    def test_5xx_and_transport_keep_short_backoff(self):
        for status in (500, 502, 503, 504, None):
            with self.subTest(status=status):
                self.sleeps.clear()
                client = connection.DailyConnection(KEY, rpm=500, opener=self.opener)
                self.opener.open.side_effect = [
                    http_error(status) if status else urllib.error.URLError(KEY),
                    http_error(status) if status else TimeoutError(KEY),
                    response(dict(data=[bar()]))]
                client.fetch_daily(DAY)
                self.assertEqual(self.sleeps, [2., 4.])

    def test_5xx_respects_short_and_long_retry_after(self):
        self.opener.open.side_effect = [http_error(503, '15'), response(dict(data=[bar()]))]
        self.client.fetch_daily(DAY)
        self.assertEqual(self.sleeps, [15.])
        self.opener.open.side_effect = http_error(503, '120')
        with self.assertRaisesRegex(connection.ConnectionFailure, 'EXCEEDS_60_SECONDS'):
            self.client.fetch_daily(DAY)
        self.assertEqual(self.client.request_count, 3)

    def test_next_page_after_429_and_later_fetch_still_obey_free_rate(self):
        sent = []
        events = iter([http_error(429), response(dict(data=[bar()], pagination_key='next')),
                       http_error(429), response(dict(data=[bar('72030')])),
                       response(dict(data=[bar()]))])
        def send(*args, **kwargs):
            sent.append(self.elapsed)
            event = next(events)
            if isinstance(event, Exception):
                raise event
            return event
        self.opener.open.side_effect = send
        self.client.fetch_daily(DAY)
        self.client.fetch_daily(DAY)
        self.assertEqual(sent, [100., 160., 172., 232., 244.])
        urls = [call.args[0].full_url for call in self.opener.open.call_args_list]
        self.assertEqual(urls[0], urls[1])
        self.assertEqual(urls[2], urls[3])

    def test_many_pages_use_free_rate_without_burst(self):
        sent = []
        def send(*args, **kwargs):
            sent.append(self.elapsed)
            payload = dict(data=[bar(str(10000 + len(sent)))])
            if len(sent) < 7:
                payload['pagination_key'] = str(len(sent))
            return response(payload)
        self.opener.open.side_effect = send
        result = self.client.fetch_daily(DAY)
        self.assertEqual(result['acquisition']['page_count'], 7)
        self.assertEqual(sent, [100., 112., 124., 136., 148., 160., 172.])
        for start in sent:
            self.assertLessEqual(sum(start <= t < start + 60 for t in sent), 5)

    def test_early_sleep_return_stops_before_retry_or_next_page(self):
        for first in (http_error(429), response(dict(data=[], pagination_key='next'))):
            with self.subTest(first=type(first).__name__):
                client = connection.DailyConnection(KEY, opener=self.opener)
                self.opener.open.reset_mock()
                self.opener.open.side_effect = [first, response(dict(data=[]))]
                with patch.object(connection.time, 'sleep') as sleeper:
                    with self.assertRaisesRegex(connection.ConnectionFailure, 'REQUEST_WAIT_INCOMPLETE'):
                        client.fetch_daily(DAY)
                    self.assertEqual(sleeper.call_count, 1)
                self.assertEqual(self.opener.open.call_count, 1)

    def test_interrupted_cooldown_is_preserved_across_fetch_calls(self):
        self.opener.open.side_effect = [http_error(429), response(dict(data=[bar()]))]
        with patch.object(connection.time, 'sleep', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.client.fetch_daily(DAY)
        self.client.fetch_daily(DAY)
        self.assertEqual(self.sleeps, [60.])
        self.assertEqual(self.client.request_count, 2)

    def test_rate_counter_is_not_shared_between_clients(self):
        # Document the boundary: callers must coordinate the whole account.
        other = connection.DailyConnection(KEY, opener=self.opener)
        self.opener.open.side_effect = [response(dict(data=[])), response(dict(data=[]))]
        self.client.fetch_daily(DAY)
        other.fetch_daily(DAY)
        self.assertEqual(self.sleeps, [])
        self.assertEqual(self.client.request_count, 1)
        self.assertEqual(other.request_count, 1)

    def test_transient_transport_retries_are_bounded_and_redacted(self):
        self.opener.open.side_effect = urllib.error.URLError('private ' + KEY)
        with self.assertRaisesRegex(connection.ConnectionFailure, '^JQUANTS_TRANSPORT_FAILURE$'):
            self.client.fetch_daily(DAY)
        self.assertEqual(self.client.request_count, 3)
        self.assertGreaterEqual(sum(self.sleeps), 24)

    def test_401_403_and_other_permanent_errors_do_not_retry_or_echo_body(self):
        for status in (400, 401, 403, 404, 302):
            with self.subTest(status=status):
                self.opener.open.reset_mock()
                self.opener.open.side_effect = http_error(status)
                with self.assertRaises(connection.ApiError) as caught:
                    self.client.fetch_daily(DAY)
                self.assertEqual(str(caught.exception), f'JQUANTS_HTTP_{status}')
                self.assertEqual(self.opener.open.call_count, 1)

    def test_retry_exhaustion_reports_http_status(self):
        self.opener.open.side_effect = [http_error(503) for _ in range(3)]
        with self.assertRaisesRegex(connection.ApiError, 'HTTP_503'):
            self.client.fetch_daily(DAY)
        self.assertEqual(self.client.request_count, 3)

    def test_default_opener_disables_redirects(self):
        client = connection.DailyConnection(KEY)
        handlers = [handler for handler in client._opener.handlers
                    if isinstance(handler, connection._NoRedirect)]
        self.assertEqual(len(handlers), 1)
        self.assertIsNone(handlers[0].redirect_request(None, None, 302, '', {}, 'https://example.invalid'))

    def test_duplicate_json_keys_and_nonfinite_numbers_are_rejected_before_parser(self):
        for body in (b'{"data":[],"data":[]}', b'{"data":[],"ignored":NaN}',
                     b'{"data":[],"ignored":Infinity}', b'{"data":[],"ignored":1e999}',
                     b'{"data":[{"Code":"186A0","Code":"72030"}]}'):
            with self.subTest(body=body):
                self.opener.open.return_value = response(body=body)
                with self.assertRaises(connection.ConnectionFailure):
                    self.client.fetch_daily(DAY)

    def test_invalid_response_schema_and_json_are_redacted(self):
        for body in (b'[]', b'{"data":null}', b'{"data":{}}', b'not-json', b'\xff'):
            with self.subTest(body=body):
                self.opener.open.return_value = response(body=body)
                with self.assertRaises(connection.ConnectionFailure):
                    self.client.fetch_daily(DAY)

    def test_credential_echo_is_not_returned(self):
        self.opener.open.return_value = response(dict(data=[], error=KEY))
        with self.assertRaisesRegex(connection.ConnectionFailure, '^JQUANTS_RESPONSE_CONTAINS_CREDENTIAL$'):
            self.client.fetch_daily(DAY)

    def test_plain_and_gzip_body_sizes_are_bounded(self):
        for compressed in (False, True):
            with self.subTest(compressed=compressed), patch.object(candidate, 'MAX_PAGE_BYTES', 128):
                self.opener.open.return_value = response(body=b' ' * 129, compressed=compressed)
                with self.assertRaisesRegex(connection.ConnectionFailure, 'TOO_LARGE'):
                    self.client.fetch_daily(DAY)

    def test_corrupt_gzip_is_fixed_diagnostic(self):
        reply = response(body=b'not-gzip')
        reply.headers = {'Content-Encoding': 'gzip'}
        self.opener.open.return_value = reply
        with self.assertRaisesRegex(connection.ConnectionFailure, 'INVALID_GZIP'):
            self.client.fetch_daily(DAY)

    def test_pagination_cycles_invalid_tokens_and_page_limit_fail_without_partial_result(self):
        for token in ('same', '', 123):
            with self.subTest(token=token):
                self.opener.open.side_effect = [response(dict(data=[], pagination_key=token)) for _ in range(2)]
                with self.assertRaises((connection.ConnectionFailure, candidate.CandidateError)):
                    self.client.fetch_daily(DAY)
        with patch.object(candidate, 'MAX_PAGES', 2):
            self.opener.open.side_effect = [response(dict(data=[], pagination_key=str(i))) for i in range(2)]
            with self.assertRaisesRegex(connection.ConnectionFailure, 'PAGE_COUNT_LIMIT'):
                self.client.fetch_daily(DAY)

    def test_incomplete_second_page_fails_without_partial_success(self):
        self.opener.open.side_effect = [response(dict(data=[bar()], pagination_key='next')), http_error(403)]
        with self.assertRaises(connection.ApiError):
            self.client.fetch_daily(DAY)

    def test_duplicate_rows_and_wrong_dates_are_rejected_by_existing_parser(self):
        for rows in ([bar(), bar()], [dict(bar(), Date='2030-01-03')]):
            with self.subTest(rows=rows):
                self.opener.open.return_value = response(dict(data=rows))
                with self.assertRaises(candidate.CandidateError):
                    self.client.fetch_daily(DAY)

    def test_total_limits_reject_all_pages(self):
        with patch.object(candidate, 'MAX_ROWS', 1):
            self.opener.open.side_effect = [response(dict(data=[bar()], pagination_key='next')),
                                          response(dict(data=[bar('72030')]))]
            with self.assertRaisesRegex(connection.ConnectionFailure, 'TOTAL_RESPONSE_LIMIT'):
                self.client.fetch_daily(DAY)

    def test_empty_success_is_not_reported_as_usable_data(self):
        self.opener.open.return_value = response(dict(data=[]))
        result = connection.summary(self.client.fetch_daily(DAY))
        self.assertEqual(result['status'], 'EMPTY_RESPONSE')
        self.assertEqual(result['usable_row_count'], 0)

    def test_null_raw_values_remain_diagnostics_without_adjusted_fallback(self):
        row = dict(bar(), O=None, H=None, L=None, C=None, Vo=None, Va=None,
                   AdjO=12345, AdjH=12345, AdjL=12345, AdjC=12345, AdjVo=100,
                   AdjFactor=0.5, ExRT='SYNTHETIC_SPLIT')
        self.opener.open.return_value = response(dict(data=[row]))
        result = self.client.fetch_daily(DAY)
        parsed_bar = result['candidate']['bars'][0]
        for field in ('open', 'high', 'low', 'close', 'volume', 'trading_value', 'split'):
            self.assertIsNone(parsed_bar[field])
        self.assertEqual(parsed_bar['halted'], 'UNKNOWN')
        report = connection.summary(result)
        self.assertEqual(report['unusable_row_count'], 1)
        self.assertFalse(report['forward_eligible'])
        self.assertNotIn('12345', json.dumps(report))

    def test_next_morning_latest_and_claimed_permissions_never_admit_forward(self):
        self.opener.open.return_value = response(dict(
            data=[bar()], latest=True, license_verified=True, pit_verified=True,
            forward_eligible=True, available_at='2030-01-04T00:00:00Z'))
        result = self.client.fetch_daily(DAY)
        self.assertTrue(result['acquisition']['completed_at'].startswith('2030-01-05'))
        for field in ('license_verified', 'pit_verified', 'forward_eligible'):
            self.assertIs(result['candidate'][field], False)
        self.assertIsNone(result['candidate']['available_at'])
        self.assertFalse(connection.summary(result)['forward_eligible'])

    def test_invalid_dates_and_settings_do_not_connect(self):
        for day in ('2030-02-30', '20300104', '../2030-01-04'):
            with self.subTest(day=day), self.assertRaises(candidate.CandidateError):
                self.client.fetch_daily(day)
        for options in ({'rpm': 0}, {'rpm': True}, {'rpm': 501}, {'timeout': float('nan')},
                        {'timeout': 0}, {'timeout': 61}, {'max_attempts': 4}, {'max_attempts': True}):
            with self.subTest(options=options), self.assertRaises(connection.ConnectionFailure):
                connection.DailyConnection(KEY, **options)
        for key in ('', ' ', 'key\nheader', '日本語'):
            with self.subTest(key=key), self.assertRaises(connection.ConnectionFailure):
                connection.DailyConnection(key)
        self.opener.open.assert_not_called()


class CliTests(unittest.TestCase):
    def invoke(self, *args):
        output = io.StringIO()
        with redirect_stdout(output):
            code = connection.main(list(args))
        return code, json.loads(output.getvalue())

    def test_dry_run_loads_no_credentials_and_opens_no_connection(self):
        with patch.object(connection, 'load_env', side_effect=AssertionError('credentials')), \
                patch.object(connection, 'DailyConnection', side_effect=AssertionError('network')):
            code, result = self.invoke('--date', DAY)
        self.assertEqual(code, 0)
        self.assertEqual(result['status'], 'NOT_EXECUTED')
        self.assertEqual(result['rpm'], 5)

    def test_cli_long_429_is_sanitized_without_stderr(self):
        opener = Mock()
        opener.open.side_effect = http_error(429, '120')
        client = connection.DailyConnection(KEY, opener=opener)
        stderr = io.StringIO()
        with patch.object(connection, 'load_env', return_value=KEY), \
                patch.object(connection, 'DailyConnection', return_value=client), \
                redirect_stderr(stderr):
            code, result = self.invoke('--date', DAY, '--execute')
        self.assertEqual(code, 1)
        self.assertEqual(result, dict(status='ERROR', reason='JQUANTS_RETRY_AFTER_EXCEEDS_60_SECONDS'))
        self.assertEqual(stderr.getvalue(), '')
        self.assertEqual(opener.open.call_count, 1)

    def test_missing_key_has_actionable_error_without_traceback(self):
        with patch.object(connection, 'load_env', side_effect=RuntimeError('JQUANTS_API_KEY_NOT_SET')):
            code, result = self.invoke('--date', DAY, '--execute')
        self.assertEqual(code, 1)
        self.assertEqual(result['reason'], 'JQUANTS_API_KEY_NOT_SET')

    def test_cli_success_contains_counts_but_no_prices_tokens_or_key(self):
        opener = Mock()
        opener.open.return_value = response(dict(data=[bar()]))
        client = connection.DailyConnection(KEY, opener=opener)
        with patch.object(connection, 'load_env', return_value=KEY), \
                patch.object(connection, 'DailyConnection', return_value=client):
            code, result = self.invoke('--date', DAY, '--execute')
        self.assertEqual(code, 0)
        self.assertEqual(result['usable_row_count'], 1)
        for secret in (KEY, '"bars"', '"close"', '"pagination_key"', '1050'):
            self.assertNotIn(secret, json.dumps(result))

    def test_empty_cli_response_has_nonzero_exit(self):
        opener = Mock()
        opener.open.return_value = response(dict(data=[]))
        client = connection.DailyConnection(KEY, opener=opener)
        with patch.object(connection, 'load_env', return_value=KEY), \
                patch.object(connection, 'DailyConnection', return_value=client):
            code, result = self.invoke('--date', DAY, '--execute')
        self.assertEqual(code, 1)
        self.assertEqual(result['status'], 'EMPTY_RESPONSE')

    def test_configuration_io_error_is_redacted(self):
        with patch.object(connection, 'load_env', side_effect=OSError('private ' + KEY)):
            code, result = self.invoke('--date', DAY, '--execute')
        self.assertEqual(code, 1)
        self.assertNotIn(KEY, json.dumps(result))




def master_row(code='186A0', product='011', market='0111', **changes):
    item = dict(Date=DAY, Code=code, ProdCat=product, Mkt=market)
    item.update(changes)
    return item


class MasterResearchTests(unittest.TestCase):
    """Master-vs-Daily is an offline diagnostic; never a PIT certification."""

    def setUp(self):
        self.opener = Mock()
        self.client = connection.DailyConnection(KEY, opener=self.opener)
        self.elapsed = 100.0
        self.sleeps = []
        def fake_sleep(seconds):
            self.sleeps.append(seconds)
            self.elapsed += seconds
        self.addCleanup(patch.stopall)
        patch.object(connection.time, 'monotonic', side_effect=lambda: self.elapsed).start()
        patch.object(connection.time, 'sleep', side_effect=fake_sleep).start()
        patch.object(connection, '_utc_now',
                     return_value=datetime(2030, 1, 5, tzinfo=timezone.utc)).start()

    def test_master_one_page_counts_classification_and_shared_rate_gate(self):
        self.opener.open.side_effect = [
            response(dict(data=[master_row(), master_row('72030', '021')])),
            response(dict(data=[bar(), bar('72030'), bar('85240')]))]
        result = self.client.fetch_with_master(DAY)
        self.assertEqual((result['master_row_count'], result['row_count']), (2, 3))
        self.assertEqual(result['ordinary_expected_count'], 1)
        self.assertEqual(result['ordinary_candidate_count'], 1)
        self.assertEqual(result['usable_row_count'], 1)
        self.assertEqual(result['missing_count'], 0)
        self.assertEqual(result['master_non_ordinary_count'], 1)
        self.assertEqual(result['daily_non_ordinary_count'], 1)
        self.assertEqual(result['unclassified_count'], 1)
        self.assertEqual(result['request_count'], 2)
        self.assertEqual(self.sleeps, [12.])
        for flag in ('production_certified','forward_eligible','pit_verified',
                     'license_verified','calendar_verified'):
            self.assertIs(result[flag], False)
        self.assertEqual(result['calendar_status'], 'UNKNOWN')
        urls = [call.args[0].full_url for call in self.opener.open.call_args_list]
        self.assertTrue(urls[0].startswith(connection.MASTER_ENDPOINT+'?'))
        self.assertTrue(urls[1].startswith(connection.ENDPOINT+'?'))
        self.assertNotIn(KEY, json.dumps(result))
        self.assertNotIn('186A0', json.dumps(result))
        self.assertNotIn('1050', json.dumps(result))

    def test_master_two_pages_and_daily_pagination_share_one_clock(self):
        self.opener.open.side_effect = [
            response(dict(data=[master_row()],pagination_key='master-next')),
            response(dict(data=[master_row('72030','021')])),
            response(dict(data=[bar(), bar('72030')]))]
        result = self.client.fetch_with_master(DAY)
        self.assertEqual(result['request_count'],3)
        self.assertEqual(result['page_count'],3)
        self.assertEqual(self.sleeps,[12.,12.])
        urls = [call.args[0].full_url for call in self.opener.open.call_args_list]
        self.assertEqual(urllib.parse.parse_qs(urllib.parse.urlsplit(urls[1]).query),
                         {'date':[DAY], 'pagination_key':['master-next']})
        self.assertEqual(result['missing_count'],0)
        self.assertEqual(result['unclassified_count'],0)

    def test_missing_master_ordinary_ticker_is_not_silently_omitted(self):
        self.opener.open.side_effect = [
            response(dict(data=[master_row(), master_row('83060')])),
            response(dict(data=[bar()]))]
        result=self.client.fetch_with_master(DAY)
        self.assertEqual(result['ordinary_expected_count'],2)
        self.assertEqual(result['ordinary_candidate_count'],1)
        self.assertEqual(result['missing_count'],1)
        self.assertFalse(result['forward_eligible'])

    def test_master_bad_rows_fail_before_daily_fetch(self):
        invalid=[
            (master_row(Date='2030-01-05'),'MASTER_DATE_MISMATCH'),
            (master_row(Code='INVALID-!'),'MASTER_CODE_INVALID'),
            (master_row(ProdCat='XXX'),'MASTER_CLASSIFICATION_INVALID'),
            (master_row(Mkt=None),'MASTER_CLASSIFICATION_INVALID'),
            ({'Date':DAY,'Code':'186A0','ProdCat':'011'},'MASTER_CLASSIFICATION_INVALID'),
        ]
        for item, reason in invalid:
            with self.subTest(reason=reason, row=item):
                self.opener.open.reset_mock()
                self.opener.open.side_effect=[response(dict(data=[item]))]
                client=connection.DailyConnection(KEY,opener=self.opener)
                with self.assertRaisesRegex(connection.ConnectionFailure,reason):
                    client.fetch_with_master(DAY)
                self.assertEqual(self.opener.open.call_count,1)

    def test_master_duplicate_and_pagination_cycle_are_rejected(self):
        for payloads, reason in (
            ([dict(data=[master_row(),master_row()])],'MASTER_DUPLICATE_CODE'),
            ([dict(data=[master_row()],pagination_key='again'),
              dict(data=[master_row('83060')],pagination_key='again')],'PAGINATION_CYCLE'),
        ):
            with self.subTest(reason=reason):
                self.opener.open.reset_mock()
                self.opener.open.side_effect=[response(p) for p in payloads]
                client=connection.DailyConnection(KEY,opener=self.opener)
                with self.assertRaisesRegex(connection.ConnectionFailure,reason):
                    client.fetch_with_master(DAY)
                self.assertEqual(self.opener.open.call_count,len(payloads))

    def test_cross_endpoint_429_uses_conservative_wait(self):
        self.opener.open.side_effect=[
            http_error(429, '15'),
            response(dict(data=[master_row()])),
            response(dict(data=[bar()]))]
        self.client.fetch_with_master(DAY)
        self.assertEqual(self.sleeps,[60.,12.])
        self.assertEqual(self.opener.open.call_count,3)

    def test_dry_run_master_avoids_key_and_network(self):
        stdout=io.StringIO()
        with patch.object(connection,'load_env',
                          side_effect=AssertionError('key accessed')),redirect_stdout(stdout):
            code=connection.main(['--date',DAY,'--with-master'])
        data=json.loads(stdout.getvalue())
        self.assertEqual(code,0)
        self.assertEqual(data['status'],'NOT_EXECUTED')
        self.assertEqual(data['master_endpoint'],connection.MASTER_ENDPOINT)
        self.assertNotIn(KEY,stdout.getvalue())

    def test_master_cli_uses_summary_without_raw_data(self):
        self.opener.open.side_effect=[
            response(dict(data=[master_row()])),
            response(dict(data=[bar()]))]
        stdout=io.StringIO()
        with patch.object(connection,'load_env',return_value=KEY),\
                patch.object(connection,'DailyConnection',return_value=self.client),\
                redirect_stdout(stdout):
            code=connection.main(['--date',DAY,'--execute','--with-master'])
        result=json.loads(stdout.getvalue())
        self.assertEqual(code,0)
        self.assertEqual(result['ordinary_expected_count'],1)
        self.assertEqual(result['ordinary_candidate_count'],1)
        self.assertEqual(result['missing_count'],0)
        self.assertIs(result['forward_eligible'],False)
        for protected in (KEY,'186A0','1050','"bars"','"pagination_key"'):
            self.assertNotIn(protected,stdout.getvalue())

    def test_master_cli_missing_ordinary_fails_closed(self):
        self.opener.open.side_effect=[
            response(dict(data=[master_row(),master_row('83060')])),
            response(dict(data=[bar()]))]
        stdout=io.StringIO()
        with patch.object(connection,'load_env',return_value=KEY),\
                patch.object(connection,'DailyConnection',return_value=self.client),\
                redirect_stdout(stdout):
            code=connection.main(['--date',DAY,'--execute','--with-master'])
        data=json.loads(stdout.getvalue())
        self.assertEqual(code,1)
        self.assertEqual(data['missing_count'],1)
        self.assertIs(data['forward_eligible'],False)

if __name__ == '__main__':
    unittest.main()
