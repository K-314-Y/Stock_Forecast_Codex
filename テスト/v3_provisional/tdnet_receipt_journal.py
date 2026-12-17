"""Append-only synthetic metadata receipts; no provider or network access.

SHA256 chains are tamper-evident only relative to an independently kept anchor.
They do not prove completeness, authenticity, rights, or real historic PIT.
"""
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat

from tdnet_source_policy import Purpose, Scope, evaluate, utc
from tdnet_index_adapter import Page, SOURCE, SCHEMA, page_digest

ZERO = '0' * 64
FIELDS = frozenset(('sequence', 'previous_hash', 'source', 'schema', 'recorded_at',
                    'page_hash', 'record_count', 'receipt_id', 'hash'))


def _json(row):
    return json.dumps(row, sort_keys=True, separators=(',', ':'), ensure_ascii=True)


def _hash(row):
    return hashlib.sha256(_json(row).encode('ascii')).hexdigest()


def _digest(value):
    if type(value) is not str or not re.fullmatch(r'[0-9a-f]{64}', value):
        raise ValueError('INVALID_HASH')


def _verify(blob):
    if not blob:
        return []
    if not blob.endswith(b'\n'):
        raise ValueError('TRUNCATED_JOURNAL')
    rows, previous, last_time = [], ZERO, None
    try:
        for line in blob.splitlines():
            row = json.loads(line)
            if type(row) is not dict or row.keys() != FIELDS or _json(row).encode('ascii') != line:
                raise ValueError('NONCANONICAL_RECEIPT')
            if type(row['sequence']) is not int or row['sequence'] != len(rows) + 1:
                raise ValueError('INVALID_SEQUENCE')
            if row['source'] != SOURCE or row['schema'] != SCHEMA:
                raise ValueError('INVALID_SOURCE_OR_SCHEMA')
            if type(row['record_count']) is not int or row['record_count'] < 0:
                raise ValueError('INVALID_RECORD_COUNT')
            for key in ('hash', 'previous_hash', 'page_hash', 'receipt_id'):
                _digest(row[key])
            if type(row['recorded_at']) is not str:
                raise ValueError('INVALID_CLOCK')
            stamp = utc(datetime.fromisoformat(row['recorded_at']))
            if stamp.isoformat() != row['recorded_at'] or stamp.year != 2040:
                raise ValueError('SYNTHETIC_CANONICAL_CLOCK_REQUIRED')
            if last_time is not None and stamp < last_time:
                raise ValueError('NONMONOTONIC_CLOCK')
            body = {k: v for k, v in row.items() if k != 'hash'}
            if row['previous_hash'] != previous or row['hash'] != _hash(body):
                raise ValueError('BROKEN_HASH_CHAIN')
            identity = {k: v for k, v in body.items() if k != 'receipt_id'}
            if row['receipt_id'] != _hash(identity):
                raise ValueError('INVALID_RECEIPT_ID')
            rows.append(row)
            previous, last_time = row['hash'], stamp
    except (TypeError, KeyError, UnicodeError, OverflowError) as exc:
        raise ValueError('MALFORMED_JOURNAL') from exc
    return rows


def _parent_fd(path):
    """Walk absolute components with O_NOFOLLOW (also rejects parent symlinks)."""
    fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


class ReceiptJournal:
    """RAM by default. Disk paths must explicitly point below /tmp.

    Existing files require resume=True and a fully valid nonempty chain.
    Advisory locking serializes cooperating writers; each append is one
    O_APPEND write followed by fsync. A crash/short write can leave a rejected
    partial final line. No truncation, overwrite, repair, or deletion is done.
    """
    def __init__(self, destination=None, *, resume=False, expected_head=None,
                 expected_count=None):
        if type(resume) is not bool:
            raise ValueError('BOOLEAN_RESUME_REQUIRED')
        self._rows = []
        self._fd = None
        self._parent = None
        self._name = None
        if expected_head is not None:
            _digest(expected_head)
        if expected_count is not None and (type(expected_count) is not int or expected_count < 0):
            raise ValueError('INVALID_ANCHOR_COUNT')
        if destination is None:
            if resume or expected_head is not None or expected_count is not None:
                raise ValueError('DISK_ANCHOR_REQUIRES_PATH')
            return
        path = Path(destination)
        if (not path.is_absolute() or '..' in path.parts or len(path.parts) < 3 or
                path.parts[1] != 'tmp'):
            raise ValueError('EXPLICIT_TMP_DESTINATION_REQUIRED')
        self._parent = _parent_fd(path)
        self._name = path.name
        try:
            flags = os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
            if not resume:
                flags |= os.O_CREAT | os.O_EXCL
            self._fd = os.open(path.name, flags, 0o600, dir_fd=self._parent)
            with self._locked():
                self._check_file()
                blob = self._read()
                if resume and not blob:
                    raise ValueError('UNEXPECTED_EMPTY_EXISTING_FILE')
                self._rows = _verify(blob)
                if expected_head is not None and self.head != expected_head:
                    raise ValueError('ANCHOR_HEAD_MISMATCH')
                if expected_count is not None and len(self._rows) != expected_count:
                    raise ValueError('ANCHOR_COUNT_MISMATCH')
                os.fsync(self._fd)
                os.fsync(self._parent)
        except BaseException:
            self.close()
            raise

    def _locked(self):
        from contextlib import contextmanager
        @contextmanager
        def lock():
            fcntl.flock(self._fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
        return lock()

    def _check_file(self):
        actual = os.fstat(self._fd)
        named = os.stat(self._name, dir_fd=self._parent, follow_symlinks=False)
        if (not stat.S_ISREG(actual.st_mode) or actual.st_nlink != 1 or
                (actual.st_dev, actual.st_ino) != (named.st_dev, named.st_ino)):
            raise ValueError('UNSAFE_OR_REPLACED_JOURNAL')

    def _read(self):
        os.lseek(self._fd, 0, os.SEEK_SET)
        chunks = []
        while True:
            chunk = os.read(self._fd, 65536)
            if not chunk:
                return b''.join(chunks)
            chunks.append(chunk)

    @property
    def head(self):
        return self._rows[-1]['hash'] if self._rows else ZERO

    @property
    def receipts(self):
        return tuple(dict(row) for row in self._rows)

    def _body(self, page, stamp):
        if self._rows and stamp < datetime.fromisoformat(self._rows[-1]['recorded_at']):
            raise ValueError('NONMONOTONIC_CLOCK')
        row = dict(sequence=len(self._rows) + 1, previous_hash=self.head,
                   source=SOURCE, schema=SCHEMA, recorded_at=stamp.isoformat(),
                   page_hash=page_digest(page), record_count=len(page.records))
        row['receipt_id'] = _hash(row)
        row['hash'] = _hash(row)
        return row

    def record_synthetic(self, page, *, synthetic_recorded_at, evidence=None,
                         purpose=Purpose.PRIVATE):
        stamp = utc(synthetic_recorded_at)
        if type(page) is not Page or stamp.year != 2040 or stamp < page.recorded_at:
            raise ValueError('SYNTHETIC_NONBACKDATED_PAGE_REQUIRED')
        if not evaluate(evidence, at=stamp, purpose=purpose, scope=Scope.STORAGE).allowed:
            raise PermissionError('HOLD_STORAGE_RIGHTS_UNVERIFIED')
        if self._fd is None and self._name is not None:
            raise ValueError('JOURNAL_CLOSED')
        if self._fd is None:
            row = self._body(page, stamp)
            self._rows.append(row)
        else:
            with self._locked():
                self._check_file()
                disk = _verify(self._read())
                if disk != self._rows:
                    raise ValueError('JOURNAL_CHANGED_RELOAD_REQUIRED')
                row = self._body(page, stamp)
                encoded = (_json(row) + '\n').encode('ascii')
                if os.write(self._fd, encoded) != len(encoded):
                    raise OSError('PARTIAL_APPEND_RELOAD_REQUIRED')
                os.fsync(self._fd)
                self._rows.append(row)
        return dict(row)

    def record_local(self, page, *, evidence=None):
        # Future real entrypoints must acquire local UTC time, never accept a
        # caller-provided historic timestamp. This remains fake-page-only and
        # fails closed outside synthetic 2040; it is not a live ingestion path.
        return self.record_synthetic(page, synthetic_recorded_at=datetime.now(timezone.utc),
                                     evidence=evidence)

    def close(self):
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None
        if self._parent is not None:
            os.close(self._parent)
            self._parent = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
