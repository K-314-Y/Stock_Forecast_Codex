"""Private prospective V9 gate. Supervising chat reports Argon conditional GO.

No acquisition, retrospective forecasts, certification, or model promotion.
Calendar closures are pinned to the user-specified official JPX 2026/2027
stock calendar; provider/rights/corporate-action evidence remains self-attested.
"""
import sys
sys.dont_write_bytecode = True
from pathlib import Path
if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import argparse
from datetime import datetime, timedelta
import math
import os
import re
import stat
from scripts import v9_fixed_blend_diagnostic as blend
from scripts import v9_asof_pilot30_shadow as asof
from scripts import v7_forward_preregister as prereg
from scripts import v7_pilot30_expand_and_score as pilot

require = prereg.require
DEST = Path(__file__).resolve().parents[1] / 'forward_preregister_v9'
CALENDAR = 'https://www.jpx.co.jp/corporate/about-jpx/calendar/'
MIN_ACTIVE = 20
POOL_SIZE = 30
CLOSURES = {
    2026: set('08-11 09-21 09-22 09-23 10-12 11-03 11-23 12-31'.split()),
    2027: set('01-01 01-02 01-11 02-11 02-23 03-22 04-29 05-03 05-04 05-05 07-19 08-11 09-20 09-23 10-11 11-03 11-23 12-31'.split()),
}


def load_cache():
    ctx = pilot.context()
    new, hashes = pilot.load_saved(ctx)
    blocks = ctx['old'] + new
    pilot.validate_blocks(blocks, ctx['identity']['codes'], ctx['calendar'])
    sessions = ctx['calendar']
    require(len(blocks) == POOL_SIZE and len(sessions) == 379
            and sessions[0] == '2025-01-06' and sessions[-1] == '2026-07-24', 'CACHE_COVERAGE')
    return blocks, sessions, prereg.digest(prereg.encoded(dict(old=ctx['old_hashes'], new=hashes)))


def _is_equity_session(day):
    require(day.year in CLOSURES, 'UNVERIFIED_CALENDAR')
    return day.weekday() < 5 and day.strftime('%m-%d') not in CLOSURES[day.year]


def expected_target_dates(signal):
    """Return the first equity sessions in the two weeks after a trading Friday."""
    day = prereg.iso_day(signal)
    require(day.weekday() == 4 and _is_equity_session(day), 'SIGNAL_NOT_TRADING_FRIDAY')
    dates = []
    for offset in (3, 10):
        monday = day + timedelta(days=offset)
        weekdays = [monday + timedelta(days=i) for i in range(5)]
        sessions = [d for d in weekdays if _is_equity_session(d)]
        require(bool(sessions), 'UNVERIFIED_CALENDAR')
        dates.append(sessions[0].isoformat())
    return tuple(dates)


def suffix_calendar(signal):
    end = prereg.iso_day(signal)
    day = prereg.iso_day('2026-07-27')
    require(day <= end and end.year in CLOSURES, 'UNVERIFIED_CALENDAR')
    days = []
    while day <= end:
        if _is_equity_session(day):
            days.append(day.isoformat())
        day += timedelta(days=1)
    require(days and days[-1] == signal and end.weekday() == 4, 'SIGNAL_NOT_TRADING_FRIDAY')
    return days


def current_time():
    return datetime.now(prereg.JST)


def checked_now(now):
    require(isinstance(now, datetime) and now.tzinfo is not None
            and now.utcoffset() is not None, 'AWARE_CLOCK_REQUIRED')
    return now.astimezone(prereg.JST)


def validate_snapshot(value, cache, signal, now):
    original, historical, _ = cache
    require(prereg.iso_day(signal) <= checked_now(now).date(), 'FUTURE_SIGNAL')
    expected_target_dates(signal)
    require(type(value) is dict and set(value) == {'sessions', 'symbols', 'source'}, 'SCHEMA')
    source = value['source']
    require(type(source) is dict and set(source) == {
        'provider', 'rights', 'corporate_actions', 'calendar_reference', 'evidence_sha256'}, 'SOURCE_SCHEMA')
    require(type(source['provider']) is str and bool(source['provider'].strip())
            and source['rights'] == 'private_research_only'
            and source['corporate_actions'] == 'reviewed'
            and source['calendar_reference'] == CALENDAR
            and type(source['evidence_sha256']) is str
            and re.fullmatch('[0-9a-f]{64}', source['evidence_sha256']) is not None, 'SOURCE_NOT_QUALIFIED')
    sessions = value['sessions']
    require(type(sessions) is list and sessions == historical + suffix_calendar(signal), 'SESSION_CALENDAR')
    blocks = value['symbols']
    require(type(blocks) is list and len(blocks) == POOL_SIZE, 'EXACT30')
    for block, old in zip(blocks, original):
        require(type(block) is dict and set(block) == {'Code', 'rows'}
                and block['Code'] == old['Code'], 'CODE_ORDER')
        rows = block['rows']
        require(type(rows) is list and len(rows) == len(sessions), 'ROWS_LENGTH')
        for i, row in enumerate(rows):
            require(type(row) is dict and set(row) == {'O', 'C'}, 'ROW_SCHEMA')
            require((row['O'] is None and row['C'] is None) or all(
                type(row[k]) in (int, float) and math.isfinite(row[k]) and row[k] > 0
                for k in ('O', 'C')), 'INVALID_OHLC')
            if i < len(historical):
                require(all(row[k] == old['rows'][i][k] for k in ('O', 'C')), 'PREFIX_CHANGED')
    t = len(sessions)-1
    require(len(asof.asof_universe(blocks, t)) >= MIN_ACTIVE, 'ACTIVE_MIN20')
    return blocks, sessions


def read_snapshot(path):
    # O_NOFOLLOW and fstat protect against symlinks and replacement during open.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        require(stat.S_ISREG(os.fstat(stream.fileno()).st_mode), 'REGULAR_FILE_REQUIRED')
        return stream.read()


def forecast(blocks, sessions):
    require(blend.ALPHA == .20, 'FIXED_ALPHA')
    t = len(sessions)-1
    schedule = asof.v7.old.v1.schedule(sessions)
    # This schedule intentionally need not contain the final, unresolved signal.
    train = asof.training_data(blocks, schedule, t)
    require(train['training_weeks'] >= 20 and type(train['label_max_end']) is int
            and 0 <= train['label_max_end'] <= t, 'TRAINING_CUTOFF')
    active = asof.asof_universe(blocks, t)
    require(len(active) >= MIN_ACTIVE, 'ACTIVE_MIN20')
    packet = blend.predict(blocks, schedule, t)
    require(packet is not None and set(packet['predictions']) == set(active)
            and packet['training_weeks'] == train['training_weeks']
            and packet['label_max_end'] == train['label_max_end'], 'MODEL_NOT_READY')
    predictions = {}
    tree = asof.TRAINED[1]
    for code, methods in packet['predictions'].items():
        values = {key: blend.checked(value) for key, value in methods.items()}
        q, p = values['ticker_shrunk'], values[tree]
        expected = tuple(.8*x + .2*y for x, y in zip(q, p))
        require(all(math.isclose(x, y, rel_tol=0, abs_tol=1e-12)
                    for x, y in zip(expected, values['blend_lightgbm'])), 'FIXED_BLEND')
        predictions[code] = {key: values[key] for key in ('ticker_shrunk', tree, 'blend_lightgbm')}
    return dict(asof=sessions[-1], predictions=predictions, classes=list(blend.CLASSES),
                alpha=.20, training_weeks=train['training_weeks'],
                training_label_max_end=sessions[train['label_max_end']])


def check_snapshot(path, signal, cache, now):
    blocks, sessions = validate_snapshot(prereg.strict_json(read_snapshot(path)), cache, signal, now)
    return dict(status='SNAPSHOT_VALIDATED_UNCERTIFIED', active_count=len(asof.asof_universe(blocks, len(sessions)-1)),
                session_count=len(sessions), asof=signal, time_window_checked=False,
                preregistered=False, artifact_created=False, certification=False)


def preregister(path, signal, cache, now, destination=DEST, clock=None):
    prereg.freshness(signal, checked_now(now))
    body = read_snapshot(path)
    value = prereg.strict_json(body)
    blocks, sessions = validate_snapshot(value, cache, signal, now)
    destination = Path(destination)
    require(not destination.is_symlink(), 'DEST_SYMLINK')
    if destination.exists():
        require(destination.is_dir() and not any(
            p.name.startswith('prereg_'+signal+'_') for p in destination.iterdir()), 'ALREADY_REGISTERED')
    sources = prereg.model_sources()
    result = forecast(blocks, sessions)
    require(prereg.model_sources() == sources, 'MODEL_SOURCE_CHANGED')
    require(prereg.digest(read_snapshot(path)) == prereg.digest(body), 'SNAPSHOT_CHANGED')
    final_now = checked_now((clock or current_time)())
    prereg.freshness(signal, final_now)
    record = dict(result, status='SELF_PREREGISTERED_RESEARCH_UNCERTIFIED',
                  snapshot_sha256=prereg.digest(body), model_sources=sources,
                  model_sha256=prereg.digest(prereg.encoded(sources)), cached_source_hash=cache[2],
                  timestamp_jst=final_now.isoformat(), source_evidence_sha256=value['source']['evidence_sha256'],
                  source_evidence_self_attested=True, calendar_reference=CALENDAR,
                  target_observed=False, target_dates_unknown=True, model_promotion=False,
                  official_allowed=False, certification=False, private_only=True,
                  limitations='Self-attested rights and corporate-action review; PIT and ex-dividend effects uncertified.',
                  review='Supervising chat reports preimplementation Argon conditional GO; no post-review.')
    published = prereg.publish(record, destination)
    return {k: v for k, v in published.items() if k != 'artifact'}


def status(cache, now):
    now = checked_now(now)
    friday = now.date() + timedelta(days=(4-now.weekday()) % 7)
    if friday == now.date() and now.hour >= 16:
        friday += timedelta(days=7)
    # Read-only aggregate count; no snapshot or model evaluation.
    count = 0
    require(not DEST.is_symlink(), 'DEST_SYMLINK')
    if DEST.exists():
        count = sum(p.name.startswith('prereg_') and p.suffix == '.json' for p in DEST.iterdir())
    return dict(status='NO_GO_INSUFFICIENT_CURRENT_DATA', verified_source_last=cache[1][-1],
                possible_next_friday=friday.isoformat() if friday.year in CLOSURES else None,
                stale=cache[1][-1] < now.date().isoformat(), registered_predictions=count,
                can_preregister_now=False, artifact_created=False, certification=False)


class SafeParser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError('ARGUMENTS_REJECTED')


def main(argv=None, clock=None):
    try:
        parser = SafeParser(description=__doc__, allow_abbrev=False)
        modes = parser.add_mutually_exclusive_group(required=True)
        for name in ('status', 'check-snapshot', 'preregister'):
            modes.add_argument('--'+name, action='store_true')
        parser.add_argument('--snapshot', type=Path)
        parser.add_argument('--signal-date')
        args = parser.parse_args(argv)
        require((args.status and args.snapshot is None and args.signal_date is None) or
                (not args.status and args.snapshot is not None and args.signal_date is not None), 'ARGUMENTS')
        clock = clock or current_time
        now = checked_now(clock())
        cache = load_cache()
        if args.status:
            result = status(cache, now)
        elif args.check_snapshot:
            result = check_snapshot(args.snapshot, args.signal_date, cache, now)
        else:
            result = preregister(args.snapshot, args.signal_date, cache, now, clock=clock)
        print(prereg.encoded(result).decode())
        return 0
    except (ValueError, OSError, KeyError, TypeError, OverflowError, RuntimeError):
        print(prereg.encoded(dict(status='REJECTED', artifact_created=False,
                                 certification=False, official_allowed=False)).decode())
        return 2


if __name__ == '__main__':
    sys.exit(main())
