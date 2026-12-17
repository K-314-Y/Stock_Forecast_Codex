"""Hash local artifacts only. Source day is not a historical first-seen claim.

One receipt per actual JST capture day; --source-day selects one source session,
including past sessions observed NOW. No parsing, acquisition, or ML admission.
"""
import argparse
from contextlib import ExitStack, contextmanager
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat

ROOT = Path(__file__).absolute().parents[1]
JST = timezone(timedelta(hours=9))
CORE = ('6857', '7203', '8306', '1605', '9433', '3197')
KINDS = ('manual_jpx_pdf', 'local_extraction', 'prior_forecast', 'prior_receipt')
OUTPUT = ('local_results', 'forward_local_evidence')
MAX_FILES = 100
MAX_ENTRIES = 256  # Bound directory-name enumeration too; never walk history.
MAX_TOTAL = 128 * 1024 * 1024
LIMITS = {k: (64 if k == KINDS[0] else 2) * 1024 * 1024 for k in KINDS}
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


def valid_day(value):
    if not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', value):
        raise ValueError('INVALID_DAY')
    return date.fromisoformat(value)


def directory(fd, private=False):
    s = os.fstat(fd)
    if (not stat.S_ISDIR(s.st_mode) or s.st_uid != os.geteuid()
            or s.st_mode & 0o022 or s.st_nlink == 0
            or (private and stat.S_IMODE(s.st_mode) != 0o700)):
        raise ValueError('UNSAFE_DIRECTORY')


@contextmanager
def root_fd(root):
    path = Path(root)
    if not path.is_absolute() or '..' in path.parts:
        raise ValueError('UNSAFE_ROOT')
    fd = os.open('/', DIR_FLAGS)
    try:
        # Like the existing recorder, ancestors are traversed without links;
        # repository root and every descendant additionally require ownership.
        for part in path.parts[1:]:
            child = os.open(part, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        directory(fd)
        yield fd
    finally:
        os.close(fd)


@contextmanager
def descend(root, parts, create=False):
    fd = os.dup(root)
    try:
        for part in parts:
            if create:
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                    os.fsync(fd)
                except FileExistsError:
                    pass
            child = os.open(part, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
            directory(fd, private=parts == OUTPUT and part == OUTPUT[-1])
        yield fd
    finally:
        os.close(fd)


def fingerprint(s):
    return (s.st_dev, s.st_ino, s.st_mode, s.st_uid, s.st_gid, s.st_nlink,
            s.st_size, s.st_mtime_ns, s.st_ctime_ns)


def regular(s, limit, private=False):
    if (not stat.S_ISREG(s.st_mode) or s.st_uid != os.geteuid()
            or s.st_mode & 0o022 or s.st_nlink != 1
            or not 0 < s.st_size <= limit
            or (private and stat.S_IMODE(s.st_mode) != 0o600)):
        raise ValueError('UNSAFE_FILE')


def existing(root, name):
    try:
        with descend(root, OUTPUT) as fd:
            try:
                s = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                return False
            regular(s, MAX_TOTAL, private=True)
            return True
    except FileNotFoundError:
        return False


def candidates(root, day):
    pdf = ('data', 'outcome_input', 'manual_jpx')
    parsed = ('data', 'outcome_parsed', 'jpx')
    forecasts = ('data', 'forecasts', 'daily_forward_v1', day, 'OFFICIAL')
    groups = [(pdf, KINDS[0], ['stq_' + day.replace('-', '') + '.pdf']),
              (parsed, KINDS[1], None)]
    for ticker in CORE:
        groups.extend([(forecasts + (ticker,), KINDS[2], ['forecast.json']),
                       (forecasts + (ticker,), KINDS[3], ['receipt.json'])])
    found = []
    for parts, kind, names in groups:
        try:
            with descend(root, parts) as fd:
                if names is None:
                    names = []
                    with os.scandir(fd) as entries:
                        for index, entry in enumerate(entries):
                            if index >= MAX_ENTRIES:
                                raise ValueError('SCAN_LIMIT')
                            if re.fullmatch(re.escape(day) + r'_[A-Za-z0-9_.-]*official[A-Za-z0-9_.-]*_local_extraction\.json', entry.name):
                                names.append(entry.name)
                for name in sorted(names):
                    try:
                        s = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    regular(s, LIMITS[kind])
                    found.append((parts, name, kind, fingerprint(s)))
                    if len(found) > MAX_FILES:
                        raise ValueError('FILE_LIMIT')
        except FileNotFoundError:
            continue
    return found


def capture(root=ROOT, source_day=None, dry_run=False, clock=None):
    clock = clock or (lambda: datetime.now(timezone.utc))
    def now():
        value = clock()
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError('INVALID_TIME')
        return value.astimezone(timezone.utc)
    start = now()
    capture_day = start.astimezone(JST).date().isoformat()
    day = source_day or capture_day
    if valid_day(day) > valid_day(capture_day):
        raise ValueError('FUTURE_SOURCE_DAY')
    counts = dict.fromkeys(KINDS, 0)
    def summary(status):
        return dict(status=status, source_counts=counts)
    with root_fd(root) as base, ExitStack() as stack:
        name = capture_day + '.json'
        if existing(base, name):
            return summary('ALREADY_RECORDED')
        sources = candidates(base, day)
        if not sources:
            return summary('NO_SOURCE_FILES')
        if sum(item[3][6] for item in sources) > MAX_TOTAL:
            raise ValueError('TOTAL_LIMIT')
        records, checks = [], []
        for parts, filename, kind, before in sources:
            parent = stack.enter_context(descend(base, parts))
            fd = os.open(filename, FILE_FLAGS, dir_fd=parent)
            stack.callback(os.close, fd)
            s = os.fstat(fd)
            regular(s, LIMITS[kind])
            if fingerprint(s) != before:
                raise ValueError('SOURCE_CHANGED')
            observed = now()
            digest, size = hashlib.sha256(), 0
            while True:
                block = os.read(fd, min(1024 * 1024, s.st_size - size + 1))
                if not block:
                    break
                size += len(block)
                if size > s.st_size:
                    raise ValueError('SOURCE_CHANGED')
                digest.update(block)
            if size != s.st_size or fingerprint(os.fstat(fd)) != before:
                raise ValueError('SOURCE_CHANGED')
            checks.append((parts, filename, fd, before))
            records.append(dict(source_kind=kind, source_session=day, bytes=size,
                                sha256=digest.hexdigest(), captured_at_utc=observed.isoformat(),
                                provenance='local', availability_proven=False,
                                historical_first_seen_verified=False, admission='NOT_FOR_TRAINING'))
            counts[kind] += 1
        # Reopen the complete path to detect directory/file replacement as well.
        for parts, filename, fd, before in checks:
            with descend(base, parts) as parent:
                if (fingerprint(os.fstat(fd)) != before or
                        fingerprint(os.stat(filename, dir_fd=parent, follow_symlinks=False)) != before):
                    raise ValueError('SOURCE_CHANGED')
        if now().astimezone(JST).date().isoformat() != capture_day:
            raise ValueError('CAPTURE_DAY_CHANGED')
        if dry_run:
            return summary('DRY_RUN')
        # Fixed keys and typed values only; no input JSON/text is deserialized.
        receipt = dict(schema_version=1, capture_day_jst=capture_day,
                       provenance='local', records=records)
        payload = (json.dumps(receipt, sort_keys=True, allow_nan=False) + '\n').encode('ascii')
        with descend(base, OUTPUT, create=True) as outdir:
            try:
                out = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                              0o600, dir_fd=outdir)
            except FileExistsError:
                if existing(base, name):
                    return summary('ALREADY_RECORDED')
                raise ValueError('OUTPUT_RACE')
            try:
                os.fchmod(out, 0o600)
                offset = 0
                while offset < len(payload):
                    written = os.write(out, payload[offset:])
                    if written <= 0:
                        raise ValueError('WRITE_FAILED')
                    offset += written
                os.fsync(out)
            finally:
                os.close(out)
            os.fsync(outdir)
        return summary('RECORDED')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--source-day')
    args = parser.parse_args()
    try:
        result = capture(source_day=args.source_day, dry_run=args.dry_run)
    except (OSError, ValueError):
        result = dict(status='UNSAFE_OR_INVALID', source_counts=dict.fromkeys(KINDS, 0))
    print(json.dumps(result, sort_keys=True))
    return 1 if result['status'] == 'UNSAFE_OR_INVALID' else 0


if __name__ == '__main__':
    raise SystemExit(main())
