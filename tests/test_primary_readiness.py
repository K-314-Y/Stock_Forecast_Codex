"""Read-only readiness regressions using isolated synthetic local artifacts."""
import hashlib
import unittest
from datetime import timedelta
from unittest.mock import patch

from engine import primary_readiness as readiness
from engine import forward_trial_inputs as inputs
from engine import fresh_bridge as fresh
from tests import test_fresh_ephemeral as fixtures


class ReadinessTests(unittest.TestCase):
    setUp = fixtures.EphemeralFreshTests.setUp
    write = fixtures.EphemeralFreshTests.write

    def image(self):
        return {str(p.relative_to(self.root)): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in self.root.rglob('*') if p.is_file()}

    def assess(self, target=fixtures.TARGET):
        before = self.image()
        with patch.object(fresh, 'capture_fresh_close', side_effect=AssertionError('NO_FETCH')):
            result = readiness.assess_primary(target)
        self.assertEqual(before, self.image())
        for fetch in self.fetches.values():
            fetch.assert_not_called()
        return result

    def test_after_cutoff_still_validates_existing_inputs(self):
        self.clock.return_value = fixtures.NOW + timedelta(hours=2)
        result = self.assess()
        self.assertEqual(result['readiness'], 'BLOCKED')
        self.assertEqual(result['local_inputs'], 'PASS')
        self.assertIn('VALIDATED_CALENDAR_EXHAUSTED', result['blockers'])

    def test_closed_scope_does_not_hide_missing_history_extension(self):
        calendar = dict(jp_sessions=self.calendar['jp_sessions'] + ['2026-10-15'])
        with patch.object(readiness.policy, 'validated_calendar', return_value=calendar):
            result = self.assess('2026-10-15')
        self.assertIn('VALIDATED_HISTORICAL_EXTENSION_MISSING:2026-10-13', result['blockers'])
        self.assertEqual(result['readiness'], 'BLOCKED')
        self.assertEqual(result['local_inputs'], 'BLOCKED')
        self.assertIn('FORECAST_EXECUTION_GATE_CLOSED', result['blockers'])

    def test_contract_failure_does_not_hide_local_inputs(self):
        with patch.object(readiness, 'require_contract', side_effect=ValueError('CONTRACT_BLOCKED')):
            result = self.assess()
        self.assertEqual(result['local_inputs'], 'PASS')
        self.assertEqual(result['readiness'], 'BLOCKED')
        self.assertIn('CONTRACT_BLOCKED', result['blockers'])

    def test_closed_scope_does_not_hide_frozen_dependency_failure(self):
        self.clock.return_value = fixtures.NOW + timedelta(hours=2)
        with patch.object(inputs, '_frozen_candidates', side_effect=ValueError('FROZEN_CANDIDATE_INVALID')):
            with patch.object(inputs, 'load_execution_history') as history:
                result = self.assess()
        history.assert_not_called()
        self.assertEqual(result['local_inputs'], 'BLOCKED')
        self.assertIn('FROZEN_CANDIDATE_INVALID', result['blockers'])

    def test_unknown_session_does_not_guess_previous_or_read_inputs(self):
        with patch.object(inputs, '_frozen_candidates') as frozen:
            result = self.assess('2099-01-01')
        frozen.assert_not_called()
        self.assertEqual(result['readiness'], 'BLOCKED')
        self.assertEqual(result['local_inputs'], 'NOT_CHECKED')
        self.assertIsNone(result['previous_session'])

    def test_eligible_legacy_assessment_keeps_new_live_input_requirement(self):
        result = self.assess()
        self.assertEqual(result['readiness'], 'READY')
        self.assertEqual(result['local_inputs'], 'PASS')
        self.assertEqual(result['previous_session'], fixtures.PREVIOUS)
        self.assertEqual(result['live_inputs'], 'NEW_ONE_USE_EPHEMERAL_RETRIEVAL_REQUIRED')


if __name__ == '__main__':
    unittest.main()
