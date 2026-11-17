"""Read-only synthetic rejection tests and four anchored local integrations."""
import sys
sys.dont_write_bytecode = True
from pathlib import Path
WORKSPACE = Path(__file__).absolute().parents[1]
sys.path.insert(0, str(WORKSPACE))
import copy
from datetime import date
import io
import json
import os
import socket
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from scripts import v9_jpx_one_session_research as s


class ResearchTests(unittest.TestCase):
    def setUp(self):
        self.day = s.DAYS[0]
        path = WORKSPACE / 'market_inputs/v7_jpx_legacy_daily' / self.day / 'candidate.json'
        self.candidate = json.loads(s.read_only(path))
        self.codes = self.candidate['fixed_pilot_codes']
        self.targets = [(i, c) for i, c in enumerate(self.codes, 1) if i not in (15, 17)]
        self.ticker = self.targets[0][1][:4]
        self.active = '10.00 12.00 9.00 11.00'
        self.tail = '  － － 10.00 100 1000'
        self.line = self.ticker + ' 100 SYNTHETIC  － － － － ' + self.active + self.tail
        header = ('株式相場表 立会市場普通取引 Auction Trades Regular Way 内国株式 Domestic Stock\n'
                  '2026年9月14日\nOpen High Low Close Open High Low Close Final special quote\n')
        lines = [self.line] + [c[:4] + ' 100 SYNTHETIC  ' + self.active + ' ' + self.active + self.tail
                               for _, c in self.targets[1:]]
        self.text = header + '\n'.join(lines) + '\nDomestic Preferred Stock'
        self.refresh()

    def refresh(self):
        records = s.pdf.parse_text(self.text, date.fromisoformat(self.day), self.targets)
        self.candidate['records'] = records
        held = [r for r in records if r['status'] == 'HELD']
        self.candidate['held_count'] = len(held)
        self.candidate['held'] = [dict(pilot_position=r['pilot_position'], reason=r['held_reason']) for r in held]

    def reject_line(self, line):
        with self.assertRaises(s.Rejected):
            s.one_session(line, self.ticker)

    def test_afternoon_copy_and_all_gates(self):
        original = copy.deepcopy(self.candidate)
        result = s.derive(self.day, self.candidate, self.text)
        self.assertEqual([result[k] for k in ('open','high','low','close')], [10,12,9,11])
        self.assertEqual(result['single_session'], 'afternoon')
        for key in ('training_allowed','scoring_allowed','preregistration_allowed','official_allowed',
                    'PIT_verified','rights_verified','corporate_action_verified'):
            self.assertIs(result[key], False)
        self.assertEqual(result['status'], 'RESEARCH_ONLY_ONE_SESSION_DERIVED')
        self.assertEqual(result['source_provenance'], 'LOCAL_HASH_MATCH_NOT_AUTHENTICATED')
        self.assertEqual(result['adjusted_price_status'], 'PENDING')
        self.assertEqual(result['guide_urls'], s.GUIDE_URLS)
        self.assertEqual(original, self.candidate)

    def test_morning_copy(self):
        values, session = s.one_session(self.line.replace('－ － － － '+self.active,
                                                        self.active+' － － － －'), self.ticker)
        self.assertEqual(session, 'morning')
        self.assertEqual(values['close'], 11)

    def test_partial_missing(self):
        self.reject_line(self.line.replace('－ － － －', '－ 10.00 － －', 1))

    def test_both_missing(self):
        self.reject_line(self.line.replace(self.active, '－ － － －'))

    def test_both_populated(self):
        self.reject_line(self.line.replace('－ － － －', self.active, 1))

    def test_invalid_numeric(self):
        for bad in ('0.00 12.00 0.00 11.00', 'nan 12.00 9.00 11.00',
                    '10.0 12.00 9.00 11.00', '10.00 8.00 9.00 11.00'):
            self.reject_line(self.line.replace(self.active, bad))

    def test_columns_and_quote(self):
        self.reject_line(self.line + ' 1')
        self.reject_line(self.line.replace(self.tail, '  1.00 － 10.00 100 1000'))

    def test_unit_and_ticker(self):
        self.reject_line(self.line.replace(' 100 ', ' 1000 '))
        self.reject_line('ZZZZ' + self.line[4:])

    def test_duplicate(self):
        with self.assertRaises(s.Rejected):
            s.derive(self.day, self.candidate, self.text.replace(self.line, self.line+'\n'+self.line))

    def test_wrong_pdf_day(self):
        with self.assertRaises(s.Rejected):
            s.derive(self.day, self.candidate, self.text.replace('9月14日', '9月15日'))

    def test_section(self):
        with self.assertRaises(s.Rejected):
            s.derive(self.day, self.candidate, self.text.replace('Domestic Stock', 'Other Market'))

    def test_candidate_metadata(self):
        for key, value in [('day', '2026-09-16'), ('training_allowed', True), ('held_count', 2),
                           ('source_publication_status', 'VERIFIED')]:
            candidate = copy.deepcopy(self.candidate)
            candidate[key] = value
            with self.assertRaises(s.Rejected):
                s.derive(self.day, candidate, self.text)

    def test_wrong_page_and_held_reason(self):
        for key, value in [('source_page', 2), ('held_reason', 'MISSING_ROW')]:
            candidate = copy.deepcopy(self.candidate)
            candidate['records'][0][key] = value
            with self.assertRaises(s.Rejected):
                s.derive(self.day, candidate, self.text)

    def test_regular_file_and_size_guards(self):
        for mode, size in ((0o010600, 10), (0o100600, s.LIMIT + 1), (0o100600, 0)):
            with patch.object(os, 'fstat', return_value=SimpleNamespace(st_mode=mode, st_size=size)):
                with self.assertRaises(s.Rejected):
                    s.read_only(s.SOURCES[self.day])

    def test_optional_D_marker(self):
        self.assertEqual(s.one_session(self.line.replace(' 100 ', ' D 100 ', 1), self.ticker)[1],
                         'afternoon')

    def test_whitelist(self):
        with patch.object(s, 'read_only', side_effect=AssertionError('unexpected IO')):
            with self.assertRaises(s.Rejected):
                s.audit_day('2026-09-29')

    def test_candidate_hash_rejects_altered_original(self):
        with patch.object(s, 'read_only', return_value=b'{}'):
            with self.assertRaises(s.Rejected):
                s.audit_day(self.day)

    def test_pdf_hash_rejected_before_parse(self):
        original = s.read_only(WORKSPACE / 'market_inputs/v7_jpx_legacy_daily' / self.day / 'candidate.json')
        with patch.object(s, 'read_only', side_effect=[original, b'%PDF-wrong']), \
             patch.object(s.pdf, 'pdf_text', side_effect=AssertionError('unexpected parse')):
            with self.assertRaises(s.Rejected):
                s.audit_day(self.day)

    def test_synthetic_pdf_text_fixture_and_no_writes(self):
        # Exercise actual audit IO boundaries with synthetic original PDF parsing.
        raw = b'%PDF-synthetic'
        self.candidate['source_sha256'] = s.sha(raw)
        self.candidate['source_bytes'] = len(raw)
        candidate = json.dumps(self.candidate).encode()
        with patch.dict(s.CANDIDATE_HASHES, {self.day: s.sha(candidate)}), \
             patch.object(s, 'read_only', side_effect=[candidate, raw, candidate, raw]), \
             patch.object(s.pdf, 'pdf_text', return_value=self.text), \
             patch('builtins.open', side_effect=AssertionError('write/IO')), \
             patch.object(os, 'mkdir', side_effect=AssertionError('mkdir')):
            self.assertEqual(s.audit_day(self.day)['single_session'], 'afternoon')

    def test_real_four_read_only_and_safe_output(self):
        # All open calls must be read-only, no file creation or output artifacts.
        original_open = os.open
        def guarded_open(path, flags, *args, **kwargs):
            if path != os.devnull:  # pdftotext discards stderr through the null device.
                self.assertFalse(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC))
                self.assertTrue(flags & os.O_NOFOLLOW or path == '/')
            return original_open(path, flags, *args, **kwargs)
        paths = [WORKSPACE / 'market_inputs/v7_jpx_legacy_daily' / d / 'candidate.json' for d in s.DAYS]
        paths += list(s.SOURCES.values())
        before = {p: s.sha(s.read_only(p)) for p in paths}
        stdout = io.StringIO()
        with patch.object(os, 'open', side_effect=guarded_open), \
             patch.object(os, 'mkdir', side_effect=AssertionError('mkdir')), \
             patch('sys.stdout', stdout), \
             patch.object(socket, 'socket', side_effect=AssertionError('network')), \
             patch.object(socket, 'create_connection', side_effect=AssertionError('network')):
            result = s.run()
        self.assertEqual(stdout.getvalue(), '')
        self.assertEqual(result['total'], 4)
        self.assertEqual([r['missing_session'] for r in result['days']],
                         ['morning', 'morning', 'morning', 'afternoon'])
        for row in result['days']:
            self.assertEqual(set(row), {'day','held_count','derived_research_candidate_count',
                                        'missing_session','unchanged_original_hashes'})
            self.assertTrue(row['unchanged_original_hashes'])
        self.assertEqual(before, {p: s.sha(s.read_only(p)) for p in paths})


if __name__ == '__main__':
    suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
    result = unittest.TestResult()
    suite.run(result)
    print(json.dumps(dict(tests=result.testsRun, failures=len(result.failures),
                          errors=len(result.errors), success=result.wasSuccessful())))
    raise SystemExit(not result.wasSuccessful())
