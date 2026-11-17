"""Offline historical-asof weekly probabilities; no publication or trading.

Gemini Conditional GO reported by user; not re-contacted (network forbidden).
Date cohorts, not tickers, are the expanding temporal separation unit.
"""
import sys
sys.dont_write_bytecode = True
from pathlib import Path
if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from collections import Counter
from copy import deepcopy
import hashlib
import json
import math
from scripts import v6_long487_lot_feasibility as old

CLASSES = ('FLAT', 'UP', 'DOWN')
METHODS = ('uniform', 'global', 'conditional', 'cross_sectional_rank', 'ticker_shrunk')
MIN_COMPLETED_WEEKS = 12
STRENGTH = 30


def trend(bars, t):
    if t < 20:
        raise ValueError('20 prior closes required')
    return 'POSITIVE' if bars[t]['C'] / bars[t-20]['C'] - 1 >= 0 else 'NEGATIVE'


def rank_groups(series, t):
    """Ten-stock signal-close rank, with deterministic code-ascending ties."""
    if len(series) != 10 or t < 20:
        raise ValueError('Ten tickers and 20 prior closes required')
    returns = {c: b[t]['C'] / b[t-20]['C'] - 1 for c, b in series.items()}
    if not all(math.isfinite(v) for v in returns.values()):
        raise ValueError('Nonfinite rank return')
    codes = sorted(returns, key=lambda c: (-returns[c], c))
    return {c: 'TOP5' if i < 5 else 'BOTTOM5' for i, c in enumerate(codes)}


def classify(y):
    if not math.isfinite(y):
        raise ValueError('Nonfinite return')
    return 'UP' if y >= .01 else 'DOWN' if y <= -.01 else 'FLAT'


def label(bars, start, end):
    return classify(bars[end]['O'] / bars[start]['O'] - 1)


def eligible_cohorts(schedule, t):
    """Never read the unresolved tail, even when predicting after schedule ends."""
    return [k for k in range(len(schedule)-1)
            if 20 <= schedule[k][0] < t and schedule[k+1][1] <= t]


def probabilities(counts, bin_counts):
    n, b = sum(counts.values()), sum(bin_counts.values())
    global_p = tuple((counts[c]+1)/(n+3) for c in CLASSES)
    conditional = tuple((bin_counts[c]+STRENGTH*p)/(b+STRENGTH)
                        for c, p in zip(CLASSES, global_p))
    return dict(uniform=(1/3,)*3, global_=global_p, conditional=conditional)


def predict(series, schedule, t):
    """All ticker forecasts share one completed-cohort pool; no global data."""
    cohorts = eligible_cohorts(schedule, t)
    metadata = dict(completed_weeks=len(cohorts), training_rows=len(cohorts)*len(series),
                    label_max_end=max((schedule[k+1][1] for k in cohorts), default=None))
    ready = t >= 60 and len(cohorts) >= MIN_COMPLETED_WEEKS
    result = dict(t=t, ready=ready, metadata=metadata, predictions={})
    if not ready:
        return result
    counts = Counter()
    bins = {'POSITIVE': Counter(), 'NEGATIVE': Counter()}
    rank_bins = {'TOP5': Counter(), 'BOTTOM5': Counter()}
    ticker_counts = {code: Counter() for code in series}
    for k in cohorts:
        tk, start = schedule[k]
        end = schedule[k+1][1]
        historical_groups = rank_groups(series, tk)
        for code, bars in series.items():
            y = label(bars, start, end)
            counts[y] += 1
            ticker_counts[code][y] += 1
            bins[trend(bars, tk)][y] += 1
            rank_bins[historical_groups[code]][y] += 1
    result['rank_groups'] = rank_groups(series, t)
    for code, bars in series.items():
        p = probabilities(counts, bins[trend(bars, t)])
        rank_p = probabilities(counts, rank_bins[result['rank_groups'][code]])['conditional']
        # Same completed cohorts, fixed 30 global-Laplace pseudo-observations.
        ticker_p = probabilities(counts, ticker_counts[code])['conditional']
        result['predictions'][code] = dict(zip(METHODS,
            (p['uniform'], p['global_'], p['conditional'], rank_p, ticker_p)))
    return result


def guess(p):
    return CLASSES[max(range(3), key=lambda i: p[i])]


def brier(p, y):
    return math.fsum((v-int(c == y))**2 for c, v in zip(CLASSES, p))


def evaluate(series, sessions, schedule):
    """Predictions first, posthoc truth second; exactly one common sample mask."""
    rows = []
    for k in range(len(schedule)-1):
        t, start = schedule[k]
        end = schedule[k+1][1]
        if end >= len(sessions):
            continue
        packet = predict(series, schedule, t)
        if not packet['ready']:
            continue
        for code, bars in series.items():
            rows.append(dict(date=sessions[t], ticker=code, label_end=sessions[end],
                             truth=label(bars, start, end),
                             probabilities=packet['predictions'][code]))
    return rows


def summarize(rows):
    dates = sorted({r['date'] for r in rows})
    metrics, weekly = {}, {}
    for method in METHODS:
        losses = [brier(r['probabilities'][method], r['truth']) for r in rows]
        guesses = [guess(r['probabilities'][method]) for r in rows]
        up = [r for r, g in zip(rows, guesses) if g == 'UP']
        weekly[method] = {d: math.fsum(brier(r['probabilities'][method], r['truth'])
                          for r in rows if r['date'] == d) /
                          sum(r['date'] == d for r in rows) for d in dates}
        metrics[method] = dict(rows=len(rows),
            brier=math.fsum(losses)/len(rows) if rows else None,
            class_mean_squared_error={c: math.fsum(
                (r['probabilities'][method][i]-int(r['truth'] == c))**2
                for r in rows)/len(rows) if rows else None
                for i, c in enumerate(CLASSES)},
            accuracy=sum(g == r['truth'] for g, r in zip(guesses, rows))/len(rows) if rows else None,
            up_guesses=len(up), up_precision=sum(r['truth'] == 'UP' for r in up)/len(up) if up else None)
    def compare(candidate, baselines):
        comparisons = {}
        for baseline in baselines:
            diffs = [weekly[baseline][d]-weekly[candidate][d] for d in dates]
            comparisons[baseline] = dict(
                brier_improvement=metrics[baseline]['brier']-metrics[candidate]['brier'] if rows else None,
                weekly_wins=sum(v > 1e-12 for v in diffs),
                weekly_losses=sum(v < -1e-12 for v in diffs),
                weekly_ties=sum(abs(v) <= 1e-12 for v in diffs))
            if candidate == 'ticker_shrunk':
                comparisons[baseline]['class_loss_delta_candidate_minus_baseline'] = {
                    c: metrics[candidate]['class_mean_squared_error'][c] -
                       metrics[baseline]['class_mean_squared_error'][c] if rows else None
                    for c in CLASSES}
        return comparisons
    return dict(weeks=len(dates), rows=len(rows), metrics=metrics,
                conditional_vs=compare('conditional', ('global', 'uniform')),
                cross_sectional_rank_vs=compare('cross_sectional_rank', ('global', 'conditional')),
                ticker_shrunk_vs=compare('ticker_shrunk', ('global',)),
                weekly_mean_brier=weekly)


def source_hashes():
    paths = (Path(__file__), Path(old.__file__), Path(old.v1.__file__),
             Path(__file__).resolve().parents[1]/'tests/test_v7_weekly_probability_shadow.py')
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}


def display_probabilities(p):
    """Four decimals with exact 10000-unit sum; rounding only for display."""
    units = [math.floor(v*10000) for v in p]
    order = sorted(range(3), key=lambda i: (-(p[i]*10000-units[i]), i))
    for i in order[:10000-sum(units)]:
        units[i] += 1
    return dict(zip(CLASSES, (f'{u/10000:.4f}' for u in units)))


def run():
    sources = source_hashes()
    series, sessions, hashes = old.v1.load_inputs()
    frozen = deepcopy((series, sessions))
    if (len(series), len(sessions), sessions[0], sessions[-1]) != (
            10, 487, '2024-08-01', '2026-07-31'):
        raise ValueError('Unexpected offline coverage')
    schedule = old.v1.schedule(sessions)
    rows = evaluate(series, sessions, schedule)
    latest = predict(series, schedule, len(sessions)-1)
    if not latest['ready'] or len(latest['predictions']) != 10:
        raise AssertionError('Latest forecast missing')
    segments = {str(y): summarize([r for r in rows if r['date'].startswith(str(y))])
                for y in (2024, 2025, 2026)}
    # Annual segments are used; do not multiply correlated ticker rows into weeks.
    if (series, sessions) != frozen or sources != source_hashes() or hashes != old.v1.load_inputs()[2]:
        raise AssertionError('Input/source mutation')
    end = latest['metadata']['label_max_end']
    evaluation = summarize(rows)
    rank_improvement = evaluation['cross_sectional_rank_vs']['global']['brier_improvement']
    ticker_improvement = evaluation['ticker_shrunk_vs']['global']['brier_improvement']
    return dict(status='EXPERIMENTAL_HISTORICAL_ASOF_NOT_LIVE',
        review='User reports Gemini Argon Conditional GO before implementation; no re-contact or post-review',
        rules=dict(classes=CLASSES, target='O[j[k+1]]/O[j[k]]-1', up_at_least=.01,
            down_at_most=-.01, min_completed_weeks=MIN_COMPLETED_WEEKS,
            conditional_strength=STRENGTH, global_laplace=1, tuning=False,
            ticker_shrunk_strength=STRENGTH,
            feature='sign(C[t]/C[t-20]-1); zero is POSITIVE',
            rank_feature='C[t]/C[t-20]-1 across all ten at each historical signal close; sort (-return, code ascending); TOP5/BOTTOM5',
            embargo='whole date cohort j[k+1]<=prediction close index',
            scoring_warmup=60, tie_break=CLASSES, independent_ticker_samples=False),
        evaluation=evaluation, calendar_segments=segments,
        candidate_status='historical rejected' if rank_improvement <= 0 else 'historical exploratory only',
        ticker_shrunk_status='historical rejected' if ticker_improvement <= 0 else 'historical mechanism check only',
        next_development_goal='100-stock real-data expansion; stop adding factors to these ten stocks'
            if ticker_improvement <= 0 else 'No production promotion; known-history mechanism check only',
        posthoc_adaptive_model_selection=True, certification=False, winner_promotion=False,
        scored_range=dict(first_signal=rows[0]['date'] if rows else None,
            last_signal=rows[-1]['date'] if rows else None,
            last_target_end=rows[-1]['label_end'] if rows else None),
        latest=dict(signal_date=sessions[-1], cutoff_date=sessions[-1],
            label_max_end_date=sessions[end] if end is not None else None,
            **latest['metadata'], target_observed=False, target_dates_unknown=True,
            note='Next weekly open-to-open horizon; no future sessions or prices invented',
            conditional={c: display_probabilities(p['conditional'])
                         for c, p in sorted(latest['predictions'].items())},
            ticker_shrunk={c: display_probabilities(p['ticker_shrunk'])
                           for c, p in sorted(latest['predictions'].items())},
            cross_sectional_rank={c: dict(group=latest['rank_groups'][c],
                probabilities=display_probabilities(p['cross_sectional_rank']))
                for c, p in sorted(latest['predictions'].items())},
            rank_prediction_groups=2, rank_individualized_ticker_classes=False,
            all_method_probabilities=latest['predictions']),
        inputs_unchanged=True, sources_unchanged=True,
        limitations=[
            '10 strongly correlated retrospectively selected stocks; market factors confound results.',
            '2024-2026 already used; NOT a true holdout. Calendar segments are descriptive only.',
            'Ticker frequencies may remember volatility/FLAT rates without UP/DOWN directional skill; inspect class losses.',
            'PIT, data rights, dividends and corporate actions NOT certified; raw-price targets.',
            'Experimental research only; no production/training eligibility, promotion or trading signal.',
            'Historical close 2026-07-31 only, not live today; unresolved outcomes absent.',
            'Existing Ridge point regression has no directly comparable probability Brier; separate comparison only.',
            'Gemini post-review considered but not performed under no-network constraint.'])


def main():
    print(json.dumps(run(), ensure_ascii=False, allow_nan=False, separators=(',', ':')))


if __name__ == '__main__':
    main()
