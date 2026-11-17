"""Synthetic boundary tests and one private aggregate-only integration test."""
import sys
sys.dont_write_bytecode = True
import copy
import io
import json
import unittest
from contextlib import redirect_stdout, redirect_stderr
from unittest.mock import patch
import numpy as np
from scripts import v9_asof_pilot30_shadow as m


def fixture(n=12, length=230):
    return [dict(Code=f'SYNTH_{j}', rows=[dict(O=100.0*(1+.0001*j*i),
        C=100.0*(1+.0002*j*i)) for i in range(length)]) for j in range(n)]


def schedule():
    return [(i, i+1) for i in range(60, 221, 5)]


def uniform_packet(blocks, sched, t):
    return dict(predictions={c: {name: (1/3,)*3 for name in m.METHODS}
        for c in m.asof_universe(blocks, t)}, fallback=True,
        training_weeks=20, label_max_end=t)


class Boundaries(unittest.TestCase):
    def test_future_invariance(self):
        blocks = fixture()
        before = set(m.asof_universe(blocks, 80))
        blocks[0]['rows'][81]['O'] = None
        blocks[1]['rows'][90]['C'] = None
        self.assertTrue(before == set(m.asof_universe(blocks, 80)))

    def test_predictions_never_access_future_rows(self):
        blocks = fixture()
        class FutureRow(dict):
            def __getitem__(self, key):
                raise AssertionError('FUTURE_ROW_READ')
        for block in blocks:
            for i in range(181, len(block['rows'])):
                block['rows'][i] = FutureRow()
        self.assertIsNotNone(m.predict(blocks, schedule(), 180))

    def test_missing_at_or_before_signal(self):
        blocks = fixture()
        blocks[0]['rows'][80]['O'] = None
        blocks[1]['rows'][20]['C'] = float('nan')
        blocks[2]['rows'][19]['C'] = None
        self.assertEqual(len(m.asof_universe(blocks, 80)), 10)
        self.assertFalse(m.asof_universe(blocks, 59))

    def test_cutoff(self):
        blocks = fixture()
        with patch.object(m, 'observed_label', wraps=m.observed_label) as label:
            train = m.training_data(blocks, schedule(), 100)
        self.assertTrue(train['label_max_end'] <= 100)
        self.assertTrue(all(call.args[2] <= 100 for call in label.call_args_list))

    def test_unique_weeks_and_partial_labels(self):
        blocks = fixture()
        train = m.training_data(blocks, schedule(), 100)
        self.assertEqual(train['training_weeks'], 7)
        self.assertEqual(len(train['y']), 7*12)
        self.assertIsNone(m.predict(blocks, schedule(), 100))
        blocks[0]['rows'][66]['O'] = None
        partial = m.training_data(blocks, schedule(), 100)
        self.assertEqual(partial['training_weeks'], 7)
        self.assertLess(len(partial['y']), len(train['y']))

    def test_class_order_and_fallback(self):
        class Model:
            classes_ = np.array(['DOWN', 'FLAT', 'UP'])
            def predict_proba(self, x):
                return [[.2, .3, .5] for _ in x]
        model = Model()
        self.assertEqual(m.ordered_probabilities(model, [[0]], (1/3,)*3), [(.3, .5, .2)])
        model.classes_ = ['FLAT']
        self.assertEqual(m.ordered_probabilities(model, [[0]], (.2, .3, .5)), [(.2, .3, .5)])

    def test_no_mutation(self):
        blocks = fixture()
        original = copy.deepcopy(blocks)
        m.predict(blocks, schedule(), 180)
        self.assertTrue(blocks == original)

    def test_historical_membership(self):
        blocks = fixture()
        blocks[0]['rows'][100]['O'] = None
        self.assertEqual(len(m.asof_universe(blocks, 170)), 12)
        self.assertEqual(len(m.asof_universe(blocks, 100)), 11)
        seen = []
        original = m.old_ml.features
        def capture(series, t):
            seen.append((t, len(series)))
            return original(series, t)
        with patch.object(m.old_ml, 'features', side_effect=capture):
            m.training_data(blocks, schedule(), 180)
        self.assertIn((100, 11), seen)
        self.assertIn((170, 12), seen)

    def test_same_pairs_coverage_truth_after_predictions_and_cold_start(self):
        blocks = fixture()
        blocks[0]['rows'][225]['O'] = None
        events = []
        original = m.observed_label
        def pred(*args):
            events.append('predicted')
            return uniform_packet(*args)
        def truth(*args):
            self.assertTrue(bool(events))
            events.append('truth')
            return original(*args)
        with patch.object(m, 'predict', side_effect=pred), patch.object(m, 'observed_label', side_effect=truth):
            result = m.evaluate(blocks, ['SYNTH_YEAR']*230, [(180,181),(185,186)])
        self.assertEqual(result['forecast_rows'], 12)
        self.assertEqual(result['evaluation']['rows'], 12)
        self.assertEqual(result['same_asof_model_subgroups']['legacy_common']['rows'], 11)
        self.assertEqual(result['same_asof_model_subgroups']['additional']['rows'], 1)
        for metric in result['evaluation']['metrics'].values():
            self.assertEqual(metric['vs_ticker_shrunk']['weekly_ties'], 1)
        train = m.training_data(blocks, schedule(), 180)
        train['ticker_counts'].clear()
        with patch.object(m, 'training_data', return_value=train):
            packet = m.predict(blocks, schedule(), 180)
        self.assertTrue(all(p['global'] == p['ticker_shrunk'] for p in packet['predictions'].values()))

    def test_missing_truth_keeps_forecast(self):
        blocks = fixture()
        blocks[0]['rows'][186]['O'] = None
        with patch.object(m, 'predict', side_effect=uniform_packet):
            result = m.evaluate(blocks, ['SYNTH_YEAR']*230, [(180,181),(185,186)])
        self.assertEqual(result['forecast_rows'], 12)
        self.assertEqual(result['evaluation']['rows'], 11)
        self.assertEqual(result['no_truth_rows'], 1)

    def test_local_integration_aggregate_only_no_evaluation_io(self):
        # Load/validate privately before installing the strict evaluation IO guard.
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            ctx = m.p30.context()
            extra, _ = m.p30.load_saved(ctx)
            blocks = ctx['old'] + extra
            m.p30.validate_blocks(blocks, ctx['identity']['codes'], ctx['calendar'])
            sched = m.v7.old.v1.schedule(ctx['calendar'])
            def deny(*args, **kwargs):
                raise AssertionError('EVALUATION_IO_FORBIDDEN')
            with patch('builtins.open', side_effect=deny), patch('io.open', side_effect=deny), \
                 patch('os.open', side_effect=deny), patch('socket.socket', side_effect=deny), \
                 patch('socket.create_connection', side_effect=deny), \
                 patch('subprocess.Popen', side_effect=deny), patch('os.system', side_effect=deny):
                result = m.evaluate(blocks, ctx['calendar'], sched)
        self.assertEqual(result['evaluation']['weeks'], 46)
        self.assertEqual(result['forecast_rows'], 1318)
        self.assertEqual(result['evaluation']['rows'], 1318)
        self.assertEqual(result['no_truth_rows'], 0)
        self.assertEqual(result['active_stock_week_counts'], {29:30, 28:16})
        self.assertEqual(result['same_asof_model_subgroups']['legacy_common']['rows'], 1288)
        self.assertEqual(result['same_asof_model_subgroups']['additional']['rows'], 30)
        self.assertTrue(result['training_week_range'][0] >= 20)
        encoded = json.dumps(result, allow_nan=False)
        self.assertTrue(all(str(b['Code']) not in encoded for b in blocks))
        self.assertNotIn('predictions', encoded)
        # Print only aggregated metrics; never private inputs or per-pair outputs.
        print(json.dumps(dict(aggregate_brier={name: metrics['brier']
            for name, metrics in result['evaluation']['metrics'].items()},
            subgroups={g: {name: metric['brier'] for name, metric in value['metrics'].items()}
                for g, value in result['same_asof_model_subgroups'].items()},
            per_year={y: {name: metric['brier'] for name, metric in value['metrics'].items()}
                for y, value in result['per_year'].items()},
            training_week_range=result['training_week_range']), allow_nan=False))


if __name__ == '__main__':
    unittest.main()
