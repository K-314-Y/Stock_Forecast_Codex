"""Exclusive, atomic research writes; never an Official storage route."""
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path

from .specs import digest

SCANNER_ROOT = Path(__file__).resolve().parents[1]


def safe_path(*parts):
    path = SCANNER_ROOT.joinpath(*parts)
    if not path.is_relative_to(SCANNER_ROOT) or any(p in ('.', '..') for p in path.parts):
        raise ValueError('RESEARCH_PATH_REQUIRED')
    for component in (path, *path.parents):
        if component.is_symlink():
            raise ValueError('SYMLINK_REJECTED')
    return path


def artifact_path(kind, key):
    if kind not in ('rankings', 'outcomes', 'reviews') or not re.fullmatch(r'[A-Za-z0-9_-]+', key):
        raise ValueError('INVALID_RESEARCH_ARTIFACT_KEY')
    return safe_path('forward_shadow', kind, key + '.json')


def file_hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def write_once(path, payload, before_publish=None):
    """Publish a complete inode with link(2), which cannot replace an existing target."""
    path = Path(path)
    if path != safe_path(*path.relative_to(SCANNER_ROOT).parts):
        raise ValueError('RESEARCH_PATH_REQUIRED')
    value = dict(payload, artifact_hash=digest(payload))
    content = (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2,
                          allow_nan=False) + '\n').encode('utf-8')
    path.parent.mkdir(parents=True, exist_ok=True)
    # A duplicate, including a dangling symlink, must fail without touching its bytes.
    safe_path(*path.relative_to(SCANNER_ROOT).parts)
    fd, temporary = tempfile.mkstemp(prefix='.pending-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(content)
            stream.flush()
            os.fchmod(stream.fileno(), 0o444)
            os.fsync(stream.fileno())
        if before_publish is not None:
            before_publish()
        os.link(temporary, path)
        dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        os.unlink(temporary)
    return path


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('DUPLICATE_JSON_KEY')
        result[key] = value
    return result


def read_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8'), object_pairs_hook=_unique_object,
                      parse_constant=lambda _: (_ for _ in ()).throw(ValueError('NONFINITE_JSON')))


def read_artifact(path):
    path = safe_path(*Path(path).relative_to(SCANNER_ROOT).parts)
    value = read_json(path)
    expected = value.pop('artifact_hash', None)
    if digest(value) != expected:
        raise ValueError('ARTIFACT_HASH_MISMATCH')
    value['artifact_hash'] = expected
    return value
