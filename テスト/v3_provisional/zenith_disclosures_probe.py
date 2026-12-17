"""Private, bounded one-attempt disclosures probe. Import/default CLI perform no IO."""
import argparse
from datetime import date, datetime, timedelta, timezone
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import urllib.request

from zenith_source_client import KEY_PATH, _metadata, _read_key, _opener, _headers
from zenith_disclosures_schema import SCHEMA_STATES, documented_field_schema

BASE_URL = 'https://api.zenithcode.net/stable/disclosures'
ROW_KEY_PATH = KEY_PATH.with_name('row_hmac_key')
ROOT = Path(__file__).parents[2] / 'local_results'
DEFAULT_DAY = '2026-10-23'
_DEFAULT_DAY = object()
MAX_RESPONSE = 256 * 1024
MAX_RECEIPT = 8 * 1024
MARKER = b'SPENT_ATTEMPT\nNOT_FOR_EXTERNAL_AI\nLIVE_FORECAST_NO_GO\n'
TIMEOUT = 8
JST = timezone(timedelta(hours=9))
POLICY = {'external_ai': 'NOT_FOR_EXTERNAL_AI', 'live_forecast': 'LIVE_FORECAST_NO_GO'}


def _now():
    return datetime.now(timezone.utc)


def _utc(clock):
    value = clock()
    if type(value) is not datetime or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError('CLOCK_REJECTED')
    return value.astimezone(timezone.utc)


def _validate(day, limit, clock):
    if type(day) is not str or not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', day):
        raise ValueError('BOUNDS_REJECTED')
    target = date.fromisoformat(day)
    today = _utc(clock).astimezone(JST).date()
    if not 0 <= (today - target).days <= 7 or type(limit) is not int or not 1 <= limit <= 5:
        raise ValueError('BOUNDS_REJECTED')
    return BASE_URL + '?from=' + day + '&to=' + day + '&limit=' + str(limit)


def _result(status, **metadata):
    return dict(POLICY, status=status, coverage='UNKNOWN',
                historical_first_seen='UNVERIFIABLE', absence_inferred=False,
                pit_at_2100=False, **metadata)


def _reject_json_constant(_):
    raise ValueError('JSON_REJECTED')


def _unique_json_pairs(pairs):
    """Reject ambiguous duplicate keys at every nesting depth."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('JSON_DUPLICATE_KEY')
        result[key] = value
    return result


def _sample_saturation(count, limit):
    """Sample-size evidence only: never establishes exhaustive coverage."""
    if type(count) is not int or type(limit) is not int or not 0 <= count <= limit:
        raise ValueError('INVALID_SAMPLE')
    if count == 0:
        return 'EMPTY_UNVERIFIED'
    if count == limit:
        return 'AT_LIMIT_POSSIBLE_TRUNCATION'
    return 'BELOW_LIMIT_UNVERIFIED'


def _window(clock, day, previous=None):
    """Local receipt window only; provider timestamps cannot satisfy this guard."""
    try:
        now = _utc(clock)
    except Exception:
        return None, _result('HOLD_CLOCK', received_before_lock=False)
    meta = dict(observed_utc=now.isoformat(timespec='microseconds'),
                received_before_lock=False)
    if previous is not None and now < previous:
        return now, _result('HOLD_CLOCK', **meta)
    local = now.astimezone(JST)
    if local.date().isoformat() != day or local.weekday() >= 5 or local.hour >= 21:
        return now, _result('HOLD_CUTOFF', **meta)
    return now, None


def _preflight(day, limit, forward_today, clock):
    started = _utc(clock)
    if forward_today:
        if day is not _DEFAULT_DAY:
            raise ValueError('MIXED_DATE')
        local = started.astimezone(JST)
        day = local.date().isoformat()
        if local.weekday() >= 5:
            raise ValueError('WEEKEND')
        _, hold = _window(lambda: started, day)
    else:
        day = DEFAULT_DAY if day is _DEFAULT_DAY else day
        hold = None
    return day, _validate(day, limit, lambda: started), started, hold


def _inspect(response, *, key, limit, clock, forward_day=None, not_before=None,
             row_key_bytes=None):
    """Raw bytes never leave this frame, including through the live callback."""
    if type(response.status) is not int or response.status != 200:
        return _result('HOLD_HTTP')
    body = response.read(MAX_RESPONSE + 1)
    try:
        if forward_day is not None:
            observed, hold = _window(clock, forward_day, not_before)
            if hold is not None:
                return hold
            meta = {'received_before_lock': True}
        else:
            observed = _utc(clock)
            meta = {}
        meta['observed_utc'] = observed.isoformat(timespec='microseconds')
        if type(body) is not bytes or len(body) > MAX_RESPONSE:
            return _result('HOLD_SIZE', **meta)
        media = [v for k, v in response.headers.items() if k.lower() == 'content-type']
        if (len(media) != 1 or type(media[0]) is not str
                or media[0].split(';', 1)[0].strip().lower() != 'application/json'):
            return _result('HOLD_MEDIA_TYPE', **meta)
        try:
            version, asof, quota = _headers(response.headers, key)
            if forward_day is not None:
                if type(row_key_bytes) is not bytes or len(row_key_bytes) != 32:
                    return _result('HOLD_ROW_METADATA', **meta)
                _headers(response.headers, row_key_bytes.hex())
        except Exception:
            return _result('HOLD_HEADERS', **meta)
        if type(quota) is not int or quota < 0:
            return _result('HOLD_QUOTA', **meta)
        # A source snapshot from the future cannot certify this receipt.
        try:
            if datetime.fromisoformat(asof.replace('Z', '+00:00')) > observed:
                return _result('HOLD_HEADERS', **meta)
        except Exception:
            return _result('HOLD_HEADERS', **meta)
        # X-Cache is an observation, never proof of completeness or freshness.
        cache_headers = [v for k, v in response.headers.items() if k.lower() == 'x-cache']
        if len(cache_headers) > 1 or (cache_headers and
                (type(cache_headers[0]) is not str or cache_headers[0] not in ('HIT', 'MISS'))):
            return _result('HOLD_HEADERS', **meta)
        # Unknown provider header formats never enter the receipt.
        meta.update(provider_data_version=version, provider_data_as_of=asof,
                    quota_remaining=quota,
                    cache_status=cache_headers[0] if cache_headers else 'UNKNOWN')
        try:
            container = json.loads(body, parse_constant=_reject_json_constant,
                                   object_pairs_hook=_unique_json_pairs)
        except Exception:
            return _result('HOLD_JSON', **meta)
        # No undocumented data/items/results wrapper inference.
        if type(container) is not list or any(type(row) is not dict for row in container):
            return _result('SCHEMA_UNKNOWN', **meta)
        if len(container) > limit:
            return _result('HOLD_BOUNDS', **meta)
        meta['documented_field_schema'] = documented_field_schema(container)['documented_field_schema']
        meta['sample_saturation'] = _sample_saturation(len(container), limit)
        if forward_day is not None and meta['documented_field_schema'] == 'VALIDATED_DOCUMENTED_FIELDS':
            try:
                # Private pseudonyms only, not anonymization or transfer permission.
                # Never retain a credential echoed into the opaque provider string.
                if any(key in row['announcedAt'] or row_key_bytes.hex() in row['announcedAt']
                       for row in container):
                    return _result('HOLD_ROW_METADATA', **meta)
                observations = [dict(
                    doc_hmac_sha256=hmac.new(row_key_bytes, ('zenith-doc-v1:' + row['docId']).encode('utf-8'),
                                            'sha256').hexdigest(),
                    symbol_hmac_sha256=hmac.new(row_key_bytes, ('zenith-symbol-v1:' + row['symbol']).encode('utf-8'),
                                               'sha256').hexdigest(),
                    provider_announced_at=row['announcedAt']) for row in container]
                key_id = hmac.new(row_key_bytes, b'zenith-row-key-id-v1', 'sha256').hexdigest()[:16]
                meta['forward_row_observations'] = sorted(
                    observations, key=lambda row: (row['doc_hmac_sha256'], row['symbol_hmac_sha256']))
                meta['row_hmac_key_id'] = key_id
            except Exception:
                return _result('HOLD_ROW_METADATA', **meta)
        return _result('VALIDATED_LIST_CONTAINER', opaque_count=len(container), **meta)
    finally:
        body = None


def _transport(request, *, timeout, key, limit, clock, forward_day=None, not_before=None,
               row_key_bytes=None):
    """One open; verified TLS, no proxies/redirects; returns only private metadata."""
    opener = _opener()
    if forward_day is not None:
        not_before, hold = _window(clock, forward_day, not_before)
        if hold is not None:
            return hold
    with opener.open(request, timeout=timeout) as response:
        return _inspect(response, key=key, limit=limit, clock=clock,
                        forward_day=forward_day, not_before=not_before, row_key_bytes=row_key_bytes)


def _private(fd):
    info = os.fstat(fd)
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise ValueError('PRIVATE_DIRECTORY_REQUIRED')


def _directory(root, *, create=True):
    """Walk all components with NOFOLLOW; existing root is an anchor, never chmod it."""
    root = Path(root)
    if not root.is_absolute() or '..' in root.parts:
        raise ValueError('ROOT_REJECTED')
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open('/', flags)
    try:
        for part in root.parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        if os.fstat(fd).st_uid != os.getuid():
            raise ValueError('ROOT_OWNER_REJECTED')
        if create:
            try:
                os.mkdir('zenith_disclosures_probe', 0o700, dir_fd=fd)
                os.fsync(fd)
            except FileExistsError:
                pass
        child = os.open('zenith_disclosures_probe', flags, dir_fd=fd)
        try:
            _private(child)
        except BaseException:
            os.close(child)
            raise
        return child
    finally:
        os.close(fd)


def _exists(fd, name):
    try:
        os.stat(name, dir_fd=fd, follow_symlinks=False)
        return True
    except FileNotFoundError:
        return False


def _has_receipt(fd, day):
    return any(_exists(fd, day + '_limit' + str(n) + '.json') for n in range(1, 6))


def _exclusive(fd, name):
    opened = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                     | os.O_CLOEXEC, 0o600, dir_fd=fd)
    try:
        os.fchmod(opened, 0o600)
        return opened
    except BaseException:
        os.close(opened)
        raise


def _write(fd, payload):
    with os.fdopen(fd, 'wb') as stream:
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())


def _mark(fd, day):
    # Day-wide lock deliberately also blocks a subsequent attempt at another limit.
    marker = _exclusive(fd, day + '.attempt')
    _write(marker, MARKER)
    os.fsync(fd)
    if not _exists(fd, day + '.attempt'):
        raise ValueError('ATTEMPT_MISSING')


def _save(fd, name, receipt):
    _private(fd)
    payload = json.dumps(receipt, sort_keys=True).encode('ascii')
    if len(payload) > MAX_RECEIPT:
        raise ValueError('RECEIPT_SIZE_REJECTED')
    temporary = '.' + name + '.' + secrets.token_hex(16) + '.tmp'
    try:
        _write(_exclusive(fd, temporary), payload)
        # Hard link publishes a fully fsynced file atomically without overwrite.
        os.link(temporary, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
        os.fsync(fd)
    finally:
        if _exists(fd, temporary):
            os.unlink(temporary, dir_fd=fd)
            os.fsync(fd)


def probe(*, execute_once=False, acknowledge_ten_tokens=False, day=_DEFAULT_DAY,
          limit=5, root=ROOT, key_path=KEY_PATH, transport=None, clock=_now,
          forward_today=False, row_key_path=ROW_KEY_PATH):
    """Path/clock/transport injection is for offline unit mocks only, never CLI."""
    try:
        day, url, started, hold = _preflight(day, limit, forward_today, clock)
    except Exception:
        return _result('HOLD_VALIDATION')
    if hold is not None:
        return hold
    if execute_once is not True or acknowledge_ten_tokens is not True:
        return _result('HOLD_ACKNOWLEDGEMENT')
    fd = None
    try:
        if forward_today:
            # Metadata only: no attempt, secret read or paid request without this key.
            _metadata(Path(row_key_path))
        fd = _directory(root)
        name = day + '_limit' + str(limit) + '.json'
        if _has_receipt(fd, day) or _exists(fd, day + '.attempt'):
            return _result('HOLD_ALREADY_ATTEMPTED')
        _mark(fd, day)
        if not _exists(fd, day + '.attempt'):
            return _result('HOLD_ATTEMPT')
        # A marker must remain even for key errors / charged but lost responses.
        row_key_bytes = None
        if forward_today:
            row_key = _read_key(Path(row_key_path))
            if type(row_key) is not str or not re.fullmatch(r'[0-9a-f]{64}', row_key):
                return _result('HOLD_PRE_REQUEST')
            row_key_bytes = bytes.fromhex(row_key)
        key = _read_key(Path(key_path))
        _private(fd)
        if not _exists(fd, day + '.attempt') or _has_receipt(fd, day):
            return _result('HOLD_ATTEMPT')
        request = urllib.request.Request(url, method='GET', headers={'x-api-key': key})
        forward = {}
        receipt = None
        if forward_today:
            dispatch, receipt = _window(clock, day, started)
            forward = dict(forward_day=day, not_before=dispatch, row_key_bytes=row_key_bytes)
        try:
            if receipt is None:
                receipt = (transport or _transport)(request, timeout=TIMEOUT, key=key,
                                                    limit=limit, clock=clock, **forward)
        except Exception:
            receipt = _result('HOLD_TRANSPORT')
        receipt.update(request_url=url, target_day=day, limit=limit, planned_tokens=10)
        try:
            _save(fd, name, receipt)
        except Exception:
            return _result('HOLD_WRITE_FAILED')
        return receipt
    except Exception:
        return _result('HOLD_PRE_REQUEST')
    finally:
        if fd is not None:
            os.close(fd)


def _audit_read(fd, name):
    # NONBLOCK prevents a substituted FIFO from hanging before fstat rejects it.
    opened = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
                     dir_fd=fd)
    try:
        before = os.fstat(opened)
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid()
                or stat.S_IMODE(before.st_mode) != 0o600 or before.st_nlink != 1
                or not 0 < before.st_size <= MAX_RECEIPT):
            raise ValueError('AUDIT_HOLD')
        payload = bytearray()
        while len(payload) < MAX_RECEIPT:
            chunk = os.read(opened, MAX_RECEIPT - len(payload))
            if not chunk:
                break
            payload.extend(chunk)
        after = os.fstat(opened)
        def signature(info):
            return (info.st_dev, info.st_ino, info.st_uid, info.st_mode, info.st_nlink,
                    info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        if (len(payload) != before.st_size or signature(before) != signature(after)
                or signature(after) != signature(os.stat(name, dir_fd=fd, follow_symlinks=False))):
            raise ValueError('AUDIT_HOLD')
        return bytes(payload)
    finally:
        os.close(opened)


def _audit_timestamp(value):
    if (type(value) is not str or not re.fullmatch(
            r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}'
            r'(?:\.[0-9]{1,6})?(?:Z|\+00:00)', value)):
        raise ValueError('AUDIT_HOLD')
    return datetime.fromisoformat(value.replace('Z', '+00:00'))


def _audit_metadata(payload, day, limit, clock):
    if len(payload) > MAX_RECEIPT:
        return False
    receipt = json.loads(payload.decode('utf-8'), object_pairs_hook=_unique_json_pairs,
                         parse_constant=_reject_json_constant)
    fixed = dict(POLICY, coverage='UNKNOWN', historical_first_seen='UNVERIFIABLE',
                 absence_inferred=False, pit_at_2100=False, target_day=day, limit=limit,
                 planned_tokens=10,
                 request_url=BASE_URL + '?from=' + day + '&to=' + day + '&limit=' + str(limit))
    required = set(fixed) | {'status', 'observed_utc', 'provider_data_version',
                             'provider_data_as_of', 'quota_remaining'}
    if type(receipt) is not dict:
        return False
    status = receipt.get('status')
    if status == 'VALIDATED_LIST_CONTAINER':
        required.add('opaque_count')
        count = receipt.get('opaque_count')
        if type(count) is not int or not 0 <= count <= limit:
            return False
    elif status != 'SCHEMA_UNKNOWN':
        return False
    # Legacy receipts have no cache_status; do not infer a cache MISS from absence.
    if not required <= receipt.keys() <= required | {
            'received_before_lock', 'cache_status', 'documented_field_schema',
            'sample_saturation', 'forward_row_observations', 'row_hmac_key_id'}:
        return False
    # Format/co-presence only: audit never reads secrets or authenticates HMACs.
    if ('forward_row_observations' in receipt) != ('row_hmac_key_id' in receipt):
        return False
    # The sample may be incomplete even when the provider returned fewer than limit.
    if 'sample_saturation' in receipt:
        if status != 'VALIDATED_LIST_CONTAINER':
            return False
        if (type(receipt['sample_saturation']) is not str or
                receipt['sample_saturation'] != _sample_saturation(receipt['opaque_count'], limit)):
            return False
    # Optional for legacy receipts; a field match never certifies coverage or PIT.
    if 'documented_field_schema' in receipt:
        schema = receipt['documented_field_schema']
        if type(schema) is not str or schema not in SCHEMA_STATES:
            return False
        if status != 'VALIDATED_LIST_CONTAINER' or (
                schema == 'VALIDATED_DOCUMENTED_FIELDS' and receipt['opaque_count'] == 0):
            return False
    cache_status = receipt.get('cache_status', 'UNKNOWN')
    if type(cache_status) is not str or cache_status not in ('UNKNOWN', 'HIT', 'MISS'):
        return False
    if any(type(receipt[k]) is not type(v) or receipt[k] != v for k, v in fixed.items()):
        return False
    version, quota = receipt['provider_data_version'], receipt['quota_remaining']
    if (type(version) is not str or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,63}', version)
            or type(quota) is not int or not 0 <= quota < 10**12):
        return False
    snapshot = _audit_timestamp(receipt['provider_data_as_of'])
    observed = _audit_timestamp(receipt['observed_utc'])
    local = observed.astimezone(JST)
    # A provider snapshot later than local receipt is a contradictory timeline.
    if snapshot > observed or local.date().isoformat() < day or observed > _utc(clock):
        return False
    before_lock = receipt.get('received_before_lock', False)
    if type(before_lock) is not bool:
        return False
    if 'forward_row_observations' in receipt:
        rows = receipt['forward_row_observations']
        key_id = receipt['row_hmac_key_id']
        if (status != 'VALIDATED_LIST_CONTAINER' or before_lock is not True
                or type(key_id) is not str or not re.fullmatch(r'[0-9a-f]{16}', key_id)
                or receipt.get('documented_field_schema') != 'VALIDATED_DOCUMENTED_FIELDS'
                or type(rows) is not list or not 1 <= len(rows) <= 5
                or len(rows) != receipt['opaque_count']):
            return False
        pairs = []
        for row in rows:
            if type(row) is not dict or row.keys() != {
                    'doc_hmac_sha256', 'symbol_hmac_sha256', 'provider_announced_at'}:
                return False
            for field in ('doc_hmac_sha256', 'symbol_hmac_sha256'):
                if type(row[field]) is not str or not re.fullmatch(r'[0-9a-f]{64}', row[field]):
                    return False
            announced = row['provider_announced_at']
            if type(announced) is not str or len(announced) > 256:
                return False
            pairs.append((row['doc_hmac_sha256'], row['symbol_hmac_sha256']))
        if pairs != sorted(pairs) or len(set(pairs)) != len(pairs):
            return False
    # Only local receipt timing: never provider first-seen or event-level PIT.
    return not before_lock or (local.date().isoformat() == day
                               and local.weekday() < 5 and local.hour < 21)


def audit_local(*, day=DEFAULT_DAY, limit=5, root=ROOT, clock=_now):
    """Read only bounded local metadata; return no receipt values. Test seams only."""
    try:
        if (type(day) is not str or not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', day)
                or type(limit) is not int or not 1 <= limit <= 5):
            return 'AUDIT_HOLD'
        date.fromisoformat(day)
        fd = _directory(root, create=False)
        try:
            if _audit_read(fd, day + '.attempt') != MARKER:
                return 'AUDIT_HOLD'
            payload = _audit_read(fd, day + '_limit' + str(limit) + '.json')
            valid = _audit_metadata(payload, day, limit, clock)
            _private(fd)
        finally:
            os.close(fd)
        if valid:
            return 'AUDIT_LOCAL_METADATA_ONLY_NO_PIT'
    except Exception:
        pass
    return 'AUDIT_HOLD'


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse normally echoes arbitrary arguments, which might contain secrets.
        raise ValueError('CLI_REJECTED')


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    auditing = any(arg.split('=', 1)[0] == '--audit-local' for arg in argv)
    parser = _Parser(description='Offline by default. Private one-day, limit<=5, 10-token probe.',
                     allow_abbrev=False, add_help=not auditing)
    parser.add_argument('--audit-local', action='store_true', help='read-only local metadata audit; no PIT')
    parser.add_argument('--execute-once', action='store_true')
    parser.add_argument('--acknowledge-ten-tokens', action='store_true')
    dates = parser.add_mutually_exclusive_group()
    dates.add_argument('--date', default=_DEFAULT_DAY, help='exact ISO day; default 2026-10-23')
    dates.add_argument('--forward-today', action='store_true', help='current JST weekday, before 21:00 only')
    parser.add_argument('--limit', type=int, default=5, help='1..5; default 5')
    try:
        args = parser.parse_args(argv)
        if args.audit_local:
            if args.execute_once or args.acknowledge_ten_tokens or args.forward_today:
                raise ValueError('CLI_REJECTED')
            status = audit_local(day=DEFAULT_DAY if args.date is _DEFAULT_DAY else args.date,
                                 limit=args.limit)
            print(status)
            return 0 if status == 'AUDIT_LOCAL_METADATA_ONLY_NO_PIT' else 1
        if not args.execute_once and not args.acknowledge_ten_tokens:
            _, _, _, hold = _preflight(args.date, args.limit, args.forward_today, _now)
            if hold is not None:
                raise ValueError('WINDOW_REJECTED')
            print('OFFLINE_ONLY')
            return 0
        receipt = probe(execute_once=args.execute_once,
                        acknowledge_ten_tokens=args.acknowledge_ten_tokens,
                        day=args.date, limit=args.limit, forward_today=args.forward_today)
        # Every valid container (including unknown schema) has identical CLI output.
        if receipt['status'] in ('VALIDATED_LIST_CONTAINER', 'SCHEMA_UNKNOWN'):
            print('RECEIPT_WRITTEN')
            return 0
    except Exception:
        pass
    print('AUDIT_HOLD' if auditing else 'PROBE_FAILED')
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
