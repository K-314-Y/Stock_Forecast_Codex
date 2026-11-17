"""Temporary-path, synthetic-only receipt and integrity tests."""
from datetime import timedelta
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_tdnet_source_policy import T, proof
from test_tdnet_index_adapter import page
from tdnet_index_adapter import assemble_synthetic_pages
from tdnet_receipt_journal import ReceiptJournal, ZERO
from tdnet_source_policy import Purpose


class JournalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='tdnet_fake_', dir='/tmp')
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'fake_receipts.jsonl'

    def append(self, journal, *, stamp=T, evidence=None):
        return journal.record_synthetic(page(), synthetic_recorded_at=stamp,
                                        evidence=proof() if evidence is None else evidence)

    def saved(self):
        with ReceiptJournal(self.path) as journal:
            self.append(journal)
            self.append(journal, stamp=T+timedelta(minutes=1))
            return journal.head

    def test_default_memory_no_file(self):
        journal = ReceiptJournal()
        self.append(journal)
        self.assertFalse(self.path.exists())
        self.assertEqual(len(journal.receipts), 1)

    def test_default_rights_hold(self):
        with self.assertRaises(PermissionError):
            ReceiptJournal().record_synthetic(page(), synthetic_recorded_at=T)

    def test_separate_storage_rights(self):
        with self.assertRaises(PermissionError):
            self.append(ReceiptJournal(), evidence=proof(storage_permission=False))

    def test_academic_denied(self):
        with self.assertRaises(PermissionError):
            ReceiptJournal().record_synthetic(page(), synthetic_recorded_at=T,
                                              evidence=proof(), purpose=Purpose.ACADEMIC)

    def test_valid_chained_reload_and_append(self):
        head = self.saved()
        with ReceiptJournal(self.path, resume=True, expected_head=head, expected_count=2) as journal:
            self.assertEqual(journal.receipts[1]['previous_hash'], journal.receipts[0]['hash'])
            self.append(journal, stamp=T+timedelta(minutes=2))
        with ReceiptJournal(self.path, resume=True, expected_count=3) as journal:
            self.assertEqual(len(journal.receipts), 3)

    def test_no_overwrite_unexpected_existing_file(self):
        self.path.write_bytes(b'SYNTHETIC_UNEXPECTED_FILE')
        before = self.path.read_bytes()
        with self.assertRaises(FileExistsError):
            ReceiptJournal(self.path)
        self.assertEqual(self.path.read_bytes(), before)

    def test_existing_empty_resume_rejected(self):
        self.path.touch()
        with self.assertRaises(ValueError):
            ReceiptJournal(self.path, resume=True)

    def test_missing_resume_not_created(self):
        with self.assertRaises(FileNotFoundError):
            ReceiptJournal(self.path, resume=True)
        self.assertFalse(self.path.exists())

    def test_file_symlink_rejected(self):
        target = Path(self.temp.name) / 'fake_target'
        target.write_bytes(b'FAKE')
        self.path.symlink_to(target)
        with self.assertRaises(OSError):
            ReceiptJournal(self.path, resume=True)
        self.assertEqual(target.read_bytes(), b'FAKE')

    def test_parent_symlink_rejected(self):
        parent = Path(self.temp.name) / 'fake_alias'
        parent.symlink_to(Path(self.temp.name), target_is_directory=True)
        with self.assertRaises(OSError):
            ReceiptJournal(parent / 'another_fake.jsonl')

    def test_hardlink_rejected(self):
        self.saved()
        os.link(self.path, Path(self.temp.name) / 'fake_link')
        with self.assertRaises(ValueError):
            ReceiptJournal(self.path, resume=True)

    def test_explicit_tmp_only(self):
        for destination in ('relative_fake.jsonl', '/fake_receipts.jsonl', '/tmp/../fake_receipts.jsonl'):
            with self.subTest(destination=destination), self.assertRaises(ValueError):
                ReceiptJournal(destination)

    def test_file_permissions(self):
        with ReceiptJournal(self.path):
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_nonmonotonic_rejected(self):
        journal = ReceiptJournal()
        self.append(journal, stamp=T+timedelta(minutes=2))
        with self.assertRaises(ValueError):
            self.append(journal, stamp=T+timedelta(minutes=1))
        self.assertEqual(len(journal.receipts), 1)

    def test_naive_clock_rejected(self):
        with self.assertRaises(ValueError):
            self.append(ReceiptJournal(), stamp=T.replace(tzinfo=None))

    def test_backdated_before_page_rejected(self):
        with self.assertRaises(ValueError):
            self.append(ReceiptJournal(), stamp=T-timedelta(seconds=1))

    def test_mutation_of_exposed_copy_isolated(self):
        journal = ReceiptJournal()
        result = self.append(journal)
        result['hash'] = ZERO
        journal.receipts[0]['source'] = 'FAKE_MUTATED'
        self.assertNotEqual(journal.head, ZERO)
        self.assertEqual(journal.receipts[0]['source'], 'TDNET_FAKE_ONLY')

    def test_no_raw_text_key_cursor_or_content(self):
        cursor = 'SYNTHETIC_FAKE_CURSOR_SENSITIVE'
        with ReceiptJournal(self.path) as journal:
            journal.record_synthetic(page({'data': [], 'cursor': cursor}),
                                     synthetic_recorded_at=T, evidence=proof())
            self.append(journal)
        blob = self.path.read_text()
        for value in (cursor, '架空株式会社', '架空開示', 'Title', 'Name', 'cursor',
                      'api_key', 'x-api-key', 'SYNTHETIC_FAKE_SECRET', 'Z000A', '20400000000001'):
            self.assertNotIn(value, blob)
        keys = set(json.loads(blob.splitlines()[0]))
        self.assertEqual(keys, {'sequence', 'previous_hash', 'source', 'schema', 'recorded_at',
                                'page_hash', 'record_count', 'receipt_id', 'hash'})

    def test_modified_digest_rejected(self):
        self.saved()
        blob = self.path.read_bytes().replace(b'"record_count":1', b'"record_count":9', 1)
        self.path.write_bytes(blob)
        with self.assertRaises(ValueError):
            ReceiptJournal(self.path, resume=True)

    def test_corrupt_json_rejected(self):
        self.saved()
        self.path.write_bytes(b'{not-json}\n')
        with self.assertRaises(ValueError):
            ReceiptJournal(self.path, resume=True)

    def test_truncated_final_line_rejected(self):
        self.saved()
        self.path.write_bytes(self.path.read_bytes()[:-1])
        with self.assertRaises(ValueError):
            ReceiptJournal(self.path, resume=True)

    def test_blank_line_rejected(self):
        self.saved()
        self.path.write_bytes(self.path.read_bytes()+b'\n')
        with self.assertRaises(ValueError):
            ReceiptJournal(self.path, resume=True)

    def test_invalid_utf8_rejected(self):
        self.path.write_bytes(b'\xff\n')
        with self.assertRaises(ValueError):
            ReceiptJournal(self.path, resume=True)

    def test_complete_tail_removal_needs_anchor(self):
        head = self.saved()
        self.path.write_bytes(self.path.read_bytes().splitlines(keepends=True)[0])
        # A valid prefix alone cannot disclose missing whole final receipts.
        with ReceiptJournal(self.path, resume=True) as journal:
            self.assertEqual(len(journal.receipts), 1)
        with self.assertRaises(ValueError):
            ReceiptJournal(self.path, resume=True, expected_head=head)
        with self.assertRaises(ValueError):
            ReceiptJournal(self.path, resume=True, expected_count=2)

    def test_reordered_lines_rejected(self):
        self.saved()
        self.path.write_bytes(b''.join(reversed(self.path.read_bytes().splitlines(keepends=True))))
        with self.assertRaises(ValueError):
            ReceiptJournal(self.path, resume=True)

    def test_duplicate_json_keys_rejected(self):
        self.saved()
        blob = self.path.read_bytes().replace(b'{', b'{"sequence":999,', 1)
        self.path.write_bytes(blob)
        with self.assertRaises(ValueError):
            ReceiptJournal(self.path, resume=True)

    def test_source_schema_and_clock_validated_after_rehash(self):
        self.saved()
        original = self.path.read_bytes()
        for key, value in (('source', 'FAKE_OTHER'), ('schema', 'FAKE_OTHER'),
                           ('recorded_at', '2040-04-02T07:00:00'), ('sequence', True),
                           ('record_count', True)):
            with self.subTest(key=key):
                row = json.loads(original.splitlines()[0])
                row[key] = value
                identity = {k: v for k, v in row.items() if k not in ('hash', 'receipt_id')}
                encode = lambda obj: json.dumps(obj, sort_keys=True, separators=(',', ':')).encode()
                row['receipt_id'] = hashlib.sha256(encode(identity)).hexdigest()
                row['hash'] = hashlib.sha256(encode({k: v for k, v in row.items() if k != 'hash'})).hexdigest()
                self.path.write_bytes(encode(row)+b'\n')
                with self.assertRaises(ValueError):
                    ReceiptJournal(self.path, resume=True)

    def test_concurrent_writer_requires_explicit_reload(self):
        self.saved()
        with ReceiptJournal(self.path, resume=True) as first, ReceiptJournal(self.path, resume=True) as second:
            self.append(first, stamp=T+timedelta(minutes=2))
            with self.assertRaises(ValueError):
                self.append(second, stamp=T+timedelta(minutes=3))

    def test_replaced_destination_detected(self):
        with ReceiptJournal(self.path) as journal:
            self.append(journal)
            self.path.rename(Path(self.temp.name) / 'fake_old')
            self.path.write_bytes(b'FAKE_REPLACEMENT')
            with self.assertRaises(ValueError):
                self.append(journal)

    def test_fsync_and_single_append_write(self):
        with ReceiptJournal(self.path) as journal:
            with patch('tdnet_receipt_journal.os.write', wraps=os.write) as write, \
                    patch('tdnet_receipt_journal.os.fsync', wraps=os.fsync) as sync:
                self.append(journal)
                self.assertEqual(write.call_count, 1)
                self.assertEqual(sync.call_count, 1)

    def test_short_write_leaves_rejected_partial_line(self):
        with ReceiptJournal(self.path) as journal:
            original_write = os.write
            def short(fd, blob):
                return original_write(fd, blob[:20])
            with patch('tdnet_receipt_journal.os.write', side_effect=short):
                with self.assertRaises(OSError):
                    self.append(journal)
            self.assertEqual(journal.receipts, ())
        with self.assertRaises(ValueError):
            ReceiptJournal(self.path, resume=True)

    def test_closed_journal_cannot_append(self):
        journal = ReceiptJournal(self.path)
        journal.close()
        with self.assertRaises(ValueError):
            self.append(journal)

    def test_real_entrypoint_uses_local_utc_clock(self):
        with patch('tdnet_receipt_journal.datetime') as clock:
            clock.now.return_value = T
            self.append(ReceiptJournal())
            journal = ReceiptJournal()
            journal.record_local(page(), evidence=proof())
            from datetime import timezone
            clock.now.assert_called_once_with(timezone.utc)

    def test_toy_end_to_end_no_network(self):
        with patch('socket.socket', side_effect=AssertionError('NO_NETWORK')):
            synthetic = page()
            assembly = assemble_synthetic_pages((synthetic,))
            with ReceiptJournal(self.path) as journal:
                receipt = journal.record_synthetic(synthetic, synthetic_recorded_at=T, evidence=proof())
                head = journal.head
            with ReceiptJournal(self.path, resume=True, expected_head=head, expected_count=1) as journal:
                self.assertEqual(journal.receipts[0], receipt)
            self.assertEqual((assembly.status, assembly.coverage), ('HOLD', 'UNKNOWN'))


if __name__ == '__main__':
    unittest.main()
