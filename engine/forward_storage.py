"""Durable create-only bundles, daily Forecast validation and atomic projections."""
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

from engine import minimal_trial as core


def code_commit(*, require_clean=True):
    if require_clean and subprocess.run(['git', 'diff', '--quiet', 'HEAD', '--', 'engine', 'models', 'config',
                       'scripts/forecast_not_run_ledger.py'],
                      cwd=core.ROOT, check=False).returncode != 0:
        raise ValueError('DIRTY_EXECUTION_CODE')
    value = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=core.ROOT, text=True).strip()
    if len(value) != 40 or any(c not in '0123456789abcdef' for c in value):
        raise ValueError('CODE_COMMIT_REQUIRED')
    return value


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def locked(directory):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / '.lock').open('a+b') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        try:
            yield directory
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def seal(path, record):
    import hashlib
    payload = core.canonical_bytes(record)
    for dest, data in ((Path(path), payload), (Path(path).with_suffix('.sha256'),
                       (hashlib.sha256(payload).hexdigest() + '\n').encode('ascii'))):
        with dest.open('xb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())


def commit(destination, builder, confirm=None):
    """Caller holds parent lock. Orphan .pending-* dirs are never final artifacts."""
    destination = Path(destination)
    if destination.exists():
        raise FileExistsError('FORWARD_CREATE_ONLY:' + str(destination))
    stage = Path(tempfile.mkdtemp(prefix='.pending-', dir=destination.parent))
    try:
        builder(stage)
        for file in stage.iterdir():
            with file.open('rb') as stream:
                os.fsync(stream.fileno())
        sync_dir(stage)
        if confirm is not None:
            confirm(stage)
        if destination.exists():
            raise FileExistsError('FORWARD_CREATE_ONLY')
        os.rename(stage, destination)
        sync_dir(destination.parent)
    finally:
        if stage.exists():
            shutil.rmtree(stage)


def replace_json(path, record):
    """Durable replacement for runtime projections, never frozen artifacts."""
    path = Path(path)
    fd, pending = tempfile.mkstemp(prefix='.pending-runtime-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(core.canonical_bytes(record))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(pending, path)
        sync_dir(path.parent)
    finally:
        if os.path.exists(pending):
            os.unlink(pending)


@contextmanager
def secure_directory(path, *, create=False, lock=False):
    """Pin each directory with no-follow opens; new history writers share a lock."""
    import stat
    path = Path(path).absolute()
    if '..' in path.parts:
        raise ValueError('FORWARD_PATH_TRAVERSAL')
    fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    lock_fd = None
    try:
        for name in path.parts[1:]:
            if create:
                try:
                    os.mkdir(name, mode=0o700, dir_fd=fd)
                    os.fsync(fd)
                except FileExistsError:
                    pass
            child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        if lock:
            lock_fd = os.open('.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                              mode=0o600, dir_fd=fd)
            info = os.fstat(lock_fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError('FORWARD_LOCK_INVALID')
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            current = os.stat('.lock', dir_fd=fd, follow_symlinks=False)
            if (info.st_dev, info.st_ino) != (current.st_dev, current.st_ino):
                raise ValueError('FORWARD_LOCK_REPLACED')
        yield fd
    finally:
        if lock_fd is not None:
            os.close(lock_fd)
        os.close(fd)


def read_at(directory_fd, name):
    """Read a regular single-link file relative to a pinned directory."""
    import stat
    if Path(name).name != name or name in ('.', '..'):
        raise ValueError('FORWARD_PATH_TRAVERSAL')
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError('FORWARD_FILE_INVALID')
        return stream.read()


def write_envelope_at(directory_fd, name, record, *, replace=False, confirm=None):
    """One-file hash envelope, exclusive publication or atomic projection update.

    Caller holds secure_directory(lock=True). No partial file is ever published.
    An fsync failure raises even if publication occurred; retry verifies bytes.
    """
    import hashlib
    from uuid import uuid4
    if Path(name).name != name or name in ('.', '..'):
        raise ValueError('FORWARD_PATH_TRAVERSAL')
    envelope = dict(record=record, sha256=hashlib.sha256(core.canonical_bytes(record)).hexdigest())
    body = core.canonical_bytes(envelope)
    try:
        existing = read_at(directory_fd, name)
    except FileNotFoundError:
        existing = None
    if existing == body:
        os.fsync(directory_fd)
        return envelope['sha256']
    if existing is not None and not replace:
        raise ValueError('FORWARD_IMMUTABLE_CONFLICT')
    pending = '.pending-history-' + uuid4().hex
    fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                 mode=0o600, dir_fd=directory_fd)
    try:
        with os.fdopen(fd, 'wb') as stream:
            if stream.write(body) != len(body):
                raise ValueError('FORWARD_PARTIAL_WRITE')
            stream.flush()
            os.fsync(stream.fileno())
        if read_at(directory_fd, pending) != body:
            raise ValueError('FORWARD_READBACK_MISMATCH')
        if confirm is not None:
            confirm()
        if replace:
            # Refuse symlink/nonregular destinations, including concurrent swaps.
            try:
                read_at(directory_fd, name)
            except FileNotFoundError:
                pass
            os.replace(pending, name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
        else:
            os.link(pending, name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd,
                    follow_symlinks=False)
            os.unlink(pending, dir_fd=directory_fd)
        os.fsync(directory_fd)
        if read_at(directory_fd, name) != body:
            raise ValueError('FORWARD_READBACK_MISMATCH')
        return envelope['sha256']
    finally:
        try:
            os.unlink(pending, dir_fd=directory_fd)
        except FileNotFoundError:
            pass


def daily_destination(store, session, ticker, role, model_id, version):
    """The Official key deliberately excludes model/version and attempt IDs."""
    import re
    from datetime import date
    if (date.fromisoformat(session).isoformat() != session or ticker not in core.CORE
            or role not in ('OFFICIAL', 'SHADOW')
            or any(not re.fullmatch('[A-Za-z0-9][A-Za-z0-9_.-]*', s) for s in (model_id, version))):
        raise ValueError('DAILY_FORECAST_KEY_INVALID')
    base = Path(store) / session / role
    return base / ticker if role == 'OFFICIAL' else base / model_id / version / ticker


_DAILY_REQUIRED = set('''schema_version forecast_id target_session target ticker
    model_id model_version role record_kind original_forecast_id correction_reference
    freeze_status generated_at freeze_time executed_at_utc executed_at_jst cutoff
    git_commit required_inputs input_references model_logic_hashes model_artifact_hashes
    threshold_version baseline_version primary_evaluation_metric probabilities derived_features'''.split())
_DAILY_OPTIONAL = set('''raw_probabilities percent_probabilities predicted_class confidence
    baseline_snapshot github_run_id github_run_attempt'''.split())


def _hashes_valid(values, *, required=False):
    import re
    return (isinstance(values, dict) and (bool(values) or not required)
            and all(isinstance(k, str) and k and isinstance(v, str)
                    and re.fullmatch('[a-f0-9]{64}', v) for k, v in values.items()))


def validate_daily_forecast(record):
    """Validate the existing daily-v1 format without activating current models.

    Archived records must remain readable after code, registry or source changes.
    Correction/replay authoring has no supported daily API and fails closed.
    """
    import re
    import math
    from datetime import date
    from zoneinfo import ZoneInfo
    from engine.input_resolver import utc
    from engine.parallel_data import probability_valid
    if (not isinstance(record, dict) or not _DAILY_REQUIRED <= set(record)
            or set(record) - _DAILY_REQUIRED - _DAILY_OPTIONAL):
        raise ValueError('DAILY_FORECAST_SCHEMA_INVALID')
    if (record['schema_version'] != 'daily-forward-forecast-v1'
            or record['freeze_status'] != 'FROZEN'
            or record['record_kind'] != 'FORWARD_ORIGINAL'
            or record['original_forecast_id'] is not None or record['correction_reference'] is not None
            or record['role'] not in ('OFFICIAL', 'SHADOW')
            or record['target'] not in core.CORE or record['ticker'] != record['target']):
        raise ValueError('DAILY_FORECAST_IDENTITY_INVALID')
    for key in ('forecast_id', 'model_id', 'model_version', 'threshold_version', 'baseline_version'):
        if not isinstance(record[key], str) or re.fullmatch('[A-Za-z0-9][A-Za-z0-9_.-]*', record[key]) is None:
            raise ValueError('DAILY_FORECAST_IDENTITY_INVALID')
    if (not isinstance(record['git_commit'], str) or re.fullmatch('[a-f0-9]{40}', record['git_commit']) is None
            or not _hashes_valid(record['model_logic_hashes'], required=True)
            or not _hashes_valid(record['model_artifact_hashes'])
            or record['primary_evaluation_metric'] != 'MULTICLASS_BRIER_SUM_NO_DIVISION_BY_3'):
        raise ValueError('DAILY_FORECAST_METADATA_INVALID')
    # Reject NaN/infinity anywhere in a sealed record, including optional fields.
    core.canonical_bytes(record)
    probability_valid(record['probabilities'])
    if 'raw_probabilities' in record:
        probability_valid(record['raw_probabilities'])
    if 'percent_probabilities' in record:
        p = record['percent_probabilities']
        if (not isinstance(p, dict) or set(p) != set(core.CLASSES)
                or any(type(v) is not int or not 5 <= v <= 95 or v % 5 for v in p.values())
                or sum(p.values()) != 100
                or record['probabilities'] != {c: p[c] / 100 for c in core.CLASSES}):
            raise ValueError('DAILY_FORECAST_PERCENT_PROBABILITIES_INVALID')
        from models.linear_pool import decision
        if (record.get('predicted_class'), record.get('confidence')) != decision(p):
            raise ValueError('DAILY_FORECAST_DECISION_INVALID')
    if 'baseline_snapshot' in record:
        table = record['baseline_snapshot']
        if not isinstance(table, dict) or set(table) != {'base_rate', 'momentum', 'ma_trend'}:
            raise ValueError('DAILY_FORECAST_BASELINES_INVALID')
        for distribution in table.values():
            probability_valid(distribution)
    features = record['derived_features']
    if not isinstance(features, dict) or set(features) != set(core.REQUIRED_FEATURES):
        raise ValueError('DAILY_FORECAST_FEATURES_INVALID')
    for key, value in features.items():
        if key == 'MA_state':
            valid = value in ('BEAR', 'NEUTRAL', 'BULL')
        else:
            valid = (type(value) in (int, float) and math.isfinite(value)
                     and (key not in ('threshold', 'MA20', 'MA60') or value > 0)
                     and (key != 'realized_vol_20d' or value >= 0)
                     and (key not in ('ret_1d', 'ret_5d', 'momentum_20d', 'momentum_60d')
                          or value > -1))
        if not valid:
            raise ValueError('DAILY_FORECAST_FEATURES_INVALID')
    target = record['target_session']
    if not isinstance(target, str) or date.fromisoformat(target).isoformat() != target:
        raise ValueError('DAILY_FORECAST_TIME_INVALID')
    executed, displayed = utc(record['executed_at_utc']), utc(record['executed_at_jst'])
    generated, frozen, cutoff = (utc(record[k]) for k in ('generated_at', 'freeze_time', 'cutoff'))
    if (executed != displayed or not record['executed_at_utc'].endswith('+00:00')
            or not record['executed_at_jst'].endswith('+09:00')
            or executed.astimezone(ZoneInfo('Asia/Tokyo')).date().isoformat() != target
            or cutoff != utc(target + 'T08:45:00+09:00')
            or not executed <= generated <= frozen < cutoff):
        raise ValueError('DAILY_FORECAST_TIME_INVALID')
    required, references = record['required_inputs'], record['input_references']
    if (not isinstance(required, list) or not required
            or any(not isinstance(k, str) or not k for k in required)
            or len(set(required)) != len(required)
            or not isinstance(references, dict) or set(required) != set(references)):
        raise ValueError('DAILY_FORECAST_INPUT_REFERENCES_INVALID')
    for ref in references.values():
        if (not isinstance(ref, dict)
                or not all(isinstance(ref.get(k), str) and ref[k] for k in ('route', 'provider', 'reference'))
                or not _hashes_valid({'source': ref.get('source_hash')})
                or not _hashes_valid(ref.get('source_hashes'))
                or not isinstance(ref.get('session'), str) or ref['session'] >= target):
            raise ValueError('DAILY_FORECAST_INPUT_REFERENCES_INVALID')
        if date.fromisoformat(ref['session']).isoformat() != ref['session']:
            raise ValueError('DAILY_FORECAST_INPUT_SESSION_INVALID')
        if not utc(ref['observed_at']) <= utc(ref['available_at']) <= generated:
            raise ValueError('DAILY_FORECAST_INPUT_FUTURE_LEAKAGE')


def _read_daily_json(path):
    import hashlib
    from engine.forward_artifacts import strict_json
    path = Path(path)
    body = path.read_bytes()
    if hashlib.sha256(body).hexdigest() != path.with_suffix('.sha256').read_text(encoding='ascii').strip():
        raise ValueError('FORECAST_TAMPER_DETECTED')
    return strict_json(body)


def _read_daily_record(destination):
    record = _read_daily_json(Path(destination) / 'forecast.json')
    validate_daily_forecast(record)
    return record


def _daily_receipt(record, record_hash):
    return dict(schema_version='daily-forward-freeze-receipt-v1',
                durability='DATA_SYNCED_BEFORE_RECEIPT',
                **{key: record[key] for key in ('forecast_id', 'target_session', 'target', 'role',
                   'model_id', 'model_version', 'git_commit', 'freeze_time', 'cutoff')},
                artifact_hashes={'forecast.json': record_hash})


def _sync_daily_directories(destination):
    # locked() can have created the whole store/session/role path. Its entries
    # also need durable parents; syncing only the final bundle parent is not
    # sufficient on the first run in a new store or session.
    for directory in (destination, *destination.parents):
        sync_dir(directory)


def read_daily_forecast(destination):
    """A checksum-valid file alone is never a frozen Official.

    The receipt is issued only after data-directory publication was fsynced.
    Read barriers prove the data and receipt durable now, including recovery
    from a lost fsync acknowledgement. A failing barrier rejects the record.
    """
    destination = Path(destination).absolute()
    if destination.name.startswith('.unfrozen-'):
        raise ValueError('UNFROZEN_FORECAST')
    record = _read_daily_record(destination)
    expected_path = daily_destination(destination.anchor, record['target_session'], record['target'],
                                      record['role'], record['model_id'], record['model_version'])
    suffix = expected_path.parts[1:]
    if destination.parts[-len(suffix):] != suffix:
        raise ValueError('DAILY_FORECAST_STORAGE_KEY_MISMATCH')
    receipt = _read_daily_json(destination / 'receipt.json')
    if receipt != _daily_receipt(record, core.sha256(destination / 'forecast.json')):
        raise ValueError('DAILY_FREEZE_RECEIPT_INVALID')
    for name in ('forecast.json', 'forecast.sha256', 'receipt.json', 'receipt.sha256'):
        with (destination / name).open('rb') as stream:
            os.fsync(stream.fileno())
    _sync_daily_directories(destination)
    # Do not accept a concurrent mutation during durability verification.
    if (_read_daily_record(destination) != record
            or _read_daily_json(destination / 'receipt.json') != receipt):
        raise ValueError('DAILY_FREEZE_READBACK_CHANGED')
    return record


def freeze_daily_forecast(destination, record, confirm):
    """Save to staging, verify, then atomically Freeze exactly this one pair."""
    from engine.input_resolver import GlobalStop, CutoffReached
    destination = Path(destination)
    validate_daily_forecast(record)
    with locked(destination.parent):
        if destination.exists():
            raise FileExistsError('FORECAST_ALREADY_FROZEN')
        def verify(stage):
            if _read_daily_record(stage) != record:
                raise ValueError('FORECAST_SAVE_READBACK_MISMATCH')
            confirm()
        try:
            commit(destination, lambda stage: seal(stage / 'forecast.json', record), verify)
            _sync_daily_directories(destination.absolute())
            # No receipt is created on a failed data publish/fsync. Even failed
            # quarantine cleanup therefore cannot turn that orphan official.
            confirm()
            seal(destination / 'receipt.json',
                 _daily_receipt(record, core.sha256(destination / 'forecast.json')))
            read_daily_forecast(destination)  # receipt/data file and directory barriers
            # Receipt writes and readback barriers can themselves cross cutoff
            # or observe a clock rollback. Only a completed Freeze may succeed.
            confirm()
        except Exception as failure:
            # A receipt write may have lost its acknowledgement after data was
            # already durable. Report success only if cutoff + fresh barriers
            # can prove a complete valid commit; otherwise fail closed.
            timing_failure = None
            if not isinstance(failure, (GlobalStop, CutoffReached)):
                try:
                    confirm()
                    if read_daily_forecast(destination) == record:
                        confirm()
                        return destination
                except (GlobalStop, CutoffReached) as error:
                    timing_failure = error
                except Exception:
                    pass
            try:
                if destination.exists() and core.read_frozen(destination / 'forecast.json') == record:
                    from uuid import uuid4
                    quarantine = destination.with_name('.unfrozen-' + destination.name + '-' + uuid4().hex)
                    os.rename(destination, quarantine)
                    sync_dir(destination.parent)
            except Exception:
                pass  # Cleanup is never evidence of a successful Freeze.
            if timing_failure is not None:
                raise timing_failure from failure
            raise
    return destination


def legacy_official_targets(session):
    """Read old frozen receipts only; never activate release/runtime gates."""
    import json
    cfg = core.ROOT / 'config/primary_forward_trial_v1.json'
    if not cfg.exists():
        return set()
    store = core.ROOT / json.loads(cfg.read_bytes())['forecast_store']
    result = set()
    if store.exists():
        for path in store.iterdir():
            if path.name.startswith('.') or not path.is_dir():
                continue
            receipt = core.read_frozen(path / 'receipt.json')
            if receipt['target_session'] == session:
                for fid in receipt['forecast_ids']:
                    forecast = core.read_frozen(path / (fid + '.json'))
                    result.add(forecast['ticker'])
    return result
