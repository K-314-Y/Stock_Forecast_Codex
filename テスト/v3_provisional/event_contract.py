"""Pure contracts for caller-supplied synthetic events; no storage or model hooks.

Intervals are [start, end); timestamp cutoffs are inclusive. Mapping validity is
evaluated at the prediction lock, using only mappings observed by that lock.
One call selects one explicitly scoped event. No event counts are exposed and an
empty event input never establishes absence. Rights/PIT flags are assertions by
the synthetic caller, not evidence collection or authorization for real data.
"""

from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Iterable


CONFIRMED = "private_research_confirmed"
KINDS = frozenset({"earnings_schedule", "earnings_release", "guidance_revision",
                   "buyback", "corporate_action", "other"})
STATES = frozenset({"cancelled", "revised", "scheduled", "released"})


def _time(value, optional=False):
    """Accept explicit ISO offsets or fixed-offset datetimes, never local zones."""
    if value is None and optional:
        return None
    try:
        if isinstance(value, str):
            value = datetime.fromisoformat(value)
        if (type(value) is not datetime or
                not isinstance(value.tzinfo, timezone) or value.fold != 0 or
                value.utcoffset() is None):
            raise ValueError
        return value.astimezone(timezone.utc)
    except (ValueError, TypeError, OverflowError):
        raise ValueError("INVALID_TIMESTAMP") from None


def _ids(*values):
    if any(type(v) is not str or not v.strip() for v in values):
        raise ValueError("INVALID_IDENTIFIER")


def _times(obj, names, optional=False):
    for name in names:
        object.__setattr__(obj, name, _time(getattr(obj, name), optional))


def _flags(obj):
    if type(obj.verified_pit) is not bool or type(obj.rights_class) is not str:
        raise ValueError("INVALID_FLAGS")


@dataclass(frozen=True)
class LockContext:
    lock_at: datetime
    event_id: str
    issuer_id: str
    source_id: str
    kind: str
    symbol: str

    def __post_init__(self):
        _times(self, ("lock_at",))
        _ids(self.event_id, self.issuer_id, self.source_id, self.kind, self.symbol)
        if self.kind not in KINDS:
            raise ValueError("INVALID_KIND")


@dataclass(frozen=True)
class EventVersion:
    event_id: str
    revision_id: str
    version: int
    issuer_id: str
    source_id: str
    kind: str
    state: str
    mapping_version_id: str
    published_at: datetime | None
    first_seen_at: datetime | None
    available_at: datetime | None
    rights_class: str = "unverified"
    verified_pit: bool = False
    scheduled_for: date | datetime | None = None

    def __post_init__(self):
        _ids(self.event_id, self.revision_id, self.issuer_id, self.source_id,
             self.kind, self.state, self.mapping_version_id)
        if type(self.version) is not int or self.version < 1:
            raise ValueError("INVALID_VERSION")
        if self.kind not in KINDS or self.state not in STATES:
            raise ValueError("INVALID_EVENT")
        _times(self, ("published_at", "first_seen_at", "available_at"), True)
        _flags(self)
        if self.scheduled_for is not None and type(self.scheduled_for) is not date:
            object.__setattr__(self, "scheduled_for", _time(self.scheduled_for))

    @property
    def is_actual_release(self):
        return self.kind == "earnings_release" and self.state in {"released", "revised"}


@dataclass(frozen=True)
class IssuerMappingVersion:
    mapping_version_id: str
    issuer_id: str
    symbol: str
    valid_from: datetime
    valid_until: datetime | None
    observed_at: datetime | None
    rights_class: str = "unverified"
    verified_pit: bool = False

    def __post_init__(self):
        _ids(self.mapping_version_id, self.issuer_id, self.symbol)
        _times(self, ("valid_from",))
        _times(self, ("valid_until", "observed_at"), True)
        _flags(self)
        if self.valid_until is not None and self.valid_until <= self.valid_from:
            raise ValueError("INVALID_INTERVAL")


@dataclass(frozen=True)
class CoverageWindow:
    source_id: str
    issuer_id: str
    kind: str
    window_start: datetime
    window_end: datetime
    checked_at: datetime | None
    status: str
    rights_class: str = "unverified"
    verified_pit: bool = False

    def __post_init__(self):
        _ids(self.source_id, self.issuer_id, self.kind)
        _times(self, ("window_start", "window_end"))
        _times(self, ("checked_at",), True)
        _flags(self)
        if self.window_end <= self.window_start:
            raise ValueError("INVALID_INTERVAL")
        if type(self.status) is not str or self.kind not in KINDS or self.status not in {
                "verified_empty", "observed", "unknown", "unavailable"}:
            raise ValueError("INVALID_COVERAGE")


@dataclass(frozen=True)
class Decision:
    status: str
    reason: str
    chosen: EventVersion | None = None


@dataclass(frozen=True)
class CoverageDecision:
    status: str
    reason: str


def _input(values, cls):
    # Never interpret strings, paths or nested containers as data sources.
    if type(values) not in (tuple, list) or any(type(v) is not cls for v in values):
        raise ValueError("INVALID_INPUT")
    return tuple(values)


def _future(times, lock_at):
    return any(t is not None and t > lock_at for t in times)


def select_visible_revision(versions, lock, mapping):
    """Return the latest knowable edition, or a fixed non-disclosing reason.

    Explicitly future editions are excluded before consistency checks. An edition
    with missing evidence and no explicit future timestamp prevents fallback to
    an older edition. Contradictory duplicates fail closed within the as-of set.
    Cancellation is a visible edition, not proof of source-wide absence.
    """
    if type(lock) is not LockContext:
        raise ValueError("INVALID_INPUT")
    versions = _input(versions, EventVersion)
    mappings = _input(mapping, IssuerMappingVersion)
    candidates = []
    for v in versions:
        if v.event_id != lock.event_id:
            continue
        times = (v.published_at, v.first_seen_at, v.available_at)
        if _future(times, lock.lock_at):
            continue
        if (v.issuer_id, v.source_id, v.kind) != (lock.issuer_id, lock.source_id, lock.kind):
            return Decision("BLOCKED", "EVENT_SCOPE_CONFLICT")
        candidates.append(v)
    if not candidates:
        return Decision("UNKNOWN", "NO_VISIBLE_EDITION")
    editions = {}
    ranks = {}
    for v in candidates:
        if ((v.revision_id in editions and editions[v.revision_id] != v) or
                (v.version in ranks and ranks[v.version] != v.revision_id)):
            return Decision("BLOCKED", "REVISION_CONFLICT")
        editions[v.revision_id] = v
        ranks[v.version] = v.revision_id
    ordered = sorted(editions.values(), key=lambda v: v.version)
    previous = None
    for v in ordered:
        times = (v.published_at, v.first_seen_at, v.available_at)
        if None in times:
            return Decision("UNKNOWN", "MISSING_EDITION_TIMESTAMP")
        if not times[0] <= times[1] <= times[2]:
            return Decision("BLOCKED", "INVALID_EDITION_CHRONOLOGY")
        if previous is not None and any(a > b for a, b in zip(previous, times)):
            return Decision("BLOCKED", "INVALID_REVISION_CHRONOLOGY")
        previous = times
    chosen = ordered[-1]
    if chosen.rights_class != CONFIRMED:
        return Decision("BLOCKED", "RIGHTS_UNCONFIRMED")
    if not chosen.verified_pit:
        return Decision("UNKNOWN", "PIT_UNVERIFIED")
    active = [m for m in mappings if m.issuer_id == lock.issuer_id
              and (m.observed_at is None or m.observed_at <= lock.lock_at)
              and m.valid_from <= lock.lock_at
              and (m.valid_until is None or lock.lock_at < m.valid_until)]
    by_id = {}
    for m in active:
        if m.mapping_version_id in by_id and by_id[m.mapping_version_id] != m:
            return Decision("BLOCKED", "MAPPING_CONFLICT")
        by_id[m.mapping_version_id] = m
    if len({m.symbol for m in active}) > 1:
        return Decision("BLOCKED", "AMBIGUOUS_MAPPING")
    m = by_id.get(chosen.mapping_version_id)
    if m is None or m.observed_at is None:
        return Decision("UNKNOWN", "MAPPING_UNAVAILABLE")
    if m.symbol != lock.symbol:
        return Decision("BLOCKED", "MAPPING_MISMATCH")
    if m.rights_class != CONFIRMED:
        return Decision("BLOCKED", "MAPPING_RIGHTS_UNCONFIRMED")
    if not m.verified_pit:
        return Decision("UNKNOWN", "MAPPING_PIT_UNVERIFIED")
    return Decision("ELIGIBLE", "VISIBLE_EDITION", chosen)


def decide_coverage(windows, source, issuer, kind, window_start, window_end, lock):
    """Require one complete scoped window; never infer coverage from events.

    Conflicting overlapping evidence as of the cutoff yields unknown. Checking
    must finish after the covered interval. Adjacent partial windows are not
    silently stitched together. A lock can be a LockContext or explicit offset.
    """
    windows = _input(windows, CoverageWindow)
    _ids(source, issuer, kind)
    if kind not in KINDS:
        raise ValueError("INVALID_KIND")
    start, end = _time(window_start), _time(window_end)
    cutoff = lock.lock_at if type(lock) is LockContext else _time(lock)
    if start >= end:
        raise ValueError("INVALID_INTERVAL")
    relevant = [w for w in windows
                if (w.source_id, w.issuer_id, w.kind) == (source, issuer, kind)
                and w.window_start < end and start < w.window_end
                and (w.checked_at is None or w.checked_at <= cutoff)]
    if not relevant or end > cutoff:
        return CoverageDecision("unknown", "COVERAGE_UNAVAILABLE")
    if any(w.checked_at is None or w.checked_at < w.window_end or
           w.rights_class != CONFIRMED or not w.verified_pit or
           w.status in {"unknown", "unavailable"} for w in relevant):
        return CoverageDecision("unknown", "COVERAGE_UNVERIFIED")
    if len({w.status for w in relevant}) != 1:
        return CoverageDecision("unknown", "COVERAGE_CONFLICT")
    if not any(w.window_start <= start and end <= w.window_end for w in relevant):
        return CoverageDecision("unknown", "INCOMPLETE_COVERAGE")
    return CoverageDecision(relevant[0].status, "VERIFIED_COVERAGE")


def next_business_day(day: date, trading_calendar: Iterable[date]) -> date:
    """Use only an explicitly injected, strictly increasing synthetic calendar."""
    if type(day) is not date or type(trading_calendar) not in (tuple, list):
        raise ValueError("INVALID_CALENDAR")
    days = tuple(trading_calendar)
    if (any(type(d) is not date for d in days) or
            any(a >= b for a, b in zip(days, days[1:]))):
        raise ValueError("INVALID_CALENDAR")
    for candidate in days:
        if candidate > day:
            return candidate
    raise ValueError("CALENDAR_EXHAUSTED")


def select_actionable_revision(versions, lock, mappings, coverage_windows, window_start):
    """Full fail-closed decision for a synthetic event at a fixed model lock.

    The visibility-only select_visible_revision() is NOT trading approval.
    Actionability additionally requires verified, source-scoped continuous
    observation through the lock and no as-of-known access outage at the lock.
    Caller-supplied assertions are NOT independent historical PIT evidence.
    """
    if type(lock) is not LockContext:
        raise ValueError("INVALID_INPUT")
    windows = _input(coverage_windows, CoverageWindow)
    start = _time(window_start)
    if start >= lock.lock_at:
        raise ValueError("INVALID_INTERVAL")
    decision = select_visible_revision(versions, lock, mappings)
    if decision.status != "ELIGIBLE":
        return decision
    for w in windows:
        if ((w.source_id, w.issuer_id, w.kind) ==
                (lock.source_id, lock.issuer_id, lock.kind)
                and w.status in {"unavailable", "unknown"}
                and w.window_start <= lock.lock_at < w.window_end
                and w.checked_at is not None and w.checked_at <= lock.lock_at):
            return Decision("UNKNOWN", "LOCK_ACCESS_UNVERIFIED")
    evidence = decide_coverage(
        windows, lock.source_id, lock.issuer_id, lock.kind,
        start, lock.lock_at, lock)
    if evidence.status == "unknown":
        return Decision("UNKNOWN", "COVERAGE_UNVERIFIED")
    if evidence.status == "verified_empty":
        return Decision("BLOCKED", "EVENT_COVERAGE_CONFLICT")
    if evidence.status != "observed":
        return Decision("UNKNOWN", "COVERAGE_UNVERIFIED")
    return decision
