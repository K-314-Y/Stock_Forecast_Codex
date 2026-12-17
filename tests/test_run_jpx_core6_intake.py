"""Synthetic subprocess contracts; no browser, network, or production writes."""
import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts import run_jpx_core6_intake as runner

DAY = '2026-10-19'
PDF = dict(status='SUCCESS', target_day=DAY, browser_download='DOWNLOADED',
           **{'import': 'IMPORTED'}, bytes=1000, sha256='a' * 64)
CAPTURE = dict(status='CAPTURED', record_count=6, saved_count=1)
REPLAY = dict(status='ALREADY_CAPTURED', record_count=6, saved_count=0)


def response(value, code=0, stderr=''):
    return subprocess.CompletedProcess([], code,
        value if isinstance(value, str) else json.dumps(value), stderr)


class IntakeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = patch.object(runner, 'ROOT', Path(self.temp.name))
        self.root.start()
        self.addCleanup(self.root.stop)

    def invoke(self, outputs, args=None):
        stream = io.StringIO()
        with patch.object(runner.subprocess, 'run', side_effect=outputs) as run:
            with contextlib.redirect_stdout(stream):
                code = runner.main(['--day', DAY] if args is None else args)
        raw = stream.getvalue()
        self.assertLess(len(raw), 512)
        self.assertEqual(len(raw.splitlines()), 1)
        self.assertNotIn('SECRET', raw)
        result = json.loads(raw)
        self.assertEqual(set(result), {'status', 'day', 'pdf_state', 'candidate_state',
                                     'record_count', 'training_allowed', 'scoring_allowed'})
        self.assertIs(result['training_allowed'], False)
        self.assertIs(result['scoring_allowed'], False)
        self.assertEqual(list(Path(self.temp.name).iterdir()), [])
        return result, code, run

    def test_success_commands_and_timeouts(self):
        result, code, run = self.invoke([response(PDF), response(CAPTURE)])
        self.assertEqual((result['status'], result['record_count'], code), ('SUCCESS', 6, 0))
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args_list[0].args[0],
                         ['node', 'scripts/download_jpx_visible_chrome.cjs', '--day', DAY])
        self.assertEqual(run.call_args_list[1].args[0], [sys.executable, '-B', '-m',
                         'scripts.extract_jpx_core6_candidate_offline', '--day', DAY])
        for call, timeout in zip(run.call_args_list, (90, 50)):
            self.assertEqual(call.kwargs['timeout'], timeout)
            self.assertEqual(call.kwargs['cwd'], Path(self.temp.name))
            self.assertEqual(call.kwargs['env']['PYTHONDONTWRITEBYTECODE'], '1')

    def test_existing_inbox(self):
        result, code, run = self.invoke([response(dict(status='SKIPPED', target_day=DAY,
            reason='REVIEW_EXISTING_INBOX')), response(REPLAY)])
        self.assertEqual((result['candidate_state'], code, run.call_count), ('ALREADY_CAPTURED', 0, 2))

    def test_existing_canonical_never_extracts(self):
        result, code, run = self.invoke([response(dict(status='SKIPPED', target_day=DAY,
            reason='REVIEW_EXISTING_CANONICAL'))])
        self.assertEqual((result['status'], code, run.call_count), ('SKIPPED_EXISTING_CANONICAL', 0, 1))
        self.assertEqual(result['record_count'], 0)

    def test_already_imported(self):
        result, code, _ = self.invoke([response(dict(PDF, **{'import': 'ALREADY_IMPORTED'},
            browser_download='ALREADY_DOWNLOADED')), response(REPLAY)])
        self.assertEqual((result['pdf_state'], code), ('ALREADY_IMPORTED', 0))

    def assert_pdf_rejected(self, value):
        result, code, run = self.invoke([value])
        self.assertEqual((result['status'], code, run.call_count), ('FAILED_PDF', 1, 1))
        self.assertEqual(result['candidate_state'], 'NOT_RUN')

    def test_node_nonzero(self):
        self.assert_pdf_rejected(response(PDF, 1, 'SECRET'))

    def test_node_timeout(self):
        self.assert_pdf_rejected(subprocess.TimeoutExpired('SECRET', 90, output='SECRET'))

    def test_node_missing(self):
        self.assert_pdf_rejected(FileNotFoundError('SECRET'))

    def test_node_malformed_and_injection(self):
        for raw in ('SECRET', '{}\n{}', '[]', 'null', '{"status":NaN}',
                    '{"status":"SUCCESS","status":"SKIPPED"}', ' ' * 4097):
            with self.subTest(raw=raw[:30]):
                self.assert_pdf_rejected(response(raw))

    def test_wrong_day(self):
        self.assert_pdf_rejected(response(dict(PDF, target_day='2026-10-20')))

    def test_pdf_missing_or_extra_keys(self):
        self.assert_pdf_rejected(response(dict(PDF, secret='SECRET')))
        for key in PDF:
            value = dict(PDF)
            del value[key]
            self.assert_pdf_rejected(response(value))

    def test_pdf_types_ranges_and_status(self):
        for key, value in [('bytes', True), ('bytes', 99), ('bytes', 8388609),
                           ('bytes', 100.0), ('sha256', 'SECRET'), ('sha256', None),
                           ('status', 'FAILED'), ('import', 'UNKNOWN'),
                           ('browser_download', ['DOWNLOADED'])]:
            with self.subTest(key=key, value=value):
                self.assert_pdf_rejected(response(dict(PDF, **{key: value})))

    def test_unknown_skip(self):
        self.assert_pdf_rejected(response(dict(status='SKIPPED', target_day=DAY, reason='SECRET')))

    def test_unexpected_stderr(self):
        self.assert_pdf_rejected(response(PDF, stderr='SECRET'))

    def assert_candidate_rejected(self, value):
        result, code, run = self.invoke([response(PDF), value])
        self.assertEqual((result['status'], result['record_count'], code, run.call_count),
                         ('FAILED_CANDIDATE', 0, 1, 2))

    def test_extract_nonzero(self):
        self.assert_candidate_rejected(response(CAPTURE, 1, 'SECRET'))

    def test_extract_timeout(self):
        self.assert_candidate_rejected(subprocess.TimeoutExpired('SECRET', 50))

    def test_extract_missing(self):
        self.assert_candidate_rejected(FileNotFoundError('SECRET'))

    def test_extract_malformed_duplicate_stage(self):
        for value in ('SECRET', '{}{}', PDF,
                      '{"status":"CAPTURED","status":"CAPTURED","record_count":6,"saved_count":1}'):
            self.assert_candidate_rejected(response(value))

    def test_extract_contract(self):
        for key, value in [('status', 'DRY_RUN'), ('status', 'CONFLICT'),
                           ('record_count', 0), ('record_count', 7), ('record_count', 6.0),
                           ('saved_count', True), ('saved_count', 0), ('secret', 'SECRET'),
                           ('day', '2026-10-20')]:
            self.assert_candidate_rejected(response(dict(CAPTURE, **{key: value})))
        for key in CAPTURE:
            value = dict(CAPTURE)
            del value[key]
            self.assert_candidate_rejected(response(value))

    def test_invalid_dates_never_call_child(self):
        for day in ('2026-02-30', '2026-1-19', '0000-01-01', '2026-10-19\n',
                    '２０２６-10-19', 'SECRET' * 2000):
            result, code, run = self.invoke([], ['--day', day])
            self.assertEqual((result['status'], result['day'], code), ('FAILED_ARGUMENTS', None, 1))
            run.assert_not_called()

    def test_arguments_and_dry_run_never_call_child(self):
        for args in ([], ['--day'], ['--day', DAY, '--dry-run'],
                     ['--day', DAY, '--day', DAY], ['--da', DAY]):
            _, code, run = self.invoke([], args)
            self.assertEqual(code, 1)
            run.assert_not_called()


if __name__ == '__main__':
    unittest.main()
