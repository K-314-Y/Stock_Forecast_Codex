"""Bounded offline inventory plus pure, explicitly bound evaluation APIs.

Run: PYTHONDONTWRITEBYTECODE=1 python3 -B -m scripts.audit_forward_health_readonly
The CLI accepts no paths, reads only the fixed repository allowlist, and emits
aggregate JSON. It never follows artifact references, invokes a runner, checks
private authentication, creates receipts, or treats mtime as forecast time.

Core6 targets the open-to-close return of target_session (the session following
the feature session), NOT target_session plus one. An operational expected-day
list is a separate input; neither weekdays nor an exchange calendar establish it.
The in-memory outcome contract below is for callers with independently verified
labels. No adapter from an unknown saved outcome schema is silently invented.
"""
from contextlib import contextmanager
from datetime import date, datetime
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import statistics
from zoneinfo import ZoneInfo

from engine import forward_storage as storage
from engine.forward_artifacts import strict_json
from engine.minimal_trial import CLASSES, CORE
from engine.parallel_data import probability_valid
from research.scanner.evaluation import spearman


FIXED_ROOT = Path.home() / 'ドキュメント' / '13_株価予測'
JST = ZoneInfo('Asia/Tokyo')
UNKNOWN = 'UNKNOWN'
BASELINES = ('base_rate', 'momentum', 'ma_trend')
DAILY = 'data/forecasts/daily_forward_v1'
LEGACY = 'data/forecasts/primary_forward_trial_v1'
SCANNER = 'research/scanner/forward_shadow'
MANIFEST = 'data/outcome_input/manual_jpx/retention_manifest.json'
MAX_BYTES = 2_000_000
MAX_TOTAL_BYTES = 32_000_000
MAX_ENTRIES = 4096
DAY = r'\d{4}-\d{2}-\d{2}'
EXPORT = r'official_forecast(?:_[A-Za-z0-9_.-]{1,100})?'
TICKER = '(?:' + '|'.join(CORE) + ')'


def _day(value):
    if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
        raise ValueError('INVALID_SESSION')
    return value


def _stamp(value):
    stamp = datetime.fromisoformat(value) if isinstance(value, str) else value
    if not isinstance(stamp, datetime) or stamp.tzinfo is None or stamp.utcoffset() is None:
        raise ValueError('AWARE_TIMESTAMP_REQUIRED')
    return stamp.astimezone(JST)


def before_cutoff(timestamp, target_session, system):
    """Same target day; equality is excluded, including alternate UTC offsets."""
    clock = {'core6': '08:45:00', 'scanner': '08:15:00'}[system]
    target = _day(target_session)
    stamp = _stamp(timestamp)
    return (stamp.date().isoformat() == target
            and stamp < _stamp(target + 'T' + clock + '+09:00'))


def _probabilities(value):
    if not isinstance(value, dict):
        raise ValueError('INVALID_PROBABILITIES')
    probability_valid(value)
    if not math.isclose(sum(value.values()), 1, rel_tol=0, abs_tol=1e-12):
        raise ValueError('INVALID_PROBABILITIES')
    return value


def _loss(probabilities, label):
    p = _probabilities(probabilities)
    if label not in CLASSES:
        raise ValueError('INVALID_LABEL')
    return (sum((p[c] - int(c == label)) ** 2 for c in CLASSES),
            -math.log(p[label]) if p[label] > 0 else None)


def _metric(value, reason):
    return dict(status='MEASURABLE' if value is not None else 'NOT_MEASURABLE',
                value=value, reason=None if value is not None else reason)


def _calendar(days):
    if not isinstance(days, (list, tuple)) or not days:
        raise ValueError('INVALID_CALENDAR')
    if list(days) != sorted(set(_day(d) for d in days)):
        raise ValueError('INVALID_CALENDAR')
    return list(days)


def operational_coverage(observed_days, expected_days=None):
    """No schedule is inferred from observed data, file dates, or weekdays."""
    observed = set(_day(d) for d in observed_days)
    if expected_days is None:
        return dict(expected_days=UNKNOWN, observed_expected_days=UNKNOWN,
                    uptime=UNKNOWN, reason='EXPECTED_TRADING_DAYS_NOT_SUPPLIED')
    expected = set(_calendar(expected_days))
    return dict(expected_days=len(expected), observed_expected_days=len(observed & expected),
                uptime=len(observed & expected) / len(expected), reason=None)


def evaluate_core6(forecasts, outcomes, *, trading_sessions=None, expected_days=None):
    """Pure API: daily-v1 forecasts and explicit audit-observed-outcome-v1 labels.

    Outcomes require forecast_id, ticker, target_session, threshold_version,
    actual_class and observed_at >= that session's 15:30 JST. Baselines come
    exclusively from the saved forecast, never estimated from these outcomes.
    Loss deltas use identical paired subsets; negative means model is better.
    Invalid or duplicate inputs raise fixed-code errors; missing data stays unknown.
    """
    days = _calendar(trading_sessions) if trading_sessions is not None else None
    index = {}
    for outcome in outcomes:
        if outcome.get('schema_version') != 'audit-observed-outcome-v1':
            raise ValueError('OUTCOME_SCHEMA_UNSUPPORTED')
        key = (outcome['forecast_id'], outcome['ticker'], _day(outcome['target_session']))
        if key in index:
            raise ValueError('DUPLICATE_OUTCOME')
        if (outcome['actual_class'] not in CLASSES
                or _stamp(outcome['observed_at']) < _stamp(key[2] + 'T15:30:00+09:00')):
            raise ValueError('INVALID_OUTCOME')
        index[key] = outcome
    seen, slots, observed, losses = set(), set(), set(), []
    paired = {name: [] for name in BASELINES}
    next_session_verified = 0
    baseline_available = 0
    for forecast in forecasts:
        storage.validate_daily_forecast(forecast)
        if forecast['role'] != 'OFFICIAL':
            raise ValueError('OFFICIAL_REQUIRED')
        _probabilities(forecast['probabilities'])
        key = (forecast['forecast_id'], forecast['ticker'], forecast['target_session'])
        slot = (key[1], key[2])
        if key in seen or slot in slots:
            raise ValueError('DUPLICATE_FORECAST')
        seen.add(key)
        slots.add(slot)
        observed.add(key[2])
        if not before_cutoff(forecast['freeze_time'], key[2], 'core6'):
            raise ValueError('CUTOFF_NOT_SATISFIED')
        table = forecast.get('baseline_snapshot')
        if table is not None:
            for p in table.values():
                _probabilities(p)
            baseline_available += 1
        if days is not None:
            previous = forecast['input_references']['JP_EQUITY_PRICE_FEATURES']['session']
            if (previous not in days or key[2] not in days
                    or days.index(key[2]) != days.index(previous) + 1):
                raise ValueError('NEXT_TRADING_SESSION_MISMATCH')
            next_session_verified += 1
        outcome = index.get(key)
        if outcome is None:
            continue
        if outcome['threshold_version'] != forecast['threshold_version']:
            raise ValueError('OUTCOME_THRESHOLD_MISMATCH')
        model = _loss(forecast['probabilities'], outcome['actual_class'])
        losses.append(model)
        for name in BASELINES:
            if table is not None:
                paired[name].append((model, _loss(table[name], outcome['actual_class'])))
    result = dict(target_days=len(observed) if observed else UNKNOWN,
                  forecast_count=len(seen) if seen else UNKNOWN,
                  joined_outcome_count=len(losses) if seen else UNKNOWN,
                  baseline_available_count=baseline_available if seen else UNKNOWN,
                  next_session_verified_count=next_session_verified if days is not None else UNKNOWN,
                  next_session_reason=None if days is not None else 'TRADING_CALENDAR_NOT_SUPPLIED',
                  coverage=operational_coverage(observed, expected_days),
                  brier=_metric(statistics.mean(p[0] for p in losses) if losses else None,
                                'NO_JOINED_OUTCOMES'),
                  log_loss=_metric(statistics.mean(p[1] for p in losses)
                                   if losses and all(p[1] is not None for p in losses) else None,
                                   'ZERO_PROBABILITY_NO_CLIPPING' if losses else 'NO_JOINED_OUTCOMES'),
                  baseline_comparison={})
    for name, pairs in paired.items():
        complete_log = pairs and all(a[1] is not None and b[1] is not None for a, b in pairs)
        reason = 'NO_PAIRED_BASELINE_OUTCOMES'
        result['baseline_comparison'][name] = dict(
            paired_count=len(pairs),
            brier_delta=_metric(statistics.mean(a[0] - b[0] for a, b in pairs) if pairs else None, reason),
            log_loss_delta=_metric(statistics.mean(a[1] - b[1] for a, b in pairs)
                                   if complete_log else None,
                                   'ZERO_PROBABILITY_NO_CLIPPING' if pairs else reason))
    return result


def evaluate_ranking(ranking, outcome=None, *, upper_fraction=.2):
    """Pure normalized API; larger score ranks higher, returns are signed O/C.

    Both inputs explicitly bind target_session and universe_id; outcome also
    binds ranking_id. Require the complete same universe, no survivor subset.
    Average ranks are reused from Scanner's Spearman implementation. Include all
    scores tied at the ceil(n*fraction) boundary in the upper-quantile mean.
    frozen_at means publication time in this API, not preparation or file mtime.
    """
    if ranking.get('schema_version') != 'audit-ranking-v1':
        raise ValueError('RANKING_SCHEMA_UNSUPPORTED')
    target = _day(ranking['target_session'])
    if not before_cutoff(ranking['frozen_at'], target, 'scanner'):
        raise ValueError('CUTOFF_NOT_SATISFIED')
    if type(upper_fraction) not in (int, float) or not 0 < upper_fraction <= 1:
        raise ValueError('INVALID_QUANTILE')
    for key in ('ranking_id', 'universe_id'):
        if not isinstance(ranking[key], str) or not ranking[key]:
            raise ValueError('RANKING_IDENTITY_REQUIRED')

    def rows_index(rows, field):
        result = {}
        for row in rows:
            ticker, value = row['ticker'], row[field]
            if (not isinstance(ticker, str) or not ticker or ticker in result
                    or type(value) not in (int, float) or not math.isfinite(value)):
                raise ValueError('INVALID_RANKING_ROWS')
            result[ticker] = value
        if not result:
            raise ValueError('EMPTY_UNIVERSE')
        return result

    scores = rows_index(ranking['rows'], 'score')
    result = dict(forecast_count=len(scores), joined_outcome_count=0,
                  rank_ic=_metric(None, 'OUTCOME_ABSENT'),
                  upper_quantile_return=_metric(None, 'OUTCOME_ABSENT'),
                  upper_quantile_count=UNKNOWN, tie_policy='INCLUDE_ALL_BOUNDARY_TIES')
    if outcome is None:
        return result
    if (outcome.get('schema_version') != 'audit-ranking-outcome-v1'
            or any(outcome[k] != ranking[k] for k in ('ranking_id', 'universe_id', 'target_session'))
            or outcome.get('return_basis') != 'SESSION_OPEN_TO_CLOSE'
            or _stamp(outcome['observed_at']) < _stamp(target + 'T15:30:00+09:00')):
        raise ValueError('RANKING_OUTCOME_BINDING_INVALID')
    returns = rows_index(outcome['rows'], 'realized_return')
    if set(scores) != set(returns):
        result['rank_ic'] = _metric(None, 'UNIVERSE_MISMATCH')
        result['upper_quantile_return'] = _metric(None, 'UNIVERSE_MISMATCH')
        return result
    cutoff = sorted(scores.values(), reverse=True)[math.ceil(len(scores) * upper_fraction) - 1]
    selected = [t for t, score in scores.items() if score >= cutoff]
    result.update(joined_outcome_count=len(scores), upper_quantile_count=len(selected),
                  rank_ic=_metric(spearman(list(scores.values()), [returns[t] for t in scores]),
                                  'CONSTANT_OR_INSUFFICIENT_RANKS'),
                  upper_quantile_return=_metric(statistics.mean(returns[t] for t in selected), None))
    return result


def _allowed(relative, *, directory=False):
    """Only specific formats; arbitrary JSON, raw, private and auth paths fail."""
    if not isinstance(relative, str) or Path(relative).is_absolute() or '..' in Path(relative).parts:
        return False
    if directory:
        patterns = [r'local_results', r'local_results/' + DAY,
                    r'local_results/' + DAY + '/' + EXPORT, re.escape(DAILY), re.escape(LEGACY),
                    re.escape(DAILY) + '/' + DAY, re.escape(DAILY) + '/' + DAY + '/OFFICIAL',
                    re.escape(DAILY) + '/' + DAY + '/OFFICIAL/' + TICKER,
                    re.escape(SCANNER) + '/(?:rankings|outcomes)']
    else:
        patterns = [re.escape(MANIFEST), r'local_results/' + DAY + '/' + EXPORT + '/result.json',
                    re.escape(DAILY) + '/' + DAY + '/OFFICIAL/' + TICKER
                    + r'/(?:forecast|receipt)\.(?:json|sha256)',
                    re.escape(SCANNER) + '/(?:rankings|outcomes)/' + DAY + r'\.json']
    return any(re.fullmatch(p, relative) for p in patterns)


class ReadOnlyStore:
    """Pinned no-follow directory traversal, bounded regular single-link reads."""

    def __init__(self, root=None):
        self.root = Path(root) if root is not None else FIXED_ROOT
        if self.root != FIXED_ROOT or not self.root.is_absolute() or '..' in self.root.parts:
            raise ValueError('ROOT_REJECTED')
        self.total = 0
        self.entry_count = 0
        self.hashes = {}
        self.inventories = {}
        with storage.secure_directory(self.root):
            pass

    @contextmanager
    def directory(self, relative):
        if not _allowed(relative, directory=True):
            raise ValueError('DIRECTORY_REJECTED')
        with storage.secure_directory(self.root / relative) as fd:
            yield fd

    def names(self, relative, *, verifying=False):
        try:
            with self.directory(relative) as fd:
                names = []
                with os.scandir(fd) as entries:
                    for entry in entries:
                        if len(names) >= MAX_ENTRIES:
                            raise ValueError('DIRECTORY_LIMIT')
                        names.append(entry.name)
                names.sort()
        except FileNotFoundError:
            names = []
        if verifying:
            if self.inventories[relative] != names:
                raise ValueError('DIRECTORY_CHANGED')
        else:
            self.entry_count += len(names)
            if self.entry_count > MAX_ENTRIES:
                raise ValueError('TOTAL_DIRECTORY_LIMIT')
            self.inventories[relative] = names
        return names

    def read(self, relative, *, verifying=False):
        if not _allowed(relative):
            raise ValueError('FILE_REJECTED')
        path = self.root / relative
        with storage.secure_directory(path.parent) as directory_fd:
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
            with os.fdopen(fd, 'rb') as stream:
                before = os.fstat(fd)
                if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > MAX_BYTES:
                    raise ValueError('FILE_TYPE_OR_SIZE_REJECTED')
                body = stream.read(MAX_BYTES + 1)
                after = os.fstat(fd)
                if (len(body) > MAX_BYTES or before.st_size != len(body)
                        or (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                        != (after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
                    raise ValueError('FILE_CHANGED_OR_OVERSIZED')
        digest = hashlib.sha256(body).hexdigest()
        if verifying:
            if self.hashes[relative] != digest:
                raise ValueError('READ_SET_CHANGED')
        else:
            self.total += len(body)
            if self.total > MAX_TOTAL_BYTES:
                raise ValueError('READ_BUDGET_EXCEEDED')
            if relative in self.hashes and self.hashes[relative] != digest:
                raise ValueError('READ_SET_CHANGED')
            self.hashes[relative] = digest
        return body

    def json(self, relative):
        value = strict_json(self.read(relative))
        if not isinstance(value, dict):
            raise ValueError('OBJECT_REQUIRED')
        return value

    def sealed(self, relative):
        body = self.read(relative)
        checksum = self.read(str(Path(relative).with_suffix('.sha256'))).decode('ascii').strip()
        if hashlib.sha256(body).hexdigest() != checksum:
            raise ValueError('CHECKSUM_MISMATCH')
        return strict_json(body)

    def verify_unchanged(self):
        for relative in self.hashes:
            self.read(relative, verifying=True)
        for relative in self.inventories:
            self.names(relative, verifying=True)


def audit_local(store):
    """Inspect only current documented stores. No arbitrary reference following.

    Existing JPX manifests are availability evidence, not a forecast-bound label
    schema. Matching entries are counted but never guessed into scored outcomes.
    Scanner prepared_at is not an actual publication timestamp. Consequently an
    existing Scanner artifact is inventoried but cannot silently pass the stricter
    exclusive publication cutoff required by this audit.
    """
    forecasts, target_days = [], set()
    candidate_count = invalid_count = sharing_files = sharing_rows = 0
    for day in store.names(DAILY):
        if not re.fullmatch(DAY, day):
            continue
        _day(day)
        for ticker in store.names(DAILY + '/' + day + '/OFFICIAL'):
            if ticker not in CORE:
                continue
            candidate_count += 1
            folder = DAILY + '/' + day + '/OFFICIAL/' + ticker
            try:
                forecast = store.sealed(folder + '/forecast.json')
                storage.validate_daily_forecast(forecast)
                if (forecast['target_session'] != day or forecast['ticker'] != ticker
                        or forecast['role'] != 'OFFICIAL'):
                    raise ValueError('STORAGE_KEY_MISMATCH')
                receipt = store.sealed(folder + '/receipt.json')
                expected = storage._daily_receipt(forecast, store.hashes[folder + '/forecast.json'])
                if receipt != expected:
                    raise ValueError('FREEZE_BINDING_MISMATCH')
                forecasts.append(forecast)
                target_days.add(day)
            except (ValueError, KeyError, TypeError, OSError, OverflowError, RecursionError):
                invalid_count += 1
    for day in store.names('local_results'):
        if not re.fullmatch(DAY, day):
            continue
        _day(day)
        for folder in store.names('local_results/' + day):
            if not re.fullmatch(EXPORT, folder):
                continue
            value = store.json('local_results/' + day + '/' + folder + '/result.json')
            if (value.get('schema_version') != 'local-forecast-results-v1'
                    or value.get('purpose') != 'SHARING_ONLY' or value.get('target_session') != day
                    or not isinstance(value.get('targets'), list)):
                raise ValueError('SHARING_SCHEMA_UNSUPPORTED')
            sharing_files += 1
            sharing_rows += len(value['targets'])
    try:
        manifest = store.json(MANIFEST)
        entries = manifest['entries']
        if manifest.get('schema_version') != '1.0' or not isinstance(entries, list):
            raise ValueError('MANIFEST_SCHEMA_UNSUPPORTED')
        matching = sum(_day(e['session_date']) in target_days for e in entries)
        manifest_count = len(entries)
    except FileNotFoundError:
        matching = manifest_count = UNKNOWN
    core = evaluate_core6(forecasts, [])
    core.update(candidate_artifact_count=candidate_count, invalid_artifact_count=invalid_count,
                sharing_file_count=sharing_files, sharing_row_count=sharing_rows,
                legacy_store_entry_count=len(store.names(LEGACY)),
                outcome_manifest_entry_count=manifest_count, matching_outcome_manifest_entries=matching,
                cutoff_verified_count=len(forecasts) if forecasts else UNKNOWN,
                outcome_reason=('TARGET_OUTCOME_NOT_REGISTERED' if matching == 0 else
                                'OUTCOME_MANIFEST_ABSENT' if matching == UNKNOWN else
                                'FORECAST_BOUND_OUTCOME_ADAPTER_REQUIRED'),
                integrity_scope='SCHEMA_CHECKSUM_FREEZE_BINDING_ONLY_NO_PRIVATE_AUTH')
    scanner_counts = {}
    for kind in ('rankings', 'outcomes'):
        names = store.names(SCANNER + '/' + kind)
        scanner_counts[kind] = sum(bool(re.fullmatch(DAY + r'\.json', name)) for name in names)
        # Refuse links, directories and oversize files even during an inventory.
        for name in names:
            if re.fullmatch(DAY + r'\.json', name):
                store.json(SCANNER + '/' + kind + '/' + name)
    scanner_reason = ('NO_SAVED_RANKINGS_IN_DOCUMENTED_STORE' if not scanner_counts['rankings']
                      else 'PUBLICATION_TIMESTAMP_AND_OUTCOME_BINDING_NOT_VERIFIED')
    scanner = dict(ranking_file_count=scanner_counts['rankings'],
                   outcome_file_count=scanner_counts['outcomes'],
                   target_days=UNKNOWN, forecast_count=UNKNOWN, joined_outcome_count=UNKNOWN,
                   cutoff_verified_count=UNKNOWN, coverage=operational_coverage([]),
                   rank_ic=_metric(None, scanner_reason), upper_quantile_return=_metric(None, scanner_reason))
    store.verify_unchanged()
    return dict(schema_version='forward-health-readonly-v1', scope='FIXED_LOCAL_ALLOWLIST_ONLY',
                read_set_unchanged=True, core6=core, scanner=scanner)


def main():
    try:
        summary = audit_local(ReadOnlyStore())
    except (ValueError, KeyError, TypeError, OSError, OverflowError, RecursionError):
        # Never interpolate exceptions, filenames, receipts or untrusted metadata.
        print(json.dumps(dict(status='NOT_MEASURABLE', reason='SAFE_READ_OR_SCHEMA_REJECTED')))
        return 1
    print(json.dumps(summary, sort_keys=True, allow_nan=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
