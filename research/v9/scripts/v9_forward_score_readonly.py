"""Offline aggregate scoring of self-attested V9 freezes; never certifies outcomes.

The legacy float disagreement count is an unverified diagnostic over scoreable
rows with a defined V7 label. Brier scores use the exact Decimal label.
"""
import sys
sys.dont_write_bytecode = True
from pathlib import Path
if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import argparse
from datetime import datetime, time, timedelta
from decimal import Decimal, localcontext
import math
import os
import re
import stat
from scripts import v9_forward_blend_preregister as gate
from scripts import v7_forward_preregister as fwd
from scripts import v7_weekly_probability_shadow as v7

require = fwd.require
METHODS = {'ticker_shrunk', 'lightgbm_pilot30_v1', 'blend_lightgbm'}
HEX = re.compile('[0-9a-f]{64}')
BASE = dict(certification=False, official_allowed=False, model_promotion=False,
            real_trade=False, private_only=True, research_only=True,
            source_evidence_self_attested=True, independently_verified=False,
            artifact_created=False)


def trading_dates(signal):
    return gate.expected_target_dates(signal)


def timestamp(value):
    require(type(value) is str, 'CLOCK')
    result = datetime.fromisoformat(value)
    require(result.utcoffset() == timedelta(hours=9), 'CLOCK')
    return result


def validate_record(record):
    require(type(record) is dict, 'RECORD')
    allowed = {'asof', 'predictions', 'classes', 'alpha', 'training_weeks',
               'training_label_max_end', 'status', 'snapshot_sha256', 'model_sources',
               'model_sha256', 'cached_source_hash', 'timestamp_jst',
               'source_evidence_sha256', 'source_evidence_self_attested',
               'calendar_reference', 'target_observed', 'target_dates_unknown',
               'model_promotion', 'official_allowed', 'certification', 'private_only',
               'limitations', 'review'}
    require(set(record) <= allowed, 'RECORD_SCHEMA')
    for key in ('cached_source_hash', 'source_evidence_sha256'):
        if key in record:
            require(type(record[key]) is str and HEX.fullmatch(record[key]), 'HASH')
    if 'calendar_reference' in record:
        require(record['calendar_reference'] == gate.CALENDAR, 'CALENDAR')
    for key in ('limitations', 'review'):
        if key in record:
            require(type(record[key]) is str, 'METADATA')
    signal = record['asof']
    signal_day = fwd.iso_day(signal)
    require(signal_day > fwd.iso_day(fwd.CACHED_END), 'SIGNAL_NOT_AFTER_CACHE')
    trading_dates(signal)
    require(record['classes'] == list(v7.CLASSES) == ['FLAT', 'UP', 'DOWN'], 'CLASSES')
    require(type(record['alpha']) in (int, float) and record['alpha'] == .2, 'ALPHA')
    require(type(record['training_weeks']) is int and record['training_weeks'] >= 20, 'TRAINING')
    require(fwd.iso_day(record['training_label_max_end']) <= signal_day, 'CUTOFF')
    require(record['status'] == 'SELF_PREREGISTERED_RESEARCH_UNCERTIFIED', 'STATUS')
    for key, expected in dict(target_observed=False, target_dates_unknown=True,
                              official_allowed=False, certification=False,
                              model_promotion=False, private_only=True,
                              source_evidence_self_attested=True).items():
        require(record[key] is expected, 'FLAGS')
    require(type(record['snapshot_sha256']) is str and HEX.fullmatch(record['snapshot_sha256']), 'HASH')
    sources = record['model_sources']
    require(type(sources) is dict and bool(sources) and all(
        type(k) is str and bool(k) and type(v) is str and HEX.fullmatch(v)
        for k, v in sources.items()), 'SOURCES')
    require(record['model_sha256'] == fwd.digest(fwd.encoded(sources)), 'HASH')
    fwd.freshness(signal, timestamp(record['timestamp_jst']))
    predictions = record['predictions']
    require(type(predictions) is dict and gate.MIN_ACTIVE <= len(predictions) <= gate.POOL_SIZE,
            'PREDICTIONS')
    for code, methods in predictions.items():
        require(type(code) is str and bool(code) and type(methods) is dict
                and set(methods) == METHODS, 'METHODS')
        for p in methods.values():
            require(type(p) in (list, tuple) and len(p) == 3 and all(
                type(x) in (int, float) and math.isfinite(x) and x >= 0 for x in p)
                and abs(math.fsum(p)-1) <= 1e-12, 'VECTOR')
        require(all(abs(z-(.8*x+.2*y)) <= 1e-12 for x, y, z in zip(
            methods['ticker_shrunk'], methods['lightgbm_pilot30_v1'],
            methods['blend_lightgbm'])), 'BLEND')
    return predictions


def score(record, outcome, now):
    predictions = validate_record(record)
    now = gate.checked_now(now)
    require(timestamp(record['timestamp_jst']) <= now, 'CLOCK')
    result = dict(BASE, total_forecasts=len(predictions), scoreable=0,
                  missing=0, unverified_actions=0, ticker_brier=None,
                  blend_brier=None, delta=None, comparison=None, wins=0, losses=0, ties=0,
                  legacy_float_label_disagreement_count=0)
    if outcome is None:
        return dict(result, status='NO_TARGET_OUTCOMES')
    require(type(outcome) is dict and set(outcome) == {
        'signal', 'start_date', 'end_date', 'observed_at_jst', 'source', 'opens'}, 'OUTCOME')
    start, end = trading_dates(record['asof'])
    require((outcome['signal'], outcome['start_date'], outcome['end_date']) ==
            (record['asof'], start, end), 'DATES')
    observed = timestamp(outcome['observed_at_jst'])
    close = datetime.combine(fwd.iso_day(end), time(16), fwd.JST)
    require(close <= observed <= now and now >= close, 'FUTURE')
    source = outcome['source']
    require(type(source) is dict and set(source) == {
        'provider', 'rights', 'corporate_actions', 'evidence_sha256'}, 'SOURCE')
    require(type(source['provider']) is str and bool(source['provider'].strip())
            and source['rights'] == 'private_research_only'
            and source['corporate_actions'] == 'reviewed'
            and type(source['evidence_sha256']) is str
            and HEX.fullmatch(source['evidence_sha256']), 'SOURCE')
    rows = outcome['opens']
    require(type(rows) is list and len(rows) == len(predictions), 'PARITY')
    seen, baseline, blended = set(), [], []
    for row in rows:
        require(type(row) is dict and set(row) == {
            'Code', 'start_open', 'end_open', 'corporate_action'}, 'ROW')
        code = row['Code']
        require(type(code) is str and code in predictions and code not in seen, 'PARITY')
        seen.add(code)
        action = row['corporate_action']
        require(action in ('none', 'reviewed', 'unverified'), 'ACTION')
        a, b = row['start_open'], row['end_open']
        for value in (a, b):
            require(value is None or (type(value) in (int, float)
                    and math.isfinite(value) and value > 0), 'PRICE')
        if action == 'unverified':
            result['unverified_actions'] += 1
            continue
        if a is None or b is None:
            result['missing'] += 1
            continue
        legacy_return = b / a - 1
        with localcontext() as ctx:
            ctx.prec = 1000
            a, b = Decimal(str(a)), Decimal(str(b))
            label = 'UP' if b-a >= a/100 else 'DOWN' if b-a <= -a/100 else 'FLAT'
        if math.isfinite(legacy_return) and v7.classify(legacy_return) != label:
            result['legacy_float_label_disagreement_count'] += 1
        baseline.append(v7.brier(predictions[code]['ticker_shrunk'], label))
        blended.append(v7.brier(predictions[code]['blend_lightgbm'], label))
    n = len(baseline)
    if n:
        base, blend = math.fsum(baseline)/n, math.fsum(blended)/n
        delta = blend-base
        comparison = 'wins' if delta < -1e-12 else 'losses' if delta > 1e-12 else 'ties'
        result.update(scoreable=n, ticker_brier=base, blend_brier=blend,
                      delta=delta, comparison=comparison)
        result[comparison] = 1
    return dict(result, status='SCORED_UNCERTIFIED' if n else 'NO_SCOREABLE_TRUTH')


def read_private_json(path):
    path = Path(path).absolute()
    # Open every directory without following symlinks; pin parent via dir_fd.
    fd = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.parts[1:-1]:
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = nxt
        parent = os.fstat(fd)
        require(parent.st_uid == os.getuid() and stat.S_IMODE(parent.st_mode) == 0o700, 'PARENT')
        filefd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        with os.fdopen(filefd, 'rb') as stream:
            before = os.fstat(stream.fileno())
            require(stat.S_ISREG(before.st_mode) and before.st_uid == os.getuid()
                    and stat.S_IMODE(before.st_mode) == 0o600 and before.st_size <= 1024*1024, 'FILE')
            body = stream.read(1024*1024+1)
            stream.seek(0)
            again = stream.read(1024*1024+1)
            after = os.fstat(stream.fileno())
            linked = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
            signature = lambda s: (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns, s.st_mode, s.st_uid)
            require(len(body) == before.st_size and body == again and
                    signature(before) == signature(after) == signature(linked)
                    and signature(parent) == signature(os.fstat(fd)), 'CHANGED')
            return fwd.strict_json(body)
    finally:
        os.close(fd)


def score_files(frozen_path, outcome_path, now):
    record = read_private_json(frozen_path)
    require(Path(frozen_path).name == 'prereg_'+record['asof']+'_'+record['snapshot_sha256'][:8]+'.json', 'FILENAME')
    return score(record, read_private_json(outcome_path), now)


def main(argv=None):
    try:
        parser = gate.SafeParser(allow_abbrev=False)
        modes = parser.add_mutually_exclusive_group(required=True)
        modes.add_argument('--status', action='store_true')
        modes.add_argument('--score', action='store_true')
        parser.add_argument('--prereg')
        parser.add_argument('--outcomes')
        args = parser.parse_args(argv)
        require((args.status and args.prereg is None and args.outcomes is None) or
                (args.score and args.prereg and args.outcomes), 'ARGS')
        result = dict(BASE, status='NO_FROZEN_ACTUAL_OUTCOMES', scoreable=0) if args.status else score_files(
            args.prereg, args.outcomes, datetime.now(fwd.JST))
        print(fwd.encoded(result).decode())
        return 0
    except Exception:
        print(fwd.encoded(dict(BASE, status='REJECTED')).decode())
        return 2


if __name__ == '__main__':
    sys.exit(main())
