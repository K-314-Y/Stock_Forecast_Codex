"""Bounded, fixed-candidate audit. Never stages, imports candidates or writes files."""
import ast
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import stat
import subprocess
import sys
from urllib.parse import unquote, urlsplit

ALLOWLIST = (
    'config/personal_shadow_profile.schema.json',
    'config/personal_shadow_profile_v2.schema.json',
    'config/personal_shadow_factors_v1.json',
    'scripts/personal_shadow_profile.py',
    'scripts/personal_shadow_profile_v2.py',
    'scripts/personal_shadow_proposals.py',
    'tests/test_personal_shadow_profile.py',
    'tests/test_personal_shadow_profile_v2.py',
    'tests/test_personal_shadow_proposals.py',
    'examples/personal_shadow_profiles/balanced.json',
    'examples/personal_shadow_profiles/news_focus.json',
    'examples/personal_shadow_profiles/chart_focus.json',
    'examples/personal_shadow_profiles_v2/chart_news.json',
    'examples/personal_shadow_profiles_v2/multi_factor.json',
    'examples/personal_shadow_proposals/sample_hypothesis.json',
    'docs/PERSONAL_SHADOW_CODEX_GUIDE.md',
    'docs/PERSONAL_SHADOW_EXTENSIBLE_CODEX_GUIDE.md',
    'docs/PERSONAL_SHADOW_PROPOSAL_WORKFLOW.md',
    'docs/GEMINI_BEFORE_IMPLEMENTATION.md',
    'AGENTS.md',
    'scripts/audit_personal_shadow_release_readonly.py',
    'tests/test_audit_personal_shadow_release_readonly.py',
    'docs/PERSONAL_SHADOW_RELEASE_PLAN.md',
    '.gitignore',  # Required for the standalone local_results privacy contract.
)
MAX_BYTES = 64 * 1024
IMPORT_TARGETS = ALLOWLIST[3:9]
SECRET = re.compile(
    r'''(?im)\b(?:[\w-]*(?:token|secret|password|api[_-]?key)[\w-]*)["']?\s*[:=]\s*["'](?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{12,}|github_pat_[A-Za-z0-9_]{12,})["']''')
ABSOLUTE = re.compile(r'/home/[^\s/<>`]+|[A-Za-z]:\\Users\\[^\s\\<>`]+')


class UnsafePath(ValueError):
    pass


def valid_candidate(path):
    parts = PurePosixPath(path).parts
    return (path in ALLOWLIST and not path.startswith('/') and '\\' not in path
            and all(p not in ('.', '..', '.env', 'local_results', 'private_runs') for p in parts)
            and str(PurePosixPath(path)) == path)


def root_fd(root):
    """Walk from / without resolving symlinks; reject even a symlink ancestor."""
    root = Path(os.path.abspath(root))
    fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in root.parts[1:]:
            new = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = new
        return fd
    except BaseException:
        os.close(fd)
        raise


def read_candidate(root, path):
    if not valid_candidate(path):
        raise UnsafePath('NOT_ALLOWLISTED')
    fd = root_fd(root)
    try:
        parts = PurePosixPath(path).parts
        for part in parts[:-1]:
            new = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = new
        # NONBLOCK prevents a substituted FIFO from hanging before fstat.
        leaf = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        try:
            info = os.fstat(leaf)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise UnsafePath('NOT_REGULAR_OR_HARDLINK')
            if info.st_size > MAX_BYTES:
                raise UnsafePath('TOO_LARGE')
            with os.fdopen(leaf, 'rb', closefd=False) as stream:
                data = stream.read(MAX_BYTES + 1)
            if len(data) > MAX_BYTES:
                raise UnsafePath('TOO_LARGE')
            data.decode('utf-8')
            if b'\0' in data:
                raise UnsafePath('NOT_TEXT')
            after = os.fstat(leaf)
            if ((after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns,
                 after.st_ctime_ns, after.st_nlink) !=
                (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
                 info.st_ctime_ns, info.st_nlink)):
                raise UnsafePath('SOURCE_CHANGED_DURING_AUDIT')
            return data, format(stat.S_IMODE(info.st_mode), '04o')
        finally:
            os.close(leaf)
    finally:
        os.close(fd)


def git_metadata(root):
    def run(*args):
        return subprocess.check_output(['git', *args], cwd=root, stderr=subprocess.DEVNULL,
                                       timeout=15)
    def names(*args):
        return set(run(*args).decode('utf-8', errors='surrogateescape').rstrip('\0').split('\0')) - {''}
    try:
        head = run('rev-parse', '--verify', 'HEAD').decode().strip()
    except subprocess.CalledProcessError:
        # Fresh standalone git init has a valid symbolic branch but no commit.
        branch_ref = run('symbolic-ref', '-q', 'HEAD').decode().strip()
        if not branch_ref.startswith('refs/heads/'):
            raise
        head = 'UNBORN'
    return {
        'head': head,
        'staged': names('diff', '--cached', '--name-only', '-z'),
        'dirty': names('diff', '--name-only', '-z'),
        'tracked': names('ls-files', '--cached', '-z', '--', *ALLOWLIST),
        'untracked': names('ls-files', '--others', '--exclude-standard', '-z', '--', *ALLOWLIST),
    }


def import_codes(source, path):
    """Static recognition only, including the existing importlib file loader forms."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return {'PYTHON_SYNTAX'}
    codes = set()
    bindings = {n.targets[0].id: n.value for n in tree.body
                if isinstance(n, ast.Assign) and len(n.targets) == 1
                and isinstance(n.targets[0], ast.Name)}
    def target(node, seen=()):
        if isinstance(node, ast.Name) and node.id in bindings and node.id not in seen:
            return target(bindings[node.id], (*seen, node.id))
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            left, right = target(node.left, seen), target(node.right, seen)
            if left is not None and right is not None:
                return posixpath.join(left, right)
        expr = ast.unparse(node)
        if expr in ('Path(__file__).resolve().parents[1]',
                    'Path(__file__).absolute().parents[1]'):
            return ''
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == 'with_name' and ast.unparse(node.func.value) == 'Path(__file__)'
                and len(node.args) == 1):
            name = target(node.args[0], seen)
            if name is not None and '/' not in name and '\\' not in name:
                return str(PurePosixPath(path).parent / name)
        return None
    allowed_modules = {PurePosixPath(p).stem for p in ALLOWLIST if p.startswith('scripts/')}
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            modules = [n.name for n in node.names] if isinstance(node, ast.Import) else [node.module or '']
            for module in modules:
                # Also accept explicit scripts.<allowlisted module>, never arbitrary project modules.
                allowed = module in allowed_modules or module in {'scripts.' + m for m in allowed_modules}
                if (getattr(node, 'level', 0) or
                        (module.split('.')[0] not in sys.stdlib_module_names and not allowed)):
                    codes.add('IMPORT_OUTSIDE_ALLOWLIST')
        if isinstance(node, ast.Call):
            name = ast.unparse(node.func)
            if name.endswith('.spec_from_file_location'):
                resolved = target(node.args[1]) if len(node.args) > 1 else None
                if resolved not in ALLOWLIST:
                    codes.add('DYNAMIC_IMPORT_UNRESOLVED')
            elif name == '__import__' or name.endswith('.import_module'):
                codes.add('DYNAMIC_IMPORT_UNRESOLVED')
    return codes


def json_codes(value, path):
    codes = set()
    def walk(item):
        if isinstance(item, dict):
            for key, val in item.items():
                if key.lower() in ('ready', 'readiness', 'prediction_readiness'):
                    codes.add('READINESS_FIELD_PRESENT')
                if key == 'per_user_probabilities' and val is not None:
                    codes.add('PERSONAL_PROBABILITIES_PRESENT')
                walk(val)
        elif isinstance(item, list):
            for val in item:
                walk(val)
    if not path.endswith('.schema.json'):
        walk(value)
    if path.startswith('examples/personal_shadow_profiles_v2/'):
        if not isinstance(value, dict) or value.get('schema_version') != 'personal-shadow-profile-v2':
            codes.add('V2_SCHEMA_MISMATCH')
    return codes


def markdown_codes(source, path, present):
    codes = set()
    if ABSOLUTE.search(source):
        codes.add('PERSONAL_ABSOLUTE_PATH')
    if SECRET.search(source):
        codes.add('SECRET_LITERAL')
    # Snippet paths are not links and are never opened. Include reference-style links.
    links = re.findall(r'\[[^\]\n]*\]\(\s*<?([^\s)>]+)', source)
    links += re.findall(r'(?m)^\s*\[[^\]\n]+\]:\s*<?([^\s>]+)', source)
    for link in links:
        try:
            parsed = urlsplit(link)
        except ValueError:
            codes.add('INVALID_LINK')
            continue
        if parsed.scheme or parsed.netloc or not parsed.path:
            continue
        dest = unquote(parsed.path)
        if dest.startswith('/') or '\\' in dest:
            codes.add('ABSOLUTE_LINK')
            continue
        dest = posixpath.normpath(posixpath.join(str(PurePosixPath(path).parent), dest))
        if dest not in ALLOWLIST:
            codes.add('LINK_OUTSIDE_ALLOWLIST')
        elif dest not in present:
            codes.add('BROKEN_LINK')
    return codes


def audit(root, metadata=git_metadata):
    findings, manifest, contents = [], [], {}
    def finding(severity, code, path=None):
        item = {'severity': severity, 'code': code}
        if path in ALLOWLIST:
            item['path'] = path
        findings.append(item)
    git = None
    # Refuse an unsafe root before invoking even read-only Git.
    try:
        fd = root_fd(root)
        os.close(fd)
        git = metadata(root)
    except (OSError, ValueError, subprocess.SubprocessError):
        finding('ERROR', 'ROOT_OR_GIT_UNAVAILABLE')
    if git is not None:
        outside = len(git['staged'] - set(ALLOWLIST))
        if outside:
            finding('ERROR', 'STAGED_OUTSIDE_ALLOWLIST')
        for path in ALLOWLIST:
            try:
                raw, mode = read_candidate(root, path)
            except (OSError, ValueError) as exc:
                code = str(exc) if isinstance(exc, UnsafePath) else 'UNREADABLE_OR_UNSAFE'
                finding('ERROR', code, path)
                continue
            contents[path] = raw.decode('utf-8')
            state = ('NOT_COMMITTED' if path not in git['tracked'] else
                     'STAGED_AND_DIRTY' if path in git['staged'] and path in git['dirty'] else
                     'STAGED' if path in git['staged'] else
                     'TRACKED_DIRTY' if path in git['dirty'] else 'TRACKED_CLEAN')
            if path not in git['tracked'] and path not in git['untracked']:
                finding('WARNING', 'IGNORED_OR_GIT_STATE_UNKNOWN', path)
            manifest.append({'path': path, 'bytes': len(raw), 'sha256': hashlib.sha256(raw).hexdigest(),
                             'mode': mode, 'git_state': state})
        for path, source in contents.items():
            codes = set()
            # Secret literals can appear in JSON samples and Python source, not only docs.
            if SECRET.search(source):
                codes.add('SECRET_LITERAL')
            if path.endswith('.json'):
                try:
                    codes |= json_codes(json.loads(source), path)
                except (ValueError, RecursionError):
                    codes.add('INVALID_JSON')
            if path in IMPORT_TARGETS:
                codes |= import_codes(source, path)
            if path.endswith('.md'):
                codes |= markdown_codes(source, path, contents)
            for code in sorted(codes):
                finding('ERROR' if code in {'SECRET_LITERAL', 'READINESS_FIELD_PRESENT',
                                           'PERSONAL_PROBABILITIES_PRESENT', 'V2_SCHEMA_MISMATCH',
                                           'INVALID_JSON', 'PYTHON_SYNTAX'} else 'WARNING', code, path)
        # A metadata change during the audit invalidates its snapshot.
        try:
            if metadata(root) != git:
                finding('ERROR', 'GIT_CHANGED_DURING_AUDIT')
        except (OSError, ValueError, subprocess.SubprocessError):
            finding('ERROR', 'GIT_RECHECK_FAILED')
    findings.sort(key=lambda f: (f['severity'], f.get('path', ''), f['code']))
    status = ('BLOCKED' if any(f['severity'] == 'ERROR' for f in findings) else
              'WARNINGS' if findings else 'NOT_COMMITTED' if any(
                  m['git_state'] != 'TRACKED_CLEAN' for m in manifest) else 'AUDITED')
    return {'status': status, 'read_only': True, 'scope': 'PERSONAL_SHADOW_LOCAL_CONFIG_ONLY',
            'candidate_count': len(ALLOWLIST), 'manifest': manifest, 'findings': findings,
            'stage_total': len(git['staged']) if git is not None else None,
            'stage_outside_allowlist': len(git['staged'] - set(ALLOWLIST)) if git is not None else None,
            'scope_policy': {'multi_tenant': False, 'prediction_generated': False, 'official_mutated': False},
            'recommended_next_action': 'PREPARE_SEPARATE_CLEAN_REVIEW'}


def main():
    result = audit(Path(__file__).absolute().parents[1])
    print(json.dumps(result, ensure_ascii=True, sort_keys=True, indent=2))
    return 2 if result['status'] == 'BLOCKED' else 0


if __name__ == '__main__':
    sys.exit(main())
