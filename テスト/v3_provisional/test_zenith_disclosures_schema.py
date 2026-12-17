"""Synthetic in-memory schema tests. No transport, keys or private receipts."""
import contextlib
import copy
import io
from pathlib import Path
import unittest
from unittest.mock import patch

import zenith_disclosures_schema as s


def sample():
    return dict(symbol='123A', docId='SYNTHETIC_DOCUMENT_ONLY',
                title='架空の会社：決算のお知らせ（訂正・更新）',
                announcedAt='2026-10-23 15:30:00', disclosureItems='UNKNOWN_SYNTHETIC_CODE',
                fileFormat='SYNTHETIC_FORMAT', pdfUrl='https://synthetic.invalid/only.pdf',
                officialUrl=None)


class SchemaTests(unittest.TestCase):
    def assert_outcome(self, rows, state='UNKNOWN'):
        expected = dict(documented_field_schema=state, coverage='UNKNOWN',
                        historical_first_seen='UNVERIFIABLE', correction_linkage='NOT_VERIFIED',
                        absence_inferred=False, pit_at_2100=False,
                        external_ai='NOT_FOR_EXTERNAL_AI', live_forecast='LIVE_FORECAST_NO_GO')
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            actual = s.documented_field_schema(rows)
        self.assertEqual(actual, expected)
        self.assertEqual(output.getvalue(), '')
        for name, value in expected.items():
            self.assertIs(type(actual[name]), type(value))
        return actual

    def test_eight_documented_fields_with_japanese_title(self):
        self.assertEqual(len(sample()), 8)
        self.assert_outcome([sample()], 'VALIDATED_DOCUMENTED_FIELDS')

    def test_no_pdf_null(self):
        self.assert_outcome([dict(sample(), pdfUrl=None)], 'VALIDATED_DOCUMENTED_FIELDS')

    def test_official_url_requires_null(self):
        for value in ('https://synthetic.invalid/official', '', False, 0, [], {}):
            with self.subTest(kind=type(value).__name__):
                self.assert_outcome([dict(sample(), officialUrl=value)])

    def test_every_missing_field(self):
        for name in sample():
            with self.subTest(field=name):
                row = sample()
                del row[name]
                self.assert_outcome([row])

    def test_extra_and_renamed_fields(self):
        for name in ('first_seen', 'availableAt', 'correctionOf', 'SYNTHETIC_EXTRA'):
            with self.subTest(field=name):
                self.assert_outcome([dict(sample(), **{name: 'SYNTHETIC_VALUE'})])
        row = sample()
        row['docID'] = row.pop('docId')
        self.assert_outcome([row])

    def test_scalar_types_exact(self):
        for name, _ in s.STRING_LIMITS:
            for value in (None, True, 1, 1.5, [], {}, b'SYNTHETIC'):
                if name == 'pdfUrl' and value is None:
                    continue
                with self.subTest(field=name, kind=type(value).__name__):
                    self.assert_outcome([dict(sample(), **{name: value})])

    def test_string_subclasses_rejected(self):
        class Text(str):
            pass
        for name, _ in s.STRING_LIMITS:
            with self.subTest(field=name):
                self.assert_outcome([dict(sample(), **{name: Text(sample()[name])})])
        row = sample()
        row[Text('docId')] = row.pop('docId')
        self.assert_outcome([row])

    def test_exact_list_and_dict_required(self):
        class Rows(list):
            def __len__(self):
                raise AssertionError('SUBCLASS_NOT_INSPECTED')
        class Row(dict):
            def __len__(self):
                raise AssertionError('SUBCLASS_NOT_INSPECTED')
        for rows in (None, {}, (), (sample(),), iter([sample()]), Rows([sample()]),
                     [Row(sample())], [None], [sample(), []]):
            self.assert_outcome(rows)

    def test_non_string_keys_rejected(self):
        row = sample()
        row[7] = row.pop('docId')
        self.assert_outcome([row])

    def test_empty_identifiers(self):
        for name in ('symbol', 'docId'):
            for value in ('', ' ', '\t\n', '    ', '\u3000'):
                with self.subTest(field=name):
                    self.assert_outcome([dict(sample(), **{name: value})])

    def test_symbol_documented_length_without_numeric_inference(self):
        for value in ('1', '123', '12345'):
            self.assert_outcome([dict(sample(), symbol=value)])
        self.assert_outcome([dict(sample(), symbol='AB12')], 'VALIDATED_DOCUMENTED_FIELDS')

    def test_local_character_ceilings(self):
        for name, maximum in s.STRING_LIMITS:
            with self.subTest(field=name):
                self.assert_outcome([dict(sample(), **{name: '字' * maximum})],
                                    'VALIDATED_DOCUMENTED_FIELDS')
                self.assert_outcome([dict(sample(), **{name: '字' * (maximum + 1)})])

    def test_empty_nonidentifiers_have_no_invented_requirement(self):
        row = sample()
        for name in ('title', 'announcedAt', 'disclosureItems', 'fileFormat', 'pdfUrl'):
            row[name] = ''
        self.assert_outcome([row], 'VALIDATED_DOCUMENTED_FIELDS')

    def test_empty_list_is_unknown_not_absence(self):
        self.assert_outcome([])

    def test_maximum_500_unique_rows(self):
        rows = [dict(sample(), docId='SYNTHETIC_' + str(i)) for i in range(500)]
        self.assert_outcome(rows, 'VALIDATED_DOCUMENTED_FIELDS')

    def test_over_500_rejected_before_rows_inspected(self):
        self.assert_outcome([None] * 501)
        rows = [dict(sample(), docId='SYNTHETIC_' + str(i)) for i in range(501)]
        self.assert_outcome(rows)

    def test_document_reuse_even_changed_symbol_and_title(self):
        self.assert_outcome([sample(), sample()])
        self.assert_outcome([sample(), dict(sample(), symbol='456B', title='別の架空タイトル')])

    def test_no_identity_tracking_across_calls(self):
        self.assert_outcome([sample()], 'VALIDATED_DOCUMENTED_FIELDS')
        self.assert_outcome([sample()], 'VALIDATED_DOCUMENTED_FIELDS')

    def test_any_invalid_row_fails_whole_sample(self):
        self.assert_outcome([sample(), {}])
        self.assert_outcome([{}, sample()])

    def test_announced_at_opaque_no_timezone_or_pit(self):
        for value in ('not a timestamp', '2026-10-23T01:00:00Z',
                      '2026-10-23T10:00:00+09:00', '2099-99-99', '昨日'):
            self.assert_outcome([dict(sample(), announcedAt=value)], 'VALIDATED_DOCUMENTED_FIELDS')

    def test_unknown_codes_formats_and_pdf_strings_are_opaque(self):
        row = dict(sample(), disclosureItems='未知;99999, revised?',
                   fileFormat='not a known enum', pdfUrl='opaque provider string')
        self.assert_outcome([row], 'VALIDATED_DOCUMENTED_FIELDS')

    def test_title_never_infers_correction_state(self):
        original = self.assert_outcome([sample()], 'VALIDATED_DOCUMENTED_FIELDS')
        for title in ('訂正のお知らせ', 'Revised / Correction', '通常のお知らせ'):
            self.assertEqual(original, self.assert_outcome(
                [dict(sample(), title=title)], 'VALIDATED_DOCUMENTED_FIELDS'))

    def test_no_payload_keys_values_hashes_or_mutation_in_output(self):
        rows = [sample()]
        before = copy.deepcopy(rows)
        first = self.assert_outcome(rows, 'VALIDATED_DOCUMENTED_FIELDS')
        self.assertEqual(rows, before)
        self.assertTrue(first.keys().isdisjoint(rows[0]))
        changed = dict(sample(), docId='ANOTHER_SYNTHETIC_ID', title='架空タイトル二',
                       pdfUrl='https://synthetic.invalid/second.pdf')
        self.assertEqual(first, self.assert_outcome([changed], 'VALIDATED_DOCUMENTED_FIELDS'))
        first['coverage'] = 'SYNTHETIC_MUTATION'
        self.assert_outcome(rows, 'VALIDATED_DOCUMENTED_FIELDS')

    def test_import_and_call_have_no_io_or_import_dependencies(self):
        # Read only this public code before the guard; never read keys/receipts.
        code = compile(Path(s.__file__).read_text(), s.__file__, 'exec')
        with contextlib.ExitStack() as stack:
            guards = [stack.enter_context(patch(target, side_effect=AssertionError('NO_IO')))
                      for target in ('builtins.open', 'builtins.__import__', 'builtins.print',
                                     'os.open', 'os.stat', 'os.listdir', 'os.getenv')]
            namespace = {}
            exec(code, namespace)
            result = namespace['documented_field_schema']([sample()])
            for guard in guards:
                guard.assert_not_called()
        self.assertEqual(result['documented_field_schema'], 'VALIDATED_DOCUMENTED_FIELDS')


if __name__ == '__main__':
    unittest.main()
