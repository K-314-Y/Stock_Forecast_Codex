"""Independent tests using generated fixtures exclusively; no production imports."""
from dataclasses import replace
from datetime import date
import importlib.util
from pathlib import Path
import sys
import unittest

# Restore the global import table so similarly named modules cannot collide.
def load_isolated():
    directory = Path(__file__).resolve().parent
    names = ('synthetic_fixtures', 'v3_isolated_pipeline')
    old = {name: sys.modules.get(name) for name in names}
    try:
        loaded = []
        for name, filename in zip(names, ('synthetic_fixtures.py', 'pipeline_v3.py')):
            spec = importlib.util.spec_from_file_location(name, directory / filename)
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            spec.loader.exec_module(module)
            loaded.append(module)
        return loaded
    finally:
        for name, module in old.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module


f, p = load_isolated()


class ProvisionalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bars = f.make_bars()
        cls.rows = p.build_rows(cls.bars)
        cls.train, cls.validation = p.split_rows(cls.rows)

    def row(self):
        return self.validation[0]

    def test_normal_success_and_locked_status(self):
        result = p.run()
        self.assertEqual(result['authorization'], 'TRAIN_NOT_AUTHORIZED')
        self.assertEqual(result['status'], 'PROVISIONAL_SYNTHETIC_ONLY')
        for key in ('rights_verified', 'pit_verified', 'forward_eligible',
                    'real_model_qualified', 'real_trading', 'holdout_read'):
            self.assertIs(result[key], False)
        self.assertEqual(len(result['metrics']), 3)

    def test_deterministic_fixture_and_cases(self):
        self.assertEqual(self.bars, f.make_bars())
        self.assertEqual(len({b.symbol for b in self.bars}), 10)
        self.assertTrue(any(b.high == b.low for b in self.bars))
        self.assertTrue(any(b.volume == 0 for b in self.bars))
        self.assertTrue(any(b.close > 1500 for b in self.bars))

    def test_calendar_explicitly_fictional(self):
        days = f.synthetic_weekdays()
        self.assertIn(date(2025, 1, 1), days)
        self.assertTrue(all(d.weekday() < 5 for d in days))
        self.assertEqual((days[0], days[-1]), (date(2024, 8, 1), date(2026, 3, 31)))

    def test_features_unchanged_by_future_prices(self):
        cutoff = date(2025, 11, 4)
        changed = [replace(b, open=b.open * 2, high=b.high * 2,
                           low=b.low * 2, close=b.close * 2)
                   if b.session > cutoff else b for b in self.bars]
        original = {(r.symbol, r.asof): r.features for r in self.rows if r.asof <= cutoff}
        altered = {(r.symbol, r.asof): r.features for r in p.build_rows(changed) if r.asof <= cutoff}
        self.assertEqual(original, altered)

    def test_current_open_not_a_feature(self):
        day = self.row().asof
        changed = [replace(b, open=b.low) if b.session == day else b for b in self.bars]
        self.assertEqual([r.features for r in self.rows],
                         [r.features for r in p.build_rows(changed)])

    def test_labels_are_separate(self):
        r = self.row()
        self.assertAlmostEqual(r.r_cc, r.next_bar.close / r.previous_close - 1)
        self.assertAlmostEqual(r.r_oc, r.next_bar.close / r.next_bar.open - 1)
        self.assertNotEqual(r.r_cc, r.r_oc)

    def test_candidate_does_not_read_future_labels_or_prices(self):
        daily = [r for r in self.validation if r.asof == p.VAL_START]
        score = lambda x: -x[0]
        selected = p.select_candidate(daily, 150000, score)
        altered = [replace(r, r_cc=999, r_oc=-999,
                           next_bar=replace(r.next_bar, open=999999)) for r in daily]
        self.assertEqual(selected.symbol, p.select_candidate(altered, 150000, score).symbol)

    def test_validation_changes_cannot_change_fit(self):
        model = p.fit_ridge(self.train)
        altered = [replace(r, features=(999., 999., 999.), r_cc=999)
                   if r.asof >= p.VAL_START else r for r in self.rows]
        train, _ = p.split_rows(altered)
        self.assertEqual(model, p.fit_ridge(train))

    def test_scaler_train_only_and_fixed_alpha(self):
        model = p.fit_ridge(self.train)
        self.assertEqual(p.RIDGE_ALPHA, 10.0)
        for j in range(3):
            self.assertAlmostEqual(model.means[j], sum(r.features[j] for r in self.train) / len(self.train))
        with self.assertRaises(ValueError):
            p.fit_ridge(self.train + self.validation[:1])

    def test_ridge_degenerate_features_stable(self):
        rows = [replace(r, features=(1., 1., 1.)) for r in self.train[:10]]
        model = p.fit_ridge(rows)
        self.assertEqual(model.coefficients, (0., 0., 0.))
        self.assertAlmostEqual(model.predict((1., 1., 1.)), model.intercept)

    def test_ridge_rejects_forged_training_chronology_and_nonfinite_features(self):
        row = self.train[0]
        for changed in (
            replace(row, next_bar=replace(row.next_bar, session=row.asof)),
            replace(row, label_day=row.asof),
            replace(row, features=(float('nan'), 0., 0.)),
            replace(row, features=(1., 1.)),
            replace(row, r_cc=float('inf')),
        ):
            with self.subTest(row=changed), self.assertRaises(ValueError):
                p.fit_ridge([changed])

    def test_eod_drawdown_is_computed_from_daily_cash_path(self):
        dates = sorted({r.asof for r in self.validation})[:2]
        initial = p.INITIAL_CASH
        examples = []
        for day, closing in zip(dates, (480., 540.)):
            row = next(r for r in self.validation if r.asof == day)
            b = replace(row.next_bar, open=500., close=closing,
                        high=550., low=470., volume=5000)
            examples.append(replace(row, previous_close=500., next_bar=b))
        first_cash, _, _ = p.execute(examples[0], initial)
        second_cash, _, _ = p.execute(examples[1], first_cash)
        self.assertLess(first_cash, initial)
        self.assertGreater(second_cash, first_cash)
        result = p.evaluate(examples, lambda x: 1.)
        self.assertEqual(result['trades'], 2)
        self.assertAlmostEqual(result['ending_cash'], second_cash)
        self.assertAlmostEqual(result['max_eod_drawdown_jpy'], initial - first_cash)
        self.assertAlmostEqual(result['max_eod_drawdown_pct'],
                               (initial - first_cash) / initial)

    def test_ridge_normal_equations(self):
        model = p.fit_ridge(self.train)
        for j, weight in enumerate(model.coefficients):
            gradient = sum((model.predict(r.features) - r.r_cc) *
                           (r.features[j] - model.means[j]) / model.scales[j]
                           for r in self.train) + p.RIDGE_ALPHA * weight
            self.assertAlmostEqual(gradient, 0, places=9)

    def test_cash_and_single_lot_costs(self):
        r = self.row()
        b = replace(r.next_bar, open=500., close=510., high=520., low=490., volume=200)
        cash, status, profit = p.execute(replace(r, next_bar=b), 150000.)
        expected = (510 - 1) * 100 * .999 - (500 + 1) * 100 * 1.001
        self.assertEqual(status, 'FILLED')
        self.assertAlmostEqual(profit, expected)
        self.assertAlmostEqual(cash, 150000 + expected)
        for metrics in p.run()['metrics'].values():
            self.assertGreaterEqual(metrics['ending_cash_after_tax'], 0)
            self.assertEqual(metrics['trades'] + metrics['no_trade'], metrics['sessions'])

    def test_gap_funding_rejection(self):
        r = replace(self.row(), previous_close=500.)
        self.assertIsNotNone(p.select_candidate([r], 150000, lambda x: 1))
        r = replace(r, next_bar=replace(r.next_bar, open=1800., high=1900.))
        self.assertEqual(p.execute(r, 150000), (150000, 'NO_FILL_FUNDING', 0.))

    def test_fee_and_tick_can_exhaust_funding(self):
        r = self.row()
        r = replace(r, next_bar=replace(r.next_bar, open=1499., high=1600.))
        self.assertEqual(p.execute(r, 150000)[1], 'NO_FILL_FUNDING')

    def test_safety_margin_previous_close(self):
        r = replace(self.row(), previous_close=1500.)
        self.assertIsNone(p.select_candidate([r], 150000, lambda x: 999))
        self.assertIsNotNone(p.select_candidate([replace(r, previous_close=1000.)], 105000, lambda x: 1))

    def test_single_price_rejection(self):
        r = self.row()
        b = replace(r.next_bar, open=500., high=500., low=500., close=500.)
        self.assertEqual(p.execute(replace(r, next_bar=b), 150000)[1], 'NO_FILL_SINGLE_PRICE')

    def test_low_volume_cannot_fill_both_sides(self):
        r = self.row()
        for volume in (1, 99, 100, 199):
            altered = replace(r, next_bar=replace(r.next_bar, volume=volume))
            self.assertEqual(p.execute(altered, 150000.)[1],
                             'NO_FILL_INSUFFICIENT_DAILY_VOLUME')
        altered = replace(r, next_bar=replace(r.next_bar, volume=200))
        self.assertNotEqual(p.execute(altered, 150000.)[1],
                            'NO_FILL_INSUFFICIENT_DAILY_VOLUME')

    def test_forged_label_bar_date_rejected(self):
        row = self.row()
        with self.assertRaises(ValueError):
            p.evaluate([replace(row, label_day=row.asof)], lambda x: 0.)
        forged_bar = replace(row.next_bar, session=row.asof)
        with self.assertRaises(ValueError):
            p.evaluate([replace(row, next_bar=forged_bar)], lambda x: 0.)

    def test_zero_volume_rejection(self):
        r = self.row()
        self.assertEqual(p.execute(replace(r, next_bar=replace(r.next_bar, volume=0)), 150000)[1],
                         'NO_FILL_ZERO_VOLUME')

    def test_holdout_even_one_session_rejected(self):
        b = replace(self.bars[-1], session=date(2026, 4, 1))
        with self.assertRaisesRegex(ValueError, 'Holdout'):
            p.run(self.bars + [b])

    def test_no_file_or_network_reader(self):
        # The run path gets all raw input from this in-memory fixture function.
        original = p.make_bars
        calls = []
        def fixture():
            calls.append(True)
            return self.bars
        p.make_bars = fixture
        try:
            self.assertFalse(p.run()['holdout_read'])
            self.assertEqual(calls, [True])
        finally:
            p.make_bars = original
        import ast
        tree = ast.parse((Path(__file__).parent / 'pipeline_v3.py').read_text())
        allowed = {'dataclasses', 'datetime', 'json', 'math', 'synthetic_fixtures'}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                self.assertTrue(all(n.name in allowed for n in node.names))
            if isinstance(node, ast.ImportFrom):
                self.assertIn(node.module, allowed)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                self.assertNotIn(node.func.id, {'open', 'exec', 'eval', '__import__'})

    def test_unexpected_flags_rejected(self):
        for key in ('rights_verified', 'pit_verified', 'forward_eligible'):
            for value in (True, 1, None, 'false'):
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    p.build_rows(self.bars, **{key: value})
        with self.assertRaises(ValueError):
            p.run(authorization='TRAIN_AUTHORIZED')

    def test_split_boundaries(self):
        self.assertEqual(min(r.asof for r in self.train), p.TRAIN_START)
        self.assertEqual(max(r.asof for r in self.train), p.TRAIN_END)
        self.assertEqual(max(r.label_day for r in self.train), date(2025, 10, 31))
        self.assertEqual(min(r.asof for r in self.validation), p.VAL_START)
        self.assertEqual(max(r.asof for r in self.validation), p.VAL_END)
        self.assertEqual(max(r.label_day for r in self.validation), date(2026, 3, 31))
        self.assertTrue(all(r.label_day > r.asof for r in self.rows))

    def test_burnin(self):
        self.assertEqual(min(r.asof for r in self.rows), p.SESSIONS[60])
        with self.assertRaises(ValueError):
            p.features_at(self.bars[:60])

    def test_invalid_raw_input(self):
        b = self.bars[0]
        invalid = [replace(b, open=float('nan')), replace(b, close=-1),
                   replace(b, high=1), replace(b, volume=-1), replace(b, volume=True),
                   replace(b, symbol='7203'), replace(b, source='REAL'),
                   replace(b, session=date(2024, 8, 3))]
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ValueError):
                p.build_rows([value])
        with self.assertRaises(ValueError):
            p.build_rows([])
        with self.assertRaises(ValueError):
            p.build_rows([{}])

    def test_duplicate_missing_unsorted_rejected(self):
        for bars in (self.bars + self.bars[:1], list(reversed(self.bars)), self.bars[1:]):
            with self.assertRaises(ValueError):
                p.build_rows(bars)

    def test_training_detailed_evaluation_rejected(self):
        with self.assertRaises(ValueError):
            p.evaluate(self.train, lambda x: 0.)

    def test_future_teacher_changes_only_error_metrics(self):
        score = lambda x: -x[0]
        before = p.evaluate(self.validation, score)
        changed = [replace(r, r_cc=100., r_oc=-100.) for r in self.validation]
        after = p.evaluate(changed, score)
        self.assertNotEqual(before.pop('mse_cc'), after.pop('mse_cc'))
        self.assertNotEqual(before.pop('mse_oc'), after.pop('mse_oc'))
        self.assertEqual(before, after)

    def test_losing_streak_across_no_trade(self):
        examples = []
        for i, day in enumerate(sorted({r.asof for r in self.validation})[:4]):
            r = next(r for r in self.validation if r.asof == day)
            b = replace(r.next_bar, open=500., close=490. if i < 3 else 520.,
                        high=530., low=480., volume=0 if i == 1 else 200)
            examples.append(replace(r, previous_close=500., next_bar=b))
        result = p.evaluate(examples, lambda x: 0.)
        self.assertEqual(result['max_losing_streak'], 2)
        self.assertEqual(result['no_trade'], 1)
        self.assertEqual(result['trades'], 3)

    def test_no_trade_and_tax(self):
        rows = [replace(r, previous_close=2000.) for r in self.validation]
        result = p.evaluate(rows, lambda x: 0.)
        self.assertEqual(result['trades'], 0)
        self.assertEqual(result['ending_cash'], 150000.)
        self.assertEqual(result['estimated_tax'], 0.)
        r = self.row()
        b = replace(r.next_bar, open=500., close=600., high=610., low=490., volume=100)
        result = p.evaluate([replace(r, previous_close=500., next_bar=b)], lambda x: 0.)
        self.assertAlmostEqual(result['estimated_tax'], result['profit_before_tax'] * .20315)


if __name__ == '__main__':
    unittest.main()
