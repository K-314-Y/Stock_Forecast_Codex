"""Offline, invented evidence contract. No IO, callbacks, SDK, or authenticity claim."""
from dataclasses import dataclass, field, fields, is_dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
import hashlib
import json
import re

from news_source_gate import (SourceCandidate, Rights, Coverage, aware, identifier,
                              digest_value, lock_window, coverage_reasons, gate)
from news_research_pipeline import SyntheticInput, run_pipeline


class IngestStatus(str, Enum):
    ACCEPTED = "ACCEPTED"
    EMPTY_VERIFIED = "EMPTY_VERIFIED"
    UNKNOWN = "UNKNOWN"
    HOLD = "HOLD"


class CoverageStatus(str, Enum):
    VERIFIED_OK = "VERIFIED_OK"
    UNKNOWN = "UNKNOWN"
    OUTAGE = "OUTAGE"


class PublicationBasis(str, Enum):
    AUDITED_PROVIDER_TIMESTAMP = "AUDITED_PROVIDER_TIMESTAMP"
    UNSUPPORTED = "UNSUPPORTED"


class LicenseStatus(str, Enum):
    VALID = "VALID"
    INVALID = "INVALID"


class Reason(str, Enum):
    INVALID_REQUEST = "INVALID_REQUEST"
    SOURCE_UNVERIFIED = "SOURCE_UNVERIFIED"
    COVERAGE_UNVERIFIED = "COVERAGE_UNVERIFIED"
    RECEIPT_REJECTED = "RECEIPT_REJECTED"
    DUPLICATE_OR_OVERWRITE = "DUPLICATE_OR_OVERWRITE"
    LINEAGE_REJECTED = "LINEAGE_REJECTED"
    NOT_KNOWN_AT_LOCK = "NOT_KNOWN_AT_LOCK"
    MANIFEST_MISMATCH = "MANIFEST_MISMATCH"


def _check(condition):
    if not condition:
        raise ValueError("INVALID_SYNTHETIC_EVIDENCE")


def _clock(value):
    _check(type(value) is datetime and type(value.tzinfo) is timezone)
    _check(value.year == 2040 and aware(value).year == 2040)
    return aware(value)


def _ids(values, prefix):
    _check(type(values) is tuple and bool(values))
    for value in values:
        identifier(value, prefix)
    _check(len(set(values)) == len(values))


def _hash(value):
    digest_value(value)


def _primitive(value):
    if type(value) is datetime:
        return _clock(value).isoformat(timespec="microseconds")
    if isinstance(value, Enum):
        return value.value
    if is_dataclass(value):
        return {f.name: _primitive(getattr(value, f.name)) for f in fields(value)}
    if type(value) is tuple:
        return [_primitive(v) for v in value]
    return value


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True,
                      separators=(",", ":"), allow_nan=False)


def _sha(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _sorted_records(records):
    return sorted((_primitive(r) for r in records), key=_json)


@dataclass(frozen=True)
class SourceEvidence:
    source_id: str
    verified_at: datetime
    valid_until: datetime
    provenance_digest: str

    def __post_init__(self):
        identifier(self.source_id, "SRC")
        _check(_clock(self.verified_at) < _clock(self.valid_until))
        _hash(self.provenance_digest)


@dataclass(frozen=True)
class Contract:
    lock_at: datetime
    required_sources: tuple
    allowed_issuers: tuple
    trusted_auditors: tuple

    def __post_init__(self):
        _clock(self.lock_at)
        lock_window(self.lock_at)
        _ids(self.required_sources, "SRC")
        _ids(self.allowed_issuers, "ISSUER")
        _ids(self.trusted_auditors, "AUDIT")
        for name in ("required_sources", "allowed_issuers", "trusted_auditors"):
            object.__setattr__(self, name, tuple(sorted(getattr(self, name))))


@dataclass(frozen=True)
class CoverageClaim:
    source_id: str
    start: datetime
    end: datetime
    status: CoverageStatus
    recorded_at: datetime
    snapshot_at: datetime
    provenance_digest: str

    def __post_init__(self):
        identifier(self.source_id, "SRC")
        _check(_clock(self.start) < _clock(self.end))
        _check(_clock(self.snapshot_at) <= _clock(self.recorded_at))
        _check(type(self.status) is CoverageStatus)
        _hash(self.provenance_digest)

    @property
    def fingerprint(self):
        return _sha(_json(_primitive(self)))


@dataclass(frozen=True)
class CoverageAudit:
    """Separate audit artifact binding the entire claim, not a provider boolean."""
    source_id: str
    claim_fingerprint: str
    auditor_id: str
    recorded_at: datetime
    evidence_digest: str

    def __post_init__(self):
        identifier(self.source_id, "SRC")
        identifier(self.auditor_id, "AUDIT")
        _clock(self.recorded_at)
        _hash(self.claim_fingerprint)
        _hash(self.evidence_digest)


@dataclass(frozen=True)
class LicenseEvidence:
    rights: Rights
    status: LicenseStatus
    valid_until: datetime
    provenance_digest: str

    def __post_init__(self):
        _check(type(self.rights) is Rights and type(self.status) is LicenseStatus)
        _clock(self.rights.known_at)
        _clock(self.valid_until)
        _hash(self.provenance_digest)


@dataclass(frozen=True)
class IssuerMappingEvidence:
    source_id: str
    event_id: str
    edition_id: str
    issuer_ids: tuple
    known_at: datetime
    auditor_id: str
    evidence_digest: str

    def __post_init__(self):
        for p, v in (("SRC", self.source_id), ("NEWS", self.event_id),
                     ("REV", self.edition_id), ("AUDIT", self.auditor_id)):
            identifier(v, p)
        _ids(self.issuer_ids, "ISSUER")
        object.__setattr__(self, "issuer_ids", tuple(sorted(self.issuer_ids)))
        _clock(self.known_at)
        _hash(self.evidence_digest)


@dataclass(frozen=True)
class ProviderReceipt:
    candidate: SourceCandidate = field(repr=False)
    mapping: IssuerMappingEvidence
    license: LicenseEvidence
    publication_basis: PublicationBasis
    publication_evidence_digest: str
    publication_known_at: datetime
    publication_auditor_id: str
    edition_evidence_digest: str
    predecessor_edition_id: str | None = None
    predecessor_digest: str | None = None

    def __post_init__(self):
        c = self.candidate
        _check(type(c) is SourceCandidate and type(self.mapping) is IssuerMappingEvidence
               and type(self.license) is LicenseEvidence)
        _check(type(self.publication_basis) is PublicationBasis)
        _check(c.category in ("earnings_release", "guidance_revision", "buyback",
                             "corporate_action", "material_disclosure", "ordinary",
                             "macro", "routine", "unknown"))
        for t in (c.published_at, c.seen_at, c.available_at, c.recorded_at,
                  c.mapping_known_at, c.pit_verified_at, c.rights.known_at,
                  self.publication_known_at):
            _clock(t)
        identifier(self.publication_auditor_id, "AUDIT")
        for h in (self.publication_evidence_digest, self.edition_evidence_digest):
            _hash(h)
        _check((self.predecessor_edition_id is None) == (self.predecessor_digest is None))
        if self.predecessor_edition_id is not None:
            identifier(self.predecessor_edition_id, "REV")
            _hash(self.predecessor_digest)
        # Issuer sets have no ordering semantics.
        from dataclasses import replace
        object.__setattr__(self, "candidate", replace(c, issuer_ids=tuple(sorted(c.issuer_ids))))


@dataclass(frozen=True)
class RawFixture:
    receipt: ProviderReceipt
    text: str = field(repr=False)

    def __post_init__(self):
        _check(type(self.receipt) is ProviderReceipt)
        _check(type(self.text) is str and len(self.text) <= 1015
               and re.fullmatch(r"SYNTHETIC_FAKE:[A-Z0-9_ ]{1,1000}", self.text) is not None)


@dataclass(frozen=True)
class Manifest:
    canonical_json: str = field(repr=False)
    fingerprint: str

    def __post_init__(self):
        _check(type(self.canonical_json) is str)
        _hash(self.fingerprint)


@dataclass(frozen=True)
class IngestResult:
    status: IngestStatus
    reasons: tuple
    inputs: tuple = field(repr=False)
    coverage: tuple
    exclusions: tuple
    manifest: Manifest | None


def _held(reason):
    return IngestResult(IngestStatus.HOLD, (reason,), (), (), (), None)


def _receipt_ok(receipt, contract):
    c, m, lic = receipt.candidate, receipt.mapping, receipt.license
    lock = _clock(contract.lock_at)
    return (c.source_id in contract.required_sources
            and set(c.issuer_ids) <= set(contract.allowed_issuers)
            and bool(c.issuer_ids)
            and (m.source_id, m.event_id, m.edition_id, m.issuer_ids) ==
                (c.source_id, c.event_id, c.edition_id, c.issuer_ids)
            and m.known_at == c.mapping_known_at
            and m.auditor_id in contract.trusted_auditors
            and receipt.publication_auditor_id in contract.trusted_auditors
            and receipt.publication_basis is PublicationBasis.AUDITED_PROVIDER_TIMESTAMP
            and c.published_at <= receipt.publication_known_at <= c.recorded_at
            and lic.rights == c.rights and lic.status is LicenseStatus.VALID
            and _clock(lic.valid_until) >= lock)


def ingest(fixtures, *, contract, sources, claims, audits):
    """Atomic fail-closed acceptance; HOLD exposes neither text nor rejected metadata.

    All trust anchors and audit artifacts are caller-supplied synthetic evidence.
    A digest binds bytes; it cannot authenticate an auditor or a license.
    """
    try:
        return _ingest(fixtures, contract, sources, claims, audits)
    except Exception:
        return _held(Reason.INVALID_REQUEST)


def _ingest(fixtures, contract, sources, claims, audits):
    _check(type(contract) is Contract)
    for collection, cls in ((fixtures, RawFixture), (sources, SourceEvidence),
                            (claims, CoverageClaim), (audits, CoverageAudit)):
        _check(type(collection) is tuple and len(collection) <= 10000
               and all(type(x) is cls for x in collection))
    start, lock = lock_window(contract.lock_at)
    if (len({s.source_id for s in sources}) != len(sources)
            or {s.source_id for s in sources} != set(contract.required_sources)
            or any(not _clock(s.verified_at) < lock <= _clock(s.valid_until) for s in sources)):
        return _held(Reason.SOURCE_UNVERIFIED)
    claim_keys = {c.fingerprint for c in claims}
    if (len(claim_keys) != len(claims) or len(audits) != len(claims)
            or len({a.claim_fingerprint for a in audits}) != len(audits)
            or {a.claim_fingerprint for a in audits} != claim_keys):
        return _held(Reason.COVERAGE_UNVERIFIED)
    audit_by_key = {a.claim_fingerprint: a for a in audits}
    coverage = []
    for c in claims:
        a = audit_by_key[c.fingerprint]
        if (c.source_id not in contract.required_sources or a.source_id != c.source_id
                or a.auditor_id not in contract.trusted_auditors
                or not _clock(start) <= _clock(c.start) < _clock(c.end) <= lock
                or not _clock(c.recorded_at) <= _clock(a.recorded_at) < lock
                or not lock - timedelta(minutes=5) <= _clock(c.snapshot_at) < lock
                or c.status is not CoverageStatus.VERIFIED_OK):
            return _held(Reason.COVERAGE_UNVERIFIED)
        coverage.append(Coverage(c.source_id, c.start, c.end, c.status.value, a.recorded_at))
    coverage = tuple(sorted(coverage, key=lambda c: _json(_primitive(c))))
    if coverage_reasons(contract.required_sources, coverage, contract.lock_at):
        return _held(Reason.COVERAGE_UNVERIFIED)
    identities, eligible, exclusions = set(), {}, []
    for fixture in fixtures:
        r, c = fixture.receipt, fixture.receipt.candidate
        key = (c.source_id, c.event_id, c.edition_id)
        if key in identities:
            return _held(Reason.DUPLICATE_OR_OVERWRITE)
        identities.add(key)
        if _sha(fixture.text) != c.digest or not _receipt_ok(r, contract):
            return _held(Reason.RECEIPT_REJECTED)
        clocks = (c.published_at, c.seen_at, c.available_at, c.recorded_at)
        if (not all(left <= right for left, right in zip(clocks, clocks[1:]))
                or c.pit_edition_id != c.edition_id
                or not c.available_at <= c.pit_verified_at <= c.recorded_at):
            return _held(Reason.RECEIPT_REJECTED)
        if any(_clock(t) >= lock for t in clocks + (c.mapping_known_at,
                c.pit_verified_at, c.rights.known_at, r.publication_known_at)):
            exclusions.append(key + (Reason.NOT_KNOWN_AT_LOCK.value,))
            continue
        decision = gate(c, lock_at=contract.lock_at, required_sources=contract.required_sources,
                        coverage=coverage)
        if decision.status != "VERIFIED_OK":
            return _held(Reason.RECEIPT_REJECTED)
        eligible.setdefault((c.source_id, c.event_id), []).append(fixture)
    selected = []
    for group in eligible.values():
        by_edition = {f.receipt.candidate.edition_id: f for f in group}
        roots = [f for f in group if f.receipt.predecessor_edition_id is None]
        if len(roots) != 1:
            return _held(Reason.LINEAGE_REJECTED)
        children = {}
        for f in group:
            r, c = f.receipt, f.receipt.candidate
            if r.predecessor_edition_id is None:
                continue
            parent = by_edition.get(r.predecessor_edition_id)
            if parent is None or r.predecessor_edition_id in children:
                return _held(Reason.LINEAGE_REJECTED)
            p = parent.receipt.candidate
            if (r.predecessor_digest != p.digest or not p.recorded_at < c.recorded_at
                    or not p.available_at <= c.available_at):
                return _held(Reason.LINEAGE_REJECTED)
            children[r.predecessor_edition_id] = f
        current, visited = roots[0], set()
        while current.receipt.candidate.edition_id not in visited:
            edition = current.receipt.candidate.edition_id
            visited.add(edition)
            if edition not in children:
                break
            current = children[edition]
        if len(visited) != len(group):
            return _held(Reason.LINEAGE_REJECTED)
        selected.append(SyntheticInput(current.receipt.candidate, current.text))
    selected = tuple(sorted(selected, key=lambda i: (i.candidate.source_id,
                            i.candidate.event_id, i.candidate.edition_id)))
    # A late-only batch is unknown, never verified absence.
    status = (IngestStatus.ACCEPTED if selected else IngestStatus.UNKNOWN if exclusions
              else IngestStatus.EMPTY_VERIFIED)
    payload = {"schema": "SYNTHETIC_INGEST_V1", "contract": _primitive(contract),
               "sources": _sorted_records(sources), "claims": _sorted_records(claims),
               "audits": _sorted_records(audits),
               "receipts": _sorted_records(tuple(f.receipt for f in fixtures)),
               "selected": [_primitive(i.candidate) for i in selected],
               "exclusions": sorted(exclusions), "status": status.value}
    canonical = _json(payload)
    return IngestResult(status, (), selected, coverage, tuple(sorted(exclusions)),
                        Manifest(canonical, _sha(canonical)))


def replay(fixtures, *, manifest, expected_fingerprint, contract, sources, claims, audits):
    """Replay raw synthetic fixtures separately; pin fingerprint outside the manifest."""
    try:
        _hash(expected_fingerprint)
        _check(type(manifest) is Manifest and len(manifest.canonical_json) <= 32000000)
        _check(manifest.fingerprint == expected_fingerprint == _sha(manifest.canonical_json))
        result = ingest(fixtures, contract=contract, sources=sources, claims=claims, audits=audits)
        _check(result.manifest == manifest)
        return result
    except Exception:
        return _held(Reason.MANIFEST_MISMATCH)


def run_ingested_pipeline(fixtures, *, contract, sources, claims, audits):
    """Re-ingest before bridging. No response/client hooks; Jev is never invoked.

    Returns (ingest result, existing pipeline report or None). External rights
    remain independently enforced by run_pipeline, even for offline replay.
    """
    result = ingest(fixtures, contract=contract, sources=sources, claims=claims, audits=audits)
    if result.status not in (IngestStatus.ACCEPTED, IngestStatus.EMPTY_VERIFIED):
        return result, None
    try:
        report = run_pipeline(result.inputs, lock_at=contract.lock_at,
                              required_sources=contract.required_sources, coverage=result.coverage)
        return result, report
    except Exception:
        return _held(Reason.INVALID_REQUEST), None
