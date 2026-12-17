"""Synthetic fixtures only; never enumerate or read real local_results."""
from contextlib import redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from research.small_mvp import history_readiness_audit as a

SESSIONS = ['2024-01-04', '2024-01-05', '2024-01-09']


class ReadinessTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name) / 'local_results'
        self.base.mkdir(mode=0o700)
        self.base_patch = patch.object(a, 'BASE', self.base)
        self.base_patch.start()
        self.addCleanup(self.base_patch.stop)
        self.pairs = []
        for i in range(10):
            code = str(91000 + i * 10)
            folder = self.base / ('synthetic_' + str(i))
            folder.mkdir(mode=0o700)
            bars = folder / (code + '.json')
            rows = [dict(Code=code, Date=s, O=1400, H=1700, L=1300,
                         C=c, Vo=300, AdjFactor=1, ExRT=None)
                    for s, c in zip(SESSIONS, (1400, 1500, 1600))]
            self.write(bars, rows)
            manifest = dict(status='COMPLETE', rights_verified=False, pit_verified=False,
                            forward_eligible=False, live_forward_eligible=False,
                            available_at=None, start=SESSIONS[0], end=SESSIONS[-1],
                            expected_sessions=SESSIONS,
                            files={bars.name: self.hash(bars)},
                            full_name='SYNTHETIC_PRIVATE_NAME', api_key='SYNTHETIC_SECRET')
            meta = folder / 'manifest.json'
            self.write(meta, manifest)
            self.pairs.append((meta, bars))

    def hash(self, path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def write(self, path, obj):
        path.write_text(json.dumps(obj), encoding='utf-8')
        path.chmod(0o600)

    def change(self, func, index=0, rehash=True):
        meta, bars = self.pairs[index]
        rows = json.loads(bars.read_text())
        func(rows)
        self.write(bars, rows)
        if rehash:
            manifest = json.loads(meta.read_text())
            manifest['files'][bars.name] = self.hash(bars)
            self.write(meta, manifest)

    def meta(self, **updates):
        path = self.pairs[0][0]
        value = json.loads(path.read_text())
        value.update(updates)
        self.write(path, value)

    def run_audit(self, **kwargs):
        options = dict(root_dir=self.base, trading_sessions=list(SESSIONS), as_of='2024-01-10')
        options.update(kwargs)
        return a.audit_history(self.pairs, **options)

    def test_clean_candidate_is_never_authorized_or_mutated(self):
        before = {p: p.read_bytes() for pair in self.pairs for p in pair}
        report = self.run_audit()
        self.assertEqual(report['status'], 'TRAIN_NOT_AUTHORIZED')
        self.assertEqual(report['quality'], 'CANDIDATE_ONLY')
        self.assertEqual(report['file_sha256_checked_count'], 20)
        self.assertEqual(report['series_count'], 10)
        for flag in (*a.FLAGS, 'live_forward_eligible'):
            self.assertIs(report[flag], False)
        for reason in a.EXTERNAL:
            self.assertIn(reason, report['reason_counts'])
        self.assertEqual(before, {p: p.read_bytes() for p in before})
        self.assertEqual(list(self.base.glob('history_readiness_audit_*')), [])

    def test_affordability_historical_close_budget_boundary(self):
        summary = self.run_audit()['series_counts_and_rates'][0]
        self.assertEqual(summary['historical_close_eligible_count'], 3)
        self.assertEqual(summary['historical_close_affordable_count'], 2)
        self.assertEqual(summary['historical_close_affordable_rate'], 2 / 3)
        self.assertEqual(summary['latest_historical_close_affordable_count'], 0)
        self.change(lambda rows: rows[-1].update(C=None))
        summary = self.run_audit()['series_counts_and_rates'][0]
        self.assertEqual(summary['historical_close_affordable_rate'], 1)
        self.assertEqual(summary['latest_historical_close_eligible_count'], 0)

    def test_unverified_events_only_review_no_split_inference(self):
        self.change(lambda rows: rows[1].update(C=1750, H=1800, AdjFactor=.5, ExRT='synthetic'))
        report = self.run_audit()
        self.assertEqual(report['quality'], 'NEED_REVIEW')
        for code in ('ABNORMAL_ADJACENT_RAW_CLOSE_NEED_REVIEW', 'NONUNIT_FACTOR_NEED_REVIEW',
                     'NONNULL_EXRT_NEED_REVIEW'):
            self.assertIn(code, report['review_counts'])
        self.assertNotIn('split_status', json.dumps(report))

    def test_null_factor_and_zero_volume_review(self):
        self.change(lambda rows: rows[0].update(AdjFactor=None, Vo=0))
        report = self.run_audit()
        self.assertEqual(report['quality'], 'NEED_REVIEW')
        self.assertEqual(report['review_counts'], {'NULL_FACTOR': 1, 'ZERO_VOLUME': 1})

    def test_volume_invalid_types_fractional_nonfinite(self):
        for value in (True, -1, 1.5, '3.25', 'NaN', 'Infinity', '1e10000', None, {}, []):
            with self.subTest(value=value):
                self.change(lambda rows: rows[0].update(Vo=value))
                self.assertIn('INVALID_VOLUME', self.run_audit()['stop_counts'])
        for value in ('300.0', 300.0):
            self.change(lambda rows: rows[0].update(Vo=value))
            self.assertNotIn('INVALID_VOLUME', self.run_audit()['stop_counts'])

    def test_price_envelope_and_factor_exrt_types(self):
        cases = [('H', 100, 'OHLC_ENVELOPE'), ('O', 0, 'MISSING_OR_INVALID_OHLC'),
                 ('O', 'NaN', 'MISSING_OR_INVALID_OHLC'), ('AdjFactor', True, 'INVALID_FACTOR'),
                 ('AdjFactor', 0, 'INVALID_FACTOR'), ('AdjFactor', [], 'INVALID_FACTOR'),
                 ('ExRT', {}, 'INVALID_EXRT_TYPE'), ('ExRT', float('inf'), 'INVALID_EXRT_TYPE')]
        for key, value, reason in cases:
            with self.subTest(key=key, value=value):
                # JSON Infinity itself is rejected before row diagnostics.
                if key == 'ExRT' and isinstance(value, float):
                    continue
                self.change(lambda rows: rows[0].update({key: value}))
                self.assertIn(reason, self.run_audit()['stop_counts'])

    def test_hash_mismatch_stops(self):
        self.change(lambda rows: rows[0].update(Vo=200), rehash=False)
        self.assertIn('MANIFEST_HASH_MISMATCH', self.run_audit()['stop_counts'])

    def test_flags_cannot_be_promoted_or_missing(self):
        for flag in (*a.FLAGS, 'live_forward_eligible'):
            for value in (True, 0, None, 'false'):
                with self.subTest(flag=flag, value=value):
                    self.meta(**{flag: value})
                    with self.assertRaisesRegex(a.AuditError, 'FLAGS_MUST_REMAIN_FALSE'):
                        self.run_audit()
                    self.meta(**{flag: False})
        self.meta(available_at='SYNTHETIC')
        with self.assertRaises(a.AuditError):
            self.run_audit()

    def test_missing_duplicate_off_calendar_unordered(self):
        self.change(lambda rows: rows.pop(1))
        self.assertEqual(self.run_audit()['stop_counts']['MISSING_SESSIONS'], 1)
        self.assertNotIn('ABNORMAL_ADJACENT_RAW_CLOSE_NEED_REVIEW', self.run_audit()['review_counts'])
        self.change(lambda rows: rows.append(dict(rows[0])))
        self.assertIn('DUPLICATE_OR_UNORDERED_DATE', self.run_audit()['stop_counts'])
        self.change(lambda rows: rows[0].update(Date='2024-01-06'))
        self.assertIn('OFF_CALENDAR_ROWS', self.run_audit()['stop_counts'])

    def test_calendar_and_period_consistency(self):
        self.meta(expected_sessions=SESSIONS[:2])
        report = self.run_audit()
        self.assertIn('CALENDAR_MISMATCH', report['stop_counts'])
        self.assertIn('INCONSISTENT_PERIODS', report['stop_counts'])
        for sessions in ([], list(reversed(SESSIONS)), SESSIONS * 2, ['2024-02-30']):
            with self.subTest(sessions=sessions), self.assertRaises(a.AuditError):
                self.run_audit(trading_sessions=sessions)

    def test_no_current_or_future_data(self):
        with self.assertRaises(a.AuditError):
            self.run_audit(as_of=SESSIONS[-1])
        with self.assertRaises(a.AuditError):
            self.run_audit(as_of='9999-01-01')
        self.change(lambda rows: rows[-1].update(Date='2024-01-10'))
        self.assertIn('NONHISTORICAL_ROW', self.run_audit()['stop_counts'])

    def test_code_shape_matching_and_json_structure(self):
        for code in ('9100', '910000', 91000, '９１０００', '12340'):
            self.change(lambda rows: rows[0].update(Code=code))
            self.assertIn('CODE_MISMATCH', self.run_audit()['stop_counts'])
        self.change(lambda rows: rows[0].update(PrivateName='SYNTHETIC_PRIVATE_NAME'))
        with self.assertRaises(a.AuditError):
            self.run_audit()

    def test_independent_codes_and_count(self):
        original = self.pairs[:]
        for pairs in (original[:9], original * 3, original[:9] + original[:1]):
            self.pairs = pairs
            with self.assertRaises(a.AuditError):
                self.run_audit()
        self.pairs = original
        meta, bars = original[0]
        folder = self.base / 'duplicate'
        folder.mkdir()
        self.write(folder / meta.name, json.loads(meta.read_text()))
        self.write(folder / bars.name, json.loads(bars.read_text()))
        self.pairs[-1] = (folder / meta.name, folder / bars.name)
        with self.assertRaisesRegex(a.AuditError, 'NONINDEPENDENT_CODES'):
            self.run_audit()

    def test_shared_explicit_manifest_supported(self):
        meta = self.pairs[0][0]
        manifest = json.loads(meta.read_text())
        pairs = [self.pairs[0]]
        for _, bars in self.pairs[1:]:
            target = meta.parent / bars.name
            self.write(target, json.loads(bars.read_text()))
            manifest['files'][bars.name] = self.hash(target)
            pairs.append((meta, target))
        self.write(meta, manifest)
        self.pairs = pairs
        report = self.run_audit()
        self.assertEqual(report['manifest_count'], 1)
        self.assertEqual(report['quality'], 'CANDIDATE_ONLY')

    def test_unsafe_paths_root_and_unlisted_files(self):
        for root in (self.base.parent, Path('/tmp'), Path('local_results'), self.base / '..'):
            with self.subTest(root=root), self.assertRaises(a.AuditError):
                self.run_audit(root_dir=root)
        original = self.pairs[0]
        for path in (self.base / '..' / 'private.json', Path('/tmp/91000.json'),
                     Path('91000.json'), self.base / '.env'):
            self.pairs[0] = (original[0], path)
            with self.subTest(path=path), self.assertRaises(a.AuditError):
                self.run_audit()
        self.pairs[0] = original
        original[1].unlink()
        with self.assertRaises(a.AuditError):
            self.run_audit()

    def test_symlinks_files_directories_and_root_rejected(self):
        meta, bars = self.pairs[0]
        content = bars.read_bytes()
        bars.unlink()
        other = self.base / 'synthetic_target'
        other.write_bytes(content)
        other.chmod(0o600)
        bars.symlink_to(other)
        with self.assertRaises(a.AuditError):
            self.run_audit()
        bars.unlink()
        bars.write_bytes(content)
        bars.chmod(0o600)
        moved = self.base / 'moved'
        meta.parent.rename(moved)
        meta.parent.symlink_to(moved, target_is_directory=True)
        with self.assertRaises(a.AuditError):
            self.run_audit()
        link = self.base / 'root_link'
        link.symlink_to(moved, target_is_directory=True)
        with self.assertRaises(a.AuditError):
            self.run_audit(root_dir=link)

    def test_permissions_and_hardlinks(self):
        bars = self.pairs[0][1]
        for mode in (0o644, 0o660, 0o000):
            bars.chmod(mode)
            with self.subTest(mode=mode), self.assertRaises(a.AuditError):
                self.run_audit()
        bars.chmod(0o600)
        os.link(bars, self.base / 'hardlink')
        with self.assertRaises(a.AuditError):
            self.run_audit()

    def test_malformed_nonfinite_duplicate_key_and_hash_structure(self):
        bars = self.pairs[0][1]
        for content in ('[NaN]', '[Infinity]', '{"x":1,"x":2}', 'not json', '{}'):
            bars.write_text(content)
            with self.subTest(content=content), self.assertRaises(a.AuditError):
                self.run_audit()
        self.meta(files={'../../.env': 'a' * 64})
        with self.assertRaises(a.AuditError):
            self.run_audit()

    def test_explicit_create_only_private_redacted_report(self):
        report = self.run_audit(report_id='synthetic_unique')
        output = self.base / 'history_readiness_audit_synthetic_unique.json'
        self.assertEqual(json.loads(output.read_text()), report)
        self.assertEqual(output.stat().st_mode & 0o777, 0o600)
        before = output.read_bytes()
        with self.assertRaises(a.AuditError):
            self.run_audit(report_id='synthetic_unique')
        self.assertEqual(output.read_bytes(), before)
        for name in ('../escape', '/tmp/escape', 'x.json', ''):
            with self.subTest(name=name), self.assertRaises(a.AuditError):
                self.run_audit(report_id=name)
        self.assert_redacted(json.dumps(report))

    def assert_redacted(self, output):
        for value in ('SYNTHETIC_SECRET', 'SYNTHETIC_PRIVATE_NAME', '91000', '1400',
                      '1500', '1600', '2024-01-09', str(self.base), 'manifest.json'):
            self.assertNotIn(value, output)

    def test_cli_redacts_success_errors_and_argument_errors(self):
        args = ['--root-dir', str(self.base), '--sessions', ','.join(SESSIONS),
                '--as-of', '2024-01-10']
        for meta, bars in self.pairs:
            args.extend(['--input', str(meta), str(bars)])
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(a.main(args), 0)
        self.assert_redacted(out.getvalue())
        with (patch.object(a, '_read', side_effect=OSError('SYNTHETIC_SECRET')),
              redirect_stdout(io.StringIO()) as out):
            self.assertEqual(a.main(args), 1)
        self.assert_redacted(out.getvalue())
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(a.main(['--SYNTHETIC_SECRET']), 1)
        self.assert_redacted(out.getvalue())

    def test_import_and_diagnostics_never_connect(self):
        with patch('socket.socket', side_effect=AssertionError('network forbidden')):
            self.assertEqual(self.run_audit()['quality'], 'CANDIDATE_ONLY')


if __name__ == '__main__':
    unittest.main()
