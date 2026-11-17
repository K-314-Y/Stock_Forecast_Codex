"""Synthetic-only V9 contracts, including main's aggregate-only output boundary."""
import sys
sys.dont_write_bytecode = True
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from contextlib import ExitStack, redirect_stdout
from copy import deepcopy
from datetime import date, timedelta
import builtins
import io
import json
import math
import os
import socket
import subprocess
import unittest
from unittest.mock import patch
from scripts import v9_baseline_robustness_shadow as m


SMALL = {'2024': (0, 0), '2025': (2, 20), '2026': (2, 20)}
SECRET = 'DUMMY_SECRET_SENTINEL_DO_NOT_OUTPUT'


def fixture(diffs=None, counts=None):
    """Build aggregates directly, without prices, probabilities, or V7 training."""
    counts = SMALL if counts is None else counts
    diffs = {'2025': [.3, .3], '2026': [-.1, -.1]} if diffs is None else diffs
    scores = {method: {} for method in m.METHODS}
    for year in m.YEARS:
        for i in range(counts[year][0]):
            d = (date(int(year), 1, 3) + timedelta(weeks=i)).isoformat()
            for method in m.METHODS:
                scores[method][d] = float(1 - diffs[year][i] if method == 'ticker_shrunk'
                                           else 1 if method == 'global' else .8)

    def summary(dates):
        return dict(weeks=len(dates), rows=10*len(dates),
                    metrics={method: dict(rows=10*len(dates), brier=(
                        math.fsum(scores[method][d] for d in dates)/len(dates)
                        if dates else None)) for method in m.METHODS},
                    weekly_mean_brier={method: {d: scores[method][d] for d in dates}
                                       for method in m.METHODS})
    dates = sorted(scores['global'])
    return summary(dates), {y: summary([d for d in dates if d[:4] == y]) for y in m.YEARS}


class Contracts(unittest.TestCase):
    def report(self, evaluation=None, segments=None):
        if evaluation is None:
            evaluation, segments = fixture()
        return m.build_report(evaluation, segments, expected_counts=SMALL)

    def rejected(self, mutate):
        evaluation, segments = fixture()
        mutate(evaluation, segments)
        frozen = deepcopy((evaluation, segments))
        with self.assertRaises(ValueError) as caught:
            self.report(evaluation, segments)
        self.assertNotIn(SECRET, str(caught.exception))
        # NaN is not equal to itself, so compare serialization for immutable inputs.
        self.assertEqual(json.dumps((evaluation, segments)), json.dumps(frozen))

    def test_mixed_years_and_remaining_year_sign_reversal(self):
        report = self.report()
        self.assertAlmostEqual(report['overall']['paired']['delta_global_minus_ticker_shrunk'], .1)
        years = report['calendar_years']
        self.assertEqual((years['2024']['weeks'], years['2024']['rows']), (0, 0))
        self.assertTrue(all(v is None for v in years['2024']['brier'].values()))
        self.assertAlmostEqual(years['2025']['paired']['delta_global_minus_ticker_shrunk'], .3)
        self.assertAlmostEqual(years['2026']['paired']['delta_global_minus_ticker_shrunk'], -.1)
        self.assertEqual(report['worst_year']['year'], '2026')
        self.assertTrue(report['annual_sign_reversal'])
        self.assertTrue(report['leave_one_year_out_sign_reversal'])
        remaining = report['leave_one_year_out_remaining_previously_scored_weeks']
        self.assertTrue(remaining['2025']['sign_reversal_vs_overall'])
        self.assertFalse(remaining['2026']['sign_reversal_vs_overall'])
        self.assertEqual(set(remaining), {'2025', '2026'})
        for year in ('2025', '2026'):
            self.assertEqual((remaining[year]['weeks'], remaining[year]['excluded_weeks']), (2, 2))
        for group in (report['overall'], *years.values()):
            self.assertEqual(set(group['brier']), set(m.METHODS))
            self.assertEqual(sum(group['paired'][key] for key in (
                'weekly_wins', 'weekly_losses', 'weekly_ties')), group['weeks'])

    def test_all_positive_never_promotes(self):
        report = self.report(*fixture({'2025': [.1, .2], '2026': [.3, .4]}))
        self.assertEqual(report['status'], 'RESEARCH_RETROSPECTIVE_ONLY')
        self.assertEqual(report['evaluation_scope'], 'IN_SAMPLE_RETROSPECTIVE_ALREADY_OBSERVED')
        self.assertIsNone(report['winner'])
        self.assertIs(report['claim_independent_superiority'], False)
        self.assertTrue(all(v is False for v in report['permissions'].values()))
        self.assertFalse(report['annual_sign_reversal'])
        self.assertFalse(report['leave_one_year_out_sign_reversal'])
        self.assertIn('V6 Ridge MAE', ' '.join(report['limitations']))

    def test_tie_epsilon_zero_and_normal_wins_losses(self):
        cases = [({'2025': [0, 5e-13], '2026': [-5e-13, 0]}, (0, 0, 4)),
                 ({'2025': [.1, -2e-12], '2026': [-.1, 2e-12]}, (2, 2, 0))]
        for diffs, expected in cases:
            with self.subTest(diffs=diffs):
                paired = self.report(*fixture(diffs))['overall']['paired']
                self.assertEqual(tuple(paired[k] for k in (
                    'weekly_wins', 'weekly_losses', 'weekly_ties')), expected)
        self.assertEqual([m._sign(x) for x in (0, 1e-12, -1e-12)], [0, 0, 0])

    def test_masks_missing_extra_and_disjoint_dates(self):
        def missing(e, s):
            e['weekly_mean_brier']['uniform'].pop('2025-01-03')
        def shifted(e, s):
            t = e['weekly_mean_brier']['uniform']
            t['2025-01-04'] = t.pop('2025-01-03')
        def wrong_method(e, s):
            e['metrics'][SECRET] = e['metrics'].pop('uniform')
        def extra_method(e, s):
            s['2024']['weekly_mean_brier'][SECRET] = {}
        for mutate in (missing, shifted, wrong_method, extra_method):
            with self.subTest(mutate=mutate.__name__):
                self.rejected(mutate)

    def test_cross_year_masks_preserving_counts_and_means_fail_closed(self):
        def overlap(e, s):
            # All methods have identical scores across these two 2025 weeks.
            # Reusing a 2026 date preserves every count and aggregate mean.
            for method in m.METHODS:
                table = s['2025']['weekly_mean_brier'][method]
                table['2026-01-03'] = table.pop('2025-01-03')

        def misassigned(e, s):
            # Exchange complete annual masks: disjoint and covering the same
            # overall dates, with unchanged total counts and weighted means.
            s['2025'], s['2026'] = s['2026'], s['2025']

        for mutate in (overlap, misassigned):
            def preserving_mutation(e, s):
                before = deepcopy(s)
                mutate(e, s)
                self.assertEqual(sum(s[y]['weeks'] for y in m.YEARS), e['weeks'])
                self.assertEqual(sum(s[y]['rows'] for y in m.YEARS), e['rows'])
                for method in m.METHODS:
                    self.assertEqual(
                        math.fsum(s[y]['metrics'][method]['brier'] * s[y]['weeks']
                                  for y in m.YEARS if s[y]['weeks']),
                        math.fsum(before[y]['metrics'][method]['brier'] * before[y]['weeks']
                                  for y in m.YEARS if before[y]['weeks']))
                    for y in ('2025', '2026'):
                        self.assertEqual(m._mean(s[y]['weekly_mean_brier'][method].values()),
                                         s[y]['metrics'][method]['brier'])
            with self.subTest(mutate=mutate.__name__):
                self.rejected(preserving_mutation)

    def test_exact_tie_boundaries_and_annual_count_additivity(self):
        epsilon = m.TIE_EPSILON
        self.assertEqual(epsilon, 1e-12)
        for value, expected in (
                (0.0, 0), (epsilon, 0), (-epsilon, 0),
                (math.nextafter(epsilon, 0.0), 0),
                (math.nextafter(-epsilon, 0.0), 0),
                (math.nextafter(epsilon, math.inf), 1),
                (math.nextafter(-epsilon, -math.inf), -1)):
            with self.subTest(value=value):
                self.assertEqual(m._sign(value), expected)
        e, s = fixture({'2025': [.2, 0], '2026': [-.2, 5e-13]})
        frozen = deepcopy((e, s))
        report = self.report(e, s)
        keys = ('weekly_wins', 'weekly_losses', 'weekly_ties')
        self.assertEqual(tuple(report['overall']['paired'][k] for k in keys), (1, 1, 2))
        for key in keys:
            self.assertEqual(sum(report['calendar_years'][y]['paired'][key] for y in m.YEARS),
                             report['overall']['paired'][key])
        for group in (report['overall'], *report['calendar_years'].values()):
            self.assertEqual(sum(group['paired'][k] for k in keys), group['weeks'])

        actual_paired = m._paired
        def corrupt_annual(scores, dates):
            paired = actual_paired(scores, dates)
            if dates and all(d.startswith('2025') for d in dates):
                # Preserve wins+losses+ties==weeks but break annual additivity.
                paired['weekly_wins'] -= 1
                paired['weekly_losses'] += 1
            return paired
        with patch.object(m, '_paired', side_effect=corrupt_annual):
            with self.assertRaisesRegex(ValueError, 'Annual paired counts differ from overall counts'):
                self.report(e, s)
        self.assertEqual((e, s), frozen)

    def test_invalid_month_day_and_date_alias(self):
        for invalid in ('2025-13-03', '2025-02-30', '20250103',
                        '2025-01-03T00:00:00', SECRET, 1, True):
            def mutate(e, s):
                t = e['weekly_mean_brier']['uniform']
                t[invalid] = t.pop('2025-01-03')
            with self.subTest(invalid=invalid):
                self.rejected(mutate)

    def test_duplicate_weekly_representation_rejected(self):
        def mutate(e, s):
            e['weekly_mean_brier']['uniform'] = [('2025-01-03', .8)] * 4
        self.rejected(mutate)

    def test_bad_scores_every_location(self):
        for value in (None, -.01, 2.01, float('nan'), float('inf'),
                      -float('inf'), True, False, SECRET):
            for location in ('weekly', 'metric', 'annual_weekly', 'annual_metric'):
                def mutate(e, s):
                    summary = s['2025'] if location.startswith('annual') else e
                    if location.endswith('weekly'):
                        summary['weekly_mean_brier']['global']['2025-01-03'] = value
                    else:
                        summary['metrics']['global']['brier'] = value
                with self.subTest(value=value, location=location):
                    self.rejected(mutate)

    def test_missing_scores(self):
        self.rejected(lambda e, s: e['metrics']['global'].pop('brier'))
        self.rejected(lambda e, s: s['2024']['metrics']['global'].pop('brier'))
        self.rejected(lambda e, s: e.pop('weekly_mean_brier'))
        self.rejected(lambda e, s: s['2025']['metrics']['global'].pop('brier'))

    def test_row_and_week_counts(self):
        for key in ('rows', 'weeks'):
            for bad in (True, 1.0, -1, 0, 999, None):
                with self.subTest(key=key, bad=bad):
                    self.rejected(lambda e, s: e.__setitem__(key, bad))
        self.rejected(lambda e, s: e['metrics']['global'].__setitem__('rows', 39))
        self.rejected(lambda e, s: s['2025'].__setitem__('rows', 19))
        self.rejected(lambda e, s: s['2025']['metrics']['uniform'].__setitem__('rows', True))

    def test_overall_annual_means_and_partition(self):
        self.rejected(lambda e, s: e['metrics']['global'].__setitem__('brier', .9))
        self.rejected(lambda e, s: s['2025']['metrics']['uniform'].__setitem__('brier', .9))
        def annual_balanced_change(e, s):
            table = s['2025']['weekly_mean_brier']['uniform']
            table['2025-01-03'], table['2025-01-10'] = .7, .9
        self.rejected(annual_balanced_change)
        def wrong_year(e, s):
            for method in m.METHODS:
                table = s['2025']['weekly_mean_brier'][method]
                table['2026-01-03'] = table.pop('2025-01-03')
        self.rejected(wrong_year)
        def wrong_partition(e, s):
            for method in m.METHODS:
                table = s['2025']['weekly_mean_brier'][method]
                table['2025-01-04'] = table.pop('2025-01-03')
        self.rejected(wrong_partition)
        self.rejected(lambda e, s: s.pop('2024'))
        self.rejected(lambda e, s: s.__setitem__(SECRET, {}))

    def test_fabricated_2024_week(self):
        def mutate(e, s):
            s['2024']['weeks'], s['2024']['rows'] = 1, 10
            for method in m.METHODS:
                s['2024']['weekly_mean_brier'][method]['2024-12-27'] = .8
                s['2024']['metrics'][method] = dict(rows=10, brier=.8)
        self.rejected(mutate)
        counts = dict(SMALL, **{'2024': (1, 10)})
        with self.assertRaises(ValueError):
            m.build_report(*fixture(), expected_counts=counts)

    def test_allowlist_secrets_input_immutable(self):
        e, s = fixture()
        e['latest'] = {'prices': SECRET, 'codes': SECRET, 'rows': SECRET}
        e['metrics']['global']['secret'] = SECRET
        s['2025']['packets'] = [SECRET]
        frozen = deepcopy((e, s))
        report = self.report(e, s)
        encoded = json.dumps(report, allow_nan=False)
        self.assertNotIn(SECRET, encoded)
        self.assertNotIn('2025-01-03', encoded)  # No weekly rows serialized.
        self.assertEqual((e, s), frozen)
        self.assertEqual(self.report(e, s), report)

    def test_production_defaults_and_unequal_year_weights(self):
        diffs = {'2025': [.2]*49, '2026': [-.1]*28}
        e, s = fixture(diffs, m.EXPECTED_COUNTS)
        report = m.build_report(e, s)
        self.assertEqual((report['overall']['weeks'], report['overall']['rows']), (77, 770))
        for year, counts in m.EXPECTED_COUNTS.items():
            self.assertEqual(tuple(report['calendar_years'][year][k]
                                   for k in ('weeks', 'rows')), counts)
        self.assertAlmostEqual(report['overall']['paired']['delta_global_minus_ticker_shrunk'],
                               math.fsum([.2]*49 + [-.1]*28)/77)
        with self.assertRaises(ValueError):
            m.build_report(*fixture())

    def test_production_excludes_only_two_nonempty_years_without_promotion(self):
        e, s = fixture({'2025': [.2]*49, '2026': [-.1]*28}, m.EXPECTED_COUNTS)
        frozen = deepcopy((e, s))
        report = m.build_report(e, s)
        remaining = report['leave_one_year_out_remaining_previously_scored_weeks']
        self.assertNotIn('2024', remaining)
        self.assertEqual(set(remaining), {'2025', '2026'})
        self.assertEqual(len(remaining), 2)
        self.assertEqual((remaining['2025']['excluded_weeks'], remaining['2025']['weeks']),
                         (49, 28))
        self.assertEqual((remaining['2026']['excluded_weeks'], remaining['2026']['weeks']),
                         (28, 49))
        for year, other in (('2025', '2026'), ('2026', '2025')):
            for key, value in report['calendar_years'][other]['paired'].items():
                self.assertEqual(remaining[year][key], value)
        self.assertEqual(report['calendar_years']['2024']['weeks'], 0)
        self.assertIsNone(report['winner'])
        self.assertIs(report['claim_independent_superiority'], False)
        self.assertTrue(all(v is False for v in report['permissions'].values()))
        self.assertIn('Only nonempty calendar years', ' '.join(report['limitations']))
        self.assertEqual((e, s), frozen)

    @unittest.skip("V7 private local source adapter is intentionally not published")
    def test_main_fixed_counts_no_packet_serialization_no_side_effects(self):
        from scripts import v7_weekly_probability_shadow as v7
        e, s = fixture({'2025': [.1]*49, '2026': [-.1]*28}, m.EXPECTED_COUNTS)
        class NeverSerialize:
            def __deepcopy__(self, memo):
                raise AssertionError('Packet copied')
        source = dict(evaluation=e, calendar_segments=s, latest=NeverSerialize(),
                      packets=NeverSerialize(), secret=SECRET)
        out = io.StringIO()
        actual_builder = m.build_report
        with ExitStack() as stack:
            run = stack.enter_context(patch.object(v7, 'run', return_value=source))
            builder = stack.enter_context(patch.object(m, 'build_report', wraps=actual_builder))
            for obj, name in ((builtins, 'open'), (io, 'open'), (socket, 'socket'),
                              (socket, 'create_connection'), (subprocess, 'Popen'),
                              (os, 'system'), (os, 'open'), (os, 'mkdir'), (os, 'rename'),
                              (os, 'replace'), (os, 'unlink'), (Path, 'write_text'),
                              (Path, 'write_bytes')):
                stack.enter_context(patch.object(obj, name, side_effect=AssertionError('forbidden')))
            with redirect_stdout(out):
                m.main()
        run.assert_called_once_with()
        builder.assert_called_once_with(e, s)
        self.assertEqual(json.loads(out.getvalue()), actual_builder(e, s))
        self.assertNotIn(SECRET, out.getvalue())
        self.assertEqual(out.getvalue().count('\n'), 1)


if __name__ == '__main__':
    unittest.main()
