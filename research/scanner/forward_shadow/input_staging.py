"""Raw CSV transport/staging only. No Scanner, provider, or Official imports.

Python >= 3.10, standard library only; callable from Windows PowerShell/Linux.
A VALID receipt means transport/schema validation, never Scanner eligibility.
"""
import argparse
import csv
import hashlib
import io
import json
import os
import platform
import re
import shlex
import socket
import stat
import subprocess
import sys
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path, PurePosixPath

SCHEMA = 'forward-raw-package-v1'
MODULE = 'research.scanner.forward_shadow.input_staging'
INPUTS = Path(__file__).resolve().parent / 'inputs'
FIXTURE = Path(__file__).resolve().parents[3] / 'tests/fixtures/forward_input/raw_ohlcv_2026-10-16.csv'
JST = timezone(timedelta(hours=9))
REQUIRED = ('Code', 'Date', 'Open', 'High', 'Low', 'Close', 'Volume')
OPTIONAL = ('TradingValue', 'Source')
STATUSES = {'GENERATED', 'TRANSFER_FAILED', 'TRANSFERRED'}
MANIFEST_FIELDS = {
    'schema_version', 'source', 'target_session', 'source_session', 'created_at_jst',
    'created_at_utc', 'row_count', 'csv_filename', 'csv_sha256', 'transfer_status',
    'producer_host', 'producer_os', 'data_kind',
}
RECEIPT_FIELDS = {
    'schema_version', 'status', 'target_session', 'source_session', 'csv_sha256',
    'manifest_sha256', 'validated_at_jst', 'validated_at_utc', 'data_kind',
}


class InvalidPackage(ValueError):
    def __init__(self, reason, status='INVALID'):
        super().__init__(reason)
        self.reason, self.status = reason, status


def require(condition, reason, status='INVALID'):
    if not condition:
        raise InvalidPackage(reason, status)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2,
                       allow_nan=False) + '\n').encode('utf-8')


def timestamps():
    now = datetime.now(timezone.utc)
    return dict(created_at_jst=now.astimezone(JST).isoformat(),
                created_at_utc=now.isoformat().replace('+00:00', 'Z'))


def check_times(jst, utc):
    try:
        a = datetime.fromisoformat(jst)
        b = datetime.fromisoformat(utc.replace('Z', '+00:00'))
        require(a.utcoffset() == timedelta(hours=9) and b.utcoffset() == timedelta(0)
                and a == b, 'TIMESTAMP_MUST_BE_MATCHING_AWARE_JST_UTC')
    except (TypeError, ValueError, AttributeError):
        raise InvalidPackage('TIMESTAMP_MUST_BE_MATCHING_AWARE_JST_UTC') from None


def session(value):
    require(isinstance(value, str) and bool(re.fullmatch(r'\d{4}-\d{2}-\d{2}', value)),
            'SESSION_FORMAT')
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise InvalidPackage('SESSION_FORMAT') from None


def safe_path(path):
    """Reject existing symlink components rather than following them into data dirs."""
    path = Path(os.path.abspath(path))
    for p in reversed((path, *path.parents)):
        require(not p.is_symlink(), 'SYMLINK_PATH_REJECTED')
    return path


def directory(path):
    path = safe_path(path)
    path.mkdir(parents=True, exist_ok=True)
    return path


def read_file(path):
    path = safe_path(path)
    require(path.is_file() and stat.S_ISREG(path.stat().st_mode), 'MISSING_FILE')
    data = path.read_bytes()
    require(bool(data), 'EMPTY_FILE')
    return data


def write_new(path, data):
    """Create only. A partial write never produces a VALID receipt."""
    path = safe_path(path)
    with path.open('xb') as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


def sync_dir(path):
    if os.name != 'nt':
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def atomic_new(path, data):
    """Publish a completed file with exclusive hard link (Linux receipt)."""
    temp = path.parent / ('.pending-' + uuid.uuid4().hex)
    try:
        write_new(temp, data)
        os.link(temp, path)
        sync_dir(path.parent)
    finally:
        temp.unlink(missing_ok=True)


def load_json(data):
    def pairs(items):
        result = {}
        for k, v in items:
            require(k not in result, 'DUPLICATE_JSON_KEY')
            result[k] = v
        return result
    try:
        value = json.loads(data.decode('utf-8'), object_pairs_hook=pairs)
    except (UnicodeError, ValueError):
        raise InvalidPackage('INVALID_JSON') from None
    require(isinstance(value, dict), 'JSON_OBJECT_REQUIRED')
    return value


def numeric(value):
    try:
        result = Decimal(value)
        require(result.is_finite(), 'NONFINITE_NUMBER')
        return result
    except (InvalidOperation, TypeError, ValueError):
        raise InvalidPackage('INVALID_NUMERIC') from None


def csv_rows(data, source_session, source, kind):
    try:
        reader = csv.DictReader(io.StringIO(data.decode('utf-8-sig'), newline=''), strict=True)
        fields = reader.fieldnames or []
        require(len(fields) == len(set(fields)), 'DUPLICATE_COLUMN')
        require(set(REQUIRED) <= set(fields), 'MISSING_REQUIRED_COLUMN')
        require(set(fields) <= set(REQUIRED + OPTIONAL), 'UNKNOWN_COLUMN')
        seen = set()
        for row in reader:
            require(None not in row and all(row[k] is not None and row[k].strip() for k in REQUIRED)
                    and all(v is not None for v in row.values()), 'EMPTY_OR_MALFORMED_ROW')
            code = row['Code']
            require(bool(re.fullmatch(r'[0-9A-Z]{4,5}', code)), 'CODE_FORMAT')
            require(code not in seen, 'DUPLICATE_CODE')
            seen.add(code)
            require(row['Date'] == source_session, 'DATE_MISMATCH')
            values = {k: numeric(row[k]) for k in ('Open', 'High', 'Low', 'Close', 'Volume')}
            require(values['Volume'] >= 0, 'NEGATIVE_VOLUME')
            require(values['High'] >= values['Low'], 'HIGH_BELOW_LOW')
            if row.get('TradingValue', '').strip():
                require(numeric(row['TradingValue']) >= 0, 'NEGATIVE_TRADING_VALUE')
            if row.get('Source', '').strip():
                require(row['Source'] == source, 'SOURCE_MISMATCH')
            if kind == 'RAW':
                require(source != 'SYNTHETIC_TEST_ONLY', 'FIXTURE_CANNOT_BE_RAW')
        require(bool(seen), 'EMPTY_CSV')
        return len(seen)
    except (UnicodeError, csv.Error):
        raise InvalidPackage('INVALID_CSV') from None


def validate(package, staged=False):
    """Read bytes once; validate the same bytes that are subsequently copied."""
    package = safe_path(package)
    require(package.is_dir(), 'PACKAGE_MISSING')
    manifest_bytes = read_file(package / 'manifest.json')
    m = load_json(manifest_bytes)
    require(set(m) == MANIFEST_FIELDS, 'MANIFEST_FIELDS')
    require(m['schema_version'] == SCHEMA, 'SCHEMA_VERSION')
    target, source_day = session(m['target_session']), session(m['source_session'])
    require(target > source_day, 'TARGET_NOT_AFTER_SOURCE')
    check_times(m['created_at_jst'], m['created_at_utc'])
    require(isinstance(m['transfer_status'], str) and m['transfer_status'] in STATUSES, 'TRANSFER_STATUS')
    require(isinstance(m['data_kind'], str) and m['data_kind'] in ('TEST_FIXTURE', 'RAW'), 'DATA_KIND')
    require(isinstance(m['source'], str) and bool(re.fullmatch(r'[A-Z][A-Z0-9_.-]{0,63}', m['source'])),
            'SOURCE_IDENTIFIER')
    if m['data_kind'] == 'TEST_FIXTURE':
        require(m['source'] == 'SYNTHETIC_TEST_ONLY', 'FIXTURE_SOURCE')
    for key in ('producer_host', 'producer_os'):
        require(isinstance(m[key], str) and 0 < len(m[key]) <= 255
                and all(ord(c) >= 32 for c in m[key]), 'PRODUCER_METADATA')
    require(type(m['row_count']) is int and m['row_count'] > 0, 'ROW_COUNT_TYPE')
    name = 'raw_ohlcv_' + m['source_session'] + '.csv'
    require(m['csv_filename'] == name, 'CSV_FILENAME')
    require(isinstance(m['csv_sha256'], str) and bool(re.fullmatch(r'[0-9a-f]{64}', m['csv_sha256'])),
            'HASH_FORMAT', 'INVALID_TRANSFER')
    expected_names = {name, 'manifest.json', 'sha256.txt'}
    if staged:
        expected_names.add('validation.json')
    require({p.name for p in package.iterdir()} == expected_names, 'PACKAGE_FILES')
    csv_bytes = read_file(package / name)
    actual = digest(csv_bytes)
    require(actual == m['csv_sha256'], 'CSV_HASH_MISMATCH', 'INVALID_TRANSFER')
    checksum_bytes = read_file(package / 'sha256.txt')
    require(checksum_bytes == f'{actual}  {name}\n'.encode('ascii'),
            'CHECKSUM_FILE_MISMATCH', 'INVALID_TRANSFER')
    count = csv_rows(csv_bytes, m['source_session'], m['source'], m['data_kind'])
    require(count == m['row_count'], 'ROW_COUNT_MISMATCH')
    if staged:
        r = load_json(read_file(package / 'validation.json'))
        require(set(r) == RECEIPT_FIELDS and r['schema_version'] == SCHEMA
                and r['status'] == 'VALID' and r['csv_sha256'] == actual
                and r['manifest_sha256'] == digest(manifest_bytes)
                and all(r[k] == m[k] for k in ('target_session', 'source_session', 'data_kind')),
                'INVALID_RECEIPT')
        check_times(r['validated_at_jst'], r['validated_at_utc'])
    return m, {name: csv_bytes, 'manifest.json': manifest_bytes, 'sha256.txt': checksum_bytes}


def lane(m):
    return 'fixtures' if m['data_kind'] == 'TEST_FIXTURE' else 'raw'


def build(csv_path, target_session, source_session, source, fixture=False, inputs=INPUTS):
    require(session(target_session) > session(source_session), 'TARGET_NOT_AFTER_SOURCE')
    require(isinstance(source, str) and bool(re.fullmatch(r'[A-Z][A-Z0-9_.-]{0,63}', source)),
            'SOURCE_IDENTIFIER')
    data = read_file(csv_path)
    kind = 'TEST_FIXTURE' if fixture else 'RAW'
    require(not fixture or source == 'SYNTHETIC_TEST_ONLY', 'FIXTURE_SOURCE')
    require(fixture or source != 'SYNTHETIC_TEST_ONLY', 'FIXTURE_CANNOT_BE_RAW')
    count = csv_rows(data, source_session, source, kind)
    name = f'raw_ohlcv_{source_session}.csv'
    m = dict(schema_version=SCHEMA, source=source, target_session=target_session,
             source_session=source_session, **timestamps(), row_count=count,
             csv_filename=name, csv_sha256=digest(data), transfer_status='GENERATED',
             producer_host=socket.gethostname(), producer_os=platform.system(), data_kind=kind)
    parent = directory(Path(inputs) / 'outbox' / lane(m))
    package = safe_path(parent / target_session)
    package.mkdir()  # Exclusive reservation; fail closed even on previous partial output.
    write_new(package / name, data)
    write_new(package / 'manifest.json', json_bytes(m))
    write_new(package / 'sha256.txt', f'{m["csv_sha256"]}  {name}\n'.encode('ascii'))
    validate(package)
    sync_dir(package)
    sync_dir(parent)
    return package


def stage(package, inputs=INPUTS):
    """Linux-only create-only staging. Producer manifest is preserved verbatim."""
    require(sys.platform.startswith('linux'), 'LINUX_RECEIVER_REQUIRED')
    m, payload = validate(package)
    parent = directory(Path(inputs) / lane(m))
    destination = safe_path(parent / m['target_session'])
    destination.mkdir()  # Atomic reservation; never merge into or replace an existing dir.
    sync_dir(parent)
    for name, data in payload.items():
        write_new(destination / name, data)
    # Re-read the destination before publishing the receipt.
    validate(destination)
    t = timestamps()
    receipt = dict(schema_version=SCHEMA, status='VALID', target_session=m['target_session'],
                   source_session=m['source_session'], csv_sha256=m['csv_sha256'],
                   manifest_sha256=digest(payload['manifest.json']), data_kind=m['data_kind'],
                   validated_at_jst=t['created_at_jst'], validated_at_utc=t['created_at_utc'])
    atomic_new(destination / 'validation.json', json_bytes(receipt))
    for p in destination.iterdir():
        p.chmod(0o444)
    sync_dir(destination)
    sync_dir(parent)
    return destination, receipt


def token_value(token):
    require(isinstance(token, str) and bool(re.fullmatch(r'[0-9a-f]{32}', token)), 'INVALID_RECEIVE_TOKEN')
    return token


def prepare_receive(token, inputs=INPUTS):
    p = directory(Path(inputs) / 'incoming') / token_value(token)
    safe_path(p).mkdir(mode=0o700)
    sync_dir(p.parent)
    return p


def update_status(package, status):
    """Only local transport metadata changes; CSV and creation timestamps never change."""
    path = safe_path(Path(package) / 'manifest.json')
    m = load_json(read_file(path))
    m['transfer_status'] = status
    temp = path.parent / ('.pending-' + uuid.uuid4().hex)
    try:
        write_new(temp, json_bytes(m))
        os.replace(temp, path)
        sync_dir(path.parent)
    finally:
        temp.unlink(missing_ok=True)


def run_command(args, timeout):
    # Never echo subprocess stderr/commands: SSH config/proxy diagnostics may contain secrets.
    try:
        r = subprocess.run(args, capture_output=True, stdin=subprocess.DEVNULL,
                           timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        raise InvalidPackage('TRANSFER_TIMEOUT', 'TRANSFER_FAILED') from None
    except OSError:
        raise InvalidPackage('TRANSFER_EXECUTABLE_UNAVAILABLE', 'TRANSFER_FAILED') from None
    require(r.returncode == 0, 'SSH_OR_SCP_FAILED', 'TRANSFER_FAILED')
    return r.stdout


def remote_command(repo, python, arguments):
    # OpenSSH executes this one string through the remote POSIX shell.
    return 'cd ' + shlex.quote(repo) + ' && ' + shlex.join([python, '-m', MODULE, *arguments])


def transfer(package, host, remote_repo, remote_python='.venv/bin/python', timeout=60):
    """Use existing OpenSSH config/agent. No keys, passwords, config edits, or auto-keygen."""
    package = safe_path(package)
    validate(package)
    lock = package / '.transfer.lock'
    write_new(lock, b'active\n')
    try:
        require(isinstance(host, str) and bool(re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.@-]*', host)),
                'SSH_HOST_REQUIRED', 'TRANSFER_FAILED')
        require(isinstance(remote_repo, str) and remote_repo.startswith('/')
                and '\\' not in remote_repo and all(ord(c) >= 32 for c in remote_repo)
                and '..' not in PurePosixPath(remote_repo).parts,
                'REMOTE_ABSOLUTE_REPO_REQUIRED', 'TRANSFER_FAILED')
        require(isinstance(remote_python, str) and bool(remote_python)
                and not remote_python.startswith('-') and all(ord(c) >= 32 for c in remote_python),
                'REMOTE_PYTHON_REQUIRED', 'TRANSFER_FAILED')
        require(type(timeout) is int and 1 <= timeout <= 600, 'TIMEOUT_RANGE', 'TRANSFER_FAILED')
        # The lock prevents concurrent sends; only the three immutable payload files are sent.
        token = uuid.uuid4().hex
        options = ['-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
                   '-o', 'UpdateHostKeys=no', '-o', 'ConnectTimeout=10',
                   '-o', 'ServerAliveInterval=10',
                   '-o', 'ServerAliveCountMax=2']
        ssh = ['ssh', *options, host]
        run_command([*ssh, remote_command(remote_repo, remote_python, ['receive-init', '--token', token])], timeout)
        m = load_json(read_file(package / 'manifest.json'))
        remote_dir = str(PurePosixPath(remote_repo) / 'research/scanner/forward_shadow/inputs/incoming' / token)
        # Explicit SFTP mode; unsupported clients fail closed (never fall back to -O).
        files = [str(package / n) for n in (m['csv_filename'], 'manifest.json', 'sha256.txt')]
        run_command(['scp', '-s', *options, *files, host + ':' + remote_dir + '/'], timeout)
        stdout = run_command([*ssh, remote_command(remote_repo, remote_python,
                                                  ['receive-finalize', '--token', token])], timeout)
        r = load_json(stdout)
        require(r.get('status') == 'VALID' and r.get('csv_sha256') == m['csv_sha256']
                and all(r.get(k) == m[k] for k in ('target_session', 'source_session', 'data_kind'))
                and r.get('manifest_sha256') == digest(read_file(package / 'manifest.json')),
                'REMOTE_RECEIPT_MISMATCH', 'TRANSFER_FAILED')
        update_status(package, 'TRANSFERRED')
        return r
    except Exception as exc:
        update_status(package, 'TRANSFER_FAILED')
        if isinstance(exc, InvalidPackage) and exc.status == 'TRANSFER_FAILED':
            raise
        raise InvalidPackage('TRANSFER_OR_RECEIVER_VALIDATION_FAILED', 'TRANSFER_FAILED') from None
    finally:
        lock.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    p = sub.add_parser('build')
    source_group = p.add_mutually_exclusive_group(required=True)
    source_group.add_argument('--fixture', action='store_true')
    source_group.add_argument('--csv', type=Path)
    p.add_argument('--source')
    p.add_argument('--target-session', required=True)
    p.add_argument('--source-session', required=True)
    for name in ('validate', 'stage', 'transfer'):
        p = sub.add_parser(name)
        p.add_argument('--package', required=True, type=Path)
        if name == 'validate':
            p.add_argument('--staged', action='store_true', help='Require VALID Linux receipt too')
        if name == 'transfer':
            p.add_argument('--timeout', type=int, default=60, help='Timeout seconds per SSH/SCP operation')
    for name in ('receive-init', 'receive-finalize'):
        p = sub.add_parser(name)
        p.add_argument('--token', required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == 'build':
            source = 'SYNTHETIC_TEST_ONLY' if args.fixture else args.source
            require(not args.fixture or args.source in (None, source), 'FIXTURE_SOURCE')
            path = build(FIXTURE if args.fixture else args.csv, args.target_session,
                         args.source_session, source, args.fixture, inputs=INPUTS)
            m, _ = validate(path)
            result = dict(status='GENERATED', package=str(path), csv_sha256=m['csv_sha256'])
        elif args.command == 'validate':
            m, _ = validate(args.package, args.staged)
            result = dict(status='VALID' if args.staged else 'PACKAGE_VALID', csv_sha256=m['csv_sha256'])
        elif args.command == 'stage':
            path, result = stage(args.package, inputs=INPUTS)
            result = dict(result, package=str(path))
        elif args.command == 'transfer':
            result = transfer(args.package, os.environ.get('FORWARD_INPUT_SSH_HOST'),
                              os.environ.get('FORWARD_INPUT_REMOTE_REPO'),
                              os.environ.get('FORWARD_INPUT_REMOTE_PYTHON', '.venv/bin/python'), args.timeout)
        elif args.command == 'receive-init':
            require(sys.platform.startswith('linux'), 'LINUX_RECEIVER_REQUIRED')
            prepare_receive(args.token, inputs=INPUTS)
            result = dict(status='READY')
        else:
            package = safe_path(INPUTS / 'incoming' / token_value(args.token))
            _, result = stage(package, inputs=INPUTS)
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0
    except InvalidPackage as exc:
        print(json.dumps(dict(status=exc.status, reason=exc.reason)))
    except FileExistsError:
        print(json.dumps(dict(status='INVALID', reason='ALREADY_EXISTS_FAIL_CLOSED')))
    except OSError:
        print(json.dumps(dict(status='INVALID', reason='FILESYSTEM_ERROR')))
    return 1


if __name__ == '__main__':
    sys.exit(main())
