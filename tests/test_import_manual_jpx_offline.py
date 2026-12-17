"""Synthetic, offline-only tests; no real downloads or outcome stores are read."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from datetime import date, datetime, timezone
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

from scripts import import_manual_jpx_offline as ingest

DAY = '2026-10-16'
PDF = b'%PDF-1.4\nsynthetic fixture only\n%%EOF\n'


class OfflineImportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir='/tmp')
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / 'repo'
        self.root.mkdir(mode=0o700)
        self.root.chmod(0o700)  # Stable under a process umask of 0002.
        self.local = self.root / 'local_results'
        self.local.mkdir(mode=0o700)
        self.local.chmod(0o700)
        self.downloads = self.base / 'downloads'
        self.downloads.mkdir(mode=0o700)
        self.downloads.chmod(0o700)
        self.source = self.downloads / 'stq_20261016.pdf'
        self.source.write_bytes(PDF)
        self.source.chmod(0o600)
        self.inbox = self.local / 'manual_jpx_inbox'
        self.target = self.inbox / DAY
        self.copy = self.target / self.source.name
        self.receipt = self.target / 'receipt.json'
        for name, value in [('ROOT', self.root), ('DOWNLOADS', self.downloads)]:
            p = patch.object(ingest, name, value)
            p.start()
            self.addCleanup(p.stop)
        # Only PDF semantic validation is mocked for these small byte fixtures.
        p = patch.object(ingest, 'verify_pdf')
        self.verify = p.start()
        self.addCleanup(p.stop)

    def run_import(self, dry=False):
        return ingest.receive(DAY, dry)

    def reject(self, status=None):
        with self.assertRaises(ingest.Rejected) as caught:
            self.run_import()
        if status:
            self.assertEqual(str(caught.exception), status)

    def snapshot(self):
        return {str(p.relative_to(self.base)): (p.read_bytes(), p.stat().st_mtime_ns)
                for p in self.base.rglob('*') if p.is_file()}

    def test_valid_import(self):
        self.assertEqual(self.run_import(), 'IMPORTED')
        self.assertEqual(self.copy.read_bytes(), PDF)
        receipt = json.loads(self.receipt.read_text())
        self.assertEqual(receipt['sha256'], hashlib.sha256(PDF).hexdigest())
        self.assertEqual(receipt['bytes'], len(PDF))
        self.verify.assert_called_once_with(PDF, date(2026, 10, 16))

    def test_missing_source(self):
        self.source.unlink()
        self.assertEqual(self.run_import(), 'MISSING_SOURCE')
        self.assertFalse(self.inbox.exists())

    def test_invalid_days(self):
        for day in ['2026-02-30', '2026-1-01', '../2026-10-16', 'https://example.test', '20261016']:
            with self.subTest(day=day), self.assertRaises(ingest.Rejected):
                ingest.receive(day)
        self.verify.assert_not_called()

    def test_past_day_received_now(self):
        before = datetime.now(timezone.utc)
        self.run_import()
        after = datetime.now(timezone.utc)
        receipt = json.loads(self.receipt.read_text())
        received = datetime.fromisoformat(receipt['imported_at_utc'])
        self.assertLessEqual(before, received)
        self.assertLessEqual(received, after)
        self.assertEqual(receipt['source_session'], DAY)
        self.assertEqual(received, datetime.fromisoformat(receipt['observed_at_jst']))

    def test_dry_run_no_writes(self):
        before = self.snapshot()
        with patch.object(ingest.os, 'mkdir', side_effect=AssertionError('write')), patch.object(
                ingest.os, 'write', side_effect=AssertionError('write')):
            self.assertEqual(self.run_import(True), 'DRY_RUN')
        self.assertEqual(before, self.snapshot())
        self.assertFalse(self.inbox.exists())

    def test_idempotence_no_side_effects(self):
        self.run_import()
        before = self.snapshot()
        with patch.object(ingest.os, 'mkdir', side_effect=AssertionError('write')), patch.object(
                ingest.os, 'write', side_effect=AssertionError('write')):
            self.assertEqual(self.run_import(), 'ALREADY_IMPORTED')
            self.assertEqual(self.run_import(True), 'ALREADY_IMPORTED')
        self.assertEqual(before, self.snapshot())

    def test_changed_digest_conflict(self):
        self.run_import()
        original = self.copy.read_bytes()
        self.source.write_bytes(PDF + b'changed')
        self.reject('CONFLICT')
        self.assertEqual(original, self.copy.read_bytes())

    def test_source_symlink(self):
        self.source.unlink()
        self.source.symlink_to(self.base / 'absent')
        with self.assertRaises(OSError):
            self.run_import()
        self.assertFalse(self.inbox.exists())

    def test_source_hardlink(self):
        os.link(self.source, self.downloads / 'alias')
        self.reject('UNSAFE_FILE')

    def test_source_fifo(self):
        self.source.unlink()
        os.mkfifo(self.source)
        self.reject('UNSAFE_FILE')

    def test_source_directory(self):
        self.source.unlink()
        self.source.mkdir()
        self.reject('UNSAFE_FILE')

    def test_unsafe_source_parent(self):
        self.downloads.chmod(0o777)
        self.reject('UNSAFE_DIRECTORY')

    def test_source_parent_symlink(self):
        alias = self.base / 'alias'
        alias.symlink_to(self.downloads, target_is_directory=True)
        with patch.object(ingest, 'DOWNLOADS', alias), self.assertRaises(OSError):
            self.run_import()

    def test_unsafe_source_file_mode(self):
        self.source.chmod(0o666)
        self.reject('UNSAFE_FILE')

    def test_wrong_owner(self):
        with patch.object(ingest.os, 'geteuid', return_value=os.geteuid() + 1):
            self.reject('UNSAFE_DIRECTORY')

    def test_wrong_file_owner(self):
        original = os.fstat

        def changed(fd):
            info = original(fd)
            if stat.S_ISREG(info.st_mode):
                values = list(info)
                values[4] += 1
                return os.stat_result(values)
            return info

        with patch.object(ingest.os, 'fstat', side_effect=changed):
            self.reject('UNSAFE_FILE')

    def test_bounds(self):
        for payload in [b'', PDF + b'x' * 100]:
            self.source.write_bytes(payload)
            with patch.object(ingest, 'MAX_BYTES', len(PDF)):
                self.reject('SIZE_REJECTED')
        self.source.write_bytes(PDF)
        with patch.object(ingest, 'MAX_BYTES', len(PDF)):
            self.assertEqual(self.run_import(), 'IMPORTED')

    def test_bad_magic(self):
        self.source.write_bytes(b'not PDF')
        self.reject('PDF_UNVERIFIED')
        self.verify.assert_not_called()

    def test_date_mismatch_no_write(self):
        self.verify.side_effect = ingest.Rejected('DATE_MISMATCH')
        self.reject('DATE_MISMATCH')
        self.assertFalse(self.inbox.exists())

    def test_source_changed_during_read(self):
        original = os.read
        changed = False

        def read(fd, count):
            nonlocal changed
            data = original(fd, count)
            if not changed:
                changed = True
                self.source.write_bytes(PDF + b'x')
            return data

        with patch.object(ingest.os, 'read', side_effect=read):
            self.reject('SOURCE_CHANGED')
        self.assertFalse(self.inbox.exists())

    def test_source_replaced_during_read(self):
        original = os.read
        changed = False

        def read(fd, count):
            nonlocal changed
            data = original(fd, count)
            if not changed:
                changed = True
                self.source.unlink()
                self.source.write_bytes(PDF)
            return data

        with patch.object(ingest.os, 'read', side_effect=read):
            self.reject('SOURCE_CHANGED')

    def test_unsafe_target_parents(self):
        for target in [self.root, self.local]:
            with self.subTest(target=target.name):
                target.chmod(0o777)
                self.reject('UNSAFE_DIRECTORY')
                target.chmod(0o755)
        self.inbox.mkdir(mode=0o755)
        self.reject('UNSAFE_DIRECTORY')

    def test_target_symlink(self):
        self.inbox.symlink_to(self.downloads, target_is_directory=True)
        with self.assertRaises(OSError):
            self.run_import()
        self.assertEqual(list(self.downloads.iterdir()), [self.source])

    def test_missing_local_results_not_created(self):
        self.local.rmdir()
        with self.assertRaises(FileNotFoundError):
            self.run_import()
        self.assertFalse(self.local.exists())

    def test_output_root_hardlink_regular_file(self):
        other = self.base / 'other'
        other.write_bytes(b'synthetic decoy')
        os.link(other, self.inbox)
        with self.assertRaises(OSError):
            self.run_import()
        self.assertEqual(self.source.read_bytes(), PDF)

    def test_private_permissions(self):
        self.run_import()
        for p in [self.inbox, self.target]:
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o700)
        for p in [self.copy, self.receipt]:
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)
            self.assertEqual(p.stat().st_nlink, 1)

    def test_existing_output_hardlinks(self):
        self.run_import()
        for p in [self.copy, self.receipt]:
            alias = self.target / 'alias'
            os.link(p, alias)
            self.reject('CONFLICT')
            alias.unlink()

    def test_existing_receipt_sha_mismatch(self):
        self.run_import()
        receipt = json.loads(self.receipt.read_text())
        receipt['sha256'] = '0' * 64
        self.receipt.write_text(json.dumps(receipt))
        before = self.snapshot()
        self.reject('CONFLICT')
        self.assertEqual(before, self.snapshot())

    def test_partial_bundle_not_repaired(self):
        self.inbox.mkdir(mode=0o700)
        self.target.mkdir(mode=0o700)
        self.reject('CONFLICT')
        self.assertEqual(list(self.target.iterdir()), [])

    def test_crash_partial_write_no_overwrite(self):
        original = os.write
        calls = 0

        def broken(fd, data):
            nonlocal calls
            calls += 1
            if calls == 1:
                return original(fd, data[:5])
            raise OSError('synthetic crash')

        with patch.object(ingest.os, 'write', side_effect=broken), self.assertRaises(OSError):
            self.run_import()
        before = self.copy.read_bytes()
        self.reject('CONFLICT')
        self.assertEqual(before, self.copy.read_bytes())
        self.assertFalse(self.receipt.exists())

    def test_copy_sha_verification(self):
        original = ingest.read_file

        def corrupt(parent, name, limit, private=False):
            value = original(parent, name, limit, private)
            return value + b'corrupt' if private else value

        with patch.object(ingest, 'read_file', side_effect=corrupt):
            self.reject('SHA_MISMATCH')
        self.assertFalse(self.receipt.exists())

    def test_concurrent_create_only(self):
        def run(_):
            try:
                return self.run_import()
            except ingest.Rejected as exc:
                return str(exc)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(run, range(2)))
        self.assertEqual(results.count('IMPORTED'), 1)
        self.assertTrue(set(results) <= {'IMPORTED', 'ALREADY_IMPORTED', 'CONFLICT'})
        self.assertEqual(self.run_import(), 'ALREADY_IMPORTED')

    def test_exclusive_flags_and_fsync(self):
        with patch.object(ingest.os, 'open', wraps=os.open) as opened, patch.object(
                ingest.os, 'fsync', wraps=os.fsync) as synced:
            self.run_import()
        writes = [call for call in opened.call_args_list if call.args[1] & os.O_CREAT]
        self.assertEqual(len(writes), 2)
        for call in writes:
            self.assertTrue(call.args[1] & os.O_EXCL)
            self.assertTrue(call.args[1] & os.O_NOFOLLOW)
        self.assertGreaterEqual(synced.call_count, 6)

    def test_no_network_or_writes_outside_target(self):
        sentinel = self.root / 'sentinel'
        sentinel.write_bytes(b'unchanged')
        before = self.snapshot()
        with patch.object(socket, 'socket', side_effect=AssertionError('network')), patch.object(
                socket, 'create_connection', side_effect=AssertionError('network')), patch.object(
                subprocess, 'Popen', side_effect=AssertionError('external program')):
            self.run_import()
        after = self.snapshot()
        for path, value in before.items():
            self.assertEqual(after[path], value)
        self.assertEqual(set(after) - set(before), {
            f'repo/local_results/manual_jpx_inbox/{DAY}/stq_20261016.pdf',
            f'repo/local_results/manual_jpx_inbox/{DAY}/receipt.json'})

    def test_no_pit_training_outcome_authorization(self):
        self.run_import()
        receipt = json.loads(self.receipt.read_text())
        self.assertEqual(len(receipt), 12)
        for key in ['historical_pit_available', 'training_authorized', 'official_outcome_admitted']:
            self.assertIs(receipt[key], False)
        self.assertEqual(receipt['provider_first_seen'], 'UNVERIFIED')
        self.assertEqual(receipt['origin'], 'USER_BROWSER_DOWNLOAD_UNVERIFIED')
        self.assertEqual(receipt['expected_source_url'],
                         'https://www.jpx.co.jp/automation/markets/statistics-equities/daily/'
                         'files/202610/stq_20261016.pdf')

    def test_cli_summary_only_and_no_path_arguments(self):
        for args in [['--day', DAY, '--url', 'SECRET'], ['--day', 'SECRET'],
                     ['--day', DAY, '--path', 'SECRET']]:
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(ingest.main(args), 1)
            self.assertNotIn('SECRET', out.getvalue())
            self.assertEqual(set(json.loads(out.getvalue())), {'status', 'target_day'})
        self.source.unlink()
        out = io.StringIO()
        with redirect_stdout(out):
            ingest.main(['--day', DAY, '--dry-run'])
        self.assertEqual(json.loads(out.getvalue()), {'status': 'MISSING_SOURCE', 'target_day': DAY})


class CoverValidationTests(unittest.TestCase):
    def verify_text(self, text):
        result = subprocess.CompletedProcess([], 0, stdout=text.encode())
        with patch.object(ingest.subprocess, 'run', return_value=result) as run:
            ingest.verify_pdf(PDF, date(2026, 10, 16))
        return run

    def test_cover_match_and_fixed_subprocess(self):
        run = self.verify_text('株 式 相 場 表\n2026 年 10 月 16 日')
        call = run.call_args
        self.assertEqual(call.args[0], ['/usr/bin/pdftotext', '-f', '1', '-l', '1', '-layout', '-', '-'])
        self.assertEqual(call.kwargs['input'], PDF)
        self.assertEqual(call.kwargs['timeout'], 10)
        self.assertIs(call.kwargs['stderr'], subprocess.DEVNULL)

    def test_cover_date_mismatch(self):
        with self.assertRaisesRegex(ingest.Rejected, 'DATE_MISMATCH'):
            self.verify_text('株式相場表 2026年10月15日')

    def test_cover_missing_title_or_date(self):
        for text in ['2026年10月16日', '株式相場表', '']:
            with self.assertRaisesRegex(ingest.Rejected, 'PDF_UNVERIFIED'):
                self.verify_text(text)

    def test_unavailable_timeout_or_failed_parser(self):
        for error in [FileNotFoundError(), subprocess.TimeoutExpired('pdftotext', 10),
                      subprocess.CalledProcessError(1, 'pdftotext')]:
            with patch.object(ingest.subprocess, 'run', side_effect=error):
                with self.assertRaisesRegex(ingest.Rejected, 'PDF_UNVERIFIED'):
                    ingest.verify_pdf(PDF, date(2026, 10, 16))


if __name__ == '__main__':
    unittest.main()
