"""Offline tests: fake credentials, mock transport, /tmp files only."""
import contextlib
from dataclasses import asdict
import importlib.util
import io
import json
import os
from pathlib import Path
import ssl
import tempfile
import unittest
from unittest.mock import patch
import urllib.request

import zenith_source_client as client

SECRET = 'FAKE_TEST_CREDENTIAL_7x!'


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir='/tmp', prefix='zenith-synthetic-')
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'api_key'
        self.path.write_text(SECRET, encoding='ascii')
        self.path.chmod(0o600)
        self.calls = []
        self.headers = {'X-Data-Version': 'v1', 'X-Data-As-Of': '2040-01-01T01:00:00Z',
                        'X-Monthly-Quota-Remaining': '4999', 'X-Cache': 'HIT'}
        self.status = 200
        self.body = b'{"unknown_schema":"DO_NOT_EXPOSE"}'
        # Any accidental use of the real network transport fails this test.
        self.network = patch.object(client, '_transport', side_effect=AssertionError('NETWORK_FORBIDDEN'))
        self.network.start()
        self.addCleanup(self.network.stop)

    def fake(self, request, *, timeout):
        self.calls.append((request, timeout))
        return self.status, self.headers, self.body

    def run_usage(self, **kwargs):
        return client.check_usage(execute_usage=True, acknowledge_one_token=True,
                                  key_path=self.path, transport=self.fake, **kwargs)

    def test_offline_does_not_read(self):
        with patch.object(client.os, 'open', side_effect=AssertionError('NO_OPEN')):
            self.assertEqual(client.offline_status(key_path=self.path).status, 'OFFLINE_KEY_METADATA_OK')
        self.assertEqual(self.calls, [])

    def test_import_zero_io(self):
        spec = importlib.util.spec_from_file_location('zenith_source_client', client.__file__)
        module = importlib.util.module_from_spec(spec)
        with patch('builtins.open', side_effect=AssertionError('NO_READ')), \
                patch.object(client.os, 'open', side_effect=AssertionError('NO_OPEN')), \
                patch.object(Path, 'lstat', side_effect=AssertionError('NO_STAT')), \
                patch.object(urllib.request, 'build_opener', side_effect=AssertionError('NO_NETWORK')):
            spec.loader.exec_module(module)

    def test_missing_key(self):
        self.path.unlink()
        self.assertEqual(self.run_usage().attempted_requests, 0)

    def test_key_symlink(self):
        target = self.path.with_name('fake_target')
        self.path.rename(target)
        self.path.symlink_to(target)
        self.assertEqual(self.run_usage().attempted_requests, 0)

    def test_parent_symlink(self):
        alias = self.path.parent / 'alias'
        alias.symlink_to(self.path.parent, target_is_directory=True)
        result = client.offline_status(key_path=alias / self.path.name)
        self.assertEqual(result.status, 'OFFLINE_KEY_METADATA_UNAVAILABLE')

    def test_parent_not_private(self):
        self.path.parent.chmod(0o750)
        self.assertEqual(self.run_usage().attempted_requests, 0)

    def test_owner_rejected(self):
        with patch.object(client.os, 'getuid', return_value=os.getuid() + 1):
            self.assertEqual(self.run_usage().attempted_requests, 0)

    def test_inode_swap_rejected(self):
        original = client.os.fstat
        calls = []
        def swapped(fd):
            result = original(fd)
            calls.append(fd)
            if len(calls) == 2:
                values = list(result)
                values[1] += 1
                return os.stat_result(values)
            return result
        with patch.object(client.os, 'fstat', side_effect=swapped):
            self.assertEqual(self.run_usage().attempted_requests, 0)

    def test_secure_open_flags(self):
        original = client.os.open
        with patch.object(client.os, 'open', wraps=original) as opened:
            self.assertEqual(self.run_usage().outcome, 'AUTHENTICATED_METADATA_ONLY')
        self.assertEqual(opened.call_count, 2)
        parent, key = opened.call_args_list
        self.assertTrue(parent.args[1] & os.O_DIRECTORY)
        for call in (parent, key):
            self.assertTrue(call.args[1] & os.O_NOFOLLOW)
            self.assertTrue(call.args[1] & os.O_CLOEXEC)
        self.assertEqual(key.args[0], 'api_key')
        self.assertIn('dir_fd', key.kwargs)

    def test_single_exact_request(self):
        result = self.run_usage()
        self.assertEqual(result.outcome, 'AUTHENTICATED_METADATA_ONLY')
        self.assertEqual(result.attempted_requests, 1)
        self.assertEqual(result.planned_tokens, 1)
        self.assertEqual(len(self.calls), 1)
        request, timeout = self.calls[0]
        self.assertEqual(request.full_url, client.URL)
        self.assertEqual(request.get_method(), 'GET')
        self.assertEqual(request.header_items(), [('X-api-key', SECRET)])
        self.assertIsNone(request.data)
        self.assertLessEqual(timeout, 8)
        self.assertEqual(result.quota_remaining, 4999)

    def test_exception_sanitized_no_retry(self):
        def broken(request, *, timeout):
            self.calls.append(request)
            raise RuntimeError(SECRET)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            result = client.check_usage(execute_usage=True, acknowledge_one_token=True,
                                       key_path=self.path, transport=broken)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(result.attempted_requests, 1)
        self.assertEqual(result.status, 'USAGE_CHECK_FAILED')
        self.assertTrue(result.observed_utc.endswith('+00:00'))
        self.assertNotIn(SECRET, repr(result) + out.getvalue())

    def test_response_body_never_exposed(self):
        self.body = SECRET.encode('ascii')
        result = self.run_usage()
        self.assertNotIn(SECRET, json.dumps(asdict(result)))

    def test_echoed_secret_header_rejected(self):
        self.headers['X-Data-Version'] = SECRET
        self.assertEqual(self.run_usage().outcome, 'HOLD')

    def test_too_large_response(self):
        self.body = b'x' * (client.MAX_RESPONSE + 1)
        self.assertEqual(self.run_usage().outcome, 'HOLD')

    def test_response_limit_inclusive(self):
        self.body = b'x' * client.MAX_RESPONSE
        self.assertEqual(self.run_usage().outcome, 'AUTHENTICATED_METADATA_ONLY')

    def test_header_duplicates(self):
        self.headers['x-data-version'] = 'v2'
        self.assertEqual(self.run_usage().outcome, 'HOLD')

    def test_impossible_quota(self):
        self.headers['X-Monthly-Quota-Limit'] = '10'
        self.assertEqual(self.run_usage().outcome, 'HOLD')

    def test_optional_quota(self):
        del self.headers['X-Monthly-Quota-Remaining']
        self.assertIsNone(self.run_usage().quota_remaining)

    def test_missing_provider_headers_hold(self):
        self.headers = {}
        self.assertEqual(self.run_usage().outcome, 'HOLD')

    def test_zero_quota_is_integer_not_absence(self):
        self.headers['X-Monthly-Quota-Remaining'] = '0'
        result = self.run_usage()
        self.assertIs(type(result.quota_remaining), int)
        self.assertEqual(result.quota_remaining, 0)
        self.assertEqual(result.coverage, 'UNKNOWN')

    def test_local_timestamp_separate(self):
        result = self.run_usage()
        self.assertTrue(result.observed_utc.endswith('+00:00'))
        self.assertNotEqual(result.observed_utc, result.provider_data_as_of)
        self.assertEqual(result.coverage, 'UNKNOWN')

    def test_proxy_tls_and_redirect_configuration(self):
        with patch.object(urllib.request, 'build_opener') as build:
            client._opener()
        handlers = build.call_args.args
        proxy = next(h for h in handlers if isinstance(h, urllib.request.ProxyHandler))
        https = next(h for h in handlers if isinstance(h, urllib.request.HTTPSHandler))
        self.assertEqual(proxy.proxies, {})
        self.assertTrue(https._context.check_hostname)
        self.assertEqual(https._context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(any(isinstance(h, client.BlockRedirects) for h in handlers))

    def test_transport_bounded_read_and_close(self):
        from unittest.mock import MagicMock
        response = MagicMock()
        response.__enter__.return_value = response
        response.status, response.headers = 200, self.headers
        response.read.return_value = b''
        opener = MagicMock()
        opener.open.return_value = response
        # Stop only the network guard, then replace the opener with a local fake.
        self.network.stop()
        with patch.object(client, '_opener', return_value=opener):
            request = urllib.request.Request(client.URL)
            client._transport(request, timeout=8)
        response.read.assert_called_once_with(client.MAX_RESPONSE + 1)
        opener.open.assert_called_once_with(request, timeout=8)
        response.__exit__.assert_called_once()

    def test_cli_default_offline(self):
        with patch.object(client, 'offline_status', return_value=client.UsageResult('OFFLINE_KEY_METADATA_OK')) as offline, \
                patch.object(client, 'check_usage', side_effect=AssertionError('NO_EXECUTE')), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(client.main([]), 0)
        offline.assert_called_once_with()
        self.assertNotIn(SECRET, out.getvalue())

    def test_cli_double_flags_dispatch(self):
        with patch.object(client, 'check_usage', return_value=client.UsageResult('USAGE_METADATA_OBSERVED')) as usage, \
                contextlib.redirect_stdout(io.StringIO()):
            client.main(['--execute-usage', '--acknowledge-one-token'])
        usage.assert_called_once_with(execute_usage=True, acknowledge_one_token=True)

    def test_cli_single_flags_never_read_key(self):
        for flag in ('--execute-usage', '--acknowledge-one-token'):
            with self.subTest(flag=flag), \
                    patch.object(client, '_read_key', side_effect=AssertionError('NO_READ')), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(client.main([flag]), 1)
                self.assertEqual(json.loads(out.getvalue())['attempted_requests'], 0)

    def test_cli_has_no_url_or_key_options(self):
        for option in ('--url', '--host', '--key-path', '--api-key'):
            with self.subTest(option=option), contextlib.redirect_stderr(io.StringIO()), \
                    patch.object(client, '_read_key', side_effect=AssertionError('NO_READ')):
                with self.assertRaises(SystemExit):
                    client.main([option, 'SYNTHETIC_FAKE'])


def _flag_case(execute, acknowledge):
    def test(self):
        with patch.object(client, '_read_key', side_effect=AssertionError('NO_KEY_READ')):
            result = client.check_usage(execute_usage=execute, acknowledge_one_token=acknowledge,
                                        key_path=self.path, transport=self.fake)
        self.assertEqual(result.status, 'EXPLICIT_DOUBLE_ACK_REQUIRED')
        self.assertEqual(result.attempted_requests, 0)
    return test


for _index, _flags in enumerate(((False, False), (True, False), (False, True), (1, True), (True, 1))):
    setattr(ClientTests, 'test_flags_%02d' % _index, _flag_case(*_flags))


def _key_case(raw=None, mode=None):
    def test(self):
        if raw is not None:
            self.path.write_bytes(raw)
        if mode is not None:
            self.path.chmod(mode)
        result = self.run_usage()
        self.assertEqual(result.attempted_requests, 0)
        self.assertEqual(self.calls, [])
        self.assertNotIn(SECRET, repr(result))
    return test


for _index, _raw in enumerate((b'', b'x\n', b'x y', b'\tx', b'x\r\ny', b'\xff', b'x\x00', b'x' * 4097)):
    setattr(ClientTests, 'test_invalid_key_%02d' % _index, _key_case(raw=_raw))
for _mode in (0o400, 0o640, 0o644, 0o660, 0o700):
    setattr(ClientTests, 'test_invalid_mode_%o' % _mode, _key_case(mode=_mode))


def _header_case(name, value):
    def test(self):
        self.headers[name] = value
        result = self.run_usage()
        self.assertEqual(result.outcome, 'HOLD')
        self.assertEqual(result.attempted_requests, 1)
        self.assertIsNone(result.quota_remaining)
        self.assertIsNone(result.provider_data_version)
    return test


for _index, (_name, _value) in enumerate((
        *[('X-Monthly-Quota-Remaining', v) for v in ('-1', '+1', '1.0', ' 1', '1 ', 'NaN', '１', '1e3', '', '9'*13, 3)],
        ('X-Monthly-Quota-Limit', '-1'), ('X-RateLimit-Remaining', '1.2'),
        ('X-Data-Version', 'bad\nvalue'), ('X-Data-Version', 'x'*65),
        ('X-Data-As-Of', '2040-02-30T00:00:00Z'), ('X-Data-As-Of', '2040-01-01'),
        ('X-Data-As-Of', '2040-01-01T00:00:00'), ('X-Cache', 'unverified free text'))):
    setattr(ClientTests, 'test_bad_header_%02d' % _index, _header_case(_name, _value))


def _status_case(status):
    def test(self):
        self.status = status
        result = self.run_usage()
        self.assertEqual(result.outcome, 'HOLD')
        self.assertEqual(len(self.calls), 1)
    return test


for _status in (301, 302, 307, 308, 401, 403, 429, 500):
    setattr(ClientTests, 'test_http_%s' % _status, _status_case(_status))


def _redirect_case(code):
    def test(self):
        with self.assertRaisesRegex(ValueError, '^REDIRECT_REJECTED$'):
            client.BlockRedirects().redirect_request(None, None, code, SECRET, {}, 'https://example.invalid/' + SECRET)
    return test


for _code in (301, 302, 303, 307, 308):
    setattr(ClientTests, 'test_redirect_%s' % _code, _redirect_case(_code))


if __name__ == '__main__':
    unittest.main()
