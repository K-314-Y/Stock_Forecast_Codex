"""Offline acquisition and concurrency tests using private synthetic snapshots."""
from contextlib import redirect_stdout
from datetime import datetime
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from research.small_mvp import jquants_auto_acquisition as auto
from research.small_mvp import jquants_history_collector as collector
from research.small_mvp.tests.test_jquants_history_collector import FakeClient, ROW

FIRST, SECOND, THIRD = '2024-01-04', '2024-01-05', '2024-01-07'
CODE = ROW['Code']
OTHER = '56780'


def page(code, *days):
    return {'data': [dict(ROW, Code=code, Date=day) for day in days]}


class FailingClient(FakeClient):
    def _page(self, params):
        response, source = super()._page(params)
        if isinstance(response, Exception):
            raise response
        return response, source


class AutoAcquisitionTests(unittest.TestCase):
    def test_free_code_limit(self):
        codes = [f"{1000+i}0" for i in range(16)]
        today = datetime(2025, 1, 1).date()
        assert auto.configuration(dict(self.config, codes=codes[:15]), today)[0] == codes[:15]
        with self.assertRaises(auto.AcquisitionError):
            auto.configuration(dict(self.config, codes=codes), today)

    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.base = Path(temporary) / 'local_results'
        self.enterContext(patch.object(collector, 'BASE', self.base))
        self.enterContext(patch.object(collector, '_ignored', return_value=True))
        self.load = self.enterContext(patch.object(auto, 'load_env', return_value='synthetic'))
        self.connection = self.enterContext(patch.object(auto, 'DailyConnection'))
        self.config = dict(codes=[CODE], contract_start=FIRST, contract_end=THIRD,
                           usage_rights_confirmed=True, direct_api_approved=True,
                           exclusive_schedule_confirmed=True)
        self.calendar = {'from': FIRST, 'to': THIRD, 'source': auto.CALENDAR_SOURCE,
                         'retrieved_at': '2024-01-08T12:00:00+09:00',
                         'days': [dict(Date=day, HolDiv=div) for day, div in
                                  zip([FIRST, SECOND, '2024-01-06', THIRD], '1032')]}

    def acquire(self, *pages):
        client = FailingClient(pages)
        self.connection.return_value = client
        return auto.run(self.config, self.calendar, execute=True), client.calls

    def originals(self):
        return {p: p.read_bytes() for p in self.base.glob('jquants_history_*/*.json')}

    def test_initial_increment_and_no_op(self):
        self.config['contract_end'] = FIRST
        result, calls = self.acquire(page(CODE, FIRST))
        self.assertEqual((result['saved_rows'], len(calls)), (1, 1))
        original = self.originals()
        self.config['contract_end'] = THIRD
        result, calls = self.acquire(page(CODE, THIRD))
        self.assertEqual(result['saved_chunks'], 1)
        self.assertEqual(calls, [{'code': CODE, 'from': THIRD, 'to': THIRD}])
        self.assertEqual(self.acquire()[0]['status'], 'NO_OP')
        self.assertEqual(self.connection.call_count, 2)
        self.assertEqual({p: p.read_bytes() for p in original}, original)

    def test_http_failure_and_resume_without_new_client_per_chunk(self):
        self.config['codes'] = [CODE, OTHER]
        result, calls = self.acquire(page(CODE, FIRST, THIRD), auto.ApiError(429))
        self.assertEqual((result['reason'], result['saved_chunks']), ('HTTP_429', 1))
        self.assertEqual(len(calls), 2)
        self.connection.assert_called_once_with('synthetic', rpm=4, max_attempts=1)
        original = self.originals()
        result, calls = self.acquire(page(OTHER, FIRST, THIRD))
        self.assertEqual(result['saved_chunks'], 1)
        self.assertEqual([call['code'] for call in calls], [OTHER])
        self.assertEqual({p: p.read_bytes() for p in original}, original)

    def test_invalid_snapshots_and_pending(self):
        self.acquire(page(CODE, FIRST, THIRD))
        path = next(self.base.glob('jquants_history_*'))
        pending = self.base / 'jquants_history_pending_12345678'
        pending.mkdir()
        self.assertEqual(self.acquire()[0]['status'], 'NO_OP')
        bars = path / (CODE + '.json')
        original = bars.read_bytes()
        manifest = path / 'manifest.json'
        metadata = json.loads(manifest.read_bytes())
        rows = json.loads(original)
        rows[0]['Date'] = SECOND
        altered = json.dumps(rows).encode()
        orphan = path / (OTHER + '.json')
        self.load.reset_mock()
        for case in ('hash', 'missing', 'orphan', 'rows', 'flag'):
            with self.subTest(case=case):
                bars.write_bytes(original)
                manifest.write_text(json.dumps(metadata))
                if orphan.exists():
                    orphan.unlink()
                if case == 'hash':
                    bars.write_bytes(original + b' ')
                elif case == 'missing':
                    bars.unlink()
                elif case == 'orphan':
                    orphan.touch()
                elif case == 'rows':
                    bars.write_bytes(altered)
                    manifest.write_text(json.dumps(dict(
                        metadata, files={bars.name: hashlib.sha256(altered).hexdigest()})))
                else:
                    manifest.write_text(json.dumps(dict(metadata, forward_eligible=True)))
                self.assertEqual(self.acquire()[0]['status'], 'ERROR')
        self.load.assert_not_called()

    def test_calendar_gap_and_jst_contract_boundary(self):
        now = datetime.fromisoformat('2024-03-28T15:00:00+00:00')
        self.config['contract_end'] = '2024-01-10'
        result = auto.run(self.config, self.calendar, now=now)
        # 2024-03-29 JST minus 84 days is 2024-01-05, not Jan 4.
        self.assertEqual(result['status'], 'DRY_RUN')
        self.calendar['to'] = FIRST
        self.calendar['days'] = self.calendar['days'][:1]
        self.assertEqual(auto.run(self.config, self.calendar, now=now)['reason'],
                         'CALENDAR_COVERAGE_INSUFFICIENT')
        self.calendar['to'] = SECOND
        self.assertEqual(self.acquire()[0]['reason'], 'CALENDAR_COVERAGE_INSUFFICIENT')
        self.load.assert_not_called()

    def test_session_chunk_limit_and_dry_run(self):
        self.config.update(codes=[CODE, OTHER], max_chunks=1)
        with patch('socket.socket', side_effect=AssertionError('network')):
            result = auto.run(self.config, self.calendar)
        self.assertEqual((result['planned_chunks'], result['selected_chunks']), (2, 1))
        self.assertFalse(self.base.exists())
        self.load.assert_not_called()
        result, calls = self.acquire(page(CODE, FIRST, THIRD))
        self.assertEqual((result['saved_chunks'], len(calls)), (1, 1))

    def test_chunk_span_and_covered_session_split(self):
        dates = [FIRST, SECOND, THIRD, '2026-01-06', '2026-01-08']
        self.assertEqual(list(auto.missing_chunks([CODE], dates, {CODE: {SECOND}})),
                         [(CODE, [FIRST]), (CODE, [THIRD, '2026-01-06']),
                          (CODE, ['2026-01-08'])])

    def test_cli_defaults_to_dry_run(self):
        config = self.base.parent / 'config.json'
        calendar = self.base.parent / 'calendar.json'
        for path, value in ((config, self.config), (calendar, self.calendar)):
            path.write_text(json.dumps(value))
            path.chmod(0o600)
        with redirect_stdout(io.StringIO()) as output, \
                patch('socket.socket', side_effect=AssertionError('network')):
            self.assertEqual(auto.main(['--config', str(config), '--calendar', str(calendar)]), 0)
        self.assertEqual(json.loads(output.getvalue())['status'], 'DRY_RUN')
        self.assertNotIn(CODE, output.getvalue())
        self.connection.assert_not_called()
        self.load.assert_not_called()

    def test_collector_and_run_locks_and_competing_manual_save(self):
        self.base.mkdir(mode=0o700)
        for target in (self.base, self.base / auto.RUN_LOCK):
            if target != self.base:
                target.touch(mode=0o600)
            fd = os.open(target, os.O_RDONLY)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertEqual(self.acquire()[0]['reason'], 'LOCK_BUSY')
            finally:
                os.close(fd)
        original_collect = collector.collect

        def manual_first(*args, **kwargs):
            original_collect('manual', [CODE], FIRST, FIRST, [FIRST],
                             client_factory=lambda: FakeClient([page(CODE, FIRST)]))
            return original_collect(*args, **kwargs)

        with patch.object(collector, 'collect', side_effect=manual_first):
            result, calls = self.acquire()
        self.assertEqual((result['reason'], calls), ('COVERAGE_CHANGED', []))
        self.load.assert_not_called()
        result, calls = self.acquire(page(CODE, THIRD))
        self.assertEqual((result['saved_rows'], calls[0]['from']), (1, THIRD))

    def test_requires_all_approvals(self):
        for flag in ('usage_rights_confirmed', 'direct_api_approved', 'exclusive_schedule_confirmed'):
            self.config[flag] = False
            self.assertEqual(self.acquire()[0]['reason'], 'EXECUTION_APPROVAL_REQUIRED')
            self.config[flag] = True
        self.assertFalse(self.base.exists())
        self.load.assert_not_called()

    def test_automatic_calendar_shared_connection_and_no_duplicate_bars(self):
        from research.small_mvp.jquants_auto_calendar import CALENDAR_ENDPOINT
        from research.scanner.jquants_v2_connection import ENDPOINT
        from unittest.mock import Mock
        receipt = {'retrieved_at': '2024-01-08T12:00:00+09:00',
                   'response_body_sha256': 'a' * 64, 'response_body_bytes': 100}
        client = Mock()
        client._page.side_effect = [({'data': self.calendar['days'][:2], 'pagination_key': 'next'}, receipt),
                                    ({'data': self.calendar['days'][2:]}, receipt),
                                    (page(CODE, FIRST, THIRD), receipt)]
        self.connection.return_value = client
        result = auto.run(self.config, None, execute=True)
        self.assertEqual((result['status'], result['saved_rows']), ('COMPLETE', 2))
        self.connection.assert_called_once_with('synthetic', rpm=4, max_attempts=1)
        calls = client._page.call_args_list
        self.assertEqual([c.kwargs.get('endpoint', ENDPOINT) for c in calls],
                         [CALENDAR_ENDPOINT, CALENDAR_ENDPOINT, ENDPOINT])
        self.assertEqual(calls[1].args[0]['pagination_key'], 'next')
        self.assertEqual(calls[2].args[0], {'code': CODE, 'from': FIRST, 'to': THIRD})
        original = self.originals()
        client._page.reset_mock()
        client._page.side_effect = [({'data': self.calendar['days']}, receipt)]
        self.assertEqual(auto.run(self.config, None, execute=True)['status'], 'NO_OP')
        client._page.assert_called_once()
        self.assertEqual(self.originals(), original)

    def test_automatic_calendar_guard_and_failure_no_bars(self):
        from unittest.mock import Mock
        self.assertEqual(auto.run(self.config, None)['reason'], 'CALENDAR_REQUIRED_FOR_DRY_RUN')
        for key in ('usage_rights_confirmed', 'direct_api_approved', 'exclusive_schedule_confirmed'):
            for value in (False, None, 'true', 1):
                self.config[key] = value
                self.assertEqual(auto.run(self.config, None, execute=True)['reason'],
                                 'EXECUTION_APPROVAL_REQUIRED')
            self.config[key] = True
        self.load.assert_not_called()
        self.connection.assert_not_called()
        receipt = {'retrieved_at': '2024-01-08T12:00:00+09:00',
                   'response_body_sha256': 'a' * 64, 'response_body_bytes': 100}
        for payload in ({'data': self.calendar['days'][:-1]}, {'data': []}):
            client = Mock()
            client._page.return_value = (payload, receipt)
            self.connection.return_value = client
            result = auto.run(self.config, None, execute=True)
            self.assertEqual(result['reason'], 'INVALID_API_CALENDAR')
            self.assertEqual(result['saved_rows'], 0)
            client._page.assert_called_once()
        client = Mock()
        client._page.side_effect = [({'data': self.calendar['days'][:1], 'pagination_key': 'next'}, receipt),
                                    auto.ApiError(429)]
        self.connection.return_value = client
        result = auto.run(self.config, None, execute=True)
        self.assertEqual((result['reason'], result['saved_rows']), ('HTTP_429', 0))
        self.assertEqual(client._page.call_count, 2)
        self.assertFalse(self.originals())

    def test_automatic_calendar_collector_busy_no_connection(self):
        self.base.mkdir(mode=0o700)
        fd = os.open(self.base, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(auto.run(self.config, None, execute=True)['reason'], 'LOCK_BUSY')
        finally:
            os.close(fd)
        self.load.assert_not_called()
        self.connection.assert_not_called()
