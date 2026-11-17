"""Official-schema regressions, invented 2040 fixtures and stdlib only."""
from dataclasses import FrozenInstanceError, astuple, replace
from datetime import timedelta
import json
import unittest
from unittest.mock import patch

from test_tdnet_index_adapter import page, row
from test_tdnet_source_policy import T, proof
from tdnet_index_adapter import Record, assemble_synthetic_pages, page_digest
from tdnet_receipt_journal import ReceiptJournal
from tdnet_source_policy import Purpose, Scope, evaluate


def observed(**changes):
    return page({'data': [row(**changes)]})


def chain(first, second):
    return assemble_synthetic_pages((
        page({'data': [first], 'cursor': 'FAKE_NEXT'}),
        page({'data': [second]}, requested_token='FAKE_NEXT', requested_kind='cursor',
             synthetic_received_at=T + timedelta(minutes=1))))


class SchemaAlignmentTests(unittest.TestCase):
    def test_all_canonical_revision_strings(self):
        for number in range(1, 100):
            with self.subTest(number=number):
                self.assertEqual(observed(RevNo=str(number)).records[0].rev_no, str(number))

    def test_revision_one_boundary(self):
        self.assertEqual(observed(RevNo='1').records[0].rev_no, '1')

    def test_revision_99_boundary(self):
        self.assertEqual(observed(RevNo='99').records[0].rev_no, '99')

    def test_revision_integer_rejected(self):
        for value in (1, 99):
            with self.subTest(value=value), self.assertRaises(ValueError):
                observed(RevNo=value)

    def test_revision_boolean_rejected(self):
        for value in (True, False):
            with self.subTest(value=value), self.assertRaises(ValueError):
                observed(RevNo=value)

    def test_revision_out_of_range_rejected(self):
        for value in ('0', '100', '-1'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                observed(RevNo=value)

    def test_revision_noncanonical_rejected(self):
        for value in ('01', ' 1', '1 ', '+1', '1.0', '1\n', '', None, 1.0, [], {}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                observed(RevNo=value)

    def test_revision_ascii_only(self):
        for value in ('１', '١', '1９'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                observed(RevNo=value)

    def test_null_status_remains_unknown_at_any_version(self):
        for version in ('1', '2', '99'):
            record = observed(RevNo=version).records[0]
            self.assertEqual((record.correction_state, record.deletion_state), ('UNKNOWN', 'UNKNOWN'))

    def test_revision_reported_only(self):
        record = observed(DiscStatus='revision', RevNo='2').records[0]
        self.assertEqual((record.correction_state, record.deletion_state),
                         ('CORRECTION_REPORTED', 'UNKNOWN'))

    def test_delete_reported_only(self):
        record = observed(DiscStatus='delete').records[0]
        self.assertEqual((record.correction_state, record.deletion_state),
                         ('UNKNOWN', 'DELETION_REPORTED'))

    def test_invalid_status_rejected(self):
        for value in ('', 'null', 'Revision', 'deleted', 'revision\n', True, 1, [], {}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                observed(DiscStatus=value)

    def test_status_independent_of_revision_number(self):
        for status in (None, 'revision', 'delete'):
            for version in ('1', '99'):
                with self.subTest(status=status, version=version):
                    self.assertEqual(observed(DiscStatus=status, RevNo=version).records[0].rev_no, version)

    def test_direct_record_revision_validation(self):
        for value in (1, True, '0', '01', '100', '１'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                replace(page().records[0], rev_no=value)

    def test_direct_record_status_validation(self):
        for changes in ({'correction_state': 'CORRECTED'}, {'deletion_state': 'DELETED'},
                        {'correction_state': []}, {'deletion_state': None},
                        {'correction_state': 'CORRECTION_REPORTED', 'deletion_state': 'DELETION_REPORTED'}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                replace(page().records[0], **changes)

    def test_positional_constructor_compatible(self):
        old_args = astuple(page().records[0])[:-1]
        self.assertEqual(Record(*old_args).rev_no, '1')

    def test_status_records_read_only_tuple(self):
        result = observed(DiscStatus='delete')
        self.assertIs(type(result.records), tuple)
        for field, value in (('rev_no', '2'), ('deletion_state', 'UNKNOWN')):
            with self.subTest(field=field), self.assertRaises(FrozenInstanceError):
                setattr(result.records[0], field, value)
        with self.assertRaises(ValueError):
            replace(result, records=list(result.records))

    def test_new_revision_discno_preserved_without_link(self):
        result = chain(row(), row(DiscNo='20400000000002', DiscStatus='revision'))
        self.assertEqual([r.disc_no for r in result.observations], ['20400000000001', '20400000000002'])
        self.assertNotIn('CONFLICTING_DISCNO_OBSERVATIONS', result.reasons)
        self.assertFalse(hasattr(result.observations[1], 'corrects_disc_no'))
        self.assertEqual(result.observations[0].correction_state, 'UNKNOWN')

    def test_simultaneous_revision_and_new_base(self):
        result = page({'data': [row(DiscStatus='revision'), row(DiscNo='20400000000002')]})
        self.assertEqual([r.correction_state for r in result.records], ['CORRECTION_REPORTED', 'UNKNOWN'])
        self.assertEqual(len(assemble_synthetic_pages((result,)).observations), 2)

    def test_delete_kept_without_claiming_history(self):
        result = assemble_synthetic_pages((observed(DiscStatus='delete'),))
        self.assertEqual(len(result.observations), 1)
        self.assertEqual((result.coverage, result.status), ('UNKNOWN', 'HOLD'))
        self.assertEqual(result.observations[0].correction_state, 'UNKNOWN')
        self.assertFalse(hasattr(result.observations[0], 'deletion_history'))

    def test_version_change_same_discno_is_conflict_without_overwrite(self):
        result = chain(row(), row(RevNo='2'))
        self.assertEqual([r.rev_no for r in result.observations], ['1', '2'])
        self.assertIn('CONFLICTING_DISCNO_OBSERVATIONS', result.reasons)
        self.assertFalse(result.pagination_complete)

    def test_status_change_same_discno_is_conflict_without_overwrite(self):
        for status in ('revision', 'delete'):
            with self.subTest(status=status):
                result = chain(row(), row(DiscStatus=status))
                self.assertEqual(len(result.observations), 2)
                self.assertIn('CONFLICTING_DISCNO_OBSERVATIONS', result.reasons)

    def test_digest_includes_revision(self):
        self.assertNotEqual(page_digest(page()), page_digest(observed(RevNo='2')))

    def test_digest_includes_each_status(self):
        self.assertEqual(len({page_digest(observed(DiscStatus=s)) for s in (None, 'revision', 'delete')}), 3)

    def test_digest_is_deterministic(self):
        self.assertEqual(page_digest(observed(RevNo='99', DiscStatus='delete')),
                         page_digest(observed(RevNo='99', DiscStatus='delete')))

    def test_direct_page_receipt_validation_with_status(self):
        with self.assertRaises(ValueError):
            replace(observed(DiscStatus='revision'), recorded_at=T + timedelta(seconds=1))

    def test_revision_exact_and_future_lock_excluded(self):
        lock = T.replace(hour=12)
        for status in ('revision', 'delete'):
            for offset in (0, 1):
                record = page({'data': [row(DiscStatus=status)]},
                              synthetic_received_at=lock + timedelta(seconds=offset)).records[0]
                self.assertFalse(record.before_lock(lock))

    def test_delayed_revision_never_backdated(self):
        receipt = T + timedelta(days=1)
        record = page({'data': [row(DiscStatus='revision')]}, synthetic_received_at=receipt).records[0]
        self.assertEqual((record.first_seen_at, record.available_at, record.recorded_at), (receipt,) * 3)
        self.assertFalse(record.before_lock(T.replace(hour=12)))

    def test_journal_manual_backdating_rejected(self):
        with self.assertRaises(ValueError):
            ReceiptJournal().record_synthetic(observed(DiscStatus='delete'),
                                              synthetic_recorded_at=T - timedelta(seconds=1), evidence=proof())

    def test_local_journal_clock_still_locally_acquired(self):
        with patch('tdnet_receipt_journal.datetime') as clock:
            clock.now.return_value = T - timedelta(seconds=1)
            with self.assertRaises(ValueError):
                ReceiptJournal().record_local(observed(DiscStatus='revision'), evidence=proof())
            from datetime import timezone
            clock.now.assert_called_once_with(timezone.utc)

    def test_both_pagination_kinds_never_prove_coverage(self):
        for kind in ('cursor', 'pagination_key'):
            first = page({'data': [row(DiscStatus='revision')], kind: 'FAKE_NEXT'})
            second = page({'data': [row(DiscNo='20400000000002', DiscStatus='delete')]},
                          requested_token='FAKE_NEXT', requested_kind=kind)
            result = assemble_synthetic_pages((first, second))
            self.assertTrue(result.pagination_complete)
            self.assertEqual((result.coverage, result.status), ('UNKNOWN', 'HOLD'))
            self.assertIn('CONTINUOUS_COVERAGE_UNPROVEN', result.reasons)

    def test_license_external_ai_not_implied_by_addon(self):
        decision = evaluate(proof(), at=T, scope=Scope.EXTERNAL_MODEL)
        self.assertFalse(decision.allowed)
        self.assertIn('EXTERNAL_MODEL_UNVERIFIED', decision.reasons)

    def test_nonprivate_use_denied_even_external_flag(self):
        for purpose in (Purpose.ACADEMIC, Purpose.COMMERCIAL):
            self.assertFalse(evaluate(proof(external_model_permission=True), at=T,
                                      purpose=purpose, scope=Scope.EXTERNAL_MODEL).allowed)

    def test_status_does_not_bypass_rights(self):
        for status in (None, 'revision', 'delete'):
            with self.subTest(status=status), self.assertRaises(PermissionError):
                page({'data': [row(DiscStatus=status)]}, evidence=None)

    def test_journal_status_and_version_affect_hash_without_raw_text(self):
        hashes = []
        for changes in ({}, {'RevNo': '2'}, {'DiscStatus': 'revision'}, {'DiscStatus': 'delete'}):
            with ReceiptJournal() as journal:
                receipt = journal.record_synthetic(observed(**changes), synthetic_recorded_at=T, evidence=proof())
                hashes.append(receipt['page_hash'])
                persisted = json.dumps(journal.receipts, ensure_ascii=False)
                for text in ('架空株式会社', '架空開示:', '20400000000001', 'Z000A'):
                    self.assertNotIn(text, persisted)
        self.assertEqual(len(set(hashes)), 4)

    def test_discno_synthetic_prefix_and_length_remain_strict(self):
        for value in ('20390000000001', '20410000000001', '2040000000001',
                      '204000000000001', '2040０００００００００１'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                observed(DiscNo=value)
        self.assertEqual(observed().records[0].disc_no, '20400000000001')

    def test_synthetic_flow_no_network(self):
        with patch('socket.socket', side_effect=AssertionError('NO_NETWORK')):
            result = assemble_synthetic_pages((observed(DiscStatus='revision', RevNo='99'),))
            with ReceiptJournal() as journal:
                journal.record_synthetic(observed(DiscStatus='delete'), synthetic_recorded_at=T, evidence=proof())
            self.assertEqual(result.status, 'HOLD')


if __name__ == '__main__':
    unittest.main()
