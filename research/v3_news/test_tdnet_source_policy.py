"""Invented manual evidence only; no actual contracts, credentials or data."""
from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timedelta, timezone
import unittest

from tdnet_source_policy import (EntitlementEvidence, Purpose, Scope,
                                 UserAttestation, evaluate)

T = datetime(2040, 4, 2, 7, tzinfo=timezone.utc)


def proof(**changes):
    values = dict(plan='LIGHT', plan_valid=True, tdnet_addon_valid=True,
                  manually_verified=True, private_metadata_permission=True,
                  storage_permission=True, observed_at=T - timedelta(days=1),
                  contract_version='SYNTHETIC_FAKE_CONTRACT_1')
    values.update(changes)
    return EntitlementEvidence(**values)


class PolicyTests(unittest.TestCase):
    def test_default_deny(self):
        self.assertEqual(evaluate(at=T).status, 'HOLD')

    def test_attestation_is_not_proof(self):
        self.assertFalse(evaluate(at=T, attestation=UserAttestation(True)).allowed)

    def test_light_not_addon(self):
        self.assertFalse(evaluate(proof(tdnet_addon_valid=False), at=T).allowed)

    def test_premium_not_addon(self):
        self.assertFalse(evaluate(proof(plan='PREMIUM', tdnet_addon_valid=False), at=T).allowed)

    def test_unverified_assertions_denied(self):
        self.assertFalse(evaluate(proof(manually_verified=False), at=T).allowed)

    def test_invalid_plan_denied(self):
        self.assertFalse(evaluate(proof(plan_valid=False), at=T).allowed)

    def test_unknown_plan_denied(self):
        self.assertFalse(evaluate(proof(plan='UNKNOWN'), at=T).allowed)

    def test_academic_denied_even_all_flags(self):
        self.assertFalse(evaluate(proof(external_model_permission=True), at=T,
                                  purpose=Purpose.ACADEMIC).allowed)

    def test_commercial_denied(self):
        self.assertFalse(evaluate(proof(), at=T, purpose=Purpose.COMMERCIAL).allowed)

    def test_redistribution_denied(self):
        self.assertFalse(evaluate(proof(external_model_permission=True), at=T,
                                  scope=Scope.REDISTRIBUTION).allowed)

    def test_external_addon_not_enough(self):
        self.assertFalse(evaluate(proof(), at=T, scope=Scope.EXTERNAL_MODEL).allowed)

    def test_external_explicit_separate_permission(self):
        self.assertTrue(evaluate(proof(external_model_permission=True), at=T,
                                 scope=Scope.EXTERNAL_MODEL).allowed)

    def test_metadata_and_storage_separate(self):
        evidence = proof(storage_permission=False)
        self.assertTrue(evaluate(evidence, at=T).allowed)
        self.assertFalse(evaluate(evidence, at=T, scope=Scope.STORAGE).allowed)

    def test_no_local_permission(self):
        self.assertFalse(evaluate(proof(private_metadata_permission=False), at=T).allowed)

    def test_evidence_future(self):
        self.assertFalse(evaluate(proof(observed_at=T+timedelta(seconds=1)), at=T).allowed)

    def test_evidence_absent(self):
        self.assertFalse(evaluate(proof(observed_at=None), at=T).allowed)

    def test_contract_unknown(self):
        self.assertFalse(evaluate(proof(contract_version='UNKNOWN'), at=T).allowed)

    def test_expiry_exact(self):
        self.assertFalse(evaluate(proof(expires_at=T), at=T).allowed)

    def test_valid_before_expiry(self):
        self.assertTrue(evaluate(proof(expires_at=T+timedelta(seconds=1)), at=T).allowed)

    def test_invalid_validity(self):
        with self.assertRaises(ValueError):
            proof(expires_at=T-timedelta(days=2))

    def test_naive_clock_rejected(self):
        with self.assertRaises(ValueError):
            evaluate(proof(), at=T.replace(tzinfo=None))

    def test_non_utc_clock_rejected(self):
        with self.assertRaises(ValueError):
            evaluate(proof(), at=T.astimezone(timezone(timedelta(hours=9))))

    def test_bool_not_integer(self):
        with self.assertRaises(ValueError):
            proof(plan_valid=1)

    def test_attestation_not_evidence(self):
        with self.assertRaises(ValueError):
            evaluate(UserAttestation(True), at=T)

    def test_immutable(self):
        with self.assertRaises(FrozenInstanceError):
            proof().plan = 'PREMIUM'

    def test_unknown_purpose_not_coerced(self):
        with self.assertRaises(ValueError):
            evaluate(proof(), at=T, purpose='PRIVATE')

    def test_no_arbitrary_contract_payload(self):
        with self.assertRaises(ValueError):
            proof(contract_version='not a contract\n')


if __name__ == '__main__':
    unittest.main()


class OfficialBasePlanEntitlementRegression(unittest.TestCase):
    def test_free_plan_never_permitted_even_with_forged_addon(self):
        from dataclasses import replace
        from tdnet_source_policy import evaluate
        fake = replace(proof(), plan='FREE')
        result = evaluate(fake, at=T)
        self.assertFalse(result.allowed)
        self.assertIn('BASE_PLAN_NOT_ELIGIBLE_FOR_ADDON', result.reasons)
