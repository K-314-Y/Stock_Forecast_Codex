"""TypeSafe Jev Choice/Score/Noul adapter; synthetic-only and explicit opt-in."""
from dataclasses import dataclass
import math
import os
from news_vector_router import VectorResult, JST, utc

MODEL = "jev-1.14.0"
KINDS = ("earnings_release", "guidance_revision", "buyback", "corporate_action",
         "macro", "other", "uncertain")
TONES = ("positive", "negative", "mixed", "unknown")


@dataclass(frozen=True)
class JevResult:
    route: str
    reason: str
    kind: str | None = None
    tone: str | None = None
    importance_0_to_4: float | None = None
    issuer_relevance: float | None = None
    confidence: float | None = None
    model: str | None = None
    news_id: str | None = None
    revision_id: str | None = None


def _number(value, low=0, high=1):
    if type(value) not in (int, float) or not math.isfinite(value) or not low <= value <= high:
        raise ValueError("INVALID_JEV_RESPONSE_NUMBER")
    return float(value)


def _field(obj, key):
    return obj[key] if type(obj) is dict else getattr(obj, key)


def _choice(obj, allowed):
    label = _field(obj, "choice")
    confidence = _number(_field(obj, "confidence"))
    probabilities = _field(obj, "probabilities")
    if type(probabilities) is not dict or set(probabilities) != set(allowed):
        raise ValueError("JEV_CHOICE_DISTRIBUTION_INVALID")
    if label not in allowed:
        raise ValueError("JEV_CHOICE_INVALID")
    total = sum(_number(v) for v in probabilities.values())
    if not .97 <= total <= 1.03:
        raise ValueError("JEV_CHOICE_NOT_NORMALIZED")
    return label, confidence


def _questions():
    # The SDK is optional and imported only after explicit external-transfer approval.
    from typesafe_sdk import Choice, Score, Noul
    return {
        "event_type": Choice(
            instructions="Classify the event explicitly described in this hypothetical Japanese financial news, without forecasting returns.",
            criteria={
                "earnings_release": "Actual released earnings, not a schedule",
                "guidance_revision": "Explicit upward or downward guidance revision",
                "buyback": "Authorized share repurchase announcement",
                "corporate_action": "Stock split, merger, dividend, structural capital action",
                "macro": "Currency, interest rates, commodity or broad macro news",
                "other": "Unrelated or ordinary news",
                "uncertain": "Insufficient evidence to classify",
            }),
        "importance": Score(
            instructions="Materiality to this hypothetical issuer's operations, not predicted share-price direction.",
            criteria=["Irrelevant or unknown", "Routine context", "Potentially relevant",
                      "Substantive company event", "Extraordinary material disclosure"]),
        "issuer_relevance": Noul(
            instructions="Does the text actually concern the stated hypothetical issuer?"),
        "tone": Choice(
            instructions="Tone of the information, NOT the predicted share-price direction.",
            criteria={"positive": None, "negative": None, "mixed": None, "unknown": None}),
    }


def classify_shortlist(result: VectorResult, *, lock_at, allow_external=False,
                       client=None, model=MODEL):
    """Never trade; real news is hard blocked. A mock SDK client is testable."""
    if type(result) is not VectorResult or type(allow_external) is not bool or model != MODEL:
        raise ValueError("INVALID_CLASSIFICATION_REQUEST")
    # Do not trust VectorResult.status supplied by an arbitrary caller.
    # Recheck the timestamp gate independently before any SDK import/send.
    cutoff = utc(lock_at)
    local = cutoff.astimezone(JST)
    if (local.hour, local.minute, local.second, local.microsecond) != (21, 0, 0, 0):
        raise ValueError("FIXED_2100_JST_LOCK_REQUIRED")
    candidate = result.candidate
    ref = dict(news_id=candidate.news_id, revision_id=candidate.revision_id)
    if any(utc(t) >= cutoff for t in (candidate.published_at,
                                     candidate.first_seen_at, candidate.available_at)):
        return JevResult("BLOCKED", "NOT_VISIBLE_AT_LOCK", **ref)
    if candidate.synthetic_only is not True or not (candidate.rights_verified and candidate.pit_verified):
        return JevResult("BLOCKED", "LICENSE_OR_PIT_NOT_PROVEN", **ref)
    if result.status != "SHORTLIST":
        return JevResult("REVIEW", "NOT_SHORTLISTED", **ref)
    if not allow_external or not candidate.external_transfer_allowed:
        return JevResult("BLOCKED", "EXTERNAL_TRANSFER_NOT_AUTHORIZED", **ref)
    if len(candidate.text) > 4000:
        return JevResult("BLOCKED", "TEXT_TOO_LONG", **ref)
    if client is None and not os.environ.get("TYPESAFE_API_KEY"):
        return JevResult("BLOCKED", "NO_SDK_API_KEY_IN_ENV", **ref)
    try:
        questions = _questions()
        state = {"hypothetical_issuer": candidate.issuer_id, "synthetic_news": candidate.text}
        if client is None:
            from typesafe_sdk import TypeSafeClient
            with TypeSafeClient() as live:
                response = live.system_one(state=state, questions=questions, model=model)
        else:
            response = client.system_one(state=state, questions=questions, model=model)
        # An alias/version silently moving must not rewrite fixed experiments.
        returned_model = getattr(response, "model", None)
        if returned_model is not None and returned_model != model:
            raise ValueError("JEV_MODEL_VERSION_MISMATCH")
        answers = _field(response, "answers")
        kind, kconf = _choice(answers["event_type"], KINDS)
        tone, tconf = _choice(answers["tone"], TONES)
        importance = _number(_field(answers["importance"], "score"), 0, 4)
        sconf = _number(_field(answers["importance"], "confidence"))
        relevance = _number(_field(answers["issuer_relevance"], "noul"))
        confidence = min(kconf, tconf, sconf)
        if confidence < .70 or relevance < .70 or kind == "uncertain":
            route, reason = "REVIEW", "UNCERTAIN_JEV_VERDICT"
        elif importance >= 3.0 and relevance >= .80 and kind not in ("other", "macro"):
            route, reason = "HIGH_IMPACT", "HIGH_CONFIDENCE_MATERIAL_EVENT"
        elif importance >= 2.0:
            route, reason = "USE", "RELEVANT_FOR_RESEARCH_ONLY"
        elif kind == "other" and importance <= .5 and relevance < .80:
            route, reason = "DROP", "LOW_RELEVANCE_WITH_HIGH_CONFIDENCE"
        else:
            route, reason = "WATCH", "LOW_SIGNAL_KEEP_FOR_REVIEW"
        return JevResult(route, reason, kind, tone, importance, relevance,
                         confidence, model, **ref)
    except Exception:
        # Do not expose provider error strings, possibly containing secrets.
        return JevResult("REVIEW", "PROVIDER_UNAVAILABLE_OR_MALFORMED", **ref)
