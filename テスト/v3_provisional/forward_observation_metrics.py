"""Pure, offline statistics for synthetic receipt bytes; never a readiness gate.

The real probe runs once per day with limit 5. Multiple receipts on one day are
fixtures for a possible future workflow, not evidence from today's probe.
Only explicit weekday expected_days are considered; no exchange calendar or
holiday inference is made. received_days counts days with audited receipts;
missing_expected_days counts scheduled days without one (not absent disclosures).

Document identity is (target day, key ID, document HMAC), across receipts only.
distinct_sampled_docs sums day-local distinct documents, not lifetime documents;
it is unknown across key generations or when legacy metadata lacks row identity.
Repeated observations do not imply deletion or correction. Gaps are the largest
adjacent local-receipt interval within any one target day, never provider latency.
provider_announced_at is opaque. Neither HMAC authenticity, source completeness,
continuous coverage nor point-in-time availability can be established here.
"""

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
import json
import re

from zenith_disclosures_probe import (
    MAX_RECEIPT, _audit_metadata, _audit_timestamp,
    _reject_json_constant, _unique_json_pairs,
)


@dataclass(frozen=True)
class ForwardObservationMetrics:
    received_days: int
    missing_expected_days: int
    rejected_samples: int
    valid_samples: int
    sample_cap_hits: int
    total_sampled_rows: int
    same_day_repeated_doc_observations: int
    distinct_sampled_docs: int | None
    key_generation_count: int
    key_rotation_uncomparable: bool
    cache_hit_count: int
    cache_miss_count: int
    cache_unknown_count: int
    max_observed_gap_minutes: float | None
    coverage: str = field(default='UNKNOWN', init=False)
    pit: str = field(default='UNVERIFIABLE', init=False)
    live_go: bool = field(default=False, init=False)
    external_allowed: bool = field(default=False, init=False)


def _weekday(value):
    if type(value) is not str or not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', value):
        return False
    try:
        return date.fromisoformat(value).weekday() < 5
    except ValueError:
        return False


def aggregate_forward_observations(records, *, expected_days, now):
    """Return fixed aggregate fields, with no IO, clock reads, logging or secrets.

    records must be an exact tuple of at most 30 (day, bytes) exact tuples.
    expected_days is an exact list of unique, exact YYYY-MM-DD weekday strings.
    now is an exact datetime with timezone.utc, supplied by the fixture caller;
    arbitrary clocks/tzinfo implementations are never invoked. Invalid envelopes
    raise only INPUT_REJECTED. Each malformed/out-of-schedule record contributes
    one rejected_samples count and cannot fill a missing scheduled day.

    Receipt format validation belongs to the existing auditor (limit=5).
    Legacy audited receipts remain valid; missing cache status means UNKNOWN,
    and nonempty samples without row identities make distinct docs unknown.
    total_sampled_rows includes repeated rows from separate valid receipts.
    An empty audited list is a valid zero-row sample, not proof of absence.
    """
    if (type(records) is not tuple or len(records) > 30
            or type(expected_days) is not list
            or type(now) is not datetime or now.tzinfo is not timezone.utc):
        raise ValueError('INPUT_REJECTED')
    if not all(_weekday(day) for day in expected_days):
        raise ValueError('INPUT_REJECTED')
    expected = set(expected_days)
    if len(expected) != len(expected_days):
        raise ValueError('INPUT_REJECTED')

    observations = {}
    seen_docs = set()
    key_ids = set()
    cache_counts = dict(HIT=0, MISS=0, UNKNOWN=0)
    rejected = valid = cap_hits = total_rows = repeats = 0
    unknown_identity = False
    for record in records:
        if (type(record) is not tuple or len(record) != 2
                or type(record[0]) is not str or record[0] not in expected
                or type(record[1]) is not bytes
                or not 0 < len(record[1]) <= MAX_RECEIPT):
            rejected += 1
            continue
        day, raw = record
        try:
            # Reuse the authoritative audit and its strict JSON hooks; never
            # expose parser exceptions (which may contain raw receipt values).
            if not _audit_metadata(raw, day, 5, lambda: now):
                rejected += 1
                continue
            receipt = json.loads(raw.decode('utf-8'),
                                 object_pairs_hook=_unique_json_pairs,
                                 parse_constant=_reject_json_constant)
            observed = _audit_timestamp(receipt['observed_utc'])
        except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
            rejected += 1
            continue

        valid += 1
        observations.setdefault(day, []).append(observed)
        cache_counts[receipt.get('cache_status', 'UNKNOWN')] += 1
        count = receipt.get('opaque_count', 0)
        total_rows += count
        cap_hits += count == 5
        if 'forward_row_observations' in receipt:
            key_id = receipt['row_hmac_key_id']
            key_ids.add(key_id)
            # A document with two different symbol pairs in one receipt still
            # counts once here; identical pairs are rejected by the auditor.
            docs = {(day, key_id, row['doc_hmac_sha256'])
                    for row in receipt['forward_row_observations']}
            repeats += len(docs & seen_docs)
            seen_docs.update(docs)
        elif count or receipt['status'] == 'SCHEMA_UNKNOWN':
            unknown_identity = True

    gaps = []
    for timestamps in observations.values():
        ordered = sorted(timestamps)
        gaps.extend((later - earlier).total_seconds() / 60
                    for earlier, later in zip(ordered, ordered[1:]))
    rotated = len(key_ids) > 1
    return ForwardObservationMetrics(
        received_days=len(observations),
        missing_expected_days=len(expected) - len(observations),
        rejected_samples=rejected,
        valid_samples=valid,
        sample_cap_hits=cap_hits,
        total_sampled_rows=total_rows,
        same_day_repeated_doc_observations=repeats,
        distinct_sampled_docs=None if rotated or unknown_identity else len(seen_docs),
        key_generation_count=len(key_ids),
        key_rotation_uncomparable=rotated,
        cache_hit_count=cache_counts['HIT'],
        cache_miss_count=cache_counts['MISS'],
        cache_unknown_count=cache_counts['UNKNOWN'],
        max_observed_gap_minutes=max(gaps) if gaps else None,
    )
