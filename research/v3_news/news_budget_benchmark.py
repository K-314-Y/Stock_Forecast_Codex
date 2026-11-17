"""Cross-cutting synthetic news routing benchmark; NO real news or API calls.

A positive "gold" label is authored inside fabricated fixtures. It is not
evidence about Jev's accuracy, financial outcomes, or historical PIT.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta
from math import isfinite
from news_vector_router import (NewsCandidate, VectorResult, JST,
                                RISK, hashed_char_vector, cosine, rank_news)

LOCK = datetime(2025, 11, 4, 21, tzinfo=JST)
TEMPLATES = (
    ("決算", "四半期決算を公表した", True),
    ("買戻し", "自己株式取得の枠を決議した", True),
    ("業績修正", "通期の業績修正を発表した", True),
    ("株式分割", "株式分割の予定を公表した", True),
    ("見通し", "来期の事業見通しを大幅に引き上げた", True),
    ("設備投資", "新たな工場の建設投資を決定した", True),
    ("社内食堂", "社員食堂の新しい献立を公開した", False),
    ("会議室", "会議室の内装更新計画を掲載した", False),
    ("広報", "社内広報誌の制作日程を共有した", False),
    ("通勤", "従業員の通勤手段調査を実施した", False),
    ("日常", "一般的な社内教育資料を更新した", False),
    ("再編", "複数部門の統合による事業再編を公表した", True),
)
ISSUERS = ("ISSUER_FAKE_A", "ISSUER_FAKE_B",
           "ISSUER_FAKE_C", "ISSUER_FAKE_D")
TOPIC_BASE = ("四半期決算 決算発表 利益 配当 上方修正 下方修正 業績予想 "
              "自社株買い 自己株式取得 株式分割 設備投資 事業再編")


@dataclass(frozen=True)
class Fixture:
    candidate: NewsCandidate
    material: bool
    category: str


def fixtures():
    cases = []
    for i in range(48):
        label, action, material = TEMPLATES[i % len(TEMPLATES)]
        issuer = ISSUERS[i // len(TEMPLATES)]
        date = LOCK - timedelta(minutes=120-i)
        code = f"{i:03}"
        candidate = NewsCandidate(
            news_id="NEWS_FAKE_" + code,
            revision_id="REV_FAKE_" + code,
            source_id="SRC_FAKE_A", issuer_id=issuer,
            headline=f"架空企業{issuer[-1]}は{action}",
            excerpt=f"架空のニュース資料。区分は{label}。財務数値や実企業は含まない。",
            published_at=date, first_seen_at=date+timedelta(minutes=1),
            available_at=date+timedelta(minutes=2),
            rights_verified=True, pit_verified=True,
            external_transfer_allowed=True, synthetic_only=True,
        )
        cases.append(Fixture(candidate, material, label))
    return tuple(cases)


def selection_for(items, threshold, *, with_keyword_rescue=True):
    """Reuse production *test* router, optionally measure vector-only separately."""
    src = [x.candidate for x in items]
    topics = {issuer: [TOPIC_BASE] for issuer in ISSUERS}
    ranked = rank_news(src, topics, LOCK, similarity_threshold=threshold,
                       duplicate_threshold=0.9999999)
    if with_keyword_rescue:
        return ranked
    outputs = []
    vectors = {issuer: hashed_char_vector(TOPIC_BASE) for issuer in ISSUERS}
    for r in ranked:
        if r.status not in ("SHORTLIST", "WATCH", "REVIEW"):
            outputs.append(r)
            continue
        if r.reason in ("RIGHTS_OR_PIT_UNVERIFIED", "ISSUER_TOPIC_UNKNOWN",
                        "POTENTIAL_NEAR_DUPLICATE"):
            outputs.append(r)
            continue
        vec = hashed_char_vector(r.candidate.text)
        sim = cosine(vec, vectors[r.candidate.issuer_id])
        status = "SHORTLIST" if sim >= threshold else "WATCH"
        outputs.append(VectorResult(r.candidate, sim, status,
                                    "VECTOR_ONLY" if status == "SHORTLIST"
                                    else "LOW_VECTOR_RELEVANCE"))
    return tuple(outputs)


def guarded_selection(items, threshold=.12):
    """Use exactly the same routing rules as the Jev budget orchestration."""
    from news_budget_router import shortlist
    candidates = [x.candidate for x in items]
    return shortlist(candidates, {issuer: [TOPIC_BASE] for issuer in ISSUERS},
                     LOCK, strategy="guarded", threshold=threshold)


def _eligible(c):
    return (c.synthetic_only is True and c.rights_verified is True
            and c.pit_verified is True and c.external_transfer_allowed is True
            and c.available_at < LOCK and c.first_seen_at < LOCK
            and c.published_at < LOCK)


def _metrics(selected, items):
    gold = {f.candidate.news_id for f in items if f.material and _eligible(f.candidate)}
    predicted = {x.candidate.news_id for x in selected if x.status == "SHORTLIST"
                 and _eligible(x.candidate)}
    eligible = [f for f in items if _eligible(f.candidate)]
    actual_shortlisted = [f for f in eligible if f.candidate.news_id in predicted]
    return dict(
        eligible=len(eligible), gold_material=len(gold),
        jev_calls=len(predicted),
        shortlist_material=len(predicted & gold),
        missed_material=len(gold-predicted),
        recall=round(len(predicted & gold)/len(gold), 4) if gold else None,
        precision=round(len(predicted & gold)/len(predicted), 4) if predicted else None,
        candidate_text_chars=sum(len(f.candidate.text) for f in actual_shortlisted),
        candidate_utf8_bytes=sum(len(f.candidate.text.encode("utf-8"))
                                 for f in actual_shortlisted),
        review_count=sum(x.status == "REVIEW" for x in selected),
        watch_count=sum(x.status == "WATCH" for x in selected),
    )


def benchmark():
    items = fixtures()
    gold = {f.candidate.news_id for f in items if f.material}
    baseline = _metrics(tuple(
        VectorResult(f.candidate, 1.0, "SHORTLIST", "ALL_ELIGIBLE_BASELINE")
        for f in items), items)
    variants = {}
    for cutoff in (.12, .20, .30, .45):
        for rescue in (False, True):
            key = f"lexical_{cutoff:.2f}_{'rescue' if rescue else 'only'}"
            rows = selection_for(items, cutoff, with_keyword_rescue=rescue)
            score = _metrics(rows, items)
            score["saved_calls_vs_all"] = baseline["jev_calls"]-score["jev_calls"]
            score["call_reduction_pct"] = round(
                100*score["saved_calls_vs_all"]/baseline["jev_calls"], 1)
            score["sent_text_bytes_reduction_pct"] = round(
                100*(1-score["candidate_utf8_bytes"]/baseline["candidate_utf8_bytes"]), 1)
            # Token counts are NOT claimed from text length: request instructions
            # and tokenizer strongly influence actual Jev usage.
            variants[key] = score
    safety = _metrics(guarded_selection(items), items)
    safety["saved_calls_vs_all"] = baseline["jev_calls"]-safety["jev_calls"]
    safety["call_reduction_pct"] = round(100*safety["saved_calls_vs_all"] / baseline["jev_calls"], 1)
    safety["sent_text_bytes_reduction_pct"] = round(100*(1-safety["candidate_utf8_bytes"]/baseline["candidate_utf8_bytes"]), 1)
    return dict(
        guarded_canary_overfit_diagnostic=safety,
        status="SYNTHETIC_ONLY", source="FIXED_FABRICATED_JAPANESE_NEWS",
        true_semantic_embedding=False, official_jpx_data=False,
        actual_jev_usage_tokens_measured=False, no_trading=True,
        no_real_news=True, no_model_accuracy_claim=True,
        token_estimate_not_computed=True,
        input_examples=len(items), baseline=baseline, alternatives=variants,
        labels_by_human_fixture_only=True,
    )


if __name__ == "__main__":
    import json
    print(json.dumps(benchmark(), indent=2, ensure_ascii=False, sort_keys=True))
