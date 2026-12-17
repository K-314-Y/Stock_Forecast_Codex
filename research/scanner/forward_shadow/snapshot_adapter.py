"""Linux-side Raw CSV (Bootstrap bundle + Daily staging) to Forward Shadow Snapshot Adapter.

Converts validated Bootstrap historical bundles and daily staged CSV packages into
provider-neutral RANKING and OUTCOME snapshots conforming to contract.py.
Never fetches network/RSS data, never modifies frozen scanner logic or Official Forecast,
and never fabricates missing splits, tradability flags, prices, or provider capabilities.
"""
import copy
import csv
import io
import os
import platform
import re
import socket
import uuid
from datetime import timedelta, timezone
from decimal import Decimal
from pathlib import Path

from ..data import aware
from . import contract, engine, input_staging, storage

BUNDLE_SCHEMA = 'forward-bootstrap-bundle-v1'
ADAPTER_METADATA_SCHEMA = 'forward-adapter-metadata-v1'
JST = timezone(timedelta(hours=9))

BUNDLE_MANIFEST_FIELDS = {
    'schema_version', 'bundle_id', 'data_kind', 'source',
    'acquisition_mode', 'acquisition_method',
    'created_at_jst', 'created_at_utc',
    'producer_host', 'producer_os', 'sessions',
}
BUNDLE_SESSION_FIELDS = {
    'source_session', 'csv_filename', 'csv_sha256', 'row_count',
    'source', 'acquisition_method', 'retrieved_at_jst', 'retrieved_at_utc',
}
CANDIDATE_MEMBER_REQUIRED = {'ticker', 'exchange', 'currency', 'security_type'}
CANDIDATE_MEMBER_OPTIONAL = {'listed_from', 'delisted_from'}
SESSION_META_FIELDS = {
    'source_session', 'source_as_of', 'available_at', 'revision_as_of',
    'retrieved_at', 'available_at_basis', 'confirmed_unpriced', 'fetch_errors',
    'documented_missing_tickers', 'bar_annotations',
}
UNPRICED_RECORD_FIELDS = {
    'ticker', 'query_status', 'available_at', 'revision_as_of',
    'open_time', 'volume', 'reason', 'observed_at', 'evidence_locator',
    'evidence_sha256', *contract.FLAGS,
}
MISSING_REASON_STATUS = {
    'PRE_LISTING': 'CONFIRMED_NOT_LISTED',
    'DELISTED': 'CONFIRMED_DELISTED',
    'CONFIRMED_NO_TRADE': 'CONFIRMED_NO_TRADE',
    'CONFIRMED_HALTED': 'CONFIRMED_HALTED',
}
CONFIRMED_MISSING_QUERY_STATUSES = frozenset(MISSING_REASON_STATUS.values())
MISSING_RECORD_FIELDS = {'reason', 'query_status', 'observed_at', 'evidence_locator', 'evidence_sha256'}
UNPRICED_EVIDENCE_FIELDS = MISSING_RECORD_FIELDS
BAR_ANNOTATION_FIELDS = {
    'split', 'dividend', 'adjustment_factor', 'open_time',
    'available_at', 'revision_as_of', *contract.FLAGS,
}
FORBIDDEN_AVAILABLE_AT_BASES = {
    'PACKAGE_CREATED_AT', 'OBSERVED_AT', 'RETRIEVED_AT', 'BACKFILL_ASSUMED', 'UNKNOWN',
}

SYNTHETIC_PROVIDER = {
    'provider_id': 'SYNTHETIC_TEST_ONLY',
    'product_tier': 'SYNTHETIC_OFFLINE_PHASE1',
    'capacity_symbols': 500,
    'previous_session_by_next_morning': True,
    'stable_500_plus': True,
    'raw_ohlcv': True,
    'split_identifiable': True,
    'session_consistent': True,
    'price_basis': 'RAW_OHLC',
    'volume_basis': 'RAW_SHARES',
    'raw_basis_evidence': 'SYNTHETIC_TEST_FIXTURE_ONLY_NO_MARKET_CLAIM',
    'point_in_time_membership': 'SYNTHETIC_DECLARED_FOR_TEST',
    'missing_and_halt_status': 'SYNTHETIC_EXPLICIT_STATUS_FOR_TEST',
    'correction_policy': 'SYNTHETIC_TIMESTAMPED_VINTAGES',
    'rate_limit': 'UNKNOWN',
    'cost': 'UNKNOWN',
}

# Production Rakuten MS II RSS remains unverified in Phase 1; capabilities must not be faked as True.
RAKUTEN_MS2_RSS_UNVERIFIED_PROVIDER = {
    'provider_id': 'RAKUTEN_MS2_RSS',
    'product_tier': 'MARKET_SPEED_II_RSS',
    'capacity_symbols': 500,
    'previous_session_by_next_morning': False,
    'stable_500_plus': False,
    'raw_ohlcv': False,
    'split_identifiable': False,
    'session_consistent': False,
    'price_basis': 'UNKNOWN',
    'volume_basis': 'UNKNOWN',
    'raw_basis_evidence': 'UNKNOWN',
    'point_in_time_membership': 'UNKNOWN',
    'missing_and_halt_status': 'UNKNOWN',
    'correction_policy': 'UNKNOWN',
    'rate_limit': 'UNKNOWN',
    'cost': 'UNKNOWN',
}

APPROVED_PROVIDERS = {'SYNTHETIC_TEST_ONLY'}


class AdapterError(ValueError):
    """Explicit fail-closed error raised by the snapshot adapter."""

    def __init__(self, reason, detail=None):
        super().__init__(reason if detail is None else f'{reason}: {detail}')
        self.reason = reason
        self.detail = detail


def _require(condition, reason, detail=None):
    if not condition:
        raise AdapterError(reason, detail)


def _default_timestamps():
    now = engine.utc_now().astimezone(timezone.utc)
    return {
        'created_at_jst': now.astimezone(JST).isoformat(),
        'created_at_utc': now.isoformat().replace('+00:00', 'Z'),
    }


def _lane_for_kind(data_kind):
    _require(data_kind in ('TEST_FIXTURE', 'RAW'), 'INVALID_DATA_KIND', data_kind)
    return 'fixtures' if data_kind == 'TEST_FIXTURE' else 'raw'


def _check_identifier(value, label):
    _require(isinstance(value, str) and bool(re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}', value)),
             f'INVALID_{label}', str(value))
    return value


def _check_aware_timestamp(value, label):
    _require(isinstance(value, str) and bool(value.strip()), f'MISSING_{label}')
    try:
        return aware(value)
    except (TypeError, ValueError) as exc:
        raise AdapterError(f'INVALID_TIMESTAMP_{label}', str(value)) from exc


def _parse_csv_records(csv_bytes, source_session, source, data_kind):
    """Validate CSV with input_staging.csv_rows and parse raw OHLCV rows without coercion."""
    try:
        expected_count = input_staging.csv_rows(csv_bytes, source_session, source, data_kind)
    except input_staging.InvalidPackage as exc:
        raise AdapterError(f'CSV_VALIDATION_{exc.reason}', source_session) from exc

    reader = csv.DictReader(io.StringIO(csv_bytes.decode('utf-8-sig'), newline=''), strict=True)
    records = {}
    for row in reader:
        code = row['Code']
        open_v = float(Decimal(row['Open']))
        high_v = float(Decimal(row['High']))
        low_v = float(Decimal(row['Low']))
        close_v = float(Decimal(row['Close']))
        vol_v = float(Decimal(row['Volume']))
        # Unpriced stocks must never be fabricated with 0 or negative prices in CSV.
        _require(open_v > 0 and high_v > 0 and low_v > 0 and close_v > 0,
                 'ZERO_OR_NEGATIVE_PRICE_FABRICATION_REJECTED', f'{code}@{source_session}')
        _require(low_v <= min(open_v, close_v) + 1e-9 and high_v + 1e-9 >= max(open_v, close_v),
                 'INVALID_OHLC_ENVELOPE', f'{code}@{source_session}')
        tv_raw = row.get('TradingValue', '').strip() if row.get('TradingValue') is not None else ''
        tv_v = float(Decimal(tv_raw)) if tv_raw else None
        src_raw = row.get('Source', '').strip() if row.get('Source') is not None else ''
        records[code] = {
            'ticker': code,
            'session_date': source_session,
            'open': open_v,
            'high': high_v,
            'low': low_v,
            'close': close_v,
            'volume': vol_v,
            'trading_value': tv_v,
            'source': src_raw or source,
        }
    _require(len(records) == expected_count, 'CSV_ROW_COUNT_MISMATCH', source_session)
    return records


def build_bootstrap_bundle(bundle_id, session_csvs, source, data_kind='TEST_FIXTURE',
                           acquisition_method='SYNTHETIC_BOOTSTRAP_BACKFILL',
                           inputs=input_staging.INPUTS, retrieved_timestamps=None,
                           created_timestamps=None):
    """Create an immutable multi-session Bootstrap bundle under inputs/bootstrap/<lane>/<bundle_id>."""
    _check_identifier(bundle_id, 'BUNDLE_ID')
    lane = _lane_for_kind(data_kind)
    _require(isinstance(source, str) and bool(re.fullmatch(r'[A-Z][A-Z0-9_.-]{0,63}', source)),
             'SOURCE_IDENTIFIER', str(source))
    _require(contract.nonblank(acquisition_method), 'ACQUISITION_METHOD_REQUIRED')
    if data_kind == 'TEST_FIXTURE':
        _require(source == 'SYNTHETIC_TEST_ONLY', 'FIXTURE_SOURCE_MUST_BE_SYNTHETIC')
    else:
        _require(source != 'SYNTHETIC_TEST_ONLY', 'FIXTURE_CANNOT_BE_RAW')
    _require(isinstance(session_csvs, dict) and len(session_csvs) > 0, 'EMPTY_BOOTSTRAP_SESSIONS')

    parent = input_staging.directory(Path(inputs) / 'bootstrap' / lane)
    bundle_dir = input_staging.safe_path(parent / bundle_id)
    bundle_dir.mkdir()  # Exclusive reservation; raises FileExistsError if bundle_id already exists.
    bars_dir = input_staging.safe_path(bundle_dir / 'bars')
    bars_dir.mkdir()

    now_pair = created_timestamps or _default_timestamps()
    input_staging.check_times(now_pair['created_at_jst'], now_pair['created_at_utc'])

    session_entries = []
    for session_day in sorted(session_csvs):
        contract.session(session_day)
        raw_input = session_csvs[session_day]
        csv_bytes = raw_input if isinstance(raw_input, bytes) else input_staging.read_file(raw_input)
        _parse_csv_records(csv_bytes, session_day, source, data_kind)
        count = input_staging.csv_rows(csv_bytes, session_day, source, data_kind)
        filename = f'raw_ohlcv_{session_day}.csv'
        csv_hash = input_staging.digest(csv_bytes)
        input_staging.write_new(bars_dir / filename, csv_bytes)
        os.chmod(bars_dir / filename, 0o444)

        ret_pair = (retrieved_timestamps or {}).get(session_day) or now_pair
        r_jst = ret_pair.get('retrieved_at_jst') or ret_pair['created_at_jst']
        r_utc = ret_pair.get('retrieved_at_utc') or ret_pair['created_at_utc']
        input_staging.check_times(r_jst, r_utc)
        session_entries.append({
            'source_session': session_day,
            'csv_filename': filename,
            'csv_sha256': csv_hash,
            'row_count': count,
            'source': source,
            'acquisition_method': acquisition_method,
            'retrieved_at_jst': r_jst,
            'retrieved_at_utc': r_utc,
        })

    manifest = {
        'schema_version': BUNDLE_SCHEMA,
        'bundle_id': bundle_id,
        'data_kind': data_kind,
        'source': source,
        'acquisition_mode': 'HISTORICAL_BACKFILL',
        'acquisition_method': acquisition_method,
        'created_at_jst': now_pair['created_at_jst'],
        'created_at_utc': now_pair['created_at_utc'],
        'producer_host': socket.gethostname(),
        'producer_os': platform.system(),
        'sessions': session_entries,
    }
    manifest_bytes = input_staging.json_bytes(manifest)
    input_staging.write_new(bundle_dir / 'bundle_manifest.json', manifest_bytes)
    os.chmod(bundle_dir / 'bundle_manifest.json', 0o444)
    input_staging.sync_dir(bars_dir)
    input_staging.sync_dir(bundle_dir)
    input_staging.sync_dir(parent)
    validate_bootstrap_bundle(bundle_dir, expected_data_kind=data_kind)
    return bundle_dir


def validate_bootstrap_bundle(bundle_dir, expected_data_kind=None):
    """Validate a Bootstrap bundle directory, its manifest, and all per-session CSVs."""
    try:
        bundle_dir = input_staging.safe_path(bundle_dir)
    except input_staging.InvalidPackage as exc:
        raise AdapterError(exc.reason) from exc
    _require(bundle_dir.is_dir(), 'BOOTSTRAP_BUNDLE_MISSING', str(bundle_dir))
    _require({p.name for p in bundle_dir.iterdir()} == {'bundle_manifest.json', 'bars'},
             'BOOTSTRAP_BUNDLE_UNEXPECTED_FILES')

    bars_dir = input_staging.safe_path(bundle_dir / 'bars')
    _require(bars_dir.is_dir(), 'BOOTSTRAP_BARS_DIR_MISSING')

    try:
        manifest_bytes = input_staging.read_file(bundle_dir / 'bundle_manifest.json')
        manifest = input_staging.load_json(manifest_bytes)
    except input_staging.InvalidPackage as exc:
        raise AdapterError(f'BOOTSTRAP_MANIFEST_{exc.reason}') from exc

    _require(set(manifest) == BUNDLE_MANIFEST_FIELDS, 'BOOTSTRAP_MANIFEST_FIELDS_MISMATCH')
    _require(manifest['schema_version'] == BUNDLE_SCHEMA, 'BOOTSTRAP_SCHEMA_VERSION_MISMATCH')
    _check_identifier(manifest['bundle_id'], 'BUNDLE_ID')
    _require(manifest['bundle_id'] == bundle_dir.name, 'BOOTSTRAP_BUNDLE_ID_DIR_MISMATCH')
    _require(manifest['data_kind'] in ('TEST_FIXTURE', 'RAW'), 'BOOTSTRAP_DATA_KIND_INVALID')
    if expected_data_kind is not None:
        _require(manifest['data_kind'] == expected_data_kind, 'LANE_DATA_KIND_MISMATCH')
    expected_lane = _lane_for_kind(manifest['data_kind'])
    if bundle_dir.parent.name in ('fixtures', 'raw'):
        _require(bundle_dir.parent.name == expected_lane, 'BOOTSTRAP_LANE_DIRECTORY_MISMATCH')

    _require(manifest['acquisition_mode'] == 'HISTORICAL_BACKFILL', 'BOOTSTRAP_ACQUISITION_MODE_INVALID')
    _require(contract.nonblank(manifest['acquisition_method']), 'BOOTSTRAP_ACQUISITION_METHOD_INVALID')
    _require(isinstance(manifest['source'], str) and bool(re.fullmatch(r'[A-Z][A-Z0-9_.-]{0,63}', manifest['source'])),
             'BOOTSTRAP_SOURCE_INVALID')
    if manifest['data_kind'] == 'TEST_FIXTURE':
        _require(manifest['source'] == 'SYNTHETIC_TEST_ONLY', 'FIXTURE_SOURCE_MUST_BE_SYNTHETIC')
    else:
        _require(manifest['source'] != 'SYNTHETIC_TEST_ONLY', 'FIXTURE_CANNOT_BE_RAW')

    for key in ('producer_host', 'producer_os'):
        _require(isinstance(manifest[key], str) and 0 < len(manifest[key]) <= 255
                 and all(ord(c) >= 32 for c in manifest[key]), 'BOOTSTRAP_PRODUCER_METADATA_INVALID')
    try:
        input_staging.check_times(manifest['created_at_jst'], manifest['created_at_utc'])
    except input_staging.InvalidPackage as exc:
        raise AdapterError(f'BOOTSTRAP_{exc.reason}') from exc

    entries = manifest['sessions']
    _require(isinstance(entries, list) and len(entries) > 0, 'BOOTSTRAP_SESSIONS_EMPTY')

    seen_sessions = []
    expected_filenames = set()
    parsed_by_session = {}
    entry_by_session = {}

    for entry in entries:
        _require(isinstance(entry, dict) and set(entry) == BUNDLE_SESSION_FIELDS,
                 'BOOTSTRAP_SESSION_ENTRY_FIELDS_MISMATCH')
        s_day = contract.session(entry['source_session'])
        seen_sessions.append(s_day)
        expected_name = f'raw_ohlcv_{s_day}.csv'
        _require(entry['csv_filename'] == expected_name, 'BOOTSTRAP_CSV_FILENAME_MISMATCH', s_day)
        _require(isinstance(entry['csv_sha256'], str) and bool(re.fullmatch(r'[0-9a-f]{64}', entry['csv_sha256'])),
                 'BOOTSTRAP_CSV_HASH_FORMAT_INVALID', s_day)
        _require(type(entry['row_count']) is int and entry['row_count'] > 0,
                 'BOOTSTRAP_ROW_COUNT_INVALID', s_day)
        _require(entry['source'] == manifest['source'], 'BOOTSTRAP_SESSION_SOURCE_MISMATCH', s_day)
        _require(contract.nonblank(entry['acquisition_method']),
                 'BOOTSTRAP_SESSION_ACQUISITION_METHOD_INVALID', s_day)
        try:
            input_staging.check_times(entry['retrieved_at_jst'], entry['retrieved_at_utc'])
        except input_staging.InvalidPackage as exc:
            raise AdapterError(f'BOOTSTRAP_SESSION_{exc.reason}', s_day) from exc

        csv_path = input_staging.safe_path(bars_dir / expected_name)
        try:
            csv_bytes = input_staging.read_file(csv_path)
        except input_staging.InvalidPackage as exc:
            raise AdapterError(f'BOOTSTRAP_CSV_{exc.reason}', s_day) from exc
        actual_hash = input_staging.digest(csv_bytes)
        _require(actual_hash == entry['csv_sha256'], 'CSV_HASH_MISMATCH', f'bootstrap:{s_day}')
        records = _parse_csv_records(csv_bytes, s_day, entry['source'], manifest['data_kind'])
        _require(len(records) == entry['row_count'], 'BOOTSTRAP_ROW_COUNT_MISMATCH', s_day)

        expected_filenames.add(expected_name)
        parsed_by_session[s_day] = records
        entry_by_session[s_day] = dict(entry, locator=f'bootstrap/{expected_lane}/{manifest["bundle_id"]}/bars/{expected_name}')

    _require(seen_sessions == sorted(set(seen_sessions)), 'BOOTSTRAP_SESSIONS_NOT_STRICTLY_ORDERED_UNIQUE')
    actual_files = {p.name for p in bars_dir.iterdir()}
    _require(actual_files == expected_filenames, 'BOOTSTRAP_BARS_DIR_FILE_MISMATCH')

    return {
        'manifest': manifest,
        'manifest_sha256': input_staging.digest(manifest_bytes),
        'manifest_locator': f'bootstrap/{expected_lane}/{manifest["bundle_id"]}/bundle_manifest.json',
        'sessions': entry_by_session,
        'records_by_session': parsed_by_session,
    }


def load_staged_daily_packages(inputs=input_staging.INPUTS, data_kind='TEST_FIXTURE', *, package_targets=None):
    """Load and validate all staged daily packages for the specified lane, indexed by source_session."""
    lane = _lane_for_kind(data_kind)
    lane_dir = input_staging.safe_path(Path(inputs) / lane)
    if not lane_dir.exists():
        return {}
    _require(lane_dir.is_dir(), 'DAILY_STAGE_LANE_NOT_DIR', str(lane_dir))

    by_source_session = {}
    # Audits read only packages referenced at creation; later arrivals are independent inputs.
    paths = (lane_dir.iterdir() if package_targets is None
             else (lane_dir / contract.session(t) for t in package_targets))
    for pkg_dir in sorted(paths):
        pkg_dir = input_staging.safe_path(pkg_dir)
        _require(pkg_dir.is_dir(), 'UNEXPECTED_NON_DIR_IN_STAGE_LANE', str(pkg_dir))
        try:
            manifest, payload = input_staging.validate(pkg_dir, staged=True)
        except input_staging.InvalidPackage as exc:
            raise AdapterError(f'DAILY_STAGE_{exc.reason}', str(pkg_dir.name)) from exc

        _require(manifest['data_kind'] == data_kind, 'LANE_DATA_KIND_MISMATCH', str(pkg_dir.name))
        _require(pkg_dir.name == manifest['target_session'], 'DAILY_STAGE_DIR_TARGET_MISMATCH', str(pkg_dir.name))
        s_day = contract.session(manifest['source_session'])
        csv_name = manifest['csv_filename']
        csv_bytes = payload[csv_name]
        records = _parse_csv_records(csv_bytes, s_day, manifest['source'], data_kind)

        receipt_bytes = input_staging.read_file(pkg_dir / 'validation.json')
        receipt = input_staging.load_json(receipt_bytes)
        info = {
            'package_dir': pkg_dir,
            'stage_target_session': manifest['target_session'],
            'source_session': s_day,
            'manifest': manifest,
            'manifest_sha256': receipt['manifest_sha256'],
            'manifest_locator': f'{lane}/{pkg_dir.name}/manifest.json',
            'csv_sha256': manifest['csv_sha256'],
            'csv_locator': f'{lane}/{pkg_dir.name}/{csv_name}',
            'receipt': receipt,
            'receipt_sha256': input_staging.digest(receipt_bytes),
            'receipt_locator': f'{lane}/{pkg_dir.name}/validation.json',
            'records': records,
            'acquisition_mode': 'DAILY_FORWARD_STAGING',
        }
        if s_day in by_source_session:
            prev = by_source_session[s_day]
            _require(prev['csv_sha256'] == info['csv_sha256'] and prev['records'] == info['records']
                     and prev['manifest']['source'] == info['manifest']['source'],
                     'CONFLICTING_DAILY_STAGE_FOR_SOURCE_SESSION', s_day)
        by_source_session[s_day] = info
    return by_source_session


def reconcile_history_sessions(required_sessions, bootstrap_data, daily_packages,
                               expected_source, data_kind, allow_identical_overlap=True):
    """Integrate Bootstrap backfill and Daily staged packages across explicit exchange sessions.

    Never drops missing exchange sessions to fake a 70-day window, and never overwrites
    conflicting Raw values between Bootstrap and Daily staging.
    """
    b_sessions = bootstrap_data['sessions'] if bootstrap_data else {}
    b_records = bootstrap_data['records_by_session'] if bootstrap_data else {}
    if bootstrap_data:
        _require(bootstrap_data['manifest']['data_kind'] == data_kind, 'LANE_DATA_KIND_MISMATCH')
        _require(bootstrap_data['manifest']['source'] == expected_source, 'BOOTSTRAP_SOURCE_MISMATCH')

    for s_day, pkg in daily_packages.items():
        _require(pkg['manifest']['data_kind'] == data_kind, 'LANE_DATA_KIND_MISMATCH', s_day)
        _require(pkg['manifest']['source'] == expected_source, 'DAILY_SOURCE_MISMATCH', s_day)

    all_available_days = set(b_sessions) | set(daily_packages)
    resolved = {}
    reconciled_overlaps = []

    for s_day in required_sessions:
        in_boot = s_day in b_sessions
        in_daily = s_day in daily_packages
        _require(in_boot or in_daily, 'MISSING_EXCHANGE_SESSION_PACKAGE', s_day)

        if in_boot and in_daily:
            b_entry = b_sessions[s_day]
            d_pkg = daily_packages[s_day]
            same_hash = b_entry['csv_sha256'] == d_pkg['csv_sha256']
            same_rows = b_records[s_day] == d_pkg['records']
            _require(same_hash and same_rows, 'BOOTSTRAP_DAILY_VALUE_CONFLICT', s_day)
            _require(allow_identical_overlap, 'BOOTSTRAP_DAILY_DUPLICATE_SESSION_REJECTED', s_day)
            reconciled_overlaps.append(s_day)
            resolved[s_day] = {
                'origin': 'RECONCILED_BOOTSTRAP_AND_DAILY',
                'source_id': f'daily:{s_day}',
                'secondary_source_id': f'bootstrap:{bootstrap_data["manifest"]["bundle_id"]}:{s_day}',
                'csv_sha256': d_pkg['csv_sha256'],
                'locator': d_pkg['csv_locator'],
                'retrieved_at_jst': d_pkg['manifest']['created_at_jst'],
                'records': d_pkg['records'],
                'daily_package': d_pkg,
                'bootstrap_entry': b_entry,
            }
        elif in_daily:
            d_pkg = daily_packages[s_day]
            resolved[s_day] = {
                'origin': 'DAILY_FORWARD_STAGING',
                'source_id': f'daily:{s_day}',
                'secondary_source_id': None,
                'csv_sha256': d_pkg['csv_sha256'],
                'locator': d_pkg['csv_locator'],
                'retrieved_at_jst': d_pkg['manifest']['created_at_jst'],
                'records': d_pkg['records'],
                'daily_package': d_pkg,
                'bootstrap_entry': None,
            }
        else:
            b_entry = b_sessions[s_day]
            bundle_id = bootstrap_data['manifest']['bundle_id']
            resolved[s_day] = {
                'origin': 'HISTORICAL_BACKFILL',
                'source_id': f'bootstrap:{bundle_id}:{s_day}',
                'secondary_source_id': None,
                'csv_sha256': b_entry['csv_sha256'],
                'locator': b_entry['locator'],
                'retrieved_at_jst': b_entry['retrieved_at_jst'],
                'records': b_records[s_day],
                'daily_package': None,
                'bootstrap_entry': b_entry,
            }

    return resolved, reconciled_overlaps, all_available_days


def validate_provider_for_phase1(provider, data_kind):
    """Enforce Phase 1 provider gate: only SYNTHETIC_TEST_ONLY is approved; Rakuten RSS is gated."""
    _require(isinstance(provider, dict), 'PROVIDER_DICT_REQUIRED')
    try:
        contract.exact_fields(provider, contract.PROVIDER_FIELDS, 'PROVIDER')
    except ValueError as exc:
        raise AdapterError(str(exc)) from exc

    pid = provider['provider_id']
    if data_kind == 'TEST_FIXTURE':
        _require(pid == 'SYNTHETIC_TEST_ONLY', 'RAW_PROVIDER_IN_FIXTURE_LANE', pid)
    else:
        _require(pid != 'SYNTHETIC_TEST_ONLY', 'FIXTURE_PROVIDER_IN_RAW_LANE', pid)

    if pid not in APPROVED_PROVIDERS:
        # Phase 1 forbids spoofing True capabilities on unverified production providers such as RAKUTEN_MS2_RSS.
        raise AdapterError('UNAPPROVED_PRODUCTION_PROVIDER', pid)


def _validate_candidate_members(candidates):
    """Validate candidate member universe without pre-filtering or capping to 500."""
    _require(isinstance(candidates, list) and len(candidates) > 0, 'CANDIDATE_MEMBERS_REQUIRED')
    seen = set()
    clean_members = []
    lifecycle = {}
    for item in candidates:
        _require(isinstance(item, dict), 'MEMBER_OBJECT_REQUIRED')
        extra = set(item) - (CANDIDATE_MEMBER_REQUIRED | CANDIDATE_MEMBER_OPTIONAL)
        _require(not extra, 'MEMBER_FIELDS_MISMATCH', ','.join(sorted(extra)))
        _require(CANDIDATE_MEMBER_REQUIRED <= set(item), 'MEMBER_FIELDS_MISMATCH')
        for k in CANDIDATE_MEMBER_REQUIRED:
            _require(contract.nonblank(item[k]), 'MEMBER_FIELD_BLANK', k)
        ticker = item['ticker']
        _require(bool(re.fullmatch(r'[0-9A-Z]{4,5}', ticker)), 'MEMBER_TICKER_FORMAT', ticker)
        _require(ticker not in seen, 'MEMBERS_DUPLICATE_OR_INVALID', ticker)
        seen.add(ticker)

        listed_from = item.get('listed_from')
        delisted_from = item.get('delisted_from')
        if listed_from is not None:
            contract.session(listed_from)
        if delisted_from is not None:
            contract.session(delisted_from)
        if listed_from is not None and delisted_from is not None:
            _require(listed_from < delisted_from, 'INVALID_MEMBER_LIFECYCLE_RANGE', ticker)

        clean_members.append({k: item[k] for k in CANDIDATE_MEMBER_REQUIRED})
        lifecycle[ticker] = {'listed_from': listed_from, 'delisted_from': delisted_from}
    return clean_members, lifecycle


def _is_member_active_on_session(ticker, session_day, lifecycle):
    info = lifecycle[ticker]
    if info['listed_from'] is not None and session_day < info['listed_from']:
        return False
    if info['delisted_from'] is not None and session_day >= info['delisted_from']:
        return False
    return True


def _verify_evidence_record(record, label, lane, inputs_root):
    """Verify a missing/unpriced evidence reference: lane-local file that exists and matches its SHA-256."""
    loc = record.get('evidence_locator')
    sha = record.get('evidence_sha256')
    _require(isinstance(loc, str) and loc.startswith(f'evidence/{lane}/') and '\\' not in loc
             and not Path(loc).is_absolute() and '..' not in Path(loc).parts,
             'MISSING_EVIDENCE_LOCATOR_INVALID', label)
    _require(isinstance(sha, str) and bool(re.fullmatch(r'[0-9a-f]{64}', sha)),
             'MISSING_EVIDENCE_HASH_FORMAT_INVALID', label)
    try:
        data = input_staging.read_file(Path(inputs_root) / loc)
    except input_staging.InvalidPackage as exc:
        raise AdapterError('MISSING_EVIDENCE_FILE_MISSING', label) from exc
    _require(input_staging.digest(data) == sha, 'MISSING_EVIDENCE_HASH_MISMATCH', label)


def _check_observed_at(record, session_day, retrieved_dt, source_dt, label, require_after_close):
    observed = _check_aware_timestamp(record.get('observed_at'), 'OBSERVED_AT')
    _require(observed <= retrieved_dt, 'MISSING_OBSERVED_AT_AFTER_RETRIEVAL', label)
    _require(observed <= source_dt, 'MISSING_OBSERVED_AT_AFTER_SOURCE_AS_OF', label)
    if require_after_close:
        _require(observed >= contract.stamp(session_day, '15:30:00'),
                 'MISSING_OBSERVED_BEFORE_SESSION_CLOSE', label)


def _validate_session_observation_meta(session_day, meta, default_retrieved_at, inputs_root, lane):
    """Validate session-level observation/publication timestamps without fabricating backdated values.

    Missing/unpriced claims require a confirmed query status, observation time and a verifiable
    evidence file; code-only missing lists are never accepted as normal missing.
    """
    _require(isinstance(meta, dict), 'SESSION_METADATA_REQUIRED', session_day)
    unknown_keys = set(meta) - SESSION_META_FIELDS
    _require(not unknown_keys, 'SESSION_METADATA_UNKNOWN_FIELDS', ','.join(sorted(unknown_keys)))
    if 'source_session' in meta:
        _require(meta['source_session'] == session_day, 'SESSION_METADATA_DATE_MISMATCH', session_day)

    basis = meta.get('available_at_basis')
    if basis is not None:
        _require(basis not in FORBIDDEN_AVAILABLE_AT_BASES,
                 'INVALID_AVAILABLE_AT_BASIS_CONFLATION', f'{session_day}:{basis}')

    # Provider available_at, revision_as_of, and source_as_of must be explicitly supplied, never fabricated.
    for key in ('source_as_of', 'available_at', 'revision_as_of'):
        _require(key in meta and meta[key] is not None, f'MISSING_EXPLICIT_{key.upper()}', session_day)
        _check_aware_timestamp(meta[key], key.upper())

    retrieved_at = meta.get('retrieved_at', default_retrieved_at)
    _check_aware_timestamp(retrieved_at, 'RETRIEVED_AT')

    avail_dt = aware(meta['available_at'])
    rev_dt = aware(meta['revision_as_of'])
    src_dt = aware(meta['source_as_of'])
    ret_dt = aware(retrieved_at)
    close_dt = contract.stamp(session_day, '15:30:00')

    _require(avail_dt >= close_dt, 'FINAL_DAILY_OHLCV_AVAILABLE_BEFORE_SESSION_CLOSE', session_day)
    _require(avail_dt <= rev_dt <= src_dt <= ret_dt,
             'SESSION_TIMESTAMP_ORDER_INVALID', session_day)

    fetch_errors = meta.get('fetch_errors', {})
    _require(isinstance(fetch_errors, dict), 'FETCH_ERRORS_MAP_REQUIRED', session_day)

    unpriced = meta.get('confirmed_unpriced', {})
    _require(isinstance(unpriced, dict), 'INVALID_UNPRICED_RECORD', session_day)
    for ticker, rec in unpriced.items():
        label = f'{ticker}@{session_day}'
        _require(isinstance(rec, dict), 'INVALID_UNPRICED_RECORD', label)
        q_status = rec.get('query_status')
        _require(q_status in ('CONFIRMED_NO_TRADE', 'CONFIRMED_HALTED'),
                 'RSS_FETCH_ERROR_CANNOT_BE_TREATED_AS_UNPRICED', f'{label}:{q_status}')
        extra = set(rec) - UNPRICED_RECORD_FIELDS
        _require(not extra, 'INVALID_UNPRICED_RECORD_FIELDS', ','.join(sorted(extra)))
        _require(UNPRICED_EVIDENCE_FIELDS <= set(rec), 'UNPRICED_EVIDENCE_FIELDS_REQUIRED', label)
        _require(rec['reason'] == q_status, 'MISSING_QUERY_STATUS_REASON_MISMATCH', label)
        _require(rec.get('ticker', ticker) == ticker, 'UNPRICED_TICKER_KEY_MISMATCH', label)
        _check_observed_at(rec, session_day, ret_dt, src_dt, label, True)
        _verify_evidence_record(rec, label, lane, inputs_root)

    documented = meta.get('documented_missing_tickers')
    documented = {} if documented is None else documented
    # A bare list/set of ticker codes is not evidence of a legitimate missing slot.
    _require(isinstance(documented, dict), 'DOCUMENTED_MISSING_EVIDENCE_RECORD_REQUIRED', session_day)
    clean_documented = {}
    for ticker, rec in documented.items():
        label = f'{ticker}@{session_day}'
        _require(isinstance(rec, dict), 'DOCUMENTED_MISSING_EVIDENCE_RECORD_REQUIRED', label)
        q_status = rec.get('query_status')
        _require(q_status in CONFIRMED_MISSING_QUERY_STATUSES,
                 'MISSING_QUERY_STATUS_NOT_CONFIRMED', f'{label}:{q_status}')
        _require(set(rec) == MISSING_RECORD_FIELDS, 'DOCUMENTED_MISSING_FIELDS_MISMATCH', label)
        reason = rec['reason']
        _require(reason in MISSING_REASON_STATUS, 'DOCUMENTED_MISSING_REASON_INVALID', f'{label}:{reason}')
        _require(MISSING_REASON_STATUS[reason] == q_status, 'MISSING_QUERY_STATUS_REASON_MISMATCH', label)
        _check_observed_at(rec, session_day, ret_dt, src_dt, label,
                           reason in ('CONFIRMED_NO_TRADE', 'CONFIRMED_HALTED'))
        _verify_evidence_record(rec, label, lane, inputs_root)
        clean_documented[ticker] = dict(rec)

    return {
        'source_as_of': meta['source_as_of'],
        'available_at': meta['available_at'],
        'revision_as_of': meta['revision_as_of'],
        'retrieved_at': retrieved_at,
        'retrieved_dt': ret_dt,
        'confirmed_unpriced': unpriced,
        'fetch_errors': fetch_errors,
        'documented_missing': clean_documented,
        'bar_annotations': meta.get('bar_annotations') or {},
    }


def _build_bar_from_csv_record(record, source_id, session_meta, ticker_annotation=None):
    """Construct a contract-compliant bar from an observed CSV row.

    Unknown split, dividend, adjustment_factor, and open_time are always None (never 1.0 or 0.0).
    Unknown tradability flags are always 'UNKNOWN' (never 'FALSE').
    """
    ann = ticker_annotation or {}
    unknown_ann = set(ann) - BAR_ANNOTATION_FIELDS
    _require(not unknown_ann, 'UNKNOWN_BAR_ANNOTATION_FIELDS', ','.join(sorted(unknown_ann)))

    avail = ann.get('available_at', session_meta['available_at'])
    rev = ann.get('revision_as_of', session_meta['revision_as_of'])
    _check_aware_timestamp(avail, 'BAR_AVAILABLE_AT')
    _check_aware_timestamp(rev, 'BAR_REVISION_AS_OF')

    # Never substitute package/retrieval time for missing provider available_at.
    split_val = ann.get('split', None)
    div_val = ann.get('dividend', None)
    adj_val = ann.get('adjustment_factor', None)
    open_time_val = ann.get('open_time', None)
    if open_time_val is not None:
        ot = _check_aware_timestamp(open_time_val, 'OPEN_TIME')
        _require(ot.date().isoformat() == record['session_date'], 'OPEN_TIME_SESSION_CONFLICT')

    flags = {}
    for flag in contract.FLAGS:
        val = ann.get(flag, 'UNKNOWN')
        _require(val in ('TRUE', 'FALSE', 'UNKNOWN'), 'EXPLICIT_TRADABILITY_FLAGS_REQUIRED', flag)
        flags[flag] = val

    return {
        'ticker': record['ticker'],
        'session_date': record['session_date'],
        'source_id': source_id,
        'open': record['open'],
        'high': record['high'],
        'low': record['low'],
        'close': record['close'],
        'volume': record['volume'],
        'split': split_val,
        'dividend': div_val,
        'adjustment_factor': adj_val,
        'available_at': avail,
        'revision_as_of': rev,
        'open_time': open_time_val,
        **flags,
    }


def _build_confirmed_unpriced_bar(ticker, session_day, source_id, unpriced_info, session_meta):
    """Construct a bar with null OHLC for a confirmed unpriced/halted stock (never for RSS fetch errors)."""
    _require(isinstance(unpriced_info, dict), 'INVALID_UNPRICED_RECORD', f'{ticker}@{session_day}')
    extra = set(unpriced_info) - UNPRICED_RECORD_FIELDS
    _require(not extra, 'INVALID_UNPRICED_RECORD_FIELDS', ','.join(sorted(extra)))
    q_status = unpriced_info.get('query_status')
    _require(q_status in ('CONFIRMED_NO_TRADE', 'CONFIRMED_HALTED'),
             'RSS_FETCH_ERROR_CANNOT_BE_TREATED_AS_UNPRICED', f'{ticker}@{session_day}:{q_status}')

    avail = unpriced_info.get('available_at', session_meta['available_at'])
    rev = unpriced_info.get('revision_as_of', session_meta['revision_as_of'])
    _check_aware_timestamp(avail, 'UNPRICED_AVAILABLE_AT')
    _check_aware_timestamp(rev, 'UNPRICED_REVISION_AS_OF')

    vol = unpriced_info.get('volume', 0.0)
    _require(vol is None or (type(vol) in (int, float) and vol == 0),
             'UNPRICED_BAR_NONZERO_VOLUME_INVALID', f'{ticker}@{session_day}')

    flags = {}
    for flag in contract.FLAGS:
        val = unpriced_info.get(flag, 'UNKNOWN')
        _require(val in ('TRUE', 'FALSE', 'UNKNOWN'), 'EXPLICIT_TRADABILITY_FLAGS_REQUIRED', flag)
        flags[flag] = val
    _require(any(flags[k] == 'TRUE' for k in ('halted', 'opening_unavailable', 'special_quote', 'limit_up', 'limit_down')),
             'CONFIRMED_UNPRICED_REQUIRES_EXPLICIT_TRUE_FLAG', f'{ticker}@{session_day}')

    return {
        'ticker': ticker,
        'session_date': session_day,
        'source_id': source_id,
        'open': None,
        'high': None,
        'low': None,
        'close': None,
        'volume': float(vol) if vol is not None else None,
        'split': None,
        'dividend': None,
        'adjustment_factor': None,
        'available_at': avail,
        'revision_as_of': rev,
        'open_time': None,
        **flags,
    }


def _assemble_session_bars_and_verify_universe(session_day, resolved_session, candidate_members,
                                               lifecycle, session_meta):
    """Verify full candidate universe coverage for a session and build contract bars."""
    records = resolved_session['records']
    source_id = resolved_session['source_id']
    unpriced_map = session_meta['confirmed_unpriced']
    fetch_errors = session_meta['fetch_errors']
    documented = session_meta['documented_missing']
    annotations = session_meta['bar_annotations']

    # Any recorded RSS fetch error in the candidate collection aborts normal universe assembly.
    _require(not fetch_errors, 'CANDIDATE_UNIVERSE_INCOMPLETE_RSS_FETCH_ERROR',
             f'{session_day}:{sorted(fetch_errors)}')

    member_tickers = {m['ticker'] for m in candidate_members}
    outside_csv = set(records) - member_tickers
    _require(not outside_csv, 'BAR_OUTSIDE_DECLARED_MEMBERS', f'{session_day}:{sorted(outside_csv)}')
    for label, mapping in (('UNPRICED', unpriced_map), ('DOCUMENTED_MISSING', documented)):
        outside = set(mapping) - member_tickers
        _require(not outside, f'{label}_RECORD_OUTSIDE_MEMBERS', f'{session_day}:{sorted(outside)}')

    bars = []
    classifications = {}

    for m in candidate_members:
        ticker = m['ticker']
        active = _is_member_active_on_session(ticker, session_day, lifecycle)
        in_csv = ticker in records
        in_unpriced = ticker in unpriced_map
        doc = documented.get(ticker)

        if not active:
            _require(not in_csv and not in_unpriced,
                     'BAR_PRESENT_OUTSIDE_LISTING_LIFECYCLE', f'{ticker}@{session_day}')
            listed = lifecycle[ticker]['listed_from']
            pre_listing = listed is not None and session_day < listed
            lifecycle_reason = 'PRE_LISTING' if pre_listing else 'DELISTED'
            if doc is not None:
                _require(doc['reason'] == lifecycle_reason,
                         'MISSING_REASON_CONTRADICTS_LIFECYCLE', f'{ticker}@{session_day}')
            classifications[ticker] = 'PRE_LISTING_INACTIVE' if pre_listing else 'DELISTED_INACTIVE'
            continue

        _require(not (in_csv and in_unpriced),
                 'CONFLICTING_OBSERVED_AND_UNPRICED_RECORD', f'{ticker}@{session_day}')
        _require(doc is None or not (in_csv or in_unpriced),
                 'CONFLICTING_OBSERVED_AND_DOCUMENTED_MISSING', f'{ticker}@{session_day}')

        if in_csv:
            bars.append(_build_bar_from_csv_record(
                records[ticker], source_id, session_meta, annotations.get(ticker)))
            classifications[ticker] = 'OBSERVED_VALID_OHLCV'
        elif in_unpriced:
            bars.append(_build_confirmed_unpriced_bar(
                ticker, session_day, source_id, unpriced_map[ticker], session_meta))
            classifications[ticker] = 'CONFIRMED_UNPRICED_OR_HALTED'
        elif doc is not None:
            # Evidenced confirmed status; omitted from bars -> MISSING_SESSION in engine (per-ticker SKIP).
            _require(doc['reason'] in ('CONFIRMED_NO_TRADE', 'CONFIRMED_HALTED'),
                     'MISSING_REASON_CONTRADICTS_LIFECYCLE', f'{ticker}@{session_day}')
            classifications[ticker] = 'DOCUMENTED_MISSING_' + doc['reason']
        else:
            raise AdapterError('CANDIDATE_UNIVERSE_INCOMPLETE_UNQUERIED_OMISSION',
                               f'{ticker}@{session_day}')

    return bars, classifications


def snapshot_output_path(kind, target_session, data_kind='TEST_FIXTURE', inputs=input_staging.INPUTS):
    """Return create-only path under inputs/snapshots/<lane>/<rankings|outcomes>/<target_session>.json."""
    _require(kind in ('RANKING', 'OUTCOME'), 'INVALID_SNAPSHOT_KIND', str(kind))
    contract.session(target_session)
    lane = _lane_for_kind(data_kind)
    subdir = 'rankings' if kind == 'RANKING' else 'outcomes'
    return input_staging.safe_path(Path(inputs) / 'snapshots' / lane / subdir / f'{target_session}.json')


def _write_snapshot_create_only(path, snapshot, before_publish=None):
    """Write snapshot JSON create-only with fsync and 0444 permissions.

    before_publish runs after the bytes are durable but before the exclusive link publishes them.
    """
    return _write_input_create_only(path, input_staging.json_bytes(snapshot), before_publish)


def _write_input_create_only(path, data, before_publish=None):
    """Publish durable read-only input bytes using an exclusive hard link."""
    path = input_staging.safe_path(path)
    if path.exists():
        raise FileExistsError(path)
    parent = input_staging.directory(path.parent)
    temp = parent / ('.pending-' + uuid.uuid4().hex)
    try:
        input_staging.write_new(temp, data)
        os.chmod(temp, 0o444)
        if before_publish is not None:
            before_publish()
        os.link(temp, path)
    finally:
        temp.unlink(missing_ok=True)
    input_staging.sync_dir(parent)
    return path


RANKING_METADATA_FILES = {
    'calendar': ('calendar.json', 'calendar'),
    'membership': ('membership.json', 'membership'),
    'session_metadata': ('ranking_session_metadata.json', 'session-metadata'),
}
OUTCOME_METADATA_FILE = ('outcome_session_metadata.json', 'outcome-session-metadata')
CALENDAR_DOC_FIELDS = {'schema_version', 'document', 'data_kind', 'target_session', 'sessions', 'calendar_status'}
MEMBERSHIP_DOC_FIELDS = {'schema_version', 'document', 'data_kind', 'target_session', 'members',
                         'membership_as_of', 'membership_status'}
RANKING_META_DOC_FIELDS = {'schema_version', 'document', 'data_kind', 'target_session',
                           'snapshot_source_as_of', 'provider', 'session_metadata'}
OUTCOME_META_DOC_FIELDS = RANKING_META_DOC_FIELDS | {'candidate_members'}


def _write_metadata_create_only(path, data):
    """Create-only immutable metadata write. Identical bytes are accepted (idempotent); never overwritten."""
    path = input_staging.safe_path(path)
    parent = input_staging.directory(path.parent)
    if path.exists() or path.is_symlink():
        if path.is_file() and not path.is_symlink() and path.read_bytes() == data:
            return path
        raise FileExistsError(path)
    return _write_input_create_only(path, data)


def _metadata_locator(lane, target, filename):
    return f'metadata/{lane}/{target}/{filename}'


def _json_doc_bytes(doc, label):
    try:
        return input_staging.json_bytes(doc)
    except (TypeError, ValueError) as exc:
        raise AdapterError('METADATA_NOT_JSON_SERIALIZABLE', label) from exc


def _parse_metadata_doc(data, document, fields, data_kind, target):
    try:
        doc = input_staging.load_json(data)
    except input_staging.InvalidPackage as exc:
        raise AdapterError(f'METADATA_{exc.reason}', document) from exc
    _require(set(doc) == fields and doc['schema_version'] == ADAPTER_METADATA_SCHEMA
             and doc['document'] == document and doc['data_kind'] == data_kind
             and doc['target_session'] == target, 'METADATA_DOCUMENT_INVALID', document)
    return doc


def _read_input_file(inputs_root, locator, reason):
    _require(isinstance(locator, str) and not Path(locator).is_absolute() and '..' not in Path(locator).parts,
             'SOURCE_LOCATOR_INVALID', str(locator))
    try:
        return input_staging.read_file(Path(inputs_root) / locator)
    except input_staging.InvalidPackage as exc:
        raise AdapterError(reason, locator) from exc


def _daily_package_times(pkg):
    """Actual package generation (manifest) and Linux validation (receipt) times; never declared metadata."""
    s_day = pkg['source_session']
    created = aware(pkg['manifest']['created_at_jst'])
    validated = aware(pkg['receipt']['validated_at_jst'])
    _require(created <= validated, 'DAILY_PACKAGE_VALIDATED_BEFORE_CREATED', s_day)
    _require(created >= contract.stamp(s_day, '15:30:00'), 'DAILY_PACKAGE_CREATED_BEFORE_SESSION_CLOSE', s_day)
    return created, validated


def _daily_validation_source(pkg, provider, session_meta):
    """Pin the Linux validation receipt, including its actual verification time."""
    return {
        'source_id': f'daily-validation:{pkg["source_session"]}',
        'provider_id': provider['provider_id'],
        'locator': pkg['receipt_locator'],
        'sha256': pkg['receipt_sha256'],
        'source_as_of': session_meta['source_as_of'],
        'retrieved_at': pkg['receipt']['validated_at_jst'],
    }


def _check_bootstrap_timing(bootstrap_data, target, limit):
    """Bootstrap actual creation/retrieval times must precede the Ranking limit and follow each session close."""
    manifest = bootstrap_data['manifest']
    leaked = sorted(d for d in bootstrap_data['sessions'] if d >= target)
    _require(not leaked, 'CURRENT_OR_FUTURE_OHLCV_LEAKAGE', ','.join(leaked))
    created = aware(manifest['created_at_jst'])
    _require(created <= limit, 'BOOTSTRAP_CREATED_AFTER_RANKING_LIMIT', manifest['created_at_jst'])
    for s_day, entry in sorted(bootstrap_data['sessions'].items()):
        retrieved = aware(entry['retrieved_at_jst'])
        _require(retrieved >= contract.stamp(s_day, '15:30:00'), 'BOOTSTRAP_RETRIEVED_BEFORE_SESSION_CLOSE', s_day)
        _require(retrieved <= created, 'BOOTSTRAP_RETRIEVED_AFTER_BUNDLE_CREATION', s_day)


def _ranking_metadata_bytes(target, data_kind, sessions, candidate_members, membership_as_of,
                            membership_status, provider, source_as_of, session_metadata):
    common = {'schema_version': ADAPTER_METADATA_SCHEMA, 'data_kind': data_kind, 'target_session': target}
    return {
        'calendar': _json_doc_bytes(dict(common, document='EXCHANGE_CALENDAR', sessions=list(sessions),
                                         calendar_status='SOURCE_DECLARED_COMPLETE_EXCHANGE_CALENDAR'), 'calendar'),
        'membership': _json_doc_bytes(dict(common, document='MEMBERSHIP',
                                           members=copy.deepcopy(candidate_members),
                                           membership_as_of=membership_as_of,
                                           membership_status=membership_status), 'membership'),
        'session_metadata': _json_doc_bytes(dict(common, document='RANKING_SESSION_METADATA',
                                                 snapshot_source_as_of=source_as_of,
                                                 provider=copy.deepcopy(provider),
                                                 session_metadata=copy.deepcopy(session_metadata)),
                                            'session_metadata'),
    }


def _compose_ranking_snapshot(target, doc_bytes, bootstrap_data, daily_packages, observed_at,
                              data_kind, inputs_root, allow_identical_overlap=True):
    """Deterministically compose a RANKING snapshot from validated Raw CSVs and saved metadata bytes.

    Used both at creation (before writing) and in the audit (re-read from disk) so that any
    divergence between Raw/metadata and the stored Snapshot is detected.
    """
    lane = _lane_for_kind(data_kind)
    limit = min(observed_at, contract.stamp(target, '08:15:00'))
    cal = _parse_metadata_doc(doc_bytes['calendar'], 'EXCHANGE_CALENDAR', CALENDAR_DOC_FIELDS, data_kind, target)
    mem = _parse_metadata_doc(doc_bytes['membership'], 'MEMBERSHIP', MEMBERSHIP_DOC_FIELDS, data_kind, target)
    smd = _parse_metadata_doc(doc_bytes['session_metadata'], 'RANKING_SESSION_METADATA',
                              RANKING_META_DOC_FIELDS, data_kind, target)

    sessions = cal['sessions']
    _require(isinstance(sessions, list) and len(sessions) >= 71,
             'MINIMUM_70_HISTORICAL_EXCHANGE_SESSIONS_REQUIRED')
    for s_day in sessions:
        contract.session(s_day)
    _require(sessions == sorted(set(sessions)) and sessions[-1] == target
             and cal['calendar_status'] == 'SOURCE_DECLARED_COMPLETE_EXCHANGE_CALENDAR',
             'COMPLETE_ORDERED_EXCHANGE_CALENDAR_THROUGH_TARGET_REQUIRED')
    history_sessions = sessions[:-1]

    clean_members, lifecycle = _validate_candidate_members(mem['members'])
    _check_aware_timestamp(mem['membership_as_of'], 'MEMBERSHIP_AS_OF')
    _require(contract.nonblank(mem['membership_status']), 'MEMBERSHIP_STATUS_REQUIRED')

    provider_obj = smd['provider']
    validate_provider_for_phase1(provider_obj, data_kind)
    source_as_of = smd['snapshot_source_as_of']
    _check_aware_timestamp(source_as_of, 'SOURCE_AS_OF')
    session_metadata = smd['session_metadata']
    _require(isinstance(session_metadata, dict) and set(session_metadata) == set(history_sessions),
             'SESSION_METADATA_SESSION_SET_MISMATCH', target)

    if bootstrap_data is not None:
        _check_bootstrap_timing(bootstrap_data, target, limit)

    resolved, _, _ = reconcile_history_sessions(
        history_sessions, bootstrap_data, daily_packages,
        expected_source=provider_obj['provider_id'],
        data_kind=data_kind, allow_identical_overlap=allow_identical_overlap,
    )

    sources = []
    bars = []
    seen_source_ids = set()

    if bootstrap_data is not None:
        b_manifest_src_id = f'bootstrap-manifest:{bootstrap_data["manifest"]["bundle_id"]}'
        b_created = bootstrap_data['manifest']['created_at_jst']
        sources.append({
            'source_id': b_manifest_src_id,
            'provider_id': provider_obj['provider_id'],
            'locator': bootstrap_data['manifest_locator'],
            'sha256': bootstrap_data['manifest_sha256'],
            'source_as_of': b_created,
            'retrieved_at': b_created,
        })
        seen_source_ids.add(b_manifest_src_id)

    for s_day in history_sessions:
        res = resolved[s_day]
        s_meta = _validate_session_observation_meta(
            s_day, session_metadata[s_day], res['retrieved_at_jst'], inputs_root, lane)
        if res['daily_package'] is not None:
            created, validated = _daily_package_times(res['daily_package'])
            _require(created <= limit, 'DAILY_PACKAGE_CREATED_AFTER_RANKING_LIMIT',
                     f'{s_day}:{res["daily_package"]["manifest"]["created_at_jst"]}')
            _require(validated <= limit, 'DAILY_PACKAGE_VALIDATED_AFTER_RANKING_LIMIT',
                     f'{s_day}:{res["daily_package"]["receipt"]["validated_at_jst"]}')
            _require(s_meta['retrieved_dt'] <= created,
                     'SESSION_METADATA_RETRIEVED_AT_AFTER_PACKAGE_CREATION', s_day)
        else:
            _require(s_meta['retrieved_dt'] == aware(res['bootstrap_entry']['retrieved_at_jst']),
                     'SESSION_METADATA_RETRIEVED_AT_CONFLICTS_WITH_BOOTSTRAP', s_day)

        s_bars, _ = _assemble_session_bars_and_verify_universe(
            s_day, res, clean_members, lifecycle, s_meta)
        bars.extend(s_bars)

        if res['source_id'] not in seen_source_ids:
            sources.append({
                'source_id': res['source_id'],
                'provider_id': provider_obj['provider_id'],
                'locator': res['locator'],
                'sha256': res['csv_sha256'],
                'source_as_of': s_meta['source_as_of'],
                'retrieved_at': s_meta['retrieved_at'],
            })
            seen_source_ids.add(res['source_id'])

        if res['daily_package'] is not None:
            d_pkg = res['daily_package']
            d_man_id = f'daily-manifest:{s_day}'
            if d_man_id not in seen_source_ids:
                sources.append({
                    'source_id': d_man_id,
                    'provider_id': provider_obj['provider_id'],
                    'locator': d_pkg['manifest_locator'],
                    'sha256': d_pkg['manifest_sha256'],
                    'source_as_of': s_meta['source_as_of'],
                    'retrieved_at': s_meta['retrieved_at'],
                })
                seen_source_ids.add(d_man_id)
            sources.append(_daily_validation_source(d_pkg, provider_obj, s_meta))

    # Metadata sources: SHA-256 of the exact bytes stored at the locator.
    for name, (filename, prefix) in RANKING_METADATA_FILES.items():
        sources.append({
            'source_id': f'{prefix}:{target}',
            'provider_id': provider_obj['provider_id'],
            'locator': _metadata_locator(lane, target, filename),
            'sha256': input_staging.digest(doc_bytes[name]),
            'source_as_of': source_as_of,
            'retrieved_at': source_as_of,
        })

    return {
        'schema_version': contract.SCHEMA,
        'kind': 'RANKING',
        'target_session': target,
        'sessions': list(sessions),
        'data_through_session': sessions[-2],
        'source_as_of': source_as_of,
        'provider': copy.deepcopy(provider_obj),
        'sources': sources,
        'calendar_source_id': f'calendar:{target}',
        'calendar_status': 'SOURCE_DECLARED_COMPLETE_EXCHANGE_CALENDAR',
        'membership_source_id': f'membership:{target}',
        'membership_as_of': mem['membership_as_of'],
        'membership_status': mem['membership_status'],
        'members': clean_members,
        'bars': bars,
    }


def _rebuild_ranking_from_disk(snapshot, data_kind, inputs_root, observed_at):
    """Re-read stored metadata and Raw inputs referenced by snapshot and recompose the validated snapshot."""
    target = snapshot['target_session']
    lane = _lane_for_kind(data_kind)
    by_id = {s['source_id']: s for s in snapshot['sources']}
    doc_bytes = {}
    for name, (filename, prefix) in RANKING_METADATA_FILES.items():
        src = by_id.get(f'{prefix}:{target}')
        _require(src is not None, 'METADATA_SOURCE_NOT_REFERENCED', f'{prefix}:{target}')
        expected_loc = _metadata_locator(lane, target, filename)
        _require(src['locator'] == expected_loc, 'METADATA_SOURCE_LOCATOR_MISMATCH', src['locator'])
        data = _read_input_file(inputs_root, expected_loc, 'METADATA_SOURCE_FILE_MISSING')
        _require(input_staging.digest(data) == src['sha256'], 'METADATA_SOURCE_HASH_MISMATCH', expected_loc)
        doc_bytes[name] = data

    boot_ids = [sid for sid in by_id if sid.startswith('bootstrap-manifest:')]
    _require(len(boot_ids) <= 1, 'MULTIPLE_BOOTSTRAP_MANIFESTS_REFERENCED')
    bootstrap_data = None
    if boot_ids:
        loc = by_id[boot_ids[0]]['locator']
        _require(loc.startswith(f'bootstrap/{lane}/') and loc.endswith('/bundle_manifest.json'),
                 'BOOTSTRAP_LOCATOR_INVALID', loc)
        bootstrap_data = validate_bootstrap_bundle(Path(inputs_root) / Path(loc).parent,
                                                   expected_data_kind=data_kind)

    # Only daily packages that this snapshot actually referenced; later arrivals are not part of it.
    referenced_days = {sid.split(':', 1)[1] for sid in by_id if sid.startswith('daily:')}
    package_targets = {Path(by_id[f'daily:{d}']['locator']).parent.name for d in referenced_days}
    daily_all = load_staged_daily_packages(inputs=inputs_root, data_kind=data_kind,
                                           package_targets=package_targets)
    _require(referenced_days <= set(daily_all), 'REFERENCED_DAILY_PACKAGE_MISSING', ','.join(sorted(referenced_days)))
    daily_used = {d: daily_all[d] for d in referenced_days}

    raw = _compose_ranking_snapshot(target, doc_bytes, bootstrap_data, daily_used, observed_at,
                                    data_kind, inputs_root, allow_identical_overlap=True)
    validated, _, _ = contract.validate_snapshot(raw, 'RANKING', observed_at)
    return validated


def _recheck_ranking_deadline(target, started):
    checked = engine.utc_now()
    _require(started <= checked <= contract.stamp(target, '08:15:00'),
             'RANKING_SNAPSHOT_WRITE_CROSSED_CUTOFF_OR_CLOCK_ROLLBACK', f'{target}:{checked.isoformat()}')


def build_ranking_snapshot(target_session, sessions, candidate_members, session_metadata,
                           source_as_of, membership_as_of,
                           membership_status='SYNTHETIC_POINT_IN_TIME_DECLARED',
                           provider=None, data_kind='TEST_FIXTURE',
                           bootstrap_bundle_dir=None, inputs=input_staging.INPUTS,
                           allow_identical_overlap=True, write_output=True):
    """Build and validate a RANKING snapshot from Bootstrap + Daily staged CSVs.

    Never pre-filters or truncates candidate_members to 500; engine._ranking_rows()
    performs all universe eligibility and top-500 liquidity selection.
    Calendar/Membership/session metadata are stored create-only and re-read with Raw files.
    write_output=False disables only snapshot publication; source locators remain real files.
    """
    target = contract.session(target_session)
    now = engine.utc_now()
    cutoff = contract.stamp(target, '08:15:00')

    # Refuse if committed Ranking artifact already exists for target_session.
    committed_ranking_path = storage.artifact_path('rankings', target)
    if committed_ranking_path.exists():
        raise FileExistsError(committed_ranking_path)

    out_path = snapshot_output_path('RANKING', target, data_kind=data_kind, inputs=inputs)
    if write_output and out_path.exists():
        raise FileExistsError(out_path)

    if now.astimezone(JST).date().isoformat() != target:
        raise AdapterError('PROSPECTIVE_SAME_TARGET_DAY_ONLY_NO_BACKFILL', target)
    if now > cutoff:
        raise AdapterError('RANKING_AFTER_FEATURE_CUTOFF_REJECTED', target)

    inputs_root = input_staging.safe_path(inputs)
    provider_obj = copy.deepcopy(provider or SYNTHETIC_PROVIDER)
    validate_provider_for_phase1(provider_obj, data_kind)

    _require(isinstance(sessions, list) and len(sessions) >= 71,
             'MINIMUM_70_HISTORICAL_EXCHANGE_SESSIONS_REQUIRED')
    for s_day in sessions:
        contract.session(s_day)
    _require(sessions == sorted(set(sessions)) and sessions[-1] == target,
             'COMPLETE_ORDERED_EXCHANGE_CALENDAR_THROUGH_TARGET_REQUIRED')
    history_sessions = sessions[:-1]

    _validate_candidate_members(candidate_members)

    bootstrap_data = (validate_bootstrap_bundle(bootstrap_bundle_dir, expected_data_kind=data_kind)
                      if bootstrap_bundle_dir is not None else None)
    daily_packages = load_staged_daily_packages(inputs=inputs, data_kind=data_kind)

    # Reject any current (t) or future (> t) CSV package present in inputs before building Ranking.
    all_staged_days = (set(bootstrap_data['sessions']) if bootstrap_data else set()) | set(daily_packages)
    leaked_days = sorted(d for d in all_staged_days if d >= target)
    _require(not leaked_days, 'CURRENT_OR_FUTURE_OHLCV_LEAKAGE', ','.join(leaked_days))

    _require(isinstance(session_metadata, dict), 'SESSION_METADATA_MAP_REQUIRED')
    leaked_meta_days = sorted(d for d in session_metadata if d >= target)
    _require(not leaked_meta_days, 'CURRENT_OR_FUTURE_OHLCV_LEAKAGE', ','.join(leaked_meta_days))
    reconcile_history_sessions(history_sessions, bootstrap_data, daily_packages,
                               provider_obj['provider_id'], data_kind, allow_identical_overlap)
    for s_day in history_sessions:
        _require(isinstance(session_metadata.get(s_day), dict), 'SESSION_METADATA_REQUIRED', s_day)
    used_meta = {s_day: session_metadata[s_day] for s_day in history_sessions}

    doc_bytes = _ranking_metadata_bytes(target, data_kind, sessions, candidate_members, membership_as_of,
                                        membership_status, provider_obj, source_as_of, used_meta)
    raw_snapshot = _compose_ranking_snapshot(target, doc_bytes, bootstrap_data, daily_packages, now,
                                             data_kind, inputs_root, allow_identical_overlap)
    validated, _, _ = contract.validate_snapshot(raw_snapshot, 'RANKING', now)

    lane = _lane_for_kind(data_kind)
    _recheck_ranking_deadline(target, now)
    for name, (filename, _) in RANKING_METADATA_FILES.items():
        _write_metadata_create_only(inputs_root / _metadata_locator(lane, target, filename), doc_bytes[name])
    # Re-read durable inputs for both preview and published snapshots.
    rebuilt = _rebuild_ranking_from_disk(validated, data_kind, inputs_root, now)
    _require(rebuilt == validated, 'RAW_TO_SNAPSHOT_REPRODUCTION_MISMATCH', target)
    if write_output:
        _write_snapshot_create_only(out_path, validated,
                                    before_publish=lambda: _recheck_ranking_deadline(target, now))
    return copy.deepcopy(validated)


def _compose_outcome_snapshot(target, doc_bytes, ranking, d_pkg, observed_at, data_kind, inputs_root):
    """Deterministically compose an OUTCOME snapshot from the staged daily CSV and saved metadata bytes."""
    lane = _lane_for_kind(data_kind)
    close_cutoff = contract.stamp(target, '15:30:00')
    doc = _parse_metadata_doc(doc_bytes, 'OUTCOME_SESSION_METADATA', OUTCOME_META_DOC_FIELDS, data_kind, target)
    provider_obj = doc['provider']
    validate_provider_for_phase1(provider_obj, data_kind)
    ranking_provider = ranking['input_snapshot']['provider']
    _require(provider_obj == ranking_provider, 'OUTCOME_PROVIDER_CONTRACT_CHANGED', target)
    source_as_of = doc['snapshot_source_as_of']
    _require(_check_aware_timestamp(source_as_of, 'SOURCE_AS_OF') >= close_cutoff,
             'OUTCOME_NOT_AVAILABLE_AFTER_SESSION_CLOSE', target)

    _require(d_pkg['source_session'] == target, 'MISSING_DAILY_STAGE_FOR_OUTCOME_SESSION', target)
    _require(d_pkg['manifest']['source'] == provider_obj['provider_id'], 'DAILY_SOURCE_MISMATCH', target)
    created, validated_at = _daily_package_times(d_pkg)
    _require(validated_at <= observed_at, 'DAILY_PACKAGE_VALIDATED_AFTER_OBSERVATION', target)

    s_meta = _validate_session_observation_meta(target, doc['session_metadata'],
                                                d_pkg['manifest']['created_at_jst'], inputs_root, lane)
    _require(s_meta['retrieved_dt'] <= created, 'SESSION_METADATA_RETRIEVED_AT_AFTER_PACKAGE_CREATION', target)

    ranking_members = ranking['input_snapshot']['members']
    _, lifecycle = _validate_candidate_members(doc['candidate_members'])
    ranking_member_map = {m['ticker']: m for m in ranking_members}

    # Restrict candidate check to tickers declared in Ranking input.
    res = {
        'source_id': f'daily:{target}',
        'csv_sha256': d_pkg['csv_sha256'],
        'locator': d_pkg['csv_locator'],
        'retrieved_at_jst': d_pkg['manifest']['created_at_jst'],
        'records': {k: v for k, v in d_pkg['records'].items() if k in ranking_member_map},
    }
    bars, _ = _assemble_session_bars_and_verify_universe(
        target, res, ranking_members,
        {t: lifecycle.get(t, {'listed_from': None, 'delisted_from': None}) for t in ranking_member_map},
        s_meta,
    )

    filename, prefix = OUTCOME_METADATA_FILE
    sources = [
        _daily_validation_source(d_pkg, provider_obj, s_meta),
        {
            'source_id': f'daily:{target}',
            'provider_id': provider_obj['provider_id'],
            'locator': d_pkg['csv_locator'],
            'sha256': d_pkg['csv_sha256'],
            'source_as_of': s_meta['source_as_of'],
            'retrieved_at': s_meta['retrieved_at'],
        },
        {
            'source_id': f'daily-manifest:{target}',
            'provider_id': provider_obj['provider_id'],
            'locator': d_pkg['manifest_locator'],
            'sha256': d_pkg['manifest_sha256'],
            'source_as_of': s_meta['source_as_of'],
            'retrieved_at': s_meta['retrieved_at'],
        },
        {
            'source_id': f'{prefix}:{target}',
            'provider_id': provider_obj['provider_id'],
            'locator': _metadata_locator(lane, target, filename),
            'sha256': input_staging.digest(doc_bytes),
            'source_as_of': source_as_of,
            'retrieved_at': source_as_of,
        },
    ]

    return {
        'schema_version': contract.SCHEMA,
        'kind': 'OUTCOME',
        'target_session': target,
        'data_through_session': target,
        'source_as_of': source_as_of,
        'provider': copy.deepcopy(provider_obj),
        'sources': sources,
        'bars': bars,
    }


def _rebuild_outcome_from_disk(snapshot, ranking, data_kind, inputs_root, observed_at):
    target = snapshot['target_session']
    lane = _lane_for_kind(data_kind)
    filename, prefix = OUTCOME_METADATA_FILE
    by_id = {s['source_id']: s for s in snapshot['sources']}
    src = by_id.get(f'{prefix}:{target}')
    _require(src is not None, 'METADATA_SOURCE_NOT_REFERENCED', f'{prefix}:{target}')
    expected_loc = _metadata_locator(lane, target, filename)
    _require(src['locator'] == expected_loc, 'METADATA_SOURCE_LOCATOR_MISMATCH', src['locator'])
    data = _read_input_file(inputs_root, expected_loc, 'METADATA_SOURCE_FILE_MISSING')
    _require(input_staging.digest(data) == src['sha256'], 'METADATA_SOURCE_HASH_MISMATCH', expected_loc)
    raw_src = by_id.get(f'daily:{target}')
    _require(raw_src is not None, 'REFERENCED_DAILY_PACKAGE_MISSING', target)
    packages = load_staged_daily_packages(inputs=inputs_root, data_kind=data_kind,
                                          package_targets={Path(raw_src['locator']).parent.name})
    _require(target in packages, 'MISSING_DAILY_STAGE_FOR_OUTCOME_SESSION', target)
    raw = _compose_outcome_snapshot(target, data, ranking, packages[target], observed_at, data_kind, inputs_root)
    validated, _, _ = contract.validate_snapshot(raw, 'OUTCOME', observed_at)
    return validated


def build_outcome_snapshot(target_session, session_meta, source_as_of,
                           provider=None, data_kind='TEST_FIXTURE',
                           candidate_members=None, inputs=input_staging.INPUTS,
                           write_output=True):
    """Build and validate an OUTCOME snapshot for target_session from its staged daily CSV package.

    Requires a committed Ranking artifact and its saved Ranking snapshot for target_session,
    verifies saved Ranking snapshot integrity (rejecting snapshot swapping), enforces exact
    provider match, and restricts bars to tickers present in the committed Ranking input.
    write_output=False disables only snapshot publication; metadata is still stored create-only.
    """
    target = contract.session(target_session)
    now = engine.utc_now()
    close_cutoff = contract.stamp(target, '15:30:00')

    committed_outcome_path = storage.artifact_path('outcomes', target)
    if committed_outcome_path.exists():
        raise FileExistsError(committed_outcome_path)

    out_path = snapshot_output_path('OUTCOME', target, data_kind=data_kind, inputs=inputs)
    if write_output and out_path.exists():
        raise FileExistsError(out_path)

    # Outcome cannot proceed without a committed Ranking artifact for target_session.
    ranking = engine.load_ranking(target)
    inputs_root = input_staging.safe_path(inputs)

    # The saved Ranking snapshot is mandatory and must be exactly the committed Ranking input.
    saved_ranking_snap_path = snapshot_output_path('RANKING', target, data_kind=data_kind, inputs=inputs)
    _require(saved_ranking_snap_path.is_file(), 'RANKING_SNAPSHOT_MISSING', target)
    saved_snap = storage.read_json(saved_ranking_snap_path)
    _, _, saved_hash = contract.validate_snapshot(saved_snap, 'RANKING', aware(ranking['created_at']))
    _require(saved_hash == ranking['input_hash'] and saved_snap == ranking['input_snapshot'],
             'SNAPSHOT_SWAPPED_OR_HASH_MISMATCH', target)

    if now < close_cutoff:
        raise AdapterError('OUTCOME_BEFORE_SESSION_CLOSE', target)

    ranking_provider = ranking['input_snapshot']['provider']
    provider_obj = copy.deepcopy(provider or ranking_provider)
    validate_provider_for_phase1(provider_obj, data_kind)
    _require(provider_obj == ranking_provider, 'OUTCOME_PROVIDER_CONTRACT_CHANGED', target)

    daily_packages = load_staged_daily_packages(inputs=inputs, data_kind=data_kind)
    _require(target in daily_packages, 'MISSING_DAILY_STAGE_FOR_OUTCOME_SESSION', target)
    d_pkg = daily_packages[target]
    _require(d_pkg['manifest']['source'] == provider_obj['provider_id'],
             'DAILY_SOURCE_MISMATCH', target)
    _require(isinstance(session_meta, dict), 'SESSION_METADATA_REQUIRED', target)
    _check_aware_timestamp(source_as_of, 'SOURCE_AS_OF')
    _require(aware(source_as_of) >= close_cutoff, 'OUTCOME_NOT_AVAILABLE_AFTER_SESSION_CLOSE', target)

    members_to_use = candidate_members if candidate_members is not None else ranking['input_snapshot']['members']
    _validate_candidate_members(members_to_use)

    lane = _lane_for_kind(data_kind)
    doc_bytes = _json_doc_bytes({
        'schema_version': ADAPTER_METADATA_SCHEMA, 'document': 'OUTCOME_SESSION_METADATA',
        'data_kind': data_kind, 'target_session': target,
        'snapshot_source_as_of': source_as_of, 'provider': provider_obj,
        'session_metadata': copy.deepcopy(session_meta),
        'candidate_members': copy.deepcopy(members_to_use),
    }, 'outcome_session_metadata')
    raw_outcome = _compose_outcome_snapshot(target, doc_bytes, ranking, d_pkg, now, data_kind, inputs_root)
    validated, _, _ = contract.validate_snapshot(raw_outcome, 'OUTCOME', now)

    _write_metadata_create_only(inputs_root / _metadata_locator(lane, target, OUTCOME_METADATA_FILE[0]),
                                doc_bytes)
    rebuilt = _rebuild_outcome_from_disk(validated, ranking, data_kind, inputs_root, now)
    _require(rebuilt == validated, 'RAW_TO_SNAPSHOT_REPRODUCTION_MISMATCH', target)
    if write_output:
        _write_snapshot_create_only(out_path, validated)
    return copy.deepcopy(validated)


def _audit_sources(snapshot, lane, inputs_root, raw_reason):
    """Every source (Raw, manifests, and metadata) must exist in its lane and match its stored SHA-256."""
    allowed_prefixes = (f'{lane}/', f'bootstrap/{lane}/', f'metadata/{lane}/')
    verified = []
    for src in snapshot['sources']:
        loc = src['locator']
        _require(isinstance(loc, str) and loc.startswith(allowed_prefixes),
                 'AUDIT_LANE_SEPARATION_VIOLATION', str(loc))
        raw_bytes = _read_input_file(inputs_root, loc, 'AUDIT_SOURCE_FILE_MISSING')
        reason = 'AUDIT_METADATA_SOURCE_HASH_MISMATCH' if loc.startswith('metadata/') else raw_reason
        _require(input_staging.digest(raw_bytes) == src['sha256'], reason, loc)
        verified.append(src['source_id'])
    return verified


def audit_session_lineage(target_session, data_kind='TEST_FIXTURE', inputs=input_staging.INPUTS):
    """Independent read-only audit of Raw CSVs, manifests, metadata, evidence and saved snapshots.

    Saved snapshots are mandatory; the snapshot is recomposed from the Raw files and stored metadata
    and must equal the committed artifact input exactly. Never regenerates or overwrites artifacts.
    """
    target = contract.session(target_session)
    lane = _lane_for_kind(data_kind)
    ranking = engine.load_ranking(target)
    inputs_root = input_staging.safe_path(inputs)
    ranking_created = aware(ranking['created_at'])

    ranking_snap_path = snapshot_output_path('RANKING', target, data_kind=data_kind, inputs=inputs_root)
    _require(ranking_snap_path.is_file(), 'AUDIT_RANKING_SNAPSHOT_MISSING', target)
    snap_on_disk = storage.read_json(ranking_snap_path)
    _, _, h = contract.validate_snapshot(snap_on_disk, 'RANKING', ranking_created)
    _require(h == ranking['input_hash'] and snap_on_disk == ranking['input_snapshot'],
             'AUDIT_RANKING_SNAPSHOT_MISMATCH', target)

    verified_sources = _audit_sources(ranking['input_snapshot'], lane, inputs_root,
                                      'AUDIT_RAW_SOURCE_HASH_MISMATCH')
    rebuilt = _rebuild_ranking_from_disk(ranking['input_snapshot'], data_kind, inputs_root, ranking_created)
    _require(rebuilt == ranking['input_snapshot'], 'AUDIT_RAW_TO_SNAPSHOT_MISMATCH', target)

    outcome_verified = False
    outcome_path = storage.artifact_path('outcomes', target)
    if outcome_path.exists():
        outcome = engine.load_outcome(target, ranking)
        outcome_created = aware(outcome['created_at'])
        outcome_snap_path = snapshot_output_path('OUTCOME', target, data_kind=data_kind, inputs=inputs_root)
        _require(outcome_snap_path.is_file(), 'AUDIT_OUTCOME_SNAPSHOT_MISSING', target)
        o_snap_on_disk = storage.read_json(outcome_snap_path)
        _, _, oh = contract.validate_snapshot(o_snap_on_disk, 'OUTCOME', outcome_created)
        _require(oh == outcome['input_hash'] and o_snap_on_disk == outcome['input_snapshot'],
                 'AUDIT_OUTCOME_SNAPSHOT_MISMATCH', target)
        verified_sources += _audit_sources(outcome['input_snapshot'], lane, inputs_root,
                                           'AUDIT_OUTCOME_SOURCE_HASH_MISMATCH')
        o_rebuilt = _rebuild_outcome_from_disk(outcome['input_snapshot'], ranking, data_kind,
                                               inputs_root, outcome_created)
        _require(o_rebuilt == outcome['input_snapshot'], 'AUDIT_OUTCOME_RAW_TO_SNAPSHOT_MISMATCH', target)
        outcome_verified = True

    return {
        'status': 'AUDIT_OK',
        'target_session': target,
        'ranking_input_hash': ranking['input_hash'],
        'verified_source_count': len(verified_sources),
        'raw_to_snapshot_reproduced': True,
        'outcome_verified': outcome_verified,
    }


class StagedSnapshotAdapter:
    """Provider-neutral ForwardProvider implementation backed by Bootstrap + Daily staged CSVs."""

    def __init__(self, sessions_by_target, candidate_members, session_metadata,
                 source_as_of_by_target, membership_as_of_by_target,
                 outcome_source_as_of_by_target=None,
                 membership_status='SYNTHETIC_POINT_IN_TIME_DECLARED',
                 provider=None, data_kind='TEST_FIXTURE',
                 bootstrap_bundle_dir=None, inputs=input_staging.INPUTS,
                 allow_identical_overlap=True, write_output=True):
        self.sessions_by_target = sessions_by_target
        self.candidate_members = candidate_members
        self.session_metadata = session_metadata
        self.source_as_of_by_target = source_as_of_by_target
        self.membership_as_of_by_target = membership_as_of_by_target
        self.outcome_source_as_of_by_target = outcome_source_as_of_by_target or {}
        self.membership_status = membership_status
        self.provider = provider
        self.data_kind = data_kind
        self.bootstrap_bundle_dir = bootstrap_bundle_dir
        self.inputs = inputs
        self.allow_identical_overlap = allow_identical_overlap
        self.write_output = write_output

    def ranking_snapshot(self, target_session: str, feature_cutoff: str = '08:15:00') -> dict:
        _require(feature_cutoff == '08:15:00', 'UNSUPPORTED_FEATURE_CUTOFF', feature_cutoff)
        return build_ranking_snapshot(
            target_session=target_session,
            sessions=self.sessions_by_target[target_session],
            candidate_members=self.candidate_members,
            session_metadata=self.session_metadata,
            source_as_of=self.source_as_of_by_target[target_session],
            membership_as_of=self.membership_as_of_by_target[target_session],
            membership_status=self.membership_status,
            provider=self.provider,
            data_kind=self.data_kind,
            bootstrap_bundle_dir=self.bootstrap_bundle_dir,
            inputs=self.inputs,
            allow_identical_overlap=self.allow_identical_overlap,
            write_output=self.write_output,
        )

    def outcome_snapshot(self, target_session: str) -> dict:
        return build_outcome_snapshot(
            target_session=target_session,
            session_meta=self.session_metadata[target_session],
            source_as_of=self.outcome_source_as_of_by_target[target_session],
            provider=self.provider,
            data_kind=self.data_kind,
            candidate_members=self.candidate_members,
            inputs=self.inputs,
            write_output=self.write_output,
        )
