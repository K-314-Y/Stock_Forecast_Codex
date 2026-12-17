"""Daily acquisition boundary; all requests and artifacts are synthetic/temp."""
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from engine import minimal_trial as core
from providers.jp.jpx_manual import historical_direct as direct
from providers.jp.jpx_manual import historical_policy_v2 as policy
from providers.jp.jpx_manual import acquisition_binding as binding
from providers.jp.jpx_manual import legacy_stop_review as legacy
from tests import test_jpx_policy_v2 as fixture


class DailyAcquisitionTests(unittest.TestCase):
    def setUp(self):
        fixture.HistoricalPolicyTests.setUp(self)
        self.protected = {}
        for relative in (
                'data/jpx_historical_direct/current_stops_v2.json',
                'data/jpx_historical_direct/STOP.json',
                'data/jpx_historical_direct/legacy_reviews_v1/generation-000005.json',
                'data/jpx_historical_direct/legacy_validation/report.json',
                'state/jpx_publication_monitor/bindings/old/context.json',
                'data/forecasts/frozen.json'):
            path = self.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b'IMMUTABLE_LEGACY_AUDIT_CONTEXT_MISMATCH')
            self.protected[path] = core.sha256(path)
        self.before = dict(self.protected)
        self.no_legacy = []
        for module, name in ((binding, 'validate'), (legacy, 'verified_releases'),
                             (legacy, 'reviewed_legacy_root_attempt')):
            guard = patch.object(module, name, side_effect=AssertionError('LEGACY_IS_NOT_A_DAILY_GATE'))
            self.no_legacy.append(guard.start())

    def tearDown(self):
        for path, digest in self.before.items():
            self.assertEqual(core.sha256(path), digest, str(path))
        for guard in self.no_legacy:
            guard.assert_not_called()

    def acquire(self, responses, session=fixture.SESSION):
        transport = fixture.Transport(responses)
        result = direct.acquire_one(self.root, session, transport=transport)
        return result, transport

    def test_A_legacy_generation_component_mismatch_does_not_gate_daily_acquisition(self):
        result, transport = self.acquire([fixture.response(fixture.html(fixture.OTHER))])
        self.assertEqual(result['status'], 'NOT_YET_AVAILABLE')
        self.assertEqual(transport.calls, [direct.LISTING])

    def test_B_forecast_storage_context_change_does_not_gate_acquisition(self):
        storage = self.root / 'engine/forward_storage.py'
        storage.parent.mkdir()
        storage.write_text('"""Changed Forecast-only storage context."""\n')
        result, transport = self.acquire([fixture.response(fixture.html(fixture.OTHER))])
        self.assertEqual(result['status'], 'NOT_YET_AVAILABLE')
        self.assertEqual(len(transport.calls), 1)

    def test_C_changed_current_stops_hash_is_ignored_and_preserved(self):
        path = self.store / 'current_stops_v2.json'
        path.write_bytes(b'{"index":{},"sha256":"invalid"}')
        self.before[path] = core.sha256(path)
        self.acquire([fixture.response(fixture.html(fixture.OTHER))])
        self.assertEqual(core.sha256(path), self.before[path])

    def test_D_each_existing_source_or_registration_marker_prevents_http(self):
        markers = {
            'raw': ('data/outcome_input/manual_jpx/stq_20261005.pdf', b'existing raw'),
            'parsed': ('data/outcome_parsed/jpx/already.json', dict(session_date=fixture.SESSION)),
            'official': ('state/runtime/recent_sessions.json', dict(sessions={fixture.SESSION: 'OFFICIAL_VALIDATED'})),
            'retention': ('data/outcome_input/manual_jpx/retention_manifest.json', dict(entries=[
                dict(session_date=fixture.SESSION, filename='lost.pdf', sha256='1' * 64)])),
            'bridge': ('data/historical_close_bridge/jp/2026-10-05/record.json', {}),
            'forward': ('data/forward_trial_history/registrations/snapshot-old.json', dict(
                record=dict(history_end=fixture.SESSION))),
        }
        for name, (relative, value) in markers.items():
            with self.subTest(marker=name):
                path = self.root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(value if isinstance(value, bytes) else core.canonical_bytes(value))
                before = path.read_bytes()
                result, transport = self.acquire([])
                self.assertEqual(result['status'], 'SKIP_EXISTING_LOCAL')
                self.assertEqual(transport.calls, [])
                self.assertEqual(path.read_bytes(), before)
                path.unlink()
        self.assertFalse((self.store / 'request_audit').exists())

    def test_D_validated_saved_bundle_is_reused_without_http_or_overwrite(self):
        responses = [fixture.response(), fixture.response(self.pdf, fixture.PDF_URL, kind='application/pdf')]
        result, _ = self.acquire(responses)
        self.assertEqual(result['status'], 'VALIDATED_PENDING_EXPLICIT_REGISTRATION')
        folder = self.store / fixture.SESSION
        before = {p: p.read_bytes() for p in folder.rglob('*') if p.is_file()}
        result, transport = self.acquire([])
        self.assertEqual(result['status'], 'SKIP_EXISTING_LOCAL')
        self.assertEqual(transport.calls, [])
        self.assertEqual(before, {p: p.read_bytes() for p in folder.rglob('*') if p.is_file()})

    def test_E_unapproved_listing_is_rejected_before_request(self):
        path = self.root / 'config/jpx_daily_acquisition_config.json'
        config = json.loads(path.read_bytes())
        config['historical_direct']['listing_url'] = 'https://unapproved.test/'
        path.write_text(json.dumps(config))
        transport = fixture.Transport([])
        with self.assertRaisesRegex(ValueError, 'HISTORICAL_DIRECT_POLICY_INVALID'):
            direct.acquire_one(self.root, fixture.SESSION, transport=transport)
        self.assertEqual(transport.calls, [])

    def test_F_403_zero_retry_persists_only_acquisition_local_host_stop(self):
        transport = fixture.Transport([fixture.response(status=403)])
        with self.assertRaisesRegex(ValueError, '^HTTP_403$'):
            direct.acquire_one(self.root, fixture.SESSION, transport=transport)
        audit = policy.AcquisitionRequests(self.store)
        self.assertEqual(audit.index['active'][0]['record']['stop_code'], 'HTTP_403')
        self.assertEqual(audit.index['retry_targets'][fixture.SESSION]['retry_count'], 0)
        with self.assertRaisesRegex(ValueError, 'HARD_STOP_ACTIVE'):
            direct.discover_json_one(self.root, fixture.OTHER, transport=transport,
                                     evidence_folder=self.root / 'diagnostic')
        self.assertEqual(transport.calls, [direct.LISTING])

    def test_G_429_has_one_retry_then_durable_host_stop(self):
        transport = fixture.Transport([fixture.response(status=429, **{'Retry-After': '0'})] * 2)
        with self.assertRaisesRegex(ValueError, 'HOST_PERSISTENT_429'):
            direct.acquire_one(self.root, fixture.SESSION, transport=transport)
        self.assertEqual(len(transport.calls), 2)
        self.assertEqual(policy.AcquisitionRequests(self.store).index['retry_targets'][fixture.SESSION]['retry_count'], 1)
        retry = core.read_frozen(self.store / fixture.SESSION / 'retry-1.json')
        self.assertEqual(retry['backoff_seconds'], 0)
        self.assertEqual(retry['trigger'], 'HTTP_429')
        self.assertIn('retry_not_before', retry)
        with self.assertRaisesRegex(ValueError, 'HARD_STOP_ACTIVE'):
            direct.acquire_one(self.root, fixture.OTHER, transport=transport)
        self.assertEqual(len(transport.calls), 2)

    def test_H_challenge_and_external_redirect_stop_without_retry_or_external_contact(self):
        for body, status, headers, error in (
                (b'<title>CAPTCHA</title>', 200, {}, 'SECURITY_CHALLENGE'),
                (b'<title>Security challenge</title>', 200, {}, 'SECURITY_CHALLENGE'),
                (b'', 302, {'Location': 'https://external.test/report.pdf'}, 'NON_OFFICIAL_HTTPS_URL')):
            with self.subTest(error=error, body=body):
                # Separate acquisition store for each independent safety case.
                with fixture.tempfile.TemporaryDirectory() as temp:
                    folder = Path(temp)
                    audit = policy.AcquisitionRequests(folder)
                    context = direct.RequestContext(direct.RunState(), fixture.SESSION, folder, stops=audit)
                    transport = fixture.Transport([fixture.response(body, status=status, **headers)])
                    with self.assertRaisesRegex(ValueError, error):
                        direct._request(transport, direct.LISTING, 4096, 3, context=context)
                    self.assertEqual(transport.calls, [direct.LISTING])
                    self.assertEqual(context.run.retries.get(fixture.SESSION, 0), 0)
                    self.assertTrue(policy.AcquisitionRequests(folder).index['active'])

    def test_I_before_request_mutates_only_acquisition_local_audit(self):
        class ReachedRequestBoundary(BaseException):
            pass
        class NoHTTP:
            def get(inner, url, *, limit):
                self.assertEqual(url, direct.LISTING)
                for path, digest in self.before.items():
                    self.assertEqual(core.sha256(path), digest)
                audit = policy.AcquisitionRequests(self.store)
                budget = audit.index['retry_targets'][fixture.SESSION]
                self.assertTrue(budget['in_flight'])
                operation = next(iter(budget['requests'].values()))
                self.assertEqual(operation['attempts_started'], 1)
                self.assertEqual(operation['state'], 'IN_FLIGHT')
                raise ReachedRequestBoundary()
        with self.assertRaises(ReachedRequestBoundary):
            direct.acquire_one(self.root, fixture.SESSION, transport=NoHTTP())
        self.assertTrue((self.store / 'request_audit/requests.json').is_file())

    def test_local_audit_corruption_loss_and_symlink_fail_closed(self):
        self.acquire([fixture.response(fixture.html(fixture.OTHER))])
        path = self.store / 'request_audit/requests.json'
        before = path.read_bytes()
        path.write_bytes(before + b'broken')
        with self.assertRaises(ValueError):
            self.acquire([])
        path.unlink()
        with self.assertRaisesRegex(ValueError, 'ACQUISITION_AUDIT_STATE_MISSING'):
            self.acquire([])
        path.symlink_to(self.store / 'current_stops_v2.json')
        with self.assertRaisesRegex(ValueError, 'ACQUISITION_AUDIT_PATH_INVALID'):
            self.acquire([])


if __name__ == '__main__':
    unittest.main()
