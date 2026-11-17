"""Deterministic, in-memory synthetic fixtures for the frozen P1 contract."""

from contextlib import ExitStack
from collections import Counter
from copy import deepcopy
from datetime import date, timedelta
import builtins
import io
import math
import os
from pathlib import Path
import socket
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import v9_frozen_comparison_contract as m


def fixture(n=26, start=date(2026, 11, 20), candidate=None):
    data = dict.fromkeys(m.QUALIFICATIONS, True)
    data['rows'] = []
    for w in range(n):
        vector = candidate(w) if candidate else [.8, .1, .1]
        for slot in range(10):
            data['rows'].append(dict(
                week=(start + timedelta(weeks=w)).isoformat(), slot=slot,
                truth='FLAT', probabilities={
                    'global': [.6, .2, .2], 'ticker_shrunk': list(vector)}))
    return data


class ContractTests(unittest.TestCase):
    def check_report(self, data, status):
        result = m.evaluate_contract(data)
        self.assertEqual(result['status'], status)
        self.assertIsNone(result['winner'])
        self.assertIs(result['claim_independent_superiority'], False)
        self.assertEqual(set(result['permissions']), set(m.PERMISSIONS))
        self.assertTrue(all(v is False for v in result['permissions'].values()))
        self.assertEqual(result['evaluation_scope'], 'SYNTHETIC_CONTRACT_SIMULATION_ONLY')
        self.assertEqual(result['contract_version'], 'V9-P1-SYNTHETIC-CONTRACT-V2')
        self.assertIn('UNVERIFIED', ' '.join(result['limitations']))
        self.assertIn('neither inferiority nor absence of superiority',
                      ' '.join(result['limitations']))
        self.assertIn('not significance tests', ' '.join(result['limitations']))
        return result

    def rejected(self, data):
        with self.assertRaises(ValueError) as caught:
            m.evaluate_contract(data)
        self.assertEqual(str(caught.exception), 'Invalid synthetic contract input.')
        self.assertIsNone(caught.exception.__cause__)
        self.assertTrue(caught.exception.__suppress_context__)

    def test_constants_and_positive(self):
        self.assertEqual(m.CONTRACT_VERSION, 'V9-P1-SYNTHETIC-CONTRACT-V2')
        self.assertEqual(m.METHODS, ('global', 'ticker_shrunk'))
        self.assertEqual(m.CLASS_ORDER, ('FLAT', 'UP', 'DOWN'))
        self.assertEqual(m.EVALUATION_CUTOFF, '2026-11-17')
        self.assertEqual(m.FIRST_WEEK_ANCHOR, '2026-11-20')
        self.assertEqual((m.MIN_WEEKS, m.MIN_QUARTERS,
                          m.MIN_WEEKS_PER_QUALIFYING_QUARTER), (26, 2, 6))
        self.assertEqual((m.MIN_MEAN_DELTA, m.MIN_WEEKLY_WIN_FRACTION), (.01, .60))
        self.assertEqual(m.TIE_EPS, 1e-12)
        r = self.check_report(fixture(), 'SIMULATED_RULES_MET_NOT_CERTIFIED')
        self.assertEqual(r['counts'], dict(weeks=26, rows=260, calendar_quarters=3))
        self.assertAlmostEqual(r['mean_brier']['global'], .24)
        self.assertAlmostEqual(r['mean_brier']['ticker_shrunk'], .06)
        self.assertAlmostEqual(r['mean_delta_global_minus_ticker_shrunk'], .18)
        self.assertEqual(r['weekly_comparison'], dict(wins=26, losses=0, ties=0))

    def test_near_tie_40_to_37_and_negative(self):
        r = self.check_report(fixture(77, candidate=lambda w: (
            [.6001, .19995, .19995] if w < 40 else [.5999, .20005, .20005])),
            'SIMULATED_RULES_NOT_MET')
        self.assertEqual(r['weekly_comparison'], dict(wins=40, losses=37, ties=0))
        self.assertLess(abs(r['mean_delta_global_minus_ticker_shrunk']), .01)
        r = self.check_report(fixture(candidate=lambda w: [.4, .3, .3]), 'SIMULATED_RULES_NOT_MET')
        self.assertLess(r['mean_delta_global_minus_ticker_shrunk'], 0)

    def test_each_hurdle_and_tie_epsilon(self):
        for positive_weeks, status in ((15, 'SIMULATED_RULES_NOT_MET'),
                                      (16, 'SIMULATED_RULES_MET_NOT_CERTIFIED')):
            self.check_report(fixture(candidate=lambda w: (
                [.8, .1, .1] if w < positive_weeks else [.6, .2, .2])), status)
        self.check_report(fixture(candidate=lambda w: [.601, .1995, .1995]),
                          'SIMULATED_RULES_NOT_MET')  # 100% wins, mean hurdle fails
        for vector in ([.6, .2, .2], [.6000000000001, .19999999999995, .19999999999995]):
            r = self.check_report(fixture(candidate=lambda w: vector), 'SIMULATED_RULES_NOT_MET')
            self.assertEqual(r['weekly_comparison']['ties'], 26)

    def test_exact_win_fraction_and_normalization_tolerance(self):
        for wins, status in ((17, 'SIMULATED_RULES_NOT_MET'),
                             (18, 'SIMULATED_RULES_MET_NOT_CERTIFIED')):
            self.check_report(fixture(30, candidate=lambda w: (
                [.8, .1, .1] if w < wins else [.6, .2, .2])), status)
        data = fixture()
        data['rows'][0]['probabilities']['global'][0] += 5e-11
        self.check_report(data, 'SIMULATED_RULES_MET_NOT_CERTIFIED')
        data['rows'][0]['probabilities']['global'][0] += 2e-10
        self.rejected(data)

    def test_untrusted_objects_are_not_inspected(self):
        class Hostile:
            def __repr__(self):
                raise AssertionError('private repr')
        class Mapping(dict):
            def __iter__(self):
                raise AssertionError('private iteration')
        for bad in (Hostile(), Mapping()):
            self.rejected(bad)
            data = fixture()
            data['rows'][0]['probabilities']['global'][0] = bad
            self.rejected(data)

    def test_weekly_cohorts_are_the_comparison_unit(self):
        data = fixture()
        # Nine tiny slot wins and one big slot loss in every week.
        for row in data['rows']:
            row['probabilities']['ticker_shrunk'] = (
                [.601, .1995, .1995] if row['slot'] else [0, 1, 0])
        r = self.check_report(data, 'SIMULATED_RULES_NOT_MET')
        self.assertEqual(r['weekly_comparison'], dict(wins=0, losses=26, ties=0))

    def test_insufficient_and_one_quarter(self):
        for data in (fixture(0), fixture(25), fixture(6)):
            r = self.check_report(data, 'INSUFFICIENT_COVERAGE')
            self.assertNotIn('mean_brier', r)
            self.assertNotIn('weekly_comparison', r)
        self.assertEqual(m.evaluate_contract(fixture(6))
                         ['counts']['calendar_quarters'], 1)

    def test_fixed_anchor_and_exact_seven_day_continuity(self):
        for start in (date(2026, 11, 19), date(2026, 11, 21),
                      date(2026, 11, 27)):
            self.rejected(fixture(start=start))
        spaced = fixture()
        for row in spaced['rows']:
            offset = (date.fromisoformat(row['week']) - date(2026, 11, 20)).days
            row['week'] = (date(2026, 11, 20) + timedelta(days=2 * offset)).isoformat()
        self.rejected(spaced)  # All good outcomes cannot excuse fortnightly gaps.
        for n in (26, 27):
            data = fixture(n)
            del data['rows'][120:130]  # Entire middle cohort, not an incomplete slot.
            self.rejected(data)  # Invalid schedule even with 26 complete weeks left.
        data = fixture()
        data['anchor'] = m.FIRST_WEEK_ANCHOR
        self.rejected(data)
        with self.assertRaises(TypeError):
            m.evaluate_contract(fixture(), anchor=m.FIRST_WEEK_ANCHOR)

    def test_quarter_coverage_counts_cohorts_without_discarding_weeks(self):
        def distribution(data):
            days = {date.fromisoformat(row['week']) for row in data['rows']}
            return Counter((d.year, (d.month - 1) // 3 + 1) for d in days)

        data = fixture()
        counts = distribution(data)
        self.assertEqual(counts, {(2026, 4): 6, (2027, 1): 13, (2027, 2): 7})
        self.assertGreaterEqual(sum(n >= 6 for n in counts.values()), 2)
        self.check_report(data, 'SIMULATED_RULES_MET_NOT_CERTIFIED')
        # Freeze stays anchored; lower only total-week requirement to isolate
        # the quarter rule: 6 + 5 fails, whereas 6 + 6 qualifies.
        with patch.object(m, 'MIN_WEEKS', 11):
            r = self.check_report(fixture(11), 'INSUFFICIENT_COVERAGE')
            self.assertEqual(r['counts'], dict(weeks=11, rows=110, calendar_quarters=2))
            self.assertNotIn('mean_brier', r)
            self.check_report(fixture(12), 'SIMULATED_RULES_MET_NOT_CERTIFIED')

    def test_small_positive_delta_is_only_an_unmet_engineering_rule(self):
        p = 1 - math.sqrt((.24 - .008) / 1.5)
        r = self.check_report(fixture(candidate=lambda w: [p, (1-p)/2, (1-p)/2]),
                              'SIMULATED_RULES_NOT_MET')
        self.assertAlmostEqual(r['mean_delta_global_minus_ticker_shrunk'], .008)
        self.assertEqual(r['weekly_comparison'], dict(wins=26, losses=0, ties=0))

    def test_qualification_fails_closed_before_rows(self):
        for flag in m.QUALIFICATIONS:
            for value in (False, None, 1, 0, 'True', 'true', [], {}):
                data = fixture()
                data[flag] = value
                data['rows'] = 'PRIVATE_SENTINEL'
                r = self.check_report(data, 'INVALID_DATA_QUALIFICATION')
                self.assertFalse(set(r) & {'counts', 'mean_brier', 'weekly_comparison',
                                           'mean_delta_global_minus_ticker_shrunk'})
                self.assertNotIn('PRIVATE_SENTINEL', repr(r))
            data = fixture()
            del data[flag]
            self.check_report(data, 'INVALID_DATA_QUALIFICATION')

    def test_strict_schemas_and_malformed_objects(self):
        for bad in (None, [], 'PRIVATE_SENTINEL', 42):
            self.rejected(bad)
        for level in ('top', 'row', 'models'):
            for key in ('code', 'symbol', 'price', 'path', 'source'):
                data = fixture()
                target = (data if level == 'top' else data['rows'][0] if level == 'row'
                          else data['rows'][0]['probabilities'])
                target[key] = 'PRIVATE_SENTINEL'
                self.rejected(data)
        for key in ('week', 'slot', 'truth', 'probabilities'):
            data = fixture()
            del data['rows'][0][key]
            self.rejected(data)
        for bad in (None, {}, (), 'PRIVATE_SENTINEL'):
            data = fixture()
            data['rows'] = bad
            self.rejected(data)
        data = fixture()
        del data['rows']
        self.rejected(data)
        for bad in (None, [], 'PRIVATE_SENTINEL'):
            data = fixture()
            data['rows'][0] = bad
            self.rejected(data)
        for bad in (None, [], {'unknown': [1, 0, 0]}, {'global': [1, 0, 0]}):
            data = fixture()
            data['rows'][0]['probabilities'] = bad
            self.rejected(data)

    def test_probability_validation_and_range(self):
        for bad in (math.nan, math.inf, -math.inf, True, '0.6', None,
                    -0.1, 1.1, 10**1000):
            data = fixture()
            data['rows'][0]['probabilities']['global'][0] = bad
            self.rejected(data)
        for bad in ([.6, .2, .3], [1, 1, 1], [], [1, 0], [1, 0, 0, 0],
                    (1, 0, 0), None, 'PRIVATE_SENTINEL'):
            data = fixture()
            data['rows'][0]['probabilities']['ticker_shrunk'] = bad
            self.rejected(data)
        for truth in m.CLASS_ORDER:
            data = fixture()
            for row in data['rows']:
                row['truth'] = truth
                row['probabilities'] = {'global': [0, 0, 0], 'ticker_shrunk': [0, 0, 0]}
                row['probabilities']['global'][(m.CLASS_ORDER.index(truth) + 1) % 3] = 1
                row['probabilities']['ticker_shrunk'][m.CLASS_ORDER.index(truth)] = 1
            r = self.check_report(data, 'SIMULATED_RULES_MET_NOT_CERTIFIED')
            self.assertEqual(r['mean_brier'], {'global': 2, 'ticker_shrunk': 0})

    def test_calendar_slots_truth_and_pairs(self):
        for field, bads in (
            ('week', ['2026-11-17', '2026-11-16', '2027-02-30', '2027-13-01',
                      '20261123', '2026-W48-1', None, True, 'PRIVATE_SENTINEL']),
            ('slot', [-1, 10, True, 0.0, '0', None]),
            ('truth', ['flat', 'UNKNOWN', True, None, []])):
            for bad in bads:
                data = fixture()
                data['rows'][0][field] = bad
                self.rejected(data)
        for mutation in ('duplicate', 'missing', 'two_dates', 'duplicate_week'):
            data = fixture()
            if mutation == 'duplicate':
                data['rows'].append(deepcopy(data['rows'][0]))
            elif mutation == 'missing':
                data['rows'].pop()
            elif mutation == 'two_dates':
                data['rows'][0]['week'] = '2026-11-24'
            else:
                for row in data['rows'][10:20]:
                    row['week'] = data['rows'][0]['week']
            self.rejected(data)

    def test_determinism_nonmutation_and_output_whitelist(self):
        data = fixture()
        frozen = deepcopy(data)
        r = m.evaluate_contract(data)
        self.assertEqual(r, m.evaluate_contract(data))
        data['rows'].reverse()
        self.assertEqual(r, m.evaluate_contract(data))
        data['rows'].reverse()
        self.assertEqual(data, frozen)
        self.assertEqual(set(r), {'contract_version', 'evaluation_scope', 'protocol',
            'winner', 'claim_independent_superiority', 'permissions', 'limitations',
            'counts', 'weekly_comparison', 'mean_brier',
            'mean_delta_global_minus_ticker_shrunk', 'status'})
        for raw in (m.FIRST_WEEK_ANCHOR, 'probabilities', "'truth'", "'slot'", "'source'"):
            self.assertNotIn(raw, repr(r))

    def test_no_io_network_subprocess_or_clock(self):
        data = fixture()
        with ExitStack() as stack:
            for obj, name in ((builtins, 'open'), (io, 'open'), (os, 'open'),
                              (socket, 'socket'), (socket, 'create_connection'),
                              (subprocess, 'Popen'), (subprocess, 'run'),
                              (os, 'system'), (builtins, 'print')):
                stack.enter_context(patch.object(obj, name, side_effect=AssertionError('I/O')))
            class FixedDate(date):
                @classmethod
                def today(cls):
                    raise AssertionError('clock')
            stack.enter_context(patch.object(m, 'date', FixedDate))
            self.check_report(data, 'SIMULATED_RULES_MET_NOT_CERTIFIED')
