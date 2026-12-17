"""Manual local input only. Full JSON bytes are parsed; math sees pre-cutoff bars only."""
from dataclasses import dataclass
from datetime import date
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat

ROOT = Path(__file__).absolute().parents[2] / 'research/small_mvp/local_results'
CUTOFF = date(2026, 3, 31)
START, END = date(2024, 8, 1), date(2026, 7, 31)
MAX_BYTES = 8 * 1024 * 1024
FLAGS = ('rights_verified', 'pit_verified', 'forward_eligible', 'live_forward_eligible')
FIELDS = {'Code', 'Date', 'O', 'H', 'L', 'C', 'Vo', 'AdjFactor', 'ExRT'}
SOURCE = 'private_jquants'


class PrivateStop(ValueError):
    """A fixed, non-sensitive message is the only public error."""


def stop():
    raise PrivateStop('PRIVATE_EXPERIMENT_STOP') from None


@dataclass(frozen=True)
class MarketBar:
    symbol: str
    session: date
    open: float
    high: float
    low: float
    close: float
    volume: int
    source: str = SOURCE


def directory(path, *, private_from=None):
    """Pin every path component, rejecting symlinks including ancestors."""
    path = Path(path)
    if not path.is_absolute() or '..' in path.parts:
        stop()
    fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
    current = Path('/')
    try:
        for part in path.parts[1:]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
            current /= part
            if private_from is not None and current.is_relative_to(private_from):
                info = os.fstat(fd)
                if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
                    stop()
        return fd
    except Exception:
        os.close(fd)
        raise


def _path(value, root):
    p = Path(value)
    if not p.is_absolute() or '..' in p.parts or not p.is_relative_to(root) or p == root:
        stop()
    return p


def _read(root, path):
    path = _path(path, root)
    parent = directory(path.parent, private_from=root)
    try:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600
                    or not 0 < info.st_size <= MAX_BYTES):
                stop()
            with os.fdopen(fd, 'rb', closefd=False) as stream:
                content = stream.read(MAX_BYTES + 1)
            after = os.fstat(fd)
            if (len(content) != info.st_size or len(content) > MAX_BYTES
                    or (info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                    != (after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
                stop()
        finally:
            os.close(fd)
    finally:
        os.close(parent)
    # Parsing necessarily touches the whole file, including holdout JSON tokens.
    # Duplicate keys fail closed; values in holdout dictionaries are never inspected.
    def unique(items):
        result = {}
        for key, value in items:
            if key in result:
                stop()
            result[key] = value
        return result
    def reject_nonstandard_constant(_):
        stop()

    def parse_finite_float(token):
        value = float(token)
        if not math.isfinite(value):
            stop()
        return value

    return json.loads(content, object_pairs_hook=unique,
                      parse_constant=reject_nonstandard_constant,
                      parse_float=parse_finite_float), hashlib.sha256(content).hexdigest()


def _day(value):
    if type(value) is not str or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
        stop()
    return date.fromisoformat(value)


def _calendar(values):
    if type(values) is not list or not values or len(values) > 731:
        stop()
    days = [_day(v) for v in values]
    if days != sorted(set(days)) or days[0] != START or days[-1] != END or CUTOFF not in days:
        stop()
    return days


def _number(value):
    if type(value) not in (str, int, float) or len(str(value)) > 64:
        stop()
    number = float(value)
    if not math.isfinite(number) or abs(number) > 1e15:
        stop()
    return number


def _slice(rows, code, sessions):
    if type(rows) is not list or not rows or len(rows) > 731:
        stop()
    bars, dates = [], []
    for row in rows:
        if not isinstance(row, dict):
            stop()
        day = _day(row['Date'])
        dates.append(day)
        if day > CUTOFF:
            continue  # No keys/Code/price/label access after this gate.
        if set(row) != FIELDS or row['Code'] != code:
            stop()
        o, h, l, c = (_number(row[k]) for k in ('O', 'H', 'L', 'C'))
        volume = _number(row['Vo'])
        if (min(o, h, l, c) <= 0 or l > min(o, c) or h < max(o, c) or l > h
                or volume < 0 or not volume.is_integer() or _number(row['AdjFactor']) != 1
                or row['ExRT'] is not None):
            stop()
        if bars and any(abs(p / bars[-1].close - 1) >= .25 for p in (o, c)):
            stop()  # Review STOP; never infer a split from a gap.
        bars.append(MarketBar(code, day, o, h, l, c, int(volume)))
    if dates != sessions or [b.session for b in bars] != [s for s in sessions if s <= CUTOFF]:
        stop()
    return bars


def load_private(inputs, calendar_path, trusted_hashes, *, root_dir=None):
    """Explicit 10 raw/4 manifest paths; external digests for manifests/calendar.

    root_dir is a test seam, not a CLI option. No filesystem discovery occurs.
    Calendar JSON is an independently supplied official session list of ISO dates.
    A digest proves bytes only, never official authenticity or PIT/usage rights.
    """
    try:
        root = Path(ROOT if root_dir is None else root_dir)
        if not root.is_absolute() or '..' in root.parts:
            stop()
        if len(inputs) != 10:
            stop()
        calendar_path = _path(calendar_path, root)
        calendar, digest = _read(root, calendar_path)
        if trusted_hashes.get(str(calendar_path)) != digest:
            stop()
        # Real preserved calendar is an evidence envelope, not a bare list.
        # Keeping bare-list support permits offline synthetic fixtures.
        if type(calendar) is dict:
            if (calendar.get('source') != 'JQUANTS_OFFICIAL_CALENDAR_V2'
                    or calendar.get('candidate_only') is not True
                    or calendar.get('pit_verified') is not False
                    or calendar.get('start') != START.isoformat()
                    or calendar.get('end') != END.isoformat()):
                stop()
            sessions = _calendar(calendar.get('sessions'))
        else:
            sessions = _calendar(calendar)
        manifests, paths, codes, bars = {}, set(), set(), []
        for manifest_value, raw_value in inputs:
            manifest_path, raw_path = _path(manifest_value, root), _path(raw_value, root)
            if (manifest_path.name != 'manifest.json' or manifest_path.parent != raw_path.parent
                    or not re.fullmatch(r'[0-9]{5}\.json', raw_path.name)
                    or raw_path in paths or raw_path.stem in codes):
                stop()
            paths.add(raw_path)
            codes.add(raw_path.stem)
            if manifest_path not in manifests:
                manifest, digest = _read(root, manifest_path)
                if trusted_hashes.get(str(manifest_path)) != digest:
                    stop()
                if (type(manifest) is not dict or any(manifest.get(f) is not False for f in FLAGS)
                        or manifest.get('status') != 'COMPLETE' or 'available_at' not in manifest
                        or manifest['available_at'] is not None
                        or _day(manifest['start']) != START or _day(manifest['end']) != END
                        or _calendar(manifest['expected_sessions']) != sessions):
                    stop()
                files = manifest['files']
                if (type(files) is not dict or not files or any(
                        not re.fullmatch(r'[0-9]{5}\.json', k) or type(v) is not str
                        or not re.fullmatch('[0-9a-f]{64}', v) for k, v in files.items())):
                    stop()
                manifests[manifest_path] = manifest
            rows, digest = _read(root, raw_path)
            if manifests[manifest_path]['files'].get(raw_path.name) != digest:
                stop()
            bars.extend(_slice(rows, raw_path.stem, sessions))
        if len(manifests) != 4:
            stop()
        # Every manifest-declared raw must be explicitly supplied, never discovered.
        for path, manifest in manifests.items():
            if set(manifest['files']) != {p.name for p in paths if p.parent == path.parent}:
                stop()
        return bars
    except Exception:
        stop()
