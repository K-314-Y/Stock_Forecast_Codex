import copy
import sys
from dataclasses import replace
from decimal import Decimal
from unittest.mock import patch

from research.small_mvp.core import (Config, baseline_model, develop, evaluate_holdout,
                                    feature_table, fit_ridge, fold_sessions, forward_record,
                                    predict, simulate, training_examples, verify_freeze)
from research.small_mvp.data import ContractError
from .helpers import GeneratedCase


class ModelTests(GeneratedCase):
    def test_target_dates_define_chronological_folds_without_boundary_label_leak(self):
        data = self.dataset()
        folds = fold_sessions(data, self.config)
        self.assertEqual(folds["train"][0], data.sessions[70])
        self.assertEqual(folds["train"][-1], self.config.train_end)
        self.assertEqual(folds["validation"][0], data.sessions[130])
        self.assertEqual(folds["holdout"][0], data.sessions[170])
        table = feature_table(data, folds["train"])
        xs, ys, keys = training_examples(data, folds["train"], table)
        self.assertTrue(all(k[0] <= self.config.train_end for k in keys))
        first_target, ticker = keys[0]
        bar = data.bars[(first_target, ticker)]
        self.assertAlmostEqual(ys[0], float(bar.close / bar.open - 1))
        self.assertEqual(xs[0], data.features(data.sessions[69], ticker)[0])

    def test_holdout_changes_cannot_change_training_selection_or_freeze(self):
        data = self.dataset()
        freeze, development = develop(data, self.config, "test-code")
        changed = self.dataset()
        for key, bar in list(changed.bars.items()):
            if bar.session > self.config.validation_end:
                changed.bars[key] = replace(bar, close=Decimal("9999"), high=Decimal("99999"))
        other_freeze, other_development = develop(changed, self.config, "test-code")
        self.assertEqual(freeze, other_freeze)
        self.assertEqual(development, other_development)

    def test_scaler_and_ridge_fit_use_train_only(self):
        data = self.dataset()
        targets = fold_sessions(data, self.config)["train"]
        xs, ys, _ = training_examples(data, targets, feature_table(data, targets))
        model = fit_ridge(xs, ys, self.config.ridge_alpha)
        if model is None:
            self.skipTest("numpy unavailable; pure Python fallback is tested separately")
        self.assertEqual(model["kind"], "ridge")
        for column, mean in enumerate(model["mean"]):
            self.assertAlmostEqual(mean, sum(x[column] for x in xs) / len(xs))
        altered = self.dataset()
        for key, bar in list(altered.bars.items()):
            if bar.session > self.config.train_end:
                altered.bars[key] = replace(bar, close=Decimal("99999"))
        other_x, other_y, _ = training_examples(altered, targets, feature_table(altered, targets))
        self.assertEqual(fit_ridge(other_x, other_y, self.config.ridge_alpha), model)

    def test_fixed_baseline_is_transparent(self):
        self.assertAlmostEqual(predict(baseline_model(), (0.02, 0, 0, 1, 1)), -0.002)

    def test_numpy_unavailable_runs_pure_python_baseline(self):
        with patch.dict(sys.modules, {"numpy": None}):
            freeze, _ = develop(self.dataset(), self.config, "test-code")
        self.assertEqual(freeze["model"]["kind"], "fixed_reversal")
        self.assertEqual(freeze["ridge_status"], "NUMPY_UNAVAILABLE_FIXED_BASELINE_ONLY")

    def test_invalid_split_sizes_and_model_parameters_rejected(self):
        data = self.dataset()
        for changes in ({"train_end": data.sessions[88]}, {"validation_end": data.sessions[138]},
                        {"validation_end": data.sessions[-5]}, {"lot_size": 1},
                        {"initial_cash_jpy": 999999}, {"warmup_sessions": 60},
                        {"signal_threshold": float("nan")}, {"ridge_alpha": 0},
                        {"fee_per_side": "NaN"}, {"fee_per_side": "-1"},
                        {"lot_size": 100.0}, {"fee_per_side": 0}, {"signal_threshold": True}):
            with self.subTest(changes=changes), self.assertRaises(ContractError):
                replace(self.config, **changes).validate(data)

    def test_frozen_model_not_retrained_during_holdout_or_forward(self):
        data = self.dataset()
        freeze, development = develop(data, self.config, "test-code")
        original = copy.deepcopy(freeze)
        with patch("research.small_mvp.core.fit_ridge", side_effect=AssertionError("fit called after freeze")):
            report = evaluate_holdout(data, freeze, development)
            record = forward_record(data, freeze, data.sessions[169], data.sessions[170], "test-code")
        self.assertEqual(freeze, original)
        self.assertFalse(report["diagnostic_only_close_to_close"]["used_for_trade_pnl_or_model_selection"])
        self.assertFalse(record["forward_eligible"])

    def test_frozen_integrity_implementation_and_changed_development_rejected(self):
        data = self.dataset()
        freeze, _ = develop(data, self.config, "test-code")
        tampered = {**freeze, "abstain_all": not freeze["abstain_all"]}
        with self.assertRaises(ContractError):
            verify_freeze(tampered, data, "test-code")
        with self.assertRaises(ContractError):
            verify_freeze(freeze, data, "different-code")
        key = data.sessions[90], data.universe[0]
        data.bars[key] = replace(data.bars[key], volume=Decimal(1))
        with self.assertRaises(ContractError):
            verify_freeze(freeze, data, "test-code")

    def test_forward_does_not_consume_target_or_later_bars(self):
        data = self.dataset()
        freeze, _ = develop(data, self.config, "test-code")
        as_of, target = data.sessions[169:171]
        expected = forward_record(data, freeze, as_of, target, "test-code")
        data.bars = {key: bar for key, bar in data.bars.items() if bar.session <= as_of}
        actual = forward_record(data, freeze, as_of, target, "test-code")
        self.assertEqual(actual, expected)
        self.assertEqual(actual["available_at"], None)
        self.assertEqual(actual["mode"], "OFFLINE_REPLAY_ONLY")

    def test_forward_requires_next_declared_session_and_freeze_timing(self):
        data = self.dataset()
        freeze, _ = develop(data, self.config, "test-code")
        for as_of, target in ((data.sessions[168], data.sessions[169]),
                              (data.sessions[169], data.sessions[171]),
                              (data.sessions[170], data.sessions[169])):
            with self.subTest(dates=(as_of, target)), self.assertRaises(ContractError):
                forward_record(data, freeze, as_of, target, "test-code")

    def test_no_trade_policy_selected_on_validation_only(self):
        config = replace(self.config, signal_threshold=1000)
        freeze, development = develop(self.dataset(), config, "test-code")
        self.assertTrue(freeze["abstain_all"])
        self.assertEqual(freeze["model"]["kind"], "fixed_reversal")  # stable zero-profit tie
        report = evaluate_holdout(self.dataset(), freeze, development)
        self.assertEqual(report["holdout"]["conservative"]["trade_count"], 0)

    def test_validation_without_usable_features_cannot_freeze(self):
        data = self.dataset()
        for key, bar in list(data.bars.items()):
            if bar.session == self.config.train_end:
                data.bars[key] = replace(bar, close=None)
        with self.assertRaisesRegex(ContractError, "validation sessions"):
            develop(data, self.config, "test-code")

    def test_missing_holdout_outcomes_are_reported_in_coverage(self):
        data = self.dataset()
        freeze, development = develop(data, self.config, "test-code")
        data.bars = {key: bar for key, bar in data.bars.items() if bar.session <= self.config.validation_end}
        report = evaluate_holdout(data, freeze, development)
        self.assertEqual(report["holdout_raw_coverage"]["observed_rows"], 0)
        self.assertEqual(report["holdout_raw_coverage"]["expected_rows"], 500)
        self.assertEqual(report["evaluation_status"], "INCOMPLETE_INPUT_OR_OUTCOME")
        self.assertFalse(report["holdout_raw_coverage"]["complete_ohlcv_tick_coverage"])


class ExecutionTests(GeneratedCase):
    def setup_execution(self, count=1):
        data = self.dataset()
        targets = data.sessions[175:175 + count]
        table = {}
        for target in targets:
            table[target] = {}
            for j, ticker in enumerate(data.universe):
                key = target, ticker
                data.bars[key] = replace(data.bars[key], open=Decimal(1000), close=Decimal(1010),
                                         high=Decimal(1020), low=Decimal(990), tick=Decimal(1),
                                         factor=Decimal(1), split_status="NONE")
                table[target][ticker] = ((-0.10 + j * 0.001, 0, 0, 1, 1), "OK")
        return data, targets, table

    def simulate(self, data, targets, table, **kwargs):
        return simulate(data, self.config, targets, table, baseline_model(), conservative=True, **kwargs)

    def test_exact_raw_fill_one_lot_and_two_tick_cost_tax_sensitivity(self):
        data, targets, table = self.setup_execution()
        conservative = self.simulate(data, targets, table)
        optimistic = simulate(data, self.config, targets, table, baseline_model(), conservative=False)
        self.assertEqual(optimistic["net_profit_before_tax_jpy"], 1000)
        self.assertEqual(conservative["net_profit_before_tax_jpy"], 800)
        self.assertEqual(conservative["net_profit_after_tax_jpy"], 637.48)
        self.assertEqual(conservative["simplistic_period_tax_jpy"], 162.52)
        self.assertEqual(conservative["days"][0]["shares"], 100)
        self.assertEqual(conservative["days"][0]["buy_price"], "1001")

    def test_most_positive_signal_among_affordable_only_and_cash_boundary(self):
        data, targets, table = self.setup_execution()
        first, second = data.universe[:2]
        key = targets[0], first
        data.bars[key] = replace(data.bars[key], open=Decimal(1500), high=Decimal(1600))
        conservative = self.simulate(data, targets, table)
        optimistic = simulate(data, self.config, targets, table, baseline_model(), conservative=False)
        self.assertEqual(conservative["days"][0]["ticker"], second)
        self.assertEqual(optimistic["days"][0]["ticker"], first)
        self.assertEqual(conservative["days"][0]["entry_rejections"][0]["reason"], "UNAFFORDABLE_100_SHARES")

    def test_fees_included_in_cash_and_pnl(self):
        data, targets, table = self.setup_execution()
        config = replace(self.config, fee_per_side="10")
        result = simulate(data, config, targets, table, baseline_model(), conservative=True)
        self.assertEqual(result["net_profit_before_tax_jpy"], 780)
        self.assertEqual(result["days"][0]["fees_jpy"], 20)

    def test_unaffordable_all_abstains(self):
        data, targets, table = self.setup_execution()
        for ticker in data.universe:
            key = targets[0], ticker
            data.bars[key] = replace(data.bars[key], open=Decimal(2000), high=Decimal(2100))
        result = self.simulate(data, targets, table)
        self.assertEqual(result["trade_count"], 0)
        self.assertEqual(result["net_profit_after_tax_jpy"], 0)

    def test_missing_open_skips_to_next_affordable_ticker(self):
        data, targets, table = self.setup_execution()
        key = targets[0], data.universe[0]
        data.bars[key] = replace(data.bars[key], open=None)
        result = self.simulate(data, targets, table)
        self.assertEqual(result["days"][0]["ticker"], data.universe[1])

    def test_outcome_cannot_select_runner_up_or_fabricate_cash(self):
        data, targets, table = self.setup_execution(count=3)
        key = targets[0], data.universe[0]
        data.bars[key] = replace(data.bars[key], close=None)
        result = self.simulate(data, targets, table)
        self.assertFalse(result["complete"])
        self.assertEqual(result["days"][0]["ticker"], data.universe[0])
        self.assertEqual(result["days"][0]["status"], "UNRESOLVED_OUTCOME")
        self.assertEqual(result["processed_sessions"], 1)
        self.assertIsNone(result["ending_cash_before_tax_jpy"])
        self.assertIsNone(result["net_profit_after_tax_jpy"])

    def test_next_close_changes_pnl_but_cannot_change_ticker_selection(self):
        data, targets, table = self.setup_execution()
        expected = self.simulate(data, targets, table)["days"][0]["ticker"]
        key = targets[0], expected
        data.bars[key] = replace(data.bars[key], close=Decimal(990))
        result = self.simulate(data, targets, table)
        self.assertEqual(result["days"][0]["ticker"], expected)
        self.assertLess(result["net_profit_before_tax_jpy"], 0)
        self.assertEqual(result["simplistic_period_tax_jpy"], 0)

    def test_period_tax_nets_gains_and_losses_and_drawdown_is_cash_based(self):
        data, targets, table = self.setup_execution(count=2)
        key = targets[1], data.universe[0]
        data.bars[key] = replace(data.bars[key], close=Decimal(995))
        result = self.simulate(data, targets, table)
        self.assertEqual(result["net_profit_before_tax_jpy"], 100)  # +800 -700
        self.assertEqual(result["simplistic_period_tax_jpy"], 20.32)
        self.assertEqual(result["max_close_equity_drawdown_jpy"], 700)

    def test_cash_is_rechecked_each_session(self):
        data, targets, table = self.setup_execution(count=2)
        # First day consumes enough equity that every 100-share lot becomes unaffordable.
        for target in targets:
            for ticker in data.universe:
                key = target, ticker
                data.bars[key] = replace(data.bars[key], open=Decimal(1499), close=Decimal(1499),
                                         low=Decimal(1000), high=Decimal(1600))
        first = targets[0], data.universe[0]
        data.bars[first] = replace(data.bars[first], close=Decimal(1100))
        result = self.simulate(data, targets, table)
        self.assertEqual(result["trade_count"], 1)
        self.assertEqual(result["days"][1]["status"], "ABSTAIN")

    def test_equal_scores_tie_break_by_ticker_and_benchmarks_remain_separate(self):
        data, targets, table = self.setup_execution()
        for ticker in data.universe:
            table[targets[0]][ticker] = ((-0.1, 0, 0, 1, 1), "OK")
        result = self.simulate(data, targets, table)
        self.assertEqual(result["days"][0]["ticker"], data.universe[0])
        naive = self.simulate(data, targets, table, naive=True)
        self.assertEqual(naive["days"][0]["ticker"], data.universe[0])

    def test_no_arbitrary_intraday_stop_loss(self):
        data, targets, table = self.setup_execution()
        key = targets[0], data.universe[0]
        expected = self.simulate(data, targets, table)
        data.bars[key] = replace(data.bars[key], low=Decimal(1), high=Decimal(5000))
        self.assertEqual(self.simulate(data, targets, table), expected)
