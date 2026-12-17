"""Daily metrics and conservative adoption gates, fixed before the Test read."""
import math
import random
import statistics as stats
from collections import defaultdict

from .features import METHODS, percentiles, quantile

BASELINES = ('previous_abnormal', 'volume_ratio', 'range_abnormal')
TOP = {'Top3': 3, 'Top10': 10, 'Top5pct': .05}
PRIMARY = ('Top10', 'Top5pct')


def mean(values):
    a = [v for v in values if v is not None]
    return stats.mean(a) if a else None


def median(values):
    a = [v for v in values if v is not None]
    return stats.median(a) if a else None


def period_labels(sessions):
    return {s: 1 + min(3, i * 4 // len(sessions)) for i, s in enumerate(sessions)}


def daily_metrics(rows, session, phase, period, threshold=2.):
    eligible = [r for r in rows if r['universe_status'] == 'ELIGIBLE']
    cohort = [r for r in eligible if r['scorable']]
    # Realized ranks refer to the entire eligible Universe, including unscorable names.
    observed = [r for r in eligible if r['abnormal_move'] is not None]
    realized = percentiles([r['abnormal_move'] for r in observed])
    for r, pct in zip(observed, realized):
        r['realized_percentile'] = pct
        r['realized_rank'] = 1 + (1-pct) * (len(observed)-1) if len(observed) > 1 else 1.
    positives = sum(r['abnormal_move'] >= threshold for r in observed)
    result = []
    for method in METHODS:
        ordered = sorted(cohort, key=lambda r: (-r['scores'][method], r['ticker']))
        for rank, row in enumerate(ordered, 1):
            row['ranks'][method] = rank
        for name, setting in TOP.items():
            # k is defined by eligible size, not by outcome availability or a smaller cohort.
            requested = min(len(eligible), setting if isinstance(setting, int) else max(1, math.ceil(len(eligible)*setting)))
            selected = ordered[:requested]
            known = [r for r in selected if r['abnormal_move'] is not None]
            hits = sum(r['abnormal_move'] >= threshold for r in known)
            result.append(dict(session_date=session, phase=phase, period=period,
                method=method, top_k=name, universe_n=len(eligible), scorable_n=len(cohort),
                universe_observed_n=len(observed), requested_n=requested, selected_n=len(selected),
                selected_observed_n=len(known), selected_missing_n=len(selected)-len(known),
                unfilled_n=requested-len(selected), abnormal_mean=mean([r['abnormal_move'] for r in known]),
                abnormal_median=median([r['abnormal_move'] for r in known]),
                realized_rank_mean=mean([r['realized_rank'] for r in known]),
                realized_percentile_mean=mean([r['realized_percentile'] for r in known]),
                large_move_hits=hits, universe_large_moves=positives,
                large_move_recall=hits/positives if positives else None,
                mean_abs_intraday=mean([abs(r['intraday_return']) for r in known])))
    return result


def aggregate(daily):
    groups = defaultdict(list)
    for row in daily:
        groups[(row['phase'], row['period'], row['method'], row['top_k'])].append(row)
        groups[(row['phase'], 'ALL', row['method'], row['top_k'])].append(row)
    result = []
    for (phase, period, method, top), rows in sorted(groups.items(), key=lambda item: str(item[0])):
        result.append(dict(phase=phase, period=period, method=method, top_k=top,
            calendar_days=len(rows), observed_days=sum(r['abnormal_mean'] is not None for r in rows),
            abnormal_mean=mean([r['abnormal_mean'] for r in rows]),
            abnormal_median_daily_mean=mean([r['abnormal_median'] for r in rows]),
            abnormal_mean_daily_median=median([r['abnormal_mean'] for r in rows]),
            realized_rank_mean=mean([r['realized_rank_mean'] for r in rows]),
            realized_percentile_mean=mean([r['realized_percentile_mean'] for r in rows]),
            large_move_recall=mean([r['large_move_recall'] for r in rows]),
            median_universe=median([r['universe_n'] for r in rows]),
            median_scorable=median([r['scorable_n'] for r in rows]),
            selection_missing_fraction=(sum(r['selected_missing_n'] for r in rows)/sum(r['selected_n'] for r in rows)
                                        if sum(r['selected_n'] for r in rows) else None)))
    return result


def strongest_baseline(daily):
    """One single baseline, equally weighting Top10 and Top5%; never daily hindsight."""
    scores = {}
    for method in BASELINES:
        scores[method] = mean([mean([r['abnormal_mean'] for r in daily if r['method'] == method and r['top_k'] == k])
                               for k in PRIMARY])
    observed = [b for b in BASELINES if scores[b] is not None]
    return (max(observed, key=lambda b: (scores[b], -BASELINES.index(b))) if observed else None), scores


def paired_differences(daily, dev_baseline, test_baseline=None):
    index = {(r['session_date'], r['method'], r['top_k']): r for r in daily}
    result = []
    for row in daily:
        refs = dict(best_single_baseline_dev_locked=dev_baseline, **{b:b for b in BASELINES})
        if test_baseline is not None:
            refs['best_single_baseline_test_descriptive'] = test_baseline
        for label, baseline in refs.items():
            ref = index.get((row['session_date'], baseline, row['top_k']))
            entry = {k: row[k] for k in ('session_date', 'phase', 'period', 'method', 'top_k')}
            entry.update(reference=label, baseline=baseline)
            for field in ('abnormal_mean', 'abnormal_median', 'realized_rank_mean', 'realized_percentile_mean', 'large_move_recall'):
                a, b = row[field], ref[field] if ref else None
                entry[field + '_difference'] = a-b if a is not None and b is not None else None
            result.append(entry)
    return result


def block_interval(values, block=20, replicates=1000, seed=2718):
    """Moving blocks over calendar slots; unknown days stay in their original slots."""
    if len(values) < block*2 or sum(v is not None for v in values) < block*2:
        return None
    rng, samples, n = random.Random(seed), [], len(values)
    for _ in range(replicates):
        draw = []
        while len(draw) < n:
            start = rng.randrange(n)
            draw.extend(values[(start+j) % n] for j in range(min(block, n-len(draw))))
        sample = mean(draw)
        if sample is not None:
            samples.append(sample)
    return [quantile(samples, .025), quantile(samples, .975)] if samples else None


def decision(daily, paired, dev_baseline, policy):
    test = [r for r in daily if r['phase'] == 'Test']
    best_test, test_scores = strongest_baseline(test)
    checks = []
    for baseline in BASELINES:
        for top in PRIMARY:
            rows = [r for r in paired if r['phase'] == 'Test' and r['method'] == 'simple'
                    and r['top_k'] == top and r['reference'] == baseline]
            diffs = [r['abnormal_mean_difference'] for r in rows]
            med_diffs = [r['abnormal_median_difference'] for r in rows]
            ci = block_interval(diffs, policy['bootstrap_block'], policy['bootstrap_replicates'], policy['seed'])
            base_mean = mean([r['abnormal_mean'] for r in test if r['method'] == baseline and r['top_k'] == top])
            delta = mean(diffs)
            relative = delta/base_mean if delta is not None and base_mean else None
            periods = []
            for period in range(1, 5):
                part = [r for r in rows if r['period'] == period]
                m = mean([r['abnormal_mean_difference'] for r in part])
                md = mean([r['abnormal_median_difference'] for r in part])
                periods.append(dict(period=period, calendar_days=len(part), mean_difference=m,
                                    median_metric_difference=md,
                                    won=m is not None and md is not None and m > 0 and md > 0))
            evidence = dict(baseline=baseline, top_k=top, daily_mean_difference=delta,
                median_daily_mean_difference=median(diffs), daily_median_metric_difference=mean(med_diffs),
                median_daily_median_difference=median(med_diffs), relative_mean_improvement=relative,
                paired_mean_ci95=ci, periods=periods, periods_won=sum(p['won'] for p in periods))
            evidence['passed'] = (all(x is not None and x > 0 for x in
                (delta, median(diffs), mean(med_diffs), median(med_diffs))) and ci is not None and ci[0] > 0
                and relative is not None and relative >= policy['minimum_relative_improvement']
                and evidence['periods_won'] >= policy['minimum_winning_periods'])
            checks.append(evidence)
    main = [r for r in test if r['top_k'] in PRIMARY]
    selected = sum(r['selected_n'] for r in main)
    missing = sum(r['selected_missing_n'] for r in main)
    quality = (bool(main) and selected > 0 and missing/selected <= .01
               and all(r['unfilled_n'] == 0 for r in main)
               and (median([r['universe_n'] for r in main]) or 0) >= policy['minimum_median_universe']
               and (median([r['scorable_n'] for r in main]) or 0) >= policy['minimum_median_universe'])
    adopt = quality and all(c['passed'] for c in checks)
    return dict(simple_adoption_candidate=adopt, quality_gate_passed=quality,
                candidate='simple' if adopt else best_test,
                candidate_basis='RESEARCH_CANDIDATE_ONLY_TEST_BEST_SINGLE_IF_SIMPLE_FAILS',
                prospective_dev_locked_baseline=dev_baseline,
                strongest_single_baseline_dev=dev_baseline,
                strongest_single_baseline_test_descriptive=best_test, test_baseline_scores=test_scores,
                strongest_test_baseline_is_fallback_research_candidate=best_test if not adopt else None,
                comparisons=checks, ml_implemented=False,
                ml_next='CONSIDER_SEPARATE_INCREMENTAL_STUDY' if adopt else 'NO_EVIDENCE_TO_JUSTIFY_ML')
