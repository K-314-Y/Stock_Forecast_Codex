"""Offline math, temporal, immutable-input and aggregate-output contracts."""
import sys
sys.dont_write_bytecode = True
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from collections import Counter
from contextlib import ExitStack, redirect_stdout
from copy import deepcopy
import builtins
import io
import json
import math
import os
import socket
import subprocess
import unittest
from unittest.mock import patch
from scripts import v9_market_breadth_challenger as c
from scripts import v7_weekly_probability_shadow as m


def fixture():
    schedule = [(20+5*k, 21+5*k) for k in range(32)]
    series = {f'slot_{slot}': [dict(O=100*(1+(slot % 3-1)*.003)**d,
                                   C=100+.01*d*(slot-4)) for d in range(190)]
              for slot in range(10)}
    return series, schedule, schedule[20][0]


class MathAndTemporal(unittest.TestCase):
    def setUp(self):
        self.series, self.schedule, self.t = fixture()

    def test_toy_math_distinct_priors_and_normalized_bounds(self):
        p = c.predict(self.series, self.schedule, self.t)
        base = m.predict(self.series, self.schedule, self.t)
        cohorts = m.eligible_cohorts(self.schedule, self.t)
        # Independently construct one class-fraction vector per completed week.
        ys, weights = [], []
        bt = sum(b[self.t]['C'] > b[self.t-20]['C'] for b in self.series.values())/10
        for k in cohorts:
            tk, start = self.schedule[k]
            end = self.schedule[k+1][1]
            labels = [m.label(b, start, end) for b in self.series.values()]
            ys.append(tuple(labels.count(y)/10 for y in m.CLASSES))
            bk = sum(b[tk]['C'] > b[tk-20]['C'] for b in self.series.values())/10
            weights.append(1-abs(bk-bt))
        pg = tuple((sum(y[i] for y in ys)+1/3)/(len(ys)+1) for i in range(3))
        pr = tuple((10*pg[i]+sum(w*y[i] for w, y in zip(weights, ys)))/
                   (10+sum(weights)) for i in range(3))
        distinct = set()
        for code, values in p['predictions'].items():
            q = base['predictions'][code]['ticker_shrunk']
            raw = [q[i]*pr[i]/pg[i] for i in range(3)]
            expected = [x/sum(raw) for x in raw]
            for actual, want in zip(values[c.NAME], expected):
                self.assertAlmostEqual(actual, want)
            for vector in values.values():
                self.assertTrue(all(math.isfinite(x) and 0 < x < 1 for x in vector))
                self.assertAlmostEqual(math.fsum(vector), 1)
            self.assertEqual(values['ticker_shrunk'], q)
            distinct.add(values[c.NAME])
        self.assertGreater(len(distinct), 1)

    def test_week_sample_unit_one_uniform_week_ten_prior_weeks(self):
        y = (.1, .7, .2)
        pg, pr = c._posterior([(.5, y)], .5)
        self.assertEqual(c.PRIOR_WEEKS, 10)
        for i in range(3):
            self.assertAlmostEqual(pg[i], (y[i]+1/3)/2)
            self.assertAlmostEqual(pr[i]-pg[i], (y[i]-pg[i])/11)
        # Ten perfectly correlated tickers must not count as ten weeks.
        self.assertNotAlmostEqual(pr[1], (10*pg[1]+10*y[1])/20)

    def test_continuous_five_six_breadth_and_strict_zero(self):
        self.assertEqual(c._breadth(self.series, self.t), .5)
        changed = deepcopy(self.series)
        changed['slot_4'][self.t]['C'] += .01
        self.assertEqual(c._breadth(changed, self.t), .6)
        y = (0, 1, 0)
        weeks = [(.5, y)]
        pg, p5 = c._posterior(weeks, .5)
        _, p6 = c._posterior(weeks, .6)
        _, p7 = c._posterior(weeks, .7)
        self.assertAlmostEqual(p6[1], (10*pg[1]+.9)/(10+.9))
        self.assertGreater(p5[1], p6[1])
        self.assertGreater(p6[1], p7[1])
        # Around the former 5-vs-6 boundary there is no discontinuity.
        _, left = c._posterior(weeks, .55-1e-9)
        _, right = c._posterior(weeks, .55+1e-9)
        self.assertLess(max(abs(a-b) for a, b in zip(left, right)), 1e-9)

    def test_future_bars_and_uncompleted_previous_endpoint_invariance(self):
        before = c.predict(self.series, self.schedule, self.t)
        changed = deepcopy(self.series)
        for bars in changed.values():
            for bar in bars[self.t+1:]:
                bar.update(O=9999, C=.001)
        self.assertEqual(before, c.predict(changed, self.schedule, self.t))
        changed = deepcopy(self.series)
        # Previous signal's unresolved weekly label ends one session after t.
        k = 19
        endpoint = self.schedule[k+1][1]
        self.assertGreater(endpoint, self.t)
        self.assertNotIn(k, m.eligible_cohorts(self.schedule, self.t))
        for bars in changed.values():
            bars[endpoint]['O'] *= 4
        self.assertEqual(before, c.predict(changed, self.schedule, self.t))

    def test_guard_never_reads_future_or_negative_and_truncated_equivalence(self):
        owner = self
        class Guard:
            def __init__(self, bars):
                self.bars = bars
            def __len__(self):
                return len(self.bars)
            def __getitem__(self, i):
                owner.assertTrue(type(i) is int and 0 <= i <= owner.t)
                return self.bars[i]
        before = c.predict(self.series, self.schedule, self.t)
        guarded = {code: Guard(bars) for code, bars in self.series.items()}
        self.assertEqual(before, c.predict(guarded, self.schedule, self.t))
        short = {code: bars[:self.t+1] for code, bars in self.series.items()}
        self.assertEqual(before, c.predict(short, self.schedule, self.t))

    def test_breadth_uses_historical_signal_not_label_endpoint(self):
        calls = []
        original = c._breadth
        def observed(series, t):
            calls.append(t)
            return original(series, t)
        with patch.object(c, '_breadth', side_effect=observed):
            c.predict(self.series, self.schedule, self.t)
        expected = [self.schedule[k][0] for k in m.eligible_cohorts(self.schedule, self.t)]
        self.assertEqual(calls, expected+[self.t])

    def test_permutation_and_inputs_unchanged(self):
        frozen = deepcopy((self.series, self.schedule))
        a = c.predict(self.series, self.schedule, self.t)
        permuted = dict(reversed(list(self.series.items())))
        self.assertEqual(a, c.predict(permuted, self.schedule, self.t))
        self.assertEqual((self.series, self.schedule), frozen)

    def test_guards_sanitized_and_no_cohorts(self):
        for bad in (-1, 20, 59, True, 120.0, 'private sentinel', None, 190):
            with self.assertRaisesRegex(ValueError, '^Invalid bounded challenger input.$'):
                c.predict(self.series, self.schedule, bad)
        for value in (0, -1, float('nan'), float('inf'), True, 'private sentinel'):
            for field in ('O', 'C'):
                changed = deepcopy(self.series)
                changed['slot_0'][self.t][field] = value
                with self.assertRaisesRegex(ValueError, '^Invalid bounded challenger input.$'):
                    c.predict(changed, self.schedule, self.t)
        for mutate in (lambda s: s.pop('slot_0'),
                       lambda s: s['slot_0'].pop(),
                       lambda s: s['slot_0'][10].pop('C')):
            changed = deepcopy(self.series)
            mutate(changed)
            with self.assertRaises(ValueError):
                c.predict(changed, self.schedule, self.t)
        packet = c.predict(self.series, [], self.t)
        self.assertFalse(packet['ready'])
        self.assertEqual(packet['predictions'], {})
        for schedule in ([(-1, 0)], [(20, -1)], [(20, 21), (20, 22)], [(20., 21)]):
            with self.assertRaises(ValueError):
                c.predict(self.series, schedule, self.t)
        # Date alignment is checked only inside the bounded prefix.
        changed = deepcopy(self.series)
        changed['slot_0'][0]['Date'] = 'private sentinel'
        with self.assertRaises(ValueError):
            c.predict(changed, self.schedule, self.t)


def _local_fixture():
    """Keep private loader results local; sanitize loader failures."""
    try:
        return m.old.v1.load_inputs()
    except Exception:
        raise RuntimeError('Offline fixture unavailable.') from None


class OfflineFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        paths = (Path(m.__file__), Path(m.old.__file__), Path(m.old.v1.__file__))
        cls.sources = {p: p.read_bytes() for p in paths}
        cls.series, cls.sessions, cls.hashes = _local_fixture()
        cls.frozen = deepcopy((cls.series, cls.sessions))
        cls.schedule = m.old.v1.schedule(cls.sessions)
        cls.rows = c._evaluate(cls.series, cls.sessions, cls.schedule)
        cls.base = m.evaluate(cls.series, cls.sessions, cls.schedule)
        cls.report = c.run()

    def test_exact_v7_baselines_and_common_77_week_770_row_mask(self):
        self.assertEqual(len(self.rows), 770)
        self.assertTrue([(r['date'], r['ticker'], r['label_end'], r['truth']) for r in self.rows] ==
                        [(r['date'], r['ticker'], r['label_end'], r['truth']) for r in self.base])
        self.assertEqual(len({r['date'] for r in self.rows}), 77)
        for row, base in zip(self.rows, self.base):
            for method in c.METHODS[:2]:
                self.assertTrue(row['probabilities'][method] == base['probabilities'][method])
        self.assertEqual(set(Counter(r['date'] for r in self.rows).values()), {10})
        base_summary = m.summarize(self.base)
        for method in c.METHODS[:2]:
            self.assertEqual(self.report['overall']['metrics'][method]['brier'],
                             base_summary['metrics'][method]['brier'])

    def test_annual_counts_weekly_scores_and_class_decomposition(self):
        report = self.report
        for year, weeks in (('2025', 49), ('2026', 28)):
            self.assertEqual(report['calendar_years'][year]['weeks'], weeks)
            self.assertEqual(report['calendar_years'][year]['rows'], weeks*10)
        for summary in (report['overall'], *report['calendar_years'].values()):
            for method in c.METHODS:
                self.assertAlmostEqual(summary['weekly_brier_mean'][method],
                                       summary['metrics'][method]['brier'])
                self.assertAlmostEqual(sum(summary['metrics'][method]['class_mse'].values()),
                                       summary['metrics'][method]['brier'])
            for comparison in summary['candidate_vs'].values():
                self.assertEqual(sum(comparison[k] for k in
                    ('weekly_wins', 'weekly_losses', 'weekly_ties')), summary['weeks'])
            self.assertAlmostEqual(sum(summary['class_mse_delta_vs_ticker'].values()),
                -summary['candidate_vs']['ticker_shrunk']['brier_improvement'])
        for method in c.METHODS:
            weighted = sum(v['metrics'][method]['brier']*v['weeks']
                           for v in report['calendar_years'].values())/77
            self.assertAlmostEqual(weighted, report['overall']['metrics'][method]['brier'])
        for baseline in c.METHODS[:2]:
            for key in ('weekly_wins', 'weekly_losses', 'weekly_ties'):
                self.assertEqual(sum(v['candidate_vs'][baseline][key]
                                     for v in report['calendar_years'].values()),
                                 report['overall']['candidate_vs'][baseline][key])
        improvement = report['overall']['candidate_vs']['ticker_shrunk']['brier_improvement']
        self.assertEqual(report['candidate_status'], 'historical rejected' if improvement <= 0
                         else 'historical exploratory only')
        for flag in ('certification', 'independent_validation', 'winner_selected', 'trading', 'tuning'):
            self.assertFalse(report[flag])

    def test_sources_and_private_inputs_unchanged(self):
        self.assertTrue((self.series, self.sessions) == self.frozen)
        again = _local_fixture()
        self.assertTrue(again == (self.series, self.sessions, self.hashes))
        self.assertTrue(all(p.read_bytes() == raw for p, raw in self.sources.items()))

    def test_aggregate_only_stdout_offline_no_writes_or_subprocess(self):
        def readonly(opener):
            def checked(file, mode='r', *args, **kwargs):
                self.assertFalse(any(ch in mode for ch in 'wax+'))
                return opener(file, mode, *args, **kwargs)
            return checked
        out = io.StringIO()
        with ExitStack() as stack:
            for obj, name in ((builtins, 'open'), (io, 'open')):
                stack.enter_context(patch.object(obj, name, side_effect=readonly(getattr(obj, name))))
            for obj, name in ((socket, 'socket'), (socket, 'create_connection'),
                              (subprocess, 'Popen'), (os, 'system'), (os, 'open'),
                              (os, 'mkdir'), (os, 'rename'), (os, 'replace'), (os, 'unlink'),
                              (Path, 'write_text'), (Path, 'write_bytes')):
                stack.enter_context(patch.object(obj, name, side_effect=AssertionError('forbidden IO')))
            with redirect_stdout(out):
                c.main()
        text = out.getvalue()
        self.assertEqual(json.loads(text), self.report)
        self.assertEqual(text.count('\n'), 1)
        # All output keys are aggregate/report fields; no accidental row/table tail.
        forbidden = {'ticker', 'code', 'Date', 'O', 'C', 'date', 'label_end', 'truth',
                     'predictions', 'probabilities', 'latest', 'hashes', 'weekly_mean_brier'}
        def inspect(value):
            if isinstance(value, dict):
                self.assertFalse(set(value) & forbidden)
                for item in value.values():
                    inspect(item)
            elif isinstance(value, list):
                for item in value:
                    inspect(item)
        inspect(json.loads(text))
        # Use booleans so a failure never prints a private code, date or hash.
        self.assertTrue(all(str(code) not in text for code in self.series))
        self.assertTrue(all(day not in text for day in self.sessions))
        self.assertTrue(all(digest not in text for digest in self.hashes.values()))


if __name__ == '__main__':
    unittest.main()
