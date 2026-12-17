"""Plan or collect missing private J-Quants history with an explicit calendar."""
from __future__ import annotations

import argparse
from collections import defaultdict
from contextlib import contextmanager
from datetime import date, datetime, timedelta
import fcntl
import json
import os
from pathlib import Path
import re
import stat

from research.scanner.jquants_v2_connection import ApiError, DailyConnection, load_env

from . import jquants_history_collector as collector
from .data import TICKER, iso_date, timestamp
from .history_readiness_audit import _directory, _read
from .jquants_auto_calendar import CalendarError, fetch_calendar

CALENDAR_SOURCE = 'https://jpx-jquants.com/ja/spec/mkt-cal'
PREFIX = 'jquants_history_'
RUN_LOCK = '.jquants_auto_acquisition.lock'
DAY = timedelta(days=1)


class AcquisitionError(ValueError):
    """Fixed reason codes for the CLI."""


def day(value):
    return date.fromisoformat(iso_date(value))


def configuration(config, today):
    codes = config['codes']
    rpm, maximum = config.get('rpm', 4), config.get('max_chunks', 2)
    if (not isinstance(codes, list) or not 1 <= len(codes) <= 15
            or any(not isinstance(code, str) or not TICKER.fullmatch(code) for code in codes)
            or len(codes) != len(set(codes)) or type(rpm) is not int or not 1 <= rpm <= 4
            or type(maximum) is not int or not 1 <= maximum <= 15):
        raise AcquisitionError('INVALID_CONFIGURATION')
    start, end = day(config['contract_start']), day(config['contract_end'])
    if start > end:
        raise AcquisitionError('INVALID_CONFIGURATION')
    return codes, start, min(end, today - 84 * DAY), rpm, maximum


def calendar_days(calendar, start, end, now):
    if calendar['source'] != CALENDAR_SOURCE or timestamp(calendar['retrieved_at']) > now:
        raise AcquisitionError('INVALID_CALENDAR')
    first, last = day(calendar['from']), day(calendar['to'])
    if first > last or (start <= end and (first > start or last < end)):
        raise AcquisitionError('CALENDAR_COVERAGE_INSUFFICIENT')
    rows = calendar['days']
    if not isinstance(rows, list) or len(rows) != (last - first).days + 1:
        raise AcquisitionError('CALENDAR_COVERAGE_INSUFFICIENT')
    days = {}
    for index, row in enumerate(rows):
        current = first + index * DAY
        if day(row['Date']) != current or row['HolDiv'] not in ('0', '1', '2', '3'):
            raise AcquisitionError('INVALID_CALENDAR')
        days[current.isoformat()] = row['HolDiv'] in ('1', '2')
    return days


def stored_coverage(days):
    base = collector.BASE
    coverage = defaultdict(set)
    for path in base.iterdir():
        if not path.name.startswith(PREFIX):
            continue
        name = path.name.removeprefix(PREFIX)
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode):
            raise AcquisitionError('INVALID_SNAPSHOT')
        if collector.PENDING_NAME.fullmatch(name):
            # Collector staging folders have no effect on coverage.
            continue
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}', name):
            raise AcquisitionError('INVALID_SNAPSHOT')
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise AcquisitionError('INVALID_SNAPSHOT')
        manifest, _ = _read(base, path / 'manifest.json')
        if any(type(manifest[key]) is not type(value) or manifest[key] != value
               for key, value in collector.SNAPSHOT_POLICY.items()):
            raise AcquisitionError('INVALID_SNAPSHOT')
        files, sessions = manifest['files'], manifest['expected_sessions']
        if (not isinstance(files, dict) or not isinstance(sessions, list)
                or set(files) | {'manifest.json'} != {entry.name for entry in path.iterdir()}
                or any(not filename.endswith('.json') for filename in files)):
            raise AcquisitionError('INVALID_SNAPSHOT_FILES')
        codes = [filename[:-5] for filename in files]
        start, end = manifest['start'], manifest['end']
        collector.validate(codes, start, end, sessions)
        timestamp(manifest['retrieved_at'])
        sources = manifest['sources']
        if not isinstance(sources, dict) or set(sources) != set(codes):
            raise AcquisitionError('INVALID_SNAPSHOT_SOURCES')
        declared = set(sessions)
        first, last = day(start), day(end)
        for offset in range((last - first).days + 1):
            label = (first + offset * DAY).isoformat()
            if label in days and days[label] != (label in declared):
                raise AcquisitionError('SNAPSHOT_CALENDAR_MISMATCH')
        for filename, code in zip(files, codes):
            receipts = sources[code]
            if not isinstance(receipts, list) or not 1 <= len(receipts) <= len(sessions):
                raise AcquisitionError('INVALID_SNAPSHOT_SOURCES')
            for receipt in receipts:
                collector.source_receipt(receipt)
            rows, digest = _read(base, path / filename)
            if files[filename] != digest:
                raise AcquisitionError('SNAPSHOT_HASH_MISMATCH')
            if (not isinstance(rows, list) or len(rows) != len(sessions)
                    or any(not isinstance(row, dict) or set(row) != set(collector.FIELDS)
                           or row['Code'] != code or row['Date'] != session
                           for row, session in zip(rows, sessions))):
                raise AcquisitionError('INVALID_SNAPSHOT_ROWS')
            coverage[code].update(sessions)
    return coverage


def missing_chunks(codes, sessions, coverage):
    for code in codes:
        chunk = []
        for session in sessions:
            if chunk and (session in coverage[code] or day(session) - day(chunk[0]) > 730 * DAY):
                yield code, chunk
                chunk = []
            if session not in coverage[code]:
                chunk.append(session)
        if chunk:
            yield code, chunk


@contextmanager
def locked_base(execute):
    base = collector.BASE
    if execute:
        if base.resolve() != base or not collector._ignored(base / (PREFIX + 'auto_check')):
            raise AcquisitionError('UNSAFE_OUTPUT')
        base.mkdir(mode=0o700, exist_ok=True)
    try:
        directory = _directory(base)
    except FileNotFoundError:
        if execute:
            raise
        yield None
        return
    lock = None
    try:
        info = os.fstat(directory)
        if info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise AcquisitionError('UNSAFE_OUTPUT')
        if execute:
            lock = os.open(RUN_LOCK, os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                           0o600, dir_fd=directory)
            info = os.fstat(lock)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_nlink != 1 or info.st_mode & 0o077):
                raise AcquisitionError('UNSAFE_RUN_LOCK')
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield directory
    finally:
        if lock is not None:
            os.close(lock)
        os.close(directory)


def run(config, calendar, *, execute=False, now=None):
    clock = (lambda: datetime.now(collector.JST)) if now is None else (lambda: now)
    now = clock()
    result = dict(planned_chunks=0, selected_chunks=0, saved_chunks=0, saved_rows=0)
    try:
        codes, start, end, rpm, maximum = configuration(config, now.astimezone(collector.JST).date())
        if execute and not all(config.get(key) is True for key in
                               ('usage_rights_confirmed', 'direct_api_approved', 'exclusive_schedule_confirmed')):
            raise AcquisitionError('EXECUTION_APPROVAL_REQUIRED')
        if start > end:
            return dict(status='NO_OP', **result)
        if calendar is None and not execute:
            raise AcquisitionError('CALENDAR_REQUIRED_FOR_DRY_RUN')
        client = None

        def connection():
            nonlocal client
            if client is None:
                client = DailyConnection(load_env(), rpm=rpm, max_attempts=1)
            return client

        with locked_base(execute) as directory:
            if directory is not None:
                fcntl.flock(directory, fcntl.LOCK_SH | fcntl.LOCK_NB)
            try:
                # Validate saved sources before any network request.
                coverage = stored_coverage({}) if directory is not None else defaultdict(set)
                if calendar is None:
                    calendar = fetch_calendar(connection(), start, end, now, clock=clock)
                days = calendar_days(calendar, start, end, clock())
                sessions = [label for label, opened in days.items()
                            if opened and start.isoformat() <= label <= end.isoformat()]
                if directory is not None:
                    coverage = stored_coverage(days)
            finally:
                if directory is not None:
                    fcntl.flock(directory, fcntl.LOCK_UN)
            chunks = list(missing_chunks(codes, sessions, coverage))
            result.update(planned_chunks=len(chunks), selected_chunks=min(maximum, len(chunks)))
            if not chunks or not execute:
                return dict(status='NO_OP' if not chunks else 'DRY_RUN', **result)

            for code, dates in chunks[:maximum]:
                first, last = dates[0], dates[-1]

                def check_overlap():
                    if stored_coverage(days)[code].intersection(dates):
                        raise AcquisitionError('COVERAGE_CHANGED')

                summary = collector.collect(f'auto_{code}_{first}_{last}', [code],
                                            first, last, dates, rpm=rpm,
                                            client_factory=connection, before_fetch=check_overlap)
                result['saved_chunks'] += 1
                result['saved_rows'] += summary['row_count']
            return dict(status='COMPLETE', **result)
    except AcquisitionError as error:
        reason = str(error)
    except CalendarError:
        reason = 'INVALID_API_CALENDAR'
    except BlockingIOError:
        reason = 'LOCK_BUSY'
    except ApiError as error:
        reason = {400: 'HTTP_400', 401: 'HTTP_401', 403: 'HTTP_403', 429: 'HTTP_429'}.get(
            error.status, 'HTTP_ERROR')
    except Exception:
        reason = 'ACQUISITION_FAILED_CLOSED'
    return dict(status='ERROR', reason=reason, **result)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True, type=Path)
    parser.add_argument('--calendar', type=Path, help='verified local calendar; omit for approved API execution')
    parser.add_argument('--execute', action='store_true')
    args = parser.parse_args(argv)
    try:
        config = _read(args.config.absolute().parent, args.config.absolute())[0]
        calendar = (_read(args.calendar.absolute().parent, args.calendar.absolute())[0]
                    if args.calendar is not None else None)
        result = run(config, calendar, execute=args.execute)
    except Exception:
        result = dict(status='ERROR', reason='INPUT_READ_FAILED')
    print(json.dumps(result))
    return int(result['status'] == 'ERROR')


if __name__ == '__main__':
    raise SystemExit(main())
