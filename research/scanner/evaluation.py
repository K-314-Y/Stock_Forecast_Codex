"""Equal-weight session evaluation, with paired moving-block bootstrap diagnostics."""
import math
import random
import statistics as stats
from collections import defaultdict

from .features import CLASSES, METHODS, VARIANTS, percentiles, quantile


def mean(values):
    a = [v for v in values if v is not None]
    return stats.mean(a) if a else None


def correlation(a, b):
    if len(a) < 2 or len(a) != len(b):
        return None
    am, bm = stats.mean(a), stats.mean(b)
    numerator = sum((x-am)*(y-bm) for x, y in zip(a, b))
    denominator = math.sqrt(sum((x-am)**2 for x in a)*sum((y-bm)**2 for y in b))
    return numerator / denominator if denominator else None


def spearman(a, b):
    return correlation(percentiles(a), percentiles(b))


def select_top(rows, variant, method, setting):
    count = min(len(rows), setting if isinstance(setting, int) else max(1, math.ceil(len(rows)*setting)))
    return sorted(rows, key=lambda r: (-r['scores'][variant][method], r['ticker']))[:count]


def distribution(values):
    a = [v for v in values if v is not None]
    return dict(n=len(a), mean=mean(a), median=stats.median(a) if a else None,
                stdev=stats.stdev(a) if len(a) > 1 else None,
                quantiles={str(p): quantile(a, p) for p in (.01, .05, .5, .9, .95, .99)},
                mean_abs=mean([abs(v) for v in a]), median_abs=quantile([abs(v) for v in a], .5))


def hypothesis_zero(records, config):
    eligible = [r for r in records if r['universe_status'] == 'ELIGIBLE']
    paired = [r for r in eligible if r['gap'] is not None and r['intraday_return'] is not None]
    large = [r for r in paired if abs(r['gap']) >= config['outcome']['large_gap_abs']]
    daily = defaultdict(list)
    for row in eligible:
        daily[row['session_date']].append(row)
    top_result = {}
    for criterion in ('abs_close_to_close', 'abs_gap', 'abnormal_A', 'abnormal_B', 'abnormal_C'):
        selected = []
        for rows in daily.values():
            def value(row):
                if criterion == 'abs_close_to_close':
                    return abs(row['close_to_close_return']) if row['close_to_close_return'] is not None else None
                if criterion == 'abs_gap':
                    return abs(row['gap']) if row['gap'] is not None else None
                return row['abnormal_move'][criterion[-1]]
            observed = [r for r in rows if value(r) is not None]
            count = max(1, math.ceil(len(observed)*config['outcome']['top_outcome_fraction']))
            selected.extend(sorted(observed, key=lambda r: (-value(r), r['ticker']))[:count])
        available = [r for r in selected if r['gap'] is not None and r['intraday_return'] is not None]
        top_result[criterion] = dict(selected=len(selected), comparable=len(available),
            intraday_exceeds_gap_fraction=mean([abs(r['intraday_return']) > abs(r['gap']) for r in available]),
            remaining_intraday_above_threshold_fraction=mean([abs(r['intraday_return']) >= config['outcome']['remaining_intraday_abs'] for r in available]),
            mean_abs_gap=mean([abs(r['gap']) for r in available]),
            mean_abs_intraday=mean([abs(r['intraday_return']) for r in available]))
    flags = {}
    for name in ('open_price_observed', 'opening_unavailable', 'late_open', 'special_quote', 'limit_up', 'limit_down',
                 'open_equals_close', 'split_event', 'dividend_event', 'extreme_close_change_candidate'):
        flags[name] = {state: sum(r['flags'][name] == state for r in eligible) for state in ('TRUE', 'FALSE', 'UNKNOWN')}
    signed = [r['gap'] for r in paired], [r['intraday_return'] for r in paired]
    large_nonzero = [r for r in large if r['gap']*r['intraday_return'] != 0]
    return dict(population='EX_ANTE_ELIGIBLE_OBSERVED_OUTCOMES_DESCRIPTIVE_NOT_CAUSAL',
        distributions={name: distribution([r[field] for r in eligible]) for name, field in
                       (('gap', 'gap'), ('intraday', 'intraday_return'), ('close_to_close', 'close_to_close_return'))},
        gap_intraday_correlation=correlation(*signed),
        abs_gap_intraday_correlation=correlation([abs(v) for v in signed[0]], [abs(v) for v in signed[1]]),
        gap_exceeds_intraday_fraction=mean([abs(r['gap']) > abs(r['intraday_return']) for r in paired]),
        large_gap_count=len(large), large_gap_nonzero_intraday_count=len(large_nonzero),
        large_gap_mean_reversion_fraction=mean([r['gap']*r['intraday_return'] < 0 for r in large]),
        large_gap_momentum_fraction=mean([r['gap']*r['intraday_return'] > 0 for r in large]),
        large_gap_mean_sign_aligned_intraday=mean([math.copysign(1, r['gap'])*r['intraday_return'] for r in large]),
        large_positive_gap_mean_intraday=mean([r['intraday_return'] for r in large if r['gap'] > 0]),
        large_negative_gap_mean_intraday=mean([r['intraday_return'] for r in large if r['gap'] < 0]),
        top_realized_outcomes=top_result, flags=flags)


def scale_diagnostics(records):
    grouped = defaultdict(list)
    for r in records:
        grouped[r['ticker']].append(r)
    output = {}
    for variant in VARIANTS:
        cvs, changes, jumps, jump_abnormal = [], [], [], []
        for rows in grouped.values():
            scales = [r['scales'][variant] for r in rows if r['scales'][variant] is not None]
            if len(scales) > 1 and mean(scales):
                cvs.append(stats.stdev(scales) / mean(scales))
            for previous, row in zip(rows, rows[1:]):
                a, b = previous['scales'][variant], row['scales'][variant]
                if a is not None and b is not None:
                    changes.append(abs(math.log(b/a)))
                if row['jump_in_previous_5_sessions']:
                    jumps.append(row['scale_ratio_to_5_sessions_ago'][variant])
                    jump_abnormal.append(row['abnormal_move'][variant])
        seen = [r for r in records if r['scales'][variant] is not None]
        output[variant] = dict(scale_distribution=distribution([r['scales'][variant] for r in seen]),
            floor_fraction=mean([r['scale_floor_applied'][variant] for r in seen]),
            mean_ticker_scale_cv=mean(cvs), median_abs_daily_log_scale_change=quantile(changes, .5),
            p95_abs_daily_log_scale_change=quantile(changes, .95),
            recent_jump_scale_ratio_to_5_sessions_ago=distribution(jumps),
            recent_jump_abnormal_move=distribution(jump_abnormal))
    return output


def direction_metrics(rows, model):
    paired = [(r['direction_actual_class'], r['direction_forecasts'][model]) for r in rows
              if r['direction_actual_class'] is not None and model in r['direction_forecasts']]
    if not paired:
        return None
    nonflat = [(a, p['UP'] / (p['UP'] + p['DOWN'])) for a, p in paired
               if a != 'FLAT' and p['UP'] + p['DOWN'] > 0]
    values = [p[a] for a, p in paired]
    binary_actual_prob = [p if a == 'UP' else 1-p for a, p in nonflat]
    return dict(n=len(paired), nonflat_n=len(nonflat), flat_fraction=mean([a == 'FLAT' for a, _ in paired]),
        multiclass_brier=mean([sum((p[c] - int(a == c))**2 for c in CLASSES) for a, p in paired]),
        multiclass_log_loss=mean([-math.log(v) for v in values]) if all(values) else None,
        multiclass_log_loss_reason=None if all(values) else 'ZERO_ACTUAL_CLASS_PROBABILITY',
        binary_brier=mean([(p-int(a == 'UP'))**2 for a, p in nonflat]),
        binary_log_loss=mean([-math.log(p) for p in binary_actual_prob]) if all(binary_actual_prob) else None,
        binary_log_loss_reason=None if all(binary_actual_prob) else 'ZERO_ACTUAL_CLASS_PROBABILITY',
        binary_accuracy=mean([.5 if p == .5 else float((p > .5) == (a == 'UP')) for a, p in nonflat]))


def daily_evaluation(records, config):
    daily = defaultdict(list)
    for row in records:
        daily[row['session_date']].append(row)
    metrics, direction, previous_top = [], [], {}
    threshold = config['abnormal_move']['large_move_threshold']
    for day, rows in sorted(daily.items()):
        eligible = [r for r in rows if r['universe_status'] == 'ELIGIBLE']
        if not eligible:
            previous_top.clear()
            continue
        for v in VARIANTS:
            observed = [r for r in eligible if r['abnormal_move'][v] is not None]
            positives = sum(r['abnormal_move'][v] >= threshold for r in observed)
            universe_mean = mean([r['abnormal_move'][v] for r in observed])
            prevalence = positives / len(observed) if observed else None
            for method in METHODS:
                rho = spearman([r['scores'][v][method] for r in observed], [r['abnormal_move'][v] for r in observed])
                for name, setting in config['top_k'].items():
                    selected = select_top(eligible, v, method, setting)
                    known = [r for r in selected if r['abnormal_move'][v] is not None]
                    hits = sum(r['abnormal_move'][v] >= threshold for r in known)
                    missing = len(selected) - len(known)
                    precision = hits / len(known) if known else None
                    selected_mean = mean([r['abnormal_move'][v] for r in known])
                    key = v, method, name
                    names = {r['ticker'] for r in selected}
                    previous = previous_top.get(key)
                    jaccard = len(names & previous) / len(names | previous) if previous else None
                    previous_top[key] = names
                    metrics.append(dict(session_date=day, variant=v, method=method, top_k=name,
                        eligible_n=len(eligible), observed_universe_n=len(observed),
                        selected_n=len(selected), selected_observed_n=len(known), selected_missing_n=missing,
                        abnormal_mean=selected_mean, abnormal_median=quantile([r['abnormal_move'][v] for r in known], .5),
                        large_move_recall=hits/positives if positives else None,
                        precision=precision, precision_lower_bound=hits/len(selected),
                        precision_upper_bound=(hits+missing)/len(selected),
                        top_k_enrichment=precision/prevalence if prevalence and precision is not None else None,
                        abnormal_mean_lift=selected_mean/universe_mean if universe_mean and selected_mean is not None else None,
                        jaccard_previous_session=jaccard, universe_rank_correlation=rho,
                        universe_abnormal_mean=universe_mean, universe_large_move_prevalence=prevalence,
                        full_universe_selected=len(selected) == len(eligible)))
                    if config['direction']['enabled']:
                        models = sorted({model for r in selected for model in r['direction_forecasts']})
                        for model in models:
                            result = direction_metrics(selected, model)
                            if result:
                                direction.append(dict(session_date=day, variant=v, scanner=method,
                                                      top_k=name, direction_model=model, **result))
    return metrics, direction


def block_bootstrap(values, config, seed_offset=0):
    """Circular moving blocks on ordered daily differences; never stock-date iid tests."""
    sessions, n = len(values), sum(v is not None for v in values)
    spec = config['statistics']
    block = spec['block_sessions']
    if n < 2 * block or spec['bootstrap_replicates'] < 1:
        return dict(n=n, sessions=sessions, mean=mean(values), ci95=None, reason='FEWER_THAN_TWO_BLOCKS_OR_BOOTSTRAP_DISABLED')
    rng = random.Random(spec['bootstrap_seed'] + seed_offset)
    full, remainder = divmod(sessions, block)
    doubled = values + values
    prefix, counts = [0.], [0]
    for value in doubled:
        prefix.append(prefix[-1] + (value if value is not None else 0))
        counts.append(counts[-1] + int(value is not None))
    sums = [prefix[i+block] - prefix[i] for i in range(sessions)]
    observed = [counts[i+block] - counts[i] for i in range(sessions)]
    tails = [prefix[i+remainder] - prefix[i] for i in range(sessions)]
    tail_counts = [counts[i+remainder] - counts[i] for i in range(sessions)]
    estimates = []
    for _ in range(spec['bootstrap_replicates']):
        indices = [rng.randrange(sessions) for _ in range(full)]
        total = sum(sums[i] for i in indices)
        count = sum(observed[i] for i in indices)
        if remainder:
            index = rng.randrange(sessions)
            total += tails[index]
            count += tail_counts[index]
        if count:
            estimates.append(total/count)
    return dict(n=n, sessions=sessions, mean=mean(values), ci95=[quantile(estimates, .025), quantile(estimates, .975)] if estimates else None,
                block_sessions=block, replicates=spec['bootstrap_replicates'],
                assumption='APPROXIMATELY_STATIONARY_DAILY_DIFFERENCES_DEPENDENCE_MOSTLY_WITHIN_BLOCK',
                reason=None if estimates else 'NO_OBSERVED_BOOTSTRAP_RESAMPLES')


def summarize(metrics, config):
    groups, lookup = defaultdict(list), {}
    for row in metrics:
        groups[row['variant'], row['method'], row['top_k']].append(row)
        lookup[row['session_date'], row['variant'], row['method'], row['top_k']] = row
    measures = ('abnormal_mean', 'abnormal_median', 'large_move_recall', 'precision', 'top_k_enrichment',
                'abnormal_mean_lift', 'jaccard_previous_session', 'universe_rank_correlation',
                'selected_n', 'selected_missing_n', 'precision_lower_bound', 'precision_upper_bound')
    aggregates, differences, intervals = [], [], []
    for (v, method, top), rows in sorted(groups.items()):
        aggregates.append(dict(variant=v, method=method, top_k=top, days=len(rows),
                               **{m: mean([r[m] for r in rows]) for m in measures},
                               full_universe_selection_days=sum(r['full_universe_selected'] for r in rows)))
        for baseline in METHODS[:-1]:
            if method == baseline:
                continue
            paired = []
            for r in rows:
                other = lookup[r['session_date'], v, baseline, top]
                diff = {m: r[m]-other[m] if r[m] is not None and other[m] is not None else None
                        for m in ('abnormal_mean', 'precision', 'large_move_recall', 'universe_rank_correlation')}
                differences.append(dict(session_date=r['session_date'], variant=v, method=method,
                                        baseline=baseline, top_k=top, **diff))
                paired.append(diff['abnormal_mean'])
            interval = block_bootstrap(paired, config)
            intervals.append(dict(variant=v, method=method, baseline=baseline, top_k=top, **interval))
    return aggregates, differences, intervals


def direction_summary(daily):
    groups = defaultdict(list)
    for r in daily:
        groups[r['variant'], r['scanner'], r['top_k'], r['direction_model']].append(r)
    result = []
    for (v, scanner, top, model), rows in sorted(groups.items()):
        # If any session has zero actual-class probability, full-period log loss is undefined.
        fields = ('multiclass_brier', 'multiclass_log_loss', 'binary_brier', 'binary_log_loss', 'binary_accuracy', 'flat_fraction')
        averages = {f: mean([r[f] for r in rows]) for f in fields}
        for f in ('multiclass_log_loss', 'binary_log_loss'):
            relevant = [r for r in rows if r['n' if f.startswith('multiclass') else 'nonflat_n'] > 0]
            if any(r[f] is None for r in relevant):
                averages[f] = None
        result.append(dict(variant=v, scanner=scanner, top_k=top, direction_model=model,
                           days=len(rows), total_n=sum(r['n'] for r in rows),
                           nonflat_n=sum(r['nonflat_n'] for r in rows), **averages))
    return result
