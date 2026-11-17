"""Retrospective research sensitivity analysis; aggregate output, no artifacts.

Independent Gemini Conditional Go reported by supervising context (process
3376393); this implementation does not claim a code or post-review.
"""
import sys
sys.dont_write_bytecode = True
from pathlib import Path
if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from collections import Counter, defaultdict
import json
import math
import numpy as np
from scripts import v9_supervised_pilot30_shadow as old_ml
from scripts import v7_weekly_probability_shadow as v7
from scripts import v7_pilot30_expand_and_score as p30

CLASSES = old_ml.CLASSES
METHODS = old_ml.METHODS
TRAINED = old_ml.TRAINED
MIN_WEEKS = 20


def valid(value):
    return isinstance(value, (int, float)) and math.isfinite(value) and value > 0


def asof_universe(blocks, t):
    """Membership reads only O/C in the 61 sessions ending at t."""
    if t < 60:
        return {}
    return {b['Code']: b['rows'] for b in blocks
            if len(b['rows']) > t and all(valid(b['rows'][i][key])
                for i in range(t-60, t+1) for key in ('O', 'C'))}


def observed_label(bars, start, end):
    if 0 <= start < end < len(bars) and valid(bars[start]['O']) and valid(bars[end]['O']):
        return v7.label(bars, start, end)
    return None


def training_data(blocks, schedule, t):
    x, y, cohorts, ends = [], [], set(), []
    counts, ticker_counts = Counter(), defaultdict(Counter)
    for j in v7.eligible_cohorts(schedule, t):
        tj, start = schedule[j]
        end = schedule[j+1][1]
        if end > t or tj >= t:
            raise ValueError('TRAINING_CUTOFF')
        historical = asof_universe(blocks, tj)
        if len(historical) < 10:
            continue
        signals = old_ml.features(historical, tj)
        for code, bars in historical.items():
            truth = observed_label(bars, start, end)
            if truth is None:
                continue
            x.append(signals[code])
            y.append(truth)
            counts[truth] += 1
            ticker_counts[code][truth] += 1
            cohorts.add(j)
            ends.append(end)
    return dict(x=x, y=y, counts=counts, ticker_counts=ticker_counts,
                training_weeks=len(cohorts), label_max_end=max(ends, default=None))


def ordered_probabilities(model, x, global_p):
    if set(model.classes_) != set(CLASSES) or len(model.classes_) != 3:
        return [old_ml.checked_probability(global_p) for _ in x]
    return old_ml.ordered_probabilities(model, x)


def predict(blocks, schedule, t):
    active = asof_universe(blocks, t)
    if len(active) < 10:
        return None
    train = training_data(blocks, schedule, t)
    if train['training_weeks'] < MIN_WEEKS:
        return None
    current = old_ml.features(active, t)
    codes = list(active)
    counts = train['counts']
    global_p = tuple((counts[c]+1)/(sum(counts.values())+3) for c in CLASSES)
    predictions = {}
    for code in codes:
        tc = train['ticker_counts'].get(code, Counter())
        shrunk = tuple((tc[c]+v7.STRENGTH*p)/(sum(tc.values())+v7.STRENGTH)
                       for c, p in zip(CLASSES, global_p))
        if shrunk != v7.probabilities(counts, tc)['conditional']:
            raise ValueError('SHRINKAGE_PARITY')
        predictions[code] = dict(global_=global_p, ticker_shrunk=shrunk)
        predictions[code]['global'] = predictions[code].pop('global_')
    fallback = set(train['y']) != set(CLASSES)
    if fallback:
        lp = tp = [global_p for _ in codes]
    else:
        x = np.asarray(train['x'])
        query = np.asarray([current[c] for c in codes])
        scaler = old_ml.StandardScaler().fit(x)
        logistic = old_ml.LogisticRegression(C=0.3, max_iter=200, solver='lbfgs', random_state=314)
        logistic.fit(scaler.transform(x), train['y'])
        tree = old_ml.LGBMClassifier(objective='multiclass', num_class=3, n_estimators=80,
            num_leaves=7, max_depth=3, learning_rate=0.05, min_child_samples=30,
            reg_lambda=2.0, random_state=314, n_jobs=1, verbosity=-1)
        tree.fit(x, train['y'])
        lp = ordered_probabilities(logistic, scaler.transform(query), global_p)
        tp = [old_ml.checked_probability([row[list(tree.classes_).index(c)] for c in CLASSES])
              for row in tree.booster_.predict(query)]
    for i, code in enumerate(codes):
        predictions[code].update({TRAINED[0]: lp[i], TRAINED[1]: tp[i]})
    return dict(predictions=predictions, fallback=fallback,
                training_weeks=train['training_weeks'], label_max_end=train['label_max_end'])


def summarize(weeks):
    n = sum(w['rows'] for w in weeks)
    result = dict(weeks=len(weeks), rows=n, metrics={})
    for method in METHODS:
        class_loss = [math.fsum(w['sums'][method][i] for w in weeks)/n if n else None
                      for i in range(3)]
        diffs = [(sum(w['sums']['ticker_shrunk'])-sum(w['sums'][method]))/w['rows']
                 for w in weeks if w['rows']]
        result['metrics'][method] = dict(brier=math.fsum(class_loss) if n else None,
            per_class_loss=dict(zip(CLASSES, class_loss)),
            weekly_mean_brier=math.fsum(sum(w['sums'][method])/w['rows']
                for w in weeks if w['rows'])/len(diffs) if diffs else None,
            vs_ticker_shrunk=dict(weekly_wins=sum(bool(d > 1e-12) for d in diffs),
                weekly_losses=sum(bool(d < -1e-12) for d in diffs),
                weekly_ties=sum(bool(abs(d) <= 1e-12) for d in diffs),
                brier_improvement=(math.fsum(sum(w['sums']['ticker_shrunk'])-
                    sum(w['sums'][method]) for w in weeks)/n if n else None)))
    return result


def evaluate(blocks, sessions, schedule):
    """Pure in-memory evaluation. Target truth and legacy grouping follow forecasts."""
    weeks, common_weeks, extra_weeks = [], [], []
    coverage, train_weeks = Counter(), []
    forecast_rows = no_truth = fallback_weeks = 0
    legacy = None
    for k in range(len(schedule)-1):
        t, start = schedule[k]
        end = schedule[k+1][1]
        if end >= len(sessions):
            continue
        packet = predict(blocks, schedule, t)
        if packet is None:
            continue
        # Future-missing complete-case filter is used exclusively for reporting.
        if legacy is None:
            legacy = {b['Code'] for b in blocks if all(valid(r[key])
                      for r in b['rows'] for key in ('O', 'C'))}
        active = asof_universe(blocks, t)
        if set(packet['predictions']) != set(active):
            raise ValueError('COMMON_MASK')
        coverage[len(active)] += 1
        forecast_rows += len(active)
        train_weeks.append(packet['training_weeks'])
        fallback_weeks += packet['fallback']
        groups = {name: dict(year=str(sessions[t])[:4], rows=0,
                    sums={m: np.zeros(3) for m in METHODS})
                  for name in ('all', 'common', 'extra')}
        for code, predictions in packet['predictions'].items():
            if set(predictions) != set(METHODS):
                raise ValueError('COMMON_METHODS')
            checked = {m: np.asarray(old_ml.checked_probability(predictions[m])) for m in METHODS}
            truth = observed_label(active[code], start, end)
            if truth is None:
                no_truth += 1
                continue
            target = np.asarray([int(truth == c) for c in CLASSES])
            for group in ('all', 'common' if code in legacy else 'extra'):
                groups[group]['rows'] += 1
                for m in METHODS:
                    groups[group]['sums'][m] += (checked[m]-target)**2
        weeks.append(groups['all'])
        common_weeks.append(groups['common'])
        extra_weeks.append(groups['extra'])
    return dict(evaluation=summarize(weeks), forecast_rows=forecast_rows,
        no_truth_rows=no_truth, active_stock_week_counts=dict(sorted(coverage.items())),
        training_week_range=[min(train_weeks), max(train_weeks)] if train_weeks else [],
        fallback_weeks=fallback_weeks,
        per_year={year: summarize([w for w in weeks if w['year'] == year])
                  for year in sorted({w['year'] for w in weeks})},
        same_asof_model_subgroups=dict(legacy_common=summarize(common_weeks),
                                      additional=summarize(extra_weeks)))


def run():
    ctx = p30.context()
    extra, _ = p30.load_saved(ctx)
    blocks = ctx['old'] + extra
    p30.validate_blocks(blocks, ctx['identity']['codes'], ctx['calendar'])
    if len(blocks) != 30 or len(ctx['calendar']) != 379:
        raise ValueError('VERIFIED_COVERAGE')
    return dict(status='RETROSPECTIVE_RESEARCH_SENSITIVITY_ONLY',
        training_eligible=False, official_certification=False, trading=False,
        classes=CLASSES, min_completed_whole_weeks=MIN_WEEKS, common_mask=True,
        independent_holdout=False, tuning=False, licensed_data_publication=False,
        gemini_review='SUPERVISOR_REPORTED_PRE_REVIEW_CONDITIONAL_GO',
        limitations=[
            'Fixed 2025-10-01 universe selection remains future-contaminated for early 2025.',
            'No independent PIT validation, source-rights certification or accuracy promotion.',
            'Legacy-common and additional rows use the SAME new as-of models; old fixed-28 scores are not comparable.',
            'Historical observed sensitivity analysis; correlated stocks and corporate actions remain limitations.'],
        **evaluate(blocks, ctx['calendar'], v7.old.v1.schedule(ctx['calendar'])))


if __name__ == '__main__':
    print(json.dumps(run(), ensure_ascii=False, allow_nan=False, separators=(',', ':')))
