#!/usr/bin/env python3
"""Offline configuration hypotheses. No approval, application or forecast capability."""
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
from datetime import datetime, timezone

# Also supports importlib-based test loading, without changing sys.path.
import importlib.util
_spec = importlib.util.spec_from_file_location(
    'proposal_profile_v2', Path(__file__).with_name('personal_shadow_profile_v2.py'))
v2 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(v2)
ROOT = Path(__file__).absolute().parents[1]
OUTPUT_DIR = ROOT / 'local_results/personal_shadow_proposals'
VERSION = 'personal-shadow-proposal-v1'
EVIDENCE = ('NO_VALIDATED_FORWARD_EVIDENCE', 'USER_PREFERENCE_ONLY')


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False,
                      separators=(',', ':')).encode('ascii')


def digest(data):
    return hashlib.sha256(data).hexdigest()


def absolute(path):
    if not isinstance(path, str) or not path or '\x00' in path or '..' in path.split('/'):
        v2.fail('UNSAFE_PATH')
    return Path(os.path.abspath(path))


def directory(path, create=False):
    """Pin every directory using descriptors; never follow a path symlink."""
    fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.parts[1:]:
            if create:
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = nxt
        return fd
    except BaseException:
        os.close(fd)
        raise


def snapshot(path, limit=v2.PROFILE_MAX_BYTES):
    path = absolute(path)
    parent = directory(path.parent)
    try:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        try:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > limit:
                v2.fail('UNSAFE_SOURCE')
            data = bytearray()
            while len(data) <= limit:
                chunk = os.read(fd, limit + 1 - len(data))
                if not chunk:
                    break
                data.extend(chunk)
            after = os.fstat(fd)
            identity = lambda s: (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns,
                                  s.st_ctime_ns, s.st_nlink, s.st_mode)
            if len(data) > limit or identity(before) != identity(after):
                v2.fail('SOURCE_CHANGED')
            return (identity(after), digest(data))
        finally:
            os.close(fd)
    finally:
        os.close(parent)


def differences(before, after, prefix=''):
    result = []
    for key in sorted(set(before) | set(after)):
        path = prefix + '/' + key
        old, new = before.get(key), after.get(key)
        if isinstance(old, dict) and isinstance(new, dict):
            result.extend(differences(old, new, path))
        elif old != new:
            result.append({'path': path, 'before': old, 'after': new})
    return result


def check_sources(sources):
    for path, limit, expected in sources:
        if snapshot(path, limit) != expected:
            v2.fail('SOURCE_CHANGED')


def build(current, candidate, evidence_status=EVIDENCE[0]):
    if evidence_status not in EVIDENCE:
        v2.fail('UNKNOWN_EVIDENCE_STATUS')
    paths = [str(absolute(p)) for p in (current, candidate, str(v2.REGISTRY_PATH))]
    if paths[0] == paths[1]:
        v2.fail('SAME_SOURCE')
    limits = [v2.PROFILE_MAX_BYTES, v2.PROFILE_MAX_BYTES, v2.REGISTRY_MAX_BYTES]
    sources = [(p, limit, snapshot(p, limit)) for p, limit in zip(paths, limits)]
    registry = v2.read_registry()
    profiles = [v2.read_profile(p) for p in paths[:2]]
    for profile in profiles:
        v2.validate(profile, registry)
    if profiles[0]['profile_id'] == profiles[1]['profile_id']:
        v2.fail('NEW_PROFILE_ID_REQUIRED')
    check_sources(sources)
    timestamp = datetime.now(timezone.utc).isoformat()
    proposal = {
        'schema_version': VERSION, 'artifact_kind': 'CONFIGURATION_HYPOTHESIS_ONLY',
        'status': 'DRAFT_AWAITING_USER_APPROVAL', 'auto_apply': False,
        'official_mutated': False, 'forecast_generated': False,
        'performance_benefit': 'UNVERIFIED', 'expected_improvement': None,
        'evidence': {'status': evidence_status, 'training_pit_rows': 0,
                     'official_joined_rows': 0, 'basis': 'TASK_BASELINE_NOT_MEASURED_BY_THIS_TOOL'},
        'reason': evidence_status,
        'registry_sha256': sources[2][2][1],
        'sources': {label: {'file_sha256': sources[i][2][1], 'read_at_utc': timestamp,
                            'profile_id': profiles[i]['profile_id'], 'profile': profiles[i]}
                    for i, label in enumerate(('current', 'candidate'))},
        'changes': differences(*profiles),
    }
    # Integrity only, never an approval signature or empirical evidence.
    proposal['payload_sha256'] = digest(canonical(proposal))
    return proposal, sources


def save(proposal, sources, output):
    path = absolute(output)
    if path.parent != OUTPUT_DIR or path.suffix != '.json':
        v2.fail('OUTPUT_OUTSIDE_PRIVATE_DIRECTORY')
    if str(path) in [p for p, _, _ in sources]:
        v2.fail('OUTPUT_IS_SOURCE')
    check_sources(sources)
    parent = directory(OUTPUT_DIR, create=True)
    created = False
    try:
        info = os.fstat(parent)
        if stat.S_IMODE(info.st_mode) != 0o700 or info.st_uid != os.getuid():
            v2.fail('PRIVATE_DIRECTORY_REQUIRED')
        fd = os.open(path.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=parent)
        created = True
        try:
            os.fchmod(fd, 0o600)
            data = canonical(proposal) + b'\n'
            remaining = memoryview(data)
            while remaining:
                count = os.write(fd, remaining)
                if count <= 0:
                    v2.fail('WRITE_FAILED')
                remaining = remaining[count:]
            os.fsync(fd)
            check_sources(sources)
            if os.fstat(fd).st_nlink != 1:
                v2.fail('UNSAFE_OUTPUT')
            # Detect replacement of the pinned destination directory.
            verify = directory(OUTPUT_DIR)
            try:
                if (os.fstat(verify).st_dev, os.fstat(verify).st_ino) != (info.st_dev, info.st_ino):
                    v2.fail('OUTPUT_DIRECTORY_CHANGED')
            finally:
                os.close(verify)
        finally:
            os.close(fd)
        os.fsync(parent)
        return digest(data)
    except BaseException:
        if created:
            os.unlink(path.name, dir_fd=parent)
            os.fsync(parent)
        raise
    finally:
        os.close(parent)


def main(argv=None):
    try:
        parser = v2.SafeParser(add_help=False, allow_abbrev=False)
        mode = parser.add_mutually_exclusive_group(required=True)
        mode.add_argument('--preview', action='store_true')
        mode.add_argument('--propose', action='store_true')
        parser.add_argument('--current', required=True)
        parser.add_argument('--candidate', required=True)
        parser.add_argument('--output')
        parser.add_argument('--evidence-status', default=EVIDENCE[0])
        args = parser.parse_args(argv)
        if bool(args.output) != args.propose:
            v2.fail('INVALID_ARGUMENTS')
        proposal, sources = build(args.current, args.candidate, args.evidence_status)
        sha = save(proposal, sources, args.output) if args.propose else digest(canonical(proposal) + b'\n')
        check_sources(sources)
        print(json.dumps({'status': proposal['status'], 'proposal_sha256': sha,
                          'change_count': len(proposal['changes'])}, sort_keys=True))
        return 0
    except (v2.InvalidProfile, OSError, ValueError, RecursionError):
        # Never echo input paths, profile IDs, values, or exception messages.
        print('{"status": "REJECTED"}')
        return 2


if __name__ == '__main__':
    sys.exit(main())
