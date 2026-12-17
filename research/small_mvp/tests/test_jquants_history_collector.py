"""Synthetic-only acquisition tests: no real credentials or market files."""
import copy
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from research.small_mvp import jquants_history_collector as c
from research.small_mvp.jquants_v2_preview import preview

DATES = ['2024-01-04', '2024-01-05']
ROW = dict(Code='12340', Date=DATES[0], O=100, H=110, L=90, C=105,
           Vo=1000, AdjFactor=1, ExRT=None, AdjO=999)
SOURCE = dict(response_body_sha256='a'*64, retrieved_at='2026-10-23T00:00:00+00:00')


class FakeClient:
    def __init__(self, pages):
        self.pages = iter(pages)
        self.calls = []

    def _page(self, params):
        self.calls.append(params)
        return next(self.pages), dict(SOURCE)


def full_page():
    return {'data': [dict(ROW), dict(ROW, Date=DATES[1])]}


class HistoryTests(unittest.TestCase):
    def fetch(self, pages):
        return c.fetch_code(FakeClient(pages), '12340', DATES[0], DATES[-1], DATES)

    def test_paging_raw_fields_and_null(self):
        client = FakeClient([{'data': [ROW], 'pagination_key': 'synthetic-page'},
                             {'data': [dict(ROW, Date=DATES[1])]}])
        rows, sources = c.fetch_code(client, '12340', *DATES, DATES)
        self.assertEqual(set(rows[0]), set(c.FIELDS))
        self.assertIsNone(rows[0]['ExRT'])
        self.assertEqual(len(sources), 2)
        self.assertEqual(client.calls, [dict(code='12340', **{'from': DATES[0], 'to': DATES[1]}),
                                      dict(code='12340', **{'from': DATES[0], 'to': DATES[1]},
                                           pagination_key='synthetic-page')])

    def test_bad_rows_fail_closed(self):
        for rows in ([ROW, ROW], [dict(ROW, Date=DATES[1]), ROW],
                     [dict(ROW, Code='56780')], [dict(ROW, Date='2024-01-03')],
                     [dict(ROW, O=None)], [dict(ROW, H=99)], [ROW], [],
                     [ROW, ROW, ROW]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                self.fetch([{'data': rows}])
        row = dict(ROW)
        del row['ExRT']
        with self.assertRaises(ValueError):
            self.fetch([{'data': [row]}])

    def test_loop_and_page_limit_and_transport_error(self):
        pages = [{'data': [ROW], 'pagination_key': 'loop'},
                 {'data': [dict(ROW, Date=DATES[1])], 'pagination_key': 'loop'}]
        with self.assertRaisesRegex(c.CollectionError, 'PAGE_LOOP'):
            self.fetch(pages)
        with patch.object(c, 'MAX_PAGES', 1), self.assertRaisesRegex(c.CollectionError, 'PAGE_LIMIT'):
            self.fetch(pages)
        client = FakeClient([])
        with self.assertRaises(StopIteration):
            c.fetch_code(client, '12340', *DATES, DATES)

    def test_limits(self):
        for codes, dates, rpm in [(['12340']*2, DATES, 4),
                                  ([f'{i:04}0' for i in range(16)], DATES, 4),
                                  (['12340'], list(reversed(DATES)), 4),
                                  (['12340'], DATES, 5), (['12340'], [], 4)]:
            with self.assertRaises(ValueError):
                c.validate(codes, *DATES, dates, rpm)
        with self.assertRaises(ValueError):
            c.validate(['12340'], '2020-01-01', '2024-01-05', DATES)

    def test_dry_run_cannot_read_credentials_or_connect(self):
        with patch('builtins.open', side_effect=AssertionError('file access')), \
                patch('socket.socket', side_effect=AssertionError('network')), \
                patch.object(c, 'collect', side_effect=AssertionError('execution')), \
                redirect_stdout(io.StringIO()) as out:
            status = c.main(['--name', 'synthetic', '--codes', '12340', '--from', DATES[0],
                             '--to', DATES[1], '--sessions', ','.join(DATES)])
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(out.getvalue())['status'], 'DRY_RUN')

    def test_private_atomic_save_and_duplicate_refusal(self):
        with tempfile.TemporaryDirectory() as temporary, \
                patch.object(c, 'BASE', Path(temporary)/'local_results'), \
                patch.object(c, '_ignored', return_value=True):
            summary = c.collect('synthetic', ['12340'], *DATES, DATES,
                                client_factory=lambda: FakeClient([full_page()]))
            target = c.BASE/'jquants_history_synthetic'
            meta = json.loads((target/'manifest.json').read_text())
            for flag in ('rights_verified', 'pit_verified', 'forward_eligible', 'live_forward_eligible'):
                self.assertIs(meta[flag], False)
            self.assertEqual(summary['missing_count'], 0)
            self.assertEqual(target.stat().st_mode & 0o777, 0o700)
            self.assertEqual((target/'12340.json').stat().st_mode & 0o777, 0o600)
            self.assertEqual(set(json.loads((target/'12340.json').read_text())[0]), set(c.FIELDS))
            with self.assertRaisesRegex(c.CollectionError, 'OUTPUT_ALREADY_EXISTS'):
                c.collect('synthetic', ['12340'], *DATES, DATES,
                          client_factory=lambda: self.fail('must not fetch'))
            # Raw null never supplies independent event evidence.
            diagnostic = preview([ROW], allowed_tickers={'12340'}, evidence={})
            self.assertIn('EXRT_UNCONFIRMED', diagnostic['reason_codes'])

    def test_failure_cleanup_and_sanitized_output(self):
        with tempfile.TemporaryDirectory() as temporary, \
                patch.object(c, 'BASE', Path(temporary)/'local_results'), \
                patch.object(c, '_ignored', return_value=True):
            with patch.object(c, '_write_new', side_effect=OSError('synthetic secret')):
                with self.assertRaises(OSError):
                    c.collect('failure', ['12340'], *DATES, DATES,
                              client_factory=lambda: FakeClient([full_page()]))
            self.assertEqual(list(c.BASE.iterdir()), [])
        with patch.object(c, 'collect', side_effect=RuntimeError('synthetic secret body')), \
                redirect_stdout(io.StringIO()) as out:
            status = c.main(['--execute', '--name', 'synthetic', '--codes', '12340',
                             '--from', DATES[0], '--to', DATES[1], '--sessions', ','.join(DATES)])
        self.assertEqual(status, 1)
        self.assertNotIn('secret', out.getvalue())

    def test_ignored_symlink_and_single_process_lock(self):
        import fcntl
        import os
        with tempfile.TemporaryDirectory() as temporary, \
                patch.object(c, 'BASE', Path(temporary)/'local_results'):
            with patch.object(c, '_ignored', return_value=False), self.assertRaises(c.CollectionError):
                c.collect('unsafe', ['12340'], *DATES, DATES)
            c.BASE.mkdir()
            fd = os.open(c.BASE, os.O_RDONLY | os.O_DIRECTORY)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with patch.object(c, '_ignored', return_value=True), self.assertRaises(BlockingIOError):
                    c.collect('locked', ['12340'], *DATES, DATES)
            finally:
                os.close(fd)
            c.BASE.rmdir()
            c.BASE.symlink_to(Path(temporary))
            with self.assertRaises(c.CollectionError):
                c.collect('unsafe', ['12340'], *DATES, DATES)
