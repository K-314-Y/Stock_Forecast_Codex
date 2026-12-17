"""Read existing local inputs only. No provider imports, repair, or data writes."""
import csv
import hashlib
import json
import math
from collections import Counter
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

JST = ZoneInfo('Asia/Tokyo')
ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CACHE = ROOT / 'analysis/provider_test_results/yfinance_cache_2026-09-13'


def digest_file(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def aware(value):
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ValueError('NAIVE_TIMESTAMP')
    return stamp.astimezone(JST)


def session_date(value):
    if len(value) == 10:
        result = date.fromisoformat(value)
    else:
        result = aware(value).date()
    if result.weekday() >= 5:
        raise ValueError('WEEKEND_SESSION')
    return result.isoformat()


def number(value):
    if value is None or value == '':
        return None
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (ValueError, TypeError):
        return None


def bar(raw, session, provenance_id):
    result = dict(session_date=session, provenance_id=provenance_id)
    for field in ('open', 'high', 'low', 'close', 'volume', 'trading_value', 'split', 'dividend'):
        result[field] = number(raw.get(field))
    result['available_at'] = aware(raw['available_at']).isoformat() if raw.get('available_at') else None
    result['open_time'] = aware(raw['open_time']).isoformat() if raw.get('open_time') else 'UNKNOWN'
    if result['open_time'] != 'UNKNOWN' and aware(result['open_time']).date().isoformat() != session:
        raise ValueError('OPEN_TIME_SESSION_CONFLICT')
    for name in ('opening_unavailable', 'special_quote', 'limit_up', 'limit_down', 'halted'):
        value = raw.get(name) or 'UNKNOWN'
        if value not in ('TRUE', 'FALSE', 'UNKNOWN'):
            raise ValueError('FLAG_MUST_BE_TRUE_FALSE_UNKNOWN')
        result[name] = value
    issues = []
    prices = [result[k] for k in ('open', 'high', 'low', 'close')]
    if any(v is None or v <= 0 for v in prices):
        issues.append('MISSING_OR_NONPOSITIVE_OHLC')
    else:
        o, h, low, c = prices
        if low > min(o, c) + 1e-6 or h + 1e-6 < max(o, c) or h < low:
            issues.append('INVALID_OHLC')
    if result['volume'] is None or result['volume'] < 0:
        issues.append('MISSING_OR_NEGATIVE_VOLUME')
    if result['volume'] == 0:
        issues.append('ZERO_VOLUME')
    result['issues'] = issues
    return result


def assemble(raw_rows, members, sessions, provenance, metadata):
    if not sessions or sessions != sorted(set(sessions)):
        raise ValueError('EXPLICIT_ORDERED_UNIQUE_SESSIONS_REQUIRED')
    for day in sessions:
        if session_date(day) != day:
            raise ValueError('INVALID_SESSION')
    names = {m['ticker'] for m in members}
    session_set = set(sessions)
    if not names or len(names) != len(members):
        raise ValueError('DUPLICATE_OR_EMPTY_MEMBERS')
    by_key = {}
    duplicates = []
    for ticker, row in raw_rows:
        if ticker not in names or row['session_date'] not in session_set:
            raise ValueError('BAR_OUTSIDE_MEMBERS_OR_SESSIONS')
        key = (ticker, row['session_date'])
        if key in by_key:
            duplicates.append(key)
            # Retain the slot as invalid. No winner is selected.
            by_key[key] = dict(row, open=None, high=None, low=None, close=None,
                               volume=None, trading_value=None, issues=['DUPLICATE_SESSION'])
        else:
            by_key[key] = row
    metadata['duplicate_keys'] = sorted(set(duplicates))
    metadata['source_rows'] = len(raw_rows)
    return dict(members=members, sessions=sessions, bars=by_key, provenance=provenance, metadata=metadata)


def load_cache(cache=DEFAULT_CACHE):
    """Discover a fixed local cohort; never claim it represents all Japanese stocks."""
    cache = Path(cache).resolve()
    members, rows, provenance = [], [], {}
    for path in sorted(cache.glob('*_auto_adjust_false.csv')):
        ticker = path.name.removesuffix('_auto_adjust_false.csv')
        meta_path = cache / f'{ticker}_probe.json'
        meta = json.loads(meta_path.read_text(encoding='utf-8'))
        identity = meta['metadata']
        if (identity.get('symbol') != ticker + '.T' or identity.get('currency') != 'JPY'
                or identity.get('exchangeTimezoneName') != 'Asia/Tokyo'
                or identity.get('instrumentType') != 'EQUITY'):
            raise ValueError('LOCAL_CACHE_IDENTITY_CONFLICT')
        members.append(dict(ticker=ticker, exchange='XTKS', currency='JPY',
                            security_type='ORDINARY_EQUITY_CANDIDATE',
                            classification_status='PROVIDER_EQUITY_ONLY_NOT_COMMON_STOCK_VERIFIED'))
        provenance[ticker] = dict(provider='YAHOO_FINANCE_YFINANCE_LOCAL_CACHE',
                                  path=str(path), sha256=digest_file(path),
                                  metadata_path=str(meta_path), metadata_sha256=digest_file(meta_path),
                                  retrieved_at=aware(meta['retrieved_at']).isoformat(),
                                  price_basis='SPLIT_NORMALIZED_OHLC_CANDIDATE',
                                  availability_status='ASSUMED_PRIOR_SESSION_NOT_VERIFIED')
        with path.open(newline='', encoding='utf-8') as stream:
            for raw in csv.DictReader(stream):
                day = session_date(raw['Date'])
                fields = {k.lower(): raw.get(k) for k in ('Open', 'High', 'Low', 'Close', 'Volume')}
                fields.update(split=raw.get('Stock Splits'), dividend=raw.get('Dividends'))
                rows.append((ticker, bar(fields, day, ticker)))
    sessions = sorted({r['session_date'] for _, r in rows})
    return assemble(rows, members, sessions, provenance, dict(
        input_kind='EXISTING_CORE_CACHE_FIXED_COHORT',
        universe_point_in_time_status='FIXED_CURRENT_UNIVERSE',
        session_calendar_status='OBSERVED_SESSION_UNION_NOT_VERIFIED',
        price_basis='SPLIT_NORMALIZED_OHLC_CANDIDATE',
        ordinary_stock_status='CANDIDATE_PROVIDER_EQUITY',
        terms_status='UNRESOLVED_RESEARCH_ONLY',
        survivorship_bias_removed=False))


def load_csv(path, manifest_path):
    """Long CSV + an explicit fixed member/session manifest. No implicit membership inference."""
    manifest = json.loads(Path(manifest_path).read_text(encoding='utf-8'))
    status = manifest['universe_point_in_time_status']
    if status not in ('FIXED_CURRENT_UNIVERSE', 'PARTIAL', 'UNKNOWN'):
        raise ValueError('VERIFIED_PIT_NOT_SUPPORTED_BY_THIS_FIXED_MANIFEST_LOADER')
    for m in manifest['members']:
        for key in ('ticker', 'exchange', 'currency', 'security_type'):
            if not isinstance(m[key], str) or not m[key]:
                raise ValueError('INVALID_MEMBER')
    basis = manifest['price_basis']
    if basis not in ('RAW_OHLC', 'SPLIT_NORMALIZED_OHLC', 'TOTAL_RETURN_REFERENCE', 'UNKNOWN'):
        raise ValueError('UNKNOWN_PRICE_BASIS_ENUM')
    provenance = dict(input=dict(provider=manifest['provider'], path=str(Path(path).resolve()),
                                 sha256=digest_file(path), manifest_sha256=digest_file(manifest_path),
                                 manifest_path=str(Path(manifest_path).resolve()),
                                 retrieved_at=aware(manifest['retrieved_at']).isoformat(),
                                 price_basis=basis, availability_status='ROW_TIMESTAMP_OR_EXPLICIT_ASSUMPTION'))
    rows = []
    with Path(path).open(newline='', encoding='utf-8') as stream:
        reader = csv.DictReader(stream)
        if not {'session_date', 'ticker', 'open', 'high', 'low', 'close', 'volume'} <= set(reader.fieldnames or []):
            raise ValueError('CSV_COLUMNS_MISSING')
        for raw in reader:
            day = session_date(raw['session_date'])
            rows.append((raw['ticker'], bar(raw, day, 'input')))
    metadata = dict(input_kind='SUPPLIED_FIXED_MEMBER_MANIFEST', price_basis=basis,
                    universe_point_in_time_status=status, survivorship_bias_removed=False,
                    session_calendar_status=manifest.get('session_calendar_status', 'SUPPLIED_UNVERIFIED'),
                    terms_status=manifest.get('terms_status', 'UNKNOWN'))
    return assemble(rows, manifest['members'], manifest['sessions'], provenance, metadata)


def price_valid(row):
    return row is not None and not any(x in row['issues'] for x in
        ('MISSING_OR_NONPOSITIVE_OHLC', 'INVALID_OHLC', 'DUPLICATE_SESSION'))


def available(row, cutoff, config):
    if not row or row['session_date'] >= cutoff.date().isoformat():
        return False
    stamp = row['available_at'] or row['session_date'] + 'T' + config['assumed_bar_available_time'] + '+09:00'
    return aware(stamp) <= cutoff


def outcomes(current, previous, basis, config):
    """Return raw components and usable components; corporate action gaps are never guessed."""
    valid = price_valid(current)
    previous_close = previous['close'] if price_valid(previous) else None
    gap = current['open'] / previous_close - 1 if valid and previous_close else None
    oc = current['close'] / current['open'] - 1 if valid else None
    cc = current['close'] / previous_close - 1 if valid and previous_close else None
    split = current.get('split') if current else None
    dividend = current.get('dividend') if current else None
    flags = {k: current[k] if current else 'UNKNOWN' for k in
             ('open_time', 'opening_unavailable', 'special_quote', 'limit_up', 'limit_down', 'halted')}
    flags.update(open_price_observed='TRUE' if current and current['open'] is not None and current['open'] > 0 else 'FALSE',
                 open_equals_close=('TRUE' if current['open'] == current['close'] else 'FALSE') if valid else 'UNKNOWN',
                 late_open='UNKNOWN', split_event='TRUE' if split not in (None, 0, 1) else 'FALSE' if split is not None else 'UNKNOWN',
                 dividend_event='TRUE' if dividend else 'FALSE' if dividend is not None else 'UNKNOWN',
                 quality_issues=current['issues'] if current else ['MISSING_SESSION'],
                 corporate_action_gap_status='NO_KNOWN_SPLIT' if split is not None else 'UNKNOWN')
    if flags['open_time'] != 'UNKNOWN':
        flags['late_open'] = 'TRUE' if aware(flags['open_time']).time().isoformat() > config['outcome']['late_open_after'] else 'FALSE'
    raw_gap, raw_cc = gap, cc
    if flags['split_event'] == 'TRUE':
        if basis in ('RAW_OHLC', 'UNKNOWN'):
            gap = cc = None
            flags['corporate_action_gap_status'] = 'SPLIT_BASIS_UNRESOLVED_RAW_COMPONENTS_RETAINED'
        else:
            flags['corporate_action_gap_status'] = 'PROVIDER_ADJUSTED_NO_SECOND_SPLIT_APPLIED'
    flags['extreme_close_change_candidate'] = (
        'TRUE' if abs(raw_cc) >= config['outcome']['extreme_close_change_abs'] else 'FALSE') if raw_cc is not None else 'UNKNOWN'
    return dict(gap=gap, intraday_return=oc, close_to_close_return=cc,
                raw_gap=raw_gap, raw_close_to_close_return=raw_cc, flags=flags)


def coverage(dataset):
    issues = Counter(x for row in dataset['bars'].values() for x in row['issues'])
    return dict(members=len(dataset['members']), sessions=len(dataset['sessions']),
                first_session=dataset['sessions'][0], last_session=dataset['sessions'][-1],
                present_bars=len(dataset['bars']),
                missing_slots=len(dataset['members']) * len(dataset['sessions']) - len(dataset['bars']),
                issues=dict(issues), metadata=dataset['metadata'])
