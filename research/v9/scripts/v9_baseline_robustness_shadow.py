"""Aggregate-only descriptive robustness of already observed V7 Brier scores.

User reports completed Gemini 4 Argon Medium pre-review: Conditional Go.
No refit, tuning, holdout training, promotion, persistence, or independent claim.
"""
import sys
sys.dont_write_bytecode = True
from datetime import date
import json
import math
from pathlib import Path

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

METHODS = ('uniform', 'global', 'conditional', 'cross_sectional_rank', 'ticker_shrunk')
YEARS = ('2024', '2025', '2026')
EXPECTED_COUNTS = {'2024': (0, 0), '2025': (49, 490), '2026': (28, 280)}
TIE_EPSILON = 1e-12
MEAN_TOLERANCE = 1e-12


def _require(condition, message):
    # Fixed messages deliberately never interpolate untrusted input values.
    if not condition:
        raise ValueError(message)


def _mapping(value):
    # A dict cannot represent duplicate keys. Reject other representations and
    # custom dict subclasses rather than silently collapsing duplicate dates.
    _require(type(value) is dict, 'Expected plain aggregate mapping')
    return value


def _count(value):
    _require(type(value) is int and value >= 0, 'Invalid aggregate count')
    return value


def _score(value):
    _require(type(value) in (float, int), 'Missing or invalid Brier score')
    _require(0 <= value <= 2, 'Brier score outside [0,2]')
    value = float(value)
    _require(math.isfinite(value), 'Nonfinite Brier score')
    return value


def _signal_date(value):
    _require(type(value) is str, 'Invalid weekly signal date')
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise ValueError('Invalid weekly signal date') from None
    _require(parsed.isoformat() == value, 'Noncanonical weekly signal date')
    return value


def _mean(values):
    values = tuple(values)
    return math.fsum(values) / len(values) if values else None


def _same_mean(a, b):
    return a is b if a is None or b is None else math.isclose(
        a, b, rel_tol=0, abs_tol=MEAN_TOLERANCE)


def _validate_summary(summary, weeks, rows):
    summary = _mapping(summary)
    _require(_count(summary.get('weeks')) == weeks, 'Unexpected week count')
    _require(_count(summary.get('rows')) == rows, 'Unexpected row count')
    metrics = _mapping(summary.get('metrics'))
    weekly = _mapping(summary.get('weekly_mean_brier'))
    _require(set(metrics) == set(METHODS) == set(weekly), 'Method mask mismatch')
    scores, means, common = {}, {}, None
    for method in METHODS:
        metric = _mapping(metrics[method])
        _require(_count(metric.get('rows')) == rows, 'Method row count mismatch')
        table = _mapping(weekly[method])
        dates = {_signal_date(d) for d in table}
        _require(len(dates) == weeks, 'Weekly date count mismatch')
        if common is None:
            common = dates
        _require(dates == common, 'Weekly method date mask mismatch')
        scores[method] = {d: _score(table[d]) for d in sorted(dates)}
        if weeks:
            means[method] = _score(metric.get('brier'))
        else:
            _require('brier' in metric and metric['brier'] is None,
                     'Empty calendar segment must have null Brier')
            means[method] = None
        _require(_same_mean(_mean(scores[method].values()), means[method]),
                 'Weekly mean differs from aggregate Brier')
    return scores, means, common


def _sign(value):
    if value is None or abs(value) <= TIE_EPSILON:
        return 0
    return 1 if value > 0 else -1


def _paired(scores, dates):
    differences = [scores['global'][d] - scores['ticker_shrunk'][d]
                   for d in sorted(dates)]
    signs = [_sign(v) for v in differences]
    wins, losses, ties = (signs.count(s) for s in (1, -1, 0))
    _require(wins + losses + ties == len(dates), 'Unaccounted paired weeks')
    return dict(weeks=len(dates), delta_global_minus_ticker_shrunk=_mean(differences),
                weekly_wins=wins, weekly_losses=losses, weekly_ties=ties)


def build_report(evaluation, calendar_segments, *, expected_counts=None):
    """Pure allowlist report from two aggregate objects; never accepts packets.

    expected_counts is a synthetic-test seam; main always uses production counts.
    Rows are validated in aggregate, NOT independently counted within each week.
    All reported means/deltas use equal week weights and math.fsum.
    """
    expected = dict(EXPECTED_COUNTS if expected_counts is None else expected_counts)
    _require(set(expected) == set(YEARS), 'Expected calendar years mismatch')
    for year in YEARS:
        pair = expected[year]
        _require(type(pair) in (tuple, list) and len(pair) == 2,
                 'Invalid expected counts')
        weeks, rows = map(_count, pair)
        _require(rows == 10 * weeks, 'Expected aggregate rows must be ten times weeks')
    _require(tuple(expected['2024']) == (0, 0), '2024 must remain empty')
    weeks = sum(expected[y][0] for y in YEARS)
    rows = sum(expected[y][1] for y in YEARS)
    _require(weeks > 0, 'No scored weeks')
    scores, input_means, dates = _validate_summary(evaluation, weeks, rows)
    segments = _mapping(calendar_segments)
    _require(set(segments) == set(YEARS), 'Calendar year mask mismatch')
    annual, partitions, annual_means = {}, {}, {}
    union = set()
    for year in YEARS:
        annual_scores, means, subset = _validate_summary(segments[year], *expected[year])
        _require(all(d[:4] == year for d in subset), 'Annual date outside calendar year')
        _require(subset == {d for d in dates if d[:4] == year},
                 'Annual date partition mismatch')
        _require(not union.intersection(subset), 'Overlapping annual partitions')
        union.update(subset)
        for method in METHODS:
            # Identical observations, not merely matching means or intersections.
            _require(annual_scores[method] == {d: scores[method][d] for d in subset},
                     'Annual weekly scores differ from overall scores')
        partitions[year], annual_means[year] = subset, means
        annual[year] = dict(weeks=expected[year][0], rows=expected[year][1],
                            brier={m: _mean(annual_scores[m].values()) for m in METHODS},
                            paired=_paired(scores, subset))
    _require(union == dates, 'Annual partitions do not cover evaluation')
    overall_brier = {m: _mean(scores[m].values()) for m in METHODS}
    for method in METHODS:
        weighted = math.fsum(annual_means[y][method] * expected[y][0]
                             for y in YEARS if expected[y][0]) / weeks
        _require(_same_mean(weighted, input_means[method]),
                 'Annual weighted mean differs from overall Brier')
    paired = _paired(scores, dates)
    for key in ('weekly_wins', 'weekly_losses', 'weekly_ties'):
        _require(sum(annual[y]['paired'][key] for y in YEARS) == paired[key],
                 'Annual paired counts differ from overall counts')
    overall_delta = paired['delta_global_minus_ticker_shrunk']
    nonempty = [y for y in YEARS if partitions[y]]
    worst = min(nonempty, key=lambda y: (annual[y]['paired'][
        'delta_global_minus_ticker_shrunk'], y))
    remaining = {}
    for year in nonempty:
        comparison = _paired(scores, dates - partitions[year])
        comparison['excluded_weeks'] = len(partitions[year])
        comparison['sign_reversal_vs_overall'] = (
            _sign(overall_delta) * _sign(comparison['delta_global_minus_ticker_shrunk']) < 0)
        remaining[year] = comparison
    return dict(
        status='RESEARCH_RETROSPECTIVE_ONLY',
        evaluation_scope='IN_SAMPLE_RETROSPECTIVE_ALREADY_OBSERVED',
        winner=None, claim_independent_superiority=False,
        permissions={name: False for name in (
            'data_rights_verified', 'pit_verified', 'corporate_actions_verified',
            'training_allowed', 'official_allowed', 'forecast_allowed',
            'trade_allowed', 'publish_allowed', 'persist_allowed', 'promotion_allowed')},
        brier_definition='3-class SUM of squared errors; range [0,2]; lower is better',
        delta_definition='global minus ticker_shrunk; positive is better for ticker_shrunk',
        weighting='equal weight per scored week; math.fsum',
        tie_epsilon=TIE_EPSILON, mean_validation_absolute_tolerance=MEAN_TOLERANCE,
        overall=dict(weeks=weeks, rows=rows, brier=overall_brier, paired=paired),
        calendar_years=annual,
        worst_year=dict(year=worst, delta_global_minus_ticker_shrunk=annual[worst][
            'paired']['delta_global_minus_ticker_shrunk']),
        worst_brier_year_by_method={m: max(nonempty, key=lambda y: (
            annual[y]['brier'][m], y)) for m in METHODS},
        annual_sign_reversal=any(_sign(annual[y]['paired'][
            'delta_global_minus_ticker_shrunk']) * _sign(annual[z]['paired'][
            'delta_global_minus_ticker_shrunk']) < 0 for y in nonempty for z in nonempty),
        leave_one_year_out_remaining_previously_scored_weeks=remaining,
        leave_one_year_out_sign_reversal=any(v['sign_reversal_vs_overall']
                                             for v in remaining.values()),
        limitations=[
            'Aggregate-only: cannot independently prove EVERY week has exactly 10 observations; uneven counts may cancel.',
            'Aggregate-only: cannot independently check raw probability simplex or as-of leakage/PIT.',
            'Previously observed in-sample history; no future or prospective evidence, independent superiority, or promotion.',
            'Leave-one-year-out only averages REMAINING previously-scored weeks; no refitting, holdout training, or holdout evidence.',
            'Only nonempty calendar years are excluded; removing an empty year is an identity, not another comparison.',
            'No raw rows, prices, ticker codes, latest forecasts, or packets are included.',
            'V6 Ridge MAE is incomparable with probability Brier.',
            'Duplicate keys already collapsed upstream into a dict cannot be recovered; non-dict weekly representations are rejected.',
            'Data rights and corporate actions are not certified; no training or operational eligibility.'])


def main():
    from scripts import v7_weekly_probability_shadow as v7
    source = v7.run()
    report = build_report(source['evaluation'], source['calendar_segments'])
    print(json.dumps(report, ensure_ascii=False, allow_nan=False, separators=(',', ':')))


if __name__ == '__main__':
    main()
