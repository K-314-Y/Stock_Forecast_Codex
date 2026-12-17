"""Pre-registered offline synthetic evaluation. No holdout, IO or provider calls.

The newly authored gold is separate from classifier inputs, but is NOT an
independent blind sample. No statistical confidence or financial profit claim.
"""
from dataclasses import dataclass, asdict
from datetime import datetime
import hashlib
import json
import math
from news_source_gate import aware, identifier, digest_value
from news_priority_cache import question_digest

LABELS = ("material", "ordinary", "unknown")
STAGES = ("one_shot", "noul", "detail")


def digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":"), allow_nan=False).encode()).hexdigest()


@dataclass(frozen=True)
class EvaluationConfig:
    version: str = "synthetic-protocol-v1"
    model: str = "jev-FAKE-frozen-v1"
    question_version: str = "questions-FAKE-v1"
    questions: tuple = (("event", "Classify hypothetical event; never forecast returns."),
                        ("tone", "Information tone only."),
                        ("importance", "Materiality to the specified fake issuer."),
                        ("relevance", "Relevance to the specified fake issuer."))
    min_material_recall: float = .98
    min_material_precision: float = .95
    max_unknown_rate: float = .10
    max_tokens: int = 10000

    def __post_init__(self):
        for v in (self.version, self.model, self.question_version):
            if type(v) is not str or not v.strip() or len(v) > 128:
                raise ValueError("FROZEN_VERSION_REQUIRED")
        question_digest(self.questions)
        if tuple(p[0] for p in self.questions) != ("event", "tone", "importance", "relevance"):
            raise ValueError("FOUR_FROZEN_QUESTIONS_REQUIRED")
        for v in (self.min_material_recall, self.min_material_precision, self.max_unknown_rate):
            if type(v) not in (int, float) or not math.isfinite(v) or not 0 <= v <= 1:
                raise ValueError("INVALID_PREREGISTERED_THRESHOLD")
        if type(self.max_tokens) is not int or self.max_tokens < 0:
            raise ValueError("INVALID_TOKEN_BUDGET")

    @property
    def digest(self):
        return digest(asdict(self))

    def stage_hash(self, stage):
        if stage not in STAGES:
            raise ValueError("INVALID_STAGE")
        questions = self.questions if stage == "one_shot" else self.questions[3:] if stage == "noul" else self.questions[:3]
        return question_digest(questions)


@dataclass(frozen=True, order=True)
class SampleKey:
    issuer_id: str
    event_id: str
    edition_id: str

    def __post_init__(self):
        for prefix, value in (("ISSUER", self.issuer_id), ("NEWS", self.event_id), ("REV", self.edition_id)):
            identifier(value, prefix)


@dataclass(frozen=True)
class EvaluationInput:
    key: SampleKey
    source_id: str
    category: str
    source_status: str

    def __post_init__(self):
        if type(self.key) is not SampleKey:
            raise ValueError("STABLE_SAMPLE_KEY_REQUIRED")
        identifier(self.source_id, "SRC")
        if self.source_status not in ("VERIFIED_OK", "HOLD") or self.category not in ("guidance_revision", "ordinary", "unknown", "corporate_action", "buyback"):
            raise ValueError("INVALID_SYNTHETIC_FEATURE")


@dataclass(frozen=True)
class GoldLabel:
    key: SampleKey
    label: str

    def __post_init__(self):
        if type(self.key) is not SampleKey or self.label not in LABELS:
            raise ValueError("INVALID_GOLD")


@dataclass(frozen=True)
class SyntheticFixture:
    inputs: tuple
    gold: tuple

    def __post_init__(self):
        if type(self.inputs) is not tuple or type(self.gold) is not tuple or not self.inputs:
            raise ValueError("FROZEN_FIXTURE_REQUIRED")
        if any(type(x) is not EvaluationInput for x in self.inputs) or any(type(x) is not GoldLabel for x in self.gold):
            raise ValueError("TYPED_FIXTURE_REQUIRED")
        keys = [x.key for x in self.inputs]
        if len(set(keys)) != len(keys) or len({x.key for x in self.gold}) != len(self.gold) or set(keys) != {x.key for x in self.gold}:
            raise ValueError("GOLD_KEY_MISMATCH_OR_DUPLICATE")

    @property
    def digest(self):
        return digest({"inputs": [asdict(x) for x in sorted(self.inputs, key=lambda x: x.key)],
                       "gold": [asdict(x) for x in sorted(self.gold, key=lambda x: x.key)]})


def new_synthetic_fixture():
    """Fresh authored cases, never imports old benchmark labels or router outputs.

    Includes multi-issuer event, correction, paraphrase, no disclosure, unknown
    and outage. Labels are author judgments, not independently adjudicated truth.
    """
    cases = (
        ("A", "A", "A", "guidance_revision", "VERIFIED_OK", "material"),
        ("B", "A", "A", "guidance_revision", "VERIFIED_OK", "material"),
        ("A", "A", "B", "guidance_revision", "VERIFIED_OK", "ordinary"),
        ("C", "B", "A", "unknown", "VERIFIED_OK", "material"),
        ("D", "C", "A", "ordinary", "VERIFIED_OK", "ordinary"),
        ("E", "D", "A", "unknown", "VERIFIED_OK", "unknown"),
        ("F", "E", "A", "buyback", "HOLD", "material"),
        ("G", "F", "A", "corporate_action", "VERIFIED_OK", "material"),
    )
    inputs, gold = [], []
    for issuer, event, edition, category, safety, label in cases:
        key = SampleKey("ISSUER_FAKE_" + issuer, "NEWS_FAKE_" + event, "REV_FAKE_" + edition)
        inputs.append(EvaluationInput(key, "SRC_FAKE_EVAL", category, safety))
        gold.append(GoldLabel(key, label))
    return SyntheticFixture(tuple(inputs), tuple(gold))


@dataclass(frozen=True)
class Registration:
    config: EvaluationConfig
    fixture_digest: str
    registered_at: datetime

    def __post_init__(self):
        if type(self.config) is not EvaluationConfig:
            raise ValueError("FROZEN_CONFIG_REQUIRED")
        digest_value(self.fixture_digest)
        aware(self.registered_at)

    @property
    def digest(self):
        return digest({"config": self.config.digest, "fixture": self.fixture_digest,
                       "registered_at": aware(self.registered_at).isoformat()})


def preregister(config, fixture, registered_at):
    if type(fixture) is not SyntheticFixture:
        raise ValueError("TYPED_FIXTURE_REQUIRED")
    return Registration(config, fixture.digest, registered_at)


@dataclass(frozen=True)
class Prediction:
    key: SampleKey
    label: str
    registration_digest: str
    predicted_at: datetime

    def __post_init__(self):
        if type(self.key) is not SampleKey or self.label not in LABELS:
            raise ValueError("INVALID_PREDICTION")
        digest_value(self.registration_digest)
        aware(self.predicted_at)


@dataclass(frozen=True)
class UsageRecord:
    call_id: int
    stage: str
    input_tokens: int | None
    output_tokens: int | None
    valid: bool
    reason: str


class SyntheticUsageMeter:
    """Records caller-supplied mock responses, never invokes a client/SDK.

    Tokens are exact response integers, not byte estimates or billed usage.
    Missing/malformed usage, failures and model/question drift make totals unknown.
    Arbitrary provider/error payloads are never stored or echoed.
    """
    def __init__(self, registration, strategy="one_shot"):
        if type(registration) is not Registration or strategy not in ("one_shot", "two_stage"):
            raise ValueError("INVALID_METER_REGISTRATION")
        self._registration = registration
        self._strategy = strategy
        self._records = []

    @property
    def records(self):
        return tuple(self._records)

    @property
    def strategy(self):
        return self._strategy

    @property
    def registration_digest(self):
        return self._registration.digest

    def record(self, response, *, stage="one_shot", failed=False):
        if stage not in (("one_shot",) if self.strategy == "one_shot" else ("noul", "detail")) or type(failed) is not bool:
            raise ValueError("INVALID_METER_STAGE")
        config = self._registration.config
        reason, i, o = "INVALID_RESPONSE", None, None
        if failed:
            reason = "PROVIDER_FAILURE"
        elif type(response) is dict:
            if (type(response.get("model")) is not str or type(response.get("question_hash")) is not str
                    or response.get("model") != config.model or response.get("question_hash") != config.stage_hash(stage)):
                reason = "PROVIDER_OR_QUESTION_DRIFT"
            else:
                usage = response.get("usage")
                if type(usage) is dict:
                    i, o = usage.get("input_tokens"), usage.get("output_tokens")
                reason = "EXACT_SYNTHETIC_RESPONSE" if all(type(t) is int and t >= 0 for t in (i, o)) else "USAGE_UNKNOWN"
        valid = reason == "EXACT_SYNTHETIC_RESPONSE"
        row = UsageRecord(len(self._records) + 1, stage, i if valid else None, o if valid else None, valid, reason)
        self._records.append(row)
        return row

    def totals(self):
        records = self.records
        known = bool(records) and all(x.valid for x in records)
        return (len(records), sum(x.input_tokens for x in records) if known else None,
                sum(x.output_tokens for x in records) if known else None)


@dataclass(frozen=True)
class Metrics:
    category: str
    material_count: int
    true_positive: int
    false_positive: int
    false_negative: int
    recall: float | None
    precision: float | None
    unknown_rate: float


def metrics(category, rows):
    tp = sum(g == "material" and p == "material" for g, p in rows)
    fp = sum(g == "ordinary" and p == "material" for g, p in rows)
    fn = sum(g == "material" and p != "material" for g, p in rows)
    return Metrics(category, tp + fn, tp, fp, fn,
                   tp / (tp + fn) if tp + fn else None,
                   tp / (tp + fp) if tp + fp else None,
                   sum(p == "unknown" for _, p in rows) / len(rows) if rows else 0.)


@dataclass(frozen=True)
class EvaluationReport:
    registration_digest: str
    overall: Metrics
    by_category: tuple
    source_unknown_rate: float
    unsafe_material_predictions: int
    gold_unknown_rate: float
    synthetic_calls: int
    input_tokens: int | None
    output_tokens: int | None
    unknown_gold_material_predictions: int
    synthetic_cost_quality_decision: str
    reasons: tuple
    api_calls: int = 0
    production_decision: str = "NO_GO"
    usage_origin: str = "SYNTHETIC_RESPONSE_ONLY"
    independent_blind: bool = False
    confidence_lower_bound: None = None
    financial_profit_proven: bool = False
    pit_or_rights_verified_in_reality: bool = False


def evaluate(registration, fixture, predictions, meter):
    if type(registration) is not Registration or type(fixture) is not SyntheticFixture or type(meter) is not SyntheticUsageMeter:
        raise ValueError("TYPED_EVALUATION_REQUIRED")
    if fixture.digest != registration.fixture_digest or meter.registration_digest != registration.digest:
        raise ValueError("PREREGISTRATION_MISMATCH")
    if type(predictions) is not tuple or any(type(p) is not Prediction for p in predictions):
        raise ValueError("FROZEN_PREDICTIONS_REQUIRED")
    keys = {x.key for x in fixture.inputs}
    if (len({p.key for p in predictions}) != len(predictions) or any(p.key not in keys or p.registration_digest != registration.digest
            or aware(p.predicted_at) <= aware(registration.registered_at) for p in predictions)):
        raise ValueError("PREDICTION_KEY_OR_PREREGISTRATION_MISMATCH")
    predicted = {p.key: p.label for p in predictions}
    gold = {g.key: g.label for g in fixture.gold}
    rows, categories = [], {}
    unsafe = 0
    for x in fixture.inputs:
        pair = (gold[x.key], predicted.get(x.key, "unknown"))
        rows.append(pair)
        categories.setdefault(x.category, []).append(pair)
        unsafe += x.source_status != "VERIFIED_OK" and pair[1] == "material"
    overall = metrics("all", rows)
    source_unknown = sum(x.source_status != "VERIFIED_OK" for x in fixture.inputs) / len(rows)
    gold_unknown = sum(g == "unknown" for g, _ in rows) / len(rows)
    unknown_positive = sum(g == "unknown" and p == "material" for g, p in rows)
    calls, i, o = meter.totals()
    config = registration.config
    reasons = []
    if overall.recall is None or overall.recall < config.min_material_recall:
        reasons.append("RECALL_TARGET_UNMET")
    if overall.precision is None or overall.precision < config.min_material_precision:
        reasons.append("PRECISION_TARGET_UNMET")
    if overall.unknown_rate > config.max_unknown_rate or unknown_positive:
        reasons.append("UNRESOLVED_CLASSIFICATION")
    if source_unknown or unsafe:
        reasons.append("SOURCE_SAFETY_UNRESOLVED")
    if gold_unknown:
        reasons.append("GOLD_LABELS_UNRESOLVED")
    if i is None or o is None:
        reasons.append("USAGE_UNKNOWN")
    elif i + o > config.max_tokens:
        reasons.append("TOKEN_BUDGET_EXCEEDED")
    decision = "NO_GO" if reasons else "GO_SYNTHETIC_ONLY"
    return EvaluationReport(registration.digest, overall,
                            tuple(metrics(k, v) for k, v in sorted(categories.items())),
                            source_unknown, unsafe, gold_unknown, calls, i, o,
                            unknown_positive, decision,
                            tuple(reasons) + ("SAME_SESSION_AUTHORED_NOT_BLIND", "NO_REAL_PIT_RIGHTS_OR_FINANCIAL_EVIDENCE"))


def compare_strategies(one_shot=None, two_stage=None):
    """Only an offline mock comparison. Cn + p*Cd < C4 is a hypothesis.

    No API measurement occurs here. Even metered synthetic responses cannot
    establish actual Jev cost, accuracy, latency, price, retries or savings.
    """
    if one_shot is None or two_stage is None:
        return {"status": "HYPOTHETICAL_UNMEASURED", "real_jev_savings_proven": False}
    if type(one_shot) is not SyntheticUsageMeter or type(two_stage) is not SyntheticUsageMeter:
        raise ValueError("TYPED_METERS_REQUIRED")
    if one_shot.strategy != "one_shot" or two_stage.strategy != "two_stage" or one_shot.registration_digest != two_stage.registration_digest:
        raise ValueError("UNPAIRED_STRATEGIES")
    a, b = one_shot.totals(), two_stage.totals()
    known = all(v is not None for v in a[1:] + b[1:])
    return {"status": "METERED_SYNTHETIC_ONLY" if known else "HYPOTHETICAL_USAGE_UNKNOWN",
            "one_shot": a, "two_stage": b,
            "synthetic_token_delta": a[1] + a[2] - b[1] - b[2] if known else None,
            "real_jev_savings_proven": False}
