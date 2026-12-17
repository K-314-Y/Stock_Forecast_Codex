"""Read-only pre-Harness integrity checks; no scoring or input repair."""
from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import json
import math
from collections import Counter, defaultdict
from pathlib import Path

from .jquants_ingest import atomic_json
from .raw_schema import cross_day_diagnostic

FIELDS = ('open', 'high', 'low', 'close', 'volume', 'trading_value', 'adjustment_factor')


def file_digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def numeric(value):
    try:
        v = float(value)
        return v if math.isfinite(v) else None
    except (ValueError, TypeError):
        return None


def inspect_dataset(directory):
    root = Path(directory)
    manifest = json.loads((root / 'manifest.json').read_text(encoding='utf-8'))
    sessions = manifest['sessions']
    session_set = set(sessions)
    members = {m['ticker'] for m in manifest['members']}
    counts, missing, issues, examples = Counter(), Counter(), Counter(), defaultdict(list)
    observed_ohlc, positive_volume = Counter(), Counter()
    previous, raw_tickers = {}, set()
    last_day, seen = None, set()
    total = splits = 0
    continuity = []

    def flag(kind, row):
        issues[kind] += 1
        if len(examples[kind]) < 10:
            examples[kind].append(dict(session_date=row['session_date'], ticker=row['ticker']))

    with (root / 'bars.csv').open(encoding='utf-8', newline='') as stream:
        reader = csv.DictReader(stream)
        if not set(FIELDS + ('session_date', 'ticker')) <= set(reader.fieldnames or []):
            raise ValueError('RAW_INTEGRITY_COLUMNS_MISSING')
        for row in reader:
            total += 1
            day, ticker = row['session_date'], row['ticker']
            if day != last_day:
                if last_day and day < last_day:
                    raise ValueError('ACQUISITION_CSV_NOT_SESSION_SORTED')
                seen, last_day = set(), day
            if ticker in seen:
                flag('DUPLICATE_TICKER_SESSION', row)
            seen.add(ticker)
            counts[day] += 1
            raw_tickers.add(ticker)
            if day not in session_set:
                flag('BAR_OUTSIDE_CALENDAR', row)
            if ticker not in members:
                flag('BAR_OUTSIDE_MEMBERS', row)
            values = {f: numeric(row[f]) for f in FIELDS}
            for field, value in values.items():
                if value is None:
                    missing[field] += 1
            prices = [values[f] for f in ('open', 'high', 'low', 'close')]
            if all(v is not None for v in prices):
                observed_ohlc[day] += 1
                o, high, low, close = prices
                if min(prices) <= 0:
                    flag('NONPOSITIVE_OHLC', row)
                if not (high >= o and high >= close and low <= o and low <= close and high >= low):
                    flag('INVALID_RAW_OHLC', row)
            for field in ('volume', 'trading_value'):
                if values[field] is not None and values[field] < 0:
                    flag('NEGATIVE_' + field.upper(), row)
            if values['volume'] == 0:
                flag('ZERO_VOLUME', row)
            if values['volume'] is not None and values['volume'] > 0:
                positive_volume[day] += 1
            if any(v is None for v in prices) and values['volume'] not in (None, 0):
                flag('MISSING_OHLC_WITH_POSITIVE_VOLUME', row)
            factor = values['adjustment_factor']
            native_factor = numeric(row.get('source_adjustment_factor', row['adjustment_factor']))
            if native_factor is None or native_factor <= 0:
                flag('MISSING_OR_INVALID_ADJUSTMENT_FACTOR', row)
            if factor is None:
                if native_factor is not None and native_factor > 0:
                    flag('EFFECTIVE_FACTOR_UNKNOWN_NO_PREVIOUS_SOURCE_SESSION', row)
            elif factor is not None and factor <= 0:
                flag('MISSING_OR_INVALID_ADJUSTMENT_FACTOR', row)
            elif factor != 1:
                splits += 1
                if factor < .001 or factor > 1000:
                    flag('EXTREME_ADJUSTMENT_FACTOR_REVIEW', row)
                split = numeric(row.get('split'))
                if split is None or not math.isclose(split * factor, 1, rel_tol=1e-12):
                    flag('SPLIT_FACTOR_CONVERSION_MISMATCH', row)
                prior = previous.get(ticker)
                if prior and day in session_set and sessions.index(day) > 0 and prior['session_date'] != sessions[sessions.index(day)-1]:
                    flag('SPLIT_PRIOR_SESSION_NOT_ADJACENT_REVIEW', row)
                if prior and values['open'] and values['close'] and prior['close']:
                    # Factor is diagnostic only. Raw prices are never overwritten.
                    diagnostic = cross_day_diagnostic(prior['close'], values['open'], values['close'], factor)
                    gap_raw = diagnostic['raw_gap']
                    gap_factor_normalized = diagnostic['factor_normalized_gap']
                    entry = dict(session_date=day, ticker=ticker, prior_session=prior['session_date'],
                                 adjustment_factor=factor, raw_gap=gap_raw,
                                 factor_normalized_gap_diagnostic=gap_factor_normalized,
                                 raw_intraday=values['close'] / values['open'] - 1)
                    continuity.append(entry)
                    if abs(gap_factor_normalized) > .30:
                        flag('LARGE_FACTOR_NORMALIZED_GAP_REVIEW', row)
                else:
                    flag('SPLIT_CONTINUITY_NOT_OBSERVABLE', row)
            if values['close'] and values['close'] > 0:
                previous[ticker] = dict(session_date=day, close=values['close'])

    cached_calendar = None
    for path in sorted((root / 'raw').glob('*.json.gz')):
        with gzip.open(path, 'rt', encoding='utf-8') as stream:
            receipt = json.load(stream)
        if receipt['endpoint'] == '/markets/calendar':
            matching = sorted(r['Date'] for r in receipt['response']['data']
                              if str(r.get('HolDiv')) in ('1', '2') and sessions[0] <= r['Date'] <= sessions[-1])
            if matching == sessions:
                cached_calendar = str(path)
                break
    missing_sessions = sorted(session_set - set(counts))
    if manifest.get('provider') == 'KAGGLE_JPX_COMPETITION':
        check = manifest.get('calendar_check', {})
        if (check and not check.get('expected_but_unobserved') and not check.get('observed_on_closed_day')):
            cached_calendar = 'KAGGLE_OBSERVED_UNION_CROSSCHECKED_NATIONAL_HOLIDAYS_AND_JPX_CLOSURE_RULES'
    hard = ('DUPLICATE_TICKER_SESSION', 'BAR_OUTSIDE_CALENDAR', 'BAR_OUTSIDE_MEMBERS',
            'NONPOSITIVE_OHLC', 'INVALID_RAW_OHLC', 'NEGATIVE_VOLUME', 'NEGATIVE_TRADING_VALUE',
            'MISSING_OR_INVALID_ADJUSTMENT_FACTOR', 'SPLIT_FACTOR_CONVERSION_MISMATCH',
            'MISSING_OHLC_WITH_POSITIVE_VOLUME')
    result = dict(scope='PRE_HARNESS_RAW_INTEGRITY_ONLY_NO_SCANNER_PERFORMANCE',
        actual_period=[min(counts), max(counts)] if counts else None,
        calendar_sessions=len(sessions), observed_sessions=len(counts), missing_sessions=missing_sessions,
        raw_rows=total, raw_tickers=len(raw_tickers), manifest_members=len(members),
        missing_field_counts={f: missing[f] for f in FIELDS},
        missing_member_session_slots=len(members)*len(sessions)-total,
        missing_slot_interpretation='Includes pre-listing/post-delisting/non-trading; no automatic imputation',
        ticker_counts_by_session=dict(sorted(counts.items())),
        all_market_no_observed_ohlc_sessions=[s for s in sessions if observed_ohlc[s] == 0],
        all_market_no_positive_volume_sessions=[s for s in sessions if positive_volume[s] == 0],
        market_halt_20201001=dict(in_calendar='2020-10-01' in session_set,
            rows=counts['2020-10-01'], observed_ohlc=observed_ohlc['2020-10-01'], positive_volume=positive_volume['2020-10-01']),
        issue_counts=dict(issues), issue_examples=dict(examples),
        adjustment_events=splits, split_continuity=continuity,
        calendar_source_receipt=cached_calendar,
        universe_point_in_time_status=manifest['universe_point_in_time_status'],
        repairs_performed=False, test_performance_examined=False,
        passed=bool(total and cached_calendar and not missing_sessions and not any(issues[k] for k in hard)),
        input_sha256={f: file_digest(root/f)
                      for f in ('bars.csv', 'manifest.json')})
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    args = parser.parse_args()
    result = inspect_dataset(args.directory)
    atomic_json(args.directory / 'data_quality.json', result)
    print(json.dumps({k: result[k] for k in ('passed', 'raw_rows', 'raw_tickers', 'actual_period', 'issue_counts')}, ensure_ascii=False))
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
