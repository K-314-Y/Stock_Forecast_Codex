"""Invented 2040 fixtures only. No files, clocks, providers, or market observations."""
from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timedelta, timezone
import hashlib
import itertools
import unittest

from news_source_gate import JST, Rights, SourceCandidate, gate
from news_research_pipeline import run_pipeline
from news_ingest_evidence import (
    Contract, SourceEvidence, CoverageClaim, CoverageAudit, CoverageStatus,
    LicenseEvidence, LicenseStatus, IssuerMappingEvidence, ProviderReceipt,
    PublicationBasis, RawFixture, IngestStatus, Reason, Manifest,
    ingest, replay, run_ingested_pipeline,
)

LOCK = datetime(2040, 1, 2, 21, tzinfo=JST)
T = LOCK - timedelta(hours=1)
RECENT = LOCK - timedelta(seconds=2)
START = LOCK.replace(hour=15, minute=30)
H = hashlib.sha256(b"SYNTHETIC_FAKE:EVIDENCE").hexdigest()
CONTRACT = Contract(LOCK, ("SRC_FAKE_A",), ("ISSUER_FAKE_A",), ("AUDIT_FAKE_A",))
SOURCES = (SourceEvidence("SRC_FAKE_A", T, LOCK + timedelta(days=1), H),)


def claim(**changes):
    values = dict(source_id="SRC_FAKE_A", start=START, end=LOCK,
                  status=CoverageStatus.VERIFIED_OK, recorded_at=RECENT,
                  snapshot_at=RECENT, provenance_digest=H)
    values.update(changes)
    return CoverageClaim(**values)


def audit(c, **changes):
    values = dict(source_id=c.source_id, claim_fingerprint=c.fingerprint,
                  auditor_id="AUDIT_FAKE_A", recorded_at=c.recorded_at, evidence_digest=H)
    values.update(changes)
    return CoverageAudit(**values)


def fixture(event="A", edition="A", at=T, source="SRC_FAKE_A", external=False,
            parent=None):
    text = "SYNTHETIC_FAKE:INVENTED_" + event + "_" + edition
    rights = Rights(True, True, external, known_at=at)
    c = SourceCandidate(source, "NEWS_FAKE_" + event, "REV_FAKE_" + edition,
                        ("ISSUER_FAKE_A",), hashlib.sha256(text.encode()).hexdigest(),
                        at, at, at, at, at, rights, "REV_FAKE_" + edition, at,
                        category="guidance_revision")
    mapping = IssuerMappingEvidence(c.source_id, c.event_id, c.edition_id,
                                    c.issuer_ids, at, "AUDIT_FAKE_A", H)
    lic = LicenseEvidence(rights, LicenseStatus.VALID, LOCK + timedelta(days=1), H)
    receipt = ProviderReceipt(c, mapping, lic, PublicationBasis.AUDITED_PROVIDER_TIMESTAMP,
                              H, at, "AUDIT_FAKE_A", H,
                              parent.receipt.candidate.edition_id if parent else None,
                              parent.receipt.candidate.digest if parent else None)
    return RawFixture(receipt, text)


def altered(item, **changes):
    return replace(item, receipt=replace(item.receipt, **changes))


def candidate_changed(item, **changes):
    return altered(item, candidate=replace(item.receipt.candidate, **changes))


def options(**changes):
    c = claim()
    values = dict(contract=CONTRACT, sources=SOURCES, claims=(c,), audits=(audit(c),))
    values.update(changes)
    return values


def run(*items, **changes):
    return ingest(tuple(items), **options(**changes))


class IngestEvidenceTests(unittest.TestCase):
    def test_accepts_local_receipt(self):
        result = run(fixture())
        self.assertIs(result.status, IngestStatus.ACCEPTED)
        self.assertEqual(len(result.inputs), 1)

    def test_empty_verified(self):
        self.assertIs(run().status, IngestStatus.EMPTY_VERIFIED)

    def test_empty_without_audit_holds(self):
        self.assertIs(run(audits=()).status, IngestStatus.HOLD)

    def test_existing_source_gate_reused(self):
        result = run(fixture())
        decision = gate(result.inputs[0].candidate, lock_at=LOCK,
                        required_sources=CONTRACT.required_sources, coverage=result.coverage)
        self.assertEqual(decision.status, "VERIFIED_OK")

    def test_external_rights_separate(self):
        result, report = run_ingested_pipeline((fixture(),), **options())
        self.assertIs(result.status, IngestStatus.ACCEPTED)
        self.assertEqual(report.status, "HOLD")
        self.assertEqual(report.api_calls, 0)
        self.assertIn("EXTERNAL_TRANSFER_UNVERIFIED", report.decisions[0].reasons)

    def test_bridge_no_jev_or_replay_calls(self):
        result, report = run_ingested_pipeline((fixture(external=True),), **options())
        self.assertIs(result.status, IngestStatus.ACCEPTED)
        self.assertEqual((report.api_calls, report.simulated_calls, report.attempted_replays), (0, 0, 0))
        self.assertEqual(report.status, "REVIEW")

    def test_direct_existing_pipeline_compatibility(self):
        result = run(fixture(external=True))
        report = run_pipeline(result.inputs, lock_at=LOCK, required_sources=CONTRACT.required_sources,
                              coverage=result.coverage)
        self.assertEqual(report.production_decision, "NO_GO")

    def test_bridge_empty_preserves_distinction(self):
        result, report = run_ingested_pipeline((), **options())
        self.assertIs(result.status, IngestStatus.EMPTY_VERIFIED)
        self.assertEqual(report.status, "COMPLETE_SYNTHETIC_ONLY")

    def test_bridge_holds_atomically(self):
        result, report = run_ingested_pipeline((fixture(),), **options(audits=()))
        self.assertIs(result.status, IngestStatus.HOLD)
        self.assertIsNone(report)
        self.assertEqual(result.inputs, ())

    def test_manifest_contains_no_raw_text(self):
        item = fixture()
        result = run(item)
        self.assertNotIn(item.text, result.manifest.canonical_json + repr(result) + repr(item))
        self.assertIn(item.receipt.candidate.digest, result.manifest.canonical_json)

    def test_manifest_sha256(self):
        m = run(fixture()).manifest
        self.assertEqual(m.fingerprint, hashlib.sha256(m.canonical_json.encode()).hexdigest())

    def test_offline_replay(self):
        items = (fixture(),)
        first = ingest(items, **options())
        self.assertEqual(first, replay(items, manifest=first.manifest,
                                      expected_fingerprint=first.manifest.fingerprint, **options()))

    def test_all_event_permutations(self):
        items = (fixture("A"), fixture("B"), fixture("C"))
        baseline = run(*items)
        for perm in itertools.permutations(items):
            self.assertEqual(run(*perm), baseline)

    def test_split_coverage_permutation(self):
        mid = START + timedelta(hours=2)
        cs = (claim(end=mid), claim(start=mid))
        aa = tuple(audit(c) for c in cs)
        self.assertEqual(run(claims=cs, audits=aa),
                         run(claims=cs[::-1], audits=aa[::-1]))

    def test_source_contract_permutation(self):
        contract = replace(CONTRACT, required_sources=("SRC_FAKE_A", "SRC_FAKE_B"))
        sources = SOURCES + (replace(SOURCES[0], source_id="SRC_FAKE_B"),)
        cs = (claim(), claim(source_id="SRC_FAKE_B"))
        aa = tuple(audit(c) for c in cs)
        a = run(contract=contract, sources=sources, claims=cs, audits=aa)
        b = run(contract=replace(contract, required_sources=contract.required_sources[::-1]),
                sources=sources[::-1], claims=cs[::-1], audits=aa[::-1])
        self.assertIs(a.status, IngestStatus.EMPTY_VERIFIED)
        self.assertEqual(a, b)

    def test_revision_selects_latest_known(self):
        a = fixture()
        b = fixture(edition="B", at=T + timedelta(minutes=1), parent=a)
        result = run(a, b)
        self.assertEqual(result.inputs[0].candidate.edition_id, "REV_FAKE_B")
        self.assertEqual(run(b, a), result)

    def test_post_lock_revision_does_not_overwrite(self):
        a = fixture()
        b = fixture(edition="B", at=LOCK, parent=a)
        result = run(b, a)
        self.assertIs(result.status, IngestStatus.ACCEPTED)
        self.assertEqual(result.inputs[0].candidate.edition_id, "REV_FAKE_A")
        self.assertEqual(result.exclusions[0][-1], Reason.NOT_KNOWN_AT_LOCK.value)

    def test_late_only_unknown_not_empty(self):
        self.assertIs(run(fixture(at=LOCK)).status, IngestStatus.UNKNOWN)

    def test_last_microsecond(self):
        self.assertIs(run(fixture(at=LOCK - timedelta(microseconds=1))).status,
                      IngestStatus.ACCEPTED)

    def test_after_lock_excluded(self):
        result = run(fixture(at=LOCK + timedelta(microseconds=1)))
        self.assertIs(result.status, IngestStatus.UNKNOWN)
        self.assertEqual(result.inputs, ())

    def test_timezone_equivalent_manifest(self):
        first = run(fixture())
        contract = replace(CONTRACT, lock_at=LOCK.astimezone(timezone.utc))
        self.assertEqual(first, run(fixture(), contract=contract))

    def test_snapshot_exact_five_minute_boundary(self):
        c = claim(snapshot_at=LOCK - timedelta(minutes=5))
        self.assertIs(run(claims=(c,), audits=(audit(c),)).status, IngestStatus.EMPTY_VERIFIED)

    def test_article_before_coverage_window_allowed(self):
        self.assertIs(run(fixture(at=START - timedelta(minutes=1))).status, IngestStatus.ACCEPTED)

    def test_immutable_records(self):
        for obj, name, value in ((CONTRACT, "lock_at", T), (fixture(), "text", "X"),
                                 (run(), "inputs", ()), (claim(), "status", CoverageStatus.OUTAGE)):
            with self.assertRaises(FrozenInstanceError):
                setattr(obj, name, value)

    def test_fingerprint_changes_on_provenance(self):
        other_hash = "b" * 64
        other = altered(fixture(), edition_evidence_digest=other_hash)
        self.assertNotEqual(run(fixture()).manifest.fingerprint, run(other).manifest.fingerprint)

    def test_1000_invented_events(self):
        items = tuple(fixture(str(n)) for n in range(1000))
        result = run(*items)
        self.assertIs(result.status, IngestStatus.ACCEPTED)
        self.assertEqual(len(result.inputs), 1000)
        self.assertEqual(result.manifest, run(*reversed(items)).manifest)


if __name__ == "__main__":
    unittest.main()
