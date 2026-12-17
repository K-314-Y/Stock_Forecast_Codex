"""Entirely synthetic evidence; no real market artifacts are written."""
import copy
from contextlib import redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch

from scripts import audit_core6_outcome_binding_readonly as a
from test_audit_forward_health_readonly import forecast

DAY = '2026-10-14'
NOW = '2026-10-15T12:00:00+09:00'
STAMP = DAY + 'T16:00:00+09:00'


class BindingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.patch = patch.object(a.health, 'FIXED_ROOT', self.root)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.forecasts = []
        for ticker in a.health.CORE:
            f = forecast()
            f.update(ticker=ticker, target=ticker, forecast_id='synthetic_' + ticker)
            f['derived_features']['threshold'] = .125
            self.forecasts.append(f)
            self.save_forecast(f)
        self.rel = a.PARSED + DAY + '_synthetic.json'
        self.raw = a.INBOX + 'stq_20261014.pdf'
        raw = b'%PDF-synthetic-never-market-data'
        self.write(self.raw, raw)
        sha = hashlib.sha256(raw).hexdigest()
        rows = []
        for ticker, close in zip(a.health.CORE, [112.5, 87.5, 100, 113, 87, 101]):
            row = dict(ticker=ticker, session_date=DAY, open=100, close=close,
                       low=min(100, close), high=max(100, close), source_file_hash=sha,
                       series_type='RAW_OHLC', provider='JPX_DAILY_REPORT',
                       open_semantics='OFFICIAL_SESSION_OPEN', close_semantics='OFFICIAL_SESSION_CLOSE',
                       corporate_action_status='NONE_CONFIRMED', flags=[], retrieved_at=STAMP)
            row['normalized_observation'] = dict(
                **{k: row[k] for k in ('session_date', 'open', 'high', 'low', 'close', 'series_type')},
                symbol=ticker, exchange='XTKS', currency='JPY', quality_flags=[],
                normalization=dict(basis_session=DAY))
            rows.append(row)
        self.parsed = dict(session_date=DAY, records=rows, source_file_hash=sha,
                           source_file_hash_after=sha, manual_file_integrity='PASS',
                           duplicate_count=0, core6_extraction='6/6', normalized_schema_validation='PASS',
                           OUTCOME_SCORING_SOURCE_VALIDATED=True, retrieved_at=STAMP)
        self.entry = dict(session_date=DAY, sha256=sha, normalized_output_path=self.rel,
                          parser_status='PASS', schema_validation='PASS', core6_count=6,
                          corporate_action_flag='NONE_CONFIRMED', data_conflict=False,
                          parser_error=False, manual_review=False, scoring_discrepancy=False,
                          schema_migration=False, downloaded_at=STAMP, parsed_at=STAMP)
        self.save_source()

    def write(self, relative, body):
        p = self.root / relative
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(body)
        return hashlib.sha256(body).hexdigest()

    def seal(self, relative, value):
        digest = self.write(relative, json.dumps(value).encode())
        self.write(str(Path(relative).with_suffix('.sha256')), digest.encode())
        return digest

    def save_forecast(self, f):
        folder = a.health.DAILY + '/' + DAY + '/OFFICIAL/' + f['ticker']
        digest = self.seal(folder + '/forecast.json', f)
        self.seal(folder + '/receipt.json', a.health.storage._daily_receipt(f, digest))

    def save_source(self):
        self.entry['normalized_output_sha256'] = self.write(self.rel, json.dumps(self.parsed).encode())
        self.manifest([self.entry])

    def manifest(self, entries):
        self.write(a.health.MANIFEST, json.dumps(dict(schema_version='1.0', entries=entries)).encode())

    def run_audit(self, now=NOW):
        return a.audit_local(a.BindingStore(), now=now)

    def rejected(self, reason=None):
        result = self.run_audit()
        self.assertEqual(result['status'], 'NOT_MEASURABLE')
        self.assertEqual(result['joined_outcome_count'], 0)
        self.assertIsNone(result['brier'])
        if reason:
            self.assertEqual(result['reason'], reason)

    def test_exact_target_three_classes_and_boundaries(self):
        store = a.BindingStore()
        store.register(DAY, self.rel)
        p = store.json(self.rel)
        store.read(self.raw)
        outcomes = a.bind(self.forecasts, p, self.entry, normalized_hash=store.hashes[self.rel],
                          raw_hash=store.hashes[self.raw], now=NOW)
        self.assertEqual([o['actual_class'] for o in outcomes], ['UP','DOWN','FLAT','UP','DOWN','FLAT'])
        result = self.run_audit()
        self.assertEqual(result['joined_outcome_count'], 6)
        self.assertAlmostEqual(result['brier'], a.health.evaluate_core6(self.forecasts, outcomes)['brier']['value'])

    def test_target_mismatch(self):
        self.parsed['session_date'] = '2026-10-13'
        self.save_source()
        self.rejected('TARGET_MISMATCH')

    def test_manifest_checksum(self):
        self.entry['normalized_output_sha256'] = '0'*64
        self.manifest([self.entry])
        self.rejected('MANIFEST_CHECKSUM_MISMATCH')

    def test_raw_checksum(self):
        self.write(self.raw, b'tampered')
        self.rejected('MANIFEST_CHECKSUM_MISMATCH')

    def test_unknown_threshold(self):
        f = self.forecasts[0]
        f['threshold_version'] = 'unknown'
        self.save_forecast(f)
        self.rejected('UNKNOWN_THRESHOLD')

    def test_duplicate_documents(self):
        self.manifest([self.entry, copy.deepcopy(self.entry)])
        self.rejected('DUPLICATE_TARGET_DOCUMENTS')

    def test_duplicate_records(self):
        self.parsed['records'][1] = copy.deepcopy(self.parsed['records'][0])
        self.save_source()
        self.rejected('RECORDS_CORE6_INVALID')

    def test_flags(self):
        for key, value in [('corporate_action_flag', 'UNKNOWN'), ('manual_review', True),
                           ('data_conflict', True), ('parser_error', True),
                           ('schema_migration', True), ('scoring_discrepancy', True)]:
            with self.subTest(key=key):
                old = self.entry[key]
                self.entry[key] = value
                self.save_source()
                self.rejected('UNSAFE_SOURCE_FLAGS')
                self.entry[key] = old

    def test_row_flags(self):
        self.parsed['records'][0]['flags'] = ['CORPORATE_ACTION_UNKNOWN']
        self.save_source()
        self.rejected('UNSAFE_ROW_FLAGS')

    def test_invalid_price(self):
        for value in [0, -1, True, '100', float('nan'), float('inf')]:
            with self.subTest(value=value):
                self.parsed['records'][0]['open'] = value
                self.save_source()
                self.rejected()

    def test_future_and_preclose_observations(self):
        for stamp in [DAY + 'T15:29:59+09:00', '2099-01-01T16:00:00+09:00']:
            self.entry['downloaded_at'] = stamp
            self.save_source()
            self.rejected('AVAILABILITY_INVALID')
        result = self.run_audit(now=DAY + 'T08:40:00+09:00')
        self.assertEqual(result['reason'], 'FUTURE_TARGET')
        self.assertIsNone(result['brier'])

    def test_missing_acquisition_time_not_replaced_by_mtime(self):
        self.entry['downloaded_at'] = None
        self.save_source()
        self.rejected('SAFE_READ_OR_SCHEMA_REJECTED')

    def test_no_outcomes(self):
        self.manifest([])
        self.rejected('TARGET_OUTCOME_NOT_REGISTERED')
        self.assertEqual(self.run_audit()['connection_attempt_count'], 0)

    def test_old_outcomes_not_read(self):
        self.entry.update(session_date='2026-10-13', normalized_output_path='/private_runs/secret')
        self.manifest([self.entry])
        self.rejected('TARGET_OUTCOME_NOT_REGISTERED')

    def test_symlink_files_and_parent(self):
        p = self.root / self.rel
        original = p.read_bytes()
        p.unlink()
        p.symlink_to(self.root / self.raw)
        self.rejected()
        p.unlink()
        p.write_bytes(original)
        folder = p.parent
        moved = folder.with_name('moved')
        folder.rename(moved)
        folder.symlink_to(moved, target_is_directory=True)
        self.rejected()

    def test_strict_json_duplicate_keys(self):
        self.write(a.health.MANIFEST, b'{"schema_version":"1.0","entries":[],"entries":[]}')
        self.rejected('SAFE_READ_OR_SCHEMA_REJECTED')

    def test_allowlist_and_bounds(self):
        self.entry['normalized_output_path'] = '/private_runs/secret.json'
        self.manifest([self.entry])
        self.rejected('SOURCE_PATH_REJECTED')
        with patch.object(a.health, 'MAX_BYTES', 5):
            self.rejected()

    def test_forecast_identity_and_receipt(self):
        f = self.forecasts[0]
        f['forecast_id'] = self.forecasts[1]['forecast_id']
        self.save_forecast(f)
        self.rejected('FORECAST_CORE6_IDENTITY_INVALID')

    def test_source_admission_required(self):
        self.parsed['OUTCOME_SCORING_SOURCE_VALIDATED'] = False
        self.save_source()
        self.rejected('SOURCE_NOT_VALIDATED')

    def test_read_set_change_cancels_score(self):
        with patch.object(a.BindingStore, 'verify_unchanged', side_effect=ValueError('secret')):
            self.rejected('READ_SET_CHANGED')

    def test_no_writes_network_and_output_privacy(self):
        before = {p.relative_to(self.root): p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
        real_open = os.open
        def readonly(path, flags, *args, **kwargs):
            self.assertFalse(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND))
            return real_open(path, flags, *args, **kwargs)
        output = io.StringIO()
        with patch.object(os, 'open', side_effect=readonly), \
             patch.object(Path, 'write_bytes', side_effect=AssertionError('write')), \
             patch.object(socket, 'socket', side_effect=AssertionError('network')), redirect_stdout(output):
            self.assertEqual(a.main(), 0)
        after = {p.relative_to(self.root): p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
        self.assertEqual(before, after)
        report = json.loads(output.getvalue())
        self.assertEqual(report['joined_outcome_count'], 6)
        for forbidden in ['synthetic_', str(self.root), self.entry['sha256'], 'records', 'probabilities']:
            self.assertNotIn(forbidden, output.getvalue())
        with patch.object(a, 'BindingStore', side_effect=ValueError('SECRET_PATH')), redirect_stdout(io.StringIO()) as out:
            a.main()
        self.assertNotIn('SECRET_PATH', out.getvalue())


if __name__ == '__main__':
    unittest.main()
