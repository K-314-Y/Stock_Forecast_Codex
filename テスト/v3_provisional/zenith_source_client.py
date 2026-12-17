"""One-shot usage metadata only. Import performs no IO; default CLI never reads key."""
import argparse
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import ssl
import stat
import urllib.request

URL = "https://api.zenithcode.net/stable/usage"
KEY_PATH = Path.home() / '.config' / 'zenith-code' / 'api_key'
MAX_RESPONSE = 256 * 1024
TIMEOUT = 8


@dataclass(frozen=True)
class UsageResult:
    status: str
    outcome: str = 'HOLD'
    attempted_requests: int = 0
    planned_tokens: int = 1
    quota_remaining: int | None = None
    provider_data_version: str | None = None
    provider_data_as_of: str | None = None
    observed_utc: str | None = None
    coverage: str = 'UNKNOWN'


def _metadata(path):
    parent = path.parent.lstat()
    key = path.lstat()
    if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid()
            or stat.S_IMODE(parent.st_mode) != 0o700
            or not stat.S_ISREG(key.st_mode) or key.st_uid != os.getuid()
            or stat.S_IMODE(key.st_mode) != 0o600):
        raise ValueError('KEY_METADATA_REJECTED')
    return parent, key


def offline_status(*, key_path=KEY_PATH):
    """Only lstat metadata; no open, read, environment access or network."""
    try:
        _metadata(Path(key_path))
        return UsageResult('OFFLINE_KEY_METADATA_OK')
    except Exception:
        return UsageResult('OFFLINE_KEY_METADATA_UNAVAILABLE')


def _same(a, b):
    return (a.st_dev, a.st_ino, a.st_uid, a.st_mode) == (b.st_dev, b.st_ino, b.st_uid, b.st_mode)


def _read_key(path):
    parent, before = _metadata(path)
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
    directory = os.open(path.parent, flags | os.O_DIRECTORY)
    try:
        if not _same(parent, os.fstat(directory)):
            raise ValueError('KEY_REJECTED')
        fd = os.open(path.name, flags | os.O_NONBLOCK, dir_fd=directory)
        try:
            if not _same(before, os.fstat(fd)):
                raise ValueError('KEY_REJECTED')
            raw = os.read(fd, 4097)
            if not _same(before, os.fstat(fd)) or not _same(before, path.lstat()):
                raise ValueError('KEY_REJECTED')
        finally:
            os.close(fd)
    finally:
        os.close(directory)
    if not 1 <= len(raw) <= 4096 or any(c < 33 or c > 126 for c in raw):
        raise ValueError('KEY_REJECTED')
    return raw.decode('ascii')


class BlockRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError('REDIRECT_REJECTED')


def _opener():
    context = ssl.create_default_context()
    context.check_hostname = True
    context.verify_mode = ssl.CERT_REQUIRED
    return urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                      urllib.request.HTTPSHandler(context=context),
                                      BlockRedirects())


def _transport(request, *, timeout):
    # Fixed hostname and verified TLS; redirects are rejected before another request.
    with _opener().open(request, timeout=timeout) as response:
        return response.status, response.headers, response.read(MAX_RESPONSE + 1)


def _headers(headers, key):
    allowed = ('x-data-version', 'x-data-as-of', 'x-monthly-quota-limit',
               'x-monthly-quota-remaining', 'x-ratelimit-remaining', 'x-cache')
    values = {}
    for name, value in headers.items():
        if type(name) is not str or type(value) is not str:
            raise ValueError('HEADERS_REJECTED')
        name = name.lower()
        if name not in allowed:
            continue
        if name in values or key in value or len(value) > 80:
            raise ValueError('HEADERS_REJECTED')
        values[name] = value
    version = values.get('x-data-version', '')
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,63}', version):
        raise ValueError('HEADERS_REJECTED')
    asof = values.get('x-data-as-of', '')
    if not re.fullmatch(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|\+00:00)', asof):
        raise ValueError('HEADERS_REJECTED')
    datetime.fromisoformat(asof.replace('Z', '+00:00'))
    for name in allowed[2:5]:
        if name in values and not re.fullmatch(r'[0-9]{1,12}', values[name]):
            raise ValueError('HEADERS_REJECTED')
    if 'x-cache' in values and values['x-cache'].upper() not in ('HIT', 'MISS', 'BYPASS', 'STALE', 'UNKNOWN'):
        raise ValueError('HEADERS_REJECTED')
    remaining = values.get('x-monthly-quota-remaining')
    if remaining is not None and 'x-monthly-quota-limit' in values:
        if int(remaining) > int(values['x-monthly-quota-limit']):
            raise ValueError('HEADERS_REJECTED')
    return version, asof, int(remaining) if remaining is not None else None


def check_usage(*, execute_usage=False, acknowledge_one_token=False,
                key_path=KEY_PATH, transport=None):
    """Injected path/transport are Python test seams, never CLI URL/key options."""
    if execute_usage is not True or acknowledge_one_token is not True:
        return UsageResult('EXPLICIT_DOUBLE_ACK_REQUIRED')
    attempted = 0
    try:
        key = _read_key(Path(key_path))
        request = urllib.request.Request(URL, headers={'x-api-key': key}, method='GET')
        attempted = 1
        status, headers, body = (transport or _transport)(request, timeout=TIMEOUT)
        observed = datetime.now(timezone.utc).isoformat()
        if type(status) is not int or status != 200 or type(body) is not bytes or len(body) > MAX_RESPONSE:
            raise ValueError('RESPONSE_REJECTED')
        version, asof, quota = _headers(headers, key)
        return UsageResult('USAGE_METADATA_OBSERVED', 'AUTHENTICATED_METADATA_ONLY',
                           1, 1, quota, version, asof, observed)
    except Exception:
        return UsageResult('USAGE_CHECK_FAILED', attempted_requests=attempted,
                           observed_utc=datetime.now(timezone.utc).isoformat() if attempted else None)


def main(argv=None):
    parser = argparse.ArgumentParser(description='Offline by default; manual one-shot usage check.')
    parser.add_argument('--execute-usage', action='store_true')
    parser.add_argument('--acknowledge-one-token', action='store_true')
    args = parser.parse_args(argv)
    if not args.execute_usage and not args.acknowledge_one_token:
        result = offline_status()
    else:
        result = check_usage(execute_usage=args.execute_usage,
                             acknowledge_one_token=args.acknowledge_one_token)
    print(json.dumps(asdict(result), sort_keys=True))
    return 0 if result.status in ('OFFLINE_KEY_METADATA_OK', 'USAGE_METADATA_OBSERVED') else 1


if __name__ == '__main__':
    raise SystemExit(main())
