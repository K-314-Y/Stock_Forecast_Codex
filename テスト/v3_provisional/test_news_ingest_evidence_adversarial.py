"""Fail-closed and metamorphic challenges using invented evidence exclusively."""
from dataclasses import replace
from datetime import timedelta
import unittest

from news_ingest_evidence import (IngestStatus, Reason, CoverageStatus, PublicationBasis,
                                 LicenseStatus, RawFixture, Manifest, ingest, replay,
                                 run_ingested_pipeline)
from test_news_ingest_evidence import (LOCK, T, RECENT, START, H, CONTRACT, SOURCES,
                                      claim, audit, fixture, altered, candidate_changed,
                                      options, run)


class AdversarialEvidenceTests(unittest.TestCase):
    def hold(self, *items, **kwargs):
        result = run(*items, **kwargs)
        self.assertIs(result.status, IngestStatus.HOLD)
        self.assertEqual((result.inputs, result.coverage, result.manifest), ((), (), None))
        return result

    def coverage_hold(self, c, **changes):
        self.hold(claims=(c,), audits=(audit(c, **changes),))

    def test_provider_claim_without_independent_record(self):
        self.hold(fixture(), audits=())

    def test_untrusted_auditor(self):
        self.coverage_hold(claim(), auditor_id="AUDIT_FAKE_OTHER")

    def test_audit_claim_hash_mismatch(self):
        self.coverage_hold(claim(), claim_fingerprint="f" * 64)

    def test_audit_wrong_source(self):
        self.coverage_hold(claim(), source_id="SRC_FAKE_B")

    def test_orphan_audit(self):
        self.hold(audits=(audit(claim()), audit(claim(), claim_fingerprint="b" * 64)))

    def test_duplicate_audit(self):
        a = audit(claim())
        self.hold(audits=(a, a))

    def test_source_verification_missing(self):
        self.hold(fixture(), sources=())

    def test_source_verification_late(self):
        self.hold(sources=(replace(SOURCES[0], verified_at=LOCK),))

    def test_source_verification_expired(self):
        self.hold(sources=(replace(SOURCES[0], valid_until=RECENT),))

    def test_extra_registered_source_rejected(self):
        self.hold(sources=SOURCES + (replace(SOURCES[0], source_id="SRC_FAKE_B"),))

    def test_duplicate_registered_source_rejected(self):
        self.hold(sources=SOURCES * 2)

    def test_required_source_gap(self):
        self.hold(contract=replace(CONTRACT, required_sources=("SRC_FAKE_A", "SRC_FAKE_B")))

    def test_outage_not_masked_by_good_coverage(self):
        c = claim(status=CoverageStatus.OUTAGE)
        self.hold(claims=(claim(), c), audits=(audit(claim()), audit(c)))

    def test_unknown_coverage(self):
        self.coverage_hold(claim(status=CoverageStatus.UNKNOWN))

    def test_start_gap(self):
        self.coverage_hold(claim(start=START + timedelta(microseconds=1)))

    def test_end_gap(self):
        self.coverage_hold(claim(end=LOCK - timedelta(microseconds=1)))

    def test_internal_gap(self):
        mid = START + timedelta(hours=1)
        cs = (claim(end=mid), claim(start=mid + timedelta(microseconds=1)))
        self.hold(claims=cs, audits=tuple(audit(c) for c in cs))

    def test_source_coverage_after_cutoff(self):
        self.coverage_hold(claim(end=LOCK + timedelta(microseconds=1)))

    def test_source_coverage_before_window(self):
        self.coverage_hold(claim(start=START - timedelta(seconds=1)))

    def test_unrequested_coverage(self):
        self.coverage_hold(claim(source_id="SRC_FAKE_B"))

    def test_duplicate_claim(self):
        c = claim()
        self.hold(claims=(c, c), audits=(audit(c), audit(c)))

    def test_stale_snapshot(self):
        self.coverage_hold(claim(snapshot_at=LOCK - timedelta(minutes=5, microseconds=1)))

    def test_audit_at_cutoff(self):
        self.coverage_hold(claim(), recorded_at=LOCK)

    def test_audit_precedes_claim(self):
        self.coverage_hold(claim(), recorded_at=T)

    def test_claim_at_cutoff(self):
        self.coverage_hold(claim(recorded_at=LOCK))

    def test_unsupported_publication_timestamp(self):
        self.hold(altered(fixture(), publication_basis=PublicationBasis.UNSUPPORTED))

    def test_untrusted_publication_provenance(self):
        self.hold(altered(fixture(), publication_auditor_id="AUDIT_FAKE_OTHER"))

    def test_publication_proof_precedes_publication(self):
        self.hold(altered(fixture(), publication_known_at=T - timedelta(seconds=1)))

    def test_missing_rights_provenance(self):
        with self.assertRaises(ValueError):
            replace(fixture().receipt.license, provenance_digest="")

    def test_invalid_license(self):
        f = fixture()
        self.hold(altered(f, license=replace(f.receipt.license, status=LicenseStatus.INVALID)))

    def test_expired_license(self):
        f = fixture()
        self.hold(altered(f, license=replace(f.receipt.license, valid_until=RECENT)))

    def test_rights_receipt_disagreement(self):
        f = fixture()
        lic = replace(f.receipt.license, rights=replace(f.receipt.license.rights, external_transfer=True))
        self.hold(altered(f, license=lic))

    def test_local_storage_denied(self):
        f = fixture()
        rights = replace(f.receipt.candidate.rights, local_storage=False)
        f = candidate_changed(f, rights=rights)
        self.hold(altered(f, license=replace(f.receipt.license, rights=rights)))

    def test_wrong_issuer_mapping(self):
        f = fixture()
        self.hold(altered(f, mapping=replace(f.receipt.mapping, issuer_ids=("ISSUER_FAKE_B",))))

    def test_wrong_event_mapping(self):
        f = fixture()
        self.hold(altered(f, mapping=replace(f.receipt.mapping, event_id="NEWS_FAKE_B")))

    def test_wrong_edition_mapping(self):
        f = fixture()
        self.hold(altered(f, mapping=replace(f.receipt.mapping, edition_id="REV_FAKE_B")))

    def test_untrusted_mapping_auditor(self):
        f = fixture()
        self.hold(altered(f, mapping=replace(f.receipt.mapping, auditor_id="AUDIT_FAKE_OTHER")))

    def test_mapping_clock_mismatch(self):
        f = fixture()
        self.hold(altered(f, mapping=replace(f.receipt.mapping, known_at=RECENT)))

    def test_unverified_article_source(self):
        self.hold(fixture(source="SRC_FAKE_B"))

    def test_digest_mismatch(self):
        self.hold(candidate_changed(fixture(), digest="f" * 64))

    def test_duplicate_collision(self):
        f = fixture()
        self.hold(f, f)

    def test_edition_overwritten(self):
        a = fixture()
        b = replace(a, text="SYNTHETIC_FAKE:OVERWRITE")
        b = candidate_changed(b, digest=__import__("hashlib").sha256(b.text.encode()).hexdigest())
        self.hold(a, b)
        self.hold(b, a)

    def test_missing_revision_parent(self):
        a = fixture()
        self.hold(fixture(edition="B", at=RECENT, parent=a))

    def test_revision_parent_digest_mismatch(self):
        a = fixture()
        b = altered(fixture(edition="B", at=RECENT, parent=a), predecessor_digest="f" * 64)
        self.hold(a, b)

    def test_revision_fork(self):
        a = fixture()
        b = fixture(edition="B", at=T + timedelta(seconds=1), parent=a)
        c = fixture(edition="C", at=RECENT, parent=a)
        self.hold(a, b, c)

    def test_multiple_revision_roots(self):
        self.hold(fixture(), fixture(edition="B", at=RECENT))

    def test_revision_clock_regression(self):
        a = fixture()
        self.hold(a, fixture(edition="B", at=T, parent=a))

    def test_pit_wrong_edition(self):
        self.hold(candidate_changed(fixture(), pit_edition_id="REV_FAKE_OTHER"))

    def test_pit_verified_before_availability(self):
        self.hold(candidate_changed(fixture(), pit_verified_at=T - timedelta(seconds=1)))

    def test_nonmonotonic_receipt(self):
        self.hold(candidate_changed(fixture(), available_at=T - timedelta(seconds=1)))

    def test_future_mapping_never_applied(self):
        f = candidate_changed(fixture(), mapping_known_at=LOCK)
        f = altered(f, mapping=replace(f.receipt.mapping, known_at=LOCK))
        self.assertIs(run(f).status, IngestStatus.UNKNOWN)

    def test_forged_manifest_body(self):
        f = fixture()
        m = run(f).manifest
        m2 = Manifest(m.canonical_json + " ", m.fingerprint)
        result = replay((f,), manifest=m2, expected_fingerprint=m.fingerprint, **options())
        self.assertEqual(result.reasons, (Reason.MANIFEST_MISMATCH,))

    def test_forged_manifest_hash(self):
        f = fixture()
        m = run(f).manifest
        self.assertIs(replay((f,), manifest=replace(m, fingerprint="f" * 64),
                             expected_fingerprint=m.fingerprint, **options()).status, IngestStatus.HOLD)

    def test_replay_recomputes_evidence(self):
        f = fixture()
        m = run(f).manifest
        changed = altered(f, edition_evidence_digest="f" * 64)
        self.assertIs(replay((changed,), manifest=m, expected_fingerprint=m.fingerprint,
                             **options()).status, IngestStatus.HOLD)

    def test_replay_revalidates_raw_digest(self):
        f = fixture()
        m = run(f).manifest
        self.assertIs(replay((replace(f, text="SYNTHETIC_FAKE:OTHER"),), manifest=m,
                             expected_fingerprint=m.fingerprint, **options()).status, IngestStatus.HOLD)

    def test_replay_external_anchor_required(self):
        f = fixture()
        m = run(f).manifest
        self.assertIs(replay((f,), manifest=m, expected_fingerprint="f" * 64,
                             **options()).status, IngestStatus.HOLD)

    def test_provider_extra_fields_rejected(self):
        with self.assertRaises(TypeError):
            replace(fixture().receipt, provider_callback="SECRET_FAKE")

    def test_oversized_text(self):
        with self.assertRaises(ValueError):
            replace(fixture(), text="SYNTHETIC_FAKE:" + "A" * 1001)

    def test_unrestricted_text_rejected_and_sanitized(self):
        secret = "SECRET_FAKE_ACCESS_TOKEN"
        with self.assertRaises(ValueError) as caught:
            replace(fixture(), text=secret)
        self.assertNotIn(secret, str(caught.exception))

    def test_suspicious_category_not_echoed(self):
        secret = "SECRET_FAKE_ACCESS_TOKEN"
        with self.assertRaises(ValueError) as caught:
            candidate_changed(fixture(), category=secret)
        self.assertNotIn(secret, str(caught.exception))

    def test_wrong_year_rejected(self):
        with self.assertRaises(ValueError):
            fixture(at=T.replace(year=2039))

    def test_naive_timestamp_rejected(self):
        with self.assertRaises(ValueError):
            replace(claim(), recorded_at=RECENT.replace(tzinfo=None))

    def test_wrong_lock_rejected(self):
        with self.assertRaises(ValueError):
            replace(CONTRACT, lock_at=LOCK - timedelta(seconds=1))

    def test_string_enum_not_accepted(self):
        with self.assertRaises(ValueError):
            claim(status="VERIFIED_OK")

    def test_arbitrary_mapping_is_not_an_import_hook(self):
        result = ingest(({"token": "SECRET_FAKE"},), **options())
        self.assertEqual(result.reasons, (Reason.INVALID_REQUEST,))
        self.assertNotIn("SECRET_FAKE", repr(result))

    def test_no_callbacks_or_subclass_hooks(self):
        class Trap(tuple):
            def __iter__(self):
                raise AssertionError("MUST_NOT_EXECUTE")
        self.assertIs(ingest(Trap(), **options()).status, IngestStatus.HOLD)

    def test_client_argument_not_supported(self):
        with self.assertRaises(TypeError):
            run_ingested_pipeline((), client=object(), **options())


if __name__ == "__main__":
    unittest.main()
