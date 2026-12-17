"""Offline validated bundle -> retention -> Historical Close registration.

Only the PDF parser is synthetic. Official discovery replay, checksums, schema,
Core6, calendar, retention publication and Bridge authentication are real.
"""
import copy
from datetime import datetime, timezone
from io import BytesIO
import json
import multiprocessing
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch

from pypdf import PdfWriter
from engine import forward_artifacts as artifacts
from engine import forward_storage as storage
from engine import historical_close_bridge as bridge
from engine import minimal_trial as core
from providers.jp.jpx_manual import cleanup as retention
from providers.jp.jpx_manual import historical_direct as direct
from tests.test_jpx_historical_direct import MockTransport, listing, response, PDF_URL

PROJECT = Path(__file__).resolve().parents[1]
DAY = '2026-10-14'
TARGET = '2026-10-19'
NOW = datetime(2026, 10, 16, 0, 0, tzinfo=timezone.utc)


class FixedRegistrationDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.replace(tzinfo=None) if tz is None else NOW.astimezone(tz)


class RetentionRegistrationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for relative in ('config', 'analysis', 'data/outcome_input/manual_jpx'):
            (self.root / relative).mkdir(parents=True)
        for name in ('jpx_daily_acquisition_config.json', 'normalized_market_schema.json', 'official_gap_policy.json'):
            (self.root / 'config' / name).write_bytes((PROJECT / 'config' / name).read_bytes())
        calendar = 'analysis/calendar_validation_2026-09-12.json'
        (self.root / calendar).write_bytes((PROJECT / calendar).read_bytes())
        self.manifest = self.root / retention.INBOX / 'retention_manifest.json'
        self.manifest.write_bytes(core.canonical_bytes(dict(schema_version='1.0', entries=[])))
        for module, name, value in ((direct, '_now', NOW), (bridge, '_now', NOW)):
            mock = patch.object(module, name, return_value=value)
            mock.start()
            self.addCleanup(mock.stop)
        root = patch.object(core, 'ROOT', self.root)
        root.start()
        self.addCleanup(root.stop)
        clock = patch.object(retention, 'datetime', FixedRegistrationDateTime)
        clock.start()
        self.addCleanup(clock.stop)
        parser = patch.object(direct.parser, 'parse', side_effect=self.synthetic_parsed)
        parser.start()
        self.addCleanup(parser.stop)
        network = patch.object(socket.socket, 'connect', side_effect=AssertionError('NETWORK_FORBIDDEN'))
        network.start()
        self.addCleanup(network.stop)
        writer, output = PdfWriter(), BytesIO()
        writer.add_blank_page(width=200, height=200)
        writer.write(output)
        self.pdf = output.getvalue()
        self.bundle = self.acquire(DAY)
        self.folder = self.root / 'data/jpx_historical_direct' / DAY
        self.raw = self.folder / ('stq_' + DAY.replace('-', '') + '.pdf')

    def synthetic_parsed(self, raw, session, acquisition_method):
        digest = core.sha256(raw)
        records = []
        for ticker in core.CORE:
            prices = dict(open=10, high=12, low=9, close=11, volume=100, trading_value=1100)
            observation = dict(symbol=ticker, issuer_id=None, exchange='XTKS', currency='JPY',
                session_date=session, **prices, dividend=None, split_factor=None, series_type='RAW_OHLC',
                provider='JPX_DAILY_REPORT', observation_time=None, published_time=None, available_at=None,
                retrieved_at=NOW.isoformat(), quality_state='PARTIAL_DATA', primary_price_direction_eligible=False,
                quality_flags=['TERMS_UNVERIFIED'], source_reference=dict(
                    reference=str(raw) + '#page=1;sha256=' + digest, provider_timestamp=None,
                    price_basis_status='NOT_VALIDATED', notes=[]), normalization=dict(
                    basis_session=session, method='AM_PM_AGGREGATION_NO_PRICE_ADJUSTMENT', dividend_included=False))
            records.append(dict(ticker=ticker, session_date=session, **prices, source_file_hash=digest,
                series_type='RAW_OHLC', open_semantics='OFFICIAL_SESSION_OPEN',
                close_semantics='OFFICIAL_SESSION_CLOSE', normalized_observation=observation))
        return dict(session_date=session, source_file=str(raw), source_file_hash=digest,
            source_file_hash_after=digest, manual_file_integrity='PASS', normalized_schema_validation='PASS',
            core6_extraction='6/6', duplicate_count=0, records=records, retrieved_at=NOW.isoformat(),
            acquisition_method=acquisition_method)

    def acquire(self, day):
        transport = MockTransport([response(listing(day)), response(self.pdf, url=PDF_URL, content_type='application/pdf')])
        return direct.acquire_one(self.root, day, transport=transport)

    def register(self, bundle=None, session=DAY):
        return retention.register_validated_retention(self.root, session, self.bundle if bundle is None else bundle)

    def read_manifest(self):
        return artifacts.strict_json(self.manifest.read_bytes())

    def reseal(self, name, value):
        path = self.folder / name
        path.write_bytes(core.canonical_bytes(value))
        path.with_suffix('.sha256').write_text(core.sha256(path) + '\n')

    def update_parsed(self, parsed):
        """Rebind checksums so tests reach the semantic validator, not just hashes."""
        self.reseal('parsed.json', parsed)
        self.bundle['manifest_entry_candidate']['normalized_output_sha256'] = core.sha256(self.folder / 'parsed.json')
        self.reseal('result.json', self.bundle)

    def rebuild_validation(self):
        layer = self.folder / 'validated_layer.json'
        layer.unlink()
        calendar = json.loads((self.root / 'analysis/calendar_validation_2026-09-12.json').read_bytes())
        direct.gap.stage_existing_pdf(self.folder / 'parsed.json', dict(entries=[self.bundle['manifest_entry_candidate']]),
            calendar, self.raw.parent, layer, allowed_sessions=[DAY])
        self.bundle['validation_reference']['sha256'] = core.sha256(layer)
        self.reseal('result.json', self.bundle)

    def assert_rejected_unchanged(self, *, bundle=None, session=DAY, message=None):
        before = self.manifest.read_bytes()
        if message:
            with self.assertRaisesRegex((ValueError, OSError), message):
                self.register(bundle=bundle, session=session)
        else:
            with self.assertRaises((ValueError, OSError, KeyError)):
                self.register(bundle=bundle, session=session)
        self.assertEqual(self.manifest.read_bytes(), before)

    def test_valid_registration_uses_existing_schema_and_latest_sorted_session(self):
        entry = self.register()
        manifest = self.read_manifest()
        self.assertEqual(manifest['schema_version'], '1.0')
        self.assertEqual(manifest['entries'], [entry])
        self.assertEqual(manifest['entries'][-1]['session_date'], DAY)
        self.assertNotIn('latest', manifest)  # Existing format has no pointer.
        self.assertEqual(entry['official_status'], 'OFFICIAL_VALIDATED')
        self.assertEqual(entry['source_metadata']['raw_path'], str(self.raw))
        self.assertEqual(entry['validation_reference'], self.bundle['validation_reference'])
        self.assertIsNotNone(datetime.fromisoformat(entry['registered_at']).tzinfo)
        self.assertFalse(entry['eligible_for_trash'])
        self.assertEqual(artifacts._validated_jpx(self.folder / 'parsed.json', DAY, NOW)[0]['core6_extraction'], '6/6')

    def test_missing_manifest_is_initialized_without_an_invented_version(self):
        self.manifest.unlink()
        entry = self.register()
        self.assertEqual(self.read_manifest(), dict(schema_version='1.0', entries=[entry]))

    def test_identical_retry_preserves_bytes_mtime_and_registration_time(self):
        first = self.register()
        before, modified = self.manifest.read_bytes(), self.manifest.stat().st_mtime_ns
        self.assertEqual(self.register(), first)
        self.assertEqual(self.manifest.read_bytes(), before)
        self.assertEqual(self.manifest.stat().st_mtime_ns, modified)
        self.assertEqual(len(self.read_manifest()['entries']), 1)

    def test_different_valid_raw_hash_conflicts_without_overwriting(self):
        old = self.register()
        self.raw.write_bytes(self.raw.read_bytes() + b'\n% another valid retained PDF identity\n')
        receipt = core.read_frozen(self.folder / 'acquisition.json')
        receipt['raw_sha256'] = core.sha256(self.raw)
        receipt['redirect_chain'][-1]['response_sha256'] = receipt['raw_sha256']
        self.reseal('acquisition.json', receipt)
        candidate = self.bundle['manifest_entry_candidate']
        candidate.update(sha256=receipt['raw_sha256'], source_metadata=receipt)
        self.bundle['acquisition_sha256'] = core.sha256(self.folder / 'acquisition.json')
        self.update_parsed(self.synthetic_parsed(self.raw, DAY, direct.METHOD))
        self.rebuild_validation()
        self.assert_rejected_unchanged(message='RETENTION_CONFLICT')
        self.assertEqual(self.read_manifest()['entries'], [old])

    def test_different_validation_identity_conflicts(self):
        self.register()
        # Whitespace changes the validation artifact identity, not its meaning.
        layer = self.folder / 'validated_layer.json'
        layer.write_bytes(layer.read_bytes() + b'\n')
        self.bundle['validation_reference']['sha256'] = core.sha256(layer)
        self.reseal('result.json', self.bundle)
        self.assert_rejected_unchanged(message='RETENTION_CONFLICT')

    def test_missing_or_failed_official_validation_is_rejected(self):
        for update in (dict(official_status=None), dict(official_status='PENDING'), dict(state='FAIL'),
                       dict(status='NOT_YET_AVAILABLE'), dict(schema_version='invalid')):
            with self.subTest(update=update):
                bundle = dict(self.bundle, **update)
                self.reseal('result.json', bundle)
                self.assert_rejected_unchanged(bundle=bundle, message='NOT_OFFICIAL_VALIDATED')

    def test_caller_candidate_cannot_override_saved_bundle(self):
        bundle = copy.deepcopy(self.bundle)
        bundle['manifest_entry_candidate']['manual_review'] = False
        self.assert_rejected_unchanged(bundle=bundle, message='SAVED_BUNDLE_CONFLICT')

    def test_raw_hash_mismatch_is_rejected(self):
        self.raw.write_bytes(b'tampered')
        self.assert_rejected_unchanged(message='HASH_CONFLICT')

    def test_parsed_hash_mismatch_is_rejected(self):
        parsed = self.folder / 'parsed.json'
        parsed.write_bytes(parsed.read_bytes() + b' ')
        self.assert_rejected_unchanged(message='HASH_CONFLICT')

    def test_validation_hash_mismatch_is_rejected(self):
        layer = self.folder / 'validated_layer.json'
        layer.write_bytes(layer.read_bytes() + b' ')
        self.assert_rejected_unchanged(message='ARTIFACT_HASH_OR_SOURCE_CONFLICT')

    def test_missing_required_artifacts_are_rejected(self):
        for name in (self.raw.name, 'parsed.json', 'acquisition.json', 'result.json', 'validated_layer.json',
                     'result.sha256', 'parsed.sha256', 'listing.html'):
            path = self.folder / name
            saved = path.read_bytes()
            path.unlink()
            with self.subTest(name=name):
                self.assert_rejected_unchanged()
            path.write_bytes(saved)

    def test_wrong_session_is_rejected(self):
        self.assert_rejected_unchanged(session='2026-10-13', message='NOT_OFFICIAL_VALIDATED')

    def test_invalid_non_trading_and_future_sessions_are_rejected(self):
        for session in ('2026-10-10', '2026-10-11', '2026-10-12', 'invalid', '2026-10-32', '2027-04-02', '2026-10-16'):
            with self.subTest(session=session):
                self.assert_rejected_unchanged(session=session)

    def test_calendar_checksum_is_required(self):
        path = self.root / 'analysis/calendar_validation_2026-09-12.json'
        path.write_bytes(path.read_bytes() + b' ')
        self.assert_rejected_unchanged(message='CALENDAR_HASH_MISMATCH')

    def test_core6_validation_failure_cannot_be_resealed_into_success(self):
        parsed = core.read_frozen(self.folder / 'parsed.json')
        parsed['records'].pop()
        self.update_parsed(parsed)
        self.assert_rejected_unchanged(message='CORE6')

    def test_row_session_mismatch_cannot_be_resealed_into_success(self):
        parsed = core.read_frozen(self.folder / 'parsed.json')
        parsed['records'][0]['session_date'] = '2026-10-13'
        self.update_parsed(parsed)
        self.assert_rejected_unchanged(message='SESSION_CONFLICT')

    def test_schema_failure_with_consistent_hashes_is_rejected(self):
        parsed = core.read_frozen(self.folder / 'parsed.json')
        del parsed['records'][0]['normalized_observation']['currency']
        self.update_parsed(parsed)
        before = self.manifest.read_bytes()
        with self.assertRaisesRegex(ValueError, 'RETENTION_BUNDLE_SCHEMA_INVALID'):
            self.register()
        self.assertEqual(self.manifest.read_bytes(), before)

    def test_incomplete_bundle_schema_is_rejected(self):
        for update in (dict(manifest_entry_candidate=None), dict(validation_reference={})):
            with self.subTest(update=update):
                bundle = dict(self.bundle, **update)
                self.reseal('result.json', bundle)
                self.assert_rejected_unchanged(bundle=bundle, message='RETENTION_BUNDLE_SCHEMA_INVALID')

    def test_failed_parser_validation_is_not_promoted_by_official_status(self):
        parsed = core.read_frozen(self.folder / 'parsed.json')
        parsed['normalized_schema_validation'] = 'FAIL'
        self.update_parsed(parsed)
        self.assert_rejected_unchanged(message='UNAPPROVED_OR_UNVALIDATED_PARSED_SESSION')

    def test_forged_validation_layer_with_rebound_hash_is_rejected(self):
        layer = self.folder / 'validated_layer.json'
        value = json.loads(layer.read_bytes())
        value['records'][0]['close'] += 1
        layer.write_bytes(core.canonical_bytes(value))
        self.bundle['validation_reference']['sha256'] = core.sha256(layer)
        self.reseal('result.json', self.bundle)
        self.assert_rejected_unchanged(message='VALIDATION_IDENTITY_CONFLICT')

    def test_broken_or_duplicate_manifest_is_not_replaced(self):
        for value in ('{broken', '{"schema_version":"2","entries":[]}',
                      '{"schema_version":"1.0","entries":{}}',
                      '{"schema_version":"1.0","entries":[{"session_date":"2026-10-13"},{"session_date":"2026-10-13"}]}',
                      '{"schema_version":"1.0","entries":[],"entries":[]}'):
            with self.subTest(value=value):
                self.manifest.write_text(value)
                self.assert_rejected_unchanged()

    def test_older_registration_preserves_latest_and_existing_entry_bytes(self):
        latest = self.register()
        earlier = self.acquire('2026-10-13')
        old = self.register(bundle=earlier, session='2026-10-13')
        manifest = self.read_manifest()
        self.assertEqual(manifest['entries'], [old, latest])
        self.assertEqual(manifest['entries'][-1], latest)

    def test_atomic_replace_failure_leaves_original_manifest(self):
        with patch.object(storage.os, 'replace', side_effect=OSError('injected replace failure')):
            self.assert_rejected_unchanged(message='injected replace failure')
        self.assertFalse(list(self.manifest.parent.glob('.pending-runtime-*')))
        self.register()

    def test_atomic_file_fsync_failure_leaves_original_manifest(self):
        with patch.object(storage.os, 'fsync', side_effect=OSError('injected file fsync failure')):
            self.assert_rejected_unchanged(message='injected file fsync failure')
        self.assertFalse(list(self.manifest.parent.glob('.pending-runtime-*')))

    def test_directory_fsync_failure_leaves_complete_commit_and_retry_is_idempotent(self):
        with patch.object(storage, 'sync_dir', side_effect=OSError('injected directory fsync failure')):
            with self.assertRaisesRegex(OSError, 'injected directory fsync failure'):
                self.register()
        published = self.manifest.read_bytes()
        entry = self.read_manifest()['entries'][0]
        self.assertEqual(self.register(), entry)
        self.assertEqual(self.manifest.read_bytes(), published)

    def test_evidence_change_before_publication_is_rejected(self):
        original = retention._validated_retention_entry
        def race(*args):
            entry, hashes = original(*args)
            self.raw.write_bytes(b'changed after validation')
            return entry, hashes
        with patch.object(retention, '_validated_retention_entry', side_effect=race):
            self.assert_rejected_unchanged(message='SOURCE_CHANGED_DURING_REGISTRATION')

    def test_concurrent_identical_registration_publishes_one_record(self):
        context = multiprocessing.get_context('fork')
        results = context.Queue()
        def worker():
            try:
                results.put(('PASS', self.register()))
            except Exception as error:
                results.put(('ERROR', repr(error)))
        workers = [context.Process(target=worker) for _ in range(2)]
        for worker_process in workers:
            worker_process.start()
        for worker_process in workers:
            worker_process.join(15)
            self.assertEqual(worker_process.exitcode, 0)
        returned = [results.get(timeout=2) for _ in workers]
        self.assertEqual([value[0] for value in returned], ['PASS', 'PASS'])
        self.assertEqual(returned[0][1], returned[1][1])
        self.assertEqual(self.read_manifest()['entries'], [returned[0][1]])

    def test_registered_session_skips_acquisition_without_transport_call(self):
        self.register()
        transport = MockTransport([])
        result = direct.acquire_one(self.root, DAY, transport=transport)
        self.assertEqual(result['status'], 'SKIP_EXISTING_LOCAL')
        self.assertEqual(result['web_requests'], 0)
        self.assertEqual(transport.calls, [])

    def test_2026_10_14_dry_bundle_retention_bridge_registration(self):
        with self.assertRaisesRegex(ValueError, 'HISTORICAL_SOURCE_MISSING_OR_AMBIGUOUS'):
            bridge.register_existing(DAY, TARGET)
        entry = self.register()
        evidence = bridge.register_existing(DAY, TARGET)
        record = core.read_frozen(evidence['path'])
        self.assertEqual(record['manifest_entry'], entry)
        self.assertEqual(record['session_date'], DAY)
        self.assertEqual(len(record['records']), 6)
        cutoff = artifacts._stamp(TARGET + 'T08:45:00+09:00')
        closes, _ = bridge.verify_day(evidence, NOW, cutoff, '2026-10-16')
        self.assertEqual(set(closes), set(core.CORE))
        self.assertTrue(all(day == DAY for day, close in closes.values()))
        self.assertEqual(bridge.register_existing(DAY, TARGET), evidence)
        self.assertFalse((self.root / 'data/forward_trial_history').exists())

    def test_no_legacy_runtime_forecast_or_current_stops_access(self):
        relatives = ('data/jpx_historical_direct/current_stops_v2.json',
                     'data/jpx_historical_direct/legacy_reviews_v1/generation-000005.json',
                     'state/jpx_publication_monitor/bindings/old/context.json',
                     'state/runtime/recent_sessions.json', 'data/forecasts/frozen.json')
        protected = []
        for relative in relatives:
            path = self.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b'UNREADABLE_LEGACY_AND_RUNTIME_SENTINEL')
            protected.append(path)
        original = Path.open
        def guard(path, *args, **kwargs):
            if path in protected:
                raise AssertionError('FORBIDDEN_ARTIFACT_ACCESS:' + str(path))
            return original(path, *args, **kwargs)
        with patch.object(Path, 'open', guard):
            self.register()
        self.assertTrue(all(path.read_bytes() == b'UNREADABLE_LEGACY_AND_RUNTIME_SENTINEL' for path in protected))


if __name__ == '__main__':
    unittest.main()
