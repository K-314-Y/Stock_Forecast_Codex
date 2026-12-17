"""Pure invented 2040 metadata; no provider payloads or real data."""
from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import unittest
from unittest.mock import patch

import zenith_source_gate as gate

UTC = timezone.utc
LOCK = datetime(2040, 1, 2, 12, tzinfo=UTC)
RECEIPT = LOCK - timedelta(seconds=1)
SNAPSHOT = RECEIPT - timedelta(minutes=3)


class GateTests(unittest.TestCase):
    def setUp(self):
        self.metadata = gate.SyntheticMetadata(RECEIPT, SNAPSHOT)

    def evaluate(self, metadata=None):
        return gate.evaluate(metadata or self.metadata, lock_at=LOCK)

    def test_import_zero_io(self):
        spec = importlib.util.spec_from_file_location('zenith_source_gate', gate.__file__)
        module = importlib.util.module_from_spec(spec)
        with patch('builtins.open', side_effect=AssertionError('NO_OPEN')), \
                patch('os.open', side_effect=AssertionError('NO_OPEN')), \
                patch('socket.socket', side_effect=AssertionError('NO_NETWORK')):
            spec.loader.exec_module(module)

    def test_dry_run(self):
        result = gate.evaluate(lock_at=LOCK)
        self.assertEqual(result.state, 'DRY_RUN_NO_DATA')
        self.assertIsNone(result.digest)
        self.assertEqual(result.live_forecast, 'NO_GO')

    def test_observed_is_still_hold(self):
        result = self.evaluate()
        self.assertEqual(result.state, 'HOLD_UNKNOWN_COVERAGE')
        self.assertEqual(result.observation_state, 'OBSERVED_METADATA_ONLY')
        self.assertEqual(result.coverage, 'UNKNOWN')
        self.assertFalse(result.absence_inferred)

    def test_no_external_ai_or_jev(self):
        result = self.evaluate()
        self.assertFalse(result.external_ai_allowed)
        self.assertFalse(result.jev_allowed)
        self.assertEqual(result.live_forecast, 'NO_GO')

    def test_receipt_cannot_be_replaced_by_snapshot(self):
        late = replace(self.metadata, local_receipt_utc=LOCK)
        result = self.evaluate(late)
        self.assertIn('LOCAL_RECEIPT_NOT_BEFORE_EXCLUSIVE_LOCK', result.reasons)
        self.assertEqual(result.historical_first_seen, 'UNVERIFIABLE')

    def test_no_historical_first_seen_from_old_snapshot(self):
        old = replace(self.metadata, provider_snapshot_as_of=SNAPSHOT - timedelta(days=1))
        self.assertIn('HISTORICAL_FIRST_SEEN_UNVERIFIABLE', self.evaluate(old).reasons)

    def test_future_snapshot(self):
        future = replace(self.metadata, provider_snapshot_as_of=LOCK)
        self.assertIn('PROVIDER_SNAPSHOT_AFTER_RECEIPT', self.evaluate(future).reasons)

    def test_immutable_input(self):
        with self.assertRaises(FrozenInstanceError):
            self.metadata.synthetic_count = 1

    def test_immutable_status(self):
        with self.assertRaises(FrozenInstanceError):
            self.evaluate().coverage = 'VERIFIED'

    def test_digest_repeatable(self):
        self.assertEqual(self.metadata.digest, replace(self.metadata).digest)
        self.assertEqual(len(self.metadata.digest), 64)
        int(self.metadata.digest, 16)

    def test_digest_known_canonical_bytes(self):
        canonical = ('{"cache":"UNKNOWN","local_receipt_utc":"2040-01-02T11:59:59.000000+00:00",'
                     '"provider_snapshot_as_of":"2040-01-02T11:56:59.000000+00:00",'
                     '"provider_version":"SYNTHETIC_FAKE_V1","schema":"SYNTHETIC_METADATA_ONLY_V1",'
                     '"synthetic_count":0}')
        self.assertEqual(self.metadata.digest, hashlib.sha256(canonical.encode('ascii')).hexdigest())

    def test_timezone_equivalent_hash(self):
        converted = replace(self.metadata, local_receipt_utc=RECEIPT.astimezone(gate.JST),
                            provider_snapshot_as_of=SNAPSHOT.astimezone(gate.JST))
        self.assertEqual(self.metadata.digest, converted.digest)

    def test_rerun_order_no_state(self):
        variants = [self.metadata, replace(self.metadata, synthetic_count=1),
                    replace(self.metadata, local_receipt_utc=LOCK)]
        forward = {x.digest: self.evaluate(x) for x in variants}
        reverse = {x.digest: self.evaluate(x) for x in reversed(variants)}
        self.assertEqual(forward, reverse)

    def test_rebackdate_not_authenticated(self):
        earlier = replace(self.metadata, local_receipt_utc=RECEIPT - timedelta(hours=1))
        self.assertNotEqual(earlier.digest, self.metadata.digest)
        self.assertEqual(self.evaluate(earlier).historical_first_seen, 'UNVERIFIABLE')
        self.assertEqual(self.evaluate(earlier).state, 'HOLD_UNKNOWN_COVERAGE')

    def test_no_provider_schema_or_individual_records(self):
        with self.assertRaises(TypeError):
            gate.SyntheticMetadata(RECEIPT, SNAPSHOT, records=())
        self.assertEqual(gate.evaluate({}, lock_at=LOCK).reasons, ('INVALID_SYNTHETIC_INPUT',))


def _boundary_case(delta):
    def test(self):
        metadata = replace(self.metadata, local_receipt_utc=LOCK + timedelta(microseconds=delta))
        result = self.evaluate(metadata)
        self.assertEqual('LOCAL_RECEIPT_NOT_BEFORE_EXCLUSIVE_LOCK' in result.reasons, delta >= 0)
        self.assertEqual(result.state, 'HOLD_UNKNOWN_COVERAGE')
    return test


for _delta in (-1000000, -1, 0, 1, 1000000):
    setattr(GateTests, 'test_boundary_%s' % str(_delta).replace('-', 'minus'), _boundary_case(_delta))


def _count_case(count):
    def test(self):
        result = self.evaluate(replace(self.metadata, synthetic_count=count))
        self.assertFalse(result.absence_inferred)
        self.assertEqual(result.coverage, 'UNKNOWN')
        self.assertEqual(result.state, 'HOLD_UNKNOWN_COVERAGE')
    return test


for _count in (0, 1, 10000):
    setattr(GateTests, 'test_count_%s_never_coverage' % _count, _count_case(_count))


def _cache_case(cache):
    def test(self):
        result = self.evaluate(replace(self.metadata, cache=cache))
        self.assertEqual(result.coverage, 'UNKNOWN')
        self.assertEqual(result.historical_first_seen, 'UNVERIFIABLE')
        self.assertEqual(result.state, 'HOLD_UNKNOWN_COVERAGE')
    return test


for _cache in ('HIT', 'MISS', 'STALE', 'UNKNOWN', 'BYPASS'):
    setattr(GateTests, 'test_cache_%s_not_freshness' % _cache, _cache_case(_cache))


def _invalid_case(field, value):
    def test(self):
        with self.assertRaisesRegex(ValueError, '^SYNTHETIC_'):
            replace(self.metadata, **{field: value})
    return test


for _index, (_field, _value) in enumerate((
        ('local_receipt_utc', datetime(2040, 1, 2)),
        ('provider_snapshot_as_of', '2040-02-30T12:00:00Z'),
        ('local_receipt_utc', datetime(2039, 1, 2, tzinfo=UTC)),
        ('provider_snapshot_as_of', None), ('synthetic_count', True),
        ('synthetic_count', -1), ('synthetic_count', 10001), ('synthetic_count', 0.0),
        ('provider_version', 'live-v1'), ('provider_version', 'SYNTHETIC_FAKE_V1\n'),
        ('cache', 'arbitrary'), ('cache', None), ('cache', []))):
    setattr(GateTests, 'test_invalid_metadata_%02d' % _index, _invalid_case(_field, _value))


def _lock_case(lock):
    def test(self):
        result = gate.evaluate(self.metadata, lock_at=lock)
        self.assertEqual(result.reasons, ('INVALID_SYNTHETIC_INPUT',))
        self.assertIsNone(result.digest)
    return test


for _index, _lock in enumerate((LOCK - timedelta(microseconds=1), LOCK + timedelta(microseconds=1),
                                LOCK.replace(tzinfo=None), '2040-01-02T12:00:00Z', None,
                                LOCK.replace(year=2026))):
    setattr(GateTests, 'test_invalid_lock_%02d' % _index, _lock_case(_lock))


if __name__ == '__main__':
    unittest.main()
