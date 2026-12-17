"""Published MCP envelopes, synthetic prices only; no network or model run."""
import copy
import hashlib
import io
import json
import os
import select
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

from engine import fresh_bridge as fresh
from engine import minimal_trial as core
from providers.jp.bigdata.adapter import (
    COMPANY_TEARSHEET, FIND_SECURITIES, CompanyOverviewAdapter, normalize_company_overview)
from providers.jp.bigdata import live
from tests import test_fresh_timezone as fixture


def security_response(ticker):
    # Shape observed from the published find_securities tool on 2026-10-15.
    # IDs are invented; no acquired response or market values are fixtures.
    row = dict(id='SYNTHETIC_' + ticker, security_type='COMPANY', listing_type='PUBLIC',
               isin_values=[fresh.CORE_ISINS[ticker]], listing_values=['XTKS:' + ticker])
    return dict(content=[dict(type='text', text=json.dumps([dict(results=[row])]))], isError=False)


def overview_response(ticker):
    return dict(isError=False, content=[dict(type='text', text='Provider display text')],
                structuredContent=dict(company_overview=dict(
                    price=123.456789, timestamp=fixture.PROVIDER.isoformat(),
                    isin=fresh.CORE_ISINS[ticker], exchange='JPX', currency='JPY',
                    source=dict(provider_id='FMP', name='Synthetic provider'),
                    as_of_utc_timestamp=fixture.PROVIDER.isoformat(),
                    secret_body='DO_NOT_PERSIST_PROVIDER_BODY', volume=999999)))


def mock_tools():
    def dispatch(name, arguments):
        if name == FIND_SECURITIES:
            return security_response(arguments['query'])
        if name == COMPANY_TEARSHEET:
            return overview_response(arguments['rp_entity_id'].removeprefix('SYNTHETIC_'))
        raise AssertionError('UNEXPECTED_TOOL')
    return Mock(side_effect=dispatch)


def offline_stdio_probe():
    """Child for the mocked host transport test; stops before model execution."""
    with patch.object(fresh, '_receipt_now', return_value=fixture.EXECUTION):
        for ticker in core.CORE:
            ticket = fresh.capture_fresh_close(ticker, fixture.PREVIOUS,
                lambda: live.fetch_company_overview(ticker=ticker, isin=fresh.CORE_ISINS[ticker]))
            _, audit = fresh.consume_fresh_close(ticket, ticker, fixture.PREVIOUS,
                                                fixture.EXECUTION, fixture.CUTOFF)
            assert audit['PIT_validation'] == 'PASS'
    print('CORE6_OFFLINE_FRESH_VALIDATION_PASS', flush=True)


class ProviderAdapterTests(unittest.TestCase):
    def setUp(self):
        self.tools = mock_tools()
        self.fetch = CompanyOverviewAdapter(self.tools)

    def test_core6_actual_tool_arguments_normalized_fresh_and_existing_validation(self):
        for ticker in core.CORE:
            with self.subTest(ticker=ticker):
                response = self.fetch(ticker=ticker, isin=fresh.CORE_ISINS[ticker])
                overview = response['structuredContent']['company_overview']
                self.assertEqual(set(overview), {'price', 'timestamp', 'isin', 'exchange',
                                                'currency', 'source', 'as_of_utc_timestamp'})
                self.assertEqual(overview['isin'], fresh.CORE_ISINS[ticker])
                self.assertEqual((overview['exchange'], overview['currency'], overview['source']),
                                 ('JPX', 'JPY', {'provider_id': 'FMP'}))
                self.assertEqual(response['provider_response_sha256'], hashlib.sha256(
                    core.canonical_bytes(overview_response(ticker))).hexdigest())
                self.assertNotIn('DO_NOT_PERSIST', json.dumps(response))
                with patch.object(fresh, '_receipt_now', return_value=fixture.EXECUTION):
                    ticket = fresh.capture_fresh_close(ticker, fixture.PREVIOUS,
                        lambda: self.fetch(ticker=ticker, isin=fresh.CORE_ISINS[ticker]))
                    price, audit = fresh.consume_fresh_close(ticket, ticker, fixture.PREVIOUS,
                                                          fixture.EXECUTION, fixture.CUTOFF)
                self.assertEqual(price, 123.456789)
                self.assertEqual(audit['PIT_validation'], 'PASS')
                self.tools.assert_any_call(FIND_SECURITIES, dict(query=ticker, countries=['JP'],
                    listing_type='PUBLIC', security_types=['COMPANY']))
                self.tools.assert_any_call(COMPANY_TEARSHEET, dict(rp_entity_id='SYNTHETIC_' + ticker,
                    company_type='Public', sections=['company_overview'], include_source_attribution=True))

    def test_json_text_tearsheet_supported_without_parsing_display_prose(self):
        response = overview_response('6857')
        payload = response.pop('structuredContent')
        response['content'] = [dict(type='text', text=json.dumps(payload))]
        self.assertEqual(normalize_company_overview(response, ticker='6857',
            isin=fresh.CORE_ISINS['6857'])['structuredContent'], payload_without_extras(payload))

    def test_request_count_includes_security_lookup_tearsheet_and_failed_calls(self):
        self.fetch(ticker='6857', isin=fresh.CORE_ISINS['6857'])
        self.assertEqual(self.fetch.request_count, 2)
        self.tools.side_effect = OSError('private provider detail')
        with self.assertRaises(OSError):
            self.fetch(ticker='7203', isin=fresh.CORE_ISINS['7203'])
        self.assertEqual(self.fetch.request_count, 3)
        self.assertEqual(self.fetch.request_count, self.tools.call_count)

    def test_required_values_never_inferred_from_request_or_other_sections(self):
        for path in (('price',), ('timestamp',), ('isin',), ('exchange',), ('currency',),
                     ('source',), ('source', 'provider_id')):
            with self.subTest(path=path):
                response = overview_response('6857')
                datum = response['structuredContent']['company_overview']
                if len(path) == 2:
                    datum = datum[path[0]]
                del datum[path[-1]]
                response['structuredContent']['price_performance'] = dict(current_price=123,
                                                                         price_currency='JPY')
                with self.assertRaises(ValueError):
                    normalize_company_overview(response, ticker='6857', isin=fresh.CORE_ISINS['6857'])

    def test_bad_values_and_provider_errors_rejected(self):
        for field, value in (('price', True), ('price', 0), ('price', float('nan')),
                             ('price', float('inf')), ('price', '123'), ('exchange', 'XTKS'),
                             ('currency', 'USD'), ('isin', fresh.CORE_ISINS['7203']),
                             ('timestamp', '2026-10-15T15:30:00'),
                             ('as_of_utc_timestamp', 'invalid'), ('source', dict(provider_id='OTHER'))):
            with self.subTest(field=field, value=value):
                response = overview_response('6857')
                response['structuredContent']['company_overview'][field] = value
                with self.assertRaises(ValueError):
                    normalize_company_overview(response, ticker='6857', isin=fresh.CORE_ISINS['6857'])
        for response in ({'isError': True}, {'content': [dict(type='text', text='not JSON')]},
                         {'content': []}, {'structuredContent': {'other_section': {}}}):
            with self.subTest(response=response), self.assertRaises(ValueError):
                normalize_company_overview(response, ticker='6857', isin=fresh.CORE_ISINS['6857'])

    def test_security_selection_checks_isin_listing_type_and_ambiguity_before_price_call(self):
        for change in ('isin', 'listing', 'private', 'missing_type', 'fund', 'duplicate', 'missing_id'):
            response = security_response('6857')
            payload = json.loads(response['content'][0]['text'])
            row = payload[0]['results'][0]
            if change == 'isin': row['isin_values'] = [fresh.CORE_ISINS['7203']]
            if change == 'listing': row['listing_values'] = ['XTKS:7203']
            if change == 'private': row['listing_type'] = 'PRIVATE'
            if change == 'missing_type': del row['listing_type']
            if change == 'fund': row['security_type'] = 'ETF'
            if change == 'duplicate': payload[0]['results'].append(copy.deepcopy(row))
            if change == 'missing_id': del row['id']
            response['content'][0]['text'] = json.dumps(payload)
            tools = Mock(return_value=response)
            with self.subTest(change=change), self.assertRaises(ValueError):
                CompanyOverviewAdapter(tools)(ticker='6857', isin=fresh.CORE_ISINS['6857'])
            self.assertEqual(tools.call_count, 1)

    def test_select_matching_security_instead_of_first_search_hit(self):
        response = security_response('6857')
        payload = json.loads(response['content'][0]['text'])
        payload[0]['results'].insert(0, json.loads(security_response('7203')['content'][0]['text'])[0]['results'][0])
        response['content'][0]['text'] = json.dumps(payload)
        self.tools.side_effect = [response, overview_response('6857')]
        self.fetch(ticker='6857', isin=fresh.CORE_ISINS['6857'])
        self.assertEqual(self.tools.call_args.args[1]['rp_entity_id'], 'SYNTHETIC_6857')

    def test_async_tool_caller_and_invalid_core_identity_rejected(self):
        async def asynchronous(name, arguments):
            return {}
        with self.assertRaisesRegex(ValueError, 'SYNCHRONOUS'):
            CompanyOverviewAdapter(asynchronous)
        for ticker, isin in (('AAPL', 'US0378331005'), ('6857', fresh.CORE_ISINS['7203'])):
            with self.assertRaisesRegex(ValueError, 'CORE_IDENTITY'):
                self.fetch(ticker=ticker, isin=isin)
        self.tools.assert_not_called()
        with self.assertRaisesRegex(ValueError, 'SYNCHRONOUS'):
            CompanyOverviewAdapter(lambda *_: asynchronous(None, None))(
                ticker='6857', isin=fresh.CORE_ISINS['6857'])

    def test_existing_bridge_rejects_stale_intraday_future_and_future_asof(self):
        for field, value in (('timestamp', '2026-10-14T15:30:00+09:00'),
                             ('timestamp', '2026-10-15T15:29:59+09:00'),
                             ('timestamp', '2026-10-16T15:30:00+09:00'),
                             ('as_of_utc_timestamp', '2026-10-17T00:00:00+00:00')):
            response = overview_response('6857')
            response['structuredContent']['company_overview'][field] = value
            fetch = lambda: normalize_company_overview(response, ticker='6857', isin=fresh.CORE_ISINS['6857'])
            with self.subTest(field=field, value=value), \
                    patch.object(fresh, '_receipt_now', return_value=fixture.EXECUTION), \
                    self.assertRaises(ValueError):
                fresh.capture_fresh_close('6857', fixture.PREVIOUS, fetch)


def payload_without_extras(payload):
    overview = payload['company_overview']
    result = {key: overview[key] for key in ('price', 'timestamp', 'isin', 'exchange',
                                            'currency', 'as_of_utc_timestamp')}
    result['source'] = {'provider_id': 'FMP'}
    return {'company_overview': result}


class ProviderResolutionTests(unittest.TestCase):
    write = fixture.FreshTimezoneResolutionTests.write

    def setUp(self):
        fixture.FreshTimezoneResolutionTests.setUp(self)
        self.tools = mock_tools()
        self.fetcher = Mock(wraps=CompanyOverviewAdapter(self.tools))

    def test_oct16_core6_provider_adapter_to_resolver_without_forecast_or_persistence(self):
        resolved, resolver = fixture.FreshTimezoneResolutionTests.resolve(self)
        for ticker, result in resolved.items():
            self.assertIsNotNone(result, ticker)
            self.assertEqual(result['route'], 'bigdata-fmp-fresh')
            self.assertEqual(result['item'].session, fixture.PREVIOUS)
            self.assertEqual(set(result['item'].value), set(core.REQUIRED_FEATURES))
        self.assertEqual([a['status'] for a in resolver.attempts], ['RESOLVED'] * 12)
        self.assertEqual(self.tools.call_count, 12)

    def test_one_bad_provider_identity_is_target_local(self):
        dispatch = self.tools.side_effect
        def wrong_identity(name, arguments):
            response = dispatch(name, arguments)
            if name == COMPANY_TEARSHEET and arguments['rp_entity_id'] == 'SYNTHETIC_8306':
                response['structuredContent']['company_overview']['isin'] = fresh.CORE_ISINS['6857']
            return response
        self.tools.side_effect = wrong_identity
        resolved, _ = fixture.FreshTimezoneResolutionTests.resolve(self)
        self.assertEqual([ticker for ticker, value in resolved.items() if value is None], ['8306'])


class StdioToolTests(unittest.TestCase):
    def test_concrete_export_matches_existing_callback_contract(self):
        self.assertTrue(callable(live.fetch_company_overview))
        reader = io.StringIO(json.dumps(dict(id=1, result=security_response('6857'))) + '\n')
        writer = io.StringIO()
        caller = live.StdioToolCaller(reader, writer)
        self.assertEqual(caller(FIND_SECURITIES, dict(query='6857')), security_response('6857'))
        self.assertEqual(json.loads(writer.getvalue().removeprefix(live.REQUEST_PREFIX)),
                         dict(id=1, name=FIND_SECURITIES, arguments=dict(query='6857')))
        self.assertNotIn('results', writer.getvalue())

    def test_eof_wrong_id_and_error_reply_fail_without_leaking_body(self):
        for reply in ('', '{}', '{', json.dumps(dict(id=2, result={})),
                      json.dumps(dict(id=1, error='DO_NOT_PERSIST_PROVIDER_BODY'))):
            caller = live.StdioToolCaller(io.StringIO(reply), io.StringIO())
            with self.subTest(reply=reply), self.assertRaisesRegex(ValueError, '^BIGDATA_TOOL_REPLY_') as caught:
                caller(FIND_SECURITIES, {})
            self.assertNotIn('DO_NOT_PERSIST', str(caught.exception))
        with self.assertRaisesRegex(ValueError, 'TOOL_NOT_ALLOWED'):
            live.StdioToolCaller(io.StringIO(), io.StringIO())('invented_tool', {})

    def test_pty_host_transport_core6_existing_fresh_validation_no_echo_no_model(self):
        import pty
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        # Exercise the same exported callback and PTY transport used by the
        # tool host, stopping at Fresh validation. No daily runner is invoked.
        code = 'from tests.test_bigdata_provider_adapter import offline_stdio_probe; offline_stdio_probe()'
        process = subprocess.Popen([sys.executable, '-u', '-c', code], stdin=slave,
                                   stdout=slave, stderr=slave, cwd=core.ROOT)
        os.close(slave)
        self.addCleanup(lambda: process.poll() is None and process.kill())
        transcript = bytearray()
        pending = b''
        tools = mock_tools()
        for sequence in range(1, 13):
            while b'\n' not in pending:
                self.assertTrue(select.select([master], [], [], 10)[0], 'IPC_TIMEOUT')
                chunk = os.read(master, 65536)
                transcript.extend(chunk)
                pending += chunk
            line, pending = pending.split(b'\n', 1)
            request = json.loads(line.decode().removeprefix(live.REQUEST_PREFIX))
            self.assertEqual(request['id'], sequence)
            response = tools(request['name'], request['arguments'])
            # Exceed the normal PTY canonical-input limit; it must not echo or
            # truncate the opaque provider body.
            response['padding'] = 'DO_NOT_PERSIST_PROVIDER_BODY' * 400
            data = (json.dumps(dict(id=sequence, result=response)) + '\n').encode()
            while data:
                data = data[os.write(master, data):]
        while b'CORE6_OFFLINE_FRESH_VALIDATION_PASS' not in pending:
            self.assertTrue(select.select([master], [], [], 10)[0], 'IPC_TIMEOUT')
            chunk = os.read(master, 65536)
            transcript.extend(chunk)
            pending += chunk
        self.assertEqual(process.wait(timeout=10), 0)
        self.assertEqual(tools.call_count, 12)
        self.assertNotIn(b'DO_NOT_PERSIST', transcript)
        self.assertNotIn(b'123.456789', transcript)
