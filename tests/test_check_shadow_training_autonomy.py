import copy
import json
from pathlib import Path
import socket
import subprocess
import tempfile
import unittest
from datetime import datetime
from unittest.mock import patch

from scripts import check_shadow_training_autonomy as check

NOW = datetime.fromisoformat('2026-10-25T12:00:00+09:00')


class AutonomyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir='/tmp')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.base = self.root / check.DATA_ROOT
        self.base.mkdir(parents=True)
        self.dataset = dict(readiness='BLOCKED', blockers=sorted(check.BLOCKERS),
                            eligible_rows=[], fold_definitions=[], synthetic=False,
                            target_session='2026-10-13')

    def write(self, dataset=None, number=0, raw=None):
        path = self.base / format(number, '064x') / 'dataset.json'
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(raw if raw is not None else json.dumps(dataset or self.dataset).encode())
        return path

    def report(self):
        return check.diagnose(self.root, NOW)

    def test_four_blocked_idempotent_no_writes_or_network(self):
        for i in range(4):
            self.write(number=i)
        before = {str(p.relative_to(self.root)): p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
        with patch.object(socket, 'socket', side_effect=AssertionError('network')), patch.object(
                subprocess, 'run', side_effect=AssertionError('subprocess')):
            first, second = self.report(), self.report()
        after = {str(p.relative_to(self.root)): p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
        self.assertEqual(before, after)
        self.assertEqual(first, second)
        self.assertEqual(first['counters'], dict(datasets_checked=4, training_ready=0,
                         models_trained=0, files_written=0, timers_registered=0))
        self.assertTrue(all(d['cutoff_expired'] and not d['training_ready'] for d in first['datasets']))

    def test_missing(self):
        self.base.rmdir()
        self.assertEqual(self.report()['scan_status'], 'MISSING')

    def test_secrets_never_echoed(self):
        marker = 'SUPER_SECRET_VALUE'
        value = dict(self.dataset, readiness=marker, blockers=[marker, {marker: marker}],
                     target_session=marker, extra={marker: marker}, eligible_rows=[{marker: marker}])
        self.write(value)
        output = json.dumps(self.report())
        self.assertNotIn(marker, output)
        self.assertIn('UNKNOWN_BLOCKER', output)

    def test_invalid_json_duplicate_keys_and_constants(self):
        for raw in (b'{"secret":1,"secret":2}', b'{"secret":NaN}', b'[]', b'\xff', b'{'):
            with self.subTest(raw=raw):
                self.write(raw=raw)
                self.assertEqual(self.report()['datasets'][0]['reject_reason'], 'CHECK_FAILED')

    def test_size_bound(self):
        self.write(raw=b' ' * (check.LIMIT + 1))
        self.assertFalse(self.report()['datasets'][0]['training_ready'])
        with self.assertRaises(ValueError):
            check.bounded_read(self.root, check.DATA_ROOT / ('0' * 64) / 'dataset.json')

    def test_symlink_file_directory_and_root(self):
        target = self.root / 'private_runs'
        target.mkdir()
        (target / 'dataset.json').write_text('DO_NOT_READ')
        (self.base / ('0' * 64)).symlink_to(target, target_is_directory=True)
        with patch.object(check, 'strict_json', side_effect=AssertionError('opened private')) as parser:
            self.assertFalse(self.report()['datasets'][0]['training_ready'])
            parser.assert_not_called()
        (self.base / ('0' * 64)).unlink()
        path = self.write()
        path.unlink()
        path.symlink_to(target / 'dataset.json')
        self.assertFalse(self.report()['datasets'][0]['training_ready'])
        path.unlink()
        path.parent.rmdir()
        self.base.rmdir()
        self.base.symlink_to(target, target_is_directory=True)
        self.assertEqual(self.report()['scan_status'], 'CHECK_FAILED')

    def test_directory_rule_and_limit(self):
        (self.base / 'private_runs').mkdir()
        (self.base / ('A' * 64)).mkdir()
        self.assertEqual(self.report()['counters']['datasets_checked'], 0)
        for i in range(65):
            self.write(number=i)
        with patch.object(check, 'inspect_dataset') as inspect:
            self.assertEqual(self.report()['scan_status'], 'LIMIT_EXCEEDED')
            inspect.assert_not_called()

    def ready(self):
        value = copy.deepcopy(self.dataset)
        value.update(readiness='PASS', blockers=[], fold_definitions=[{}, {}, {}],
                     eligible_rows=[dict(ticker='6857', target_session='2026-10-01')],
                     pit_audit=dict(eligible_rows=1), source_hashes={'data/source.json': '0' * 64},
                     target_session='2026-10-26')
        (self.root / 'data/source.json').write_text('{}')
        return value

    def test_fake_ready_hash_changed(self):
        self.write(self.ready())
        row = self.report()['datasets'][0]
        self.assertFalse(row['training_ready'])
        self.assertEqual(row['reject_reason'], 'SOURCE_HASH_CHANGED')

    def test_core_gate_failure_even_if_pass(self):
        value = self.ready()
        value['source_hashes']['data/source.json'] = check.hashlib.sha256(b'{}').hexdigest()
        self.write(value)
        with patch.object(check.training, 'require_training_ready', side_effect=ValueError('secret-key-value')) as gate:
            report = self.report()
            gate.assert_called_once()
        self.assertNotIn('secret-key-value', json.dumps(report))
        self.assertFalse(report['datasets'][0]['training_ready'])

    def test_actual_core_gate_rejects_unadmitted_rows(self):
        value = self.ready()
        value['source_hashes']['data/source.json'] = check.hashlib.sha256(b'{}').hexdigest()
        self.write(value)
        with patch.object(check.training.core, 'ROOT', self.root), patch.object(
                check.training, 'rules', return_value={'walk_forward': {'minimum_validation_folds': 3}}):
            self.assertFalse(self.report()['datasets'][0]['training_ready'])

    def test_synthetic_never_ready(self):
        value = self.ready()
        value['synthetic'] = True
        self.write(value)
        self.assertFalse(self.report()['datasets'][0]['training_ready'])

    def test_private_and_traversal_sources_never_opened(self):
        for source in ('private_runs/secret', 'data/private_runs/secret', 'data/../../secret', '/tmp/secret', '.env'):
            value = self.ready()
            value['source_hashes'] = {source: '0' * 64}
            self.write(value)
            with patch.object(check.training, 'require_training_ready') as gate:
                self.assertFalse(self.report()['datasets'][0]['training_ready'])
                gate.assert_not_called()

    def test_cutoff_boundary_after_core_validation(self):
        value = self.ready()
        value['source_hashes']['data/source.json'] = check.hashlib.sha256(b'{}').hexdigest()
        value['dataset_sha256'] = check.training.dataset_sha256(value)
        self.write(value)
        with patch.object(check.training, 'require_training_ready', return_value=value):
            for moment, expired in (('08:44:59', False), ('08:45:00', True)):
                row = check.diagnose(self.root, datetime.fromisoformat('2026-10-26T' + moment + '+09:00'))['datasets'][0]
                self.assertEqual(row['cutoff_expired'], expired)
                self.assertEqual(row['training_ready'], not expired)

    def test_runtime_find_spec_only(self):
        with patch.object(check.importlib.util, 'find_spec', return_value=None) as find:
            runtime = check.runtime_status()
        self.assertEqual(find.call_count, 5)
        self.assertFalse(any(runtime['packages'].values()))

    def test_smoke_fixed_command_timeout_and_suppressed_output(self):
        with patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)) as run:
            self.assertEqual(check.smoke(), 'PASS_3_SYNTHETIC_TESTS')
        args, kwargs = run.call_args
        self.assertIn('-B', args[0])
        self.assertEqual(len(args[0]), 7)
        self.assertEqual(kwargs['timeout'], 180)
        self.assertEqual(kwargs['stdout'], subprocess.DEVNULL)
        self.assertEqual(kwargs['env']['OMP_NUM_THREADS'], '1')
        with patch.object(subprocess, 'run', side_effect=subprocess.TimeoutExpired('secret', 180)):
            self.assertEqual(check.smoke(), 'TIMEOUT')


if __name__ == '__main__':
    unittest.main()
