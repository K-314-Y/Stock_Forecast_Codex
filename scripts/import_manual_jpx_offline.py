"""Receive a manually downloaded PDF offline; never admit outcomes or training.

Only --day and --dry-run are public inputs. A generated expected URL is not
proof of acquisition. Receipt timestamps attest only to this local reception,
never to historical first-seen availability. Partial bundles require review;
this command never repairs, deletes, or overwrites them.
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
import subprocess
import sys

ROOT = Path(__file__).absolute().parents[1]
DOWNLOADS = Path.home() / 'ダウンロード'
MAX_BYTES = 8 * 1024 * 1024
JST = timezone(timedelta(hours=9))
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


class Rejected(Exception):
    """Only fixed, non-sensitive status codes cross the CLI boundary."""


def parse_day(value):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', value):
        raise Rejected('INVALID_DAY')
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise Rejected('INVALID_DAY') from None


def expected_url(day):
    return ('https://www.jpx.co.jp/automation/markets/statistics-equities/daily/'
            f'files/{day:%Y%m}/stq_{day:%Y%m%d}.pdf')


def validate_dir(fd, private=False):
    info = os.fstat(fd)
    mode = stat.S_IMODE(info.st_mode)
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or mode & 0o022 or (private and mode != 0o700)):
        raise Rejected('UNSAFE_DIRECTORY')


@contextmanager
def open_root(path):
    """Walk only the specified chain, rejecting symlinks in every component."""
    path = Path(path)
    if not path.is_absolute() or '..' in path.parts:
        raise Rejected('UNSAFE_DIRECTORY')
    fd = os.open('/', DIR_FLAGS)
    system_uid = os.fstat(fd).st_uid
    try:
        for index, part in enumerate(path.parts[1:]):
            child = os.open(part, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
            info = os.fstat(fd)
            # Permit the system /tmp anchor for synthetic fixtures, not arbitrary
            # writable ancestors. The final directory must always be user-owned.
            tmp_anchor = (index == 0 and part == 'tmp' and info.st_uid == system_uid
                          and info.st_mode & stat.S_ISVTX)
            if (info.st_uid not in (system_uid, os.geteuid())
                    or (info.st_mode & 0o022 and not tmp_anchor)):
                raise Rejected('UNSAFE_DIRECTORY')
        validate_dir(fd)
        yield fd
    finally:
        os.close(fd)


@contextmanager
def open_child(parent, name, private=False):
    fd = os.open(name, DIR_FLAGS, dir_fd=parent)
    try:
        validate_dir(fd, private)
        yield fd
    finally:
        os.close(fd)


def fingerprint(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid,
            info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def read_file(parent, name, limit, private=False):
    fd = os.open(name, READ_FLAGS, dir_fd=parent)
    try:
        before = os.fstat(fd)
        mode = stat.S_IMODE(before.st_mode)
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.geteuid()
                or before.st_nlink != 1 or mode & 0o022
                or (private and mode != 0o600)):
            raise Rejected('UNSAFE_FILE')
        if not 0 < before.st_size <= limit:
            raise Rejected('SIZE_REJECTED')
        data = bytearray()
        while len(data) <= limit:
            chunk = os.read(fd, min(65536, limit + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
        after = os.fstat(fd)
        current = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if (fingerprint(before) != fingerprint(after)
                or fingerprint(after) != fingerprint(current)
                or len(data) != before.st_size):
            raise Rejected('SOURCE_CHANGED')
        if len(data) > limit:
            raise Rejected('SIZE_REJECTED')
        return bytes(data)
    finally:
        os.close(fd)


def verify_pdf(data, day):
    """Read cover text only, from verified in-memory bytes; no paths or URLs."""
    try:
        result = subprocess.run(
            ['/usr/bin/pdftotext', '-f', '1', '-l', '1', '-layout', '-', '-'],
            input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=10, check=True, env={'LC_ALL': 'C.UTF-8'})
        if len(result.stdout) > 1024 * 1024:
            raise Rejected('PDF_UNVERIFIED')
        text = result.stdout.decode('utf-8', errors='strict')
    except (OSError, subprocess.SubprocessError, UnicodeError):
        raise Rejected('PDF_UNVERIFIED') from None
    compact = re.sub(r'\s+', '', text)
    dates = re.findall(r'([0-9]{4})年([0-9]{1,2})月([0-9]{1,2})日', compact)
    if not dates or '株式相場表' not in compact:
        raise Rejected('PDF_UNVERIFIED')
    if {(int(y), int(m), int(d)) for y, m, d in dates} != {(day.year, day.month, day.day)}:
        raise Rejected('DATE_MISMATCH')


def receipt_for(day, data):
    now = datetime.now(timezone.utc)
    return dict(schema_version=1, source_session=day.isoformat(),
                imported_at_utc=now.isoformat(), observed_at_jst=now.astimezone(JST).isoformat(),
                sha256=hashlib.sha256(data).hexdigest(), bytes=len(data),
                origin='USER_BROWSER_DOWNLOAD_UNVERIFIED', expected_source_url=expected_url(day),
                provider_first_seen='UNVERIFIED', historical_pit_available=False,
                training_authorized=False, official_outcome_admitted=False)


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise Rejected('CONFLICT')
        result[key] = value
    return result


def existing_status(fd, name, day, data):
    try:
        saved = read_file(fd, name, MAX_BYTES, private=True)
        raw = read_file(fd, 'receipt.json', 16384, private=True)
        receipt = json.loads(raw, object_pairs_hook=unique_object)
        expected = receipt_for(day, saved)
        if not isinstance(receipt, dict) or receipt.keys() != expected.keys():
            raise Rejected('CONFLICT')
        for key in expected:
            if key not in ('imported_at_utc', 'observed_at_jst'):
                if type(receipt[key]) is not type(expected[key]) or receipt[key] != expected[key]:
                    raise Rejected('CONFLICT')
        utc = datetime.fromisoformat(receipt['imported_at_utc'])
        jst = datetime.fromisoformat(receipt['observed_at_jst'])
        if utc.utcoffset() != timedelta(0) or jst.utcoffset() != timedelta(hours=9) or utc != jst:
            raise Rejected('CONFLICT')
        if saved != data:
            raise Rejected('CONFLICT')
        return 'ALREADY_IMPORTED'
    except (OSError, ValueError, TypeError, KeyError, Rejected):
        raise Rejected('CONFLICT') from None


def create_file(fd, name, data):
    out = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
    try:
        os.fchmod(out, 0o600)
        view = memoryview(data)
        while view:
            count = os.write(out, view)
            if count <= 0:
                raise Rejected('WRITE_FAILED')
            view = view[count:]
        os.fsync(out)
    finally:
        os.close(out)
    os.fsync(fd)
    copied = read_file(fd, name, max(len(data), 1), private=True)
    if hashlib.sha256(copied).digest() != hashlib.sha256(data).digest():
        raise Rejected('SHA_MISMATCH')


def receive(day_text, dry_run=False):
    day = parse_day(day_text)
    name = f'stq_{day:%Y%m%d}.pdf'
    try:
        with open_root(DOWNLOADS) as source:
            data = read_file(source, name, MAX_BYTES)
    except FileNotFoundError:
        return 'MISSING_SOURCE'
    if not data.startswith(b'%PDF'):
        raise Rejected('PDF_UNVERIFIED')
    verify_pdf(data, day)
    with ExitStack() as stack:
        root = stack.enter_context(open_root(ROOT))
        # Never create local_results itself.
        local = stack.enter_context(open_child(root, 'local_results'))
        try:
            inbox = stack.enter_context(open_child(local, 'manual_jpx_inbox', private=True))
        except FileNotFoundError:
            if dry_run:
                return 'DRY_RUN'
            try:
                os.mkdir('manual_jpx_inbox', 0o700, dir_fd=local)
                os.fsync(local)
            except FileExistsError:
                pass
            inbox = stack.enter_context(open_child(local, 'manual_jpx_inbox', private=True))
        try:
            target = stack.enter_context(open_child(inbox, day_text, private=True))
        except FileNotFoundError:
            if dry_run:
                return 'DRY_RUN'
        else:
            return existing_status(target, name, day, data)
        # mkdir is the reservation: a loser never writes into a winner's bundle.
        try:
            os.mkdir(day_text, 0o700, dir_fd=inbox)
        except FileExistsError:
            raise Rejected('CONFLICT') from None
        os.fsync(inbox)
        target = stack.enter_context(open_child(inbox, day_text, private=True))
        create_file(target, name, data)
        receipt = receipt_for(day, data)
        payload = (json.dumps(receipt, sort_keys=True, allow_nan=False) + '\n').encode()
        create_file(target, 'receipt.json', payload)
        return 'IMPORTED'


class SummaryParser(argparse.ArgumentParser):
    def error(self, message):
        raise Rejected('INVALID_ARGUMENTS')


def main(argv=None):
    target_day = None
    try:
        parser = SummaryParser(description=__doc__, allow_abbrev=False)
        parser.add_argument('--day', required=True)
        parser.add_argument('--dry-run', action='store_true')
        args = parser.parse_args(argv)
        target_day = parse_day(args.day).isoformat()
        status = receive(target_day, args.dry_run)
    except Rejected as exc:
        status = str(exc)
    except Exception:
        status = 'IMPORT_FAILED'
    print(json.dumps(dict(status=status, target_day=target_day), sort_keys=True))
    return 0 if status in ('IMPORTED', 'ALREADY_IMPORTED', 'DRY_RUN') else 1


if __name__ == '__main__':
    sys.exit(main())
