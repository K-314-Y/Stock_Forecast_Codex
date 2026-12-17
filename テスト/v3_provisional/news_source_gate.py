"""Pure metadata-only synthetic PIT gate. No IO, collection, or trading."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import re

JST = timezone(timedelta(hours=9))


def aware(value):
    if type(value) is not datetime or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("AWARE_CLOCK_REQUIRED")
    return value.astimezone(timezone.utc)


def identifier(value, prefix):
    if type(value) is not str or not re.fullmatch(prefix + r"_FAKE_[A-Z0-9]{1,24}", value):
        raise ValueError("SYNTHETIC_ID_REQUIRED")


def digest_value(value):
    if type(value) is not str or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ValueError("SHA256_REQUIRED")


def lock_window(lock_at):
    lock = aware(lock_at)
    local = lock.astimezone(JST)
    if (local.hour, local.minute, local.second, local.microsecond) != (21, 0, 0, 0):
        raise ValueError("FIXED_2100_JST_LOCK_REQUIRED")
    return local.replace(hour=15, minute=30), lock


@dataclass(frozen=True)
class Rights:
    local_use: bool = False
    local_storage: bool = False
    external_transfer: bool = False
    version: str = "RIGHTS_FAKE_A"
    known_at: datetime | None = None

    def __post_init__(self):
        identifier(self.version, "RIGHTS")
        if any(type(x) is not bool for x in (self.local_use, self.local_storage, self.external_transfer)):
            raise ValueError("BOOLEAN_RIGHTS_REQUIRED")
        if self.known_at is not None:
            aware(self.known_at)


@dataclass(frozen=True)
class SourceCandidate:
    source_id: str
    event_id: str
    edition_id: str
    issuer_ids: tuple
    digest: str
    published_at: datetime
    seen_at: datetime
    available_at: datetime
    recorded_at: datetime
    mapping_known_at: datetime | None
    rights: Rights
    pit_edition_id: str | None = None
    pit_verified_at: datetime | None = None
    category: str = "unknown"
    material_disclosure: bool = False
    synthetic_only: bool = True

    def __post_init__(self):
        for prefix, value in (("SRC", self.source_id), ("NEWS", self.event_id), ("REV", self.edition_id)):
            identifier(value, prefix)
        if type(self.issuer_ids) is not tuple or len(set(self.issuer_ids)) != len(self.issuer_ids):
            raise ValueError("IMMUTABLE_UNIQUE_ISSUERS_REQUIRED")
        for issuer in self.issuer_ids:
            identifier(issuer, "ISSUER")
        digest_value(self.digest)
        if type(self.rights) is not Rights or self.synthetic_only is not True:
            raise ValueError("SYNTHETIC_METADATA_ONLY")
        if type(self.material_disclosure) is not bool or type(self.category) is not str:
            raise ValueError("INVALID_CATEGORY_METADATA")
        for t in (self.published_at, self.seen_at, self.available_at, self.recorded_at):
            aware(t)
        for t in (self.mapping_known_at, self.pit_verified_at):
            if t is not None:
                aware(t)
        if self.pit_edition_id is not None:
            identifier(self.pit_edition_id, "REV")


@dataclass(frozen=True)
class Coverage:
    source_id: str
    start: datetime
    end: datetime
    status: str
    recorded_at: datetime

    def __post_init__(self):
        identifier(self.source_id, "SRC")
        if aware(self.start) >= aware(self.end):
            raise ValueError("INVALID_COVERAGE_INTERVAL")
        aware(self.recorded_at)
        if self.status not in ("VERIFIED_OK", "UNKNOWN", "OUTAGE"):
            raise ValueError("INVALID_COVERAGE_STATUS")


def coverage_reasons(required_sources, coverage, lock_at):
    start, lock = lock_window(lock_at)
    start = aware(start)
    if type(required_sources) is not tuple or not required_sources or len(set(required_sources)) != len(required_sources):
        raise ValueError("REQUIRED_SOURCES_MUST_BE_FROZEN_NONEMPTY")
    if type(coverage) is not tuple or any(type(x) is not Coverage for x in coverage):
        raise ValueError("TYPED_COVERAGE_REQUIRED")
    reasons = set()
    for source in required_sources:
        identifier(source, "SRC")
        spans = []
        for row in coverage:
            if row.source_id != source or aware(row.end) <= start or aware(row.start) >= lock:
                continue
            if aware(row.recorded_at) >= lock:
                reasons.add("COVERAGE_NOT_KNOWN_AT_LOCK")
            elif row.status != "VERIFIED_OK":
                reasons.add("SOURCE_OUTAGE_OR_UNKNOWN")
            else:
                spans.append((max(start, aware(row.start)), min(lock, aware(row.end))))
        cursor = start
        for left, right in sorted(spans):
            if left > cursor:
                break
            cursor = max(cursor, right)
        if cursor < lock:
            reasons.add("SOURCE_COVERAGE_GAP")
    return tuple(sorted(reasons))


@dataclass(frozen=True)
class GateDecision:
    status: str
    reasons: tuple
    external_allowed: bool = False


def gate(candidate, *, lock_at, required_sources, coverage, require_external=False):
    """VERIFIED_OK means synthetic metadata passed; never certifies news absence.

    Coverage is [15:30,21:00); evidence must already be recorded before lock.
    A full-window certificate here is an asserted synthetic input, not proof
    that a real source can attest the final instant before the cutoff.
    """
    if type(candidate) is not SourceCandidate or type(require_external) is not bool:
        raise ValueError("TYPED_REQUEST_REQUIRED")
    _, lock = lock_window(lock_at)
    reasons = set(coverage_reasons(required_sources, coverage, lock_at))
    if candidate.source_id not in required_sources:
        reasons.add("SOURCE_NOT_REGISTERED")
    clocks = tuple(map(aware, (candidate.published_at, candidate.seen_at,
                              candidate.available_at, candidate.recorded_at)))
    if not clocks[0] <= clocks[1] <= clocks[2] <= clocks[3]:
        reasons.add("INCONSISTENT_TIMELINE")
    if any(t >= lock for t in clocks):
        reasons.add("NOT_STRICTLY_BEFORE_LOCK")
    if not candidate.issuer_ids or candidate.mapping_known_at is None or aware(candidate.mapping_known_at) >= lock:
        reasons.add("ISSUER_MAPPING_UNKNOWN_AT_LOCK")
    rights = candidate.rights
    rights_known = rights.known_at is not None and aware(rights.known_at) < lock
    if not rights_known or not rights.local_use or not rights.local_storage:
        reasons.add("LOCAL_RIGHTS_UNVERIFIED")
    external = rights_known and rights.local_use and rights.local_storage and rights.external_transfer
    if require_external and not external:
        reasons.add("EXTERNAL_TRANSFER_UNVERIFIED")
    if (candidate.pit_edition_id != candidate.edition_id or candidate.pit_verified_at is None
            or aware(candidate.pit_verified_at) >= lock
            or aware(candidate.pit_verified_at) < clocks[2]):
        reasons.add("EDITION_PIT_UNVERIFIED")
    return GateDecision("HOLD" if reasons else "VERIFIED_OK", tuple(sorted(reasons)), bool(external and not reasons))
