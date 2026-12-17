"""Local aggregate readiness journal only; never starts training or forecasts."""
import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import stat
import sys

sys.dont_write_bytecode = True
from scripts import check_shadow_training_autonomy as check

ROOT = Path(__file__).absolute().parents[1]
JST = timezone(timedelta(hours=9))
OUTPUT = ('local_results', 'shadow_training_readiness')
READINESS = ('PASS', 'BLOCKED', 'DATASET_PASS_PENDING_CV', 'UNKNOWN')
REASONS = tuple(sorted(check.BLOCKERS)) + ('UNKNOWN_BLOCKER',)


def summarize(root=ROOT, now=None):
    now = now or datetime.now(JST)
    if now.tzinfo is None:
        raise ValueError('INVALID_TIME')
    now = now.astimezone(JST)
    diagnosis = check.diagnose(root=root, now=now)
    counts = dict.fromkeys(READINESS, 0)
    blockers = dict.fromkeys(REASONS, 0)
    ready = 0
    for row in diagnosis['datasets']:
        state = row.get('readiness')
        counts[state if state in READINESS else 'UNKNOWN'] += 1
        for reason in set(r if isinstance(r, str) and r in REASONS else 'UNKNOWN_BLOCKER'
                          for r in row.get('blockers', [])):
            blockers[reason] += 1
        ready += row.get('training_ready') is True
    packages = diagnosis['ml_runtime']['packages']
    available = all(packages.get(name) is True for name in check.PACKAGES)
    return dict(schema_version=1, session_date_jst=now.date().isoformat(),
                checked_at_jst=now.isoformat(), mode='READ_ONLY',
                readiness_counts=counts, blocker_reason_counts=blockers,
                ready_dataset_count=ready, packages_available=available,
                decision='READY' if ready and available and diagnosis['scan_status'] == 'OK' else 'HOLD',
                training_started=False, forecast_mutated=False)


def validate_directory(fd, private=False):
    info = os.fstat(fd)
    mode = stat.S_IMODE(info.st_mode)
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or mode & 0o022 or (private and mode != 0o700)):
        raise ValueError('UNSAFE_DIRECTORY')


def open_root(root):
    """Reject links in every absolute path component, including ancestors."""
    path = Path(root)
    if not path.is_absolute() or '..' in path.parts:
        raise ValueError('UNSAFE_ROOT')
    fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in path.parts[1:]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        validate_directory(fd)
        return fd
    except BaseException:
        os.close(fd)
        raise


def record(report, root=ROOT):
    # Derive the basename from a validated date, never from source data or paths.
    day = datetime.fromisoformat(report['checked_at_jst']).astimezone(JST).date().isoformat()
    if day != report['session_date_jst']:
        raise ValueError('INVALID_DATE')
    payload = (json.dumps(report, ensure_ascii=True, allow_nan=False, sort_keys=True) + '\n').encode()
    fd = open_root(root)
    try:
        for part in OUTPUT:
            try:
                os.mkdir(part, mode=0o700, dir_fd=fd)
                os.fsync(fd)
            except FileExistsError:
                pass
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
            validate_directory(fd, private=part == OUTPUT[-1])
        name = day + '.json'
        try:
            out = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                          0o600, dir_fd=fd)
        except FileExistsError:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
                raise ValueError('UNSAFE_EXISTING_FILE')
            return 'ALREADY_RECORDED'
        try:
            os.fchmod(out, 0o600)
            with os.fdopen(out, 'wb', closefd=False) as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(out)
        finally:
            os.close(out)
        os.fsync(fd)
        return 'RECORDED'
    finally:
        os.close(fd)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dry-run', action='store_true', help='aggregate only; zero writes')
    args = parser.parse_args(argv)
    try:
        report = summarize()
        status = 'DRY_RUN' if args.dry_run else record(report)
        print(json.dumps(dict(status=status, report=report), sort_keys=True))
        return 0
    except Exception:
        print('{"status":"CHECK_FAILED"}')
        return 1


if __name__ == '__main__':
    sys.exit(main())
