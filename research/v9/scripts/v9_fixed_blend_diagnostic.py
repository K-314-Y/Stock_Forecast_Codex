"""Fixed, predeclared retrospective intervention; no artifacts or promotion.

Gemini 4 Argon Medium design discussion took place in the supervising chat.
Only aggregate diagnostics were shared; no raw stock data was sent.
"""
import sys
sys.dont_write_bytecode = True
from pathlib import Path
if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import json
import math
from collections import Counter
from scripts import v9_asof_pilot30_shadow as a

ALPHA = 0.2
CLASSES = tuple(a.CLASSES)
ORIGINAL = tuple(a.METHODS)
BLENDS = dict(zip(a.TRAINED, ('blend_logistic', 'blend_lightgbm')))
METHODS = ORIGINAL + tuple(BLENDS.values())


def checked(values):
    values = tuple(a.old_ml.checked_probability(values))
    if len(values) != 3 or any(not math.isfinite(x) or x < 0 or x > 1 for x in values) or not math.isclose(math.fsum(values), 1, rel_tol=0, abs_tol=1e-12):
        raise ValueError('INVALID_SIMPLEX')
    return values


def predict(blocks, schedule, t):
    """Delegate once, then perform pure probability arithmetic without truth."""
    packet = a.predict(blocks, schedule, t)
    if packet is None:
        return None
    predictions = {}
    for code, original in packet['predictions'].items():
        if set(original) != set(ORIGINAL):
            raise ValueError('ORIGINAL_METHODS_REQUIRED')
        values = {m: checked(original[m]) for m in ORIGINAL}
        result = dict(original)
        q = values['ticker_shrunk']
        for model, blend in BLENDS.items():
            result[blend] = checked(tuple((1-ALPHA)*qc + ALPHA*pc for qc, pc in zip(q, values[model])))
        predictions[code] = result
    return dict(packet, predictions=predictions)


def summarize(weeks):
    n = sum(w['rows'] for w in weeks)
    scored = [w for w in weeks if w['rows']]
    metrics = {}
    for m in METHODS:
        losses = [math.fsum(w['sums'][m][i] for w in weeks)/n if n else None for i in range(3)]
        diffs = [(sum(w['sums'][m])-sum(w['sums']['ticker_shrunk']))/w['rows'] for w in scored]
        metrics[m] = dict(brier=math.fsum(losses) if n else None,
            per_class_loss=dict(zip(CLASSES, losses)),
            weekly_mean_brier=math.fsum(sum(w['sums'][m])/w['rows'] for w in scored)/len(scored) if scored else None,
            weekly_wins=sum(d < -1e-12 for d in diffs), weekly_losses=sum(d > 1e-12 for d in diffs),
            weekly_ties=sum(abs(d) <= 1e-12 for d in diffs))
    diagnostics = {}
    for model, blend in BLENDS.items():
        A = math.fsum(w['ab'][model][0] for w in weeks)/n if n else None
        B = math.fsum(w['ab'][model][1] for w in weeks)/n if n else None
        delta = 2*ALPHA*A + ALPHA**2*B if n else None
        actual = metrics[blend]['brier']-metrics['ticker_shrunk']['brier'] if n else None
        error = actual-delta if n else None
        if error is not None and abs(error) > 1e-12:
            raise ValueError('BRIER_IDENTITY')
        diagnostics[model] = dict(A=A, B=B, theoretical_delta=delta, actual_delta=actual, identity_error=error)
    return dict(weeks=len(scored), rows=n, metrics=metrics, diagnostics=diagnostics)


def evaluate(blocks, sessions, schedule):
    # Phase 1: construct ALL evaluation forecasts before accessing target truth.
    forecasts = []
    coverage = Counter()
    for k in range(len(schedule)-1):
        t, start = schedule[k]
        end = schedule[k+1][1]
        if end >= len(sessions):
            continue
        packet = predict(blocks, schedule, t)
        if packet is None:
            continue
        active = a.asof_universe(blocks, t)
        if set(packet['predictions']) != set(active):
            raise ValueError('COMMON_MASK')
        probabilities = {}
        for code, row in packet['predictions'].items():
            if set(row) != set(METHODS):
                raise ValueError('COMMON_METHODS')
            probabilities[code] = {m: checked(row[m]) for m in METHODS}
        forecasts.append((str(sessions[t])[:4], start, end, active, probabilities))
        coverage[len(active)] += 1
    # Future-complete grouping is reporting only, after all forecasts exist.
    common = {b['Code'] for b in blocks if all(a.valid(r[key]) for r in b['rows'] for key in ('O', 'C'))}
    groups = {g: [] for g in ('all', 'common', 'additional')}
    no_truth = 0
    for year, start, end, active, probabilities in forecasts:
        current = {g: dict(year=year, rows=0, sums={m: [0., 0., 0.] for m in METHODS},
            ab={m: [0., 0.] for m in BLENDS}) for g in groups}
        for code, row in probabilities.items():
            truth = a.observed_label(active[code], start, end)
            if truth is None:
                no_truth += 1
                continue
            if truth not in CLASSES:
                raise ValueError('INVALID_LABEL')
            y = tuple(float(truth == c) for c in CLASSES)
            q = row['ticker_shrunk']
            for group in ('all', 'common' if code in common else 'additional'):
                w = current[group]
                w['rows'] += 1
                for m in METHODS:
                    for i in range(3):
                        w['sums'][m][i] += (row[m][i]-y[i])**2
                for m in BLENDS:
                    d = tuple(p-qc for p, qc in zip(row[m], q))
                    w['ab'][m][0] += math.fsum(dc*(qc-yc) for dc, qc, yc in zip(d, q, y))
                    w['ab'][m][1] += math.fsum(dc*dc for dc in d)
        for group in groups:
            groups[group].append(current[group])
    return dict(forecast_weeks=len(forecasts), forecast_rows=sum(len(f[4]) for f in forecasts),
        no_truth_rows=no_truth, active_stock_week_counts=dict(sorted(coverage.items())),
        evaluation=summarize(groups['all']),
        per_year={year: summarize([w for w in groups['all'] if w['year'] == year]) for year in sorted({w['year'] for w in groups['all']})},
        same_asof_model_subgroups={g: summarize(groups[g]) for g in ('common', 'additional')})


def run():
    ctx = a.p30.context()
    extra, _ = a.p30.load_saved(ctx)
    blocks = ctx['old'] + extra
    a.p30.validate_blocks(blocks, ctx['identity']['codes'], ctx['calendar'])
    if len(blocks) != 30 or len(ctx['calendar']) != 379:
        raise ValueError('VERIFIED_COVERAGE')
    return dict(alpha=ALPHA, classes=CLASSES, retrospective_exploratory_only=True,
        independent_holdout=False, model_promotion=False, trading=False,
        gemini_review='SUPERVISING_CHAT_ARGON_PRE_AND_POST_REVIEW_AGGREGATES_ONLY',
        limitations=['Known historical sample; no alpha tuning or official winner selection.',
            'Global source/universe selection caveats remain; no new time-vintage certification.',
            'Different model cohort from old fixed28; no cross-sample comparison.'],
        **evaluate(blocks, ctx['calendar'], a.v7.old.v1.schedule(ctx['calendar'])))


if __name__ == '__main__':
    print(json.dumps(run(), allow_nan=False, ensure_ascii=False))
