"""Manual, fail-closed evidence evaluation; no entitlement discovery or secrets."""
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
import re


class Purpose(Enum):
    PRIVATE = 'PRIVATE'
    ACADEMIC = 'ACADEMIC'
    COMMERCIAL = 'COMMERCIAL'


class Scope(Enum):
    LOCAL_METADATA = 'LOCAL_METADATA'
    STORAGE = 'STORAGE'
    EXTERNAL_MODEL = 'EXTERNAL_MODEL'
    REDISTRIBUTION = 'REDISTRIBUTION'


def utc(value):
    if (type(value) is not datetime or value.tzinfo is None or
            value.utcoffset() != timezone.utc.utcoffset(value)):
        raise ValueError('UTC_AWARE_CLOCK_REQUIRED')
    return value.astimezone(timezone.utc)


@dataclass(frozen=True)
class UserAttestation:
    """A user assertion is deliberately not accepted as verified evidence."""
    claims_addon: bool = False

    def __post_init__(self):
        if type(self.claims_addon) is not bool:
            raise ValueError('BOOLEAN_REQUIRED')


@dataclass(frozen=True)
class EntitlementEvidence:
    plan: str = 'UNKNOWN'
    plan_valid: bool = False
    tdnet_addon_valid: bool = False
    manually_verified: bool = False
    private_metadata_permission: bool = False
    storage_permission: bool = False
    external_model_permission: bool = False
    observed_at: datetime | None = None
    contract_version: str = 'UNKNOWN'
    expires_at: datetime | None = None

    def __post_init__(self):
        if self.plan not in ('UNKNOWN', 'FREE', 'LIGHT', 'STANDARD', 'PREMIUM'):
            raise ValueError('INVALID_PLAN')
        flags = (self.plan_valid, self.tdnet_addon_valid, self.manually_verified,
                 self.private_metadata_permission, self.storage_permission,
                 self.external_model_permission)
        if any(type(v) is not bool for v in flags):
            raise ValueError('BOOLEAN_REQUIRED')
        if (type(self.contract_version) is not str or
                not re.fullmatch(r'[A-Za-z0-9_.-]{1,80}', self.contract_version)):
            raise ValueError('CONTRACT_IDENTIFIER_REQUIRED')
        if self.observed_at is not None:
            utc(self.observed_at)
        if self.expires_at is not None:
            utc(self.expires_at)
            if self.observed_at is None or self.expires_at <= self.observed_at:
                raise ValueError('INVALID_VALIDITY_INTERVAL')


@dataclass(frozen=True)
class Decision:
    status: str
    reasons: tuple[str, ...]

    @property
    def allowed(self):
        return self.status == 'ALLOW_SYNTHETIC_ONLY'


def evaluate(evidence=None, *, at, purpose=Purpose.PRIVATE,
             scope=Scope.LOCAL_METADATA, attestation=None):
    """Manual flags model evidence, never prove actual contracts or rights.

    No plan implies the add-on. Non-private purposes and redistribution have
    no verified legal path here, even if all boolean assertions are supplied.
    """
    utc(at)
    if type(purpose) is not Purpose or type(scope) is not Scope:
        raise ValueError('TYPED_PURPOSE_AND_SCOPE_REQUIRED')
    if attestation is not None and type(attestation) is not UserAttestation:
        raise ValueError('TYPED_ATTESTATION_REQUIRED')
    if evidence is None:
        evidence = EntitlementEvidence()
    if type(evidence) is not EntitlementEvidence:
        raise ValueError('MANUAL_EVIDENCE_REQUIRED')
    reasons = []
    if purpose is not Purpose.PRIVATE:
        reasons.append('NONPRIVATE_SCOPE_UNVERIFIED')
    if scope is Scope.REDISTRIBUTION:
        reasons.append('REDISTRIBUTION_UNVERIFIED')
    if evidence.plan not in ('LIGHT', 'STANDARD', 'PREMIUM'):
        reasons.append('BASE_PLAN_NOT_ELIGIBLE_FOR_ADDON')
    if not (evidence.manually_verified and evidence.plan_valid and
            evidence.plan != 'UNKNOWN' and evidence.tdnet_addon_valid):
        reasons.append('ENTITLEMENT_UNVERIFIED')
    if (evidence.observed_at is None or evidence.observed_at > at or
            evidence.contract_version == 'UNKNOWN'):
        reasons.append('EVIDENCE_NOT_KNOWN')
    if evidence.expires_at is not None and at >= evidence.expires_at:
        reasons.append('EVIDENCE_EXPIRED')
    if not evidence.private_metadata_permission:
        reasons.append('LOCAL_METADATA_UNVERIFIED')
    if scope in (Scope.STORAGE, Scope.EXTERNAL_MODEL) and not evidence.storage_permission:
        reasons.append('STORAGE_UNVERIFIED')
    if scope is Scope.EXTERNAL_MODEL and not evidence.external_model_permission:
        reasons.append('EXTERNAL_MODEL_UNVERIFIED')
    return Decision('HOLD' if reasons else 'ALLOW_SYNTHETIC_ONLY', tuple(reasons))
