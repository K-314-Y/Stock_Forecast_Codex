"""Manual private history acquisition. Import and dry-run never load credentials."""
from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

from .data import TICKER, iso_date
from .jquants_v2_preview import _number

BASE = Path(__file__).resolve().parent / 'local_results'
ENDPOINT = 'https://api.jquants.com/v2/equities/bars/daily'
FIELDS = ('Code', 'Date', 'O', 'H', 'L', 'C', 'Vo', 'AdjFactor', 'ExRT')
MAX_PAGES = 100
JST = timezone(timedelta(hours=9))
PENDING_NAME = re.compile(r'pending_[a-z0-9_]{8}')
SNAPSHOT_POLICY = dict(
    status='COMPLETE', rights_verified=False, pit_verified=False,
    forward_eligible=False, live_forward_eligible=False,
    source_api=ENDPOINT, source_spec='https://jpx-jquants.com/ja/spec/eq-bars-daily',
    usage='USER_PERSONAL_PRIVATE_ONLY; NO_ACADEMIC_THIRD_PARTY_COMMERCIAL',
    code_usage='OWN_RESEARCH_MATERIAL_ONLY',
    deletion_obligation='DELETE_RESEARCH_DATA_ON_CONTRACT_TERMINATION',
    qualification='PENDING_SEPARATE_REVIEW', available_at=None,
)


class CollectionError(ValueError):
    """Diagnostics contain fixed codes, never server bodies or credentials."""


def validate(codes, start, end, sessions, rpm=4):
    if (not codes or len(codes) > 15 or len(set(codes)) != len(codes)
            or any(not TICKER.fullmatch(c) for c in codes)):
        raise CollectionError('INVALID_CODES')
    iso_date(start)
    iso_date(end)
    if (start > end or (date.fromisoformat(end) - date.fromisoformat(start)).days > 730
            or date.fromisoformat(end) > datetime.now(JST).date() - timedelta(days=84)):
        raise CollectionError('INVALID_OR_NOT_DELAYED_PERIOD')
    if type(rpm) is not int or not 1 <= rpm <= 4:
        raise CollectionError('RPM_MUST_BE_1_TO_4')
    if (not sessions or len(sessions) > 731 or sessions != sorted(set(sessions))
            or any(not start <= iso_date(s) <= end for s in sessions)):
        raise CollectionError('EXPLICIT_SESSIONS_REQUIRED')


def source_receipt(source):
    digest = source.get('response_body_sha256')
    retrieved = source.get('retrieved_at')
    if not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{64}', digest):
        raise CollectionError('SOURCE_HASH_REQUIRED')
    try:
        if datetime.fromisoformat(retrieved).utcoffset() is None:
            raise ValueError
    except (TypeError, ValueError):
        raise CollectionError('ACQUISITION_TIME_REQUIRED') from None
    return {'response_body_sha256': digest, 'retrieved_at': retrieved}


def fetch_code(client, code, start, end, sessions):
    """Fetch full bounded page chain; exact explicit session coverage required."""
    rows, sources, seen_keys = [], [], set()
    key = None
    for _ in range(MAX_PAGES):
        params = {'code': code, 'from': start, 'to': end}
        if key is not None:
            params['pagination_key'] = key
        payload, source = client._page(params)
        if not isinstance(payload, dict) or not isinstance(payload.get('data'), list):
            raise CollectionError('INVALID_PAGE')
        if not payload['data'] or len(rows) + len(payload['data']) > len(sessions):
            raise CollectionError('EMPTY_OR_EXCESS_ROWS')
        for row in payload['data']:
            if not isinstance(row, dict) or any(f not in row for f in FIELDS):
                raise CollectionError('MISSING_RAW_FIELDS')
            session = iso_date(row['Date'])
            if (row['Code'] != code or not start <= session <= end
                    or session not in sessions or (rows and session <= rows[-1]['Date'])):
                raise CollectionError('CODE_DATE_ORDER_OR_COVERAGE_ERROR')
            values = [_number(row[f]) for f in ('O', 'H', 'L', 'C', 'Vo')]
            if any(v is None for v in values) or any(v <= 0 for v in values[:4]):
                raise CollectionError('RAW_MISSING_OR_INVALID')
            o, h, low, c, _volume = values
            if not low <= min(o, c) <= max(o, c) <= h:
                raise CollectionError('OHLC_INCONSISTENT')
            # Adjustment/event interpretation is deliberately only diagnostic.
            if row['AdjFactor'] is not None and _number(row['AdjFactor']) is None:
                raise CollectionError('INVALID_FACTOR_REPRESENTATION')
            if row['ExRT'] is not None and (type(row['ExRT']) not in (str, int, float, bool)
                                            or len(str(row['ExRT'])) > 64):
                raise CollectionError('INVALID_EXRT_REPRESENTATION')
            rows.append({f: row[f] for f in FIELDS})
        sources.append(source_receipt(source))
        key = payload.get('pagination_key')
        if key in (None, ''):
            break
        if not isinstance(key, str) or len(key) > 4096 or key in seen_keys:
            raise CollectionError('PAGE_LOOP_OR_INVALID_KEY')
        seen_keys.add(key)
    else:
        raise CollectionError('PAGE_LIMIT')
    if [r['Date'] for r in rows] != sessions:
        raise CollectionError('MISSING_SESSIONS')
    return rows, sources


def _write_new(path, value):
    content = (json.dumps(value, ensure_ascii=False, allow_nan=False,
                          separators=(',', ':')) + '\n').encode()
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), 'wb') as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    return hashlib.sha256(content).hexdigest()


def _ignored(path):
    return subprocess.run(['git', 'check-ignore', '-q', str(path / 'manifest.json')],
                          cwd=BASE.parent, capture_output=True).returncode == 0


def collect(name, codes, start, end, sessions, *, rpm=4, client_factory=None,
            before_fetch=None):
    """Explicit execution boundary. No model run or forward call exists here."""
    validate(codes, start, end, sessions, rpm)
    if not re.fullmatch('[A-Za-z0-9][A-Za-z0-9_-]{0,63}', name) or PENDING_NAME.fullmatch(name):
        raise CollectionError('INVALID_NAME')
    target = BASE / ('jquants_history_' + name)
    if BASE.resolve() != BASE or not _ignored(target):
        raise CollectionError('UNSAFE_OR_NOT_GITIGNORED')
    old_mask = os.umask(0o077)
    lock = None
    try:
        BASE.mkdir(mode=0o700, exist_ok=True)
        lock = os.open(BASE, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if target.exists() or target.is_symlink():
            raise CollectionError('OUTPUT_ALREADY_EXISTS')
        if before_fetch is not None:
            before_fetch()
        # Credentials only after confinement, lock, and collision checks.
        if client_factory is None:
            from research.scanner.jquants_v2_connection import DailyConnection, load_env
            client = DailyConnection(load_env(), rpm=rpm, max_attempts=1)
        else:
            client = client_factory()
        # Entire run validated in memory before publishing any output.
        acquired = [(code, *fetch_code(client, code, start, end, sessions)) for code in codes]
        return _publish(lock, target, start, end, sessions, acquired, datetime.now(timezone.utc))
    finally:
        if lock is not None:
            os.close(lock)
        os.umask(old_mask)


def _publish(lock, target, start, end, sessions, acquired, retrieved_at, *, verify=None):
    """Caller holds the root lock and has validated the scope and target."""
    stage = None
    try:
        stage = Path(tempfile.mkdtemp(prefix='jquants_history_pending_', dir=target.parent))
        metadata = dict(SNAPSHOT_POLICY, retrieved_at=retrieved_at.isoformat(),
                        start=start, end=end, expected_sessions=sessions, files={}, sources={})
        factor_events = exrt_null = factor_unknown = 0
        for code, rows, sources in acquired:
            filename = code + '.json'
            metadata['files'][filename] = _write_new(stage / filename, rows)
            metadata['sources'][code] = sources
            factor_events += sum(_number(r['AdjFactor']) not in (None, 0, 1) for r in rows)
            factor_unknown += sum(_number(r['AdjFactor']) in (None, 0) for r in rows)
            exrt_null += sum(r['ExRT'] is None for r in rows)
        summary = dict(code_count=len(acquired), row_count=len(acquired) * len(sessions),
                       start=start, end=end, missing_count=0,
                       adjustment_event_candidate_count=factor_events,
                       factor_unconfirmed_count=factor_unknown, exrt_null_count=exrt_null)
        metadata['diagnostics'] = summary
        _write_new(stage / 'manifest.json', metadata)
        fd = os.open(stage, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        if verify is not None:
            verify(lock, stage.name)
        # Linux no-replace rename: even an empty pre-existing target is refused.
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.renameat2(-100, os.fsencode(stage), -100, os.fsencode(target), 1):
            raise CollectionError('ATOMIC_PUBLISH_FAILED')
        stage = None
        os.fsync(lock)
        return summary
    finally:
        if stage is not None:
            shutil.rmtree(stage)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--execute', action='store_true')
    parser.add_argument('--name', required=True)
    parser.add_argument('--codes', required=True, help='comma-separated explicit five-character codes, max 15')
    parser.add_argument('--from', dest='start', required=True)
    parser.add_argument('--to', dest='end', required=True)
    parser.add_argument('--sessions', required=True, help='comma-separated independently checked trading dates')
    parser.add_argument('--rpm', type=int, default=4)
    args = parser.parse_args(argv)
    try:
        codes, sessions = args.codes.split(','), args.sessions.split(',')
        validate(codes, args.start, args.end, sessions, args.rpm)
        if (not re.fullmatch('[A-Za-z0-9][A-Za-z0-9_-]{0,63}', args.name)
                or PENDING_NAME.fullmatch(args.name)):
            raise CollectionError('INVALID_NAME')
        result = (collect(args.name, codes, args.start, args.end, sessions, rpm=args.rpm)
                  if args.execute else dict(code_count=len(codes), start=args.start,
                                            end=args.end, expected_row_count=len(codes)*len(sessions)))
    except Exception:
        # No exception text, body, paths, price, code, token or credential is printed.
        print(json.dumps({'status': 'ERROR', 'reason': 'COLLECTION_FAILED_CLOSED'}))
        return 1
    print(json.dumps(dict(status='COMPLETE' if args.execute else 'DRY_RUN', **result)))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
