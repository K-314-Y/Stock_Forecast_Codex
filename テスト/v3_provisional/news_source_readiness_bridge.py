"""Fail-closed source-to-news boundary; consumes only bounded status, never rows.

No private receipt reads, live providers, news text, network, file IO, or SDK.
This bridge is not an independent PIT/rights/completeness attestation.
"""
from news_source_gate import GateDecision
from tdnet_index_adapter import Assembly, Record

# Only known synthetic adapter reason codes may cross this boundary.
# Never propagate caller-provided messages, URLs, IDs, titles, or exceptions.
TDNET_KNOWN_ANOMALIES = frozenset((
    'CURSOR_LOOP', 'CONFLICTING_DISCNO_OBSERVATIONS',
    'NONMONOTONIC_RECEIPTS', 'MISSING_INITIAL_PAGE',
    'MISSING_OR_MISMATCHED_PAGE', 'SOURCE_CONTRACT_CHANGED',
    'CONDITIONS_CHANGED', 'INCOMPLETE_PAGINATION', 'NO_RECEIPTS',
))
TDNET_EXPECTED_REASONS = TDNET_KNOWN_ANOMALIES | {'CONTINUOUS_COVERAGE_UNPROVEN'}

AUDITED_LOCAL_ONLY = 'AUDIT_LOCAL_METADATA_ONLY_NO_PIT'
AUDIT_FAILED = 'AUDIT_HOLD'
ACTIONS = ('LOCAL_RESEARCH', 'EXTERNAL_MODEL', 'FORECAST')


def assess_disclosure_readiness(*, zenith_audit=None, tdnet_assembly=None,
                                action='LOCAL_RESEARCH'):
    """Map existing bounded observations to the existing HOLD decision shape.

    Passing an audited receipt or a complete synthetic TDnet page sequence
    cannot synthesize per-edition first-seen, 15:30-21:00 source coverage,
    predecessor linkage, transfer permission, or event-level PIT.
    No payload or arbitrary caller object is inspected, logged, or returned.
    """
    reasons = {
        'SOURCE_COVERAGE_UNVERIFIED',
        'EDITION_PIT_UNVERIFIED',
        'CORRECTION_LINEAGE_UNVERIFIED',
        'LOCAL_RIGHTS_UNVERIFIED',
        'EXTERNAL_TRANSFER_UNVERIFIED',
    }
    if type(action) is not str or action not in ACTIONS:
        reasons.add('INVALID_ACTION')
    if zenith_audit is None:
        reasons.add('ZENITH_RECEIPT_NOT_AUDITED')
    elif type(zenith_audit) is not str:
        reasons.add('ZENITH_AUDIT_INVALID')
    elif zenith_audit == AUDITED_LOCAL_ONLY:
        reasons.add('ZENITH_METADATA_ONLY_NO_PIT')
    elif zenith_audit == AUDIT_FAILED:
        reasons.add('ZENITH_RECEIPT_HOLD')
    else:
        reasons.add('ZENITH_AUDIT_INVALID')

    if tdnet_assembly is None:
        reasons.add('TDNET_NO_PAGE_EVIDENCE')
    elif type(tdnet_assembly) is not Assembly:
        reasons.add('TDNET_INVALID_ASSEMBLY')
    else:
        # Inspect the synthetic assembly's actual diagnostics, not its private
        # row content. These observations cannot authorize live news or rights.
        reasons.add('TDNET_SYNTHETIC_PAGE_EVIDENCE_ONLY')
        if (type(tdnet_assembly.status) is not str
                or type(tdnet_assembly.coverage) is not str
                or tdnet_assembly.status != 'HOLD'
                or tdnet_assembly.coverage != 'UNKNOWN'
                or type(tdnet_assembly.pagination_complete) is not bool):
            reasons.add('TDNET_UNVERIFIED_CLAIM')
        elif not tdnet_assembly.pagination_complete:
            reasons.add('TDNET_PAGINATION_INCOMPLETE')

        observed = tdnet_assembly.observations
        if type(observed) is not tuple or any(type(item) is not Record for item in observed):
            reasons.add('TDNET_INVALID_SYNTHETIC_OBSERVATIONS')
        elif not observed:
            reasons.add('TDNET_EMPTY_SYNTHETIC_SAMPLE')
        else:
            reasons.add('TDNET_SYNTHETIC_ROWS_OBSERVED')

        source_reasons = tdnet_assembly.reasons
        if type(source_reasons) is not tuple:
            reasons.add('TDNET_UNVERIFIED_CLAIM')
        else:
            for reason in source_reasons:
                if type(reason) is not str or reason not in TDNET_EXPECTED_REASONS:
                    reasons.add('TDNET_UNVERIFIED_CLAIM')
                elif reason in TDNET_KNOWN_ANOMALIES:
                    reasons.add('TDNET_' + reason)
    return GateDecision('HOLD', tuple(sorted(reasons)), False)
