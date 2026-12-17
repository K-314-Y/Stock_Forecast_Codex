"""Provider-neutral, raw-only snapshots. No production provider is imported."""
import copy
import math
from datetime import date
from typing import Protocol

from ..data import aware, bar
from .specs import digest

SCHEMA = 'range-forward-input-v1'
FLAGS = ('opening_unavailable', 'special_quote', 'limit_up', 'limit_down', 'halted')
NUMERIC = ('open', 'high', 'low', 'close', 'volume', 'split', 'dividend', 'adjustment_factor')
BAR_FIELDS = {'ticker', 'session_date', 'source_id', 'available_at', 'revision_as_of',
              'open_time', *NUMERIC, *FLAGS}
PRIORITIES = ('previous_session_by_next_morning', 'stable_500_plus', 'raw_ohlcv',
              'split_identifiable', 'session_consistent')
PROVIDER_FIELDS = {'provider_id', 'product_tier', 'capacity_symbols', 'price_basis',
                   'volume_basis', 'raw_basis_evidence', 'point_in_time_membership',
                   'missing_and_halt_status', 'correction_policy', 'rate_limit', 'cost', *PRIORITIES}
SOURCE_FIELDS = {'source_id', 'provider_id', 'locator', 'sha256', 'retrieved_at', 'source_as_of'}
MEMBER_FIELDS = {'ticker', 'exchange', 'currency', 'security_type'}
SNAPSHOT_FIELDS = {'schema_version', 'kind', 'target_session', 'data_through_session',
                   'source_as_of', 'provider', 'sources', 'bars'}
RANK_FIELDS = {'sessions', 'calendar_source_id', 'calendar_status', 'members',
               'membership_source_id', 'membership_as_of', 'membership_status'}


class ForwardProvider(Protocol):
    """An adapter must return independent snapshots; it must not write rankings."""
    def ranking_snapshot(self, target_session: str, feature_cutoff: str) -> dict: ...

    def outcome_snapshot(self, target_session: str) -> dict: ...


def session(value):
    if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
        raise ValueError('ISO_SESSION_DATE_REQUIRED')
    if date.fromisoformat(value).weekday() >= 5:
        raise ValueError('WEEKEND_SESSION_REJECTED')
    return value


def stamp(day, time):
    return aware(day + 'T' + time + '+09:00')


def exact_fields(value, fields, label):
    if not isinstance(value, dict) or set(value) != fields:
        raise ValueError(label + '_FIELDS_MISMATCH')


def nonblank(value):
    return isinstance(value, str) and bool(value.strip())


def validate_snapshot(snapshot, kind, observed_at):
    """Validate the complete supplied snapshot, rejecting extra/future OHLCV rows."""
    d = copy.deepcopy(snapshot)
    exact_fields(d, SNAPSHOT_FIELDS | (RANK_FIELDS if kind == 'RANKING' else set()), 'SNAPSHOT')
    if d['schema_version'] != SCHEMA or d['kind'] != kind:
        raise ValueError('INPUT_SCHEMA_OR_KIND_MISMATCH')
    target = session(d['target_session'])
    cutoff = stamp(target, '08:15:00')
    limit = min(observed_at, cutoff) if kind == 'RANKING' else observed_at
    source_as_of = aware(d['source_as_of'])
    if source_as_of > limit:
        raise ValueError('SOURCE_AS_OF_AFTER_CUTOFF_OR_OBSERVATION')
    provider = d['provider']
    exact_fields(provider, PROVIDER_FIELDS, 'PROVIDER')
    if any(not nonblank(provider[k]) for k in PROVIDER_FIELDS - set(PRIORITIES) - {'capacity_symbols'}):
        raise ValueError('PROVIDER_METADATA_REQUIRED_USE_EXPLICIT_UNKNOWN')
    identity = (provider['provider_id'] + provider['product_tier']).upper().replace('-', '').replace('_', '').replace(' ', '')
    if 'JQUANTS' in identity and 'FREE' in identity:
        raise ValueError('JQUANTS_FREE_NOT_A_CURRENT_FORWARD_PROVIDER')
    if (provider['price_basis'] != 'RAW_OHLC' or provider['volume_basis'] != 'RAW_SHARES'
            or any(provider[k] is not True for k in PRIORITIES)
            or type(provider['capacity_symbols']) is not int or provider['capacity_symbols'] < 500):
        raise ValueError('FORWARD_PROVIDER_HIGH_PRIORITY_REQUIREMENTS_NOT_MET')
    sources = {}
    for source in d['sources']:
        exact_fields(source, SOURCE_FIELDS, 'SOURCE')
        if (not all(nonblank(source[k]) for k in SOURCE_FIELDS)
                or source['source_id'] in sources or source['provider_id'] != provider['provider_id']
                or len(source['sha256']) != 64
                or any(c not in '0123456789abcdef' for c in source['sha256'])):
            raise ValueError('PROVENANCE_INVALID_OR_DUPLICATE')
        if not aware(source['source_as_of']) <= aware(source['retrieved_at']) <= limit:
            raise ValueError('PROVENANCE_TIMESTAMP_AFTER_CUTOFF_OR_OBSERVATION')
        if aware(source['source_as_of']) > source_as_of:
            raise ValueError('SOURCE_VINTAGE_AFTER_SNAPSHOT_AS_OF')
        sources[source['source_id']] = source
    if not sources:
        raise ValueError('RAW_PROVENANCE_REQUIRED')
    names = None
    if kind == 'RANKING':
        sessions = d['sessions']
        if not sessions or sessions != sorted(set(sessions)) or sessions[-1] != target or len(sessions) < 2:
            raise ValueError('COMPLETE_ORDERED_EXCHANGE_CALENDAR_THROUGH_TARGET_REQUIRED')
        for day in sessions:
            session(day)
        if (d['calendar_status'] != 'SOURCE_DECLARED_COMPLETE_EXCHANGE_CALENDAR'
                or d['calendar_source_id'] not in sources):
            raise ValueError('EXPLICIT_EXCHANGE_CALENDAR_PROVENANCE_REQUIRED')
        if d['data_through_session'] != sessions[-2]:
            raise ValueError('STALE_PROVIDER_EXPECTED_PREVIOUS_EXCHANGE_SESSION')
        if (d['membership_source_id'] not in sources or not nonblank(d['membership_status'])
                or aware(d['membership_as_of']) > limit
                or aware(d['membership_as_of']) > source_as_of
                or aware(d['membership_as_of']) > aware(sources[d['membership_source_id']]['source_as_of'])):
            raise ValueError('MEMBERSHIP_AS_OF_INVALID')
        names = set()
        for member in d['members']:
            exact_fields(member, MEMBER_FIELDS, 'MEMBER')
            if (not all(nonblank(member[k]) for k in MEMBER_FIELDS)
                    or member['ticker'] in names):
                raise ValueError('MEMBERS_DUPLICATE_OR_INVALID')
            names.add(member['ticker'])
        if not names:
            raise ValueError('MEMBERS_REQUIRED')
        allowed = set(sessions[:-1])
    else:
        if d['data_through_session'] != target or source_as_of < stamp(target, '15:30:00'):
            raise ValueError('OUTCOME_NOT_AVAILABLE_AFTER_SESSION_CLOSE')
        allowed = {target}
    keys = set()
    parsed = {}
    for raw in d['bars']:
        exact_fields(raw, BAR_FIELDS, 'RAW_BAR')
        key = (raw['ticker'], raw['session_date'])
        if key in keys:
            raise ValueError('DUPLICATE_RAW_BAR')
        keys.add(key)
        if raw['session_date'] not in allowed:
            raise ValueError('CURRENT_OR_FUTURE_OHLCV_LEAKAGE' if kind == 'RANKING' else 'OUTCOME_SESSION_MISMATCH')
        if names is not None and raw['ticker'] not in names:
            raise ValueError('BAR_OUTSIDE_DECLARED_MEMBERS')
        if raw['source_id'] not in sources:
            raise ValueError('RAW_BAR_PROVENANCE_MISSING')
        available_at, revised = aware(raw['available_at']), aware(raw['revision_as_of'])
        if (available_at.date().isoformat() < raw['session_date']
                or not available_at <= limit or not revised <= limit
                or revised < available_at
                or revised > aware(sources[raw['source_id']]['source_as_of'])):
            raise ValueError('BAR_AVAILABILITY_OR_REVISION_AFTER_CUTOFF_OR_BAD_ORDER')
        if available_at < stamp(raw['session_date'], '15:30:00'):
            raise ValueError('FINAL_DAILY_OHLCV_AVAILABLE_BEFORE_SESSION_CLOSE')
        for field in NUMERIC:
            value = raw[field]
            if value is not None and (type(value) not in (int, float) or not math.isfinite(value)):
                raise ValueError('FINITE_RAW_NUMBER_OR_NULL_REQUIRED')
        if any(raw[k] is not None and raw[k] <= 0 for k in ('split', 'adjustment_factor')):
            raise ValueError('POSITIVE_SPLIT_OR_FACTOR_REQUIRED')
        if any(raw[k] not in ('TRUE', 'FALSE', 'UNKNOWN') for k in FLAGS):
            raise ValueError('EXPLICIT_TRADABILITY_FLAGS_REQUIRED')
        parsed[key] = bar(raw, raw['session_date'], raw['source_id'])
    # Canonical order makes the input identity independent of provider iteration order.
    d['sources'].sort(key=lambda x: x['source_id'])
    d['bars'].sort(key=lambda x: (x['ticker'], x['session_date']))
    if kind == 'RANKING':
        d['members'].sort(key=lambda x: x['ticker'])
    return d, parsed, digest(d)
