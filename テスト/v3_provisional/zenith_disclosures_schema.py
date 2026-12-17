"""Pure documented-field gate. No IO, imports, content inference or raw output."""

MAX_ROWS = 500
# Local character ceilings, not provider-documented maximum lengths.
STRING_LIMITS = (
    ('symbol', 4), ('docId', 512), ('title', 8192), ('announcedAt', 256),
    ('disclosureItems', 4096), ('fileFormat', 128), ('pdfUrl', 8192),
)
FIELDS = frozenset(name for name, _ in STRING_LIMITS) | {'officialUrl'}
SCHEMA_STATES = ('UNKNOWN', 'VALIDATED_DOCUMENTED_FIELDS')


def documented_field_schema(rows):
    """Return only fixed metadata; validation never establishes coverage or PIT.

    announcedAt and disclosureItems remain opaque strings. Duplicate docId is
    rejected within this sample only; no persistent identity/revision tracking.
    """
    result = dict(documented_field_schema='UNKNOWN', coverage='UNKNOWN',
                  historical_first_seen='UNVERIFIABLE', correction_linkage='NOT_VERIFIED',
                  absence_inferred=False, pit_at_2100=False,
                  external_ai='NOT_FOR_EXTERNAL_AI', live_forecast='LIVE_FORECAST_NO_GO')
    if type(rows) is not list or not 1 <= len(rows) <= MAX_ROWS:
        return result
    seen = set()
    for row in rows:
        if (type(row) is not dict or len(row) != len(FIELDS)
                or any(type(key) is not str for key in row) or row.keys() != FIELDS):
            return result
        for name, maximum in STRING_LIMITS:
            value = row[name]
            if name == 'pdfUrl' and value is None:
                continue
            if type(value) is not str or len(value) > maximum:
                return result
        if (len(row['symbol']) != 4 or not row['symbol'].strip()
                or not row['docId'].strip() or row['officialUrl'] is not None):
            return result
        if row['docId'] in seen:
            return result
        seen.add(row['docId'])
    result['documented_field_schema'] = 'VALIDATED_DOCUMENTED_FIELDS'
    return result
