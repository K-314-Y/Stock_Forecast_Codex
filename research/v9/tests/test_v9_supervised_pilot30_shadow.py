"""Synthetic invariants plus one private validated aggregate-only integration."""
import sys
sys.dont_write_bytecode = True
import copy
import io
import json
import math
import socket
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from unittest.mock import patch
import numpy as np
from scripts import v9_supervised_pilot30_shadow as pilot


def synthetic():
    series = {f'synthetic_{c}': [dict(C=100*math.exp(.03*math.sin(i*.21+c)+.0002*i),
                                    O=100*math.exp(.04*math.sin(i*.35+c)))
                               for i in range(235)] for c in range(10)}
    schedule = [(t, t+1) for t in range(60, 231, 5)]
    sessions = ['2025-synthetic']*150 + ['2026-synthetic']*85
    return series, sessions, schedule


class SyntheticTests(unittest.TestCase):
    def test_feature_formula_and_prefix(self):
        series, _, _ = synthetic()
        original = copy.deepcopy(series)
        t = 100
        actual = pilot.features(series, t)
        r20 = [bars[t]['C']/bars[t-20]['C']-1 for bars in series.values()]
        for c, bars in series.items():
            expected = [bars[t]['C']/bars[t-n]['C']-1 for n in (5, 20, 60)]
            logs = [math.log(bars[i]['C']/bars[i-1]['C']) for i in range(t-19, t+1)]
            expected += [np.std(logs), sum(r > 0 for r in r20)/len(r20), expected[1]-np.mean(r20)]
            np.testing.assert_allclose(actual[c], expected, atol=1e-14)
        self.assertEqual(actual, pilot.features({c: b[:t+1] for c, b in series.items()}, t))
        self.assertEqual(series, original)
        for invalid in (None, 0, -1, float('nan'), float('inf')):
            damaged = copy.deepcopy(series)
            damaged[next(iter(damaged))][t]['C'] = invalid
            with self.assertRaises(ValueError):
                pilot.features(damaged, t)

    def test_future_endpoint_and_no_mutation(self):
        series, _, schedule = synthetic()
        t = 180
        original = copy.deepcopy(series)
        rank = pilot.v7.rank_groups
        first = pilot.predict(series, schedule, t)
        prefix = pilot.predict({c: bars[:t+1] for c, bars in series.items()}, schedule, t)
        self.assertEqual(first, prefix)
        for bars in series.values():
            for i in range(t+1, len(bars)):
                bars[i]['O'] = 999*(i+1)
                bars[i]['C'] = 1/(i+1)
        self.assertEqual(first, pilot.predict(series, schedule, t))
        self.assertIs(rank, pilot.v7.rank_groups)
        self.assertEqual(original, synthetic()[0])
        with pilot.p30.fixed_rank_cardinality():
            baseline = pilot.v7.predict(original, schedule, t)
        for c in original:
            for m in ('global', 'ticker_shrunk'):
                self.assertEqual(first['predictions'][c][m], baseline['predictions'][c][m])
            for p in first['predictions'][c].values():
                self.assertEqual(pilot.checked_probability(p), p)
        untouched = copy.deepcopy(original)
        pilot.predict(original, schedule, t)
        self.assertEqual(original, untouched)

    def test_weekly_filter(self):
        _, _, schedule = synthetic()
        self.assertIsNone(pilot.predict(synthetic()[0], schedule, 160))
        cohorts = pilot.training_cohorts(schedule, 180)
        self.assertEqual(cohorts, pilot.v7.eligible_cohorts(schedule, 180))
        self.assertTrue(all(schedule[j+1][1] <= 180 for j in cohorts))
        self.assertNotIn(len(schedule)-1, pilot.training_cohorts(schedule, 10000))
        extended = [(20, 21), (55, 56)] + schedule
        self.assertTrue(all(extended[j][0] >= 60 for j in pilot.training_cohorts(extended, 180)))

    def test_class_mapping(self):
        class Fake:
            classes_ = np.array(['DOWN', 'FLAT', 'UP'])
            def predict_proba(self, x):
                return [[.2, .5, .3]]
        self.assertEqual(pilot.ordered_probabilities(Fake(), [[0]]), [(.5, .3, .2)])
        for values in ((.1, .2, .3), (float('nan'), 0, 1), (-.1, .1, 1)):
            with self.assertRaises(ValueError):
                pilot.checked_probability(values)

    def test_booster_class_order_matches_sklearn(self):
        # Independent toy fit: verify the actual installed LightGBM interface.
        x = np.arange(180, dtype=float).reshape(60, 3)
        y = np.array(['UP', 'DOWN', 'FLAT'] * 20)
        tree = pilot.LGBMClassifier(objective='multiclass', num_class=3,
            n_estimators=5, min_child_samples=2, n_jobs=1, verbosity=-1,
            random_state=314)
        tree.fit(x, y)
        query = x[[1, 17, 35]]
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter('ignore', UserWarning)
            sklearn_p = tree.predict_proba(query)
            ordered = pilot.ordered_probabilities(tree, query)
        raw = tree.booster_.predict(query)
        np.testing.assert_array_equal(raw, sklearn_p)
        self.assertEqual(set(tree.classes_), set(pilot.CLASSES))
        mapped = [tuple(row[list(tree.classes_).index(c)] for c in pilot.CLASSES)
                  for row in raw]
        self.assertEqual(mapped, ordered)

    def test_cutoff_label_access_and_train_only_scaler(self):
        series, _, schedule = synthetic()
        t = 180
        cohorts = pilot.training_cohorts(schedule, t)
        expected_x = np.asarray([pilot.features(series, schedule[j][0])[c]
                                for j in cohorts for c in series])
        real_label = pilot.v7.label
        real_fit = pilot.StandardScaler.fit
        seen, fitted = [], []
        allowed = {(schedule[j][1], schedule[j+1][1])
                   for j in pilot.v7.eligible_cohorts(schedule, t)}
        def label(bars, start, end):
            self.assertIn((start, end), allowed)
            self.assertLessEqual(end, t)
            seen.append((start, end))
            return real_label(bars, start, end)
        def fit(scaler, x, *args, **kwargs):
            np.testing.assert_array_equal(x, expected_x)
            fitted.append(len(x))
            return real_fit(scaler, x, *args, **kwargs)
        with patch.object(pilot.v7, 'label', side_effect=label), \
             patch.object(pilot.StandardScaler, 'fit', new=fit):
            packet = pilot.predict(series, schedule, t)
        self.assertTrue(seen)
        self.assertEqual(fitted, [len(cohorts)*len(series)])
        self.assertTrue(all(schedule[j][0] < t and schedule[j+1][1] <= t
                            for j in cohorts))
        self.assertNotIn(next(j for j, pair in enumerate(schedule) if pair[0] == t), cohorts)
        self.assertEqual(packet['label_max_end'], max(end for _, end in seen))

    def test_single_uncompleted_label_and_irregular_session_dates(self):
        from datetime import date, timedelta
        series, _, schedule = synthetic()
        t = 180
        before = pilot.predict(series, schedule, t)
        changed = copy.deepcopy(series)
        # The most recent cohort starts before t but ends after t: incomplete.
        j = next(j for j in range(len(schedule)-1)
                 if schedule[j][0] < t < schedule[j+1][1])
        start, end = schedule[j][1], schedule[j+1][1]
        bars = changed[next(iter(changed))]
        truth = pilot.v7.label(bars, start, end)
        bars[end]['O'] = bars[start]['O'] * (0.5 if truth == 'UP' else 2)
        self.assertNotEqual(truth, pilot.v7.label(bars, start, end))
        self.assertEqual(before, pilot.predict(changed, schedule, t))
        # Real schedule derives weekly signals from a shared irregular calendar.
        days = []
        day = date(2025, 1, 1)
        while len(days) < len(next(iter(series.values()))):
            if day.weekday() < 5 and day.day % 13 != 0:
                days.append(day.isoformat())
            day += timedelta(days=1)
        actual_schedule = pilot.v7.old.v1.schedule(days)
        for signal, start in actual_schedule:
            self.assertEqual(start, signal+1)
            self.assertNotEqual(date.fromisoformat(days[signal]).isocalendar()[:2],
                                date.fromisoformat(days[start]).isocalendar()[:2])
        for cutoff, _ in actual_schedule:
            self.assertTrue(all(actual_schedule[k+1][1] <= cutoff
                for k in pilot.training_cohorts(actual_schedule, cutoff)))

    def test_missing_class_fallback_and_labels_are_computed(self):
        series, _, schedule = synthetic()
        with patch.object(pilot.v7, 'label', return_value='UP'):
            packet = pilot.predict(series, schedule, 180)
        self.assertTrue(packet['fallback'])
        for row in packet['predictions'].values():
            self.assertEqual(row[pilot.TRAINED[0]], row['global'])
            self.assertEqual(row[pilot.TRAINED[1]], row['global'])
        self.assertFalse(pilot.predict(series, schedule, 180)['fallback'])

    def test_prediction_before_target_and_aggregate_no_io(self):
        series, sessions, schedule = synthetic()
        original = copy.deepcopy(series)
        real_predict, real_label = pilot.predict, pilot.v7.label
        state = {'predicted': False, 't': None}
        def prediction(s, sch, t):
            state.update(predicted=False, t=t)
            result = real_predict(s, sch, t)
            state['predicted'] = True
            return result
        def label(bars, start, end):
            if end > state['t']:
                self.assertTrue(state['predicted'])
            return real_label(bars, start, end)
        out = io.StringIO()
        with patch.object(pilot, 'predict', side_effect=prediction), patch.object(pilot.v7, 'label', side_effect=label), \
             patch('builtins.open', side_effect=AssertionError('IO')), \
             patch.object(socket, 'socket', side_effect=AssertionError('NETWORK')), \
             redirect_stdout(out), redirect_stderr(out):
            result = pilot.evaluate(series, sessions, schedule)
        self.assertEqual(out.getvalue(), '')
        self.assertEqual(series, original)
        encoded = json.dumps(result, allow_nan=False)
        self.assertNotIn('synthetic_', encoded)
        self.assertNotIn('predictions', encoded)
        self.assertGreater(result['evaluation']['weeks'], 0)
        self.assertEqual(result['evaluation']['rows'], result['evaluation']['weeks']*len(series))
        for m in pilot.METHODS:
            metric = result['evaluation']['metrics'][m]
            self.assertAlmostEqual(metric['weekly_mean_brier'], sum(metric['per_class_loss'].values()))
            comparison = metric['vs_ticker_shrunk']
            self.assertEqual(sum(comparison[k] for k in ('weekly_wins', 'weekly_losses', 'weekly_ties')),
                             result['evaluation']['weeks'])


class LocalIntegrationTest(unittest.TestCase):
    def test_validated_local_run_aggregate_only(self):
        out = io.StringIO()
        real_predict = pilot.predict
        signals = []
        def checked_predict(series, schedule, t):
            frozen = copy.deepcopy(series)
            packet = real_predict(series, schedule, t)
            self.assertEqual(series, frozen)
            if packet is not None:
                self.assertEqual(len(series), 28)
                self.assertEqual(pilot.CLASSES, pilot.v7.CLASSES)
                with pilot.p30.fixed_rank_cardinality():
                    baseline = pilot.v7.predict(series, schedule, t)
                self.assertEqual(baseline['metadata']['completed_weeks'],
                                 len(pilot.v7.eligible_cohorts(schedule, t)))
                self.assertLessEqual(baseline['metadata']['label_max_end'], t)
                for c in series:
                    for method in pilot.METHODS[:2]:
                        self.assertEqual(packet['predictions'][c][method],
                                         baseline['predictions'][c][method])
                signals.append(t)
            return packet
        import os
        real_open = os.open
        write_flags = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
        def readonly_open(path, flags, *args, **kwargs):
            self.assertEqual(flags & write_flags, 0)
            return real_open(path, flags, *args, **kwargs)
        active = [True]
        def audit_open(event, args):
            if active[0] and event == 'open' and args[2] & write_flags:
                raise AssertionError('FILE_WRITE')
        sys.addaudithook(audit_open)
        try:
            with self.assertRaisesRegex(AssertionError, 'FILE_WRITE'):
                sys.audit('open', '/tmp/v9-fake-write-test', None, os.O_CREAT | os.O_WRONLY)
            with patch.object(socket, 'socket', side_effect=AssertionError('NETWORK')), \
                 patch.object(os, 'open', side_effect=readonly_open), \
                 patch.object(pilot, 'predict', side_effect=checked_predict), \
                 redirect_stdout(out), redirect_stderr(out):
                result = pilot.run()
            self.assertEqual(len(set(signals)), 46)
            self.assertEqual(out.getvalue(), '')
            self.assertEqual((result['stocks'], result['excluded_missing'], result['sessions']), (28, 2, 379))
            self.assertFalse(result['training_eligible'])
            self.assertFalse(result['independent_holdout'])
            self.assertEqual((result['evaluation']['weeks'], result['evaluation']['rows']), (46, 1288))
            self.assertEqual(set(result['evaluation']['metrics']), set(pilot.METHODS))
            encoded = json.dumps(result, allow_nan=False)
            for forbidden in ('predictions', 'ticker', '2025-', '2026-'):
                if forbidden != 'ticker':
                    self.assertNotIn(forbidden, encoded)
        finally:
            active[0] = False

    def test_zz_audit_scope_closes_after_test(self):
        # Run after the protected integration in unittest's default order.
        with tempfile.TemporaryDirectory(dir='/tmp') as directory:
            path = Path(directory) / 'synthetic.bin'
            contents = b'synthetic audit scope check'
            path.write_bytes(contents)
            self.assertEqual(path.read_bytes(), contents)


if __name__ == '__main__':
    unittest.main()
