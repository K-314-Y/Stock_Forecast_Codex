"""読み取り専用のShadow学習準備診断。--smoke も合成テストのみ。"""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import sys
from datetime import date, datetime, timezone

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from engine import parallel_training as training

# Existing sealed PIT datasets range up to ~13 MiB; cap each read at 16 MiB.
LIMIT = 16 * 1024 * 1024
MAX_DATASETS = 64
DATA_ROOT = Path('data/training/parallel_models_v1')
BLOCKERS = frozenset({
    'BLOCKER_HISTORICAL_AVAILABILITY_AND_VINTAGE_NOT_ESTABLISHED',
    'BLOCKER_OUTCOME_SOURCE_AND_CORPORATE_ACTION_NOT_ADMITTED',
    'BLOCKER_PRICE9_ABSOLUTE_MA_HISTORICAL_BASIS_UNPROVEN',
    'BLOCKER_INSUFFICIENT_PIT_VALIDATION_HISTORY',
})
PACKAGES = ('numpy', 'scipy', 'sklearn', 'lightgbm', 'joblib')


def bounded_read(root, relative):
    """Open each component without following links; never open special files."""
    parts = Path(relative).parts
    if (not parts or Path(relative).is_absolute()
            or any(p in ('.', '..') or p.startswith('.') or 'private' in p.lower()
                   or 'secret' in p.lower() or 'credential' in p.lower() for p in parts)):
        raise ValueError('UNSAFE_PATH')
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        child = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        try:
            info = os.fstat(child)
            if not stat.S_ISREG(info.st_mode) or info.st_size > LIMIT:
                raise ValueError('INVALID_SIZE_OR_TYPE')
            with os.fdopen(child, 'rb', closefd=False) as handle:
                payload = handle.read(LIMIT + 1)
            if len(payload) > LIMIT:
                raise ValueError('INVALID_SIZE_OR_TYPE')
            return payload
        finally:
            os.close(child)
    finally:
        os.close(fd)


def strict_json(payload):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError('DUPLICATE_KEY')
            result[key] = value
        return result
    def invalid_constant(value):
        raise ValueError('INVALID_JSON')
    result = json.loads(payload, object_pairs_hook=pairs, parse_constant=invalid_constant)
    if not isinstance(result, dict):
        raise ValueError('INVALID_JSON')
    return result


def inspect_dataset(root, relative, now):
    result = dict(readiness='UNKNOWN', blockers=[], eligible_rows=0, fold_count=0,
                  synthetic=None, target_session=None, cutoff_expired=None,
                  training_ready=False, reject_reason='CHECK_FAILED')
    try:
        dataset = strict_json(bounded_read(root, relative))
        readiness = dataset.get('readiness')
        result['readiness'] = readiness if readiness in ('PASS', 'BLOCKED', 'DATASET_PASS_PENDING_CV') else 'UNKNOWN'
        blockers = dataset['blockers']
        if not isinstance(blockers, list):
            raise ValueError('INVALID_SCHEMA')
        result['blockers'] = sorted({b if isinstance(b, str) and b in BLOCKERS else 'UNKNOWN_BLOCKER' for b in blockers})
        for source, target in (('eligible_rows', 'eligible_rows'), ('fold_definitions', 'fold_count')):
            if not isinstance(dataset[source], list):
                raise ValueError('INVALID_SCHEMA')
            result[target] = len(dataset[source])
        if type(dataset['synthetic']) is not bool:
            raise ValueError('INVALID_SCHEMA')
        result['synthetic'] = dataset['synthetic']
        session = dataset['target_session']
        if not isinstance(session, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', session):
            raise ValueError('INVALID_SCHEMA')
        date.fromisoformat(session)
        result['target_session'] = session
        result['cutoff_expired'] = now >= datetime.fromisoformat(session + 'T08:45:00+09:00')
        # A blocked/synthetic dataset reaches the existing gate without source IO.
        if readiness != 'PASS' or blockers or dataset['synthetic']:
            training.require_training_ready(dataset)
            raise ValueError('CHECK_FAILED')
        # Validate all referenced paths and bounded content before the core gate.
        hashes = dataset['source_hashes']
        if not isinstance(hashes, dict) or not hashes:
            raise ValueError('CHECK_FAILED')
        for name, expected in hashes.items():
            if Path(name).parts[0] not in ('data', 'analysis', 'config'):
                raise ValueError('UNSAFE_PATH')
            if hashlib.sha256(bounded_read(root, name)).hexdigest() != expected:
                result['reject_reason'] = 'SOURCE_HASH_CHANGED'
                return result
        training.require_training_ready(dataset)
        if dataset.get('dataset_sha256') != training.dataset_sha256(dataset):
            raise ValueError('CHECK_FAILED')
        result['reject_reason'] = 'CUTOFF_EXPIRED' if result['cutoff_expired'] else None
        result['training_ready'] = not result['cutoff_expired']
    except Exception:
        # Never echo exceptions, unknown keys, paths, ticker values or raw rows.
        pass
    return result


def runtime_status():
    result = {}
    for name in PACKAGES:
        try:
            result[name] = importlib.util.find_spec(name) is not None
        except Exception:
            result[name] = False
    return dict(packages=result, interpreter_hint='.venv/bin/python -B scripts/check_shadow_training_autonomy.py')


def diagnose(root=ROOT, now=None):
    now = now or datetime.now(timezone.utc)
    report = dict(mode='READ_ONLY', message='診断のみ。自動学習・タイマーは未稼働です。',
                  scan_status='OK', datasets=[], ml_runtime=runtime_status(),
                  counters=dict(datasets_checked=0, training_ready=0, models_trained=0,
                                files_written=0, timers_registered=0))
    # Walk only the fixed root; never recursively enumerate a private directory.
    fd = None
    try:
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        for part in DATA_ROOT.parts:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        names = []
        with os.scandir(fd) as entries:
            for entry in entries:
                if not re.fullmatch('[0-9a-f]{64}', entry.name):
                    continue
                names.append(entry.name)
                if len(names) > MAX_DATASETS:
                    report['scan_status'] = 'LIMIT_EXCEEDED'
                    return report
        for name in sorted(names):
            report['datasets'].append(inspect_dataset(root, DATA_ROOT / name / 'dataset.json', now))
    except FileNotFoundError:
        report['scan_status'] = 'MISSING'
    except Exception:
        report['scan_status'] = 'CHECK_FAILED'
    finally:
        if fd is not None:
            os.close(fd)
    report['counters']['datasets_checked'] = len(report['datasets'])
    report['counters']['training_ready'] = sum(d['training_ready'] for d in report['datasets'])
    return report


def smoke():
    """Existing synthetic fits, fixed child command, bounded time and CPU threads."""
    import subprocess
    interpreter = ROOT / '.venv/bin/python'
    if not interpreter.is_file():
        return 'VENV_MISSING'
    env = dict(os.environ, PYTHONPATH=os.pathsep.join((str(ROOT), str(ROOT / 'tests'))),
               PYTHONDONTWRITEBYTECODE='1', OMP_NUM_THREADS='1', OPENBLAS_NUM_THREADS='1',
               MKL_NUM_THREADS='1')
    names = ['test_parallel_models.ShadowTests.' + name for name in (
        'test_logistic_multinomial_probabilities_sum1', 'test_lightgbm_probabilities_sum1',
        'test_real_model_freeze_requires_pit_training_provenance')]
    try:
        completed = subprocess.run([str(interpreter), '-B', '-m', 'unittest', *names],
                                   cwd=ROOT / 'tests', env=env, timeout=180,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        return 'PASS_3_SYNTHETIC_TESTS' if completed.returncode == 0 else 'FAILED'
    except subprocess.TimeoutExpired:
        return 'TIMEOUT'
    except Exception:
        return 'FAILED'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--smoke', action='store_true', help='既存venvで合成MLテスト3件のみ実行')
    args = parser.parse_args()
    report = diagnose()
    if args.smoke:
        report['smoke'] = smoke()
    print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == '__main__':
    main()
