"""Artificial 2040 fixtures only; multiple daily receipts are future-design tests."""

from contextlib import ExitStack, redirect_stderr, redirect_stdout
from dataclasses import FrozenInstanceError, asdict
from datetime import datetime, timezone, tzinfo
import io
import json
import unittest
from unittest.mock import patch

import forward_observation_metrics as m
import zenith_disclosures_probe as probe


DAY = '2040-01-02'  # Monday; not a claim about Japanese market holidays.
NEXT = '2040-01-03'
NOW = datetime(2040, 1, 5, tzinfo=timezone.utc)
KEY_A = 'a' * 16
KEY_B = 'b' * 16


def fixture(*, day=DAY, docs=(1,), key=KEY_A, time='01:00:00', cache='MISS'):
    count = len(docs)
    result = dict(
        probe.POLICY, coverage='UNKNOWN', historical_first_seen='UNVERIFIABLE',
        absence_inferred=False, pit_at_2100=False, target_day=day, limit=5,
        planned_tokens=10, request_url=probe.BASE_URL + '?from=' + day + '&to=' + day + '&limit=5',
        status='VALIDATED_LIST_CONTAINER', observed_utc=day + 'T' + time + 'Z',
        provider_data_version='SYNTHETIC', provider_data_as_of=day + 'T00:00:00Z',
        quota_remaining=100, received_before_lock=True, opaque_count=count,
        sample_saturation=probe._sample_saturation(count, 5), cache_status=cache,
    )
    if count:
        result.update(
            documented_field_schema='VALIDATED_DOCUMENTED_FIELDS', row_hmac_key_id=key,
            forward_row_observations=[dict(doc_hmac_sha256=f'{doc:064x}',
                                           symbol_hmac_sha256='c' * 64,
                                           provider_announced_at='SYNTHETIC_OPAQUE')
                                      for doc in sorted(docs)],
        )
    return result


def encoded(payload):
    return json.dumps(payload).encode('utf-8')


def metrics(*payloads, expected=None, now=NOW):
    return m.aggregate_forward_observations(
        tuple((payload['target_day'], encoded(payload)) for payload in payloads),
        expected_days=[DAY] if expected is None else expected, now=now,
    )


class Hostile:
    def __repr__(self):
        raise AssertionError('OBJECT_REPR_CALLED')

    def __str__(self):
        raise AssertionError('OBJECT_STR_CALLED')

    def __iter__(self):
        raise AssertionError('OBJECT_ITER_CALLED')

    def __hash__(self):
        raise AssertionError('OBJECT_HASH_CALLED')


class ForwardObservationMetricsTests(unittest.TestCase):
    def assert_rejected(self, raw):
        result = m.aggregate_forward_observations(((DAY, raw),), expected_days=[DAY], now=NOW)
        self.assertEqual((result.rejected_samples, result.valid_samples,
                          result.received_days, result.missing_expected_days, result.live_go),
                         (1, 0, 0, 1, False), 'Rejected receipt cannot fill the schedule or permit GO')

    def test_single_receipt_has_no_observed_interval(self):
        result = metrics(fixture())
        self.assertEqual((result.valid_samples, result.distinct_sampled_docs,
                          result.max_observed_gap_minutes), (1, 1, None))

    def test_missing_day_means_only_unfilled_schedule(self):
        result = metrics(fixture(), expected=[DAY, NEXT])
        self.assertEqual((result.received_days, result.missing_expected_days), (1, 1))

    def test_artificial_same_day_overlap(self):
        result = metrics(fixture(docs=(1, 2)), fixture(docs=(2, 3), time='01:20:00'))
        self.assertEqual((result.total_sampled_rows, result.same_day_repeated_doc_observations,
                          result.distinct_sampled_docs, result.max_observed_gap_minutes),
                         (4, 1, 3, 20.0))

    def test_three_receipts_count_every_repeated_observation(self):
        result = metrics(fixture(), fixture(), fixture())
        self.assertEqual((result.same_day_repeated_doc_observations,
                          result.max_observed_gap_minutes), (2, 0.0))

    def test_same_hmac_on_different_days_counts_day_local_docs(self):
        result = metrics(fixture(), fixture(day=NEXT), expected=[DAY, NEXT])
        self.assertEqual((result.distinct_sampled_docs, result.same_day_repeated_doc_observations,
                          result.max_observed_gap_minutes), (2, 0, None))

    def test_rotation_never_compares_even_identical_hmac_strings(self):
        result = metrics(fixture(), fixture(key=KEY_B))
        self.assertEqual((result.key_generation_count, result.key_rotation_uncomparable,
                          result.distinct_sampled_docs, result.same_day_repeated_doc_observations),
                         (2, True, None, 0))

    def test_repetition_still_counted_within_generation_after_rotation(self):
        result = metrics(fixture(), fixture(key=KEY_B), fixture())
        self.assertEqual((result.same_day_repeated_doc_observations,
                          result.distinct_sampled_docs), (1, None))

    def test_rotation_across_days_also_unknown(self):
        result = metrics(fixture(), fixture(day=NEXT, key=KEY_B), expected=[DAY, NEXT])
        self.assertIsNone(result.distinct_sampled_docs)

    def test_sample_cap_is_not_completeness(self):
        result = metrics(fixture(docs=(1, 2, 3, 4, 5)))
        self.assertEqual((result.sample_cap_hits, result.total_sampled_rows, result.coverage),
                         (1, 5, 'UNKNOWN'))

    def test_cache_counts_include_explicit_and_legacy_unknown(self):
        legacy = fixture()
        del legacy['cache_status']
        result = metrics(fixture(cache='HIT'), fixture(), fixture(cache='UNKNOWN'), legacy)
        self.assertEqual((result.cache_hit_count, result.cache_miss_count,
                          result.cache_unknown_count), (1, 1, 2))

    def test_invalid_cache_enum(self):
        for value in ('hit', 'STALE', '', None, True, 1, [], {}):
            self.assert_rejected(encoded(fixture(cache=value)))

    def test_empty_schedule_and_records(self):
        result = metrics(expected=[])
        self.assertEqual((result.received_days, result.missing_expected_days,
                          result.valid_samples, result.distinct_sampled_docs), (0, 0, 0, 0))

    def test_no_receipts_leaves_all_expected_days_missing(self):
        self.assertEqual(metrics(expected=[DAY, NEXT]).missing_expected_days, 2)

    def test_empty_list_is_valid_but_does_not_prove_absence(self):
        result = metrics(fixture(docs=()))
        self.assertEqual((result.valid_samples, result.total_sampled_rows, result.coverage),
                         (1, 0, 'UNKNOWN'))

    def test_legacy_nonempty_sample_has_unknown_document_count(self):
        payload = fixture()
        del payload['row_hmac_key_id'], payload['forward_row_observations']
        result = metrics(payload)
        self.assertEqual((result.valid_samples, result.total_sampled_rows,
                          result.distinct_sampled_docs), (1, 1, None))

    def test_schema_unknown_remains_unknown(self):
        payload = fixture(docs=())
        del payload['opaque_count'], payload['sample_saturation']
        payload['status'] = 'SCHEMA_UNKNOWN'
        self.assertIsNone(metrics(payload).distinct_sampled_docs)

    def test_gap_is_largest_adjacent_interval_not_span_and_order_independent(self):
        payloads = (fixture(time='02:00:00'), fixture(), fixture(time='01:40:00'))
        self.assertEqual(metrics(*payloads).max_observed_gap_minutes, 40.0)
        self.assertEqual(metrics(*payloads), metrics(*reversed(payloads)))

    def test_no_gap_between_different_target_days(self):
        result = metrics(fixture(), fixture(time='01:10:00'), fixture(day=NEXT),
                         expected=[DAY, NEXT])
        self.assertEqual(result.max_observed_gap_minutes, 10.0)

    def test_provider_announced_at_is_opaque_and_never_latency(self):
        payload = fixture()
        payload['forward_row_observations'][0]['provider_announced_at'] = 'NOT_A_TIME_秘密'
        self.assertEqual(metrics(payload), metrics(fixture()))

    def test_reject_stale_target_day_observation(self):
        payload = fixture()
        payload['observed_utc'] = NEXT + 'T01:00:00Z'
        self.assert_rejected(encoded(payload))

    def test_reject_future_observation(self):
        result = metrics(fixture(), now=datetime(2040, 1, 2, tzinfo=timezone.utc))
        self.assertEqual(result.rejected_samples, 1)

    def test_reject_cutoff_and_not_received_before_lock(self):
        for changes in ({'observed_utc': DAY + 'T12:00:00Z'}, {'received_before_lock': False}):
            self.assert_rejected(encoded(dict(fixture(), **changes)))

    def test_reject_extra_receipt_or_row_field(self):
        payload = fixture()
        payload['raw'] = 'SYNTHETIC_SECRET'
        self.assert_rejected(encoded(payload))
        payload = fixture()
        payload['forward_row_observations'][0]['docId'] = 'SYNTHETIC_DOC'
        self.assert_rejected(encoded(payload))

    def test_reject_inconsistent_sample_saturation(self):
        payload = fixture()
        payload['sample_saturation'] = 'AT_LIMIT_POSSIBLE_TRUNCATION'
        self.assert_rejected(encoded(payload))

    def test_reject_duplicate_row_pair_within_receipt(self):
        self.assert_rejected(encoded(fixture(docs=(1, 1))))

    def test_document_identity_uses_doc_not_symbol_across_receipts(self):
        payload = fixture()
        payload['forward_row_observations'][0]['symbol_hmac_sha256'] = 'd' * 64
        result = metrics(fixture(), payload)
        self.assertEqual((result.distinct_sampled_docs,
                          result.same_day_repeated_doc_observations), (1, 1))

    def test_reject_duplicate_json_keys_at_both_depths(self):
        raw = encoded(fixture())
        for altered in (raw.replace(b'{', b'{"limit":5,', 1),
                        raw.replace(b'"provider_announced_at":',
                                    b'"provider_announced_at":"opaque","provider_announced_at":')):
            self.assert_rejected(altered)

    def test_reject_nonfinite_constants_and_malformed_json(self):
        for raw in (b'', b'\xff', b'{', b'null', b'[]', b'1', b'"SYNTHETIC_SECRET"',
                    b'[' * 1500 + b']' * 1500):
            self.assert_rejected(raw)
        for value in (b'NaN', b'Infinity', b'-Infinity', b'1e9999'):
            self.assert_rejected(encoded(fixture()).replace(b'"quota_remaining": 100',
                                                           b'"quota_remaining": ' + value))

    def test_reject_wrong_hmac_and_missing_paired_key(self):
        payload = fixture(key='INVALID_SECRET')
        self.assert_rejected(encoded(payload))
        del payload['row_hmac_key_id']
        self.assert_rejected(encoded(payload))

    def test_long_raw_bytes_rejected_before_audit(self):
        with patch.object(m, '_audit_metadata', side_effect=AssertionError('AUDIT_CALLED')):
            self.assert_rejected(b' ' * 8193)

    def test_exact_8192_bytes_allowed(self):
        raw = encoded(fixture())
        result = m.aggregate_forward_observations(((DAY, raw.ljust(8192)),),
                                                 expected_days=[DAY], now=NOW)
        self.assertEqual(result.valid_samples, 1)

    def test_invalid_records_count_once_without_object_protocol_calls(self):
        records = (Hostile(), {}, [], (), (DAY,), (DAY, b'', 1),
                   (Hostile(), b''), (DAY, Hostile()), (DAY, bytearray()),
                   (NEXT, encoded(fixture(day=NEXT))))
        result = m.aggregate_forward_observations(records, expected_days=[DAY], now=NOW)
        self.assertEqual((result.rejected_samples, result.missing_expected_days), (10, 1))

    def test_invalid_envelopes_use_only_fixed_exception(self):
        for records in (Hostile(), [], {}, None, (None,) * 31):
            with self.assertRaisesRegex(ValueError, '^INPUT_REJECTED$'):
                m.aggregate_forward_observations(records, expected_days=[DAY], now=NOW)

    def test_exactly_thirty_records_allowed(self):
        raw = encoded(fixture())
        result = m.aggregate_forward_observations(((DAY, raw),) * 30,
                                                 expected_days=[DAY], now=NOW)
        self.assertEqual((result.valid_samples, result.same_day_repeated_doc_observations), (30, 29))

    def test_expected_days_require_exact_unique_weekday_strings(self):
        for expected in (Hostile(), (DAY,), [Hostile()], [DAY, DAY], ['2040-01-07'],
                         ['2040-1-02'], ['2040-02-30'], ['２０４０-01-02'], ['SECRET']):
            with self.assertRaisesRegex(ValueError, '^INPUT_REJECTED$'):
                m.aggregate_forward_observations((), expected_days=expected, now=NOW)

    def test_clock_input_rejects_callables_naive_and_custom_timezone(self):
        class HostileTimezone(tzinfo):
            def utcoffset(self, value):
                raise AssertionError('TIMEZONE_CALLED')
        for now in (Hostile(), lambda: NOW, None, datetime(2040, 1, 2),
                    datetime(2040, 1, 2, tzinfo=HostileTimezone())):
            with self.assertRaisesRegex(ValueError, '^INPUT_REJECTED$'):
                m.aggregate_forward_observations((), expected_days=[DAY], now=now)

    def test_mixed_valid_invalid_does_not_pollute_stats(self):
        result = metrics(fixture(), dict(fixture(day=NEXT), cache_status='BAD'),
                         expected=[DAY, NEXT])
        self.assertEqual((result.valid_samples, result.rejected_samples, result.received_days,
                          result.missing_expected_days, result.total_sampled_rows), (1, 1, 1, 1, 1))

    def test_auditor_is_authoritative_and_called_at_limit_five(self):
        payload = encoded(fixture())
        with patch.object(m, '_audit_metadata', wraps=m._audit_metadata) as audit:
            m.aggregate_forward_observations(((DAY, payload),), expected_days=[DAY], now=NOW)
        args = audit.call_args.args
        self.assertEqual(args[:3], (payload, DAY, 5))
        self.assertEqual(args[3](), NOW)

    def test_outputs_are_fixed_immutable_and_contain_no_row_values(self):
        payload = fixture()
        result = metrics(payload)
        values = asdict(result)
        self.assertEqual(set(values), {
            'received_days', 'missing_expected_days', 'rejected_samples', 'valid_samples',
            'sample_cap_hits', 'total_sampled_rows', 'same_day_repeated_doc_observations',
            'distinct_sampled_docs', 'key_generation_count', 'key_rotation_uncomparable',
            'cache_hit_count', 'cache_miss_count', 'cache_unknown_count',
            'max_observed_gap_minutes', 'coverage', 'pit', 'live_go', 'external_allowed',
        })
        rendered = repr(result) + json.dumps(values)
        for secret in (KEY_A, *payload['forward_row_observations'][0].values(), DAY,
                       'SYNTHETIC', 'docId', 'publishedAt', 'provider_announced_at'):
            self.assertNotIn(secret, rendered)
        with self.assertRaises(FrozenInstanceError):
            result.live_go = True
        self.assertEqual((result.coverage, result.pit, result.live_go, result.external_allowed),
                         ('UNKNOWN', 'UNVERIFIABLE', False, False))

    def test_no_io_socket_key_access_or_output_and_no_input_mutation(self):
        payload = fixture()
        records = ((DAY, encoded(payload)), (DAY, b'{"SECRET":NaN}'))
        expected = [DAY, NEXT]
        before = (records, expected.copy(), dict(payload))
        output = io.StringIO()
        targets = ('builtins.open', 'io.open', 'os.open', 'pathlib.Path.read_bytes',
                   'pathlib.Path.read_text', 'socket.socket', 'socket.create_connection',
                   'urllib.request.urlopen', 'zenith_source_client._read_key',
                   'zenith_disclosures_probe._read_key', 'zenith_disclosures_probe._opener',
                   'zenith_disclosures_probe._audit_read', 'zenith_disclosures_probe._now')
        with ExitStack() as stack:
            for target in targets:
                stack.enter_context(patch(target, side_effect=AssertionError('FORBIDDEN_OPERATION')))
            stack.enter_context(redirect_stdout(output))
            stack.enter_context(redirect_stderr(output))
            result = m.aggregate_forward_observations(records, expected_days=expected, now=NOW)
        self.assertEqual(output.getvalue(), '')
        self.assertEqual((records, expected, payload), before)
        self.assertEqual((result.valid_samples, result.rejected_samples, result.live_go), (1, 1, False))
