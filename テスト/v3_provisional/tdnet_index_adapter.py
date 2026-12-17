"""Offline fake-only TDnet V2 index schema. No client or transport hooks."""
from dataclasses import dataclass, asdict
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import re

from tdnet_source_policy import Purpose, Scope, evaluate, utc

SOURCE = 'TDNET_FAKE_ONLY'
SCHEMA = 'TDNET_V2_SYNTHETIC_2'
JST = timezone(timedelta(hours=9))
CONTRACTS = ('SYNTHETIC_GENERIC', 'JQUANTS_V2_CURRENT')


def sha(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def fake_date(value):
    if type(value) is not str or not re.fullmatch(r'2040-\d{2}-\d{2}', value):
        raise ValueError('SYNTHETIC_DATE_REQUIRED')
    return date.fromisoformat(value)


def fake_code(value):
    if type(value) is not str or not re.fullmatch(r'Z[A-Z0-9]{4}', value):
        raise ValueError('SYNTHETIC_CODE_REQUIRED')


def validate_rev_no(value):
    # Internal legacy synthetic form only. Current J-Quants V2 wire uses integer 1.
    if type(value) is not str or not re.fullmatch(r'[1-9][0-9]?', value):
        raise ValueError('INVALID_REV_NO')


def token(value):
    if type(value) is not str or not 1 <= len(value) <= 256 or not value.isprintable():
        raise ValueError('INVALID_OPAQUE_TOKEN')


@dataclass(frozen=True)
class Conditions:
    date: str | None = None
    code: str | None = None
    from_date: str | None = None
    to_date: str | None = None

    def __post_init__(self):
        if self.date is None and self.code is None:
            raise ValueError('DATE_OR_CODE_REQUIRED')
        for value in (self.date, self.from_date, self.to_date):
            if value is not None:
                fake_date(value)
        if self.code is not None:
            fake_code(self.code)
        if self.date is not None and (self.from_date is not None or self.to_date is not None):
            raise ValueError('AMBIGUOUS_DATE_CONDITIONS')
        if (self.from_date is None) != (self.to_date is None):
            raise ValueError('PAIRED_DATE_RANGE_REQUIRED')
        if self.from_date and self.to_date and self.from_date > self.to_date:
            raise ValueError('REVERSED_DATE_RANGE')


@dataclass(frozen=True)
class Record:
    disc_no: str
    code: str
    name_digest: str
    title_digest: str
    published_at: datetime
    first_seen_at: datetime
    available_at: datetime
    recorded_at: datetime
    disc_items: tuple[str, ...]
    docs: tuple[str, ...]
    correction_state: str = 'UNKNOWN'
    deletion_state: str = 'UNKNOWN'
    rev_no: str = '1'

    def __post_init__(self):
        if type(self.disc_no) is not str or not re.fullmatch(r'2040[0-9]{10}', self.disc_no):
            raise ValueError('SYNTHETIC_DISCNO_REQUIRED')
        fake_code(self.code)
        for digest in (self.name_digest, self.title_digest):
            if type(digest) is not str or not re.fullmatch(r'[0-9a-f]{64}', digest):
                raise ValueError('SHA256_REQUIRED')
        clocks = (self.published_at, self.first_seen_at, self.available_at, self.recorded_at)
        for clock in clocks:
            if utc(clock).year != 2040:
                raise ValueError('SYNTHETIC_CLOCK_REQUIRED')
        if not clocks[0] <= clocks[1] <= clocks[2] <= clocks[3]:
            raise ValueError('NONMONOTONIC_RECORD_CLOCKS')
        if (type(self.disc_items) is not tuple or
                any(type(v) is not str or not re.fullmatch(r'[0-9]{1,8}', v) for v in self.disc_items) or
                len(set(self.disc_items)) != len(self.disc_items)):
            raise ValueError('IMMUTABLE_PUBLIC_ITEM_SHAPE_REQUIRED')
        if (type(self.docs) is not tuple or
                any(type(v) is not str or v not in ('g', 's', 'x') for v in self.docs) or
                len(set(self.docs)) != len(self.docs)):
            raise ValueError('IMMUTABLE_DOCS_REQUIRED')
        validate_rev_no(self.rev_no)
        # Provider reports only: neither state proves a complete history or lineage.
        if (type(self.correction_state) is not str or type(self.deletion_state) is not str or
                (self.correction_state, self.deletion_state) not in
                (('UNKNOWN', 'UNKNOWN'), ('CORRECTION_REPORTED', 'UNKNOWN'),
                 ('UNKNOWN', 'DELETION_REPORTED'))):
            raise ValueError('INVALID_PROVIDER_REPORTED_STATES')

    def before_lock(self, lock_at):
        utc(lock_at)
        local = lock_at.astimezone(JST)
        if (local.hour, local.minute, local.second, local.microsecond) != (21, 0, 0, 0):
            raise ValueError('2100_JST_LOCK_REQUIRED')
        return self.published_at <= self.first_seen_at <= self.available_at <= self.recorded_at < lock_at


@dataclass(frozen=True)
class Page:
    records: tuple[Record, ...]
    conditions: Conditions
    recorded_at: datetime
    requested_token: str | None
    requested_kind: str | None
    next_token: str | None
    next_kind: str | None
    source_contract: str = 'SYNTHETIC_GENERIC'

    def __post_init__(self):
        if (type(self.records) is not tuple or any(type(r) is not Record for r in self.records) or
                type(self.conditions) is not Conditions or utc(self.recorded_at).year != 2040
                or type(self.source_contract) is not str or self.source_contract not in CONTRACTS):
            raise ValueError('IMMUTABLE_SYNTHETIC_PAGE_REQUIRED')
        if len({r.disc_no for r in self.records}) != len(self.records):
            raise ValueError('DUPLICATE_DISCNO_IN_PAGE')
        for r in self.records:
            if r.recorded_at != self.recorded_at:
                raise ValueError('PAGE_RECEIPT_MISMATCH')
            disc_date = r.published_at.astimezone(JST).date().isoformat()
            if ((self.conditions.code and self.conditions.code != r.code) or
                    (self.conditions.date and self.conditions.date != disc_date) or
                    (self.conditions.from_date and disc_date < self.conditions.from_date) or
                    (self.conditions.to_date and disc_date > self.conditions.to_date)):
                raise ValueError('RECORD_OUTSIDE_CONDITIONS')
        for value, kind in ((self.requested_token, self.requested_kind),
                            (self.next_token, self.next_kind)):
            if value is None:
                if kind is not None:
                    raise ValueError('TOKEN_PAIR_REQUIRED')
            else:
                token(value)
                if kind not in ('cursor', 'pagination_key'):
                    raise ValueError('INVALID_TOKEN_KIND')


FIELDS = frozenset(('DiscNo', 'Code', 'Name', 'DiscDate', 'DiscTime', 'Title',
                    'DiscStatus', 'RevNo', 'DiscItems', 'Docs'))


def _record(row, receipt, conditions):
    if type(row) is not dict or row.keys() != FIELDS:
        raise ValueError('INVALID_RECORD_FIELDS')
    if type(row['DiscNo']) is not str or not re.fullmatch(r'2040[0-9]{10}', row['DiscNo']):
        raise ValueError('SYNTHETIC_DISCNO_REQUIRED')
    fake_code(row['Code'])
    if row['Name'] != '架空株式会社':
        raise ValueError('SYNTHETIC_NAME_REQUIRED')
    if type(row['Title']) is not str or not re.fullmatch(r'架空開示:[A-Z0-9_ ]{1,120}', row['Title']):
        raise ValueError('SYNTHETIC_TITLE_REQUIRED')
    d = fake_date(row['DiscDate'])
    if type(row['DiscTime']) is not str or not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', row['DiscTime']):
        raise ValueError('INVALID_DISC_TIME')
    hour, minute = map(int, row['DiscTime'].split(':'))
    published = datetime(d.year, d.month, d.day, hour, minute, tzinfo=JST).astimezone(timezone.utc)
    if published > receipt:
        raise ValueError('RECEIPT_BEFORE_PUBLICATION')
    validate_rev_no(row['RevNo'])
    status = row['DiscStatus']
    if status is not None and (type(status) is not str or status not in ('revision', 'delete')):
        raise ValueError('INVALID_DISC_STATUS')
    correction = 'CORRECTION_REPORTED' if status == 'revision' else 'UNKNOWN'
    deletion = 'DELETION_REPORTED' if status == 'delete' else 'UNKNOWN'
    items, docs = row['DiscItems'], row['Docs']
    if (type(items) is not list or any(type(x) is not str or not re.fullmatch(r'[0-9]{1,8}', x) for x in items)
            or len(items) != len(set(items))):
        raise ValueError('INVALID_PUBLIC_ITEM_CODE_SHAPE')
    if (type(docs) is not list or any(type(x) is not str or x not in ('g', 's', 'x') for x in docs)
            or len(docs) != len(set(docs))):
        raise ValueError('INVALID_DOCS')
    if ((conditions.date and conditions.date != row['DiscDate']) or
            (conditions.code and conditions.code != row['Code']) or
            (conditions.from_date and row['DiscDate'] < conditions.from_date) or
            (conditions.to_date and row['DiscDate'] > conditions.to_date)):
        raise ValueError('RECORD_OUTSIDE_CONDITIONS')
    return Record(row['DiscNo'], row['Code'], sha(row['Name']), sha(row['Title']),
                  published, receipt, receipt, receipt, tuple(items), tuple(docs),
                  correction, deletion, row['RevNo'])


def parse_synthetic_page(payload, *, conditions, synthetic_received_at,
                         evidence=None, purpose=Purpose.PRIVATE,
                         requested_token=None, requested_kind=None,
                         source_contract='SYNTHETIC_GENERIC'):
    """Clock injection is exclusively for synthetic replay, never historic PIT."""
    receipt = utc(synthetic_received_at)
    if (receipt.year != 2040 or type(conditions) is not Conditions
            or type(source_contract) is not str or source_contract not in CONTRACTS):
        raise ValueError('SYNTHETIC_RECEIPT_AND_CONDITIONS_REQUIRED')
    if not evaluate(evidence, at=receipt, purpose=purpose, scope=Scope.LOCAL_METADATA).allowed:
        raise PermissionError('HOLD_UNVERIFIED_RIGHTS')
    if (requested_token is None) != (requested_kind is None):
        raise ValueError('REQUEST_TOKEN_PAIR_REQUIRED')
    if requested_token is not None:
        token(requested_token)
        if requested_kind not in ('cursor', 'pagination_key'):
            raise ValueError('INVALID_REQUEST_TOKEN_KIND')
    if type(payload) is not dict or 'data' not in payload or payload.keys() - {'data', 'cursor', 'pagination_key'}:
        raise ValueError('INVALID_PAGE_FIELDS')
    if 'cursor' in payload and 'pagination_key' in payload:
        raise ValueError('AMBIGUOUS_PAGINATION')
    if type(payload['data']) is not list:
        raise ValueError('DATA_ARRAY_REQUIRED')
    kind = next((k for k in ('cursor', 'pagination_key') if k in payload), None)
    nxt = payload[kind] if kind else None
    if nxt is not None:
        token(nxt)
    else:
        kind = None
    rows = payload['data']
    if source_contract == 'JQUANTS_V2_CURRENT':
        # Official J-Quants V2 currently returns DiscStatus=null, RevNo=number 1.
        # This is NOT a correction-history endpoint. Normalize only fake 2040 rows.
        for row in rows:
            if (type(row) is not dict or row.get('DiscStatus', object()) is not None
                    or type(row.get('RevNo')) is not int or row['RevNo'] != 1):
                raise ValueError('JQUANTS_V2_NO_REVISION_HISTORY')
        rows = [dict(row, RevNo='1') for row in rows]
    records = tuple(_record(r, receipt, conditions) for r in rows)
    if len({r.disc_no for r in records}) != len(records):
        raise ValueError('DUPLICATE_DISCNO_IN_PAGE')
    return Page(records, conditions, receipt, requested_token, requested_kind, nxt, kind,
                source_contract)


def page_digest(page):
    if type(page) is not Page:
        raise ValueError('TYPED_PAGE_REQUIRED')
    # Opaque pagination values are never included, even in this digest input.
    body = {'source': SOURCE, 'schema': SCHEMA, 'source_contract': page.source_contract,
            'records': [asdict(r) for r in page.records],
            'conditions': asdict(page.conditions), 'recorded_at': page.recorded_at.isoformat()}
    return sha(json.dumps(body, sort_keys=True, default=lambda d: d.isoformat(), ensure_ascii=True))


@dataclass(frozen=True)
class Assembly:
    observations: tuple[Record, ...]
    pagination_complete: bool
    coverage: str
    status: str
    reasons: tuple[str, ...]


def assemble_synthetic_pages(pages):
    if type(pages) is not tuple or any(type(p) is not Page for p in pages):
        raise ValueError('IMMUTABLE_TYPED_PAGES_REQUIRED')
    reasons = {'CONTINUOUS_COVERAGE_UNPROVEN'}
    observations, seen_tokens, identities = [], set(), {}
    complete = bool(pages)
    for i, page in enumerate(pages):
        if i == 0:
            if page.requested_token is not None:
                reasons.add('MISSING_INITIAL_PAGE')
        else:
            prev = pages[i-1]
            if (prev.next_token is None or page.requested_token != prev.next_token or
                    page.requested_kind != prev.next_kind):
                reasons.add('MISSING_OR_MISMATCHED_PAGE')
            if page.recorded_at < prev.recorded_at:
                reasons.add('NONMONOTONIC_RECEIPTS')
        if page.conditions != pages[0].conditions:
            reasons.add('CONDITIONS_CHANGED')
        if page.source_contract != pages[0].source_contract:
            reasons.add('SOURCE_CONTRACT_CHANGED')
        if page.next_token is not None:
            if page.next_token in seen_tokens or page.next_token == page.requested_token:
                reasons.add('CURSOR_LOOP')
            seen_tokens.add(page.next_token)
        for record in page.records:
            # Repeated observations remain receipts, never overwrite earlier ones.
            identity = (record.code, record.name_digest, record.title_digest,
                        record.published_at, record.disc_items, record.docs,
                        record.correction_state, record.deletion_state, record.rev_no)
            if record.disc_no in identities and identities[record.disc_no] != identity:
                reasons.add('CONFLICTING_DISCNO_OBSERVATIONS')
            identities[record.disc_no] = identity
            observations.append(record)
    if pages and pages[-1].next_token is not None:
        reasons.add('INCOMPLETE_PAGINATION')
    if len(reasons) > 1 or not pages:
        complete = False
    if not pages:
        reasons.add('NO_RECEIPTS')
    return Assembly(tuple(observations), complete, 'UNKNOWN', 'HOLD', tuple(sorted(reasons)))
