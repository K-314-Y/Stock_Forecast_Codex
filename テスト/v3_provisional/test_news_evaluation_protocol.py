"""Authored synthetic evaluation tests. No independent blind/financial claim."""
from dataclasses import replace, FrozenInstanceError, asdict
from datetime import timedelta
import unittest
from test_news_source_gate import T
from news_evaluation_protocol import (EvaluationConfig, SampleKey, GoldLabel,
    SyntheticFixture, Prediction, SyntheticUsageMeter, preregister,
    new_synthetic_fixture, evaluate, compare_strategies, metrics)


def setup_fixture(fixture=None, config=None):
    fixture = fixture or new_synthetic_fixture()
    config = config or EvaluationConfig()
    reg = preregister(config, fixture, T)
    return fixture, reg, SyntheticUsageMeter(reg)


def response(reg, *, stage="one_shot", **changes):
    data = dict(model=reg.config.model, question_hash=reg.config.stage_hash(stage),
                usage=dict(input_tokens=17, output_tokens=5))
    data.update(changes)
    return data


def predictions(fixture, reg):
    return tuple(Prediction(g.key, g.label, reg.digest, T + timedelta(seconds=1)) for g in fixture.gold)


class EvaluationProtocolTests(unittest.TestCase):
    def test_config_frozen(self):
        with self.assertRaises(FrozenInstanceError):
            EvaluationConfig().max_tokens = 0

    def test_nested_config_immutable(self):
        c = EvaluationConfig()
        with self.assertRaises(TypeError):
            c.questions[0] = ("event", "new")
        with self.assertRaises(ValueError):
            replace(c, questions=list(c.questions))

    def test_digest_deterministic_and_sensitive(self):
        c = EvaluationConfig()
        self.assertEqual(c.digest, EvaluationConfig().digest)
        self.assertNotEqual(c.digest, replace(c, max_tokens=1).digest)
        self.assertNotEqual(c.digest, replace(c, model="jev-FAKE-v2").digest)
        q = (("event", "Changed instruction"),) + c.questions[1:]
        self.assertNotEqual(c.digest, replace(c, questions=q).digest)

    def test_bad_thresholds(self):
        for x in (float("nan"), float("inf"), -1, 2, True):
            with self.assertRaises(ValueError):
                EvaluationConfig(min_material_recall=x)

    def test_invalid_budget(self):
        with self.assertRaises(ValueError):
            EvaluationConfig(max_tokens=True)

    def test_label_separation(self):
        fixture = new_synthetic_fixture()
        for x in fixture.inputs:
            self.assertNotIn("label", asdict(x))
        self.assertEqual(len(fixture.gold), len(fixture.inputs))

    def test_multi_issuer_and_revision_stable_keys(self):
        fixture = new_synthetic_fixture()
        keys = [x.key for x in fixture.inputs]
        self.assertEqual(len(set(keys)), len(keys))
        self.assertEqual(keys[0].event_id, keys[1].event_id)
        self.assertNotEqual(keys[0].issuer_id, keys[1].issuer_id)
        self.assertEqual(keys[0].issuer_id, keys[2].issuer_id)
        self.assertNotEqual(keys[0].edition_id, keys[2].edition_id)

    def test_fixture_digest_stable(self):
        f = new_synthetic_fixture()
        self.assertEqual(f.digest, new_synthetic_fixture().digest)
        self.assertEqual(f.digest, SyntheticFixture(tuple(reversed(f.inputs)), tuple(reversed(f.gold))).digest)

    def test_duplicate_fixture_key_rejected(self):
        f = new_synthetic_fixture()
        with self.assertRaises(ValueError):
            SyntheticFixture(f.inputs + f.inputs[:1], f.gold)

    def test_gold_key_mismatch_rejected(self):
        f = new_synthetic_fixture()
        with self.assertRaises(ValueError):
            SyntheticFixture(f.inputs, f.gold[:-1])

    def test_preregister_before_predictions(self):
        f, r, m = setup_fixture()
        bad = (replace(predictions(f, r)[0], predicted_at=T),)
        with self.assertRaisesRegex(ValueError, "PREREGISTRATION"):
            evaluate(r, f, bad, m)

    def test_reregister_changes_commitment(self):
        f, r, _ = setup_fixture()
        changed = preregister(replace(r.config, max_tokens=1), f, T)
        self.assertNotEqual(r.digest, changed.digest)

    def test_changed_fixture_rejected_after_freeze(self):
        f, r, m = setup_fixture()
        changed = SyntheticFixture(f.inputs, (replace(f.gold[0], label="ordinary"),) + f.gold[1:])
        with self.assertRaisesRegex(ValueError, "PREREGISTRATION"):
            evaluate(r, changed, (), m)

    def test_prediction_wrong_commitment_rejected(self):
        f, r, m = setup_fixture()
        bad = (replace(predictions(f, r)[0], registration_digest="f" * 64),)
        with self.assertRaises(ValueError):
            evaluate(r, f, bad, m)

    def test_prediction_duplicate_rejected(self):
        f, r, m = setup_fixture()
        p = predictions(f, r)[0]
        with self.assertRaises(ValueError):
            evaluate(r, f, (p, p), m)

    def test_prediction_outside_fixture_rejected(self):
        f, r, m = setup_fixture()
        k = SampleKey("ISSUER_FAKE_Z", "NEWS_FAKE_Z", "REV_FAKE_Z")
        with self.assertRaises(ValueError):
            evaluate(r, f, (Prediction(k, "material", r.digest, T + timedelta(seconds=1)),), m)

    def test_material_metrics_exact(self):
        x = metrics("test", [("material", "material"), ("material", "unknown"),
                            ("ordinary", "material"), ("ordinary", "ordinary")])
        self.assertEqual((x.true_positive, x.false_positive, x.false_negative), (1, 1, 1))
        self.assertEqual((x.recall, x.precision, x.unknown_rate), (.5, .5, .25))

    def test_unknown_gold_not_assumed_negative(self):
        x = metrics("test", [("unknown", "material")])
        self.assertIsNone(x.precision)
        self.assertEqual(x.false_positive, 0)

    def test_missing_predictions_are_unknown(self):
        f, r, m = setup_fixture()
        x = evaluate(r, f, (), m)
        self.assertEqual(x.overall.unknown_rate, 1)
        self.assertEqual(x.overall.recall, 0)
        self.assertIn("USAGE_UNKNOWN", x.reasons)

    def test_per_category_report(self):
        f, r, m = setup_fixture()
        x = evaluate(r, f, predictions(f, r), m)
        self.assertIn("unknown", {v.category for v in x.by_category})
        self.assertEqual(sum(v.material_count for v in x.by_category), x.overall.material_count)

    def test_unsafe_material_prediction_counted(self):
        f, r, m = setup_fixture()
        x = evaluate(r, f, predictions(f, r), m)
        self.assertEqual(x.unsafe_material_predictions, 1)
        self.assertEqual(x.source_unknown_rate, 1 / 8)
        self.assertIn("SOURCE_SAFETY_UNRESOLVED", x.reasons)

    def test_no_confidence_or_profit_or_blind_claim(self):
        f, r, m = setup_fixture()
        m.record(response(r))
        x = evaluate(r, f, predictions(f, r), m)
        self.assertIsNone(x.confidence_lower_bound)
        self.assertFalse(x.independent_blind)
        self.assertFalse(x.financial_profit_proven)
        self.assertFalse(x.pit_or_rights_verified_in_reality)
        self.assertEqual(x.production_decision, "NO_GO")

    def test_exact_mock_usage(self):
        _, r, m = setup_fixture()
        m.record(response(r))
        m.record(response(r, usage=dict(input_tokens=3, output_tokens=2)))
        self.assertEqual(m.totals(), (2, 20, 7))

    def test_synthetic_records_do_not_claim_actual_api_calls(self):
        f, r, m = setup_fixture()
        m.record(response(r))
        x = evaluate(r, f, predictions(f, r), m)
        self.assertEqual(x.synthetic_calls, 1)
        self.assertEqual(x.api_calls, 0)

    def test_missing_usage_unknown(self):
        _, r, m = setup_fixture()
        payload = response(r)
        del payload["usage"]
        m.record(payload)
        self.assertEqual(m.totals(), (1, None, None))

    def test_incorrect_usage_types(self):
        for v in (True, -1, 1.2, "17", None):
            _, r, m = setup_fixture()
            m.record(response(r, usage=dict(input_tokens=v, output_tokens=5)))
            self.assertEqual(m.totals(), (1, None, None))

    def test_partial_usage_unknown(self):
        _, r, m = setup_fixture()
        m.record(response(r, usage=dict(input_tokens=17)))
        self.assertEqual(m.totals(), (1, None, None))

    def test_one_bad_record_poisons_aggregate(self):
        _, r, m = setup_fixture()
        m.record(response(r))
        m.record({})
        self.assertEqual(m.totals(), (2, None, None))

    def test_zero_usage_is_known_zero(self):
        _, r, m = setup_fixture()
        m.record(response(r, usage=dict(input_tokens=0, output_tokens=0)))
        self.assertEqual(m.totals(), (1, 0, 0))

    def test_no_calls_usage_unknown(self):
        _, _, m = setup_fixture()
        self.assertEqual(m.totals(), (0, None, None))

    def test_provider_drift(self):
        _, r, m = setup_fixture()
        x = m.record(response(r, model="jev-FAKE-drift"))
        self.assertFalse(x.valid)
        self.assertEqual(x.reason, "PROVIDER_OR_QUESTION_DRIFT")

    def test_question_drift(self):
        _, r, m = setup_fixture()
        self.assertFalse(m.record(response(r, question_hash="f" * 64)).valid)

    def test_failure_payload_not_echoed_or_stored(self):
        _, _, m = setup_fixture()
        x = m.record({"error": "SECRET_FAKE_EXCEPTION", "text": "SECRET_FAKE_ARTICLE"}, failed=True)
        self.assertEqual(x.reason, "PROVIDER_FAILURE")
        self.assertNotIn("SECRET_FAKE", repr(m.records))
        self.assertEqual(m.totals(), (1, None, None))

    def test_untrusted_provider_object_not_executed(self):
        class Hostile:
            def __eq__(self, other):
                raise RuntimeError("SECRET_FAKE_EXCEPTION")
        _, r, m = setup_fixture()
        x = m.record(response(r, model=Hostile()))
        self.assertFalse(x.valid)
        self.assertNotIn("SECRET_FAKE", repr(x))

    def test_response_mutation_cannot_change_record(self):
        _, r, m = setup_fixture()
        p = response(r)
        m.record(p)
        p["usage"]["input_tokens"] = 9999
        self.assertEqual(m.totals(), (1, 17, 5))

    def test_records_immutable(self):
        _, r, m = setup_fixture()
        row = m.record(response(r))
        self.assertIsInstance(m.records, tuple)
        with self.assertRaises(FrozenInstanceError):
            row.input_tokens = 9999

    def test_meter_registration_mismatch(self):
        f, r, _ = setup_fixture()
        different = preregister(replace(r.config, model="jev-FAKE-B"), f, T)
        with self.assertRaises(ValueError):
            evaluate(r, f, (), SyntheticUsageMeter(different))

    def test_token_budget_no_go(self):
        f, r, m = setup_fixture(config=EvaluationConfig(max_tokens=1))
        m.record(response(r))
        x = evaluate(r, f, predictions(f, r), m)
        self.assertIn("TOKEN_BUDGET_EXCEEDED", x.reasons)
        self.assertEqual(x.synthetic_cost_quality_decision, "NO_GO")

    def test_synthetic_go_is_distinct_from_production(self):
        full = new_synthetic_fixture()
        safe = tuple(x for x in full.inputs if x.source_status == "VERIFIED_OK" and x.category != "unknown")
        keys = {x.key for x in safe}
        f = SyntheticFixture(safe, tuple(g for g in full.gold if g.key in keys))
        f, r, m = setup_fixture(fixture=f)
        m.record(response(r))
        x = evaluate(r, f, predictions(f, r), m)
        self.assertEqual(x.synthetic_cost_quality_decision, "GO_SYNTHETIC_ONLY")
        self.assertEqual(x.production_decision, "NO_GO")

    def test_unknown_gold_positive_blocks_go(self):
        f, r, m = setup_fixture()
        p = tuple(replace(v, label="material") if v.label == "unknown" else v for v in predictions(f, r))
        x = evaluate(r, f, p, m)
        self.assertEqual(x.unknown_gold_material_predictions, 1)
        self.assertIn("UNRESOLVED_CLASSIFICATION", x.reasons)

    def test_unmeasured_strategy_hypothetical(self):
        self.assertEqual(compare_strategies()["status"], "HYPOTHETICAL_UNMEASURED")

    def test_two_stage_metering_not_real_jev_savings(self):
        _, r, one = setup_fixture()
        two = SyntheticUsageMeter(r, "two_stage")
        one.record(response(r))
        for stage in ("noul", "detail"):
            two.record(response(r, stage=stage), stage=stage)
        x = compare_strategies(one, two)
        self.assertEqual(x["synthetic_token_delta"], -22)
        self.assertFalse(x["real_jev_savings_proven"])
        self.assertEqual(x["status"], "METERED_SYNTHETIC_ONLY")

    def test_unpaired_strategy_registration_rejected(self):
        f, r, one = setup_fixture()
        changed = preregister(replace(r.config, max_tokens=1), f, T)
        with self.assertRaises(ValueError):
            compare_strategies(one, SyntheticUsageMeter(changed, "two_stage"))

    def test_wrong_stage_rejected(self):
        _, r, m = setup_fixture()
        with self.assertRaises(ValueError):
            m.record(response(r, stage="noul"), stage="noul")

    def test_error_message_does_not_include_bad_label(self):
        f, r, _ = setup_fixture()
        with self.assertRaises(ValueError) as caught:
            Prediction(f.inputs[0].key, "SECRET_FAKE_LABEL", r.digest, T)
        self.assertNotIn("SECRET_FAKE", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
