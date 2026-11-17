"""Fixed offline supervised experiment. Aggregate output only; no artifacts.

ARGON_PRE_REVIEW_CONDITIONAL_GO_SYNTHETIC_METHODOLOGY_ONLY.
User-reported abstract methodology review; Gemini did not inspect code or data.
No external verification or post-review is claimed.
"""
import sys
sys.dont_write_bytecode = True
from pathlib import Path
if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import json
import math
import numpy as np
from sklearn.preprocessing import StandardScaler
from sklearn.linear_model import LogisticRegression
from lightgbm import LGBMClassifier
from scripts import v7_pilot30_expand_and_score as p30
from scripts import v7_weekly_probability_shadow as v7

CLASSES = ('FLAT', 'UP', 'DOWN')
TRAINED = ('logistic_pilot30_v1', 'lightgbm_pilot30_v1')
METHODS = ('global', 'ticker_shrunk') + TRAINED
MIN_WEEKS = 20


def features(series, t):
    """Read only the 61 closes ending at signal t, never future rows."""
    if t < 60 or not series:
        raise ValueError('FEATURE_HISTORY')
    result, r20 = {}, []
    for code, bars in series.items():
        closes = np.asarray([bars[i]['C'] for i in range(t-60, t+1)], dtype=float)
        if not np.isfinite(closes).all() or (closes <= 0).any():
            raise ValueError('FEATURE_PRICE')
        ret = [closes[-1]/closes[-1-n]-1 for n in (5, 20, 60)]
        vol = float(np.std(np.diff(np.log(closes[-21:])), ddof=0))
        result[code] = ret + [vol]
        r20.append(ret[1])
    breadth = sum(r > 0 for r in r20)/len(r20)
    mean = math.fsum(r20)/len(r20)
    for row in result.values():
        row.extend((breadth, row[1]-mean))
        if not all(math.isfinite(x) for x in row):
            raise ValueError('FEATURE_FINITE')
    return result


def training_cohorts(schedule, t):
    return [j for j in v7.eligible_cohorts(schedule, t) if schedule[j][0] >= 60]


def checked_probability(values):
    p = tuple(float(x) for x in values)
    if len(p) != 3 or not all(math.isfinite(x) and 0 <= x <= 1 for x in p) or abs(sum(p)-1) > 1e-9:
        raise ValueError('PROBABILITY_SIMPLEX')
    return p


def ordered_probabilities(model, x):
    classes = list(model.classes_)
    if len(classes) != 3 or set(classes) != set(CLASSES):
        raise ValueError('CLASS_MAPPING')
    return [checked_probability([row[classes.index(c)] for c in CLASSES])
            for row in model.predict_proba(x)]


def predict(series, schedule, t):
    cohorts = training_cohorts(schedule, t)
    if len(cohorts) < MIN_WEEKS:
        return None
    codes = list(series)
    current = features(series, t)
    with p30.fixed_rank_cardinality():
        baseline = v7.predict(series, schedule, t)
    if not baseline['ready']:
        raise ValueError('BASELINE_NOT_READY')
    predictions = {c: {m: checked_probability(baseline['predictions'][c][m])
                       for m in METHODS[:2]} for c in codes}
    x, y = [], []
    for j in cohorts:
        tj, start = schedule[j]
        end = schedule[j+1][1]
        if end > t or tj >= t:
            raise ValueError('TRAINING_CUTOFF')
        historical = features(series, tj)
        for c in codes:
            x.append(historical[c])
            y.append(v7.label(series[c], start, end))
    fallback = set(y) != set(CLASSES)
    if fallback:
        for c in codes:
            for method in TRAINED:
                predictions[c][method] = predictions[c]['global']
    else:
        x = np.asarray(x)
        query = np.asarray([current[c] for c in codes])
        scaler = StandardScaler().fit(x)
        logistic = LogisticRegression(C=0.3, max_iter=200, solver='lbfgs', random_state=314)
        logistic.fit(scaler.transform(x), y)
        tree = LGBMClassifier(objective='multiclass', num_class=3, n_estimators=80,
            num_leaves=7, max_depth=3, learning_rate=0.05, min_child_samples=30,
            reg_lambda=2.0, random_state=314, n_jobs=1, verbosity=-1)
        tree.fit(x, y)
        # Use the underlying booster array interface to avoid sklearn feature-name warnings.
        lp = ordered_probabilities(logistic, scaler.transform(query))
        tp = [checked_probability([row[list(tree.classes_).index(c)] for c in CLASSES])
              for row in tree.booster_.predict(query)]
        for i, c in enumerate(codes):
            predictions[c].update({TRAINED[0]: lp[i], TRAINED[1]: tp[i]})
    return dict(predictions=predictions, fallback=fallback,
                training_weeks=len(cohorts), label_max_end=max(schedule[j+1][1] for j in cohorts))


def summarize(weeks):
    result = dict(weeks=len(weeks), rows=sum(w['rows'] for w in weeks), metrics={})
    for method in METHODS:
        avg = lambda values: math.fsum(values)/len(values) if values else None
        losses = [w['losses'][method] for w in weeks]
        diffs = [w['losses']['ticker_shrunk']-w['losses'][method] for w in weeks]
        result['metrics'][method] = dict(weekly_mean_brier=avg(losses),
            per_class_loss={c: avg([w['class_losses'][method][i] for w in weeks])
                            for i, c in enumerate(CLASSES)},
            vs_ticker_shrunk=dict(weekly_wins=sum(d > 1e-12 for d in diffs),
                weekly_losses=sum(d < -1e-12 for d in diffs),
                weekly_ties=sum(abs(d) <= 1e-12 for d in diffs),
                brier_improvement=avg(diffs)))
    return result


def evaluate(series, sessions, schedule):
    weeks = []
    for k in range(len(schedule)-1):
        t, start = schedule[k]
        end = schedule[k+1][1]
        if end >= len(sessions):
            continue
        # All four predictions exist before accessing any current target label.
        packet = predict(series, schedule, t)
        if packet is None:
            continue
        if set(packet['predictions']) != set(series):
            raise ValueError('COMMON_MASK')
        sums = {m: np.zeros(3) for m in METHODS}
        for c, bars in series.items():
            truth = v7.label(bars, start, end)
            target = np.asarray([int(truth == name) for name in CLASSES])
            if set(packet['predictions'][c]) != set(METHODS):
                raise ValueError('COMMON_METHODS')
            for m in METHODS:
                p = np.asarray(checked_probability(packet['predictions'][c][m]))
                sums[m] += (p-target)**2
        class_losses = {m: (sums[m]/len(series)).tolist() for m in METHODS}
        weeks.append(dict(year=str(sessions[t])[:4], rows=len(series),
            fallback=packet['fallback'], class_losses=class_losses,
            losses={m: math.fsum(class_losses[m]) for m in METHODS}))
    aggregate = summarize(weeks)
    return dict(evaluation=aggregate,
        per_year={year: summarize([w for w in weeks if w['year'] == year]) for year in ('2025', '2026')},
        fallback_weeks={m: sum(w['fallback'] for w in weeks) for m in TRAINED},
        fallback_prediction_rows={m: sum(w['rows'] for w in weeks if w['fallback']) for m in TRAINED},
        model_result={m: ('negative_result' if aggregate['metrics'][m]['vs_ticker_shrunk']['brier_improvement'] is not None
                         and aggregate['metrics'][m]['vs_ticker_shrunk']['brier_improvement'] <= 0
                         else 'exploratory_only' if weeks else 'no_evaluation') for m in TRAINED})


def run():
    ctx = p30.context()
    new, _ = p30.load_saved(ctx)
    blocks = ctx['old'] + new
    p30.validate_blocks(blocks, ctx['identity']['codes'], ctx['calendar'])
    eligible = [b for b in blocks if all(row['O'] is not None and row['C'] is not None for row in b['rows'])]
    series = {b['Code']: b['rows'] for b in eligible}
    sessions = ctx['calendar']
    if (len(blocks), len(series), len(sessions)) != (30, 28, 379):
        raise ValueError('VERIFIED_COVERAGE')
    # Reject nonpositive/nonfinite observations without imputation.
    if any(not isinstance(r[key], (int, float)) or not math.isfinite(r[key]) or r[key] <= 0
           for bars in series.values() for r in bars for key in ('O', 'C')):
        raise ValueError('INPUT_PRICE')
    return dict(status='ALREADY_OBSERVED_HISTORICAL_SHADOW', training_eligible=False,
        independent_holdout=False, promotion=False, trading=False,
        gemini_review='ARGON_PRE_REVIEW_CONDITIONAL_GO_SYNTHETIC_METHODOLOGY_ONLY',
        stocks=len(series), excluded_missing=len(blocks)-len(series), sessions=len(sessions),
        min_completed_whole_weeks=MIN_WEEKS, classes=CLASSES,
        common_mask=True, tuning=False, cross_cohort_comparison=False,
        limitations=['Retrospective complete-case selection; survivorship/missingness bias.',
                     'PIT and source rights not certified; raw-price corporate-action effects possible.',
                     'Correlated stocks and overlapping history; annual aggregates are descriptive.'],
        **evaluate(series, sessions, v7.old.v1.schedule(sessions)))


if __name__ == '__main__':
    print(json.dumps(run(), ensure_ascii=False, allow_nan=False, separators=(',', ':')))
