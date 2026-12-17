"""Independent synthetic metadata only. No production imports, IO or live adapter."""
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, timezone
import hashlib
import json
import re

JST = timezone(timedelta(hours=9))


def _utc(value):
    if type(value) is not datetime or type(value.tzinfo) is not timezone:
        raise ValueError('SYNTHETIC_AWARE_CLOCK_REQUIRED')
    value = value.astimezone(timezone.utc)
    if value.year != 2040:
        raise ValueError('SYNTHETIC_2040_REQUIRED')
    return value


@dataclass(frozen=True)
class SyntheticMetadata:
    local_receipt_utc: datetime
    provider_snapshot_as_of: datetime
    provider_version: str = 'SYNTHETIC_FAKE_V1'
    synthetic_count: int = 0
    cache: str = 'UNKNOWN'

    def __post_init__(self):
        for name in ('local_receipt_utc', 'provider_snapshot_as_of'):
            object.__setattr__(self, name, _utc(getattr(self, name)))
        if (type(self.provider_version) is not str
                or not re.fullmatch(r'SYNTHETIC_FAKE_V[0-9]{1,4}', self.provider_version)
                or type(self.synthetic_count) is not int or not 0 <= self.synthetic_count <= 10000
                or type(self.cache) is not str
                or self.cache not in ('UNKNOWN', 'HIT', 'MISS', 'STALE', 'BYPASS')):
            raise ValueError('SYNTHETIC_METADATA_REQUIRED')

    @property
    def digest(self):
        payload = asdict(self)
        for name in ('local_receipt_utc', 'provider_snapshot_as_of'):
            payload[name] = payload[name].isoformat(timespec='microseconds')
        payload['schema'] = 'SYNTHETIC_METADATA_ONLY_V1'
        return hashlib.sha256(json.dumps(payload, sort_keys=True,
                            separators=(',', ':'), ensure_ascii=True).encode('ascii')).hexdigest()


@dataclass(frozen=True)
class GateStatus:
    state: str
    observation_state: str
    reasons: tuple
    digest: str | None = None
    coverage: str = 'UNKNOWN'
    historical_first_seen: str = 'UNVERIFIABLE'
    absence_inferred: bool = False
    external_ai_allowed: bool = False
    jev_allowed: bool = False
    live_forecast: str = 'NO_GO'


def evaluate(metadata=None, *, lock_at):
    """No caller switch can certify provider coverage or historical first seen.

    Receipt is explicit caller-supplied synthetic evidence, not an attestation.
    Provider snapshot and cache status never replace that local observation.
    """
    try:
        lock = _utc(lock_at)
        if lock.astimezone(JST).time().isoformat() != '21:00:00':
            raise ValueError('LOCK_REQUIRED')
        if metadata is None:
            return GateStatus('DRY_RUN_NO_DATA', 'DRY_RUN_NO_DATA', ('NO_DATA',))
        if type(metadata) is not SyntheticMetadata:
            raise ValueError('TYPED_METADATA_REQUIRED')
        reasons = {'UNVERIFIED_PROVIDER_COVERAGE', 'HISTORICAL_FIRST_SEEN_UNVERIFIABLE'}
        if metadata.local_receipt_utc >= lock:
            reasons.add('LOCAL_RECEIPT_NOT_BEFORE_EXCLUSIVE_LOCK')
        if metadata.provider_snapshot_as_of > metadata.local_receipt_utc:
            reasons.add('PROVIDER_SNAPSHOT_AFTER_RECEIPT')
        return GateStatus('HOLD_UNKNOWN_COVERAGE', 'OBSERVED_METADATA_ONLY',
                          tuple(sorted(reasons)), metadata.digest)
    except Exception:
        return GateStatus('HOLD_UNKNOWN_COVERAGE', 'DRY_RUN_NO_DATA', ('INVALID_SYNTHETIC_INPUT',))
