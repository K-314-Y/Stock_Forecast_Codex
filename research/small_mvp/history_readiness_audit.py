"""Private, read-only candidate diagnostics. Never authorizes model use.

Only audit_history/main read explicitly supplied files. No discovery, credentials,
network, model imports, price logging, calendar inference or event inference.
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import date
from decimal import Decimal, InvalidOperation
import hashlib
import json
import os
from pathlib import Path
import re
import stat

BASE = Path(__file__).absolute().parent / 'local_results'
FIELDS = {'Code', 'Date', 'O', 'H', 'L', 'C', 'Vo', 'AdjFactor', 'ExRT'}
FLAGS = ('rights_verified', 'pit_verified', 'forward_eligible')
MAX_BYTES = 8 * 1024 * 1024
EXTERNAL = ('RIGHTS_UNVERIFIED', 'PIT_UNVERIFIED', 'CORPORATE_ACTIONS_UNVERIFIED',
            'DATED_TICK_UNVERIFIED', 'CURRENT_QUALIFICATION_UNVERIFIED',
            'CALENDAR_EXTERNAL_AUTHENTICITY_UNVERIFIED', 'HISTORICAL_CLOSE_ONLY',
            'OPEN_EXECUTION_NOT_ESTABLISHED', 'FIXED_UNIVERSE_SELECTION_BIAS')


class AuditError(ValueError):
    """Only fixed reason codes may cross the public boundary."""


def _fail(code):
    raise AuditError(code)


def _day(value):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', value):
        _fail('INVALID_DATE')
    try:
        date.fromisoformat(value)
    except ValueError:
        _fail('INVALID_DATE')
    return value


def _sessions(values):
    if (not isinstance(values, list) or not values or len(values) > 731
            or any(not isinstance(v, str) for v in values)):
        _fail('INVALID_CALENDAR')
    for value in values:
        _day(value)
    if values != sorted(set(values)):
        _fail('INVALID_CALENDAR')
    return values


def _number(value):
    if type(value) not in (str, int, float) or len(str(value)) > 64:
        return None
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        return None
    return result if result.is_finite() and abs(result) <= Decimal('1e15') else None


def _directory(path):
    """Walk absolute components using pinned descriptors; never follow symlinks."""
    path = Path(path)
    if not path.is_absolute() or '..' in path.parts:
        _fail('UNSAFE_PATH')
    fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.parts[1:]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except Exception:
        os.close(fd)
        raise


def _root(root_dir):
    root = Path(root_dir)
    if not root.is_absolute() or '..' in root.parts or not root.is_relative_to(BASE):
        _fail('ROOT_OUTSIDE_LOCAL_RESULTS')
    return root


def _parent(root, path):
    path = Path(path)
    if not path.is_absolute() or '..' in path.parts or not path.is_relative_to(root):
        _fail('PATH_OUTSIDE_ROOT')
    return _directory(path.parent), path.name


def _read(root, path):
    parent, name = _parent(root, path)
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_size > MAX_BYTES or info.st_uid != os.getuid()
                    or info.st_mode & 0o077 or not info.st_mode & stat.S_IRUSR):
                _fail('UNSAFE_FILE_PERMISSIONS_OR_TYPE')
            with os.fdopen(fd, 'rb', closefd=False) as stream:
                content = stream.read(MAX_BYTES + 1)
            if len(content) > MAX_BYTES:
                _fail('OVERSIZED_JSON')
        finally:
            os.close(fd)
    finally:
        os.close(parent)
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                _fail('DUPLICATE_JSON_KEY')
            result[key] = value
        return result
    def constant(_):
        _fail('NONFINITE_JSON')
    try:
        parsed = json.loads(content, object_pairs_hook=pairs, parse_constant=constant)
    except (ValueError, UnicodeError):
        _fail('INVALID_JSON')
    return parsed, hashlib.sha256(content).hexdigest()


def _audit(root, inputs, sessions, as_of):
    sessions = _sessions(sessions)
    if sessions[-1] >= _day(as_of) or as_of > date.today().isoformat():
        _fail('HISTORICAL_DATES_REQUIRED')
    if not isinstance(inputs, (list, tuple)) or not 10 <= len(inputs) <= 20:
        _fail('REQUIRE_10_TO_20_INDEPENDENT_SERIES')
    session_index = {s: i for i, s in enumerate(sessions)}
    reasons, stops, reviews = Counter({r: 1 for r in EXTERNAL}), Counter(), Counter()
    summaries, codes, paths = [], set(), set()
    period = None
    manifests = {}
    for pair in inputs:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            _fail('EXPLICIT_MANIFEST_DATA_PAIRS_REQUIRED')
        manifest_path, data_path = map(Path, pair)
        if manifest_path.name != 'manifest.json' or not re.fullmatch('[0-9]{5}[.]json', data_path.name):
            _fail('INVALID_INPUT_FILENAME')
        if manifest_path.parent != data_path.parent or data_path in paths:
            _fail('NONINDEPENDENT_INPUTS')
        paths.add(data_path)
        # Only the explicitly supplied manifest may be reused; no manifest paths followed.
        if manifest_path not in manifests:
            manifests[manifest_path] = _read(root, manifest_path)[0]
        manifest = manifests[manifest_path]
        if not isinstance(manifest, dict):
            _fail('INVALID_MANIFEST')
        if any(manifest.get(f) is not False for f in FLAGS):
            _fail('MANIFEST_FLAGS_MUST_REMAIN_FALSE')
        if ('live_forward_eligible' in manifest and manifest['live_forward_eligible'] is not False
                or manifest.get('available_at') is not None):
            _fail('MANIFEST_FLAGS_MUST_REMAIN_FALSE')
        if manifest.get('status') != 'COMPLETE':
            stops['MANIFEST_INCOMPLETE'] += 1
        declared = _sessions(manifest.get('expected_sessions'))
        start, end = _day(manifest.get('start')), _day(manifest.get('end'))
        if start > declared[0] or end < declared[-1] or end >= as_of:
            stops['INVALID_PERIOD'] += 1
        current_period = (start, end, tuple(declared))
        if period is not None and period != current_period:
            stops['INCONSISTENT_PERIODS'] += 1
        period = current_period
        if declared != sessions:
            stops['CALENDAR_MISMATCH'] += 1
        files = manifest.get('files')
        if (not isinstance(files, dict) or not files
                or any(not isinstance(k, str) or not re.fullmatch('[0-9]{5}[.]json', k)
                       or not isinstance(v, str) or not re.fullmatch('[0-9a-f]{64}', v)
                       for k, v in files.items())):
            _fail('INVALID_MANIFEST_HASH_STRUCTURE')
        rows, digest = _read(root, data_path)
        # Hard links are already rejected by _read; independent codes checked below.
        if files.get(data_path.name) != digest:
            stops['MANIFEST_HASH_MISMATCH'] += 1
        if not isinstance(rows, list) or len(rows) > 731:
            _fail('INVALID_BAR_JSON_STRUCTURE')
        code = data_path.stem
        if code in codes:
            _fail('NONINDEPENDENT_CODES')
        codes.add(code)
        dates, previous_date, previous_close = [], None, None
        affordable = eligible = latest_eligible = latest_affordable = 0
        latest_date = None
        for row in rows:
            if not isinstance(row, dict) or set(row) != FIELDS:
                _fail('INVALID_BAR_FIELDS')
            session = _day(row['Date'])
            if (not isinstance(row['Code'], str) or not re.fullmatch('[0-9]{5}', row['Code'])
                    or row['Code'] != code):
                stops['CODE_MISMATCH'] += 1
            if session >= as_of:
                stops['NONHISTORICAL_ROW'] += 1
            if previous_date is not None and session <= previous_date:
                stops['DUPLICATE_OR_UNORDERED_DATE'] += 1
            adjacent = (previous_date in session_index and session in session_index
                        and session_index[session] - session_index[previous_date] == 1)
            previous_date = session
            dates.append(session)
            prices = [_number(row[f]) for f in ('O', 'H', 'L', 'C')]
            valid_prices = all(v is not None and v > 0 for v in prices)
            if not valid_prices:
                stops['MISSING_OR_INVALID_OHLC'] += 1
            else:
                o, h, low, close = prices
                if not low <= min(o, close) <= max(o, close) <= h:
                    stops['OHLC_ENVELOPE'] += 1
                if adjacent and previous_close is not None and abs(close / previous_close - 1) >= Decimal('.25'):
                    reviews['ABNORMAL_ADJACENT_RAW_CLOSE_NEED_REVIEW'] += 1
            close = prices[-1]
            previous_close = close if close is not None and close > 0 else None
            volume = _number(row['Vo'])
            if volume is None or volume < 0 or volume != volume.to_integral_value():
                stops['INVALID_VOLUME'] += 1
            elif volume == 0:
                reviews['ZERO_VOLUME'] += 1
            factor = _number(row['AdjFactor'])
            if row['AdjFactor'] is None:
                reviews['NULL_FACTOR'] += 1
            elif factor is None or factor <= 0:
                stops['INVALID_FACTOR'] += 1
            elif factor != 1:
                reviews['NONUNIT_FACTOR_NEED_REVIEW'] += 1
            exrt = row['ExRT']
            if exrt is not None:
                if (type(exrt) not in (str, int, float, bool) or len(str(exrt)) > 64
                        or type(exrt) in (int, float) and _number(exrt) is None):
                    stops['INVALID_EXRT_TYPE'] += 1
                else:
                    reviews['NONNULL_EXRT_NEED_REVIEW'] += 1
            close_eligible = int(close is not None and close > 0 and session < as_of)
            close_affordable = int(bool(close_eligible) and close * 100 <= Decimal('150000'))
            eligible += close_eligible
            affordable += close_affordable
            if session < as_of and (latest_date is None or session > latest_date):
                latest_date = session
                latest_eligible, latest_affordable = close_eligible, close_affordable
        missing = len(set(sessions) - set(dates))
        if missing:
            stops['MISSING_SESSIONS'] += missing
        if set(dates) - set(sessions):
            stops['OFF_CALENDAR_ROWS'] += len(set(dates) - set(sessions))
        summaries.append(dict(row_count=len(rows), missing_session_count=missing,
                              historical_close_eligible_count=eligible,
                              historical_close_affordable_count=affordable,
                              historical_close_affordable_rate=affordable / eligible if eligible else None,
                              latest_historical_close_eligible_count=latest_eligible,
                              latest_historical_close_affordable_count=latest_affordable))
    reasons.update(stops)
    reasons.update(reviews)
    return dict(status='TRAIN_NOT_AUTHORIZED',
                quality='STOP' if stops else 'NEED_REVIEW' if reviews else 'CANDIDATE_ONLY',
                rights_verified=False, pit_verified=False, forward_eligible=False,
                live_forward_eligible=False, reason_counts=dict(sorted(reasons.items())),
                stop_counts=dict(sorted(stops.items())), review_counts=dict(sorted(reviews.items())),
                series_count=len(summaries), manifest_count=len(manifests),
                file_sha256_checked_count=len(summaries) + len(manifests),
                series_counts_and_rates=summaries)


def _save(root, report_id, report):
    if not isinstance(report_id, str) or not re.fullmatch('[A-Za-z0-9][A-Za-z0-9_-]{0,63}', report_id):
        _fail('INVALID_REPORT_ID')
    fd = _directory(root)
    try:
        output = os.open('history_readiness_audit_' + report_id + '.json',
                         os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=fd)
        with os.fdopen(output, 'w', encoding='utf-8') as stream:
            json.dump(report, stream, allow_nan=False, sort_keys=True)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.fsync(fd)
    finally:
        os.close(fd)


def audit_history(inputs, *, root_dir, trading_sessions, as_of, report_id=None):
    """Read explicit (manifest, bar JSON) pairs in the caller's environment only.

    Calendar and as_of are explicit caller assertions, not verified external evidence.
    Returns only fixed labels, counts and rates. Optional report is create-only.
    """
    try:
        root = _root(root_dir)
        report = _audit(root, inputs, trading_sessions, as_of)
        if report_id is not None:
            _save(root, report_id, report)
        return report
    except AuditError as exc:
        raise AuditError(str(exc)) from None
    except Exception:
        raise AuditError('AUDIT_FAILED_CLOSED') from None


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        _fail('INVALID_ARGUMENTS')


def main(argv=None):
    parser = _Parser(description=__doc__)
    parser.add_argument('--root-dir', required=True)
    parser.add_argument('--input', nargs=2, action='append', required=True, metavar=('MANIFEST', 'BARS'))
    parser.add_argument('--sessions', required=True, help='explicit independently supplied comma-separated calendar')
    parser.add_argument('--as-of', required=True, help='audit date; all data must be strictly earlier')
    parser.add_argument('--report-id', help='optional independent create-only report ID')
    try:
        args = parser.parse_args(argv)
        report = audit_history(args.input, root_dir=args.root_dir,
                               trading_sessions=args.sessions.split(','), as_of=args.as_of,
                               report_id=args.report_id)
    except Exception:
        print(json.dumps(dict(status='TRAIN_NOT_AUTHORIZED', quality='STOP',
                              reason_counts={'AUDIT_FAILED_CLOSED': 1})))
        return 1
    print(json.dumps(report, allow_nan=False, sort_keys=True))
    return int(report['quality'] == 'STOP')


if __name__ == '__main__':
    raise SystemExit(main())
