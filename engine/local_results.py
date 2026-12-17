"""Shareable projections of daily results; never Forecast inputs or authority."""
from datetime import date, datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import subprocess

from engine import forward_storage as storage
from engine import minimal_trial as core

SCHEMA_VERSION = 'local-forecast-results-v1'
FILES = ('summary.md', 'result.json', 'manifest.json')


def _json(value):
    return (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True,
                       allow_nan=False) + '\n').encode('utf-8')


def _code(value):
    """Only identifiers, never arbitrary metadata, error text or headers."""
    if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_.-]{1,100}', value):
        return value
    return None


def _hash(value, length=64):
    return value if isinstance(value, str) and re.fullmatch('[0-9a-f]{%d}' % length, value) else None


def _path(path, root):
    """No absolute user paths, credential paths, URL queries or path traversal."""
    path = Path(path)
    path = (path if path.is_absolute() else root / path).resolve()
    try:
        relative = path.relative_to(root.resolve()).as_posix()
    except ValueError:
        return None
    if (relative == '.' or any(part.startswith('.') for part in Path(relative).parts)
            or re.search(r'(?i)(credential|secret|password|cookie|token|api[_-]?key)', relative)
            or not re.fullmatch(r'[A-Za-z0-9_./-]+', relative)):
        return None
    return relative


def _reference(value, root):
    if value in ('EPHEMERAL_PREVIOUS_CLOSE', 'FROZEN_BASELINE_TABLES'):
        return value
    # Other opaque references/URLs are deliberately not exported verbatim.
    return _path(value, root) if isinstance(value, str) and (root / value).is_file() else None


class FreshCapture:
    """Retain only scalar quotes and hashes until verified against Freeze inputs."""

    def __init__(self, fetcher):
        self.fetcher = fetcher
        self.observations = {}
        self.callback_count = 0
        self.request_start = getattr(fetcher, 'request_count', None)

    def __call__(self, *, ticker, isin):
        self.callback_count += 1
        response = self.fetcher(ticker=ticker, isin=isin)
        try:
            value = response['structuredContent']['company_overview']['price']
            if type(value) in (int, float) and math.isfinite(value) and value > 0:
                digest = hashlib.sha256(core.canonical_bytes(response)).hexdigest()
                self.observations[(ticker, digest)] = value
        except (KeyError, TypeError, ValueError):
            pass  # Reporting must not affect the existing input validation.
        return response

    def metrics(self):
        finish = getattr(self.fetcher, 'request_count', None)
        measured = type(finish) is int and type(self.request_start) is int and finish >= self.request_start
        return dict(provider_request_count=finish - self.request_start if measured else (
                        0 if self.callback_count == 0 else None),
                    provider_request_count_basis='PROVIDER_TOOL_CALLS' if measured else (
                        'NO_CALLBACKS' if self.callback_count == 0 else 'CONNECTOR_NOT_INSTRUMENTED'),
                    provider_callback_count=self.callback_count)


def _counts(run, metrics):
    attempts = [a for a in run.get('attempts', []) if a.get('provider') != 'LOCAL']
    groups = {}
    for attempt in attempts:
        groups.setdefault((attempt.get('input'), attempt.get('target')), set()).add(attempt.get('route'))
    counts = dict(provider_request_count=(0 if not attempts else None),
                provider_request_count_basis='NO_ATTEMPTS' if not attempts else 'NOT_OBSERVED',
                provider_callback_count=None, **{
                    'retry_count': sum(a.get('attempt', 1) > 1 for a in attempts),
                    'retry_count_basis': 'RESOLVER_SAME_ROUTE_ADDITIONAL_ATTEMPTS',
                    'fallback_count': sum(max(0, len(routes) - 1) for routes in groups.values()),
                    'provider_route_attempt_count': len(attempts)})
    if metrics:
        for name in ('provider_request_count', 'provider_callback_count'):
            value = metrics.get(name)
            counts[name] = value if type(value) is int and value >= 0 else None
        counts['provider_request_count_basis'] = _code(metrics.get('provider_request_count_basis'))
    return counts


def _source_references(record, root):
    refs = []
    for concept, ref in sorted(record['input_references'].items()):
        refs.append(dict(input=_code(concept), provider=_code(ref['provider']), route=_code(ref['route']),
                         reference=_reference(ref['reference'], root), source_hash=_hash(ref['source_hash']),
                         session=ref['session'], observed_at=ref['observed_at'], available_at=ref['available_at'],
                         files=[dict(path=_path(path, root), sha256=_hash(digest))
                                for path, digest in sorted(ref['source_hashes'].items())]))
    return refs


def _row(run, ticker, root, observations):
    candidates = [r for r in run['records'] if r['role'] == 'OFFICIAL' and r['target'] == ticker]
    item = candidates[0] if len(candidates) == 1 else {}
    row = dict(target=ticker, status=item.get('status', 'NOT_RUN'),
               model_id=_code(item.get('model_id')), model_version=_code(item.get('version')),
               probabilities=None, final_class=None, fresh_price=None, fresh_price_currency=None,
               fresh_price_session=None, fresh_price_reason='NO_FROZEN_FORECAST_REFERENCE',
               source=None, freeze_status=item.get('forecast_status', 'NOT_RUN'),
               reason=_code(item.get('reason')) or (_code(run.get('reason')) if not item else None))
    ref = dict(target=ticker, canonical_artifact=None, freeze_receipt=None, source_input_references=[])
    if not item:
        row['reason'] = row['reason'] or ('OFFICIAL_MODEL_AMBIGUOUS' if candidates else 'TARGET_NOT_REQUESTED_OR_NO_OFFICIAL_MODEL')
    if item.get('status') != 'RUN':
        return row, ref
    folder = Path(item['path'])
    folder = folder if folder.is_absolute() else root / folder
    try:
        record = storage.read_daily_forecast(folder)
        if (record['target_session'] != run['target_session'] or record['target'] != ticker
                or record['role'] != 'OFFICIAL' or record['forecast_id'] != item['forecast_id']
                or record['git_commit'] != run['git_commit']):
            raise ValueError('CANONICAL_RUN_MISMATCH')
    except (ValueError, OSError, KeyError, TypeError):
        row.update(status='TARGET_SKIP', freeze_status='INVALID', reason='CANONICAL_ARTIFACT_UNAVAILABLE')
        return row, ref
    price_ref = record['input_references'].get('JP_EQUITY_PRICE_FEATURES')
    quote = observations.get((ticker, price_ref['source_hash'])) if price_ref else None
    row.update(probabilities=record['probabilities'], final_class=record.get('predicted_class'),
               freeze_status=record['freeze_status'], model_id=record['model_id'], model_version=record['model_version'])
    if type(quote) not in (int, float) or not math.isfinite(quote) or quote <= 0:
        quote = None
    if price_ref:
        row.update(source=dict(provider=_code(price_ref['provider']), route=_code(price_ref['route']),
                               reference=_reference(price_ref['reference'], root)),
                   fresh_price_session=price_ref['session'], fresh_price_currency='JPY',
                   fresh_price=quote, fresh_price_reason=None if quote is not None else 'EPHEMERAL_PRICE_NOT_RETAINED')
    ref.update(canonical_artifact=dict(path=_path(folder / 'forecast.json', root),
                                      sha256=core.sha256(folder / 'forecast.json')),
               freeze_receipt=dict(path=_path(folder / 'receipt.json', root),
                                   sha256=core.sha256(folder / 'receipt.json')),
               source_input_references=_source_references(record, root))
    return row, ref


def _summary(result):
    lines = ['# 日次Forecast共有結果', '', '共有・閲覧用。正式Forecast / Freeze artifactがsource of truth。', '',
             f"- target session: {result['target_session']}", f"- run id: {result['run_id']}",
             f"- 実行日時 JST: {result['executed_at_jst']}", f"- 実行日時 UTC: {result['executed_at_utc']}",
             f"- branch: {result['branch']}", f"- git commit: {result['git_commit']}",
             '- OFFICIAL_MODEL / version: ' + (', '.join(m['model_id'] + ' / ' + m['version'] for m in result['official_models']) or 'unavailable'),
             f"- status: {result['status']}", f"- cutoff UTC: {result['cutoff']}", '',
             '| Core6 | status | UP | FLAT | DOWN | final class | Fresh price (JPY) | source | Freeze | reason |',
             '|---|---|---:|---:|---:|---|---:|---|---|---|']
    for row in result['targets']:
        probabilities = row['probabilities'] or {}
        values = [f"{probabilities[c]:.2%}" if c in probabilities else '—' for c in ('UP', 'FLAT', 'DOWN')]
        source = row['source'] or {}
        lines.append('| ' + ' | '.join([row['target'], row['status'], *values, row['final_class'] or '—',
            str(row['fresh_price']) if row['fresh_price'] is not None else 'unavailable',
            ' / '.join(filter(None, (source.get('provider'), source.get('route')))) or '—',
            row['freeze_status'], row['reason'] or '—']) + ' |')
    lines += ['', 'Fresh price session・欠損理由:']
    lines += [f"- {r['target']}: {r['fresh_price_session'] or '—'} / {r['fresh_price_reason'] or 'AVAILABLE'}" for r in result['targets']]
    lines += ['', 'provider / retry:']
    lines += [f'- {name}: {value if value is not None else "unknown"}' for name, value in result['counts'].items()]
    if result.get('reason'):
        lines += ['', 'NOT_RUN / STOP reason: ' + result['reason']]
    lines += ['', '正式artifact参照・SHA-256は manifest.json。共有整合性は checksums.sha256。', '']
    return '\n'.join(lines).encode('utf-8')


def export_run(run, *, store=None, observations=None, metrics=None):
    """Read frozen sources, publish four files atomically, reuse an identical run.

    Callers using the low-level run_forward API can invoke this explicitly.
    No provider calls, canonical writes, moves, or deletes occur here.
    """
    root = core.ROOT.resolve()
    session, run_id = run['target_session'], run['run_id']
    if (date.fromisoformat(session).isoformat() != session
            or not isinstance(run_id, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,99}', run_id)):
        raise ValueError('LOCAL_RESULTS_KEY_INVALID')
    # The destination is fixed under this repository; no alternate result roots.
    base = root / 'local_results'
    if base.is_symlink():
        raise ValueError('LOCAL_RESULTS_SYMLINK_FORBIDDEN')
    parent = base / session
    if parent.is_symlink():
        raise ValueError('LOCAL_RESULTS_SYMLINK_FORBIDDEN')
    branch = run.get('branch')
    if branch is None:
        try:
            branch = subprocess.check_output(['git', 'branch', '--show-current'], cwd=root,
                                             text=True, stderr=subprocess.DEVNULL).strip() or 'DETACHED'
        except subprocess.CalledProcessError:
            branch = 'UNKNOWN'
    if not re.fullmatch(r'[A-Za-z0-9_./-]{1,200}', branch):
        branch = 'REDACTED'
    pairs = [_row(run, ticker, root, observations or {}) for ticker in core.CORE]
    for row, ref in pairs:
        ref.update(status=row['status'], freeze_status=row['freeze_status'], reason=row['reason'])
    models = sorted({(r['model_id'], r['model_version']) for r, _ in pairs if r['model_id'] and r['model_version']})
    result = dict(schema_version=SCHEMA_VERSION, purpose='SHARING_ONLY', target_session=session,
                  run_id=run_id, executed_at_jst=run.get('executed_at_jst'), executed_at_utc=run.get('executed_at_utc'),
                  branch=branch, git_commit=_hash(run.get('git_commit'), 40), cutoff=run.get('cutoff'),
                  status=('GLOBAL_STOP' if run['status'] == 'GLOBAL_STOP' else
                          'RUN' if any(r['status'] == 'RUN' for r, _ in pairs) else 'NOT_RUN'),
                  run_status=run['status'], reason=_code(run.get('reason')),
                  official_models=[dict(model_id=m, version=v) for m, v in models],
                  counts=_counts(run, metrics), targets=[row for row, _ in pairs])
    audit = Path(store or root / 'data/forecasts/daily_forward_v1') / 'runs' / run_id / 'run.json'
    audit_ref = None
    if audit.exists():
        saved = storage._read_daily_json(audit)
        if any(saved.get(k) != run.get(k) for k in ('run_id', 'target_session', 'git_commit', 'records', 'attempts')):
            raise ValueError('LOCAL_RESULTS_RUN_AUDIT_MISMATCH')
        audit_ref = dict(path=_path(audit, root), sha256=core.sha256(audit))
    manifest = dict(schema_version='local-forecast-manifest-v1', purpose='SHARING_ONLY',
                    canonical_source_of_truth='EXISTING_FORECAST_AND_FREEZE_ARTIFACTS',
                    target_session=session, run_id=run_id, git_commit=result['git_commit'],
                    export_git_commit=storage.code_commit(require_clean=False),
                    created_at=datetime.now(timezone.utc).isoformat(), run_audit=audit_ref,
                    artifacts=[ref for _, ref in pairs])
    payloads = {'summary.md': _summary(result), 'result.json': _json(result), 'manifest.json': _json(manifest)}
    with storage.locked(parent):
        first, alternate = parent / 'official_forecast', parent / ('official_forecast_' + run_id)
        destination = first
        for candidate in (first, alternate):
            if candidate.is_symlink():
                raise ValueError('LOCAL_RESULTS_SYMLINK_FORBIDDEN')
            if not candidate.exists():
                destination = candidate
                break
            existing = json.loads((candidate / 'result.json').read_bytes())
            if existing['run_id'] == run_id:
                # Re-export never silently replaces changed content or provenance.
                previous = json.loads((candidate / 'manifest.json').read_bytes())
                manifest['created_at'] = previous['created_at']
                manifest['export_git_commit'] = previous['export_git_commit']
                payloads['manifest.json'] = _json(manifest)
                _checksums(payloads)
                if any((candidate / name).read_bytes() != body for name, body in payloads.items()):
                    raise ValueError('LOCAL_RESULTS_EXISTING_RUN_CONFLICT')
                return _report(candidate, root, manifest)
        else:
            raise ValueError('LOCAL_RESULTS_RUN_ID_COLLISION')
        _checksums(payloads)
        def build(stage):
            for name, body in payloads.items():
                (stage / name).write_bytes(body)
        storage.commit(destination, build)
    return _report(destination, root, manifest)


def _checksums(payloads):
    payloads['checksums.sha256'] = ''.join(hashlib.sha256(payloads[name]).hexdigest() + '  ' + name + '\n'
                                            for name in FILES).encode('ascii')


def _report(folder, root, manifest):
    ignored = subprocess.run(['git', 'check-ignore', '-q', str(folder)], cwd=root, check=False,
                             stderr=subprocess.DEVNULL).returncode == 0
    return dict(path=str(folder), **{name.replace('.', '_'): str(folder / name) for name in (*FILES, 'checksums.sha256')},
                canonical_forecast_artifacts=[r['canonical_artifact']['path'] for r in manifest['artifacts']
                                              if r['canonical_artifact']], git_ignored=ignored)
