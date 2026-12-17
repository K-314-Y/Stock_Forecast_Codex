"""Causal price/volume rules. Outcome fields never enter eligibility or scores."""
import hashlib
import math
import statistics as stats
from collections import Counter
from datetime import datetime

from .data import JST, available, outcomes, price_valid

VARIANTS = ('A', 'B', 'C')
METHODS = ('random', 'previous_abnormal', 'volume_ratio', 'range_abnormal', 'simple')
CLASSES = ('UP', 'FLAT', 'DOWN')


def quantile(values, p):
    if not values:
        return None
    a = sorted(values)
    point = (len(a) - 1) * p
    low, high = math.floor(point), math.ceil(point)
    return a[low] + (a[high] - a[low]) * (point - low)


def percentiles(values):
    """Average ranks mapped to [0,1]; singleton=0.5; ties keep the same percentile."""
    n = len(values)
    if n < 2:
        return [0.5] * n
    order = sorted(range(n), key=lambda i: values[i])
    result, i = [None] * n, 0
    while i < n:
        end = i + 1
        while end < n and values[order[end]] == values[order[i]]:
            end += 1
        rank = (i + end - 1) / 2 / (n - 1)
        for j in order[i:end]:
            result[j] = rank
        i = end
    return result


def random_score(seed, session, ticker):
    key = f'{seed}|{session}|{ticker}'.encode()
    return int.from_bytes(hashlib.sha256(key).digest()[:8], 'big') / 2**64


def prior_window(values, bars, start, end, cutoff, config):
    if start < 0 or end <= start:
        return None
    window = values[start:end]
    if (len(window) != end - start or any(x is None for x in window)
            or not all(available(row, cutoff, config) for row in bars[start:end])):
        return None
    return window


def raw_scales(oc, bars, i, cutoff, config):
    spec = config['abnormal_move']
    n, w, skip = spec['A_window'], spec['robust_window'], spec['excluded_recent_sessions']
    recent = prior_window(oc, bars, i - n, i, cutoff, config)
    robust = prior_window(oc, bars, i - skip - w, i - skip, cutoff, config)
    return dict(A=stats.stdev(recent) if recent else None,
                B=stats.median(abs(v) for v in robust) if robust else None,
                C=quantile([abs(v) for v in robust], spec['C_quantile']) if robust else None)


def state_features(bars, i, cutoff, config):
    previous = bars[i - 61:i] if i >= 61 else []
    if len(previous) != 61 or not all(price_valid(r) and available(r, cutoff, config) for r in previous):
        return dict(momentum_20d=None, ma20=None, ma60=None, momentum_state=None, ma_state=None)
    closes = [r['close'] for r in previous]
    momentum = closes[-1] / closes[-21] - 1
    ma20, ma60 = stats.mean(closes[-20:]), stats.mean(closes[-60:])
    return dict(momentum_20d=momentum, ma20=ma20, ma60=ma60,
                momentum_state='POSITIVE' if momentum > 0 else 'NEGATIVE' if momentum < 0 else 'FLAT',
                ma_state='BULL' if ma20 > ma60 else 'BEAR' if ma20 < ma60 else 'NEUTRAL')


def classify(value, threshold):
    return 'UP' if value >= threshold else 'DOWN' if value <= -threshold else 'FLAT'


def direction_predictions(counts, groups, state, previous_return, config):
    spec = config['direction']
    if not spec['enabled']:
        return {}
    alpha = spec['laplace_alpha']

    def empirical(counter):
        total = sum(counter.values())
        return {c: (counter[c] + alpha) / (total + 3 * alpha) for c in CLASSES}

    result = {}
    if sum(counts.values()) >= spec['minimum_training_labels']:
        result['base_rate'] = empirical(counts)
        for name, field in (('momentum', 'momentum_state'), ('ma_trend', 'ma_state')):
            current = groups[name].get(state[field], Counter())
            result[name] = empirical(current) if sum(current.values()) >= spec['minimum_conditional_labels'] else empirical(counts)
    result['binary_50_50'] = dict(UP=.5, FLAT=0., DOWN=.5)
    if previous_return is not None:
        p = spec['trend_binary_probability'] if previous_return > 0 else 1 - spec['trend_binary_probability'] if previous_return < 0 else .5
        result['previous_return_momentum'] = dict(UP=p, FLAT=0., DOWN=1-p)
        result['previous_return_reversal'] = dict(UP=1-p, FLAT=0., DOWN=p)
    return result


def ticker_records(dataset, member, config):
    ticker, sessions = member['ticker'], dataset['sessions']
    bars = [dataset['bars'].get((ticker, day)) for day in sessions]
    basis = dataset['metadata']['price_basis']
    decomposed = [outcomes(row, bars[i-1] if i else None, basis, config) for i, row in enumerate(bars)]
    oc = [r['intraday_return'] for r in decomposed]
    ranges = [(row['high'] - row['low']) / row['open'] if price_valid(row) else None for row in bars]
    volumes = [row['volume'] if row and row['volume'] is not None and row['volume'] > 0 else None for row in bars]
    turnover = [(row['trading_value'] if row['trading_value'] is not None and row['trading_value'] >= 0
                 else row['close'] * row['volume']) if price_valid(row) and volumes[i] is not None else None
                for i, row in enumerate(bars)]
    records, counts, pending = [], Counter(), []
    groups = dict(momentum={}, ma_trend={})
    spec = config['abnormal_move']
    for i, day in enumerate(sessions):
        cutoff = datetime.fromisoformat(day + 'T' + config['feature_cutoff']).replace(tzinfo=JST)
        # Add labels only after making their own day's predictions, and only when available.
        still_pending = []
        for j, label, past_state in pending:
            if available(bars[j], cutoff, config):
                counts[label] += 1
                for name, field in (('momentum', 'momentum_state'), ('ma_trend', 'ma_state')):
                    if past_state[field] is not None:
                        groups[name].setdefault(past_state[field], Counter())[label] += 1
            else:
                still_pending.append((j, label, past_state))
        pending = still_pending
        raw = raw_scales(oc, bars, i, cutoff, config)
        scales = {v: max(raw[v], spec['scale_floor']) if raw[v] is not None else None for v in VARIANTS}
        abnormal = {v: abs(oc[i]) / scales[v] if oc[i] is not None and scales[v] is not None else None for v in VARIANTS}
        previous = bars[i - 1] if i else None
        prev_visible = price_valid(previous) and available(previous, cutoff, config)
        # Yesterday's abnormal_move uses yesterday's denominator, not today's.
        previous_abnormal = {v: records[-1]['abnormal_move'][v] if i and prev_visible else None for v in VARIANTS}
        vol_window = prior_window(volumes, bars, i - 21, i - 1, cutoff, config)
        volume_ratio = volumes[i-1] / max(stats.median(vol_window), spec['volume_floor']) if i and volumes[i-1] is not None and vol_window and prev_visible else None
        w, skip = spec['robust_window'], spec['excluded_recent_sessions']
        range_window = prior_window(ranges, bars, i-1-skip-w, i-1-skip, cutoff, config)
        range_scale = max(stats.median(range_window), spec['range_scale_floor']) if range_window else None
        range_abnormal = ranges[i-1] / range_scale if prev_visible and range_scale is not None else None
        turnover_window = prior_window(turnover, bars, i-config['universe']['turnover_window'], i, cutoff, config)
        median_turnover = stats.median(turnover_window) if turnover_window else None
        previous_return = decomposed[i-1]['close_to_close_return'] if i >= 2 and prev_visible and available(bars[i-2], cutoff, config) else None
        state = state_features(bars, i, cutoff, config)
        f = dict(previous_session=sessions[i-1] if i else None,
                 previous_close=previous['close'] if prev_visible else None,
                 previous_abnormal=previous_abnormal, previous_volume_ratio=volume_ratio,
                 previous_range_abnormal=range_abnormal, previous_range_scale=range_scale,
                 median_turnover_20d=median_turnover, previous_close_return=previous_return, **state)
        issues = []
        if member['exchange'] not in ('XTKS', 'XJPX') or member['currency'] != 'JPY':
            issues.append('NOT_JAPANESE_EQUITY')
        if config['universe']['ordinary_equity_only'] and member['security_type'] not in ('ORDINARY_EQUITY', 'ORDINARY_EQUITY_CANDIDATE'):
            issues.append('NOT_ORDINARY_EQUITY')
        if i < config['universe']['minimum_history_sessions']:
            issues.append('INSUFFICIENT_HISTORY')
        if (not prev_visible or any(v is None for v in previous_abnormal.values())
                or volume_ratio is None or range_abnormal is None or median_turnover is None
                or any(v is None for v in scales.values())):
            issues.append('FEATURE_HISTORY_MISSING_OR_UNAVAILABLE')
        if prev_visible and previous['close'] < config['universe']['minimum_price_jpy']:
            issues.append('PRICE_BELOW_CONFIGURED_MINIMUM')
        if median_turnover is not None and median_turnover < config['universe']['minimum_median_turnover_jpy']:
            issues.append('TURNOVER_BELOW_CONFIGURED_MINIMUM')
        scale_change = {v: scales[v] / records[i-5]['scales'][v] if i >= 5 and scales[v] is not None and records[i-5]['scales'][v] else None for v in VARIANTS}
        recent = prior_window(oc, bars, i-5, i, cutoff, config)
        row = dict(session_date=day, ticker=ticker, model_id='PRICE_VOLUME_RULES_RESEARCH',
                   run_mode='OFFLINE_RESEARCH', model_version=config['version'],
                   feature_cutoff_jst=cutoff.isoformat(), feature_latest_session=sessions[i-1] if i else None,
                   universe_point_in_time_status=dataset['metadata']['universe_point_in_time_status'],
                   universe_status='ELIGIBLE' if not issues else 'INELIGIBLE', universe_reasons=issues,
                   member_classification=member['security_type'], features=f,
                   scales=scales, raw_scales=raw,
                   scale_floor_applied={v: raw[v] is not None and raw[v] < spec['scale_floor'] for v in VARIANTS},
                   scale_ratio_to_5_sessions_ago=scale_change,
                   jump_in_previous_5_sessions=any(abs(v) >= spec['recent_jump_abs'] for v in recent) if recent else None,
                   abnormal_move=abnormal, target_cross_sectional_rank={v: None for v in VARIANTS},
                   scores={v: {} for v in VARIANTS}, ranks={v: {} for v in VARIANTS},
                   direction_forecasts=direction_predictions(counts, groups, state, previous_return, config),
                   direction_training_labels=sum(counts.values()),
                   direction_actual_class=classify(oc[i], config['direction']['flat_threshold']) if oc[i] is not None else None,
                   provenance_id=bars[i]['provenance_id'] if bars[i] else 'MISSING_BAR',
                   turnover_basis='PROVIDED_TRADING_VALUE_OR_CLOSE_TIMES_VOLUME_PROXY',
                   information_time_status='ROW_TIMESTAMP' if previous and previous['available_at'] else 'ASSUMED_PRIOR_SESSION_NOT_VERIFIED',
                   **decomposed[i])
        records.append(row)
        if oc[i] is not None:
            pending.append((i, classify(oc[i], config['direction']['flat_threshold']), state))
    return records


def build_records(dataset, config):
    daily = {s: [] for s in dataset['sessions']}
    for member in dataset['members']:
        for row in ticker_records(dataset, member, config):
            daily[row['session_date']].append(row)
    for day, rows in daily.items():
        candidates = [r for r in rows if r['universe_status'] == 'ELIGIBLE']
        candidates.sort(key=lambda r: (-r['features']['median_turnover_20d'], r['ticker']))
        for row in candidates[config['universe']['max_members']:]:
            row['universe_status'] = 'INELIGIBLE'
            row['universe_reasons'].append('BELOW_LIQUIDITY_TOP_CAP')
        eligible = candidates[:config['universe']['max_members']]
        # Cross-sectional FEATURE ranks contain only t-1 quantities.
        for v in VARIANTS:
            components = [percentiles([r['features'][name][v] if name == 'previous_abnormal' else r['features'][name] for r in eligible])
                          for name in ('previous_abnormal', 'previous_range_abnormal', 'previous_volume_ratio')]
            for j, row in enumerate(eligible):
                row['scores'][v] = dict(random=random_score(config['baseline']['random_seed'], day, row['ticker']),
                    previous_abnormal=row['features']['previous_abnormal'][v],
                    volume_ratio=row['features']['previous_volume_ratio'],
                    range_abnormal=row['features']['previous_range_abnormal'],
                    simple=stats.mean(c[j] for c in components))
            for method in METHODS:
                ordered = sorted(eligible, key=lambda r: (-r['scores'][v][method], r['ticker']))
                for rank, row in enumerate(ordered, 1):
                    row['ranks'][v][method] = rank
            # Target ranks are outcomes only. They are never consulted above.
            observed = [r for r in eligible if r['abnormal_move'][v] is not None]
            for row, rank in zip(observed, percentiles([r['abnormal_move'][v] for r in observed])):
                row['target_cross_sectional_rank'][v] = rank
    return [r for day in dataset['sessions'] for r in sorted(daily[day], key=lambda r: r['ticker'])]
