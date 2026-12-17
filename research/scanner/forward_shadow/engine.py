"""Two-step prospective recording. No backtest, provider fetch, or promotion path."""
import copy
import math
import statistics as stats
from datetime import datetime, timezone
from pathlib import Path

from ..data import aware, outcomes, price_valid
from ..features import percentiles
from . import storage
from .contract import session, stamp, validate_snapshot
from .specs import (CHALLENGER, CHAMPION, FILENAMES, SCANNERS, SOURCE_FILES,
                    SOURCE_RUN, digest, oos_conclusion, spec_hashes, specification)


def utc_now():
    return datetime.now(timezone.utc)


def implementation_hashes():
    here = Path(__file__).resolve().parent
    paths = [here / name for name in ('specs.py', 'storage.py', 'contract.py', 'engine.py', 'metrics.py')]
    paths += [here.parent / name for name in ('data.py', 'features.py')]
    return {str(p.relative_to(here.parent)): storage.file_hash(p) for p in paths}


def _verify_source():
    repo = storage.SCANNER_ROOT.parents[1]
    for name, expected in SOURCE_FILES.items():
        if storage.file_hash(repo / name) != expected:
            raise ValueError('LOCKED_OOS_SOURCE_HASH_MISMATCH')
    return dict(run_id=SOURCE_RUN.rsplit('/', 1)[-1], path=SOURCE_RUN,
                spec_sha256='bf4cf6fa6582f21d2b0c9fe14f2998bb994c274193cdc0628f841f628ec2612f',
                files_sha256=copy.deepcopy(SOURCE_FILES))


def create_freezes():
    """Create the research Champion and challenger spec once. Never overwrite either."""
    paths = {s: storage.safe_path('frozen', FILENAMES[s]) for s in SCANNERS}
    for path in paths.values():
        if path.exists():
            raise FileExistsError(path)
    source, now, code = _verify_source(), utc_now().isoformat(), implementation_hashes()
    for s in SCANNERS:
        spec = specification(s)
        storage.write_once(paths[s], dict(
            artifact_type='RESEARCH_SCANNER_FREEZE', scanner_id=s, spec=spec,
            spec_hash=digest(spec), frozen_at=now, status=spec['status'],
            source_research_run=source, oos_conclusion=oos_conclusion(),
            past_oos_validated=s == CHAMPION,
            source_is_validation_of_this_scanner=s == CHAMPION,
            implementation_hashes=code, official_freeze=False, official_integration=False))
    return paths


def load_freezes():
    result = {}
    for s in SCANNERS:
        value = storage.read_artifact(storage.safe_path('frozen', FILENAMES[s]))
        if (value['scanner_id'] != s or value['spec'] != specification(s)
                or value['spec_hash'] != spec_hashes()[s]
                or value['status'] != specification(s)['status']
                or value['oos_conclusion'] != oos_conclusion()
                or value['past_oos_validated'] != (s == CHAMPION)
                or value['source_is_validation_of_this_scanner'] != (s == CHAMPION)
                or value['official_freeze'] is not False or value['official_integration'] is not False):
            raise ValueError('FROZEN_SPEC_OR_OOS_CONCLUSION_MISMATCH')
        if value['implementation_hashes'] != implementation_hashes():
            raise ValueError('FROZEN_IMPLEMENTATION_HASH_MISMATCH')
        aware(value['frozen_at'])
        result[s] = value
    return result


def _window(values, start, end):
    if start < 0 or end <= start:
        return None
    w = values[start:end]
    return w if len(w) == end-start and all(v is not None for v in w) else None


def _ranking_rows(d, bars):
    sessions, target = d['sessions'], d['target_session']
    i = len(sessions)-1
    rows = []
    for member in d['members']:
        ticker = member['ticker']
        history = [bars.get((ticker, day)) for day in sessions[:-1]]
        ranges = [(b['high']-b['low'])/b['open'] if price_valid(b) else None for b in history]
        oc = [b['close']/b['open']-1 if price_valid(b) and b['volume'] is not None
              and b['volume'] > 0 else None for b in history]
        turnover = [b['close']*b['volume'] if price_valid(b) and b['volume'] is not None
                    and b['volume'] >= 0 else None for b in history]
        previous = history[-1]
        turnover_window = _window(turnover, i-20, i)
        liquidity = stats.median(turnover_window) if turnover_window else None
        count = sum(price_valid(b) for b in history)
        reasons = []
        if (member['exchange'] not in ('XTKS', 'XJPX') or member['currency'] != 'JPY'
                or member['security_type'] != 'ORDINARY_EQUITY'):
            reasons.append('NOT_JAPANESE_ORDINARY_EQUITY')
        if count < 65:
            reasons.append('LESS_THAN_65_OBSERVED_HISTORY_SESSIONS')
        if not price_valid(previous):
            reasons.append('PREVIOUS_RAW_CLOSE_MISSING_OR_INVALID')
        elif previous['close'] < 500:
            reasons.append('RAW_CLOSE_BELOW_500')
        if liquidity is None:
            reasons.append('TURNOVER_20_SESSION_WINDOW_INCOMPLETE')
        elif liquidity < 500_000_000:
            reasons.append('MEDIAN_TURNOVER_BELOW_500_MILLION')
        anomalies = []
        for s in range(i-5, i):
            w = _window(ranges, s-65, s-5)
            scale = max(stats.median(w), .001) if w else None
            value = ranges[s] if 0 <= s < i else None
            anomalies.append(dict(session=sessions[s] if s >= 0 else None,
                                  raw_range=value, scale=scale,
                                  anomaly=value/scale if value is not None and scale is not None else None))
        champion = anomalies[-1]['anomaly']
        challenger = stats.mean(a['anomaly'] for a in anomalies) if all(a['anomaly'] is not None for a in anomalies) else None
        b_window = _window(oc, i-65, i-5)
        raw_b = stats.median(abs(v) for v in b_window) if b_window else None
        b_scale = max(raw_b, .001) if raw_b is not None else None
        missing = []
        if champion is None:
            missing.append('CHAMPION_RANGE_HISTORY_INCOMPLETE')
        if challenger is None:
            missing.append('CHALLENGER_5D_RANGE_HISTORY_INCOMPLETE_NEEDS_70_SLOTS')
        if b_scale is None:
            missing.append('OUTCOME_B_SCALE_HISTORY_INCOMPLETE')
        rows.append(dict(ticker=ticker, eligible=not reasons, universe_reasons=reasons,
                         observed_history_n=count, median_turnover_20d=liquidity,
                         previous_raw_ohlcv=copy.deepcopy(previous),
                         raw_ohlcv_provenance=sorted({b['provenance_id'] for b in history if b}),
                         range_anomalies_5d=anomalies,
                         champion_score=champion, challenger_score=challenger,
                         champion_rank=None, challenger_rank=None,
                         scorable=not missing, missing_reasons=missing,
                         outcome_scale_b=b_scale, outcome_scale_b_raw=raw_b,
                         outcome_scale_floor_applied=raw_b is not None and raw_b < .001))
    candidates = sorted([r for r in rows if r['eligible']], key=lambda r: (-r['median_turnover_20d'], r['ticker']))
    for row in candidates[500:]:
        row['eligible'] = False
        row['universe_reasons'].append('BELOW_LIQUIDITY_TOP_500')
    eligible = [r for r in rows if r['eligible']]
    cohort = [r for r in eligible if r['scorable']]
    selections = {}
    requested = {'Top10': min(10, len(eligible)), 'Top5pct': math.ceil(len(eligible)*.05),
                 'Top3': min(3, len(eligible))}
    for label, scanner in (('champion', CHAMPION), ('challenger', CHALLENGER)):
        ordered = sorted(cohort, key=lambda r: (-r[label+'_score'], r['ticker']))
        for rank, row in enumerate(ordered, 1):
            row[label+'_rank'] = rank
        selections[scanner] = {name: [r['ticker'] for r in ordered[:k]] for name, k in requested.items()}
    return dict(rows=rows, eligible_n=len(eligible), scorable_n=len(cohort),
                eligible_tickers=[r['ticker'] for r in eligible],
                common_scorable_tickers=[r['ticker'] for r in cohort], requested_n=requested,
                selections=selections)


def save_ranking(snapshot):
    freezes, now = load_freezes(), utc_now()
    target = session(snapshot['target_session'])
    path = storage.artifact_path('rankings', target)
    if path.exists():
        raise FileExistsError(path)
    if now.astimezone(aware(target+'T00:00:00+09:00').tzinfo).date().isoformat() != target:
        raise ValueError('PROSPECTIVE_SAME_TARGET_DAY_ONLY_NO_BACKFILL')
    if now > stamp(target, '08:15:00'):
        raise ValueError('RANKING_AFTER_FEATURE_CUTOFF_REJECTED')
    if any(now < aware(f['frozen_at']) for f in freezes.values()):
        raise ValueError('TARGET_PRECEDES_RESEARCH_FREEZE')
    d, bars, input_hash = validate_snapshot(snapshot, 'RANKING', now)
    payload = dict(artifact_type='FORWARD_SHADOW_RANKING', target_session=target,
                   created_at=now.isoformat(), feature_cutoff=stamp(target, '08:15:00').isoformat(),
                   feature_latest_session=d['sessions'][-2], source_as_of=d['source_as_of'],
                   input_hash=input_hash, input_snapshot=d, scanner_spec_hashes=spec_hashes(),
                   scanner_freeze_hashes={s: f['artifact_hash'] for s, f in freezes.items()},
                   implementation_hashes=implementation_hashes(), official_integration=False,
                   native_source_hash_verification='PROVIDER_DECLARED_NOT_INDEPENDENTLY_FETCHED',
                   **_ranking_rows(d, bars))
    # Recheck after computation; a slow or large input may cross the cutoff.
    committed = utc_now()
    if committed < now or committed > stamp(target, '08:15:00'):
        raise ValueError('RANKING_COMMIT_CROSSED_CUTOFF_OR_CLOCK_ROLLBACK')
    payload['prepared_at'] = committed.isoformat()
    payload['publication_deadline'] = stamp(target, '08:15:00').isoformat()

    def check_publication_deadline():
        checked = utc_now()
        if not committed <= checked <= stamp(target, '08:15:00'):
            raise ValueError('RANKING_PUBLICATION_CROSSED_CUTOFF_OR_CLOCK_ROLLBACK')

    return storage.write_once(path, payload, before_publish=check_publication_deadline)


def load_ranking(target):
    session(target)
    value = storage.read_artifact(storage.artifact_path('rankings', target))
    freezes = load_freezes()
    if (value['artifact_type'] != 'FORWARD_SHADOW_RANKING' or value['target_session'] != target
            or value['scanner_spec_hashes'] != spec_hashes()
            or value['scanner_freeze_hashes'] != {s: f['artifact_hash'] for s, f in freezes.items()}
            or value['implementation_hashes'] != implementation_hashes()):
        raise ValueError('RANKING_SPEC_FREEZE_OR_IMPLEMENTATION_MISMATCH')
    d, bars, h = validate_snapshot(value['input_snapshot'], 'RANKING', aware(value['created_at']))
    created, prepared = aware(value['created_at']), aware(value['prepared_at'])
    if (d['target_session'] != target or created.date().isoformat() != target
            or not created <= prepared <= stamp(target, '08:15:00')
            or any(created < aware(f['frozen_at']) for f in freezes.values())
            or value['feature_cutoff'] != stamp(target, '08:15:00').isoformat()
            or value['publication_deadline'] != stamp(target, '08:15:00').isoformat()
            or value['feature_latest_session'] != d['sessions'][-2]
            or value['source_as_of'] != d['source_as_of']):
        raise ValueError('RANKING_TEMPORAL_METADATA_MISMATCH')
    if h != value['input_hash']:
        raise ValueError('RANKING_INPUT_HASH_MISMATCH')
    # Reproduce features, common cohort, and selections without consulting any Outcome.
    if any(value.get(k) != v for k, v in _ranking_rows(d, bars).items()):
        raise ValueError('RANKING_REPRODUCTION_MISMATCH')
    return value


def save_outcome(snapshot):
    now, target = utc_now(), session(snapshot['target_session'])
    path = storage.artifact_path('outcomes', target)
    if path.exists():
        raise FileExistsError(path)
    ranking = load_ranking(target)  # Outcome cannot exist without a committed ranking.
    if now < stamp(target, '15:30:00'):
        raise ValueError('OUTCOME_BEFORE_SESSION_CLOSE')
    d, bars, input_hash = validate_snapshot(snapshot, 'OUTCOME', now)
    if d['provider'] != ranking['input_snapshot']['provider']:
        raise ValueError('OUTCOME_PROVIDER_CONTRACT_CHANGED')
    rows = _outcome_rows(ranking, d, bars)
    from .metrics import daily_comparison
    payload = dict(artifact_type='FORWARD_SHADOW_OUTCOME', target_session=target,
                   created_at=now.isoformat(), ranking_artifact_hash=ranking['artifact_hash'],
                   ranking_input_hash=ranking['input_hash'], scanner_spec_hashes=spec_hashes(),
                   input_hash=input_hash, input_snapshot=d, source_as_of=d['source_as_of'], rows=rows,
                   daily_comparison=daily_comparison(ranking, rows), official_integration=False,
                   correction_policy='FIRST_OBSERVED_OUTCOME_IMMUTABLE_NO_IN_PLACE_CORRECTIONS')
    return storage.write_once(path, payload)


def _outcome_rows(ranking, d, bars):
    target = ranking['target_session']
    if d['target_session'] != target or d['provider'] != ranking['input_snapshot']['provider']:
        raise ValueError('OUTCOME_PROVIDER_OR_TARGET_MISMATCH')
    names = {r['ticker'] for r in ranking['rows']}
    if any(t not in names for t, _ in bars):
        raise ValueError('OUTCOME_TICKER_OUTSIDE_RANKING_INPUT')
    rows = []
    cfg = {'outcome': {'late_open_after': '09:30:00', 'extreme_close_change_abs': .3}}
    for r in ranking['rows']:
        if not r['eligible']:
            continue
        b = bars.get((r['ticker'], target))
        o = outcomes(b, r['previous_raw_ohlcv'], 'RAW_OHLC', cfg)
        observed = price_valid(b) and b['volume'] is not None and b['volume'] > 0
        if not observed:
            o.update(gap=None, intraday_return=None, close_to_close_return=None)
        if b is None or b['split'] is None:
            o.update(gap=None, close_to_close_return=None)
            o['flags']['corporate_action_gap_status'] = 'UNKNOWN_SPLIT_METADATA'
        abnormal = abs(o['intraday_return'])/r['outcome_scale_b'] if observed and r['outcome_scale_b'] is not None else None
        flags = o['flags']
        tradability = ('FALSE' if not observed or any(flags[k] == 'TRUE' for k in
                       ('halted', 'opening_unavailable', 'special_quote', 'limit_up', 'limit_down')) else
                       'UNKNOWN' if any(flags[k] == 'UNKNOWN' for k in
                       ('halted', 'opening_unavailable', 'special_quote', 'limit_up', 'limit_down')) else 'TRUE')
        rows.append(dict(ticker=r['ticker'], raw_ohlcv=copy.deepcopy(b),
                         raw_ohlcv_provenance=b['provenance_id'] if b else None,
                         abnormal_move=abnormal, realized_percentile=None,
                         large_move_flag=abnormal >= 2 if abnormal is not None else None,
                         tradability=tradability, missing_outcome=abnormal is None, **o))
    known = [r for r in rows if r['abnormal_move'] is not None]
    for r, percentile in zip(known, percentiles([r['abnormal_move'] for r in known])):
        r['realized_percentile'] = percentile
    return rows


def load_outcome(target, ranking=None):
    ranking = ranking or load_ranking(target)
    value = storage.read_artifact(storage.artifact_path('outcomes', target))
    if (value['artifact_type'] != 'FORWARD_SHADOW_OUTCOME' or value['target_session'] != target
            or value['ranking_artifact_hash'] != ranking['artifact_hash']
            or value['ranking_input_hash'] != ranking['input_hash']
            or value['scanner_spec_hashes'] != spec_hashes()):
        raise ValueError('OUTCOME_RANKING_BINDING_MISMATCH')
    d, bars, h = validate_snapshot(value['input_snapshot'], 'OUTCOME', aware(value['created_at']))
    if h != value['input_hash']:
        raise ValueError('OUTCOME_INPUT_HASH_MISMATCH')
    from .metrics import daily_comparison
    rows = _outcome_rows(ranking, d, bars)
    if (aware(value['created_at']) < stamp(target, '15:30:00')
            or value['source_as_of'] != d['source_as_of']
            or value['rows'] != rows or value['daily_comparison'] != daily_comparison(ranking, rows)):
        raise ValueError('OUTCOME_REPRODUCTION_OR_TEMPORAL_MISMATCH')
    return value
