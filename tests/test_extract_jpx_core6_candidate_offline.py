"""Synthetic-only fixtures; never touch production candidates or private runs."""
import contextlib
from datetime import date
import hashlib
import io
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

from scripts import extract_jpx_core6_candidate_offline as m

DAY = '2026-10-20'
HEADER = ('2026年10月20日 株式相場表 立会市場 普通取引\n'
          'Auction Trades Regular Way\n内国株式\nDomestic Stock\n'
          'Open High Low Close Open High Low Close Final special quote\n')
ROW = '{}  100 銘柄  100.00 110.00 90.00 105.00 106.00 120.00 95.00 115.00 － 1.00 100.0000 20.0 2000\n'
BODY = ''.join(ROW.format(t) for t in m.TICKERS)
TEXT = HEADER + BODY + '\fDomestic Preferred Stock\f' + ROW.format('1605')


class ParseTests(unittest.TestCase):
    def parse(self, text=TEXT):
        return m.parse_text(text, date.fromisoformat(DAY))

    def reject(self, text):
        with self.assertRaises(m.Rejected):
            self.parse(text)

    def test_six_and_aggregation(self):
        rows = self.parse()
        self.assertEqual([r['ticker'] for r in rows], list(m.TICKERS))
        self.assertEqual([rows[0][k] for k in ('open','high','low','close')], [100,120,90,115])
        self.assertEqual(rows[0]['corporate_action_status'], 'UNKNOWN')

    def test_later_market_ignored(self):
        self.assertEqual(len(self.parse(TEXT + BODY)), 6)

    def test_duplicate(self):
        self.reject(TEXT.replace(BODY, BODY + ROW.format('1605')))

    def test_missing(self):
        self.reject(TEXT.replace(ROW.format('9433'), ''))

    def test_missing_cell(self):
        self.reject(TEXT.replace('100.00', '－', 1))

    def test_annotation(self):
        self.reject(TEXT.replace('1605 ', '1605* ', 1))

    def test_unit(self):
        self.reject(TEXT.replace('100 銘柄', '1000 銘柄', 1))

    def test_extra_column(self):
        self.reject(TEXT.replace('100.00', '100.00 101.00', 1))

    def test_quote(self):
        self.reject(TEXT.replace('－', '100.00', 1))

    def test_bad_range(self):
        self.reject(TEXT.replace('90.00', '109.00', 1))

    def test_zero(self):
        self.reject(TEXT.replace('90.00', '0.00', 1))

    def test_nan(self):
        self.reject(TEXT.replace('100.00', 'NaN', 1))

    def test_day(self):
        self.reject(TEXT.replace('20日', '21日'))

    def test_section(self):
        self.reject(TEXT.replace('Auction Trades Regular Way', 'Other market'))

    def test_columns(self):
        self.reject(TEXT.replace('Open High Low Close', 'High Open Low Close', 1))

    def test_ambiguous_end_page(self):
        self.reject(TEXT.replace('\fDomestic Preferred Stock', '\f' + ROW.format('1605') + 'Domestic Preferred Stock'))

    def test_no_end(self):
        self.reject(HEADER + BODY)

    def test_text_cap(self):
        with patch.object(m, 'TEXT_CAP', 10):
            self.reject(TEXT)

    def test_comma_number(self):
        self.reject(TEXT.replace('100.00', '1,00.00', 1))


class CaptureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root/'local_results'/'manual_jpx_inbox'/DAY
        self.source.mkdir(parents=True, mode=0o700)
        self.source.parent.chmod(0o700)
        self.source.parent.parent.chmod(0o700)
        self.pdf = self.source/'stq_20261020.pdf'
        self.pdf.write_bytes(b'%PDF-1.5 synthetic')
        self.pdf.chmod(0o600)
        self.receipt = self.source/'receipt.json'
        self.update_receipt()
        self.output = self.root/'local_results'/'jpx_core6_candidates'/DAY/'candidate.json'
        p = patch.object(m, 'ROOT', self.root)
        p.start()
        self.addCleanup(p.stop)
        p = patch.object(m, 'pdf_text', return_value=TEXT)
        p.start()
        self.addCleanup(p.stop)

    def update_receipt(self):
        data = self.pdf.read_bytes()
        self.receipt.write_text(json.dumps(dict(source_session=DAY, bytes=len(data), sha256=hashlib.sha256(data).hexdigest())))
        self.receipt.chmod(0o600)

    def reject(self):
        with self.assertRaises((m.Rejected, OSError)):
            m.capture(DAY)

    def test_capture_and_idempotence(self):
        self.assertEqual(m.capture(DAY), 'CAPTURED')
        first = self.output.read_bytes()
        self.assertEqual(m.capture(DAY), 'ALREADY_CAPTURED')
        self.assertEqual(first, self.output.read_bytes())
        self.assertEqual(stat.S_IMODE(self.output.stat().st_mode), 0o600)
        for d in (self.output.parent, self.output.parent.parent):
            self.assertEqual(stat.S_IMODE(d.stat().st_mode), 0o700)
        value = json.loads(first)
        for k in ('training_allowed','scoring_allowed','PIT_verified'):
            self.assertIs(value[k], False)
        self.assertIsNone(value['source_publication_at'])

    def test_dry_run_no_creation(self):
        self.assertEqual(m.capture(DAY, True), 'DRY_RUN')
        self.assertFalse(self.output.parent.parent.exists())

    def test_hash_mismatch(self):
        self.pdf.write_bytes(b'%PDF-1.5 changed')
        self.reject()

    def test_receipt_size(self):
        value = json.loads(self.receipt.read_text())
        value['bytes'] += 1
        self.receipt.write_text(json.dumps(value))
        self.reject()

    def test_receipt_day(self):
        self.receipt.write_text(self.receipt.read_text().replace(DAY, '2026-10-21'))
        self.reject()

    def test_receipt_duplicate_keys(self):
        self.receipt.write_text('{"bytes":1,"bytes":2}')
        self.reject()

    def test_magic(self):
        self.pdf.write_bytes(b'not PDF')
        self.update_receipt()
        self.reject()

    def test_symlink(self):
        original = self.pdf.with_suffix('.source')
        self.pdf.rename(original)
        self.pdf.symlink_to(original)
        self.reject()

    def test_hardlink(self):
        os.link(self.pdf, self.pdf.with_suffix('.link'))
        self.reject()

    def test_receipt_symlink(self):
        original = self.receipt.with_suffix('.source')
        self.receipt.rename(original)
        self.receipt.symlink_to(original)
        self.reject()

    def test_unsafe_directory(self):
        self.source.chmod(0o777)
        self.reject()

    def test_unsafe_file(self):
        self.pdf.chmod(0o666)
        self.reject()

    def test_limit(self):
        with self.pdf.open('wb') as stream:
            stream.truncate(m.MAX_BYTES + 1)
        self.reject()

    def test_changed_source_conflict(self):
        m.capture(DAY)
        first = self.output.read_bytes()
        self.pdf.write_bytes(b'%PDF-1.5 different')
        self.update_receipt()
        with self.assertRaisesRegex(m.Rejected, '^CONFLICT$'):
            m.capture(DAY)
        self.assertEqual(first, self.output.read_bytes())

    def test_changed_output_conflict(self):
        m.capture(DAY)
        value = json.loads(self.output.read_text())
        value['training_allowed'] = True
        self.output.write_text(json.dumps(value))
        with self.assertRaisesRegex(m.Rejected, '^CONFLICT$'):
            m.capture(DAY)

    def test_partial_bundle(self):
        self.output.parent.mkdir(parents=True, mode=0o700)
        self.output.parent.parent.chmod(0o700)
        with self.assertRaisesRegex(m.Rejected, '^CONFLICT$'):
            m.capture(DAY)

    def test_output_symlink_directory(self):
        dest = self.root/'destination'
        dest.mkdir(mode=0o700)
        self.output.parent.parent.symlink_to(dest)
        self.reject()

    def test_exclusive_writer(self):
        m.capture(DAY)
        with m.open_root(self.output.parent) as fd:
            with self.assertRaises(FileExistsError):
                m.create_file(fd, 'candidate.json', b'overwrite')

    def test_stdout_fixed_no_prices(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(m.main(['--day', DAY, '--dry-run']), 0)
        self.assertEqual(json.loads(out.getvalue()), dict(status='DRY_RUN', record_count=6, saved_count=0))

    def test_invalid_day(self):
        with self.assertRaises(m.Rejected):
            m.capture('../2026-10-20')


class ProcessTests(unittest.TestCase):
    def test_timeout_kills(self):
        with patch.object(m, 'TIMEOUT', -1):
            with self.assertRaisesRegex(m.Rejected, 'TIMEOUT'):
                m.pdf_text(b'%PDF-1.5 synthetic')

    def test_invalid_pdf(self):
        with self.assertRaises(m.Rejected):
            m.pdf_text(b'%PDF-1.5 synthetic')


if __name__ == '__main__':
    unittest.main()
