"""Only invented status tokens and synthetic-only TDnet Assembly objects."""
import contextlib
import io
from dataclasses import FrozenInstanceError, replace
from unittest import TestCase
from unittest.mock import patch

import news_source_readiness_bridge as bridge
from news_source_gate import GateDecision
from tdnet_index_adapter import Assembly


def page_evidence(*, complete=True, status='HOLD', coverage='UNKNOWN'):
    return Assembly((), complete, coverage, status, ())


class BridgeTests(TestCase):
    def assert_held(self, **kwargs):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            result = bridge.assess_disclosure_readiness(**kwargs)
        self.assertEqual(out.getvalue(), '')
        self.assertIs(type(result), GateDecision)
        self.assertEqual(result.status, 'HOLD')
        self.assertIs(result.external_allowed, False)
        self.assertEqual(result.reasons, tuple(sorted(set(result.reasons))))
        self.assertIn('SOURCE_COVERAGE_UNVERIFIED', result.reasons)
        self.assertIn('EDITION_PIT_UNVERIFIED', result.reasons)
        self.assertIn('CORRECTION_LINEAGE_UNVERIFIED', result.reasons)
        self.assertIn('EXTERNAL_TRANSFER_UNVERIFIED', result.reasons)
        return result

    def test_no_sources_is_explicit_hold(self):
        x = self.assert_held()
        self.assertIn('ZENITH_RECEIPT_NOT_AUDITED', x.reasons)
        self.assertIn('TDNET_NO_PAGE_EVIDENCE', x.reasons)

    def test_zenith_local_receipt_audit_is_not_pit_or_rights(self):
        x = self.assert_held(zenith_audit=bridge.AUDITED_LOCAL_ONLY)
        self.assertIn('ZENITH_METADATA_ONLY_NO_PIT', x.reasons)

    def test_zenith_audit_hold(self):
        x = self.assert_held(zenith_audit=bridge.AUDIT_FAILED)
        self.assertIn('ZENITH_RECEIPT_HOLD', x.reasons)

    def test_forged_zenith_audit_claim_rejected(self):
        for x in ('VERIFIED_OK', 'AUDIT_PIT_VERIFIED', 'RECEIPT_WRITTEN',
                  'AUDIT_LOCAL_METADATA_ONLY_NO_PIT\n', '', None,
                  True, 1, [], {}, object()):
            with self.subTest(kind=type(x).__name__):
                result = self.assert_held(zenith_audit=x)
                self.assertIn(('ZENITH_RECEIPT_NOT_AUDITED' if x is None
                               else 'ZENITH_AUDIT_INVALID'), result.reasons)

    def test_terminal_tdnet_pagination_still_holds(self):
        x = self.assert_held(zenith_audit=bridge.AUDITED_LOCAL_ONLY,
                             tdnet_assembly=page_evidence())
        self.assertIn('TDNET_SYNTHETIC_PAGE_EVIDENCE_ONLY', x.reasons)
        self.assertNotIn('TDNET_PAGINATION_INCOMPLETE', x.reasons)

    def test_partial_tdnet_pagination_holds(self):
        x = self.assert_held(tdnet_assembly=page_evidence(complete=False))
        self.assertIn('TDNET_PAGINATION_INCOMPLETE', x.reasons)

    def test_forged_tdnet_completeness_does_not_override_hold(self):
        for c in ('VERIFIED', 'OK', 'COMPLETE', None, 1, True):
            x = self.assert_held(tdnet_assembly=page_evidence(coverage=c, status='VERIFIED_OK'))
            self.assertIn('TDNET_UNVERIFIED_CLAIM', x.reasons)

    def test_invalid_assembly_never_inspected(self):
        class Secret:
            def __getattr__(self, _):
                raise AssertionError('NO_PRIVATE_FIELDS')
            def __repr__(self):
                raise AssertionError('NO_PRIVATE_REPR')
        for x in (Secret(), {'observations': 'SECRET'}, (), 'COMPLETE'):
            result = self.assert_held(tdnet_assembly=x)
            self.assertIn('TDNET_INVALID_ASSEMBLY', result.reasons)

    def test_tdnet_nested_secret_never_transferred(self):
        secret = 'PRIVATE_SYNTHETIC_DO_NOT_SHARE'
        assembly = Assembly((secret,), True, 'UNKNOWN', 'HOLD', (secret,))
        decision = self.assert_held(tdnet_assembly=assembly)
        self.assertNotIn(secret, repr(decision))
        self.assertNotIn('observations', repr(decision))

    def test_action_cannot_authorize_model_or_forecast(self):
        for action in bridge.ACTIONS:
            with self.subTest(action=action):
                self.assert_held(zenith_audit=bridge.AUDITED_LOCAL_ONLY,
                                 tdnet_assembly=page_evidence(), action=action)
        for action in ('PRODUCTION', 'ALLOW', None, True, [], object()):
            x = self.assert_held(action=action)
            self.assertIn('INVALID_ACTION', x.reasons)

    def test_decision_is_immutable(self):
        x = self.assert_held()
        with self.assertRaises(FrozenInstanceError):
            x.status = 'VERIFIED_OK'

    def test_no_file_network_private_audit_or_news_gate_calls(self):
        # Explicitly don't read the private receipt in this pure bridge.
        with contextlib.ExitStack() as stack:
            guards = [stack.enter_context(patch(name, side_effect=AssertionError('NO_IO')))
                      for name in ('builtins.open', 'os.open', 'socket.socket',
                                   # Private receipt module is intentionally absent in this source-only copy.
                                   'news_source_gate.gate')]
            self.assert_held(zenith_audit=bridge.AUDITED_LOCAL_ONLY,
                             tdnet_assembly=page_evidence(), action='EXTERNAL_MODEL')
            for guard in guards:
                guard.assert_not_called()

    def test_no_private_payload_arguments_accepted(self):
        with self.assertRaises(TypeError):
            bridge.assess_disclosure_readiness(article='FAKE_SECRET')
        with self.assertRaises(TypeError):
            bridge.assess_disclosure_readiness(received_at='2026-10-23T08:00:00Z')

    def test_two_sources_never_promote_each_other(self):
        first = self.assert_held(zenith_audit=bridge.AUDITED_LOCAL_ONLY)
        second = self.assert_held(tdnet_assembly=page_evidence())
        combined = self.assert_held(zenith_audit=bridge.AUDITED_LOCAL_ONLY,
                                    tdnet_assembly=page_evidence())
        for x in (first, second, combined):
            self.assertEqual(x.status, 'HOLD')
            self.assertIs(x.external_allowed, False)

    def test_synthetic_row_presence_changes_diagnosis_not_permission(self):
        from test_tdnet_index_adapter import page as fake_page
        from tdnet_index_adapter import assemble_synthetic_pages
        empty = assemble_synthetic_pages((fake_page({'data': []}),))
        populated = assemble_synthetic_pages((fake_page(),))
        empty_result = self.assert_held(tdnet_assembly=empty)
        populated_result = self.assert_held(tdnet_assembly=populated)
        self.assertIn('TDNET_EMPTY_SYNTHETIC_SAMPLE', empty_result.reasons)
        self.assertNotIn('TDNET_SYNTHETIC_ROWS_OBSERVED', empty_result.reasons)
        self.assertIn('TDNET_SYNTHETIC_ROWS_OBSERVED', populated_result.reasons)
        self.assertNotIn('TDNET_EMPTY_SYNTHETIC_SAMPLE', populated_result.reasons)
        self.assertIn('SOURCE_COVERAGE_UNVERIFIED', populated_result.reasons)

    def test_cursor_loop_mutation_changes_diagnosis(self):
        base = page_evidence(complete=False)
        loop = replace(base, reasons=('CONTINUOUS_COVERAGE_UNPROVEN',
                                      'CURSOR_LOOP'))
        before = self.assert_held(tdnet_assembly=base)
        after = self.assert_held(tdnet_assembly=loop)
        self.assertNotIn('TDNET_CURSOR_LOOP', before.reasons)
        self.assertIn('TDNET_CURSOR_LOOP', after.reasons)
        self.assertEqual((before.status, after.status), ('HOLD', 'HOLD'))

    def test_conflicting_revision_and_source_contract_are_distinguished(self):
        base = page_evidence()
        for anomaly in ('CONFLICTING_DISCNO_OBSERVATIONS',
                        'SOURCE_CONTRACT_CHANGED',
                        'NONMONOTONIC_RECEIPTS'):
            with self.subTest(anomaly=anomaly):
                decision = self.assert_held(
                    tdnet_assembly=replace(
                        base, reasons=('CONTINUOUS_COVERAGE_UNPROVEN', anomaly)))
                self.assertIn('TDNET_' + anomaly, decision.reasons)

    def test_untrusted_reason_never_leaks_to_output(self):
        secret = 'PRIVATE_SYNTHETIC_DOCID_OR_TOKEN'
        bad = replace(page_evidence(), reasons=(secret, 'CURSOR_LOOP'))
        decision = self.assert_held(tdnet_assembly=bad)
        self.assertIn('TDNET_UNVERIFIED_CLAIM', decision.reasons)
        self.assertIn('TDNET_CURSOR_LOOP', decision.reasons)
        self.assertNotIn(secret, repr(decision))
        for wrong_type in ('wrong tuple type', [secret], None, (1,), (True,)):
            with self.subTest(reason_type=type(wrong_type).__name__):
                result = self.assert_held(
                    tdnet_assembly=replace(bad, reasons=wrong_type))
                self.assertIn('TDNET_UNVERIFIED_CLAIM', result.reasons)
                self.assertNotIn(secret, repr(result))

    def test_malformed_synthetic_rows_never_count_as_observed(self):
        bad = replace(page_evidence(), observations=('PRIVATE_SYNTHETIC_TITLE',))
        result = self.assert_held(tdnet_assembly=bad)
        self.assertIn('TDNET_INVALID_SYNTHETIC_OBSERVATIONS', result.reasons)
        self.assertNotIn('TDNET_SYNTHETIC_ROWS_OBSERVED', result.reasons)
        self.assertNotIn('PRIVATE_SYNTHETIC_TITLE', repr(result))
