"""Offline synthetic orchestration. No SDK, environment, IO, or client hooks."""
from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import json
import math
import re

from news_source_gate import (SourceCandidate, aware, coverage_reasons, gate,
                              identifier, digest_value, lock_window)
from news_priority_cache import (prioritize, cache_key, question_digest,
                                 Classification, ExactClassificationCache)

KINDS = ("earnings_release", "guidance_revision", "buyback", "corporate_action",
         "macro", "other", "uncertain")
TONES = ("positive", "negative", "mixed", "unknown")
QUESTIONS = (("event", "Classify invented event only."),
             ("tone", "Information tone only."),
             ("importance", "Materiality for the specified fake issuer."),
             ("relevance", "Relevance for the specified fake issuer."))


@dataclass(frozen=True)
class PipelineConfig:
    model: str = "jev-FAKE-frozen-v1"
    questions: tuple = QUESTIONS
    question_version: str = "questions-FAKE-v1"

    def __post_init__(self):
        if type(self.model) is not str or not re.fullmatch(r"jev-FAKE-[A-Za-z0-9_-]{1,80}", self.model):
            raise ValueError("FAKE_MODEL_REQUIRED")
        question_digest(self.questions)
        if (type(self.question_version) is not str or
                not re.fullmatch(r"questions-FAKE-[A-Za-z0-9_-]{1,80}", self.question_version)):
            raise ValueError("FAKE_QUESTION_VERSION_REQUIRED")


@dataclass(frozen=True)
class ReplayBudget:
    max_attempts: int = 24
    max_tokens_per_replay: int = 256
    max_tokens: int = 6144

    def __post_init__(self):
        if any(type(v) is not int or v < 0 for v in
               (self.max_attempts, self.max_tokens_per_replay, self.max_tokens)):
            raise ValueError("NONNEGATIVE_INTEGER_BUDGET_REQUIRED")


@dataclass(frozen=True)
class SyntheticInput:
    candidate: SourceCandidate
    text: str = field(repr=False)
    similarity: float | None = None

    def __post_init__(self):
        if type(self.candidate) is not SourceCandidate:
            raise ValueError("SYNTHETIC_METADATA_REQUIRED")
        # Deliberately limited fixture language, not an arbitrary news ingress.
        if (type(self.text) is not str or
                not re.fullmatch(r"SYNTHETIC_FAKE:[A-Z0-9_ ]{1,1000}", self.text)):
            raise ValueError("INVENTED_FIXTURE_TEXT_REQUIRED")
        if self.similarity is not None:
            _number(self.similarity, -1, 1)


@dataclass(frozen=True)
class ReplayKey:
    source_id: str
    event_id: str
    edition_id: str
    issuer_id: str
    digest: str
    asof: datetime
    model: str
    question_hash: str
    question_version: str

    def __post_init__(self):
        for prefix, v in (("SRC", self.source_id), ("NEWS", self.event_id),
                          ("REV", self.edition_id), ("ISSUER", self.issuer_id)):
            identifier(v, prefix)
        digest_value(self.digest)
        digest_value(self.question_hash)
        lock_window(self.asof)
        PipelineConfig(model=self.model, question_version=self.question_version)


def replay_key(candidate, issuer_id, lock_at, config=PipelineConfig()):
    if type(candidate) is not SourceCandidate or type(config) is not PipelineConfig:
        raise ValueError("TYPED_REPLAY_REQUEST_REQUIRED")
    if type(issuer_id) is not str or issuer_id not in candidate.issuer_ids:
        raise ValueError("ISSUER_NOT_IN_EVENT")
    return ReplayKey(candidate.source_id, candidate.event_id, candidate.edition_id,
                     issuer_id, candidate.digest, aware(lock_at), config.model,
                     question_digest(config.questions), config.question_version)


@dataclass(frozen=True)
class Choice:
    choice: str
    confidence: float
    probabilities: tuple


@dataclass(frozen=True)
class FakeUsage:
    input_tokens: int
    output_tokens: int


@dataclass(frozen=True)
class FakeResponse:
    key: ReplayKey
    model: str
    question_hash: str
    event: Choice
    tone: Choice
    importance: float
    importance_confidence: float
    issuer_relevance: float
    usage: FakeUsage


@dataclass(frozen=True)
class FakeFailure:
    detail: str = field(default="", repr=False)


def _number(v, low=0, high=1):
    if type(v) not in (int, float) or not math.isfinite(v) or not low <= v <= high:
        raise ValueError("INVALID_FAKE_NUMBER")
    return float(v)


def _choice(value, allowed):
    if type(value) is not Choice or type(value.choice) is not str or value.choice not in allowed:
        raise ValueError("INVALID_FAKE_CHOICE")
    confidence = _number(value.confidence)
    pairs = value.probabilities
    if (type(pairs) is not tuple or len(pairs) != len(allowed) or
            any(type(p) is not tuple or len(p) != 2 or type(p[0]) is not str for p in pairs)):
        raise ValueError("INVALID_FAKE_DISTRIBUTION")
    if len({p[0] for p in pairs}) != len(allowed) or {p[0] for p in pairs} != set(allowed):
        raise ValueError("INVALID_FAKE_DISTRIBUTION")
    if not math.isclose(sum(_number(p[1]) for p in pairs), 1, abs_tol=1e-9):
        raise ValueError("INVALID_FAKE_DISTRIBUTION")
    return value.choice, confidence


def _validate(response, key, per_replay_cap):
    if type(response) is not FakeResponse or type(response.key) is not ReplayKey or response.key != key:
        raise ValueError("FAKE_RESPONSE_IDENTITY_MISMATCH")
    if (type(response.model) is not str or response.model != key.model or
            type(response.question_hash) is not str or response.question_hash != key.question_hash):
        raise ValueError("FAKE_RESPONSE_CONFIG_MISMATCH")
    kind, kconf = _choice(response.event, KINDS)
    _, tconf = _choice(response.tone, TONES)
    importance = _number(response.importance, 0, 4)
    confidence = min(kconf, tconf, _number(response.importance_confidence))
    relevance = _number(response.issuer_relevance)
    usage = response.usage
    if (type(usage) is not FakeUsage or
            any(type(v) is not int or v < 0 for v in (usage.input_tokens, usage.output_tokens)) or
            usage.input_tokens + usage.output_tokens > per_replay_cap):
        raise ValueError("INVALID_OR_OVERCAP_FAKE_USAGE")
    return kind, importance, confidence, relevance, usage


def coverage_fingerprint(required_sources, coverage, lock_at):
    # The actual gate validates types and coverage first, including empty batches.
    coverage_reasons(required_sources, coverage, lock_at)
    rows = sorted((r.source_id, aware(r.start).isoformat(), aware(r.end).isoformat(),
                   r.status, aware(r.recorded_at).isoformat()) for r in coverage)
    payload = (sorted(required_sources), rows, aware(lock_at).isoformat())
    return hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode()).hexdigest()


class PipelineCache:
    """RAM-only coverage-isolated buckets of the existing exact safe cache."""
    def __init__(self):
        self._buckets = {}

    def __len__(self):
        return sum(len(bucket) for bucket in self._buckets.values())

    def _get(self, coverage_hash, key):
        bucket = self._buckets.get(coverage_hash)
        return None if bucket is None else bucket.get(key)

    def _put(self, coverage_hash, key, classification):
        self._buckets.setdefault(coverage_hash, ExactClassificationCache()).put(key, classification)


@dataclass(frozen=True)
class Decision:
    source_id: str
    event_id: str
    edition_id: str
    issuer_id: str | None
    digest: str
    metadata_route: str
    material_priority: bool
    status: str
    reasons: tuple
    cache_hit: bool = False


@dataclass(frozen=True)
class PipelineReport:
    status: str
    coverage_reasons: tuple
    coverage_hash: str
    decisions: tuple
    status_counts: tuple
    attempted_replays: int
    simulated_calls: int
    cache_hits: int
    capped: int
    simulated_input_tokens: int | None
    simulated_output_tokens: int | None
    api_calls: int = 0
    token_source: str = "CANNED_SYNTHETIC_ONLY"
    production_decision: str = "NO_GO"


def run_pipeline(inputs, *, lock_at, required_sources, coverage,
                 responses=None, config=PipelineConfig(), budget=ReplayBudget(), cache=None):
    """Revalidate every item before every hit. No external callable is accepted.

    Each lookup attempt reserves max_tokens_per_replay, even on missing/error
    replies. Validated usage must fit that reservation. This is a conservative
    offline budget, not provider billing. Zero attempts have unknown usage.
    """
    if (type(inputs) is not tuple or any(type(x) is not SyntheticInput for x in inputs) or
            type(config) is not PipelineConfig or type(budget) is not ReplayBudget or
            (cache is not None and type(cache) is not PipelineCache)):
        raise ValueError("TYPED_PIPELINE_REQUEST_REQUIRED")
    if responses is not None and (type(responses) is not dict or any(
            type(k) is not ReplayKey or type(v) not in (FakeResponse, FakeFailure)
            for k, v in responses.items())):
        raise ValueError("CANNED_TYPED_MAPPING_ONLY")
    coverage_errors = coverage_reasons(required_sources, coverage, lock_at)
    fingerprint = coverage_fingerprint(required_sources, coverage, lock_at)
    cache = PipelineCache() if cache is None else cache
    prepared, identities = [], set()
    for item in inputs:
        c = item.candidate
        identity = (c.source_id, c.event_id, c.edition_id)
        if identity in identities:
            raise ValueError("DUPLICATE_SOURCE_EVENT_EDITION")
        identities.add(identity)
        priority = prioritize(c, lock_at=lock_at, required_sources=required_sources,
                              coverage=coverage, auxiliary_similarity=item.similarity)
        for issuer in sorted(c.issuer_ids) or [None]:
            prepared.append((item, priority, issuer))
    order = {"PRIORITY": 0, "REVIEW": 1, "WATCH": 2, "HOLD": 3}
    prepared.sort(key=lambda row: (order[row[1].route],
                  -(row[0].similarity if row[0].similarity is not None else -1),
                  row[0].candidate.source_id, row[0].candidate.event_id,
                  row[0].candidate.edition_id, row[2] or ""))
    decisions = []
    attempts = calls = hits = capped = tokens_in = tokens_out = 0
    usage_known = True
    for item, priority, issuer in prepared:
        c = item.candidate
        status, reasons, hit = priority.route, priority.reasons, False
        # Separate local metadata gating and external permission policy.
        local = gate(c, lock_at=lock_at, required_sources=required_sources, coverage=coverage)
        external = gate(c, lock_at=lock_at, required_sources=required_sources,
                        coverage=coverage, require_external=True)
        if local.status != "VERIFIED_OK":
            status, reasons = "HOLD", local.reasons
        elif hashlib.sha256(item.text.encode()).hexdigest() != c.digest:
            status, reasons = "HOLD", ("TEXT_DIGEST_MISMATCH",)
        elif external.status != "VERIFIED_OK":
            status, reasons = "HOLD", external.reasons
        else:
            # cache_key independently reruns the real prior gate on each hit.
            key = cache_key(c, issuer, model=config.model, questions=config.questions,
                            question_version=config.question_version, lock_at=lock_at,
                            required_sources=required_sources, coverage=coverage)
            stored = cache._get(fingerprint, key)
            if stored is not None:
                status, reasons, hit = stored.route, ("EXACT_VERIFIED_CACHE_HIT",), True
                hits += 1
            elif responses is None:
                status, reasons = "REVIEW", ("OFFLINE_REPLAY_DISABLED",)
            elif (attempts >= budget.max_attempts or
                  (attempts + 1) * budget.max_tokens_per_replay > budget.max_tokens):
                status, reasons = "REVIEW", ("SYNTHETIC_BUDGET_EXHAUSTED",)
                capped += 1
            else:
                attempts += 1
                rkey = replay_key(c, issuer, lock_at, config)
                response = responses.get(rkey)
                if response is not None:
                    calls += 1
                try:
                    kind, importance, confidence, relevance, usage = _validate(
                        response, rkey, budget.max_tokens_per_replay)
                except Exception:
                    # Fixed reason only; never retain payloads or exception text.
                    usage_known = False
                    status, reasons = "REVIEW", ("FAKE_RESPONSE_MISSING_FAILED_OR_INVALID",)
                else:
                    tokens_in += usage.input_tokens
                    tokens_out += usage.output_tokens
                    uncertain = confidence < .70 or relevance < .70 or kind == "uncertain"
                    material_kind = kind in KINDS[:4]
                    if priority.material_priority:
                        disagreement = uncertain or not material_kind or importance < 3 or relevance < .80
                        status = "REVIEW" if disagreement else "PRIORITY"
                        reasons = ("MATERIAL_METADATA_DISAGREEMENT" if disagreement else "MATERIAL_CONFIRMED",)
                    elif priority.route == "REVIEW" or uncertain:
                        status, reasons = "REVIEW", ("UNRESOLVED_METADATA_OR_RESPONSE",)
                    elif material_kind and importance >= 3 and relevance >= .80:
                        status, reasons = "PRIORITY", ("FAKE_MATERIAL_REVIEW_PRIORITY",)
                    else:
                        status, reasons = "WATCH", ("ORDINARY_KEEP_WATCH",)
                    category = kind if kind in KINDS[:5] else "unknown"
                    cache._put(fingerprint, key, Classification(status, category,
                               config.model, key.question_hash, config.question_version))
        decisions.append(Decision(c.source_id, c.event_id, c.edition_id, issuer, c.digest,
                                  priority.route, priority.material_priority, status, reasons, hit))
    counts = tuple((s, sum(d.status == s for d in decisions))
                   for s in ("HOLD", "PRIORITY", "REVIEW", "WATCH"))
    overall = ("HOLD" if coverage_errors or any(d.status == "HOLD" for d in decisions)
               else "REVIEW" if any(d.status == "REVIEW" for d in decisions)
               else "COMPLETE_SYNTHETIC_ONLY")
    return PipelineReport(overall, coverage_errors, fingerprint, tuple(decisions), counts,
                          attempts, calls, hits, capped,
                          tokens_in if attempts and usage_known else None,
                          tokens_out if attempts and usage_known else None)
