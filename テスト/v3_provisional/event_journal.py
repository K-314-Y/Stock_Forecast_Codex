"""Synthetic-only, local corruption-check journal. No ingestion or PIT attestation."""
import contextlib
from datetime import date, datetime, timedelta, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import uuid

ZERO = '0' * 64
FLAGS = dict(article_rights=False, training_rights=False, pit_certified=False,
             authorization='TRAIN_NOT_AUTHORIZED')
COMMON = {'synthetic', 'synthetic_backfill'}
FIELDS = {
    'EVENT_META': set('edition_id event_id issuer_id source_id kind mapping_version_id published_at first_seen_at available_at state license_policy_id payload_sha256'.split()),
    'SOURCE_HEARTBEAT': set('source_id window_start window_end checked_at status event_count'.split()),
    'ISSUER_MAPPING_VERSION': set('mapping_version_id issuer_id symbol observed_at'.split()),
}
TIMES = {'EVENT_META': ('published_at', 'first_seen_at', 'available_at'),
         'SOURCE_HEARTBEAT': ('window_start', 'window_end', 'checked_at'),
         'ISSUER_MAPPING_VERSION': ('observed_at',)}
PREFIX = dict(edition_id='EDITION', event_id='EVENT', issuer_id='ISSUER',
              source_id='SRC', mapping_version_id='MAP', license_policy_id='LICENSE')


def require(ok, message):
    if not ok:
        raise ValueError(message)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'),
                      ensure_ascii=True, allow_nan=False).encode('ascii')


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def utc(value):
    require(type(value) is str and re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{6})?Z', value), 'UTC ISO timestamp required')
    return datetime.fromisoformat(value[:-1] + '+00:00')


def fake_id(value, prefix):
    require(type(value) is str and re.fullmatch(prefix + r'_FAKE(?:_[A-Z0-9]{1,24})?', value), 'synthetic ID required')


def validate(kind, payload, clock):
    require(type(kind) is str and kind in FIELDS, 'unknown record type')
    require(type(payload) is dict and set(payload) == FIELDS[kind] | COMMON, 'payload schema mismatch')
    require(payload['synthetic'] is True and type(payload['synthetic_backfill']) is bool, 'synthetic provenance required')
    for key in FIELDS[kind] & PREFIX.keys():
        fake_id(payload[key], PREFIX[key])
    times = [utc(payload[key]) for key in TIMES[kind]]
    require(times == sorted(times) and times[-1] <= clock, 'timestamp ordering')
    require(payload['synthetic_backfill'] or all(t == clock for t in times), 'explicit synthetic backfill required')
    if kind == 'EVENT_META':
        require(payload['kind'] in ('EARNINGS', 'CORRECTION', 'OTHER_SYNTHETIC'), 'invalid kind')
        require(payload['state'] in ('ACTIVE', 'CORRECTED', 'RETRACTED'), 'invalid state')
        require(type(payload['payload_sha256']) is str and re.fullmatch('[0-9a-f]{64}', payload['payload_sha256']), 'SHA256 required')
    elif kind == 'SOURCE_HEARTBEAT':
        require(times[0] < times[1], 'empty heartbeat interval')
        require(payload['status'] in ('OK', 'PARTIAL', 'FAILED'), 'invalid status')
        require(type(payload['event_count']) is int and 0 <= payload['event_count'] <= 10**9, 'invalid count')
    else:
        require(type(payload['symbol']) is str and re.fullmatch(r'SYN_FAKE_[A-Z0-9]{1,16}', payload['symbol']), 'synthetic symbol required')


class Journal:
    """All files are confined to root. POSIX local filesystem, cooperative writers only."""
    def __init__(self, root):
        self.root = Path(os.path.abspath(root))
        # Walk without following any symlink, including ancestor components.
        fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
        try:
            for index, part in enumerate(self.root.parts[1:]):
                last = index == len(self.root.parts) - 2
                if last:
                    try:
                        os.mkdir(part, 0o700, dir_fd=fd)
                    except FileExistsError:
                        pass
                nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = nxt
            self._root_check(fd)
            lock = os.open('.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=fd)
            try:
                self._file_check(lock)
            finally:
                os.close(lock)
        finally:
            os.close(fd)

    def _root_check(self, fd):
        s = os.fstat(fd)
        require(stat.S_ISDIR(s.st_mode) and s.st_uid == os.getuid() and stat.S_IMODE(s.st_mode) == 0o700, 'root owner/permissions')

    def _file_check(self, fd):
        s = os.fstat(fd)
        require(stat.S_ISREG(s.st_mode) and s.st_uid == os.getuid() and stat.S_IMODE(s.st_mode) == 0o600 and s.st_nlink == 1, 'file owner/permissions/hardlinks')

    @contextlib.contextmanager
    def _locked(self, write=False):
        fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
        try:
            for part in self.root.parts[1:]:
                nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = nxt
        except BaseException:
            os.close(fd)
            raise
        lock = None
        try:
            self._root_check(fd)
            lock = os.open('.lock', os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
            self._file_check(lock)
            fcntl.flock(lock, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
            self._file_check(lock)
            self._root_check(fd)
            # Detect a replaced lock inode after waiting.
            require(os.stat('.lock', dir_fd=fd, follow_symlinks=False).st_ino == os.fstat(lock).st_ino, 'lock replaced')
            yield fd
        finally:
            if lock is not None:
                os.close(lock)
            os.close(fd)

    def _read(self, fd, name):
        f = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        try:
            self._file_check(f)
            with os.fdopen(os.dup(f), 'rb') as stream:
                raw = stream.read(2_000_001)
            require(len(raw) <= 2_000_000, 'oversized file')
            value = json.loads(raw)
            require(raw == canonical(value), 'noncanonical or duplicate JSON fields')
            return value
        finally:
            os.close(f)

    def _scan(self, fd):
        names = sorted(os.listdir(fd))
        require(all(n == '.lock' or re.fullmatch(r'record_\d{6}\.json|snapshot_\d{8}\.json', n) for n in names), 'dirty orphan temp or unknown file')
        records, snapshots = [], []
        head, clock = ZERO, None
        editions, mappings = set(), set()
        for name in (n for n in names if n.startswith('record_')):
            seq = len(records) + 1
            require(name == f'record_{seq:06d}.json', 'sequence gap')
            e = self._read(fd, name)
            require(type(e) is dict and set(e) == {'seq', 'prev_hash', 'record_type', 'recorded_at', 'payload', 'record_hash'}, 'entry schema')
            require(type(e['seq']) is int and e['seq'] == seq and e['prev_hash'] == head, 'chain mismatch')
            body = {k: v for k, v in e.items() if k != 'record_hash'}
            require(e['record_hash'] == digest(body), 'record hash mismatch')
            now = utc(e['recorded_at'])
            require(clock is None or now >= clock, 'clock backdating')
            validate(e['record_type'], e['payload'], now)
            p = e['payload']
            for key, seen in (('edition_id', editions), ('mapping_version_id', mappings)):
                if key in p and (key == 'edition_id' or e['record_type'] == 'ISSUER_MAPPING_VERSION'):
                    require(p[key] not in seen, 'duplicate ' + key)
                    seen.add(p[key])
            records.append(e)
            head, clock = e['record_hash'], now
        for name in (n for n in names if n.startswith('snapshot_')):
            snapshots.append((name, self._read(fd, name)))
        return records, snapshots

    def _atomic(self, fd, name, value):
        temp = '.tmp_' + uuid.uuid4().hex
        f = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=fd)
        # On failure deliberately leave the temp: next operation must stop for review.
        with os.fdopen(f, 'wb') as stream:
            stream.write(canonical(value))
            stream.flush()
            os.fsync(stream.fileno())
        # Detect deterministic post-fsync corruption before publishing.
        # This is a local accident check, NOT protection against the same UID.
        probe = os.open(temp, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
        try:
            self._file_check(probe)
            with os.fdopen(os.dup(probe), 'rb') as source:
                require(source.read(2_000_001) == canonical(value),
                        'temporary file content changed')
        finally:
            os.close(probe)
        os.link(temp, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
        os.unlink(temp, dir_fd=fd)
        os.fsync(fd)
        require(self._read(fd, name) == value, 'published file content changed')

    def _snapshots_check(self, records, snapshots):
        previous_seq = 0
        previous_capture = None
        for name, snap in snapshots:
            require(type(snap) is dict and set(snap) == {'day', 'asof', 'captured_at', 'head_seq', 'head_hash', 'required_sources', 'source_status', 'unknown_sources', 'coverage_state', 'eligible_event_count', 'snapshot_hash', 'clock_source'} | set(FLAGS), 'snapshot schema')
            require(type(snap['head_seq']) is int and 0 <= snap['head_seq'] <= len(records), 'snapshot prefix missing')
            require(type(snap['eligible_event_count']) is int, 'snapshot count type')
            capture = utc(snap['captured_at'])
            require(snap['head_seq'] >= previous_seq and (previous_capture is None or capture >= previous_capture), 'snapshot chronology')
            require(all(utc(e['recorded_at']) >= capture for e in records[snap['head_seq']:]), 'clock backdating after snapshot')
            previous_seq, previous_capture = snap['head_seq'], capture
            require(all(type(snap[k]) is type(v) for k, v in FLAGS.items()), 'snapshot flags type')
            expected = self._snapshot(snap['day'], snap['required_sources'], snap['captured_at'], records[:snap['head_seq']])
            require(name == 'snapshot_' + snap['day'].replace('-', '') + '.json' and snap == expected, 'snapshot mismatch')
            require(snap['head_seq'] <= len(records), 'snapshot prefix missing')

    def verify(self):
        with self._locked() as fd:
            records, snapshots = self._scan(fd)
            self._snapshots_check(records, snapshots)
            return dict(head_seq=len(records), head_hash=records[-1]['record_hash'] if records else ZERO)

    def append(self, record_type, payload, now_utc):
        now = utc(now_utc)
        validate(record_type, payload, now)
        # Copy only the validated limited schema; caller mutation cannot alter serialization.
        payload = dict(payload)
        with self._locked(True) as fd:
            records, snapshots = self._scan(fd)
            self._snapshots_check(records, snapshots)
            clocks = [utc(e['recorded_at']) for e in records] + [utc(s['captured_at']) for _, s in snapshots]
            require(not clocks or now >= max(clocks), 'clock backdating')
            if record_type in ('EVENT_META', 'ISSUER_MAPPING_VERSION'):
                key = 'edition_id' if record_type == 'EVENT_META' else 'mapping_version_id'
                require(not any(e['record_type'] == record_type and e['payload'][key] == payload[key] for e in records), 'duplicate ' + key)
            seq = len(records) + 1
            require(seq <= 999999, 'sequence exhausted')
            entry = dict(seq=seq, prev_hash=records[-1]['record_hash'] if records else ZERO,
                         record_type=record_type, payload=payload, recorded_at=now_utc)
            entry['record_hash'] = digest(entry)
            self._atomic(fd, f'record_{seq:06d}.json', entry)
            return entry

    def _snapshot(self, day, sources, captured, records):
        require(type(day) is str and date.fromisoformat(day).isoformat() == day, 'ISO day required')
        cutoff = utc(day + 'T12:00:00Z')
        require(cutoff <= utc(captured) <= cutoff + timedelta(seconds=60), 'snapshot capture outside cutoff grace')
        require(type(sources) is list and sources and sources == sorted(set(sources)), 'explicit sorted unique sources required')
        for source in sources:
            fake_id(source, 'SRC')
        require(all(utc(e['recorded_at']) <= utc(captured) for e in records), 'snapshot clock backdating')
        start = cutoff - timedelta(hours=5, minutes=30)
        status = {}
        for source in sources:
            windows = [e['payload'] for e in records if e['record_type'] == 'SOURCE_HEARTBEAT' and e['payload']['source_id'] == source and utc(e['recorded_at']) <= cutoff and utc(e['payload']['checked_at']) <= cutoff]
            overlap = [p for p in windows if utc(p['window_start']) < cutoff and utc(p['window_end']) > start]
            bad = {p['status'] for p in overlap} & {'PARTIAL', 'FAILED'}
            full_ok = [p for p in overlap if p['status'] == 'OK'
                       and utc(p['window_start']) <= start
                       and utc(p['window_end']) >= cutoff]
            actual_count = sum(1 for e in records if
                               e['record_type'] == 'EVENT_META'
                               and e['payload']['source_id'] == source
                               and start <= utc(e['recorded_at']) < cutoff)
            mismatch = any(p['event_count'] != actual_count for p in full_ok)
            status[source] = (
                'FAILED' if 'FAILED' in bad else
                'PARTIAL' if 'PARTIAL' in bad else
                'COUNT_MISMATCH' if mismatch else
                'OK' if full_ok else 'UNKNOWN'
            )
        unknown = sorted({e['payload']['source_id'] for e in records if 'source_id' in e['payload'] and utc(e['recorded_at']) <= cutoff} - set(sources))
        count = sum(1 for e in records if e['record_type'] == 'EVENT_META' and status.get(e['payload']['source_id']) == 'OK' and all(utc(t) < cutoff for t in [e['recorded_at']] + [e['payload'][k] for k in TIMES['EVENT_META']]))
        snap = dict(day=day, asof=day + 'T12:00:00Z', captured_at=captured,
                    head_seq=len(records), head_hash=records[-1]['record_hash'] if records else ZERO,
                    required_sources=list(sources), source_status=status, unknown_sources=unknown,
                    coverage_state='READY' if not unknown and all(v == 'OK' for v in status.values()) else 'HALTED_MISSING_COVERAGE',
                    eligible_event_count=count,
                    clock_source='SYNTHETIC_INJECTED_UNTRUSTED', **FLAGS)
        snap['snapshot_hash'] = digest(snap)
        return snap

    def freeze(self, day, required_sources, now_utc):
        with self._locked(True) as fd:
            records, snapshots = self._scan(fd)
            self._snapshots_check(records, snapshots)
            require(not snapshots or day > max(s['day'] for _, s in snapshots), 'repeated or backward snapshot')
            require(not snapshots or utc(now_utc) >= max(utc(s['captured_at']) for _, s in snapshots), 'clock backdating')
            snap = self._snapshot(day, required_sources, now_utc, records)
            self._atomic(fd, 'snapshot_' + day.replace('-', '') + '.json', snap)
            return snap

    def verify_snapshot(self, day):
        with self._locked() as fd:
            records, snapshots = self._scan(fd)
            self._snapshots_check(records, snapshots)
            matches = [s for _, s in snapshots if s['day'] == day]
            require(len(matches) == 1, 'snapshot missing')
            return matches[0]
