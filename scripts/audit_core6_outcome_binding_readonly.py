"""Offline Core6 adapter: latest saved target only, no calendar/PIT inference.

Reuse the health audit's evaluator and sealed forecast reader. Only a single
manifest-registered normalized document and its fixed-name raw PDF are added to
its read set. Checksums establish local consistency, not external authenticity.
Unknown admission/availability/action evidence fails closed. No history repair,
threshold fitting, private authentication, persistence or acquisition occurs.
"""
from datetime import datetime
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat

from scripts import audit_forward_health_readonly as health
from engine.minimal_trial import classify

PARSED = 'data/outcome_parsed/jpx/'
INBOX = 'data/outcome_input/manual_jpx/'
ERRORS = (ValueError, KeyError, TypeError, OSError, OverflowError, RecursionError)


class Rejected(ValueError):
    """Only internally chosen, fixed reason codes may reach the report."""


def require(condition, code):
    if not condition:
        raise Rejected(code)


class BindingStore(health.ReadOnlyStore):
    """Extend existing safe IO only for target-specific registered source files."""

    def __init__(self):
        super().__init__()
        self.extra = set()

    def register(self, target, normalized):
        health._day(target)
        require(isinstance(normalized, str) and re.fullmatch(
            re.escape(PARSED + target) + r'_[A-Za-z0-9_-]{1,100}\.json', normalized),
            'SOURCE_PATH_REJECTED')
        raw = INBOX + 'stq_' + target.replace('-', '') + '.pdf'
        self.extra.update((normalized, raw))
        return raw

    def read(self, relative, *, verifying=False):
        # Restrict even inherited paths to this adapter's minimal allowlist.
        base_allowed = relative == health.MANIFEST or re.fullmatch(
            re.escape(health.DAILY) + '/' + health.DAY + '/OFFICIAL/' + health.TICKER
            + r'/(forecast|receipt)\.(json|sha256)', relative)
        if relative not in self.extra:
            require(base_allowed, 'SOURCE_PATH_REJECTED')
            return super().read(relative, verifying=verifying)
        path = self.root / relative
        with health.storage.secure_directory(path.parent) as directory:
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, 'rb') as stream:
                before = os.fstat(fd)
                require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1
                        and before.st_size <= health.MAX_BYTES, 'SOURCE_FILE_REJECTED')
                body = stream.read(health.MAX_BYTES + 1)
                after = os.fstat(fd)
                require(len(body) == before.st_size and
                        (before.st_size, before.st_mtime_ns, before.st_ctime_ns) ==
                        (after.st_size, after.st_mtime_ns, after.st_ctime_ns), 'SOURCE_CHANGED')
        digest = hashlib.sha256(body).hexdigest()
        require(relative not in self.hashes or self.hashes[relative] == digest, 'SOURCE_CHANGED')
        if not verifying:
            self.total += len(body)
            require(self.total <= health.MAX_TOTAL_BYTES, 'READ_BUDGET_EXCEEDED')
            self.hashes[relative] = digest
        return body


def bind(forecasts, parsed, entry, *, normalized_hash, raw_hash, now):
    """Pure conversion from independently read, checksum-bound official O/C.

    threshold() / classify() in minimal_trial and threshold_spec.json define
    return=close/open-1, inclusive +/- boundaries. The forecast's frozen feature
    holds T_final (forward_trial_forecast verifies this); never recompute it.
    retrieved_at is an observation time, NOT proof of forecast-time availability.
    """
    health.evaluate_core6(forecasts, [])
    require(len(forecasts) == 6 and {f['ticker'] for f in forecasts} == set(health.CORE)
            and len({f['forecast_id'] for f in forecasts}) == 6,
            'FORECAST_CORE6_IDENTITY_INVALID')
    target = forecasts[0]['target_session']
    require(all(f['target_session'] == target for f in forecasts), 'TARGET_MISMATCH')
    require(all(f['threshold_version'] == 'short-oc-p33-v1' for f in forecasts),
            'UNKNOWN_THRESHOLD')
    now = health._stamp(now)
    close = health._stamp(target + 'T15:30:00+09:00')
    require(close <= now, 'FUTURE_TARGET')
    require(entry['session_date'] == parsed['session_date'] == target, 'TARGET_MISMATCH')
    require(entry.get('normalized_output_sha256') == normalized_hash
            and re.fullmatch('[a-f0-9]{64}', raw_hash or '')
            and entry.get('sha256') == parsed.get('source_file_hash') ==
            parsed.get('source_file_hash_after') == raw_hash, 'MANIFEST_CHECKSUM_MISMATCH')
    require(entry.get('parser_status') == entry.get('schema_validation') == 'PASS'
            and type(entry.get('core6_count')) is int and entry['core6_count'] == 6
            and parsed.get('normalized_schema_validation') == 'PASS'
            and parsed.get('manual_file_integrity') == 'PASS'
            and parsed.get('core6_extraction') == '6/6'
            and type(parsed.get('duplicate_count')) is int and parsed['duplicate_count'] == 0,
            'MANIFEST_VALIDATION_FAILED')
    require(parsed.get('OUTCOME_SCORING_SOURCE_VALIDATED') is True
            and parsed.get('status', 'PASS') == 'PASS', 'SOURCE_NOT_VALIDATED')
    require(entry.get('corporate_action_flag') == 'NONE_CONFIRMED'
            and all(entry.get(k) is False for k in (
                'data_conflict', 'parser_error', 'manual_review', 'scoring_discrepancy', 'schema_migration')),
            'UNSAFE_SOURCE_FLAGS')
    observed = health._stamp(parsed['retrieved_at'])
    downloaded = health._stamp(entry['downloaded_at'])
    parsed_at = health._stamp(entry['parsed_at'])
    require(close <= downloaded <= observed <= parsed_at <= now, 'AVAILABILITY_INVALID')
    rows = parsed['records']
    require(isinstance(rows, list) and len(rows) == 6
            and {r['ticker'] for r in rows} == set(health.CORE), 'RECORDS_CORE6_INVALID')
    index = {}
    for row in rows:
        require(row['session_date'] == target and row['source_file_hash'] == raw_hash
                and row['series_type'] == 'RAW_OHLC'
                and row['provider'] == 'JPX_DAILY_REPORT'
                and row['open_semantics'] == 'OFFICIAL_SESSION_OPEN'
                and row['close_semantics'] == 'OFFICIAL_SESSION_CLOSE', 'ROW_PROVENANCE_INVALID')
        require(row.get('corporate_action_status') == 'NONE_CONFIRMED'
                and row.get('flags') == [], 'UNSAFE_ROW_FLAGS')
        require(health._stamp(row['retrieved_at']) == observed, 'AVAILABILITY_INVALID')
        prices = [row[k] for k in ('open', 'high', 'low', 'close')]
        require(all(type(v) in (int, float) and math.isfinite(v) for v in prices), 'INVALID_PRICE')
        o, h, l, c = prices
        require(0 < l <= min(o, c) <= max(o, c) <= h, 'INVALID_PRICE')
        norm = row['normalized_observation']
        require(all(norm[k] == row[k] and type(norm[k]) in (int, float) for k in
                    ('open', 'high', 'low', 'close'))
                and norm['symbol'] == row['ticker'] and norm['session_date'] == target
                and norm['exchange'] == 'XTKS' and norm['currency'] == 'JPY'
                and norm['series_type'] == 'RAW_OHLC'
                and norm['normalization']['basis_session'] == target, 'NORMALIZED_ROW_MISMATCH')
        require(norm.get('quality_flags') == [], 'UNSAFE_ROW_FLAGS')
        index[row['ticker']] = row
    outcomes = []
    for f in forecasts:
        row = index[f['ticker']]
        outcomes.append(dict(schema_version='audit-observed-outcome-v1',
                             **{k: f[k] for k in ('forecast_id', 'ticker', 'target_session', 'threshold_version')},
                             actual_class=classify(row['close'] / row['open'] - 1,
                                                   f['derived_features']['threshold']),
                             observed_at=parsed['retrieved_at']))
    return outcomes


def audit_local(store, *, now=None):
    now = health._stamp(now if now is not None else datetime.now(health.JST))
    report = dict(status='NOT_MEASURABLE', target_session=None, forecast_count=0,
                  matching_manifest_count=0, connection_attempt_count=0,
                  normalized_document_count=0, joined_outcome_count=0,
                  brier=None, reason='NO_FORECASTS')
    try:
        days = [health._day(n) for n in store.names(health.DAILY) if re.fullmatch(health.DAY, n)]
        if not days:
            return report
        target = max(days)
        report['target_session'] = target
        forecasts = []
        for ticker in sorted(health.CORE):
            folder = health.DAILY + '/' + target + '/OFFICIAL/' + ticker
            forecast = store.sealed(folder + '/forecast.json')
            require(forecast['ticker'] == ticker and forecast['target_session'] == target,
                    'FORECAST_PATH_MISMATCH')
            receipt = store.sealed(folder + '/receipt.json')
            require(receipt == health.storage._daily_receipt(
                forecast, store.hashes[folder + '/forecast.json']), 'FREEZE_BINDING_MISMATCH')
            forecasts.append(forecast)
        health.evaluate_core6(forecasts, [])
        report['forecast_count'] = len(forecasts)
        require(health._stamp(target + 'T15:30:00+09:00') <= now, 'FUTURE_TARGET')
        require(all(f['threshold_version'] == 'short-oc-p33-v1' for f in forecasts), 'UNKNOWN_THRESHOLD')
        manifest = store.json(health.MANIFEST)
        require(manifest.get('schema_version') == '1.0' and isinstance(manifest.get('entries'), list),
                'MANIFEST_SCHEMA_INVALID')
        entries = [e for e in manifest['entries'] if health._day(e['session_date']) == target]
        report['matching_manifest_count'] = len(entries)
        require(entries, 'TARGET_OUTCOME_NOT_REGISTERED')
        require(len(entries) == 1, 'DUPLICATE_TARGET_DOCUMENTS')
        entry = entries[0]
        report['connection_attempt_count'] = 1
        relative = entry['normalized_output_path']
        raw = store.register(target, relative)
        parsed = store.json(relative)
        report['normalized_document_count'] = 1
        store.read(raw)
        outcomes = bind(forecasts, parsed, entry, normalized_hash=store.hashes[relative],
                        raw_hash=store.hashes[raw], now=now)
        evaluated = health.evaluate_core6(forecasts, outcomes)
        report.update(status=evaluated['brier']['status'], brier=evaluated['brier']['value'],
                      joined_outcome_count=evaluated['joined_outcome_count'], reason='VERIFIED_BINDING')
    except Rejected as error:
        report['reason'] = str(error)
    except FileNotFoundError:
        report['reason'] = 'REQUIRED_ARTIFACT_ABSENT'
    except ERRORS:
        report['reason'] = 'SAFE_READ_OR_SCHEMA_REJECTED'
    finally:
        # Recheck even rejected/absent source reports; never publish a stale score.
        try:
            store.verify_unchanged()
        except ERRORS:
            report.update(status='NOT_MEASURABLE', brier=None, joined_outcome_count=0,
                          reason='READ_SET_CHANGED')
    return report


def main():
    try:
        report = audit_local(BindingStore())
    except ERRORS:
        report = dict(status='NOT_MEASURABLE', reason='SAFE_READ_OR_SCHEMA_REJECTED')
    print(json.dumps(report, sort_keys=True, allow_nan=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
