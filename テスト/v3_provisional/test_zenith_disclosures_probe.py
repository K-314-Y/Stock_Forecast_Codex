"""Offline adversarial tests. All payloads are artificial; all writes are in /tmp."""
import contextlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import importlib.util
import io
import json
import os
from pathlib import Path
import ssl
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, call, patch
import urllib.request

import zenith_disclosures_probe as p
import zenith_source_client as client
from test_zenith_disclosures_schema import sample

FAKE_KEY = 'SYNTHETIC_FAKE_KEY_ONLY'
FAKE_ROW_KEY = '0123456789abcdef' * 4  # Deterministic /tmp fixture, never a production key.
FAKE_BODY = b'[{"secret key":"SYNTHETIC_BODY_SECRET", "pdfUrl":"https://synthetic.invalid/FAKE.pdf"}]'
NOW = datetime(2026, 10, 24, 5, 30, tzinfo=timezone.utc)


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir='/tmp', prefix='synthetic-probe-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.key = self.root / 'fake_key'
        self.key.write_text(FAKE_KEY)
        self.key.chmod(0o600)
        self.row_key = self.root / 'fake_row_hmac_key'
        self.row_key.write_text(FAKE_ROW_KEY, encoding='ascii')
        self.row_key.chmod(0o600)
        self.calls = []
        self.body = FAKE_BODY
        self.status = 200
        self.headers = {'Content-Type': 'application/json', 'X-Data-Version': 'SYNTHETIC_V1',
                        'X-Data-As-Of': '2026-10-23T01:00:00Z',
                        'X-Monthly-Quota-Remaining': '4989'}
        self.guard = patch.object(p, '_opener', side_effect=AssertionError('NETWORK_FORBIDDEN'))
        self.guard.start()
        self.addCleanup(self.guard.stop)

    def clock(self):
        return NOW

    @property
    def folder(self):
        return self.root / 'zenith_disclosures_probe'

    @property
    def marker(self):
        return self.folder / '2026-10-23.attempt'

    @property
    def receipt(self):
        return self.folder / '2026-10-23_limit5.json'

    def fake(self, request, **kwargs):
        self.calls.append((request, kwargs))
        response = MagicMock(status=self.status, headers=self.headers)
        response.read.return_value = self.body
        result = p._inspect(response, key=kwargs['key'], limit=kwargs['limit'], clock=kwargs['clock'],
                            **{k: kwargs[k] for k in ('forward_day', 'not_before', 'row_key_bytes') if k in kwargs})
        if self.status == 200:
            response.read.assert_called_once_with(p.MAX_RESPONSE + 1)
        else:
            response.read.assert_not_called()
        return result

    def run_probe(self, **overrides):
        options = dict(execute_once=True, acknowledge_ten_tokens=True,
                       day='2026-10-23', limit=5, root=self.root,
                       key_path=self.key, row_key_path=self.row_key,
                       transport=self.fake, clock=self.clock)
        options.update(overrides)
        return p.probe(**options)

    def cli(self, args, **overrides):
        real_probe = p.probe
        def local_probe(**kw):
            kw.update(root=self.root, key_path=self.key, row_key_path=self.row_key,
                      transport=self.fake, clock=self.clock)
            kw.update(overrides)
            return real_probe(**kw)
        output = io.StringIO()
        with patch.object(p, '_now', self.clock), patch.object(p, 'probe', side_effect=local_probe), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            code = p.main(args)
        return code, output.getvalue()

    def assert_private_only(self):
        for path in self.folder.iterdir():
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            value = path.read_text()
            for secret in (FAKE_KEY, FAKE_ROW_KEY, 'SYNTHETIC_BODY_SECRET', 'pdfUrl', 'FAKE.pdf', 'secret key'):
                self.assertNotIn(secret, value)

    def test_import_has_zero_io(self):
        spec = importlib.util.spec_from_file_location('offline_probe_import', p.__file__)
        module = importlib.util.module_from_spec(spec)
        with patch('builtins.open', side_effect=AssertionError('NO_READ')), \
                patch.object(os, 'open', side_effect=AssertionError('NO_OPEN')), \
                patch.object(Path, 'stat', side_effect=AssertionError('NO_STAT')), \
                patch.object(Path, 'lstat', side_effect=AssertionError('NO_STAT')):
            spec.loader.exec_module(module)

    def test_default_cli_offline_no_key_no_files(self):
        with patch.object(p, '_read_key', side_effect=AssertionError('NO_READ')), \
                patch.object(p, '_directory', side_effect=AssertionError('NO_FILES')):
            self.assertEqual(self.cli([]), (0, 'OFFLINE_ONLY\n'))

    def test_help_offline(self):
        with patch.object(p, '_read_key', side_effect=AssertionError('NO_READ')), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            with self.assertRaises(SystemExit) as caught:
                p.main(['--help'])
        self.assertEqual(caught.exception.code, 0)
        self.assertIn('2026-10-23', output.getvalue())

    def test_exact_get_once_saturday_previous_friday(self):
        result = self.run_probe()
        self.assertEqual(result['status'], 'VALIDATED_LIST_CONTAINER')
        self.assertEqual(len(self.calls), 1)
        request, kw = self.calls[0]
        self.assertEqual(request.full_url, p.BASE_URL + '?from=2026-10-23&to=2026-10-23&limit=5')
        self.assertEqual(request.get_method(), 'GET')
        self.assertIsNone(request.data)
        self.assertEqual(request.header_items(), [('X-api-key', FAKE_KEY)])
        self.assertEqual(kw['timeout'], 8)
        self.assertEqual(result['planned_tokens'], 10)

    def test_receipt_private_no_values(self):
        result = self.run_probe()
        self.assertEqual(json.loads(self.receipt.read_text()), result)
        self.assertEqual(self.folder.stat().st_mode & 0o777, 0o700)
        self.assert_private_only()

    def test_repeat_identical_blocked_before_key(self):
        self.run_probe()
        with patch.object(p, '_read_key', side_effect=AssertionError('NO_KEY')):
            self.assertEqual(self.run_probe()['status'], 'HOLD_ALREADY_ATTEMPTED')
        self.assertEqual(len(self.calls), 1)

    def test_repeat_other_limit_blocked(self):
        self.run_probe()
        self.assertEqual(self.run_probe(limit=1)['status'], 'HOLD_ALREADY_ATTEMPTED')
        self.assertEqual(len(self.calls), 1)

    def test_concurrent_attempt_exclusion_before_network(self):
        barrier = threading.Barrier(2)
        original = p._mark
        def simultaneous(fd, day):
            barrier.wait(timeout=3)
            original(fd, day)
        with patch.object(p, '_mark', side_effect=simultaneous), ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(self.run_probe) for _ in range(2)]
            states = [future.result()['status'] for future in futures]
        self.assertEqual(sorted(states), ['HOLD_PRE_REQUEST', 'VALIDATED_LIST_CONTAINER'])
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(self.marker.exists())

    def test_existing_receipt_without_marker_blocks(self):
        self.folder.mkdir(mode=0o700)
        self.receipt.write_text('SYNTHETIC_EXISTING')
        with patch.object(p, '_read_key', side_effect=AssertionError('NO_KEY')):
            self.assertEqual(self.run_probe()['status'], 'HOLD_ALREADY_ATTEMPTED')
        self.assertEqual(self.receipt.read_text(), 'SYNTHETIC_EXISTING')
        self.assertFalse(self.marker.exists())

    def test_spent_marker_on_transport_error_no_retry(self):
        def broken(*args, **kwargs):
            self.calls.append(args)
            raise RuntimeError(FAKE_KEY + ' pdfUrl')
        result = self.run_probe(transport=broken)
        self.assertEqual(result['status'], 'HOLD_TRANSPORT')
        self.assertTrue(self.marker.exists())
        self.assertEqual(self.run_probe()['status'], 'HOLD_ALREADY_ATTEMPTED')
        self.assertEqual(len(self.calls), 1)
        self.assert_private_only()

    def test_marker_before_key_read(self):
        def read(path):
            self.assertTrue(self.marker.exists())
            self.assertEqual(path, self.key)
            return FAKE_KEY
        with patch.object(p, '_read_key', side_effect=read):
            self.run_probe()

    def test_missing_key_keeps_marker(self):
        self.key.unlink()
        self.assertEqual(self.run_probe()['status'], 'HOLD_PRE_REQUEST')
        self.assertTrue(self.marker.exists())
        self.assertEqual(self.calls, [])

    def test_marker_write_failed_no_key(self):
        with patch.object(p, '_write', side_effect=OSError(FAKE_KEY)), \
                patch.object(p, '_read_key') as read:
            self.assertEqual(self.run_probe()['status'], 'HOLD_PRE_REQUEST')
        read.assert_not_called()
        self.assertTrue(self.marker.exists())

    def test_marker_create_failed_no_network(self):
        with patch.object(p, '_exclusive', side_effect=OSError(FAKE_KEY)):
            self.assertEqual(self.run_probe()['status'], 'HOLD_PRE_REQUEST')
        self.assertEqual(self.calls, [])

    def test_missing_marker_no_network(self):
        with patch.object(p, '_mark', return_value=None), \
                patch.object(p, '_read_key', side_effect=AssertionError('NO_READ')):
            self.assertEqual(self.run_probe()['status'], 'HOLD_ATTEMPT')
        self.assertEqual(self.calls, [])

    def test_marker_removed_during_key_read_no_network(self):
        def read(_):
            self.marker.unlink()
            return FAKE_KEY
        with patch.object(p, '_read_key', side_effect=read):
            self.assertEqual(self.run_probe()['status'], 'HOLD_ATTEMPT')
        self.assertEqual(self.calls, [])

    def test_save_failed_keeps_spent(self):
        with patch.object(p, '_save', side_effect=OSError(FAKE_KEY)):
            self.assertEqual(self.run_probe()['status'], 'HOLD_WRITE_FAILED')
        self.assertTrue(self.marker.exists())
        self.assertEqual(self.run_probe()['status'], 'HOLD_ALREADY_ATTEMPTED')
        self.assertEqual(len(self.calls), 1)

    def test_atomic_no_overwrite_race(self):
        original = p._save
        def race(fd, name, receipt):
            self.receipt.write_text('SYNTHETIC_RACER')
            original(fd, name, receipt)
        with patch.object(p, '_save', side_effect=race):
            self.assertEqual(self.run_probe()['status'], 'HOLD_WRITE_FAILED')
        self.assertEqual(self.receipt.read_text(), 'SYNTHETIC_RACER')
        self.assertFalse(list(self.folder.glob('*.tmp')))

    def test_fsync_file_and_directory(self):
        with patch.object(os, 'fsync', wraps=os.fsync) as sync:
            self.run_probe()
        self.assertGreaterEqual(sync.call_count, 6)

    def test_marker_fsync_failed_no_network(self):
        self.folder.mkdir(mode=0o700)
        with patch.object(os, 'fsync', side_effect=OSError('SYNTHETIC')):
            self.assertEqual(self.run_probe()['status'], 'HOLD_PRE_REQUEST')
        self.assertTrue(self.marker.exists())
        self.assertEqual(self.calls, [])

    def test_root_symlink_rejected(self):
        alias = self.root / 'alias'
        alias.symlink_to(self.root, target_is_directory=True)
        self.assertEqual(self.run_probe(root=alias)['status'], 'HOLD_PRE_REQUEST')
        self.assertEqual(self.calls, [])

    def test_probe_parent_symlink_rejected(self):
        self.folder.symlink_to(self.root, target_is_directory=True)
        self.assertEqual(self.run_probe()['status'], 'HOLD_PRE_REQUEST')
        self.assertEqual(self.calls, [])

    def test_marker_symlink_rejected(self):
        self.folder.mkdir(mode=0o700)
        self.marker.symlink_to(self.root / 'missing')
        self.assertEqual(self.run_probe()['status'], 'HOLD_ALREADY_ATTEMPTED')
        self.assertEqual(self.calls, [])

    def test_receipt_symlink_rejected(self):
        self.folder.mkdir(mode=0o700)
        self.receipt.symlink_to(self.key)
        self.assertEqual(self.run_probe()['status'], 'HOLD_ALREADY_ATTEMPTED')
        self.assertEqual(self.key.read_text(), FAKE_KEY)

    def test_root_must_exist(self):
        self.assertEqual(self.run_probe(root=self.root / 'missing')['status'], 'HOLD_PRE_REQUEST')
        self.assertEqual(self.calls, [])

    def test_relative_root_rejected(self):
        self.assertEqual(self.run_probe(root=Path('relative'))['status'], 'HOLD_PRE_REQUEST')

    def test_dotdot_root_rejected(self):
        self.assertEqual(self.run_probe(root=self.root / '..')['status'], 'HOLD_PRE_REQUEST')

    def test_private_parent_owner_required(self):
        self.folder.mkdir(mode=0o700)
        with patch.object(os, 'getuid', return_value=os.getuid() + 1):
            self.assertEqual(self.run_probe()['status'], 'HOLD_PRE_REQUEST')

    def test_no_retroactive_pit_even_older_provider(self):
        result = self.run_probe()
        observed = datetime.fromisoformat(result['observed_utc'])
        self.assertEqual(observed, NOW)
        self.assertEqual(observed.utcoffset().total_seconds(), 0)
        self.assertGreater(observed, datetime(2026, 10, 23, 12, tzinfo=timezone.utc))
        self.assertEqual(result['historical_first_seen'], 'UNVERIFIABLE')
        self.assertFalse(result['pit_at_2100'])
        self.assertNotEqual(result['observed_utc'], result['provider_data_as_of'])

    def test_newer_snapshot_not_first_seen(self):
        self.headers['X-Data-As-Of'] = '2026-10-25T00:00:00Z'
        result = self.run_probe()
        self.assertEqual(result['status'], 'HOLD_HEADERS')
        self.assertEqual(result['observed_utc'], NOW.isoformat(timespec='microseconds'))
        self.assertFalse(result['pit_at_2100'])
        self.assertEqual(result['coverage'], 'UNKNOWN')

    def test_observed_only_after_body_read(self):
        read = []
        response = MagicMock(status=200, headers=self.headers)
        def body(_):
            read.append(True)
            return b'[]'
        response.read.side_effect = body
        def clock():
            self.assertEqual(read, [True])
            return NOW
        result = p._inspect(response, key=FAKE_KEY, limit=5, clock=clock)
        self.assertEqual(result['observed_utc'], NOW.isoformat(timespec='microseconds'))

    def test_zero_quota_typed(self):
        self.headers['X-Monthly-Quota-Remaining'] = '0'
        result = self.run_probe()
        self.assertIs(type(result['quota_remaining']), int)
        self.assertEqual(result['quota_remaining'], 0)

    def test_cache_hit_observed_but_not_coverage(self):
        self.headers['X-Cache'] = 'HIT'
        result = self.run_probe()
        self.assertEqual(result['cache_status'], 'HIT')
        self.assertEqual(result['coverage'], 'UNKNOWN')
        self.assertFalse(result['pit_at_2100'])
        self.assertNotIn('X-Cache', self.receipt.read_text())

    def test_invalid_cache_header_holds(self):
        self.headers['X-Cache'] = 'SYNTHETIC_UNDOCUMENTED'
        result = self.run_probe()
        self.assertEqual(result['status'], 'HOLD_HEADERS')
        self.assertNotIn('SYNTHETIC_UNDOCUMENTED', self.receipt.read_text())

    def test_empty_never_proves_absence(self):
        self.body = b'[]'
        result = self.run_probe()
        self.assertFalse(result['absence_inferred'])
        self.assertEqual(result['coverage'], 'UNKNOWN')

    def test_exact_max_size_allowed(self):
        self.body = b'[]' + b' ' * (p.MAX_RESPONSE - 2)
        self.assertEqual(self.run_probe()['status'], 'VALIDATED_LIST_CONTAINER')

    def test_body_overflow(self):
        self.body = b' ' * (p.MAX_RESPONSE + 1)
        self.assertEqual(self.run_probe()['status'], 'HOLD_SIZE')

    def test_unbounded_row_count_hold(self):
        self.body = b'[{},{},{},{},{},{}]'
        self.assertEqual(self.run_probe()['status'], 'HOLD_BOUNDS')

    def test_only_shape_no_field_schema(self):
        self.body = b'[{"completely_unknown":null}]'
        result = self.run_probe()
        self.assertEqual(result['status'], 'VALIDATED_LIST_CONTAINER')
        self.assertEqual(result['documented_field_schema'], 'UNKNOWN')
        self.assertNotIn('completely_unknown', self.receipt.read_text())

    def test_sample_limit_is_not_a_completeness_attestation(self):
        for body, expected in ((b'[]', 'EMPTY_UNVERIFIED'),
                               (b'[{}]', 'BELOW_LIMIT_UNVERIFIED'),
                               (b'[{},{},{},{},{}]', 'AT_LIMIT_POSSIBLE_TRUNCATION')):
            with self.subTest(sample=expected):
                self.body = body
                result = self.run_probe()
                self.assertEqual(result['sample_saturation'], expected)
                self.assertEqual(result['coverage'], 'UNKNOWN')
                self.assertFalse(result['absence_inferred'])
                self.assertFalse(result['pit_at_2100'])
                self.assertIn('"sample_saturation":', self.receipt.read_text())
                self.marker.unlink()
                self.receipt.unlink()

    def test_ambiguous_duplicate_json_keys_rejected_before_field_gate(self):
        for raw in (b'[{"docId":"SYNTHETIC_A","docId":"SYNTHETIC_B"}]',
                    b'[{"nested":{"id":1,"id":2}}]',
                    b'{"SYNTHETIC_KEY":1,"SYNTHETIC_KEY":2}',
                    b'[{"docId":"SYNTHETIC_A","doc\\u0049d":"SYNTHETIC_B"}]'):
            with self.subTest(case=raw[:22]):
                self.body = raw
                result = self.run_probe()
                self.assertEqual(result['status'], 'HOLD_JSON')
                self.assertEqual(result['coverage'], 'UNKNOWN')
                self.assertNotIn('sample_saturation', result)
                self.assertNotIn('documented_field_schema', result)
                private = self.receipt.read_text()
                for secret in ('SYNTHETIC_A', 'SYNTHETIC_B', 'nested', 'SYNTHETIC_KEY'):
                    self.assertNotIn(secret, private)
                self.marker.unlink()
                self.receipt.unlink()

    def test_header_secret_not_saved(self):
        self.headers['X-Data-Version'] = FAKE_KEY
        self.assertEqual(self.run_probe()['status'], 'HOLD_HEADERS')
        self.assert_private_only()

    def test_duplicate_headers_fail_closed(self):
        self.headers['x-data-version'] = 'SYNTHETIC_V2'
        self.assertEqual(self.run_probe()['status'], 'HOLD_HEADERS')

    def test_missing_quota_fail_closed(self):
        del self.headers['X-Monthly-Quota-Remaining']
        self.assertEqual(self.run_probe()['status'], 'HOLD_QUOTA')

    def test_content_type_parameters_allowed(self):
        self.headers['Content-Type'] = 'application/json; charset=utf-8'
        self.assertEqual(self.run_probe()['status'], 'VALIDATED_LIST_CONTAINER')

    def test_duplicate_content_type_rejected(self):
        self.headers['content-type'] = 'application/json'
        self.assertEqual(self.run_probe()['status'], 'HOLD_MEDIA_TYPE')

    def test_provider_timestamp_rfc3339_fraction(self):
        self.headers['X-Data-As-Of'] = '2026-10-23T01:00:00.123456+00:00'
        self.assertEqual(self.run_probe()['status'], 'VALIDATED_LIST_CONTAINER')

    def test_key_symlink_rejected_before_network(self):
        target = self.root / 'fake_key_target'
        self.key.rename(target)
        self.key.symlink_to(target)
        self.assertEqual(self.run_probe()['status'], 'HOLD_PRE_REQUEST')
        self.assertTrue(self.marker.exists())
        self.assertEqual(self.calls, [])

    def test_key_nonprivate_rejected_before_network(self):
        self.key.chmod(0o644)
        self.assertEqual(self.run_probe()['status'], 'HOLD_PRE_REQUEST')
        self.assertEqual(self.calls, [])

    def test_no_silent_success_after_receipt_write_failure(self):
        with patch.object(p, '_save', side_effect=OSError(FAKE_KEY)):
            self.assertEqual(self.cli(['--execute-once', '--acknowledge-ten-tokens']),
                             (1, 'PROBE_FAILED\n'))
        self.assertTrue(self.marker.exists())

    def test_unknown_provider_format_only_typed_status(self):
        self.headers['X-Data-As-Of'] = 'SYNTHETIC_UNKNOWN_FORMAT'
        self.assertEqual(self.run_probe()['status'], 'HOLD_HEADERS')
        self.assertNotIn('SYNTHETIC_UNKNOWN_FORMAT', self.receipt.read_text())

    def test_cli_success_fixed_output_no_data(self):
        self.assertEqual(self.cli(['--execute-once', '--acknowledge-ten-tokens']),
                         (0, 'RECEIPT_WRITTEN\n'))
        self.assert_private_only()

    def test_cli_unknown_schema_not_false_validation(self):
        self.body = b'{"data":[]}'
        self.assertEqual(self.cli(['--execute-once', '--acknowledge-ten-tokens']),
                         (0, 'RECEIPT_WRITTEN\n'))
        self.assertEqual(json.loads(self.receipt.read_text())['status'], 'SCHEMA_UNKNOWN')

    def test_cli_exception_no_secret(self):
        def broken(*args, **kwargs):
            raise RuntimeError(FAKE_KEY)
        self.assertEqual(self.cli(['--execute-once', '--acknowledge-ten-tokens'], transport=broken),
                         (1, 'PROBE_FAILED\n'))

    def test_no_environment_url_or_proxy_override(self):
        with patch.dict(os.environ, {'ZENITH_URL': 'https://synthetic.invalid/',
                                    'HTTPS_PROXY': 'https://synthetic.invalid/'}):
            self.run_probe()
        self.assertTrue(self.calls[0][0].full_url.startswith(p.BASE_URL + '?'))

    def test_live_callback_returns_no_raw_body(self):
        response = MagicMock(status=200, headers=self.headers)
        response.__enter__.return_value = response
        response.read.return_value = self.body
        opener = MagicMock()
        opener.open.return_value = response
        request = urllib.request.Request(p.BASE_URL)
        with patch.object(p, '_opener', return_value=opener):
            result = p._transport(request, timeout=8, key=FAKE_KEY, limit=5, clock=self.clock)
        opener.open.assert_called_once_with(request, timeout=8)
        response.__exit__.assert_called_once()
        self.assertNotIn('SYNTHETIC_BODY_SECRET', json.dumps(result))
        self.assertNotIn('pdfUrl', json.dumps(result))

    def test_tls_proxy_redirect_primitives(self):
        with patch.object(urllib.request, 'build_opener') as build:
            client._opener()
        handlers = build.call_args.args
        proxy = next(h for h in handlers if isinstance(h, urllib.request.ProxyHandler))
        https = next(h for h in handlers if isinstance(h, urllib.request.HTTPSHandler))
        self.assertEqual(proxy.proxies, {})
        self.assertTrue(https._context.check_hostname)
        self.assertEqual(https._context.verify_mode, ssl.CERT_REQUIRED)
        redirect = next(h for h in handlers if isinstance(h, client.BlockRedirects))
        with self.assertRaises(ValueError):
            redirect.redirect_request(None, None, 302, FAKE_KEY, {}, 'https://synthetic.invalid/')

    def test_naive_clock_no_key(self):
        self.assertEqual(self.run_probe(clock=lambda: NOW.replace(tzinfo=None))['status'], 'HOLD_VALIDATION')
        self.assertEqual(self.calls, [])

    def test_jst_date_boundary(self):
        clock = lambda: datetime(2026, 10, 23, 15, tzinfo=timezone.utc)
        self.assertEqual(self.run_probe(day='2026-10-24', clock=clock)['status'], 'VALIDATED_LIST_CONTAINER')


def flag_case(a, b):
    def test(self):
        with patch.object(p, '_read_key', side_effect=AssertionError('NO_READ')):
            self.assertEqual(self.run_probe(execute_once=a, acknowledge_ten_tokens=b)['status'],
                             'HOLD_ACKNOWLEDGEMENT')
        self.assertFalse(self.folder.exists())
        self.assertEqual(self.calls, [])
    return test


for i, flags in enumerate(((False, False), (True, False), (False, True), (1, True),
                           (True, 1), ('true', True), (None, True))):
    setattr(ProbeTests, 'test_ack_%02d' % i, flag_case(*flags))


def bounds_case(day, limit):
    def test(self):
        with patch.object(p, '_read_key', side_effect=AssertionError('NO_READ')):
            self.assertEqual(self.run_probe(day=day, limit=limit)['status'], 'HOLD_VALIDATION')
        self.assertFalse(self.folder.exists())
        self.assertEqual(self.calls, [])
    return test


for i, pair in enumerate((('2026-10-25', 5), ('2026-10-16', 5), ('2026-02-30', 5),
                          ('2026-1-23', 5), ('20261023', 5), ('2026-10-23Z', 5),
                          ('２０２６-１０-２３', 5), ('2026-10-23/24', 5), ('', 5),
                          (None, 5), ('2026-10-23&symbol=FAKE', 5),
                          *[('2026-10-23', n) for n in (0, -1, 6, 500, None, True, 1.5, '5')])):
    setattr(ProbeTests, 'test_bounds_%02d' % i, bounds_case(*pair))


def limit_case(limit):
    def test(self):
        result = self.run_probe(day='2026-10-17', limit=limit)
        self.assertEqual(result['status'], 'VALIDATED_LIST_CONTAINER')
        self.assertTrue(self.calls[0][0].full_url.endswith('&limit=' + str(limit)))
    return test


for n in range(1, 6):
    setattr(ProbeTests, 'test_valid_limit_%d' % n, limit_case(n))


def body_case(body, status):
    def test(self):
        self.body = body
        self.assertEqual(self.run_probe()['status'], status)
        self.assertEqual(len(self.calls), 1)
        self.assert_private_only()
    return test


for i, (body, status) in enumerate((
        *[(b, 'SCHEMA_UNKNOWN') for b in (b'{}', b'{"data":[]}', b'{"items":[]}',
          b'{"results":[]}', b'null', b'1', b'"SYNTHETIC_FAKE"', b'[1]', b'[{} , null]', b'[[]]')],
        *[(b, 'HOLD_JSON') for b in (b'', b'not JSON', b'\xff', b'NaN', b'[NaN]', b'[] trailing')])):
    setattr(ProbeTests, 'test_container_%02d' % i, body_case(body, status))


def http_case(code):
    def test(self):
        self.status = code
        self.assertEqual(self.run_probe()['status'], 'HOLD_HTTP')
        self.assertTrue(self.marker.exists())
        self.assertEqual(self.run_probe()['status'], 'HOLD_ALREADY_ATTEMPTED')
        self.assertEqual(len(self.calls), 1)
    return test


for code in (201, 204, 301, 302, 303, 307, 308, 401, 403, 429, 500, '200', True):
    setattr(ProbeTests, 'test_http_' + str(code), http_case(code))


def header_case(name, value, expected):
    def test(self):
        self.headers[name] = value
        self.assertEqual(self.run_probe()['status'], expected)
        self.assert_private_only()
    return test


for i, (name, value, status) in enumerate((
        *[('X-Monthly-Quota-Remaining', v, 'HOLD_HEADERS') for v in
          ('-1', '+1', '1.0', 'NaN', '', ' 1', '1 ', '１', '1e3', '9'*13, 3)],
        *[('Content-Type', v, 'HOLD_MEDIA_TYPE') for v in
          ('text/html', 'text/plain', 'application/problem+json', '', 'application/jsonx')],
        ('X-Data-As-Of', '2026-10-23', 'HOLD_HEADERS'),
        ('X-Data-As-Of', '2026-10-23T01:00:00', 'HOLD_HEADERS'),
        ('X-Data-As-Of', '2026-02-30T00:00:00Z', 'HOLD_HEADERS'),
        ('X-Data-Version', 'SYNTHETIC\nFAKE', 'HOLD_HEADERS'))):
    setattr(ProbeTests, 'test_header_%02d' % i, header_case(name, value, status))


def parent_mode_case(mode):
    def test(self):
        self.folder.mkdir(mode=mode)
        self.folder.chmod(mode)
        self.assertEqual(self.run_probe()['status'], 'HOLD_PRE_REQUEST')
        self.assertEqual(self.calls, [])
    return test


for mode in (0o755, 0o750, 0o770, 0o777):
    setattr(ProbeTests, 'test_parent_mode_%o' % mode, parent_mode_case(mode))


def cli_reject_case(args):
    def test(self):
        with patch.object(p, '_read_key', side_effect=AssertionError('NO_READ')):
            self.assertEqual(self.cli(args), (1, 'PROBE_FAILED\n'))
        self.assertEqual(self.calls, [])
        self.assertFalse(self.folder.exists())
    return test


for i, args in enumerate((['--execute-once'], ['--acknowledge-ten-tokens'],
                         ['--url', FAKE_KEY], ['--host', FAKE_KEY], ['--key-path', FAKE_KEY],
                         ['--date', FAKE_KEY], ['--limit', FAKE_KEY], ['--execute'],
                         ['--execute-once', '--acknowledge-ten-tokens', '--date', '2026-10-25'],
                         ['--execute-once', '--acknowledge-ten-tokens', '--limit', '6'])):
    setattr(ProbeTests, 'test_cli_reject_%02d' % i, cli_reject_case(args))


class DocumentedSchemaProbeTests(unittest.TestCase):
    """Only in-memory responses; no key reads or receipt files."""

    def setUp(self):
        self.guards = []
        for name in ('_read_key', '_opener', '_directory', '_save'):
            guard = patch.object(p, name, side_effect=AssertionError('NO_EXTERNAL_IO'))
            self.guards.append(guard.start())
            self.addCleanup(guard.stop)
        self.addCleanup(self.assert_no_io)

    def assert_no_io(self):
        for guard in self.guards:
            guard.assert_not_called()

    def inspect(self, rows, limit=5):
        response = MagicMock(status=200, headers={
            'Content-Type': 'application/json', 'X-Data-Version': 'SYNTHETIC_V1',
            'X-Data-As-Of': '2026-10-23T01:00:00Z', 'X-Monthly-Quota-Remaining': '4989'})
        response.read.return_value = json.dumps(rows, ensure_ascii=False).encode('utf-8')
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            result = p._inspect(response, key=FAKE_KEY, limit=limit, clock=lambda: NOW)
        self.assertEqual(output.getvalue(), '')
        response.read.assert_called_once_with(p.MAX_RESPONSE + 1)
        for name, value in dict(coverage='UNKNOWN', historical_first_seen='UNVERIFIABLE',
                                pit_at_2100=False, absence_inferred=False,
                                external_ai='NOT_FOR_EXTERNAL_AI',
                                live_forecast='LIVE_FORECAST_NO_GO').items():
            self.assertEqual(result[name], value)
        return result

    def test_valid_rows_only_add_fixed_enum_to_legacy_metadata(self):
        legacy_shape = self.inspect([{}])
        valid = self.inspect([sample()])
        self.assertEqual(valid['documented_field_schema'], 'VALIDATED_DOCUMENTED_FIELDS')
        self.assertEqual(legacy_shape['documented_field_schema'], 'UNKNOWN')
        del valid['documented_field_schema'], legacy_shape['documented_field_schema']
        self.assertEqual(valid, legacy_shape)

    def test_invalid_schema_retains_container_status_and_no_go(self):
        for rows in ([{}], [], [dict(sample(), officialUrl='SYNTHETIC_NON_NULL')],
                     [dict(sample(), docId='')], [sample(), sample()]):
            result = self.inspect(rows)
            self.assertEqual(result['status'], 'VALIDATED_LIST_CONTAINER')
            self.assertEqual(result['documented_field_schema'], 'UNKNOWN')
            self.assertNotIn('FULLY_VERIFIED', json.dumps(result))

    def test_gate_only_after_array_of_dicts_and_request_limit(self):
        with patch.object(p, 'documented_field_schema') as gate:
            for rows, expected in (({}, 'SCHEMA_UNKNOWN'), ([sample(), None], 'SCHEMA_UNKNOWN'),
                                   ([sample()] * 6, 'HOLD_BOUNDS')):
                result = self.inspect(rows)
                self.assertEqual(result['status'], expected)
                self.assertNotIn('documented_field_schema', result)
            gate.assert_not_called()

    def test_request_limit_not_relaxed_by_schema_maximum(self):
        result = self.inspect([sample(), dict(sample(), docId='SECOND_SYNTHETIC')], limit=1)
        self.assertEqual(result['status'], 'HOLD_BOUNDS')
        self.assertNotIn('documented_field_schema', result)

    def test_no_raw_row_keys_title_id_pdf_or_payload_in_metadata(self):
        row = sample()
        result = self.inspect([row])
        encoded = json.dumps(result, ensure_ascii=False)
        for name, value in row.items():
            self.assertNotIn(name, encoded)
            if value is not None:
                self.assertNotIn(value, encoded)
        self.assertNotIn(FAKE_KEY, encoded)

    def test_cli_only_fixed_output_for_both_schema_outcomes(self):
        for rows in ([sample()], [{}]):
            result = self.inspect(rows)
            output = io.StringIO()
            with patch.object(p, 'probe', return_value=result), \
                    contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                code = p.main(['--execute-once', '--acknowledge-ten-tokens'])
            self.assertEqual((code, output.getvalue()), (0, 'RECEIPT_WRITTEN\n'))

    def test_inspected_metadata_passes_audit_without_row_material(self):
        for rows in ([sample()], [{}], []):
            receipt = self.inspect(rows)
            receipt.update(target_day='2026-10-23', limit=5, planned_tokens=10,
                           request_url=p.BASE_URL + '?from=2026-10-23&to=2026-10-23&limit=5')
            payload = json.dumps(receipt).encode()
            self.assertTrue(p._audit_metadata(payload, '2026-10-23', 5, lambda: NOW))


class ForwardTests(unittest.TestCase):
    setUp = ProbeTests.setUp
    folder = ProbeTests.folder
    fake = ProbeTests.fake
    cli = ProbeTests.cli
    assert_private_only = ProbeTests.assert_private_only
    before = datetime(2026, 10, 26, 11, 59, 59, 999000, tzinfo=timezone.utc)
    cutoff = datetime(2026, 10, 26, 12, tzinfo=timezone.utc)

    def clock(self):
        return self.before

    @property
    def marker(self):
        return self.folder / '2026-10-26.attempt'

    @property
    def receipt(self):
        return self.folder / '2026-10-26_limit5.json'

    def forward(self, **overrides):
        options = dict(execute_once=True, acknowledge_ten_tokens=True, forward_today=True,
                       root=self.root, key_path=self.key, row_key_path=self.row_key,
                       transport=self.fake, clock=self.clock)
        options.update(overrides)
        return p.probe(**options)

    def sequence(self, *values):
        return iter(values).__next__

    def denied(self, clock, status):
        with patch.object(p, '_read_key') as key, patch.object(p, '_directory') as directory:
            self.assertEqual(self.forward(clock=clock)['status'], status)
        key.assert_not_called()
        directory.assert_not_called()
        self.assertEqual(self.calls, [])

    def assert_no_go(self, result):
        for name, value in dict(coverage='UNKNOWN', historical_first_seen='UNVERIFIABLE',
                                pit_at_2100=False, live_forecast='LIVE_FORECAST_NO_GO',
                                external_ai='NOT_FOR_EXTERNAL_AI', absence_inferred=False).items():
            self.assertEqual(result[name], value)

    def test_end_205959999_utc_equivalent(self):
        result = self.forward()
        self.assertEqual(result['status'], 'VALIDATED_LIST_CONTAINER')
        self.assertTrue(result['received_before_lock'])
        self.assertEqual(result['observed_utc'], self.before.isoformat(timespec='microseconds'))
        self.assert_no_go(result)
        self.assertEqual(json.loads(self.receipt.read_text()), result)

    def test_end_205959999_jst_clock(self):
        result = self.forward(clock=lambda: self.before.astimezone(p.JST))
        self.assertEqual(result['status'], 'VALIDATED_LIST_CONTAINER')
        self.assertTrue(result['received_before_lock'])

    def test_preflight_exact_2100000_utc(self):
        self.denied(lambda: self.cutoff, 'HOLD_CUTOFF')

    def test_preflight_exact_2100000_jst(self):
        self.denied(lambda: self.cutoff.astimezone(p.JST), 'HOLD_CUTOFF')

    def test_preflight_after_cutoff(self):
        self.denied(lambda: self.cutoff + timedelta(microseconds=1), 'HOLD_CUTOFF')

    def test_arrival_at_cutoff(self):
        result = self.forward(clock=self.sequence(self.before, self.before, self.cutoff))
        self.assertEqual(result['status'], 'HOLD_CUTOFF')
        self.assertFalse(result['received_before_lock'])
        self.assertEqual(result['observed_utc'], self.cutoff.isoformat(timespec='microseconds'))
        self.assertNotIn('opaque_count', result)
        self.assertEqual(len(self.calls), 1)
        self.assert_no_go(result)

    def test_arrival_after_cutoff(self):
        late = self.cutoff + timedelta(microseconds=1)
        result = self.forward(clock=self.sequence(self.before, self.before, late))
        self.assertEqual(result['status'], 'HOLD_CUTOFF')
        self.assert_private_only()

    def test_after_marker_before_dispatch_cutoff(self):
        def read(_):
            self.assertTrue(self.marker.exists())
            return client._read_key(_)
        with patch.object(p, '_read_key', side_effect=read) as key:
            result = self.forward(clock=self.sequence(self.before, self.cutoff))
        self.assertEqual(key.call_args_list, [call(self.row_key), call(self.key)])
        self.assertEqual(result['status'], 'HOLD_CUTOFF')
        self.assertEqual(self.calls, [])
        self.assertTrue(self.marker.exists())
        self.assertEqual(json.loads(self.receipt.read_text()), result)

    def test_saturday_rejected(self):
        self.denied(lambda: NOW, 'HOLD_VALIDATION')

    def test_sunday_rejected(self):
        self.denied(lambda: NOW + timedelta(days=1), 'HOLD_VALIDATION')

    def test_early_morning_is_sampling_only(self):
        early = datetime(2026, 10, 25, 15, tzinfo=timezone.utc)
        result = self.forward(clock=lambda: early)
        self.assertEqual(result['target_day'], '2026-10-26')
        self.assertTrue(result['received_before_lock'])
        self.assert_no_go(result)

    def test_dispatch_day_rollover(self):
        next_day = datetime(2026, 10, 26, 15, tzinfo=timezone.utc)
        result = self.forward(clock=self.sequence(self.before, next_day))
        self.assertEqual(result['status'], 'HOLD_CUTOFF')
        self.assertEqual(self.calls, [])
        self.assertTrue(self.marker.exists())

    def test_receipt_day_rollover(self):
        next_day = datetime(2026, 10, 26, 15, tzinfo=timezone.utc)
        result = self.forward(clock=self.sequence(self.before, self.before, next_day))
        self.assertEqual(result['status'], 'HOLD_CUTOFF')
        self.assertFalse(result['received_before_lock'])

    def test_naive_preflight(self):
        self.denied(lambda: self.before.replace(tzinfo=None), 'HOLD_VALIDATION')

    def test_naive_dispatch(self):
        result = self.forward(clock=self.sequence(self.before, self.before.replace(tzinfo=None)))
        self.assertEqual(result['status'], 'HOLD_CLOCK')
        self.assertEqual(self.calls, [])
        self.assertTrue(self.receipt.exists())

    def test_naive_receipt(self):
        result = self.forward(clock=self.sequence(self.before, self.before,
                                                   self.before.replace(tzinfo=None)))
        self.assertEqual(result['status'], 'HOLD_CLOCK')
        self.assertFalse(result['received_before_lock'])

    def test_backward_dispatch(self):
        result = self.forward(clock=self.sequence(self.before, self.before - timedelta(microseconds=1)))
        self.assertEqual(result['status'], 'HOLD_CLOCK')
        self.assertEqual(self.calls, [])
        self.assertTrue(self.marker.exists())

    def test_backward_receipt_relative_to_dispatch(self):
        start = self.before - timedelta(seconds=2)
        result = self.forward(clock=self.sequence(start, self.before, self.before - timedelta(seconds=1)))
        self.assertEqual(result['status'], 'HOLD_CLOCK')
        self.assertFalse(result['received_before_lock'])

    def test_same_day_historical_never_before_lock(self):
        result = self.forward(forward_today=False, day='2026-10-26')
        self.assertEqual(result['status'], 'VALIDATED_LIST_CONTAINER')
        self.assertFalse(result.get('received_before_lock', False))
        self.assert_no_go(result)

    def test_forward_mixed_date_api(self):
        with patch.object(p, '_read_key') as key:
            self.assertEqual(self.forward(day='2026-10-26')['status'], 'HOLD_VALIDATION')
        key.assert_not_called()
        self.assertFalse(self.folder.exists())

    def test_forward_mixed_date_cli(self):
        with patch.object(p, '_read_key') as key:
            self.assertEqual(self.cli(['--forward-today', '--date', '2026-10-26']),
                             (1, 'PROBE_FAILED\n'))
        key.assert_not_called()
        self.assertFalse(self.folder.exists())

    def test_forward_offline_cli_no_key_no_marker(self):
        with patch.object(p, '_read_key') as key, patch.object(p, '_directory') as directory:
            self.assertEqual(self.cli(['--forward-today']), (0, 'OFFLINE_ONLY\n'))
        key.assert_not_called()
        directory.assert_not_called()
        self.assertEqual(self.calls, [])

    def test_partial_confirmations_denied(self):
        for flag in ('--execute-once', '--acknowledge-ten-tokens'):
            with self.subTest(flag=flag), patch.object(p, '_read_key') as key:
                self.assertEqual(self.cli(['--forward-today', flag]), (1, 'PROBE_FAILED\n'))
                key.assert_not_called()
        self.assertFalse(self.folder.exists())

    def test_once_day_across_limit_and_historical(self):
        self.forward()
        with patch.object(p, '_read_key') as key:
            for options in ({}, {'limit': 1}, {'forward_today': False, 'day': '2026-10-26'}):
                self.assertEqual(self.forward(**options)['status'], 'HOLD_ALREADY_ATTEMPTED')
        key.assert_not_called()
        self.assertEqual(len(self.calls), 1)

    def test_cutoff_marker_blocks_retry_after_clock_reset(self):
        self.forward(clock=self.sequence(self.before, self.cutoff))
        with patch.object(p, '_read_key') as key:
            self.assertEqual(self.forward()['status'], 'HOLD_ALREADY_ATTEMPTED')
        key.assert_not_called()
        self.assertEqual(self.calls, [])

    def test_forward_quota_unchanged_no_secrets_fixed_cli(self):
        self.assertEqual(self.cli(['--forward-today', '--execute-once', '--acknowledge-ten-tokens']),
                         (0, 'RECEIPT_WRITTEN\n'))
        result = json.loads(self.receipt.read_text())
        self.assertEqual(result['planned_tokens'], 10)
        self.assertEqual(result['quota_remaining'], 4989)
        self.assert_no_go(result)
        self.assert_private_only()
        self.assertEqual(len(self.calls), 1)

    def test_live_open_guard_after_opener_preparation(self):
        opener = MagicMock()
        with patch.object(p, '_opener', return_value=opener):
            result = self.forward(transport=p._transport,
                                  clock=self.sequence(self.before, self.before, self.cutoff))
        opener.open.assert_not_called()
        self.assertEqual(result['status'], 'HOLD_CUTOFF')
        self.assertTrue(self.marker.exists())

    def test_other_limit_receipt_without_marker_blocks(self):
        self.folder.mkdir(mode=0o700)
        self.receipt.write_text('SYNTHETIC_EXISTING')
        with patch.object(p, '_read_key') as key:
            self.assertEqual(self.forward(limit=1)['status'], 'HOLD_ALREADY_ATTEMPTED')
        key.assert_not_called()
        self.assertEqual(self.calls, [])

    def test_forward_concurrent_one_open(self):
        barrier = threading.Barrier(2)
        original = p._mark
        def mark(fd, day):
            barrier.wait(timeout=3)
            original(fd, day)
        with patch.object(p, '_mark', side_effect=mark), ThreadPoolExecutor(2) as pool:
            results = [pool.submit(self.forward) for _ in range(2)]
            states = [f.result()['status'] for f in results]
        self.assertEqual(sorted(states), ['HOLD_PRE_REQUEST', 'VALIDATED_LIST_CONTAINER'])
        self.assertEqual(len(self.calls), 1)

    def test_forward_transport_failure_nonretry(self):
        broken = MagicMock(side_effect=RuntimeError(FAKE_KEY))
        self.assertEqual(self.forward(transport=broken)['status'], 'HOLD_TRANSPORT')
        self.assertEqual(self.forward()['status'], 'HOLD_ALREADY_ATTEMPTED')
        broken.assert_called_once()
        self.assert_private_only()

    def test_live_receipt_uses_actual_dispatch_floor_after_read(self):
        opener = MagicMock()
        response = opener.open.return_value.__enter__.return_value
        response.status, response.headers = 200, self.headers
        response.read.return_value = self.body
        values = self.sequence(self.before - timedelta(seconds=2),
                               self.before - timedelta(seconds=1), self.before)
        def clock():
            try:
                return values()
            except StopIteration:
                response.read.assert_called_once_with(p.MAX_RESPONSE + 1)
                return self.before - timedelta(microseconds=1)
        with patch.object(p, '_opener', return_value=opener):
            result = self.forward(transport=p._transport, clock=clock)
        opener.open.assert_called_once()
        self.assertEqual(result['status'], 'HOLD_CLOCK')


class AuditLocalTests(unittest.TestCase):
    """Only synthetic receipts in /tmp; audit calls are guarded against every write."""
    ok = 'AUDIT_LOCAL_METADATA_ONLY_NO_PIT'
    hold = 'AUDIT_HOLD'

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir='/tmp', prefix='synthetic-audit-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.folder = self.root / 'zenith_disclosures_probe'
        self.folder.mkdir(mode=0o700)
        self.marker = self.folder / '2026-10-23.attempt'
        self.receipt = self.folder / '2026-10-23_limit5.json'
        self.marker.write_bytes(b'SPENT_ATTEMPT\nNOT_FOR_EXTERNAL_AI\nLIVE_FORECAST_NO_GO\n')
        self.marker.chmod(0o600)
        self.data = p._result('VALIDATED_LIST_CONTAINER', target_day='2026-10-23', limit=5,
                              planned_tokens=10, opaque_count=1,
                              request_url=p.BASE_URL + '?from=2026-10-23&to=2026-10-23&limit=5',
                              observed_utc='2026-10-24T05:30:00.000000+00:00',
                              provider_data_version='SYNTHETIC_V1',
                              provider_data_as_of='2026-10-23T01:00:00Z', quota_remaining=4989)
        self.save()

    def save(self):
        self.receipt.write_text(json.dumps(self.data))
        self.receipt.chmod(0o600)

    def audit(self, expected=hold, *, args=None, **options):
        real_audit, real_open = p.audit_local, os.open
        opened = []
        def safe_open(path, flags, *a, **kw):
            self.assertEqual(flags & os.O_ACCMODE, os.O_RDONLY)
            self.assertFalse(flags & (os.O_CREAT | os.O_TRUNC | os.O_APPEND))
            self.assertTrue(flags & os.O_NOFOLLOW)
            self.assertIn(str(path), ('/', 'tmp', self.root.name, 'zenith_disclosures_probe',
                                     self.marker.name, self.receipt.name, 'alias', 'missing'))
            if str(path) != '/':
                self.assertIn('dir_fd', kw)
            opened.append(str(path))
            return real_open(path, flags, *a, **kw)
        def local_audit(**kw):
            kw.update(root=self.root, clock=lambda: datetime(2027, 1, 1, tzinfo=timezone.utc))
            kw.update(options)
            return real_audit(**kw)
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.ExitStack() as stack:
            guards = [stack.enter_context(patch.object(p, name, side_effect=AssertionError(FAKE_KEY)))
                      for name in ('_metadata', '_read_key', '_opener', '_transport', 'probe', '_mark',
                                   '_save', '_write', '_exclusive')]
            guards += [stack.enter_context(patch.object(os, name, side_effect=AssertionError(FAKE_KEY)))
                       for name in ('mkdir', 'chmod', 'fchmod', 'unlink', 'link', 'rename',
                                    'replace', 'write', 'fsync')]
            guards.append(stack.enter_context(patch('builtins.open', side_effect=AssertionError(FAKE_KEY))))
            stack.enter_context(patch.object(os, 'open', side_effect=safe_open))
            stack.enter_context(contextlib.redirect_stdout(stdout))
            stack.enter_context(contextlib.redirect_stderr(stderr))
            if args is None:
                result = local_audit()
                self.assertEqual(result, expected)
                self.assertEqual(stdout.getvalue(), '')
            else:
                stack.enter_context(patch.object(p, 'audit_local', side_effect=local_audit))
                code = p.main(args)
                self.assertEqual(code, 0 if expected == self.ok else 1)
                self.assertEqual(stdout.getvalue(), expected + '\n')
            self.assertEqual(stderr.getvalue(), '')
            for guard in guards:
                guard.assert_not_called()
        return opened

    def test_valid_expired_history_cli_read_only(self):
        before = [(path.stat().st_mode, path.stat().st_mtime_ns, path.read_bytes())
                  for path in (self.marker, self.receipt)]
        self.audit(self.ok, args=['--audit-local', '--date', '2026-10-23', '--limit', '5'])
        after = [(path.stat().st_mode, path.stat().st_mtime_ns, path.read_bytes())
                 for path in (self.marker, self.receipt)]
        self.assertEqual(before, after)

    def test_unknown_schema_still_metadata_only(self):
        self.data['status'] = 'SCHEMA_UNKNOWN'
        del self.data['opaque_count']
        self.save()
        self.audit(self.ok)

    def test_optional_cache_status_is_not_proof_of_freshness(self):
        self.audit(self.ok)  # Old private receipts do not have this field.
        for cache in ('HIT', 'MISS', 'UNKNOWN'):
            with self.subTest(cache=cache):
                self.data['cache_status'] = cache
                self.save()
                self.audit(self.ok)
        for cache in ('STALE', 'HIT, MISS', 1, None):
            with self.subTest(cache=str(cache)):
                self.data['cache_status'] = cache
                self.save()
                self.audit()

    def test_snapshot_after_receipt_time_is_hold(self):
        self.data['provider_data_as_of'] = '2026-10-24T05:31:00Z'
        self.save()
        self.audit()

    def test_optional_documented_schema_enum_read_only(self):
        for value in ('UNKNOWN', 'VALIDATED_DOCUMENTED_FIELDS'):
            self.data['documented_field_schema'] = value
            self.save()
            before = self.receipt.read_bytes(), self.receipt.stat().st_mtime_ns
            self.audit(self.ok, args=['--audit-local'])
            self.assertEqual(before, (self.receipt.read_bytes(), self.receipt.stat().st_mtime_ns))

    def test_documented_schema_invalid_enums_fail_closed(self):
        for value in ('FULLY_VERIFIED', 'VALIDATED', 'unknown', '', None, True, 1, [], {},
                      {'status': 'UNKNOWN'}, 'VALIDATED_DOCUMENTED_FIELDS\n'):
            with self.subTest(kind=type(value).__name__):
                self.data['documented_field_schema'] = value
                self.save()
                self.audit(args=['--audit-local'])

    def test_documented_schema_requires_checked_container(self):
        self.data['status'] = 'SCHEMA_UNKNOWN'
        del self.data['opaque_count']
        for value in ('UNKNOWN', 'VALIDATED_DOCUMENTED_FIELDS'):
            self.data['documented_field_schema'] = value
            self.save()
            self.audit()

    def test_empty_sample_cannot_claim_documented_fields_validated(self):
        self.data.update(opaque_count=0, documented_field_schema='VALIDATED_DOCUMENTED_FIELDS')
        self.save()
        self.audit()
        self.data['documented_field_schema'] = 'UNKNOWN'
        self.save()
        self.audit(self.ok)

    def test_legacy_receipt_not_backfilled_or_reinterpreted(self):
        for cache in (None, 'HIT'):
            if cache is not None:
                self.data['cache_status'] = cache
            self.save()
            before = self.receipt.read_bytes()
            self.assertNotIn('documented_field_schema', self.data)
            self.audit(self.ok, args=['--audit-local'])
            self.assertEqual(before, self.receipt.read_bytes())

    def test_sample_saturation_receipt_self_consistency(self):
        # Synthetic private receipt only, no actual sample rows or identifiers.
        for count, expected in ((0, 'EMPTY_UNVERIFIED'),
                                (1, 'BELOW_LIMIT_UNVERIFIED'),
                                (5, 'AT_LIMIT_POSSIBLE_TRUNCATION')):
            with self.subTest(count=count):
                self.data['opaque_count'] = count
                self.data['sample_saturation'] = expected
                self.save()
                self.audit(self.ok)
                for altered in ('EMPTY_UNVERIFIED', 'BELOW_LIMIT_UNVERIFIED',
                                'AT_LIMIT_POSSIBLE_TRUNCATION', 'FULLY_COMPLETE', None, True):
                    if altered == expected:
                        continue
                    self.data['sample_saturation'] = altered
                    self.save()
                    self.audit()
                self.data['sample_saturation'] = expected

    def test_sample_saturation_only_on_list_container(self):
        self.data['status'] = 'SCHEMA_UNKNOWN'
        del self.data['opaque_count']
        self.data['sample_saturation'] = 'BELOW_LIMIT_UNVERIFIED'
        self.save()
        self.audit()
        del self.data['sample_saturation']
        self.save()
        self.audit(self.ok)

    def test_all_limits_use_exact_expected_filename(self):
        for limit in range(1, 6):
            destination = self.folder / ('2026-10-23_limit' + str(limit) + '.json')
            self.receipt.rename(destination)
            self.receipt = destination
            self.data.update(limit=limit, request_url=p.BASE_URL
                             + '?from=2026-10-23&to=2026-10-23&limit=' + str(limit))
            self.save()
            self.audit(self.ok, args=['--audit-local', '--limit', str(limit)])

    def test_missing_marker_does_not_read_receipt(self):
        self.marker.unlink()
        self.assertNotIn(self.receipt.name, self.audit())

    def test_corrupt_marker_exact_bytes(self):
        for value in (b'', p.MARKER[:-1], p.MARKER + b'\n', p.MARKER.replace(b'\n', b'\r\n'),
                      b'SYNTHETIC_BODY_SECRET', b'x' * (8192 + 1)):
            with self.subTest(value=value[:10]):
                self.marker.write_bytes(value)
                self.assertNotIn(self.receipt.name, self.audit())

    def test_missing_receipt(self):
        self.receipt.unlink()
        self.audit()

    def test_absent_directory_not_created(self):
        self.marker.unlink()
        self.receipt.unlink()
        self.folder.rmdir()
        self.audit(args=['--audit-local'])
        self.assertFalse(self.folder.exists())

    def test_absent_root_not_created(self):
        self.audit(root=self.root / 'missing')
        self.assertFalse((self.root / 'missing').exists())

    def test_file_symlinks(self):
        for path in (self.marker, self.receipt):
            with self.subTest(path=path.name):
                payload = path.read_bytes()
                path.unlink()
                path.symlink_to(self.root / 'missing')
                self.audit()
                path.unlink()
                path.write_bytes(payload)
                path.chmod(0o600)

    def test_file_hardlinks(self):
        for path in (self.marker, self.receipt):
            with self.subTest(path=path.name):
                alias = self.root / 'alias'
                os.link(path, alias)
                self.audit()
                alias.unlink()

    def test_directory_symlink(self):
        real = self.root / 'real'
        self.folder.rename(real)
        self.folder.symlink_to(real, target_is_directory=True)
        self.audit()

    def test_ancestor_symlink(self):
        alias = self.root / 'alias'
        alias.symlink_to(self.root, target_is_directory=True)
        self.audit(root=alias)

    def test_insecure_modes(self):
        for path, modes, restore in ((self.folder, (0o755, 0o750, 0o1700), 0o700),
                                     (self.marker, (0o644, 0o400, 0o1600), 0o600),
                                     (self.receipt, (0o644, 0o400, 0o1600), 0o600)):
            for mode in modes:
                with self.subTest(path=path.name, mode=mode):
                    path.chmod(mode)
                    self.audit()
            path.chmod(restore)

    def test_wrong_owner_root_directory_and_files(self):
        original = os.fstat
        for path in (self.root, self.folder, self.marker, self.receipt):
            inode = path.stat().st_ino
            def wrong_owner(fd):
                info = original(fd)
                if info.st_ino == inode:
                    values = list(info)
                    values[4] = os.getuid() + 1
                    return os.stat_result(values)
                return info
            with self.subTest(path=path.name), patch.object(os, 'fstat', side_effect=wrong_owner):
                self.audit()

    def test_nonregular_files_rejected_without_read(self):
        for path in (self.marker, self.receipt):
            payload = path.read_bytes()
            path.unlink()
            os.mkfifo(path, 0o600)
            self.audit()
            path.unlink()
            path.mkdir(mode=0o700)
            self.audit()
            path.rmdir()
            path.write_bytes(payload)
            path.chmod(0o600)

    def test_json_invalid_bounded_and_no_leakage(self):
        valid = json.dumps(self.data).encode()
        for value in (b'', valid[:-1], b'not JSON SYNTHETIC_BODY_SECRET', b'\xff', b'[]', b'null',
                      b'NaN', b'{"x":Infinity}', valid + b'x',
                      b'{"status":"secret","status":"SCHEMA_UNKNOWN"}',
                      b'[' * 2000 + b']' * 2000, valid + b' ' * 8192):
            with self.subTest(length=len(value)):
                self.receipt.write_bytes(value)
                self.audit(args=['--audit-local'])

    def test_exact_8k_receipt_allowed(self):
        value = json.dumps(self.data).encode()
        self.receipt.write_bytes(value + b' ' * (8192 - len(value)))
        self.audit(self.ok)

    def test_duplicate_key_cannot_override_violation(self):
        valid = json.dumps(self.data).encode()
        self.receipt.write_bytes(b'{"coverage":"COMPLETE",' + valid[1:])
        self.audit()

    def test_every_required_field_missing(self):
        original = self.data.copy()
        for name in original:
            with self.subTest(name=name):
                self.data = {k: v for k, v in original.items() if k != name}
                self.save()
                self.audit()

    def test_metadata_violations(self):
        original = self.data.copy()
        for name, value in (
                ('coverage', 'COMPLETE'), ('external_ai', 'ALLOWED'), ('live_forecast', 'GO'),
                ('historical_first_seen', '2026-10-23T00:00:00Z'), ('absence_inferred', True),
                ('absence_inferred', 0), ('pit_at_2100', True), ('pit_at_2100', 0),
                ('target_day', '2026-10-22'), ('limit', True), ('limit', 4),
                ('planned_tokens', 10.0), ('planned_tokens', 1),
                ('request_url', self.data['request_url'] + '&symbol=FAKE'),
                ('status', 'UNKNOWN'), ('status', 'HOLD_HTTP'), ('status', {}),
                ('opaque_count', True), ('opaque_count', -1), ('opaque_count', 6),
                ('quota_remaining', True), ('quota_remaining', -1), ('quota_remaining', 10**12),
                ('provider_data_version', 'SYNTHETIC\nSECRET'), ('provider_data_as_of', 'wrong'),
                ('received_before_lock', 1), ('received_before_lock', 'true'),
                ('body', 'SYNTHETIC_BODY_SECRET'), ('firstSeen', '2026-10-23T00:00:00Z')):
            with self.subTest(name=name, value=value):
                self.data = dict(original, **{name: value})
                self.save()
                self.audit(args=['--audit-local'])

    def test_observed_utc_wrong_time_and_date(self):
        for observed in ('2026-10-22T14:59:59Z', '2027-01-01T00:00:01Z',
                         '2026-10-24T05:30:00', '2026-10-24', '2026-02-30T00:00:00Z',
                         '2026-10-24T14:30:00+09:00', '2026-10-24T05:30:00-00:00', None):
            with self.subTest(observed=observed):
                self.data['observed_utc'] = observed
                self.save()
                self.audit()

    def test_received_before_lock_exclusive_weekday_target(self):
        self.data['received_before_lock'] = True
        # Keep provider snapshot earlier than all synthetic receipt times.
        self.data['provider_data_as_of'] = '2026-10-22T00:00:00Z'
        for observed, expected in (('2026-10-22T15:00:00Z', self.ok),
                                   ('2026-10-23T11:59:59.999999Z', self.ok),
                                   ('2026-10-23T12:00:00Z', self.hold),
                                   ('2026-10-23T12:00:00.000001Z', self.hold),
                                   ('2026-10-24T05:30:00Z', self.hold)):
            with self.subTest(observed=observed):
                self.data['observed_utc'] = observed
                self.save()
                self.audit(expected)

    def test_weekend_cannot_claim_before_lock(self):
        for day in ('2026-10-24', '2026-10-25'):
            self.marker.rename(self.folder / (day + '.attempt'))
            self.receipt.rename(self.folder / (day + '_limit5.json'))
            self.marker = self.folder / (day + '.attempt')
            self.receipt = self.folder / (day + '_limit5.json')
            self.data.update(target_day=day, observed_utc=day + 'T00:00:00Z',
                             received_before_lock=True,
                             request_url=p.BASE_URL + '?from=' + day + '&to=' + day + '&limit=5')
            self.save()
            self.audit(day=day)
            self.data['received_before_lock'] = False
            self.save()
            self.audit(self.ok, day=day)

    def test_provider_snapshot_not_used_for_receipt_window(self):
        for snapshot, expected in (('2020-01-01T00:00:00Z', self.ok),
                                   ('2028-01-01T00:00:00Z', self.hold)):
            # Future snapshot is contradictory and now fails the metadata audit.
            self.data.update(provider_data_as_of=snapshot, received_before_lock=False)
            self.save()
            self.audit(expected)
            self.data['received_before_lock'] = True
            self.save()
            self.audit()

    def test_bounds_no_file_reads(self):
        for options in ({'day': '2026-02-30'}, {'day': '../secret'}, {'day': '2026-1-23'},
                        {'day': None}, *({'limit': x} for x in (0, 6, True, 1.0, '5'))):
            with self.subTest(options=options):
                self.assertEqual(self.audit(**options), [])

    def test_cli_exclusions_and_silent_errors_before_io(self):
        for flags in (['--execute-once'], ['--acknowledge-ten-tokens'],
                      ['--execute-once', '--acknowledge-ten-tokens'], ['--forward-today'],
                      ['--help'], ['--url', FAKE_KEY], ['--limit', FAKE_KEY],
                      ['--date', FAKE_KEY], ['--limit', '6']):
            for args in (['--audit-local'] + flags, flags + ['--audit-local']):
                with self.subTest(args=args):
                    self.assertEqual(self.audit(args=args), [])

    def test_exception_details_never_printed(self):
        with patch.object(p, '_audit_read', side_effect=RuntimeError(FAKE_KEY + ' /private/path')):
            self.audit(args=['--audit-local'])

    def test_change_during_read_rejected(self):
        original = os.read
        def short_read(fd, size):
            data = original(fd, size)
            return data[:-1] if data else data
        with patch.object(os, 'read', side_effect=short_read):
            self.audit()


class ForwardRowTests(unittest.TestCase):
    """Synthetic forward receipts only; never open the real key or receipt root."""
    setUp = ProbeTests.setUp
    folder = ProbeTests.folder
    fake = ProbeTests.fake
    cli = ProbeTests.cli
    clock = ForwardTests.clock
    marker = ForwardTests.marker
    receipt = ForwardTests.receipt
    forward = ForwardTests.forward
    sequence = ForwardTests.sequence
    assert_no_go = ForwardTests.assert_no_go
    before, cutoff = ForwardTests.before, ForwardTests.cutoff

    def rows(self, count=2, **changes):
        return [dict(sample(), docId='SYNTHETIC_DOC_' + str(i), **changes)
                for i in range(count)]

    def run_rows(self, rows, **options):
        self.body = json.dumps(rows).encode('ascii')
        return self.forward(**options)

    def clear_synthetic_attempt(self):
        for path in self.folder.iterdir():
            path.unlink()

    def test_api_key_rotation_preserves_row_hmac_and_key_id(self):
        results = []
        for api_key in (FAKE_KEY, 'SYNTHETIC_OTHER_API_KEY'):
            self.key.write_text(api_key)
            results.append(self.run_rows(self.rows()))
            self.assertEqual(self.calls[-1][0].get_header('X-api-key'), api_key)
            self.clear_synthetic_attempt()
        self.assertEqual(results[0], results[1])

    def test_row_key_id_uses_decoded_bytes_and_own_domain(self):
        results = []
        for row_key in (FAKE_ROW_KEY, 'fedcba9876543210' * 4):
            self.row_key.write_text(row_key)
            result = self.run_rows(self.rows())
            self.assertEqual(result['row_hmac_key_id'], hmac.new(
                bytes.fromhex(row_key), b'zenith-row-key-id-v1', 'sha256').hexdigest()[:16])
            self.assertNotEqual(result['row_hmac_key_id'], hmac.new(
                row_key.encode(), b'zenith-row-key-id-v1', 'sha256').hexdigest()[:16])
            self.assertEqual(self.calls[-1][0].get_header('X-api-key'), FAKE_KEY)
            results.append(result)
            self.clear_synthetic_attempt()
        self.assertNotEqual(results[0]['row_hmac_key_id'], results[1]['row_hmac_key_id'])
        for field in ('doc_hmac_sha256', 'symbol_hmac_sha256'):
            self.assertNotEqual(results[0]['forward_row_observations'][0][field],
                                results[1]['forward_row_observations'][0][field])

    def test_row_key_preflight_rejects_unsafe_metadata_without_any_open(self):
        real_uid = os.getuid()
        for case in ('missing', 'file_mode', 'parent_mode', 'symlink', 'parent_symlink', 'owner'):
            with self.subTest(case=case):
                if case == 'missing':
                    self.row_key.unlink()
                elif case == 'file_mode':
                    self.row_key.chmod(0o644)
                elif case == 'parent_mode':
                    self.root.chmod(0o755)
                elif case == 'symlink':
                    self.row_key.unlink()
                    self.row_key.symlink_to(self.key)
                row_path = self.row_key
                if case == 'parent_symlink':
                    alias = self.root / 'alias'
                    alias.symlink_to(self.root, target_is_directory=True)
                    row_path = alias / self.row_key.name
                with patch.object(os, 'getuid', return_value=real_uid + (case == 'owner')), \
                        patch.object(os, 'open') as opened, patch.object(p, '_read_key') as read, \
                        patch.object(p, '_mark') as mark, patch.object(p, '_transport') as transport:
                    result = self.forward(row_key_path=row_path)
                self.assertEqual(result['status'], 'HOLD_PRE_REQUEST')
                for guard in (opened, read, mark, transport):
                    guard.assert_not_called()
                self.assertFalse(self.folder.exists())
                self.assertEqual(self.calls, [])
                self.root.chmod(0o700)
                if self.row_key.is_symlink():
                    self.row_key.unlink()
                self.row_key.write_text(FAKE_ROW_KEY)
                self.row_key.chmod(0o600)

    def test_row_key_content_invalid_keeps_marker_and_never_reads_auth(self):
        for value in (b'', b'a' * 63, b'a' * 65, b'A' * 64, b'g' * 64,
                      b'a' * 64 + b'\n', b'aa ' * 32, 'ａ'.encode() * 64, b'\xff' * 64):
            with self.subTest(length=len(value)):
                self.row_key.write_bytes(value)
                with patch.object(p, '_read_key', wraps=client._read_key) as read:
                    result = self.forward()
                self.assertEqual(result['status'], 'HOLD_PRE_REQUEST')
                read.assert_called_once_with(self.row_key)
                self.assertEqual(self.marker.read_bytes(), p.MARKER)
                self.assertFalse(self.receipt.exists())
                self.assertEqual(self.calls, [])
                self.clear_synthetic_attempt()

    def test_metadata_then_marker_then_row_read_then_auth_then_transport(self):
        events = []
        metadata, mark = p._metadata, p._mark
        def inspect_metadata(path):
            self.assertFalse(self.marker.exists())
            self.assertEqual(path, self.row_key)
            events.append('metadata')
            return metadata(path)
        def create_marker(fd, day):
            events.append('marker')
            return mark(fd, day)
        def read(path):
            self.assertEqual(self.marker.read_bytes(), p.MARKER)
            events.append('row' if path == self.row_key else 'auth')
            return client._read_key(path)
        def transport(*args, **kwargs):
            events.append('transport')
            return self.fake(*args, **kwargs)
        with patch.object(p, '_metadata', side_effect=inspect_metadata), \
                patch.object(p, '_mark', side_effect=create_marker), \
                patch.object(p, '_read_key', side_effect=read):
            result = self.run_rows(self.rows(), transport=transport)
        self.assertEqual(result['status'], 'VALIDATED_LIST_CONTAINER')
        self.assertEqual(events, ['metadata', 'marker', 'row', 'auth', 'transport'])

    def test_row_key_inode_replacement_during_open_keeps_marker_no_network(self):
        real_open = os.open
        def swapped_open(path, flags, *args, **kwargs):
            if path == self.row_key.name:
                self.row_key.rename(self.root / 'old_synthetic_row_key')
                self.row_key.write_text(FAKE_ROW_KEY)
                self.row_key.chmod(0o600)
            return real_open(path, flags, *args, **kwargs)
        with patch.object(os, 'open', side_effect=swapped_open), \
                patch.object(p, '_read_key', wraps=client._read_key) as read:
            result = self.forward()
        self.assertEqual(result['status'], 'HOLD_PRE_REQUEST')
        read.assert_called_once_with(self.row_key)
        self.assertTrue(self.marker.exists())
        self.assertEqual(self.calls, [])

    def test_historical_and_offline_never_access_row_key(self):
        self.row_key.unlink()
        with patch.object(p, '_metadata') as metadata, \
                patch.object(p, '_read_key', wraps=client._read_key) as read:
            result = self.run_rows(self.rows(), forward_today=False, day='2026-10-26')
        metadata.assert_not_called()
        read.assert_called_once_with(self.key)
        self.assertNotIn('row_hmac_key_id', result)
        self.assertNotIn('forward_row_observations', result)
        self.assertEqual(result['status'], 'VALIDATED_LIST_CONTAINER')
        with patch.object(p, '_metadata') as metadata, patch.object(p, '_read_key') as read:
            self.assertEqual(self.cli([]), (0, 'OFFLINE_ONLY\n'))
            self.assertEqual(self.cli(['--forward-today']), (0, 'OFFLINE_ONLY\n'))
        metadata.assert_not_called()
        read.assert_not_called()

    def test_no_cli_row_key_path_or_value_option(self):
        self.assertEqual(p.ROW_KEY_PATH, p.KEY_PATH.with_name('row_hmac_key'))
        for option in ('--row-key-path', '--row-key', '--row-hmac-key'):
            with patch.object(p, '_metadata') as metadata, patch.object(p, '_read_key') as read:
                self.assertEqual(self.cli([option, FAKE_ROW_KEY]), (1, 'PROBE_FAILED\n'))
            metadata.assert_not_called()
            read.assert_not_called()
        self.assertFalse(self.folder.exists())

    def test_echoed_row_key_in_header_never_saved(self):
        self.headers['X-Data-Version'] = FAKE_ROW_KEY
        result = self.run_rows(self.rows())
        self.assertEqual(result['status'], 'HOLD_HEADERS')
        self.assertNotIn(FAKE_ROW_KEY, json.dumps(result))
        self.assertNotIn(FAKE_ROW_KEY.encode(), self.receipt.read_bytes())

    def test_forward_one_to_five_private_rows_and_no_extra_io(self):
        for count in range(1, 6):
            with self.subTest(count=count), patch.object(p, '_read_key', wraps=client._read_key) as read:
                result = self.run_rows(self.rows(count), limit=count)
            self.assertEqual(read.call_args_list, [call(self.row_key), call(self.key)])
            self.assertEqual(len(self.calls), count)
            self.assertEqual(result['status'], 'VALIDATED_LIST_CONTAINER')
            self.assertEqual(len(result['forward_row_observations']), count)
            self.assertEqual(result['opaque_count'], count)
            self.assert_no_go(result)
            receipt = self.folder / ('2026-10-26_limit' + str(count) + '.json')
            self.assertEqual(json.loads(receipt.read_bytes()), result)
            self.assertLessEqual(receipt.stat().st_size, p.MAX_RECEIPT)
            self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)
            self.assertEqual(self.folder.stat().st_mode & 0o777, 0o700)
            self.clear_synthetic_attempt()

    def test_hmac_utf8_domain_separation_not_plain_hash_and_row_key_rotation(self):
        identity = '架空銘柄'
        row = dict(sample(), docId=identity, symbol=identity)
        observations = []
        for key in (FAKE_ROW_KEY, 'fedcba9876543210' * 4):
            self.row_key.write_text(key, encoding='ascii')
            result = self.run_rows([row])
            observation = result['forward_row_observations'][0]
            self.assertEqual(set(observation), {'doc_hmac_sha256', 'symbol_hmac_sha256',
                                               'provider_announced_at'})
            for field, domain in (('doc_hmac_sha256', 'zenith-doc-v1:'),
                                  ('symbol_hmac_sha256', 'zenith-symbol-v1:')):
                message = (domain + identity).encode('utf-8')
                self.assertEqual(observation[field], hmac.new(bytes.fromhex(key), message,
                                                             hashlib.sha256).hexdigest())
                self.assertNotEqual(observation[field], hashlib.sha256(identity.encode()).hexdigest())
                self.assertNotEqual(observation[field], hashlib.sha256(message).hexdigest())
            self.assertNotEqual(observation['doc_hmac_sha256'], observation['symbol_hmac_sha256'])
            observations.append(observation)
            self.clear_synthetic_attempt()
        self.assertNotEqual(observations[0]['doc_hmac_sha256'], observations[1]['doc_hmac_sha256'])

    def test_reordering_sample_is_byte_stable(self):
        rows = self.rows(5)
        first = self.run_rows(rows)
        payload = self.receipt.read_bytes()
        self.clear_synthetic_attempt()
        second = self.run_rows(list(reversed(rows)))
        self.assertEqual(first, second)
        self.assertEqual(payload, self.receipt.read_bytes())
        hashes = [(r['doc_hmac_sha256'], r['symbol_hmac_sha256'])
                  for r in second['forward_row_observations']]
        self.assertEqual(hashes, sorted(hashes))

    def test_cache_hit_and_miss_never_promote_pit(self):
        for cache in ('HIT', 'MISS'):
            self.headers['X-Cache'] = cache
            result = self.run_rows(self.rows())
            self.assertEqual(result['cache_status'], cache)
            self.assertIn('forward_row_observations', result)
            self.assert_no_go(result)
            self.clear_synthetic_attempt()

    def test_historical_same_sample_has_no_observations(self):
        for day in ('2026-10-23', '2026-10-26'):
            result = self.run_rows(self.rows(), forward_today=False, day=day)
            self.assertEqual(result['documented_field_schema'], 'VALIDATED_DOCUMENTED_FIELDS')
            self.assertNotIn('forward_row_observations', result)
            self.assertNotIn(b'forward_row_observations',
                             (self.folder / (day + '_limit5.json')).read_bytes())
            self.assert_no_go(result)

    def test_schema_duplicate_extra_missing_and_zero_never_write_observations(self):
        missing = sample()
        del missing['title']
        for rows in ([sample(), sample()], [sample(), dict(sample(), symbol='999Z')],
                     [dict(sample(), extra=FAKE_KEY)], [missing], [{}], [],
                     [dict(sample(), announcedAt='x' * 257)], self.rows(6)):
            with self.subTest(count=len(rows)):
                result = self.run_rows(rows)
                self.assertNotIn('forward_row_observations', result)
                self.assertNotEqual(result.get('documented_field_schema'), 'VALIDATED_DOCUMENTED_FIELDS')
                self.assertNotIn(b'forward_row_observations', self.receipt.read_bytes())
                self.assert_no_go(result)
                self.clear_synthetic_attempt()

    def test_malformed_json_and_unknown_container_never_write_observations(self):
        duplicate = json.dumps([sample()]).replace('"docId":', '"docId":"SYNTHETIC_DUP", "docId":')
        for body in (b'\xff', b'NaN', b'[{', b'[] trailing', b'{"data":[]}', duplicate.encode()):
            self.body = body
            result = self.forward()
            self.assertNotIn('forward_row_observations', result)
            self.assertNotIn(b'forward_row_observations', self.receipt.read_bytes())
            self.clear_synthetic_attempt()

    def test_non200_never_reads_body_or_writes_observations(self):
        for status in (201, 401, 429, 500):
            self.status = status
            result = self.run_rows(self.rows())
            self.assertEqual(result['status'], 'HOLD_HTTP')
            self.assertNotIn(b'forward_row_observations', self.receipt.read_bytes())
            self.clear_synthetic_attempt()

    def test_cutoff_and_day_mismatches_never_write_observations(self):
        for received in (self.cutoff, self.cutoff + timedelta(microseconds=1),
                         self.before + timedelta(days=1), self.before - timedelta(days=1)):
            result = self.run_rows(self.rows(), clock=self.sequence(self.before, self.before, received))
            self.assertTrue(result['status'].startswith('HOLD_'))
            self.assertNotIn('forward_row_observations', result)
            self.assertNotIn(b'forward_row_observations', self.receipt.read_bytes())
            self.clear_synthetic_attempt()
        with patch.object(p, '_read_key') as read:
            result = self.run_rows(self.rows(), clock=lambda: self.cutoff)
            self.assertEqual(result['status'], 'HOLD_CUTOFF')
            self.assertNotIn('forward_row_observations', result)
            read.assert_not_called()
        self.assertFalse(self.receipt.exists())

    def test_announced_at_is_opaque_and_not_local_first_seen(self):
        for announced in ('', 'not a timestamp', '2099-01-01T00:00:00Z', '架' * 256):
            result = self.run_rows(self.rows(1, announcedAt=announced))
            self.assertEqual(result['forward_row_observations'][0]['provider_announced_at'], announced)
            self.assertEqual(result['observed_utc'], self.before.isoformat(timespec='microseconds'))
            self.assert_no_go(result)
            self.assertEqual(p.audit_local(day='2026-10-26', root=self.root, clock=self.clock),
                             'AUDIT_LOCAL_METADATA_ONLY_NO_PIT')
            self.clear_synthetic_attempt()

    def test_no_raw_rows_secret_bytes_or_cli_output(self):
        row = dict(sample(), title=FAKE_KEY, disclosureItems=FAKE_KEY,
                   docId='SYNTHETIC_RAW_DOC', symbol='架空銘柄')
        self.body = json.dumps([row]).encode()
        with patch.object(p, '_read_key', wraps=client._read_key) as read, \
                patch.object(p, '_write', wraps=p._write) as write:
            self.assertEqual(self.cli(['--forward-today', '--execute-once', '--acknowledge-ten-tokens']),
                             (0, 'RECEIPT_WRITTEN\n'))
        self.assertEqual(read.call_args_list, [call(self.row_key), call(self.key)])
        self.assertEqual(len(self.calls), 1)
        for write_call in write.call_args_list:
            saved = write_call.args[1].decode('ascii')
            for field in ('docId', 'symbol', 'title', 'disclosureItems', 'pdfUrl', 'officialUrl'):
                self.assertNotIn('"' + field + '"', saved)
                self.assertNotIn(json.dumps(row[field]), saved)
            self.assertNotIn(FAKE_KEY, saved)
            self.assertNotIn(FAKE_ROW_KEY, saved)
        result = json.loads(self.receipt.read_bytes())
        self.assert_no_go(result)

    def test_echoed_key_or_unencodable_identity_holds_without_leak(self):
        for row in (dict(sample(), announcedAt='echo:' + FAKE_KEY),
                    dict(sample(), announcedAt='echo:' + FAKE_ROW_KEY),
                    dict(sample(), docId='\ud800'), dict(sample(), symbol='abc\ud800')):
            self.body = json.dumps([row]).encode()
            self.assertEqual(self.cli(['--forward-today', '--execute-once', '--acknowledge-ten-tokens']),
                             (1, 'PROBE_FAILED\n'))
            saved = self.receipt.read_bytes()
            self.assertNotIn(FAKE_KEY.encode(), saved)
            self.assertNotIn(FAKE_ROW_KEY.encode(), saved)
            self.assertNotIn(b'forward_row_observations', saved)
            self.assertEqual(json.loads(saved)['status'], 'HOLD_ROW_METADATA')
            self.clear_synthetic_attempt()

    def test_encoded_receipt_over_8k_never_written_or_returned(self):
        # 256 Unicode characters may occupy 3072 JSON bytes per provider string.
        with patch.object(p, '_write', wraps=p._write) as write:
            result = self.run_rows(self.rows(5, announcedAt='\U0001f680' * 256))
        self.assertEqual(result['status'], 'HOLD_WRITE_FAILED')
        self.assertNotIn('forward_row_observations', result)
        self.assertFalse(self.receipt.exists())
        self.assertEqual(list(self.folder.iterdir()), [self.marker])
        write.assert_called_once()
        self.assertEqual(write.call_args.args[1], p.MARKER)
        with patch.object(p, '_read_key') as read:
            self.assertEqual(self.forward()['status'], 'HOLD_ALREADY_ATTEMPTED')
        read.assert_not_called()
        self.assertEqual(len(self.calls), 1)

    def test_generated_forward_audit_read_only_and_mutation_hold(self):
        self.run_rows(self.rows())
        before = self.receipt.read_bytes(), self.receipt.stat().st_mtime_ns
        with patch.object(p, '_metadata') as metadata, \
                patch.object(p, '_read_key') as read, patch.object(p, '_transport') as transport, \
                patch.object(p, '_save') as save:
            self.assertEqual(p.audit_local(day='2026-10-26', root=self.root, clock=self.clock),
                             'AUDIT_LOCAL_METADATA_ONLY_NO_PIT')
        read.assert_not_called()
        metadata.assert_not_called()
        transport.assert_not_called()
        save.assert_not_called()
        self.assertEqual(before, (self.receipt.read_bytes(), self.receipt.stat().st_mtime_ns))
        receipt = json.loads(before[0])
        receipt['forward_row_observations'][0]['raw'] = FAKE_KEY
        self.receipt.write_text(json.dumps(receipt))
        self.assertEqual(p.audit_local(day='2026-10-26', root=self.root, clock=self.clock), 'AUDIT_HOLD')

    def test_live_transport_mock_opens_once_returns_no_raw_bytes(self):
        rows = self.rows()
        opener = MagicMock()
        response = opener.open.return_value.__enter__.return_value
        response.status, response.headers = 200, self.headers
        response.read.return_value = json.dumps(rows).encode()
        with patch.object(p, '_opener', return_value=opener) as factory, \
                patch.object(p, '_read_key', wraps=client._read_key) as read:
            result = self.forward(transport=p._transport)
        factory.assert_called_once()
        opener.open.assert_called_once()
        response.read.assert_called_once_with(p.MAX_RESPONSE + 1)
        opener.open.return_value.__exit__.assert_called_once()
        self.assertEqual(read.call_args_list, [call(self.row_key), call(self.key)])
        self.assertEqual(len(result['forward_row_observations']), 2)
        encoded = json.dumps(result)
        for row in rows:
            self.assertNotIn(row['docId'], encoded)
        self.assertNotIn(FAKE_KEY, encoded)
        def no_bytes(value):
            self.assertNotIsInstance(value, (bytes, bytearray))
            if isinstance(value, dict):
                for item in value.values():
                    no_bytes(item)
            elif isinstance(value, list):
                for item in value:
                    no_bytes(item)
        no_bytes(result)

    def test_hmac_not_computed_for_historical_or_schema_failure(self):
        with patch.object(p.hmac, 'new') as sign:
            self.run_rows(self.rows(), forward_today=False, day='2026-10-26')
            self.clear_synthetic_attempt()
            self.run_rows([{}])
            self.clear_synthetic_attempt()
            self.run_rows(self.rows(), clock=self.sequence(self.before, self.before, self.cutoff))
        sign.assert_not_called()


class ForwardRowAuditTests(unittest.TestCase):
    ok, hold = AuditLocalTests.ok, AuditLocalTests.hold
    save, audit = AuditLocalTests.save, AuditLocalTests.audit

    def setUp(self):
        AuditLocalTests.setUp(self)
        self.data.update(received_before_lock=True, observed_utc='2026-10-23T11:59:59.999999Z',
                         documented_field_schema='VALIDATED_DOCUMENTED_FIELDS',
                         row_hmac_key_id='c' * 16,
                         forward_row_observations=[dict(doc_hmac_sha256='a' * 64,
                                                        symbol_hmac_sha256='b' * 64,
                                                        provider_announced_at='opaque')])
        self.save()

    def test_valid_forward_no_pit_read_only_cli(self):
        before = self.receipt.read_bytes(), self.receipt.stat().st_mtime_ns
        self.audit(self.ok, args=['--audit-local'])
        self.assertEqual(before, (self.receipt.read_bytes(), self.receipt.stat().st_mtime_ns))

    def test_missing_row_key_id_rejected(self):
        del self.data['row_hmac_key_id']
        self.save()
        self.audit(args=['--audit-local'])

    def test_standalone_row_key_id_rejected(self):
        del self.data['forward_row_observations']
        self.save()
        self.audit(args=['--audit-local'])

    def test_row_key_id_strict_lower_ascii_hex16_format_only(self):
        for value in (None, True, 16, [], {}, '', 'c' * 15, 'c' * 17,
                      'C' * 16, 'g' * 16, 'ｃ' * 16, 'c' * 16 + '\n'):
            self.data['row_hmac_key_id'] = value
            self.save()
            self.audit(args=['--audit-local'])
        # A different well-formed ID is accepted: no secret reads/authentication.
        self.data['row_hmac_key_id'] = '0123456789abcdef'
        self.save()
        self.audit(self.ok, args=['--audit-local'])

    def test_collection_type_and_count_mutations(self):
        original = self.data['forward_row_observations']
        for rows in (None, True, 1, 'opaque', {}, [], original * 2, original * 6,
                     [None], [[]], ['opaque']):
            with self.subTest(kind=type(rows).__name__):
                self.data['forward_row_observations'] = rows
                self.save()
                self.audit(args=['--audit-local'])

    def test_exact_fields_required_no_raw_or_unknown_keys(self):
        row = self.data['forward_row_observations'][0]
        mutations = [{k: v for k, v in row.items() if k != field} for field in row]
        mutations += [dict(row, **{field: FAKE_KEY}) for field in
                      ('raw', 'docId', 'symbol', 'title', 'pdfUrl', 'officialUrl', 'observed_utc')]
        for altered in mutations:
            self.data['forward_row_observations'] = [altered]
            self.save()
            self.audit(args=['--audit-local'])

    def test_hmac_must_be_lower_ascii_hex_64(self):
        row = self.data['forward_row_observations'][0]
        for field in ('doc_hmac_sha256', 'symbol_hmac_sha256'):
            for value in (None, True, 64, [], {}, 'A' * 64, 'g' * 64, 'a' * 63,
                          'a' * 65, 'a' * 64 + '\n', 'ａ' * 64, FAKE_KEY):
                self.data['forward_row_observations'] = [dict(row, **{field: value})]
                self.save()
                self.audit(args=['--audit-local'])

    def test_announced_at_type_length_and_opaque_content(self):
        row = self.data['forward_row_observations'][0]
        for value, expected in ((None, self.hold), (True, self.hold), (1, self.hold),
                                ([], self.hold), ({}, self.hold), ('x' * 257, self.hold),
                                ('', self.ok), ('架' * 256, self.ok), ('not a date', self.ok),
                                ('2099-01-01T00:00:00Z', self.ok)):
            self.data['forward_row_observations'] = [dict(row, provider_announced_at=value)]
            self.save()
            self.audit(expected)

    def test_pairs_unique_and_canonical_order_required(self):
        row = self.data['forward_row_observations'][0]
        other = dict(row, doc_hmac_sha256='c' * 64)
        self.data['opaque_count'] = 2
        for rows, expected in (([row, other], self.ok), ([other, row], self.hold),
                               ([row, row], self.hold),
                               ([row, dict(row, provider_announced_at='different')], self.hold)):
            self.data['forward_row_observations'] = rows
            self.save()
            self.audit(expected)

    def test_unknown_schema_status_or_historical_claim_rejected(self):
        original = self.data.copy()
        for field, value in (('received_before_lock', False), ('received_before_lock', 1),
                             ('documented_field_schema', 'UNKNOWN'), ('documented_field_schema', None),
                             ('status', 'SCHEMA_UNKNOWN'), ('status', 'HOLD_CUTOFF'),
                             ('opaque_count', 0), ('opaque_count', 2), ('opaque_count', True),
                             ('observed_utc', '2026-10-23T12:00:00Z'),
                             ('observed_utc', '2026-10-24T05:30:00Z'),
                             ('observed_utc', '2026-10-22T11:00:00Z')):
            self.data = dict(original, **{field: value})
            if value == 'SCHEMA_UNKNOWN':
                del self.data['opaque_count']
            self.save()
            self.audit(args=['--audit-local'])
        for field in ('received_before_lock', 'documented_field_schema'):
            self.data = {k: v for k, v in original.items() if k != field}
            self.save()
            self.audit()

    def test_weekend_forward_metadata_rejected(self):
        for day in ('2026-10-24', '2026-10-25'):
            marker = self.folder / (day + '.attempt')
            receipt = self.folder / (day + '_limit5.json')
            self.marker.rename(marker)
            self.receipt.rename(receipt)
            self.marker, self.receipt = marker, receipt
            self.data.update(target_day=day, observed_utc=day + 'T00:00:00Z',
                             request_url=p.BASE_URL + '?from=' + day + '&to=' + day + '&limit=5')
            self.save()
            self.audit(day=day)

    def test_duplicate_nested_json_key_rejected_without_output(self):
        value = self.receipt.read_text().replace('"doc_hmac_sha256":',
                                                '"doc_hmac_sha256":"' + FAKE_KEY + '","doc_hmac_sha256":')
        self.receipt.write_text(value)
        self.audit(args=['--audit-local'])

    def test_unknown_forward_field_name_rejected(self):
        self.data['forward_observations'] = self.data.pop('forward_row_observations')
        self.save()
        self.audit(args=['--audit-local'])

    def test_full_receipt_size_limit_including_escaped_unicode(self):
        row = self.data['forward_row_observations'][0]
        self.data.update(opaque_count=5, forward_row_observations=[
            dict(row, doc_hmac_sha256=str(i) * 64, provider_announced_at='\U0001f680' * 256)
            for i in range(5)])
        self.save()
        self.assertGreater(self.receipt.stat().st_size, p.MAX_RECEIPT)
        self.audit(args=['--audit-local'])
        self.assertFalse(p._audit_metadata(self.receipt.read_bytes(), '2026-10-23', 5, lambda: NOW))

    def test_legacy_and_zero_receipts_without_forward_field_compatible(self):
        del self.data['forward_row_observations']
        del self.data['row_hmac_key_id']
        del self.data['received_before_lock']
        del self.data['documented_field_schema']
        self.data['observed_utc'] = '2026-10-24T05:30:00Z'
        for count in (1, 0):
            self.data['opaque_count'] = count
            self.save()
            before = self.receipt.read_bytes()
            self.audit(self.ok, args=['--audit-local'])
            self.assertEqual(before, self.receipt.read_bytes())


if __name__ == '__main__':
    unittest.main()
