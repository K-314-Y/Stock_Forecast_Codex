"""All fixtures invented, 2040 only. Never query a provider."""
from dataclasses import FrozenInstanceError, replace
from datetime import timedelta
import hashlib
import unittest
from unittest.mock import patch

from test_tdnet_source_policy import T, proof
from tdnet_index_adapter import (Conditions, assemble_synthetic_pages,
                                 parse_synthetic_page, page_digest)


def row(**changes):
    value = dict(DiscNo='20400000000001', Code='Z000A', Name='架空株式会社',
                 DiscDate='2040-04-02', DiscTime='15:30', Title='架空開示:FAKE_ONE',
                 DiscStatus=None, RevNo='1', DiscItems=['001'], Docs=['g', 's', 'x'])
    value.update(changes)
    return value


def page(payload=None, **changes):
    args = dict(conditions=Conditions(date='2040-04-02'), synthetic_received_at=T,
                evidence=proof())
    args.update(changes)
    return parse_synthetic_page({'data': [row()]} if payload is None else payload, **args)


class AdapterTests(unittest.TestCase):
    def test_defaults_hold(self):
        with self.assertRaises(PermissionError):
            page(evidence=None)

    def test_valid_fake_metadata(self):
        record = page().records[0]
        self.assertEqual(record.code, 'Z000A')
        self.assertEqual(record.first_seen_at, T)
        self.assertEqual(record.available_at, T)
        self.assertEqual(record.recorded_at, T)

    def test_jquants_v2_current_wire_number_one_is_normalized_synthetic_only(self):
        current = page({'data': [row(RevNo=1)]}, source_contract='JQUANTS_V2_CURRENT')
        self.assertEqual(current.source_contract, 'JQUANTS_V2_CURRENT')
        self.assertEqual(current.records[0].rev_no, '1')  # Internal fake-only normalization
        self.assertEqual(current.records[0].correction_state, 'UNKNOWN')
        self.assertEqual(current.records[0].deletion_state, 'UNKNOWN')
        self.assertEqual(current.records[0].first_seen_at, T)  # Local fake receipt, not provider PIT

    def test_jquants_v2_never_conjures_revision_history(self):
        for changes in ({'RevNo': '1'}, {'RevNo': 2}, {'RevNo': 0},
                        {'RevNo': True}, {'RevNo': 1.0}, {'RevNo': None},
                        {'DiscStatus': 'revision', 'RevNo': 1},
                        {'DiscStatus': 'delete', 'RevNo': 1}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                page({'data': [row(**changes)]}, source_contract='JQUANTS_V2_CURRENT')

    def test_jquants_profile_cannot_leak_into_legacy_fake_revision(self):
        legacy = page({'data': [row(RevNo='2', DiscStatus='revision')]})
        self.assertEqual(legacy.source_contract, 'SYNTHETIC_GENERIC')
        self.assertEqual(legacy.records[0].correction_state, 'CORRECTION_REPORTED')
        with self.assertRaises(ValueError):
            page({'data': [row(RevNo='2', DiscStatus='revision')]},
                 source_contract='JQUANTS_V2_CURRENT')

    def test_page_fingerprint_binds_source_contract(self):
        generic = page()
        strict = page({'data': [row(RevNo=1)]}, source_contract='JQUANTS_V2_CURRENT')
        self.assertNotEqual(page_digest(generic), page_digest(strict))
        self.assertEqual(generic.records, strict.records)

    def test_mixed_source_contract_pages_rejected(self):
        first = page({'data': [], 'pagination_key': 'FAKE_NEXT'})
        second = page({'data': [row(RevNo=1)]}, source_contract='JQUANTS_V2_CURRENT',
                      requested_token='FAKE_NEXT', requested_kind='pagination_key')
        result = assemble_synthetic_pages((first, second))
        self.assertIn('SOURCE_CONTRACT_CHANGED', result.reasons)
        self.assertEqual((result.pagination_complete, result.coverage, result.status),
                         (False, 'UNKNOWN', 'HOLD'))

    def test_invalid_source_contract_rejected_before_provider_access(self):
        for value in ('UNKNOWN', 'JPX_PAID', None, True, 1, [], {}):
            with self.subTest(value=str(value)), self.assertRaises(ValueError):
                page(source_contract=value)
        valid = page()
        with self.assertRaises(ValueError):
            replace(valid, source_contract='PRODUCTION_VERIFIED')

    def test_no_raw_text_retained(self):
        result = page()
        self.assertNotIn('架空株式会社', repr(result))
        self.assertNotIn('架空開示', repr(result))
        self.assertEqual(result.records[0].name_digest,
                         hashlib.sha256('架空株式会社'.encode()).hexdigest())

    def test_fake_name_required(self):
        with self.assertRaises(ValueError):
            page({'data': [row(Name='SYNTHETIC_UNAPPROVED_NAME')]})

    def test_fake_letter_code_required(self):
        with self.assertRaises(ValueError):
            page({'data': [row(Code='00000')]})

    def test_strict_title_fixture(self):
        with self.assertRaises(ValueError):
            page({'data': [row(Title='UNAPPROVED_FAKE_TEXT')]})

    def test_invalid_date(self):
        with self.assertRaises(ValueError):
            page({'data': [row(DiscDate='2040-02-30')]})

    def test_invalid_time(self):
        for bad in ('24:00', '15:60', '5:30', '15:30:00', None):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                page({'data': [row(DiscTime=bad)]})

    def test_invalid_discno(self):
        with self.assertRaises(ValueError):
            page({'data': [row(DiscNo='FAKE')]})

    def test_revno_one_not_correction_proof(self):
        record = page().records[0]
        self.assertEqual(record.correction_state, 'UNKNOWN')
        self.assertEqual(record.deletion_state, 'UNKNOWN')

    def test_new_file_revision_distinct_discno(self):
        result = page({'data': [row(), row(DiscNo='20400000000002')]})
        self.assertEqual(len(result.records), 2)
        self.assertEqual(result.records[0].title_digest, result.records[1].title_digest)
        self.assertNotEqual(result.records[0].disc_no, result.records[1].disc_no)

    def test_duplicate_same_discno_rejected(self):
        with self.assertRaises(ValueError):
            page({'data': [row(), row()]})

    def test_status_and_revision_fail_closed(self):
        for changes in ({'DiscStatus': 'FAKE_DELETED'}, {'RevNo': 1}, {'RevNo': '100'}, {'RevNo': True}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                page({'data': [row(**changes)]})

    def test_docs_validation(self):
        for docs in ('g', ['pdf'], ['g', 'g'], [1], {'g': True}):
            with self.subTest(docs=docs), self.assertRaises(ValueError):
                page({'data': [row(Docs=docs)]})

    def test_empty_docs_allowed(self):
        self.assertEqual(page({'data': [row(Docs=[])]}).records[0].docs, ())

    def test_items_validation(self):
        for items in ('001', [1], ['001', '001'], ['BAD'], [{}]):
            with self.subTest(items=items), self.assertRaises(ValueError):
                page({'data': [row(DiscItems=items)]})

    def test_hostile_unknown_fields(self):
        with self.assertRaises(ValueError):
            page({'data': [row(secret='SYNTHETIC_FAKE_SECRET')]})
        with self.assertRaises(ValueError):
            page({'data': [], 'transport': 'SYNTHETIC_FAKE_TRANSPORT'})

    def test_missing_fields(self):
        data = row()
        del data['Title']
        with self.assertRaises(ValueError):
            page({'data': [data]})

    def test_page_shapes(self):
        for payload in ([], {'data': {}}, {}, {'data': [], 'cursor': 'a', 'pagination_key': 'b'}):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                page(payload)

    def test_token_validation(self):
        for value in ('', '\n', 1, 'x'*257):
            with self.subTest(value=value), self.assertRaises(ValueError):
                page({'data': [], 'cursor': value})

    def test_null_token_is_terminal(self):
        self.assertIsNone(page({'data': [], 'cursor': None}).next_token)

    def test_request_pair_required(self):
        with self.assertRaises(ValueError):
            page(requested_token='FAKE_NEXT')

    def test_conditions_require_selector(self):
        with self.assertRaises(ValueError):
            Conditions()

    def test_conditions_ranges(self):
        with self.assertRaises(ValueError):
            Conditions(code='Z000A', from_date='2040-04-03', to_date='2040-04-02')
        with self.assertRaises(ValueError):
            Conditions(date='2040-04-02', from_date='2040-04-02')
        self.assertEqual(page(conditions=Conditions(code='Z000A', from_date='2040-04-01',
                                                    to_date='2040-04-03')).records[0].code, 'Z000A')

    def test_record_conditions_checked(self):
        with self.assertRaises(ValueError):
            page(conditions=Conditions(code='Z000B'))

    def test_1530_inclusive_and_receipt(self):
        received = T.replace(hour=6, minute=30)
        record = page(synthetic_received_at=received).records[0]
        self.assertTrue(record.before_lock(T.replace(hour=12)))
        self.assertEqual(record.published_at, received)

    def test_exact_2100_excluded(self):
        lock = T.replace(hour=12)
        self.assertFalse(page(synthetic_received_at=lock).records[0].before_lock(lock))

    def test_after_2100_not_promoted(self):
        lock = T.replace(hour=12)
        self.assertFalse(page(synthetic_received_at=lock+timedelta(seconds=1)).records[0].before_lock(lock))

    def test_stale_historical_receipt_not_backdated(self):
        receipt = T+timedelta(days=30)
        record = page(synthetic_received_at=receipt).records[0]
        self.assertEqual(record.first_seen_at, receipt)
        self.assertFalse(record.before_lock(T.replace(hour=12)))

    def test_receipt_before_published_rejected(self):
        with self.assertRaises(ValueError):
            page(synthetic_received_at=T.replace(hour=6))

    def test_partial_pagination_unknown_hold(self):
        result = assemble_synthetic_pages((page({'data': [], 'cursor': 'FAKE_NEXT'}),))
        self.assertFalse(result.pagination_complete)
        self.assertEqual((result.coverage, result.status), ('UNKNOWN', 'HOLD'))

    def test_full_pages_preserve_each_receipt(self):
        first = page({'data': [row()], 'cursor': 'FAKE_NEXT'})
        second = page({'data': [row()]}, requested_token='FAKE_NEXT', requested_kind='cursor',
                      synthetic_received_at=T+timedelta(minutes=1))
        result = assemble_synthetic_pages((first, second))
        self.assertTrue(result.pagination_complete)
        self.assertEqual([r.first_seen_at for r in result.observations], [T, T+timedelta(minutes=1)])
        self.assertEqual(result.coverage, 'UNKNOWN')

    def test_pagination_key_supported(self):
        first = page({'data': [], 'pagination_key': 'FAKE_NEXT'})
        second = page({'data': []}, requested_token='FAKE_NEXT', requested_kind='pagination_key')
        self.assertTrue(assemble_synthetic_pages((first, second)).pagination_complete)

    def test_missing_middle_page_hold(self):
        first = page({'data': [], 'cursor': 'FAKE_NEXT'})
        second = page({'data': []}, requested_token='FAKE_OTHER', requested_kind='cursor')
        self.assertIn('MISSING_OR_MISMATCHED_PAGE', assemble_synthetic_pages((first, second)).reasons)

    def test_missing_first_page_hold(self):
        result = assemble_synthetic_pages((page(requested_token='FAKE_NEXT', requested_kind='cursor'),))
        self.assertIn('MISSING_INITIAL_PAGE', result.reasons)

    def test_cursor_loop_hold(self):
        first = page({'data': [], 'cursor': 'FAKE_NEXT'})
        second = page({'data': [], 'cursor': 'FAKE_NEXT'}, requested_token='FAKE_NEXT', requested_kind='cursor')
        self.assertIn('CURSOR_LOOP', assemble_synthetic_pages((first, second)).reasons)

    def test_conflicting_same_discno_not_overwritten(self):
        first = page({'data': [row()], 'cursor': 'FAKE_NEXT'})
        second = page({'data': [row(Title='架空開示:FAKE_CHANGED')]},
                      requested_token='FAKE_NEXT', requested_kind='cursor')
        result = assemble_synthetic_pages((first, second))
        self.assertEqual(len(result.observations), 2)
        self.assertIn('CONFLICTING_DISCNO_OBSERVATIONS', result.reasons)

    def test_zero_records_never_news_absence(self):
        result = assemble_synthetic_pages((page({'data': []}),))
        self.assertEqual((result.coverage, result.status), ('UNKNOWN', 'HOLD'))
        self.assertEqual(assemble_synthetic_pages(()).status, 'HOLD')

    def test_immutable_and_defensive_copy(self):
        raw = row()
        result = page({'data': [raw]})
        raw['Docs'].clear()
        self.assertEqual(result.records[0].docs, ('g', 's', 'x'))
        with self.assertRaises(FrozenInstanceError):
            result.records[0].code = 'Z000B'

    def test_direct_record_constructor_stays_fake_only(self):
        record = page().records[0]
        for changes in ({'code': '00000'}, {'name_digest': 'FAKE'},
                        {'docs': ['g']}, {'disc_items': ['001']},
                        {'correction_state': 'NOT_CORRECTED'},
                        {'deletion_state': 'NOT_DELETED'}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                replace(record, **changes)

    def test_direct_page_constructor_stays_immutable(self):
        original = page()
        with self.assertRaises(ValueError):
            replace(original, records=list(original.records))
        with self.assertRaises(ValueError):
            replace(original, recorded_at=T+timedelta(seconds=1))

    def test_changed_conditions_hold(self):
        first = page({'data': [], 'cursor': 'FAKE_NEXT'})
        second = page({'data': []}, conditions=Conditions(code='Z000A'),
                      requested_token='FAKE_NEXT', requested_kind='cursor')
        self.assertIn('CONDITIONS_CHANGED', assemble_synthetic_pages((first, second)).reasons)

    def test_nonmonotonic_pages_hold(self):
        first = page({'data': [], 'cursor': 'FAKE_NEXT'}, synthetic_received_at=T+timedelta(minutes=1))
        second = page({'data': []}, requested_token='FAKE_NEXT', requested_kind='cursor')
        self.assertIn('NONMONOTONIC_RECEIPTS', assemble_synthetic_pages((first, second)).reasons)

    def test_token_kind_mismatch_hold(self):
        first = page({'data': [], 'cursor': 'FAKE_NEXT'})
        second = page({'data': []}, requested_token='FAKE_NEXT', requested_kind='pagination_key')
        self.assertIn('MISSING_OR_MISMATCHED_PAGE', assemble_synthetic_pages((first, second)).reasons)

    def test_token_not_in_page_digest(self):
        self.assertEqual(page_digest(page({'data': [], 'cursor': 'FAKE_ONE'})),
                         page_digest(page({'data': [], 'cursor': 'FAKE_TWO'})))

    def test_page_digest_changes_with_receipt(self):
        self.assertNotEqual(page_digest(page()),
                            page_digest(page(synthetic_received_at=T+timedelta(seconds=1))))

    def test_non_2100_lock_rejected(self):
        with self.assertRaises(ValueError):
            page().records[0].before_lock(T)

    def test_non_synthetic_receipt_year_rejected(self):
        with self.assertRaises(ValueError):
            page(synthetic_received_at=T.replace(year=2041))

    def test_no_network_calls(self):
        with patch('socket.socket', side_effect=AssertionError('NO_NETWORK')):
            self.assertEqual(len(page_digest(page())), 64)


if __name__ == '__main__':
    unittest.main()


class OfficialRangePairRegression(unittest.TestCase):
    def test_range_from_without_to_denied(self):
        with self.assertRaisesRegex(ValueError, 'PAIRED_DATE_RANGE_REQUIRED'):
            Conditions(code='Z000A', from_date='2040-04-01')

    def test_range_to_without_from_denied(self):
        with self.assertRaisesRegex(ValueError, 'PAIRED_DATE_RANGE_REQUIRED'):
            Conditions(code='Z000A', to_date='2040-04-03')
