"""Reproducible falsification checks for the synthetic news impact study."""
import unittest
from dataclasses import replace
from datetime import timedelta
from news_impact_experiment import (
    experiment, _baseline_inputs, _price_proxy_flags, _random_flags,
)


class NewsImpactTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = experiment(n_placebo=20, veto_days=8)

    def test_no_news_policy_equals_price_only(self):
        b = self.result["baseline_no_news"]
        self.assertEqual(b["a_end_jpy"], b["b_end_jpy"])
        self.assertEqual(b["a_trades"], b["b_trades"])
        self.assertEqual(b["news_veto_days"], 0)

    def test_all_missing_coverage_can_look_profitable_without_news_skill(self):
        arm = self.result["all_news_sources_missing_diagnostic"]
        baseline = self.result["baseline_no_news"]
        self.assertEqual(arm["b_trades"], 0)
        self.assertEqual(arm["b_end_jpy"], 150000.0)
        self.assertGreater(arm["b_minus_a_jpy"], 0)
        self.assertEqual(arm["news_veto_days"], 0)
        self.assertEqual(arm["unknown_coverage_days"], baseline["a_trades"] + 1)

    def test_news_and_missing_are_not_conflated(self):
        m = self.result["random_missing_coverage_placebo"]
        self.assertEqual(m["news_veto_count"], 0)
        self.assertEqual(m["unknown_coverage_per_run"], 8)
        p = self.result["hindsight_worst_trades_oracle_NOT_VALID"]
        self.assertEqual(p["news_veto_days"], 8)
        self.assertEqual(p["unknown_coverage_days"], 0)

    def test_random_calendar_assignment_is_independent_of_future_outcomes(self):
        train, validation, score, tickets, outcomes = _baseline_inputs()
        calendar = {r.asof for r in validation}
        self.assertEqual(_random_flags(calendar, 7, 12),
                         _random_flags(calendar, 7, 12))
        self.assertEqual(len(_random_flags(calendar, 7, 12)), 12)
        # Neither future label nor execution outcome appears as an argument.
        shifted_labels = [replace(r, r_oc=999, r_cc=-999) for r in validation]
        self.assertEqual(_random_flags({r.asof for r in shifted_labels}, 7, 12),
                         _random_flags(calendar, 7, 12))

    def test_price_proxy_assignment_reads_only_asof_features(self):
        train, validation, score, tickets, outcomes = _baseline_inputs()
        days, cutoff = _price_proxy_flags(train, tickets, 12)
        changed_outcomes = {
            day: replace(r, r_oc=-99, r_cc=99,
                         next_bar=replace(r.next_bar, close=r.next_bar.close * 1.01))
            for day, r in tickets.items()
        }
        self.assertEqual((days, cutoff),
                         _price_proxy_flags(train, changed_outcomes, 12))
        self.assertEqual(len(days), 12)
        self.assertTrue(all(abs(tickets[d].features[0]) > cutoff for d in days))

    def test_random_placebo_unconditioned_on_future_fill(self):
        self.assertTrue(self.result["random_sampling_does_not_condition_on_next_day_fill"])
        self.assertGreater(self.result["a_proposal_day_count"],
                           self.result["a_filled_trade_count"])
        self.assertTrue(self.result["methodology_is_exploratory_not_preregistered"])

    def test_random_placebo_does_not_imply_news_skill(self):
        p = self.result["random_news_placebo"]
        self.assertEqual(p["repetitions"], 20)
        self.assertLessEqual(p["p10_delta_jpy"], p["median_delta_jpy"])
        self.assertLessEqual(p["median_delta_jpy"], p["p90_delta_jpy"])
        self.assertGreaterEqual(p["fraction_positive"], 0)
        self.assertLessEqual(p["fraction_positive"], 1)

    def test_hindsight_oracle_not_marked_as_valid(self):
        self.assertTrue(self.result["lookahead_oracle_for_diagnostic_only"])
        self.assertFalse(self.result["actual_news_tested"])
        self.assertFalse(self.result["actual_market_prices_tested"])
        self.assertFalse(self.result["holdout_used"])

    def test_fixed_seed_repeatability(self):
        a = experiment(n_placebo=4, veto_days=6, random_seed=19)
        b = experiment(n_placebo=4, veto_days=6, random_seed=19)
        self.assertEqual(a, b)

    def test_anti_oracle_loses_against_loss_oracle(self):
        win = self.result["hindsight_worst_trades_oracle_NOT_VALID"]
        lose = self.result["hindsight_best_trades_anti_oracle_NOT_VALID"]
        self.assertGreater(win["b_minus_a_jpy"], lose["b_minus_a_jpy"])

    def test_trading_cash_and_coverage_flags(self):
        self.assertEqual(self.result["asof_abs_5day_return_proxy_not_news"]["news_veto_days"],
                         self.result["asof_proxy_veto_days"])
        self.assertLessEqual(self.result["asof_proxy_veto_days"], 8)
        for key in ("hindsight_worst_trades_oracle_NOT_VALID",
                    "hindsight_best_trades_anti_oracle_NOT_VALID"):
            arm = self.result[key]
            self.assertEqual(arm["news_veto_days"], 8)
            self.assertEqual(arm["unknown_coverage_days"], 0)

    def test_strict_study_input(self):
        with self.assertRaises(ValueError):
            experiment(n_placebo=0)
        with self.assertRaises(ValueError):
            experiment(veto_days=0)
        with self.assertRaises(ValueError):
            experiment(n_placebo=1, veto_days=100)


if __name__ == "__main__":
    unittest.main()
