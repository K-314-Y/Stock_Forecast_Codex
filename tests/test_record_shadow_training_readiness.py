import copy
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from datetime import datetime
import hashlib
import io
import json
import os
from pathlib import Path
import socket
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scripts import record_shadow_training_readiness as journal

check = journal.check
NOW = datetime.fromisoformat('2026-10-25T12:00:00+09:00')


class JournalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir='/tmp')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.base = self.root / check.DATA_ROOT
        self.base.mkdir(parents=True)
        self.dataset = dict(readiness='BLOCKED', blockers=sorted(check.BLOCKERS),
                            eligible_rows=[], fold_definitions=[], synthetic=False,
                            target_session='2026-10-13')
        self.output = self.root.joinpath(*journal.OUTPUT)

    def write(self, value=None, raw=None, number=0):
        path = self.base / format(number, '064x') / 'dataset.json'
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(raw if raw is not None else json.dumps(value or self.dataset).encode())
        return path

    def report(self, now=NOW):
        return journal.summarize(self.root, now)

    def test_blocked_summary_and_exact_schema(self):
        for i in range(4):
            self.write(number=i)
        report = self.report()
        self.assertEqual(report['readiness_counts']['BLOCKED'], 4)
        self.assertEqual(report['ready_dataset_count'], 0)
        self.assertEqual(report['decision'], 'HOLD')
        self.assertTrue(all(report['blocker_reason_counts'][r] == 4 for r in check.BLOCKERS))
        self.assertEqual(set(report), {'schema_version', 'session_date_jst', 'checked_at_jst',
                         'mode', 'readiness_counts', 'blocker_reason_counts', 'ready_dataset_count',
                         'packages_available', 'decision', 'training_started', 'forecast_mutated'})
        self.assertIs(report['training_started'], False)
        self.assertIs(report['forecast_mutated'], False)

    def test_missing_large_duplicate_and_symlink_inputs(self):
        self.assertEqual(self.report()['decision'], 'HOLD')
        for raw in (b' ' * (check.LIMIT + 1), b'{"readiness":"PASS","readiness":"PASS"}'):
            self.write(raw=raw)
            self.assertEqual(self.report()['readiness_counts']['UNKNOWN'], 1)
        path = self.write()
        path.unlink()
        path.symlink_to(self.root / 'absent-secret')
        self.assertEqual(self.report()['readiness_counts']['UNKNOWN'], 1)

    def test_secrets_redacted_in_saved_report(self):
        marker = 'SECRET_TICKER_SOURCE_PASSWORD'
        self.write(dict(self.dataset, blockers=[marker], eligible_rows=[{marker: marker}],
                        source_hashes={marker: marker}, extra=marker))
        report = self.report()
        journal.record(report, self.root)
        payload = (self.output / '2026-10-25.json').read_text()
        self.assertNotIn(marker, payload)
        self.assertNotIn(str(self.root), payload)
        self.assertNotIn('target_session', payload)
        self.assertEqual(report['blocker_reason_counts']['UNKNOWN_BLOCKER'], 1)

    def test_exact_once_and_permissions(self):
        self.write()
        report = self.report()
        self.assertEqual(journal.record(report, self.root), 'RECORDED')
        path = self.output / '2026-10-25.json'
        before = path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_ino
        for _ in range(3):
            self.assertEqual(journal.record(self.report(), self.root), 'ALREADY_RECORDED')
        self.assertEqual(before, (path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_ino))
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.output.stat().st_mode), 0o700)
        self.assertEqual(len(list(self.output.iterdir())), 1)

    def test_parallel_create_only(self):
        report = self.report()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: journal.record(report, self.root), range(2)))
        self.assertCountEqual(results, ['RECORDED', 'ALREADY_RECORDED'])
        self.assertEqual(json.loads((self.output / '2026-10-25.json').read_text()), report)

    def test_jst_midnight(self):
        before = self.report(datetime.fromisoformat('2026-10-25T14:59:59+00:00'))
        after = self.report(datetime.fromisoformat('2026-10-25T15:00:00+00:00'))
        self.assertEqual(before['session_date_jst'], '2026-10-25')
        self.assertEqual(after['session_date_jst'], '2026-10-26')
        self.assertTrue(after['checked_at_jst'].endswith('+09:00'))
        journal.record(before, self.root)
        journal.record(after, self.root)
        self.assertEqual(len(list(self.output.iterdir())), 2)

    def test_unsafe_directory_permissions_and_owner(self):
        self.output.mkdir(parents=True, mode=0o700)
        self.output.parent.chmod(0o700)
        for target in (self.root, self.output.parent, self.output):
            mode = stat.S_IMODE(target.stat().st_mode)
            target.chmod(0o777)
            with self.assertRaises(ValueError):
                journal.record(self.report(), self.root)
            target.chmod(mode)
        with patch.object(journal.os, 'geteuid', return_value=os.geteuid() + 1):
            with self.assertRaises(ValueError):
                journal.record(self.report(), self.root)
        self.assertEqual(list(self.output.iterdir()), [])

    def test_symlink_directories_and_root_ancestor(self):
        report = self.report()
        outside = self.root / 'outside'
        outside.mkdir()
        self.output.parent.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(OSError):
            journal.record(report, self.root)
        self.output.parent.unlink()
        self.output.parent.mkdir(mode=0o700)
        self.output.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(OSError):
            journal.record(report, self.root)
        alias = self.root / 'alias'
        alias.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(OSError):
            journal.record(report, alias)
        with self.assertRaises(OSError):
            journal.record(report, alias / 'outside')
        self.assertEqual(list(outside.iterdir()), [])

    def test_existing_nonregular_symlink_and_bad_mode_fail(self):
        self.output.mkdir(parents=True, mode=0o700)
        self.output.parent.chmod(0o700)
        path = self.output / '2026-10-25.json'
        report = self.report()
        path.symlink_to(self.root / 'absent')
        with self.assertRaises(ValueError):
            journal.record(report, self.root)
        path.unlink()
        os.mkfifo(path, 0o600)
        with self.assertRaises(ValueError):
            journal.record(report, self.root)
        path.unlink()
        path.mkdir()
        with self.assertRaises(ValueError):
            journal.record(report, self.root)
        path.rmdir()
        path.write_text('preserve')
        path.chmod(0o644)
        with self.assertRaises(ValueError):
            journal.record(report, self.root)
        self.assertEqual(path.read_text(), 'preserve')

    def test_fsync_file_and_directory_and_exclusive_flags(self):
        with patch.object(journal.os, 'fsync', wraps=os.fsync) as sync, patch.object(
                journal.os, 'open', wraps=os.open) as opened:
            journal.record(self.report(), self.root)
        self.assertGreaterEqual(sync.call_count, 4)
        flags = [call.args[1] for call in opened.call_args_list if call.args[0] == '2026-10-25.json'][0]
        self.assertTrue(flags & os.O_EXCL)
        self.assertTrue(flags & os.O_NOFOLLOW)

    def test_fake_pass_invalid_hash_is_not_ready(self):
        value = copy.deepcopy(self.dataset)
        source = self.root / 'data/source.json'
        source.write_text('{}')
        value.update(readiness='PASS', blockers=[], target_session='2026-10-26',
                     source_hashes={'data/source.json': '0' * 64},
                     eligible_rows=[{}], fold_definitions=[{}, {}, {}])
        self.write(value)
        self.assertEqual(self.report()['ready_dataset_count'], 0)
        value['source_hashes']['data/source.json'] = hashlib.sha256(b'{}').hexdigest()
        value['dataset_sha256'] = '0' * 64
        self.write(value)
        with patch.object(check.training, 'require_training_ready', wraps=check.training.require_training_ready) as gate:
            self.assertEqual(self.report()['decision'], 'HOLD')
            gate.assert_called_once()

    def test_no_network_fit_subprocess(self):
        self.write()
        with patch.object(socket, 'socket', side_effect=AssertionError('network')) as network, patch.object(
                subprocess, 'run', side_effect=AssertionError('subprocess')) as process, patch.object(
                check, 'smoke', side_effect=AssertionError('fit')) as smoke, patch.object(
                check.training, 'final_training_rows', side_effect=AssertionError('fit')) as fit:
            journal.record(self.report(), self.root)
        for operation in (network, process, smoke, fit):
            operation.assert_not_called()

    def test_dry_run_no_write(self):
        report = self.report()
        with patch.object(journal, 'summarize', return_value=report), patch.object(
                journal, 'record', side_effect=AssertionError('write')) as writer, redirect_stdout(io.StringIO()) as output:
            self.assertEqual(journal.main(['--dry-run']), 0)
        writer.assert_not_called()
        self.assertEqual(json.loads(output.getvalue())['status'], 'DRY_RUN')
        self.assertFalse(self.output.parent.exists())

    def test_errors_do_not_echo(self):
        with patch.object(journal, 'summarize', side_effect=ValueError('SECRET_PATH')), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(journal.main([]), 1)
        self.assertEqual(output.getvalue(), '{"status":"CHECK_FAILED"}\n')

    def test_packages_require_all_available(self):
        with patch.object(check.importlib.util, 'find_spec', return_value=None):
            self.assertIs(self.report()['packages_available'], False)

    def test_unit_definitions(self):
        base = Path(journal.__file__).parent / 'systemd'
        service = (base / 'stock-shadow-training-readiness.service').read_text()
        timer = (base / 'stock-shadow-training-readiness.timer').read_text()
        for value in ('UMask=0077', 'TimeoutStartSec=70', 'Restart=no', 'NoNewPrivileges=true',
                      'Description=Record local aggregate shadow training readiness only (no training)',
                      'ExecStart=%h/ドキュメント/13_株価予測/.venv/bin/python -B -m scripts.record_shadow_training_readiness'):
            self.assertIn(value, service)
        for value in ('OnCalendar=Mon..Fri *-*-* 21:15:00 Asia/Tokyo', 'Persistent=false',
                      'AccuracySec=1min', 'Unit=stock-shadow-training-readiness.service'):
            self.assertIn(value, timer)


if __name__ == '__main__':
    unittest.main()
