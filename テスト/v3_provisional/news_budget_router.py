"""Synthetic news Jev budget routing and retrospective measurement only.

No news acquisition, live API default, official price-model integration, or
automatic exclusion of a potentially relevant news item.
"""
from dataclasses import dataclass
from datetime import datetime
from collections import Counter
from news_vector_router import (NewsCandidate, VectorResult, JST, RISK,
                                rank_news, utc)
from news_jev_adapter import classify_shortlist

# Conservative canary terms for fabricated experiment ONLY. Not exhaustive.
CANARY = ("四半期決算", "業績修正", "自社株", "自己株式取得",
          "株式分割", "見通しを", "設備投資", "建設投資",
          "事業再編", "部門の統合")


def _get(obj, name):
    return obj.get(name) if type(obj) is dict else getattr(obj, name, None)


class MeteredClient:
    """Record *provider-reported* token usage, never estimate from bytes."""
    def __init__(self, client):
        if client is None or not callable(getattr(client, "system_one", None)):
            raise ValueError("EXPLICIT_CLIENT_REQUIRED")
        self.client = client
        self.calls = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.usage_known = True

    def system_one(self, *, state, questions, model):
        self.calls += 1
        response = self.client.system_one(state=state, questions=questions, model=model)
        usage = _get(response, "usage")
        input_tokens = _get(usage, "input_tokens")
        output_tokens = _get(usage, "output_tokens")
        if (type(input_tokens) is not int or input_tokens < 0 or
                type(output_tokens) is not int or output_tokens < 0):
            self.usage_known = False
        else:
            self.input_tokens += input_tokens
            self.output_tokens += output_tokens
        return response


@dataclass(frozen=True)
class BatchReport:
    strategy: str
    source_count: int
    selected_count: int
    provider_calls: int
    provider_input_tokens: int | None
    provider_output_tokens: int | None
    token_source: str
    capped_by_calls: int
    status_counts: dict
    decisions: tuple
    synthetic_only: bool = True
    causal_news_effect_proven: bool = False
    forward_authorized: bool = False


def shortlist(candidates, topics, lock_at, *, strategy="guarded", threshold=.12):
    if strategy not in ("all", "lexical", "guarded"):
        raise ValueError("INVALID_STRATEGY")
    if type(candidates) not in (list, tuple) or any(type(x) is not NewsCandidate for x in candidates):
        raise ValueError("SYNTHETIC_CANDIDATES_ONLY")
    if type(threshold) not in (int, float) or not 0 < threshold <= 1:
        raise ValueError("INVALID_THRESHOLD")
    ranked = rank_news(candidates, topics, lock_at, similarity_threshold=threshold)
    out = []
    for item in ranked:
        if strategy == "all" and item.status == "WATCH":
            # ALL mode is comparison-only, never a safety/production path.
            item = VectorResult(item.candidate, item.similarity, "SHORTLIST",
                                "ALL_SYNTHETIC_COMPARISON")
        elif strategy == "guarded" and item.status == "WATCH":
            if any(word in item.candidate.text for word in CANARY):
                item = VectorResult(item.candidate, item.similarity, "SHORTLIST",
                                    "GUARDED_CANARY_KEYWORD")
        out.append(item)
    return tuple(out)


def classify_batch(candidates, topics, lock_at, *,
                   strategy="guarded", threshold=.12, allow_external=False,
                   client=None, max_calls=24):
    """Single-pass no-retry router. Default does NOT call Jev.

    Mock API usage is not provider-billed usage, though the same numeric
    accounting tracks real provider results when explicitly authorized.
    """
    if type(allow_external) is not bool or type(max_calls) is not int or not 0 <= max_calls <= 500:
        raise ValueError("INVALID_BUDGET")
    selected = shortlist(candidates, topics, lock_at,
                         strategy=strategy, threshold=threshold)
    meter = MeteredClient(client) if client is not None else None
    decisions, counts = [], Counter()
    limited = 0
    for r in selected:
        c = r.candidate
        status = r.status
        if status != "SHORTLIST":
            route = ("REVIEW" if status in ("REVIEW", "BLOCKED") else "WATCH")
            reason = "PRE_FILTER_" + status
        elif not allow_external:
            route, reason = "REVIEW", "EXTERNAL_DISABLED"
        elif meter is not None and meter.calls >= max_calls:
            route, reason = "REVIEW", "API_CALL_BUDGET_EXHAUSTED"
            limited += 1
        elif meter is None:
            route, reason = "REVIEW", "NO_EXPLICIT_MOCK_OR_PROVIDER_CLIENT"
        else:
            decision = classify_shortlist(r, lock_at=lock_at,
                                          allow_external=True, client=meter)
            route, reason = decision.route, decision.reason
            # Even Jev "DROP" cannot certify absence or safely exempt events.
            if route == "DROP":
                route, reason = "REVIEW", "PROVIDER_DROP_REQUIRES_REVIEW"
        counts[route] += 1
        decisions.append({
            "news_id": c.news_id, "revision_id": c.revision_id,
            "digest": c.digest, "source_id": c.source_id,
            "status": route, "reason": reason,
            "candidate_similarity": round(r.similarity, 5),
        })
    return BatchReport(
        strategy=strategy, source_count=len(candidates),
        selected_count=sum(x.status == "SHORTLIST" for x in selected),
        provider_calls=meter.calls if meter is not None else 0,
        provider_input_tokens=(
            meter.input_tokens if meter is not None and meter.usage_known and meter.calls else None),
        provider_output_tokens=(
            meter.output_tokens if meter is not None and meter.usage_known and meter.calls else None),
        token_source=("CLIENT_RESPONSE_UNVERIFIED" if meter is not None and meter.usage_known
                      and meter.calls else "NOT_AVAILABLE_OR_NOT_SENT"),
        capped_by_calls=limited,
        status_counts=dict(counts),
        decisions=tuple(decisions),
    )
