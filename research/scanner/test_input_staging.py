"""Synthetic Raw transport tests only. Never run Scanner or acquire market data."""
import contextlib
import hashlib
import io
import json
import os
import shlex
import shutil
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from research.scanner.forward_shadow import input_staging as s

TARGET, SOURCE = '2026-10-19', '2026-10-16'


class InputStagingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.producer = self.root / 'producer'
        self.receiver = self.root / 'receiver'
        self.package = s.build(s.FIXTURE, TARGET, SOURCE, 'SYNTHETIC_TEST_ONLY',
                               fixture=True, inputs=self.producer)
        self.csv = self.package / f'raw_ohlcv_{SOURCE}.csv'

    def manifest(self, **updates):
        p = self.package / 'manifest.json'
        m = json.loads(p.read_text())
        m.update(updates)
        p.write_bytes(s.json_bytes(m))

    def csv_change(self, old, new, reseal=True):
        data = self.csv.read_bytes().replace(old.encode(), new.encode())
        self.csv.write_bytes(data)
        if reseal:
            self.manifest(csv_sha256=s.digest(data))
            (self.package / 'sha256.txt').write_bytes(f'{s.digest(data)}  {self.csv.name}\n'.encode())

    def fails(self, reason, status='INVALID'):
        with self.assertRaises(s.InvalidPackage) as caught:
            s.stage(self.package, inputs=self.receiver)
        self.assertEqual(caught.exception.reason, reason)
        self.assertEqual(caught.exception.status, status)
        self.assertFalse(any(self.receiver.rglob('validation.json')))

    def test_valid_package_and_linux_create_only_staging(self):
        m, _ = s.validate(self.package)
        destination, receipt = s.stage(self.package, inputs=self.receiver)
        self.assertEqual(m['row_count'], 3)
        self.assertEqual(destination, self.receiver / 'fixtures' / TARGET)
        self.assertEqual(receipt['status'], 'VALID')
        self.assertEqual(self.csv.read_bytes(), (destination / self.csv.name).read_bytes())
        self.assertEqual((self.package / 'manifest.json').read_bytes(),
                         (destination / 'manifest.json').read_bytes())
        s.validate(destination, staged=True)
        self.assertFalse((self.receiver / 'raw').exists())

    def test_csv_tamper_is_invalid_transfer(self):
        self.csv_change('100,110', '101,110', reseal=False)
        self.fails('CSV_HASH_MISMATCH', 'INVALID_TRANSFER')

    def test_row_count_mismatch(self):
        self.manifest(row_count=4)
        self.fails('ROW_COUNT_MISMATCH')

    def test_duplicate_code(self):
        self.csv_change('8306,', '7203,')
        self.fails('DUPLICATE_CODE')

    def test_date_mismatch(self):
        self.csv_change('7203,2026-10-16', '7203,2026-10-15')
        self.fails('DATE_MISMATCH')

    def test_missing_required_column(self):
        self.csv_change('Open,', 'NotOpen,')
        self.fails('MISSING_REQUIRED_COLUMN')

    def test_high_below_low(self):
        self.csv_change('100,110,90', '100,80,90')
        self.fails('HIGH_BELOW_LOW')

    def test_duplicate_placement_preserves_all_existing_bytes(self):
        destination, _ = s.stage(self.package, inputs=self.receiver)
        before = {p.name: p.read_bytes() for p in destination.iterdir()}
        with self.assertRaises(FileExistsError):
            s.stage(self.package, inputs=self.receiver)
        self.assertEqual(before, {p.name: p.read_bytes() for p in destination.iterdir()})

    def test_concurrent_placement_has_exactly_one_winner(self):
        def attempt(_):
            try:
                s.stage(self.package, inputs=self.receiver)
                return 'VALID'
            except FileExistsError:
                return 'DUPLICATE'
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(attempt, range(2)), ['VALID', 'DUPLICATE'])
        s.validate(self.receiver / 'fixtures' / TARGET, staged=True)

    def test_duplicate_build_never_overwrites(self):
        before = self.csv.read_bytes()
        with self.assertRaises(FileExistsError):
            s.build(s.FIXTURE, TARGET, SOURCE, 'SYNTHETIC_TEST_ONLY', True, self.producer)
        self.assertEqual(before, self.csv.read_bytes())

    def test_timestamps_are_matching_aware_jst_utc(self):
        m, _ = s.validate(self.package)
        s.check_times(m['created_at_jst'], m['created_at_utc'])
        self.assertTrue(m['created_at_jst'].endswith('+09:00'))
        self.assertTrue(m['created_at_utc'].endswith('Z'))

    def test_naive_timestamp_rejected(self):
        self.manifest(created_at_utc='2026-10-17T00:00:00')
        self.fails('TIMESTAMP_MUST_BE_MATCHING_AWARE_JST_UTC')

    def test_timestamp_instant_mismatch_rejected(self):
        self.manifest(created_at_jst='2026-10-19T07:45:12+09:00',
                      created_at_utc='2026-10-18T22:45:13Z')
        self.fails('TIMESTAMP_MUST_BE_MATCHING_AWARE_JST_UTC')

    def test_target_must_follow_source(self):
        self.manifest(target_session=SOURCE)
        self.fails('TARGET_NOT_AFTER_SOURCE')

    def test_missing_csv(self):
        self.csv.unlink()
        self.fails('PACKAGE_FILES')

    def test_missing_manifest(self):
        (self.package / 'manifest.json').unlink()
        self.fails('MISSING_FILE')

    def test_zero_byte_csv(self):
        self.csv.write_bytes(b'')
        self.fails('EMPTY_FILE')

    def test_header_only_csv(self):
        data = self.csv.read_bytes().splitlines(keepends=True)[0]
        self.csv.write_bytes(data)
        self.manifest(csv_sha256=s.digest(data))
        (self.package / 'sha256.txt').write_bytes(f'{s.digest(data)}  {self.csv.name}\n'.encode())
        self.fails('EMPTY_CSV')

    def test_nonnumeric_and_nonfinite_ohlc(self):
        original = self.csv.read_bytes()
        for value in ('oops', 'NaN', 'Infinity', ''):
            with self.subTest(value=value):
                self.csv.write_bytes(original)
                self.csv_change('100,110', value + ',110')
                with self.assertRaises(s.InvalidPackage):
                    s.stage(self.package, inputs=self.receiver)

    def test_volume_nonnumeric_negative_and_nonfinite(self):
        original = self.csv.read_bytes()
        for value in ('oops', '-1', 'NaN', 'Infinity'):
            with self.subTest(value=value):
                self.csv.write_bytes(original)
                self.csv_change('105,10,', '105,' + value + ',')
                with self.assertRaises(s.InvalidPackage):
                    s.stage(self.package, inputs=self.receiver)

    def test_zero_volume_is_retained_without_imputation(self):
        self.csv_change('105,10,', '105,0,')
        s.stage(self.package, inputs=self.receiver)

    def test_sha256_txt_tamper(self):
        (self.package / 'sha256.txt').write_bytes(b'0' * 64 + b'  wrong.csv\n')
        self.fails('CHECKSUM_FILE_MISMATCH', 'INVALID_TRANSFER')

    def test_no_unexpected_manifest_keys_or_credentials(self):
        self.manifest(password='TEST_STRING_NOT_A_CREDENTIAL')
        self.fails('MANIFEST_FIELDS')

    def test_csv_filename_path_traversal(self):
        self.manifest(csv_filename='../../other.csv')
        self.fails('CSV_FILENAME')

    def test_manifest_false_valid_status_rejected(self):
        self.manifest(transfer_status='VALID')
        self.fails('TRANSFER_STATUS')

    def test_malformed_manifest_types_fail_closed(self):
        original = (self.package / 'manifest.json').read_bytes()
        for key, value in (('transfer_status', []), ('data_kind', {}),
                           ('row_count', True), ('source', []), ('csv_sha256', None)):
            with self.subTest(key=key):
                (self.package / 'manifest.json').write_bytes(original)
                self.manifest(**{key: value})
                with self.assertRaises(s.InvalidPackage):
                    s.validate(self.package)

    def test_duplicate_json_keys_rejected(self):
        p = self.package / 'manifest.json'
        p.write_bytes(p.read_bytes().replace(b'{', b'{"row_count": 3,', 1))
        self.fails('INVALID_JSON')

    def test_symlink_package_and_destination_rejected(self):
        link = self.root / 'link'
        link.symlink_to(self.package, target_is_directory=True)
        with self.assertRaisesRegex(s.InvalidPackage, 'SYMLINK'):
            s.stage(link, inputs=self.receiver)
        self.receiver.mkdir()
        (self.receiver / 'fixtures').symlink_to(self.producer, target_is_directory=True)
        with self.assertRaisesRegex(s.InvalidPackage, 'SYMLINK'):
            s.stage(self.package, inputs=self.receiver)

    def test_partial_staging_never_valid_and_retry_fails_closed(self):
        original = s.write_new
        def interrupted(path, data):
            if path.name == 'sha256.txt':
                raise OSError('synthetic disk failure')
            return original(path, data)
        with patch.object(s, 'write_new', side_effect=interrupted):
            with self.assertRaises(OSError):
                s.stage(self.package, inputs=self.receiver)
        self.assertFalse(any(self.receiver.rglob('validation.json')))
        with self.assertRaises(FileExistsError):
            s.stage(self.package, inputs=self.receiver)

    def test_staged_receipt_required_and_tamper_detected(self):
        destination, _ = s.stage(self.package, inputs=self.receiver)
        p = destination / 'validation.json'
        p.chmod(0o644)
        receipt = json.loads(p.read_text())
        receipt['csv_sha256'] = '0' * 64
        p.write_bytes(s.json_bytes(receipt))
        with self.assertRaisesRegex(s.InvalidPackage, 'INVALID_RECEIPT'):
            s.validate(destination, staged=True)

    def test_optional_columns_may_be_absent_or_blank(self):
        for header, row in (
            ('Code,Date,Open,High,Low,Close,Volume', '7203,2026-10-16,1,2,1,2,0'),
            ('Code,Date,Open,High,Low,Close,Volume,TradingValue,Source',
             '7203,2026-10-16,1,2,1,2,0,,'),
        ):
            with self.subTest(header=header):
                self.assertEqual(s.csv_rows((header + '\n' + row + '\n').encode(), SOURCE,
                                            'SYNTHETIC_TEST_ONLY', 'TEST_FIXTURE'), 1)

    def test_fixture_cannot_be_staged_as_raw(self):
        with self.assertRaisesRegex(s.InvalidPackage, 'FIXTURE_CANNOT_BE_RAW'):
            s.build(s.FIXTURE, TARGET, SOURCE, 'SYNTHETIC_TEST_ONLY', False, self.receiver)
        self.manifest(data_kind='RAW')
        self.fails('FIXTURE_CANNOT_BE_RAW')

    def test_receive_directory_is_create_only(self):
        token = 'a' * 32
        p = s.prepare_receive(token, inputs=self.receiver)
        self.assertEqual(p, self.receiver / 'incoming' / token)
        with self.assertRaises(FileExistsError):
            s.prepare_receive(token, inputs=self.receiver)
        with self.assertRaises(s.InvalidPackage):
            s.prepare_receive('../escape', inputs=self.receiver)

    def test_lf_crlf_bom_preserved_and_hash_matches_sha256sum(self):
        # Byte-for-byte hashing contract used on both OSs; no actual Windows runtime implied.
        for label, data in (
            ('lf', s.FIXTURE.read_bytes()),
            ('crlf', s.FIXTURE.read_bytes().replace(b'\n', b'\r\n')),
            ('bom', b'\xef\xbb\xbf' + s.FIXTURE.read_bytes().replace(b'\n', b'\r\n')),
        ):
            with self.subTest(label=label):
                csv = self.root / (label + '.csv')
                csv.write_bytes(data)
                with patch.object(s.platform, 'system', return_value='Windows'):
                    p = s.build(csv, TARGET, SOURCE, 'SYNTHETIC_TEST_ONLY', True, self.root / label)
                m, _ = s.validate(p)
                independent = subprocess.run(['sha256sum', str(p / self.csv.name)],
                                             capture_output=True, check=True).stdout.decode().split()[0]
                destination, r = s.stage(p, inputs=self.root / ('linux-' + label))
                self.assertEqual(independent, hashlib.sha256(data).hexdigest())
                self.assertEqual(m['csv_sha256'], r['csv_sha256'])
                self.assertEqual(m['csv_sha256'], independent)
                self.assertEqual((destination / self.csv.name).read_bytes(), data)
                self.assertEqual(m['producer_os'], 'Windows')

    def transfer_args(self):
        return dict(host='existing-ssh-alias', remote_repo='/repo path/株価', timeout=1)

    def test_transfer_timeout_keeps_raw_marks_failed_and_redacts(self):
        before = {p.name: p.read_bytes() for p in self.package.iterdir()}
        with patch.object(s.subprocess, 'run', side_effect=subprocess.TimeoutExpired(
                ['ssh'], 1, stderr=b'SENSITIVE_DIAGNOSTIC')):
            with self.assertRaises(s.InvalidPackage) as caught:
                s.transfer(self.package, **self.transfer_args())
        self.assertEqual(caught.exception.status, 'TRANSFER_FAILED')
        self.assertNotIn('SENSITIVE', str(caught.exception))
        self.assertEqual(self.csv.read_bytes(), before[self.csv.name])
        self.assertEqual((self.package / 'sha256.txt').read_bytes(), before['sha256.txt'])
        m, _ = s.validate(self.package)
        self.assertEqual(m['transfer_status'], 'TRANSFER_FAILED')
        original = json.loads(before['manifest.json'])
        self.assertEqual(m['created_at_jst'], original['created_at_jst'])
        self.assertFalse((self.package / '.transfer.lock').exists())

    def test_connection_permission_offline_and_missing_executable_retain_csv(self):
        before = self.csv.read_bytes()
        scenarios = [subprocess.CompletedProcess(['ssh'], 255, b'', b'PRIVATE_DIAGNOSTIC'),
                     subprocess.CompletedProcess(['scp'], 1, b'', b'Permission denied'),
                     FileNotFoundError('ssh unavailable')]
        for scenario in scenarios:
            with self.subTest(scenario=type(scenario).__name__):
                kwargs = {'side_effect': scenario} if isinstance(scenario, Exception) else {'return_value': scenario}
                with patch.object(s.subprocess, 'run', **kwargs):
                    with self.assertRaises(s.InvalidPackage):
                        s.transfer(self.package, **self.transfer_args())
                m, _ = s.validate(self.package)
                self.assertEqual(m['transfer_status'], 'TRANSFER_FAILED')
                self.assertEqual(self.csv.read_bytes(), before)

    def test_missing_configuration_marks_transfer_failed(self):
        with self.assertRaises(s.InvalidPackage):
            s.transfer(self.package, None, None)
        self.assertEqual(s.validate(self.package)[0]['transfer_status'], 'TRANSFER_FAILED')

    def test_transfer_retries_same_csv_over_simulated_ssh_scp_receiver(self):
        # A deterministic network substitute executes real receiver validation/copy;
        # this is an integration test of the protocol, not a claim of real SSH.
        before = self.csv.read_bytes()
        calls = []
        def transport(args, **kwargs):
            calls.append(args)
            self.assertNotIn('shell', kwargs)
            if args[0] == 'ssh':
                words = shlex.split(args[-1])
                self.assertEqual(words[:3], ['cd', '/repo path/株価', '&&'])
                command = words[6:]
                with patch.object(s, 'INPUTS', self.receiver), contextlib.redirect_stdout(io.StringIO()) as output:
                    code = s.main(command)
                return subprocess.CompletedProcess(args, code, output.getvalue().encode(), b'')
            destination = self.receiver / 'incoming' / args[-1].rstrip('/').rsplit('/', 1)[-1]
            for name in args[-4:-1]:
                shutil.copyfile(name, destination / Path(name).name)
            return subprocess.CompletedProcess(args, 0, b'', b'')
        # Failed send first, followed by successful retry.
        with patch.object(s.subprocess, 'run', side_effect=subprocess.TimeoutExpired(['ssh'], 1)):
            with self.assertRaises(s.InvalidPackage):
                s.transfer(self.package, **self.transfer_args())
        with patch.object(s.subprocess, 'run', side_effect=transport):
            result = s.transfer(self.package, **self.transfer_args())
        self.assertEqual(result['status'], 'VALID')
        self.assertEqual(s.validate(self.package)[0]['transfer_status'], 'TRANSFERRED')
        self.assertEqual(self.csv.read_bytes(), before)
        s.validate(self.receiver / 'fixtures' / TARGET, staged=True)
        self.assertEqual(len(calls), 3)
        for call in calls:
            self.assertIn('BatchMode=yes', call)
            self.assertIn('StrictHostKeyChecking=yes', call)
            self.assertIn('UpdateHostKeys=no', call)
            if call[0] == 'scp':
                self.assertIn('-s', call)
        # Duplicate remote staging must fail, leaving both local CSV and receipt untouched.
        previous = (self.receiver / 'fixtures' / TARGET / 'validation.json').read_bytes()
        with patch.object(s.subprocess, 'run', side_effect=transport):
            with self.assertRaises(s.InvalidPackage):
                s.transfer(self.package, **self.transfer_args())
        self.assertEqual(previous, (self.receiver / 'fixtures' / TARGET / 'validation.json').read_bytes())
        self.assertEqual(self.csv.read_bytes(), before)

    def test_scp_corruption_rejected_by_receiver_without_valid_staging(self):
        before = self.csv.read_bytes()
        def transport(args, **kwargs):
            if args[0] == 'ssh':
                with patch.object(s, 'INPUTS', self.receiver), contextlib.redirect_stdout(io.StringIO()) as output:
                    code = s.main(shlex.split(args[-1])[6:])
                return subprocess.CompletedProcess(args, code, output.getvalue().encode(), b'')
            destination = self.receiver / 'incoming' / args[-1].rstrip('/').rsplit('/', 1)[-1]
            for name in args[-4:-1]:
                shutil.copyfile(name, destination / Path(name).name)
            raw = destination / self.csv.name
            raw.write_bytes(raw.read_bytes() + b'CORRUPTED_IN_TRANSIT')
            return subprocess.CompletedProcess(args, 0, b'', b'')
        with patch.object(s.subprocess, 'run', side_effect=transport):
            with self.assertRaises(s.InvalidPackage) as caught:
                s.transfer(self.package, **self.transfer_args())
        self.assertEqual(caught.exception.status, 'TRANSFER_FAILED')
        self.assertFalse(any(self.receiver.rglob('validation.json')))
        self.assertEqual(s.validate(self.package)[0]['transfer_status'], 'TRANSFER_FAILED')
        self.assertEqual(before, self.csv.read_bytes())

    def test_missing_receipt_after_payload_publication_fails_closed(self):
        with patch.object(s, 'atomic_new', side_effect=OSError('synthetic receipt disk failure')):
            with self.assertRaises(OSError):
                s.stage(self.package, inputs=self.receiver)
        destination = self.receiver / 'fixtures' / TARGET
        self.assertTrue((destination / self.csv.name).is_file())
        self.assertFalse((destination / 'validation.json').exists())
        with self.assertRaises(s.InvalidPackage):
            s.validate(destination, staged=True)
        with self.assertRaises(FileExistsError):
            s.stage(self.package, inputs=self.receiver)

    def test_remote_command_quotes_paths_and_shell_characters(self):
        repo = "/repo space/株価'$(no-execution)"
        python = '.venv path/bin/python'
        command = s.remote_command(repo, python, ['receive-init', '--token', 'a' * 32])
        self.assertEqual(shlex.split(command),
                         ['cd', repo, '&&', python, '-m', s.MODULE, 'receive-init', '--token', 'a' * 32])

    def test_wrong_remote_receipt_keeps_source(self):
        before = self.csv.read_bytes()
        with patch.object(s, 'run_command', side_effect=[b'{"status":"READY"}', b'', b'{"status":"VALID"}']):
            with self.assertRaises(s.InvalidPackage):
                s.transfer(self.package, **self.transfer_args())
        self.assertEqual(s.validate(self.package)[0]['transfer_status'], 'TRANSFER_FAILED')
        self.assertEqual(before, self.csv.read_bytes())

    def test_active_transfer_lock_never_overwritten(self):
        (self.package / '.transfer.lock').write_bytes(b'active\n')
        with self.assertRaises(s.InvalidPackage):
            s.transfer(self.package, **self.transfer_args())
        self.assertEqual((self.package / '.transfer.lock').read_bytes(), b'active\n')

    def test_cli_invalid_hash_reports_invalid_transfer(self):
        self.csv_change('100,110', '101,110', reseal=False)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            code = s.main(['stage', '--package', str(self.package)])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(output.getvalue())['status'], 'INVALID_TRANSFER')


if __name__ == '__main__':
    unittest.main()
