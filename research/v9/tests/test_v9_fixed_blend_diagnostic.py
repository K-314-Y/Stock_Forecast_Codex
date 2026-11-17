"""Synthetic invariants plus verified local aggregate-only integration."""
import sys
sys.dont_write_bytecode = True
import copy
import io
import json
import unittest
from contextlib import ExitStack, redirect_stdout, redirect_stderr
from unittest.mock import patch
from scripts import v9_fixed_blend_diagnostic as m
from tests.test_v9_asof_pilot30_shadow import fixture, schedule


def packet(*args):
    return dict(predictions={'SYNTH': {'global': (.3,.3,.4), 'ticker_shrunk': (.2,.3,.5),
        m.a.TRAINED[0]: (.6,.1,.3), m.a.TRAINED[1]: (.1,.8,.1)}}, training_weeks=20)


class FixedBlend(unittest.TestCase):
    def prediction(self, value=None):
        with patch.object(m.a, 'predict', return_value=packet() if value is None else value) as p:
            result = m.predict([], [], 60)
        p.assert_called_once_with([], [], 60)
        return result

    def test_exact_fixed_mixture(self):
        self.assertEqual(m.ALPHA, .2)
        row = self.prediction()['predictions']['SYNTH']
        for model, blend in m.BLENDS.items():
            self.assertEqual(row[blend], tuple(.8*q+.2*p for q,p in zip(row['ticker_shrunk'],row[model])))

    def test_order_and_simplex(self):
        self.assertEqual(m.CLASSES, ('FLAT','UP','DOWN'))
        row = self.prediction()['predictions']['SYNTH']
        for p in row.values():
            self.assertAlmostEqual(sum(p), 1)
            self.assertTrue(all(0 <= x <= 1 for x in p))
        self.assertAlmostEqual(row['blend_logistic'][0], .28)
        self.assertAlmostEqual(row['blend_logistic'][1], .26)
        self.assertAlmostEqual(row['blend_logistic'][2], .46)

    def test_original_four_unchanged(self):
        original = packet()
        row = self.prediction(original)['predictions']['SYNTH']
        for method in m.ORIGINAL:
            self.assertIs(row[method], original['predictions']['SYNTH'][method])

    def test_input_unchanged(self):
        original = packet()
        saved = copy.deepcopy(original)
        self.prediction(original)
        self.assertEqual(original, saved)

    def test_missing_baseline(self):
        original = packet()
        del original['predictions']['SYNTH']['ticker_shrunk']
        with self.assertRaises(ValueError):
            self.prediction(original)

    def test_invalid_probabilities(self):
        for bad in ((float('nan'),0,1), (float('inf'),0,0), (-.1,.5,.6), (.1,.2,.3), (.5,.5)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                m.checked(bad)

    def test_wrapper_has_no_truth_access_or_io(self):
        def deny(*args, **kwargs):
            raise AssertionError('WRAPPER_SIDE_EFFECT')
        with ExitStack() as stack:
            for name in ('builtins.open', 'io.open', 'os.open', 'socket.socket', 'socket.create_connection', 'subprocess.Popen'):
                stack.enter_context(patch(name, side_effect=deny))
            stack.enter_context(patch.object(m.a, 'observed_label', side_effect=deny))
            self.assertEqual(len(self.prediction()['predictions']['SYNTH']), 6)

    def test_real_prediction_input_unchanged(self):
        blocks = fixture()
        sched = schedule()
        saved = copy.deepcopy((blocks, sched))
        self.assertIsNotNone(m.predict(blocks, sched, 180))
        self.assertEqual((blocks, sched), saved)

    def test_no_completed_history(self):
        self.assertIsNone(m.predict(fixture(), schedule(), 100))
        with patch.object(m.a, 'predict', return_value=None) as p:
            self.assertIsNone(m.predict([], [], 0))
            p.assert_called_once()

    def test_no_future_access(self):
        blocks = fixture()
        saved = copy.deepcopy(blocks)
        class Future(dict):
            def __getitem__(self, key):
                raise AssertionError('FUTURE_READ')
        for b in blocks:
            b['rows'][181:] = [Future() for _ in b['rows'][181:]]
        self.assertIsNotNone(m.predict(blocks, schedule(), 180))
        self.assertTrue(all(b['rows'][:181] == s['rows'][:181] for b,s in zip(blocks,saved)))

    def evaluate_synthetic(self, missing=False):
        blocks = [dict(Code='SYNTH', rows=[dict(O=100.,C=100.) for _ in range(80)])]
        if missing:
            blocks[0]['rows'][71]['O'] = None
        events = []
        def pred(*args):
            events.append('forecast')
            return packet()
        original_truth = m.a.observed_label
        def label(*args):
            self.assertEqual(events.count('forecast'), 2)
            events.append('truth')
            return original_truth(*args)
        with patch.object(m.a, 'predict', side_effect=pred) as p, \
             patch.object(m.a, 'asof_universe', return_value={'SYNTH':blocks[0]['rows']}), \
             patch.object(m.a, 'observed_label', side_effect=label):
            result = m.evaluate(blocks, ['2025']*65+['2026']*15, [(60,61),(65,66),(70,71)])
        self.assertEqual(p.call_count, 2)
        self.assertEqual(events[:2], ['forecast','forecast'])
        return result

    def test_all_predictions_before_truth_same_masks(self):
        result = self.evaluate_synthetic()
        self.assertEqual(result['forecast_rows'],2)
        self.assertEqual(result['evaluation']['rows'],2)
        self.assertEqual(len(result['evaluation']['metrics']),6)
        self.assertEqual(set(result['per_year']), {'2025','2026'})
        for metric in result['evaluation']['metrics'].values():
            self.assertEqual(metric['weekly_wins']+metric['weekly_losses']+metric['weekly_ties'],2)

    def test_synthetic_brier_identity(self):
        result = self.evaluate_synthetic()
        row = self.prediction()['predictions']['SYNTH']
        q = row['ticker_shrunk']
        for model, d in result['evaluation']['diagnostics'].items():
            delta = tuple(p-qc for p,qc in zip(row[model],q))
            self.assertAlmostEqual(d['A'], sum(dc*(qc-y) for dc,qc,y in zip(delta,q,(1,0,0))))
            self.assertAlmostEqual(d['B'], sum(dc*dc for dc in delta))
            self.assertAlmostEqual(d['actual_delta'],d['theoretical_delta'])
            self.assertLess(abs(d['identity_error']),1e-12)

    def test_missing_truth_separate_coverage(self):
        result = self.evaluate_synthetic(True)
        self.assertEqual(result['forecast_rows'],2)
        self.assertEqual(result['evaluation']['rows'],1)
        self.assertEqual(result['no_truth_rows'],1)

    def test_wrong_active_mask_rejected(self):
        with patch.object(m, 'predict', return_value=self.prediction()), \
             patch.object(m.a,'asof_universe',return_value={}):
            with self.assertRaisesRegex(ValueError,'COMMON_MASK'):
                m.evaluate([], ['2025']*80, [(60,61),(65,66)])

    def test_local_integration_no_writes_or_network(self):
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            ctx = m.a.p30.context()
            extra, _ = m.a.p30.load_saved(ctx)
            blocks = ctx['old']+extra
            m.a.p30.validate_blocks(blocks,ctx['identity']['codes'],ctx['calendar'])
            sched = m.a.v7.old.v1.schedule(ctx['calendar'])
            def deny(*args,**kwargs):
                raise AssertionError('EVALUATION_IO_FORBIDDEN')
            with ExitStack() as stack:
                for name in ('builtins.open','io.open','os.open','socket.socket','socket.create_connection','subprocess.Popen','os.system'):
                    stack.enter_context(patch(name,side_effect=deny))
                result = m.evaluate(blocks,ctx['calendar'],sched)
        self.assertEqual(result['forecast_weeks'],46)
        self.assertEqual(result['forecast_rows'],1318)
        self.assertEqual(result['evaluation']['rows'],1318)
        self.assertEqual(result['no_truth_rows'],0)
        self.assertEqual(result['active_stock_week_counts'],{29:30,28:16})
        self.assertEqual(result['same_asof_model_subgroups']['common']['rows'],1288)
        self.assertEqual(result['same_asof_model_subgroups']['additional']['rows'],30)
        self.assertEqual(set(result['per_year']),{'2025','2026'})
        self.assertEqual(sum(v['rows'] for v in result['per_year'].values()),1318)
        encoded = json.dumps(result,allow_nan=False)
        self.assertTrue(all(str(b['Code']) not in encoded for b in blocks))
        self.assertNotIn('predictions',encoded)
        for d in result['evaluation']['diagnostics'].values():
            self.assertLess(abs(d['identity_error']),1e-12)
        print(encoded)


if __name__ == '__main__':
    unittest.main()
