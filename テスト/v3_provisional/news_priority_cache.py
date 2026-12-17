"""Metadata priority and exact RAM classification cache; no disk or API IO."""
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import math
from news_source_gate import (SourceCandidate, Rights, aware, lock_window, gate,
                              identifier, digest_value)

MATERIAL_CATEGORIES = frozenset(("earnings_release", "guidance_revision", "buyback",
                                "corporate_action", "material_disclosure"))
ORDINARY_CATEGORIES = frozenset(("ordinary", "macro", "routine"))


@dataclass(frozen=True)
class Priority:
    route: str
    reasons: tuple
    material_priority: bool
    auxiliary_similarity: float | None = None


def prioritize(candidate, *, lock_at, required_sources, coverage,
               near_duplicate=False, auxiliary_similarity=None):
    if type(near_duplicate) is not bool:
        raise ValueError("BOOLEAN_DUPLICATE_FLAG_REQUIRED")
    if auxiliary_similarity is not None and (type(auxiliary_similarity) not in (int, float)
            or not math.isfinite(auxiliary_similarity) or not -1 <= auxiliary_similarity <= 1):
        raise ValueError("INVALID_AUXILIARY_SCORE")
    decision = gate(candidate, lock_at=lock_at, required_sources=required_sources, coverage=coverage)
    material = candidate.material_disclosure or candidate.category in MATERIAL_CATEGORIES
    if decision.status != "VERIFIED_OK":
        return Priority("HOLD", decision.reasons, material, auxiliary_similarity)
    if material:
        return Priority("PRIORITY", ("MATERIAL_METADATA",) + (("CLUSTER_REVIEW",) if near_duplicate else ()), True, auxiliary_similarity)
    if near_duplicate:
        return Priority("REVIEW", ("CLUSTER_REVIEW",), False, auxiliary_similarity)
    return Priority("WATCH" if candidate.category in ORDINARY_CATEGORIES else "REVIEW",
                    ("ORDINARY_METADATA" if candidate.category in ORDINARY_CATEGORIES else "UNKNOWN_CATEGORY",),
                    False, auxiliary_similarity)


def question_digest(questions):
    """Questions are a frozen ordered tuple of (name, instruction) pairs."""
    if (type(questions) is not tuple or not questions or
            any(type(p) is not tuple or len(p) != 2 or any(type(s) is not str or not s.strip() for s in p) for p in questions)
            or len({p[0] for p in questions}) != len(questions)):
        raise ValueError("FROZEN_QUESTIONS_REQUIRED")
    return hashlib.sha256(json.dumps(questions, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class CacheKey:
    source_id: str
    event_id: str
    edition_id: str
    issuer_id: str
    digest: str
    model: str
    question_hash: str
    question_version: str
    rights: Rights
    asof: datetime
    provenance_hash: str

    def __post_init__(self):
        for prefix, value in (("SRC", self.source_id), ("NEWS", self.event_id),
                              ("REV", self.edition_id), ("ISSUER", self.issuer_id)):
            identifier(value, prefix)
        for v in (self.digest, self.question_hash, self.provenance_hash):
            digest_value(v)
        if type(self.rights) is not Rights:
            raise ValueError("TYPED_RIGHTS_REQUIRED")
        lock_window(self.asof)
        for v in (self.model, self.question_version):
            if type(v) is not str or not v.strip() or len(v) > 128:
                raise ValueError("VERSION_REQUIRED")


def cache_key(candidate, issuer_id, *, model, questions, question_version,
              lock_at, required_sources, coverage):
    decision = gate(candidate, lock_at=lock_at, required_sources=required_sources,
                    coverage=coverage, require_external=True)
    if decision.status != "VERIFIED_OK" or issuer_id not in candidate.issuer_ids:
        raise ValueError("CACHE_GATE_REJECTED")
    # Metadata evidence changes invalidate reuse even at the same as-of.
    provenance = tuple(aware(t).isoformat() for t in (candidate.published_at, candidate.seen_at,
                       candidate.available_at, candidate.recorded_at, candidate.mapping_known_at,
                       candidate.pit_verified_at)) + (candidate.pit_edition_id, candidate.issuer_ids, candidate.category, candidate.material_disclosure)
    evidence = hashlib.sha256(json.dumps(provenance).encode()).hexdigest()
    return CacheKey(candidate.source_id, candidate.event_id, candidate.edition_id,
                    issuer_id, candidate.digest, model, question_digest(questions),
                    question_version, candidate.rights, aware(lock_at), evidence)


@dataclass(frozen=True)
class Classification:
    route: str
    category: str
    model: str
    question_hash: str
    question_version: str

    def __post_init__(self):
        if self.route not in ("PRIORITY", "REVIEW", "WATCH") or self.category not in MATERIAL_CATEGORIES | ORDINARY_CATEGORIES | {"unknown"}:
            raise ValueError("INVALID_CLASSIFICATION")
        digest_value(self.question_hash)
        if any(type(v) is not str or not v.strip() or len(v) > 128 for v in (self.model, self.question_version)):
            raise ValueError("VERSION_REQUIRED")


class ExactClassificationCache:
    """Explicit immutable keys/results only. No text, similarity lookup, or persistence.

    Call cache_key on each request to revalidate current metadata/coverage. The
    cache itself is not an authorization boundary and never sends a request.
    """
    def __init__(self):
        self._entries = {}

    def put(self, key, value):
        if type(key) is not CacheKey or type(value) is not Classification:
            raise ValueError("TYPED_CACHE_ENTRY_REQUIRED")
        if (key.model, key.question_hash, key.question_version) != (value.model, value.question_hash, value.question_version):
            raise ValueError("PROVIDER_OR_QUESTION_DRIFT")
        self._entries[key] = value

    def get(self, key):
        if type(key) is not CacheKey:
            raise ValueError("TYPED_CACHE_KEY_REQUIRED")
        return self._entries.get(key)

    def clear(self):
        self._entries.clear()

    def __len__(self):
        return len(self._entries)
