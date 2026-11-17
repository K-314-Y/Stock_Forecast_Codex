"""Fixed, local price-only ticker_breadth_continuous_v1 research challenger.

Breadth is the fraction of the same ten closes strictly above their own close
20 common sessions earlier. Each completed V7 cohort contributes ONE weekly
FLAT/UP/DOWN fraction vector. The global prior adds one uniform pseudo-week;
the regime posterior adds ten global-prior WEEKS and weights each real week
by 1-abs(past_breadth-current_breadth). Multiply each V7 ticker_shrunk vector
by regime/global class ratios and normalize, preserving ticker differences.
No tuning, hard breadth bins, persistence, trading, or independent validation.
The user supplied Gemini pre-review concerns; no network review is performed.
Only run() loads private local inputs; only aggregate summaries leave run().
"""
import sys
sys.dont_write_bytecode = True
from pathlib import Path
if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from collections import Counter
import json
import math
from scripts import v7_weekly_probability_shadow as m

NAME = 'ticker_breadth_continuous_v1'
METHODS = ('global', 'ticker_shrunk', NAME)
PRIOR_WEEKS = 10
ERROR = 'Invalid bounded challenger input.'


def _require(ok):
    if not ok:
        raise ValueError(ERROR)


def _positive(x):
    return type(x) in (int, float) and math.isfinite(x) and x > 0


def _bounded(series, schedule, t):
    """Copy/validate only the as-of prefix; never inspect a future bar."""
    _require(type(t) is int and t >= 60 and len(series) == 10)
    _require(all(len(bars) > t for bars in series.values()))
    _require(len({len(bars) for bars in series.values()}) == 1)
    previous = -1
    for tk, start in schedule:
        _require(type(tk) is int and type(start) is int and 0 <= tk < start)
        _require(tk > previous)
        previous = tk
    bounded, calendar = {}, None
    for code, bars in series.items():
        prefix, dates = [], []
        for i in range(t+1):
            bar = bars[i]
            _require(_positive(bar['C']) and _positive(bar['O']))
            prefix.append({'C': bar['C'], 'O': bar['O']})
            dates.append(bar.get('Date'))
        if any(d is not None for d in dates):
            _require(all(type(d) is str for d in dates))
            _require(all(a < b for a, b in zip(dates, dates[1:])))
        if calendar is None:
            calendar = dates
        _require(dates == calendar)
        bounded[code] = prefix
    return bounded


def _breadth(series, t):
    _require(type(t) is int and t >= 20)
    # Bounded inputs have already passed finite/positive validation; no ratio
    # is needed, avoiding overflow while retaining strict greater-than semantics.
    return sum(bars[t]['C'] > bars[t-20]['C'] for bars in series.values()) / 10


def _posterior(weeks, breadth):
    """One fraction vector per week, never ten ticker observations per week."""
    _require(bool(weeks) and 0 <= breadth <= 1)
    pg = tuple((math.fsum(y[c] for _, y in weeks)+1/3)/(len(weeks)+1)
               for c in range(3))
    weights = [1-abs(b-breadth) for b, _ in weeks]
    pr = tuple((PRIOR_WEEKS*pg[c] + math.fsum(
        w*y[c] for w, (_, y) in zip(weights, weeks))) /
        (PRIOR_WEEKS+math.fsum(weights)) for c in range(3))
    return pg, pr


def _predict(series, schedule, t):
    bounded = _bounded(series, schedule, t)
    cohorts = m.eligible_cohorts(schedule, t)
    # Validate eligible indices before allowing V7 to access any of them.
    for k in cohorts:
        tk, start = schedule[k]
        end = schedule[k+1][1]
        _require(20 <= tk < start < end <= t)
    baseline = m.predict(bounded, schedule, t)
    result = dict(ready=baseline['ready'], predictions={},
                  metadata=dict(completed_weeks=len(cohorts), sample_unit='week',
                                prior_weeks=PRIOR_WEEKS))
    if not baseline['ready'] or not cohorts:
        return result
    weeks = []
    for k in cohorts:
        tk, start = schedule[k]
        end = schedule[k+1][1]
        counts = Counter(m.label(bars, start, end) for bars in bounded.values())
        weeks.append((_breadth(bounded, tk), tuple(counts[c]/10 for c in m.CLASSES)))
    pg, pr = _posterior(weeks, _breadth(bounded, t))
    for code in bounded:
        old = baseline['predictions'][code]
        raw = tuple(q*r/g for q, r, g in zip(old['ticker_shrunk'], pr, pg))
        _require(all(_positive(x) for x in raw))
        total = math.fsum(raw)
        _require(_positive(total))
        p = tuple(x/total for x in raw)
        _require(all(_positive(x) for x in p) and abs(math.fsum(p)-1) < 1e-12)
        result['predictions'][code] = {
            'global': old['global'], 'ticker_shrunk': old['ticker_shrunk'], NAME: p}
    return result


def predict(series, schedule, t):
    """Return internal per-code probabilities; no IO, mutations, or future reads.

    Requires ten series on a common index (Date, when present, must agree).
    Bad bounded inputs fail with a constant message that reveals no data.
    V7's completed-week warmup and readiness mask are retained exactly.
    """
    try:
        return _predict(series, schedule, t)
    except (ValueError, TypeError, KeyError, IndexError, OverflowError, ZeroDivisionError):
        raise ValueError(ERROR) from None


def _evaluate(series, sessions, schedule):
    """Private in-memory rows: predict first, then read the unseen target."""
    rows = []
    _require(all(len(b) == len(sessions) for b in series.values()))
    for k in range(len(schedule)-1):
        t, start = schedule[k]
        end = schedule[k+1][1]
        if end >= len(sessions):
            continue
        packet = predict(series, schedule, t)
        if not packet['ready']:
            continue
        for code, bars in series.items():
            _require(0 <= start < end < len(bars))
            _require(_positive(bars[start]['O']) and _positive(bars[end]['O']))
            rows.append(dict(date=sessions[t], ticker=code,
                             label_end=sessions[end], truth=m.label(bars, start, end),
                             probabilities=packet['predictions'][code]))
    return rows


def _summary(rows):
    dates = sorted({r['date'] for r in rows})
    metrics, weekly = {}, {}
    for method in METHODS:
        metrics[method] = dict(
            brier=math.fsum(m.brier(r['probabilities'][method], r['truth'])
                             for r in rows)/len(rows),
            class_mse={c: math.fsum((r['probabilities'][method][i] -
                                   int(r['truth'] == c))**2 for r in rows)/len(rows)
                       for i, c in enumerate(m.CLASSES)})
        weekly[method] = [math.fsum(m.brier(r['probabilities'][method], r['truth'])
                           for r in rows if r['date'] == d)/10 for d in dates]
    comparisons = {}
    for baseline in METHODS[:2]:
        diffs = [b-c for b, c in zip(weekly[baseline], weekly[NAME])]
        comparisons[baseline] = dict(
            brier_improvement=metrics[baseline]['brier']-metrics[NAME]['brier'],
            weekly_wins=sum(d > 1e-12 for d in diffs),
            weekly_losses=sum(d < -1e-12 for d in diffs),
            weekly_ties=sum(abs(d) <= 1e-12 for d in diffs))
    return dict(weeks=len(dates), rows=len(rows), metrics=metrics,
                weekly_brier_mean={method: math.fsum(v)/len(v)
                                   for method, v in weekly.items()},
                candidate_vs=comparisons,
                class_mse_delta_vs_ticker={c: metrics[NAME]['class_mse'][c] -
                    metrics['ticker_shrunk']['class_mse'][c] for c in m.CLASSES})


def run():
    """Safe local loading boundary; return aggregates only, never source hashes."""
    try:
        series, sessions, _ = m.old.v1.load_inputs()
        schedule = m.old.v1.schedule(sessions)
        rows = _evaluate(series, sessions, schedule)
        counts = Counter(r['date'] for r in rows)
        _require(len(rows) == 770 and len(counts) == 77 and set(counts.values()) == {10})
        years = {y: [r for r in rows if r['date'].startswith(y)] for y in ('2025', '2026')}
        _require(tuple(len(v) for v in years.values()) == (490, 280))
        overall = _summary(rows)
        improvement = overall['candidate_vs']['ticker_shrunk']['brier_improvement']
        return dict(model=NAME, overall=overall,
            calendar_years={y: _summary(v) for y, v in years.items()},
            candidate_status='historical rejected' if improvement <= 0 else 'historical exploratory only',
            certification=False, independent_validation=False, winner_selected=False,
            trading=False, tuning=False, sample_unit='week', prior_weeks=PRIOR_WEEKS,
            limitations=[
                '77 correlated historical weeks from ten retrospectively selected stocks.',
                'Already examined history; annual segments are descriptive, not independent validation.',
                'Small improvement is not certified; no promotion or training eligibility.',
                'PIT, rights, corporate actions and raw-price targets remain uncertified.',
                'User supplied Gemini pre-review concerns; no network or post-review performed.'])
    except (ValueError, TypeError, KeyError, IndexError, OSError, OverflowError):
        raise ValueError('Local challenger evaluation failed.') from None


def main():
    print(json.dumps(run(), ensure_ascii=False, allow_nan=False, separators=(',', ':')))


if __name__ == '__main__':
    main()
