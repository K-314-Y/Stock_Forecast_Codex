"""Synthetic-only Japanese news vector retrieval, no network, no trading."""
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import math
import re

JST = timezone(timedelta(hours=9))
ID = re.compile(r"(?:NEWS|REV|SRC|ISSUER)_FAKE(?:_[A-Z0-9]{1,24})?\Z")
RISK = ("決算", "業績修正", "上方修正", "下方修正", "自社株買い", "自己株式", "株式分割", "増配", "減配", "資本提携")


def utc(value):
    if type(value) is not datetime or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("AWARE_DATETIME_REQUIRED")
    return value.astimezone(timezone.utc)


def fake_id(value, prefix):
    if type(value) is not str or not ID.fullmatch(value) or not value.startswith(prefix + "_FAKE"):
        raise ValueError("SYNTHETIC_ID_REQUIRED")


@dataclass(frozen=True)
class NewsCandidate:
    news_id: str
    revision_id: str
    source_id: str
    issuer_id: str
    headline: str = field(repr=False)
    excerpt: str = field(repr=False)
    published_at: datetime
    first_seen_at: datetime
    available_at: datetime
    rights_verified: bool = False
    pit_verified: bool = False
    external_transfer_allowed: bool = False
    synthetic_only: bool = True

    def __post_init__(self):
        for prefix, value in (("NEWS", self.news_id), ("REV", self.revision_id),
                              ("SRC", self.source_id), ("ISSUER", self.issuer_id)):
            fake_id(value, prefix)
        if self.synthetic_only is not True or any(type(getattr(self, k)) is not bool for k in
            ("rights_verified", "pit_verified", "external_transfer_allowed")):
            raise ValueError("SYNTHETIC_FLAGS_REQUIRED")
        if (type(self.headline) is not str or type(self.excerpt) is not str
                or not self.headline.strip() or len(self.headline) > 500
                or len(self.headline) + len(self.excerpt) > 4000):
            raise ValueError("NEWS_TEXT_LIMIT_OR_TYPE")
        p, s, a = map(utc, (self.published_at, self.first_seen_at, self.available_at))
        if not p <= s <= a:
            raise ValueError("INCONSISTENT_OBSERVATION_CLOCK")

    @property
    def text(self):
        return self.headline + "\n" + self.excerpt

    @property
    def digest(self):
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()


def normalized(value):
    if type(value) not in (tuple, list) or not value or len(value) > 65536:
        raise ValueError("INVALID_VECTOR")
    if any(type(x) not in (float, int) or not math.isfinite(x) for x in value):
        raise ValueError("INVALID_VECTOR_VALUES")
    norm = math.hypot(*value)
    if norm <= 0 or not math.isfinite(norm):
        raise ValueError("ZERO_VECTOR")
    return tuple(x / norm for x in value)


def hashed_char_vector(text, dimensions=256):
    """Deterministic lexical character 2/3-gram vectors; NOT semantic embeddings."""
    if type(text) is not str or not text.strip() or type(dimensions) is not int or not 16 <= dimensions <= 4096:
        raise ValueError("INVALID_VECTOR_INPUT")
    cleaned = re.sub(r"\s+", "", text.casefold())
    grams = [cleaned[i:i+n] for n in (2, 3) for i in range(max(0, len(cleaned)-n+1))]
    v = [0.0] * dimensions
    for gram in grams or [cleaned]:
        raw = hashlib.sha256(gram.encode("utf-8")).digest()
        idx = int.from_bytes(raw[:8], "big") % dimensions
        v[idx] += -1 if raw[8] & 1 else 1
    return normalized(v)


def cosine(a, b):
    a, b = normalized(a), normalized(b)
    if len(a) != len(b):
        raise ValueError("VECTOR_DIMENSION_MISMATCH")
    return max(-1.0, min(1.0, sum(x*y for x, y in zip(a, b))))


@dataclass(frozen=True)
class VectorResult:
    candidate: NewsCandidate = field(repr=False)
    similarity: float
    status: str
    reason: str
    similar_to: str | None = None

    @property
    def metadata(self):
        return dict(news_id=self.candidate.news_id, revision_id=self.candidate.revision_id,
                    issuer_id=self.candidate.issuer_id, source_id=self.candidate.source_id,
                    digest=self.candidate.digest, similarity=round(self.similarity, 6),
                    status=self.status, reason=self.reason, similar_to=self.similar_to)


def rank_news(candidates, issuer_topics, lock_at, *,
              similarity_threshold=.12, duplicate_threshold=.94,
              embedder=hashed_char_vector):
    """Never silently drop records: BLOCKED / REVIEW / WATCH / SHORTLIST."""
    cutoff = utc(lock_at)
    local = cutoff.astimezone(JST)
    if (local.hour, local.minute, local.second, local.microsecond) != (21, 0, 0, 0):
        raise ValueError("FIXED_2100_JST_LOCK_REQUIRED")
    if type(issuer_topics) is not dict or type(candidates) not in (list, tuple):
        raise ValueError("INVALID_INPUT")
    if any(type(x) not in (float, int) or not 0 < x <= 1
           for x in (similarity_threshold, duplicate_threshold)):
        raise ValueError("INVALID_THRESHOLD")
    topics = {}
    for issuer, descriptors in issuer_topics.items():
        fake_id(issuer, "ISSUER")
        if type(descriptors) not in (list, tuple) or not descriptors or any(type(x) is not str or not x.strip() for x in descriptors):
            raise ValueError("INVALID_TOPICS")
        topics[issuer] = [normalized(embedder(t)) for t in descriptors]
    seen = set()
    scored = []
    for item in candidates:
        if type(item) is not NewsCandidate:
            raise ValueError("SYNTHETIC_CANDIDATES_ONLY")
        key = (item.news_id, item.revision_id)
        if key in seen:
            raise ValueError("DUPLICATE_EVENT_VERSION")
        seen.add(key)
        if any(utc(t) >= cutoff for t in (item.published_at, item.first_seen_at, item.available_at)):
            scored.append(VectorResult(item, 0, "BLOCKED", "NOT_VISIBLE_AT_LOCK"))
        elif not item.rights_verified or not item.pit_verified:
            scored.append(VectorResult(item, 0, "REVIEW", "RIGHTS_OR_PIT_UNVERIFIED"))
        elif item.issuer_id not in topics:
            scored.append(VectorResult(item, 0, "REVIEW", "ISSUER_TOPIC_UNKNOWN"))
        else:
            vector = normalized(embedder(item.text))
            if any(len(v) != len(vector) for v in topics[item.issuer_id]):
                raise ValueError("VECTOR_DIMENSION_MISMATCH")
            similarity = max(cosine(vector, v) for v in topics[item.issuer_id])
            rescue = any(marker in item.text for marker in RISK)
            status = "SHORTLIST" if similarity >= similarity_threshold or rescue else "WATCH"
            reason = ("EVENT_MARKER" if rescue and similarity < similarity_threshold else
                      "VECTOR_MATCH" if status == "SHORTLIST" else "LOW_VECTOR_RELEVANCE")
            scored.append(VectorResult(item, similarity, status, reason))
    output, established = [], []
    for entry in sorted(scored, key=lambda x: (-x.similarity, x.candidate.news_id, x.candidate.revision_id)):
        if entry.status == "SHORTLIST":
            vector = normalized(embedder(entry.candidate.text))
            old = next((old for old in established
                        if old[0].issuer_id == entry.candidate.issuer_id
                        and old[0].news_id != entry.candidate.news_id
                        and cosine(old[1], vector) >= duplicate_threshold), None)
            if old is not None:
                entry = VectorResult(entry.candidate, entry.similarity, "REVIEW",
                                     "POTENTIAL_NEAR_DUPLICATE", old[0].news_id)
            else:
                established.append((entry.candidate, vector))
        output.append(entry)
    return tuple(output)
