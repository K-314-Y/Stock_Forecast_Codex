import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from unittest.mock import patch

from scripts import capture_forward_local_evidence as c


class CaptureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.now = datetime(2026, 10, 25, 16, 0, tzinfo=timezone.utc)
        self.day = '2026-10-16'
        self.pdf = 'data/outcome_input/manual_jpx/stq_20261016.pdf'
        self.output = self.root / 'local_results/forward_local_evidence/2026-10-26.json'

    def put(self, name=None, body=b'SECRET synthetic bytes'):
        p = self.root / (name or self.pdf)
        p.parent.mkdir(parents=True, exist_ok=True)
        for parent in p.parents:
            if parent == self.root:
                break
            parent.chmod(0o700)
        p.write_bytes(body)
        p.chmod(0o600)
        return p

    def run_capture(self, **kwargs):
        return c.capture(self.root, source_day=self.day, clock=lambda: self.now, **kwargs)

    def reject(self):
        with self.assertRaises((OSError, ValueError)):
            self.run_capture()
        self.assertFalse(self.output.exists())

    def test_mixed_hash_count_schema(self):
        self.put()
        self.put('data/outcome_parsed/jpx/2026-10-16_x_official_local_extraction.json', b'not JSON')
        for name in ('forecast.json', 'receipt.json'):
            self.put('data/forecasts/daily_forward_v1/2026-10-16/OFFICIAL/7203/' + name)
        result = self.run_capture()
        self.assertEqual(result, {'status': 'RECORDED', 'source_counts': dict.fromkeys(c.KINDS, 1)})
        doc = json.loads(self.output.read_bytes())
        self.assertEqual(set(doc), {'schema_version', 'capture_day_jst', 'provenance', 'records'})
        for row in doc['records']:
            self.assertEqual(set(row), {'source_kind', 'source_session', 'bytes', 'sha256',
                'captured_at_utc', 'provenance', 'availability_proven',
                'historical_first_seen_verified', 'admission'})
            self.assertRegex(row['sha256'], r'^[0-9a-f]{64}$')
            self.assertFalse(row['availability_proven'])
            self.assertFalse(row['historical_first_seen_verified'])
            self.assertEqual(row['admission'], 'NOT_FOR_TRAINING')
            self.assertEqual(row['provenance'], 'local')
        self.assertEqual(doc['records'][0]['sha256'], hashlib.sha256(b'SECRET synthetic bytes').hexdigest())

    def test_duplicate_never_overwrites(self):
        self.put()
        self.run_capture()
        before = self.output.read_bytes(), self.output.stat().st_mtime_ns
        self.assertEqual(self.run_capture()['status'], 'ALREADY_RECORDED')
        self.assertEqual(before, (self.output.read_bytes(), self.output.stat().st_mtime_ns))

    def test_source_and_capture_day_separate(self):
        self.put()
        self.run_capture()
        doc = json.loads(self.output.read_bytes())
        self.assertEqual(doc['capture_day_jst'], '2026-10-26')
        self.assertEqual(doc['records'][0]['source_session'], self.day)
        self.assertEqual(datetime.fromisoformat(doc['records'][0]['captured_at_utc']), self.now)

    def test_dry_run_unchanged(self):
        p = self.put()
        before = p.read_bytes(), c.fingerprint(p.stat())
        self.assertEqual(self.run_capture(dry_run=True)['status'], 'DRY_RUN')
        self.assertFalse((self.root / 'local_results').exists())
        self.assertEqual(before, (p.read_bytes(), c.fingerprint(p.stat())))
        self.assertFalse(list(self.root.rglob('__pycache__')))

    def test_absent(self):
        self.assertEqual(self.run_capture()['status'], 'NO_SOURCE_FILES')
        self.assertEqual(list(self.root.iterdir()), [])

    def test_unknown_and_other_dates_ignored(self):
        self.put('data/outcome_input/manual_jpx/stq_20261015.pdf')
        self.put('data/outcome_parsed/jpx/2026-10-16_unknown.json')
        self.put('data/forecasts/daily_forward_v1/2026-10-16/OFFICIAL/9999/forecast.json')
        self.assertEqual(self.run_capture()['status'], 'NO_SOURCE_FILES')

    def test_future(self):
        self.day = '2026-10-27'
        self.reject()

    def test_bad_dates(self):
        for day in ('20261016', '../2026-10-16', '2026-02-30'):
            self.day = day
            self.reject()

    def test_default_jst_today(self):
        self.put('data/outcome_input/manual_jpx/stq_20261026.pdf')
        result = c.capture(self.root, clock=lambda: self.now, dry_run=True)
        self.assertEqual(result['source_counts'][c.KINDS[0]], 1)

    def test_file_symlink(self):
        p = self.put()
        p.rename(p.with_suffix('.saved'))
        p.symlink_to(p.with_suffix('.saved'))
        self.reject()

    def test_directory_symlink(self):
        p = self.put()
        parent = p.parent
        parent.rename(parent.with_name('saved'))
        parent.symlink_to(parent.with_name('saved'), target_is_directory=True)
        self.reject()

    def test_hardlink(self):
        p = self.put()
        os.link(p, p.with_suffix('.linked'))
        self.reject()

    def test_fifo(self):
        p = self.put()
        p.unlink()
        os.mkfifo(p)
        self.reject()

    def test_sizes(self):
        p = self.put(body=b'')
        self.reject()
        with p.open('wb') as f:
            f.truncate(c.LIMITS[c.KINDS[0]] + 1)
        self.reject()
        p.unlink()
        self.put('data/outcome_parsed/jpx/2026-10-16_official_local_extraction.json', b'x' * (2 * 1024 * 1024 + 1))
        self.reject()

    def test_total_limit(self):
        self.put()
        with patch.object(c, 'MAX_TOTAL', 1):
            self.reject()

    def test_enumeration_and_file_limits(self):
        for n in range(3):
            self.put(f'data/outcome_parsed/jpx/2026-10-16_{n}_official_local_extraction.json')
        with patch.object(c, 'MAX_ENTRIES', 2):
            self.reject()
        with patch.object(c, 'MAX_FILES', 2):
            self.reject()

    def test_permissions(self):
        p = self.put()
        p.chmod(0o620)
        self.reject()
        p.chmod(0o600)
        p.parent.chmod(0o777)
        self.reject()
        p.parent.chmod(0o700)
        self.run_capture()
        self.assertEqual(stat.S_IMODE(self.output.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.output.parent.stat().st_mode), 0o700)

    def test_owner(self):
        self.put()
        with patch.object(c.os, 'geteuid', return_value=os.geteuid() + 1):
            self.reject()

    def test_mutation_during_read(self):
        p = self.put()
        real_read = os.read
        def mutate(fd, size):
            value = real_read(fd, size)
            p.write_bytes(b'MUTATED same or different size')
            return value
        with patch.object(c.os, 'read', side_effect=mutate):
            self.reject()

    def test_path_replacement_during_read(self):
        p = self.put()
        real_read = os.read
        changed = False
        def mutate(fd, size):
            nonlocal changed
            value = real_read(fd, size)
            if not changed:
                changed = True
                p.rename(p.with_suffix('.old'))
                p.write_bytes(b'replacement')
            return value
        with patch.object(c.os, 'read', side_effect=mutate):
            self.reject()

    def test_output_symlink_and_hardlink(self):
        p = self.put()
        self.output.parent.mkdir(parents=True, mode=0o700)
        self.output.parent.parent.chmod(0o700)
        self.output.symlink_to(p)
        with self.assertRaises((OSError, ValueError)):
            self.run_capture()
        self.output.unlink()
        os.link(p, self.output)
        with self.assertRaises(ValueError):
            self.run_capture()

    def test_concurrent_no_overwrite(self):
        self.put()
        def attempt(_):
            try:
                return self.run_capture()['status']
            except ValueError:
                return 'REFUSED_INCOMPLETE_RECEIPT'
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, range(2)))
        self.assertEqual(results.count('RECORDED'), 1)
        self.assertEqual(len(json.loads(self.output.read_bytes())['records']), 1)

    def test_summary_no_secrets_no_network_or_fit(self):
        self.put(body=b'PRIVATE TOKEN ID price ticker')
        with patch('socket.socket', side_effect=AssertionError('network')):
            result = self.run_capture()
        self.assertEqual(set(result), {'status', 'source_counts'})
        payload = self.output.read_text()
        for secret in ('PRIVATE', 'TOKEN', 'ticker', self.pdf, 'publication_at', 'mtime'):
            self.assertNotIn(secret, payload + json.dumps(result))
        # Imports are exclusively stdlib; no model/training modules are invoked.
        import ast
        tree = ast.parse(Path(c.__file__).read_text())
        modules = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        self.assertLessEqual(modules, {'contextlib', 'datetime', 'pathlib'})

    def test_midnight_and_naive_time(self):
        self.put()
        times = iter([self.now, self.now, datetime(2026, 10, 26, 16, tzinfo=timezone.utc)])
        with self.assertRaises(ValueError):
            c.capture(self.root, self.day, clock=lambda: next(times))
        with self.assertRaises(ValueError):
            c.capture(self.root, clock=lambda: datetime(2026, 10, 25))
        self.assertFalse(self.output.exists())


if __name__ == '__main__':
    unittest.main()
