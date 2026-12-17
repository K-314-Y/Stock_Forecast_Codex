"""Synthetic-only fixed veto experiment, with caller assertions, not real proof.

No fitting, tuning, storage, live inputs, MSE comparison or causal estimation.
A remains the price-only selector. B sees only its frozen ticket's symbol/date.
Both paths close the one invented-cost lot the next session; no holdings persist.
"""
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
import math

from event_contract import (CONFIRMED, CoverageWindow, EventVersion,
                            IssuerMappingVersion, LockContext, _time,
                            decide_coverage, select_actionable_revision)
from pipeline_v3 import (INITIAL_CASH, LOT, Row, SESSIONS, VAL_START, VAL_END,
                         execute, select_candidate)
from synthetic_fixtures import Bar, SYNTHETIC_ONLY

REQUIRED_RISK_KINDS = frozenset({"earnings_release", "guidance_revision",
                                 "corporate_action", "buyback"})
JST = timezone(timedelta(hours=9))
SYMBOLS = frozenset(f"SYN{i:03}" for i in range(1, 11))
ALLOW = "ALLOW"
VETO_NEWS = "VETO_NEWS"
HOLD_COVERAGE_UNKNOWN = "HOLD_COVERAGE_UNKNOWN"
LAST_LABEL = date(2026, 3, 31)
_NEXT = dict(zip(SESSIONS, SESSIONS[1:]))


@dataclass(frozen=True)
class EventEvidence:
    """Immutable caller-supplied SYNTHETIC assertions; grants no authorization."""
    issuer_id: str
    symbol: str
    source_id: str
    kind: str
    event_id: str
    versions: tuple
    mappings: tuple
    coverage_windows: tuple
    asof: date
    window_start: datetime
    lock: LockContext

    def __post_init__(self):
        for value in (self.issuer_id, self.source_id, self.event_id):
            if type(value) is not str or not value.strip():
                raise ValueError("INVALID_SCOPE")
        if self.symbol not in SYMBOLS or self.kind not in REQUIRED_RISK_KINDS:
            raise ValueError("INVALID_SYNTHETIC_SCOPE")
        if type(self.asof) is not date or not VAL_START <= self.asof <= VAL_END:
            raise ValueError("VALIDATION_ONLY")
        if type(self.lock) is not LockContext:
            raise ValueError("INVALID_LOCK")
        expected = (self.event_id, self.issuer_id, self.source_id, self.kind, self.symbol)
        if expected != (self.lock.event_id, self.lock.issuer_id, self.lock.source_id,
                        self.lock.kind, self.lock.symbol):
            raise ValueError("LOCK_SCOPE_MISMATCH")
        local_lock = self.lock.lock_at.astimezone(JST)
        if local_lock.date() != self.asof or local_lock.time() != time(21):
            raise ValueError("LOCK_MUST_BE_2100_JST_ASOF")
        object.__setattr__(self, "window_start", _time(self.window_start))
        if self.window_start >= self.lock.lock_at:
            raise ValueError("INVALID_WINDOW")
        # Source surveillance must cover at least the complete post-close
        # window, not just a few seconds before the 21:00 research lock.
        earliest_required = datetime.combine(self.asof, time(15, 30), JST)
        if self.window_start > earliest_required.astimezone(timezone.utc):
            raise ValueError("INCOMPLETE_POST_CLOSE_OBSERVATION")
        for values, cls in ((self.versions, EventVersion),
                            (self.mappings, IssuerMappingVersion),
                            (self.coverage_windows, CoverageWindow)):
            if type(values) is not tuple or any(type(v) is not cls for v in values):
                raise ValueError("IMMUTABLE_SYNTHETIC_EVIDENCE_REQUIRED")
        for v in self.versions:
            if (v.event_id, v.issuer_id, v.source_id, v.kind) != expected[:4]:
                raise ValueError("EVENT_SCOPE_MISMATCH")
        if any((m.issuer_id, m.symbol) != (self.issuer_id, self.symbol)
               for m in self.mappings):
            raise ValueError("MAPPING_SCOPE_MISMATCH")
        if any((w.source_id, w.issuer_id, w.kind) !=
               (self.source_id, self.issuer_id, self.kind) for w in self.coverage_windows):
            raise ValueError("COVERAGE_SCOPE_MISMATCH")


@dataclass(frozen=True)
class EventDecision:
    status: str
    reasons: tuple


def _empty_mapping_known(e):
    # A mapping with unknown observation time may be a conflicting as-of
    # mapping. Never silently drop it and treat another version as proof.
    applicable = [m for m in e.mappings if m.valid_from <= e.lock.lock_at
                  and (m.valid_until is None or e.lock.lock_at < m.valid_until)]
    if any(m.observed_at is None for m in applicable):
        return False
    active = [m for m in applicable if m.observed_at <= e.lock.lock_at]
    return (len(active) == 1 and active[0].mapping_version_id != ""
            and active[0].rights_class == CONFIRMED
            and active[0].verified_pit)


def decide_event(symbol, asof, evidence):
    """Only symbol/date and PIT assertions enter B; no prices or future labels.

    Unknown in any required kind takes precedence over a veto in another kind.
    An empty collection is never no-news. Scheduled releases are not releases.
    """
    if symbol not in SYMBOLS or type(asof) is not date or not VAL_START <= asof <= VAL_END:
        raise ValueError("SYNTHETIC_VALIDATION_ONLY")
    if type(evidence) not in (tuple, list):
        raise ValueError("INVALID_EVIDENCE")
    scoped = {}
    for e in evidence:
        if type(e) is not EventEvidence:
            raise ValueError("INVALID_EVIDENCE")
        if e.symbol != symbol or e.asof != asof:
            return EventDecision(HOLD_COVERAGE_UNKNOWN, ("TICKET_SCOPE_MISMATCH",))
        if e.kind in scoped:
            return EventDecision(HOLD_COVERAGE_UNKNOWN, ("DUPLICATE_RISK_KIND",))
        scoped[e.kind] = e
    unknown, veto = [], []
    for kind in sorted(REQUIRED_RISK_KINDS):
        e = scoped.get(kind)
        if e is None:
            unknown.append((kind, "MISSING_RISK_KIND"))
            continue
        # The feed coverage interval is [post_close, 21:00), so a version
        # published/seen/available at exactly 21:00 belongs to the *next*
        # decision. The generic event-contract helper is inclusive; restrict
        # its input here to maintain one consistent exclusive boundary.
        asof_versions = tuple(v for v in e.versions
                              if not any(t is not None and t >= e.lock.lock_at
                                         for t in (v.published_at, v.first_seen_at,
                                                   v.available_at)))
        if asof_versions:
            if not _empty_mapping_known(e):
                unknown.append((kind, "MAPPING_UNVERIFIED"))
                continue
            result = select_actionable_revision(asof_versions, e.lock, e.mappings,
                                                e.coverage_windows, e.window_start)
            if result.status != "ELIGIBLE":
                unknown.append((kind, result.reason))
            elif result.chosen.state == "scheduled":
                unknown.append((kind, "SCHEDULE_IS_NOT_CONFIRMED_EVENT"))
            else:
                veto.append((kind, "CANCELLED_EVENT_CONSERVATIVE_VETO"
                             if result.chosen.state == "cancelled" else "VISIBLE_MATERIAL_EVENT"))
        else:
            outage = any(w.status in {"unknown", "unavailable"}
                         and w.window_start <= e.lock.lock_at < w.window_end
                         and w.checked_at is not None and w.checked_at <= e.lock.lock_at
                         for w in e.coverage_windows)
            coverage = decide_coverage(e.coverage_windows, e.source_id, e.issuer_id,
                                       kind, e.window_start, e.lock.lock_at, e.lock)
            if outage or coverage.status != "verified_empty" or not _empty_mapping_known(e):
                unknown.append((kind, "NO_VERIFIED_EMPTY_COVERAGE_OR_MAPPING"))
    if unknown:
        return EventDecision(HOLD_COVERAGE_UNKNOWN, tuple(unknown))
    if veto:
        return EventDecision(VETO_NEWS, tuple(veto))
    return EventDecision(ALLOW, ("ALL_REQUIRED_KINDS_VERIFIED_EMPTY",))


def _validate_rows(rows):
    if type(rows) not in (list, tuple):
        raise ValueError("SYNTHETIC_ROWS_REQUIRED")
    seen = set()
    for r in rows:
        if type(r) is not Row or type(r.next_bar) is not Bar:
            raise ValueError("SYNTHETIC_ROW_TYPE_REQUIRED")
        b = r.next_bar
        if (b.source != SYNTHETIC_ONLY or r.symbol not in SYMBOLS or b.symbol != r.symbol
                or type(r.asof) is not date or type(r.label_day) is not date
                or type(b.session) is not date or not VAL_START <= r.asof <= VAL_END
                or r.label_day > LAST_LABEL or r.label_day != b.session
                or _NEXT.get(r.asof) != r.label_day):
            raise ValueError("SYNTHETIC_VALIDATION_ALIGNED_LABELS_ONLY")
        key = (r.asof, r.symbol)
        if key in seen:
            raise ValueError("DUPLICATE_ROW")
        seen.add(key)
        numbers = (r.previous_close, r.r_cc, r.r_oc, b.open, b.high, b.low, b.close)
        if (type(r.features) is not tuple or len(r.features) != 3
                or any(type(x) not in (int, float) or not math.isfinite(x)
                       for x in numbers + r.features)
                or min(r.previous_close, b.open, b.high, b.low, b.close) <= 0
                or b.low > min(b.open, b.close) or b.high < max(b.open, b.close)
                or type(b.volume) is not int or b.volume < 0):
            raise ValueError("INVALID_SYNTHETIC_ROW")


def _path():
    return dict(cash=INITIAL_CASH, trades=0, no_trade=0, reasons={},
                peak_cash=INITIAL_CASH, max_eod_drawdown_jpy=0.0,
                max_eod_drawdown_pct=0.0)


def _record(path, cash, status):
    path["cash"] = cash
    path["trades" if status == "FILLED" else "no_trade"] += 1
    path["reasons"][status] = path["reasons"].get(status, 0) + 1
    path["peak_cash"] = max(path["peak_cash"], cash)
    dd = path["peak_cash"] - cash
    path["max_eod_drawdown_jpy"] = max(path["max_eod_drawdown_jpy"], dd)
    path["max_eod_drawdown_pct"] = max(path["max_eod_drawdown_pct"], dd / path["peak_cash"])


def _opportunities():
    return dict(skips=0, a_filled=0, a_unfilled=0, flat=0,
                b_counterfactual_filled=0, b_counterfactual_unfillable=0,
                avoided_loss_count=0, avoided_loss_amount=0.0,
                missed_gain_count=0, missed_gain_amount=0.0)


def compare_price_vs_event(rows, score, evidence_by_day):
    """Paired descriptive synthetic accounting; never causal/predictive proof.

    evidence_by_day maps as-of dates to collections of EventEvidence for A's
    selected ticket only. Missing days hold. A chooses using A cash exactly once;
    B never ranks or substitutes, even when B has more available cash.
    """
    _validate_rows(rows)
    if type(evidence_by_day) is not dict:
        raise ValueError("EXPLICIT_SYNTHETIC_EVIDENCE_REQUIRED")
    days = {}
    for r in rows:
        days.setdefault(r.asof, []).append(r)
    for day, evidence in evidence_by_day.items():
        if type(day) is not date or day not in days or type(evidence) not in (tuple, list):
            raise ValueError("EVIDENCE_DAY_SCOPE_MISMATCH")
        if any(type(e) is not EventEvidence or e.asof != day for e in evidence):
            raise ValueError("INVALID_DAY_EVIDENCE")
    a, b = _path(), _path()
    news, unknown = _opportunities(), _opportunities()
    unknown.update(negative_a_outcome_count=0, negative_a_outcome_amount=0.0)
    paired, paired_counts = [], {}
    for day in sorted(days):
        def checked_score(features):
            value = score(features)
            if type(value) not in (int, float) or not math.isfinite(value):
                raise ValueError("NONFINITE_OR_INVALID_PRICE_SCORE")
            return value
        ticket = select_candidate(days[day], a["cash"], checked_score)
        decision = None
        a_cash, a_status, a_profit = a["cash"], "NO_CANDIDATE", 0.0
        b_cash, b_status, b_profit = b["cash"], "NO_CANDIDATE", 0.0
        b_shadow_status, b_shadow_profit = None, 0.0
        if ticket is not None:
            # Freeze the event decision before reading the next-session outcome.
            decision = decide_event(ticket.symbol, day, evidence_by_day.get(day, ()))
            a_cash, a_status, a_profit = execute(ticket, a["cash"])
            if decision.status == ALLOW:
                b_cash, b_status, b_profit = execute(ticket, b["cash"])
            else:
                b_status = decision.status
                metrics = news if b_status == VETO_NEWS else unknown
                metrics["skips"] += 1
                metrics["a_filled" if a_status == "FILLED" else "a_unfilled"] += 1
                # A realised trade is a *separate* baseline reference.
                # B's avoided loss / missed gain must use B's own cash balance.
                _, b_shadow_status, b_shadow_profit = execute(ticket, b["cash"])
                metrics["b_counterfactual_filled" if b_shadow_status == "FILLED"
                        else "b_counterfactual_unfillable"] += 1
                if metrics is unknown and a_status == "FILLED" and a_profit < 0:
                    unknown["negative_a_outcome_count"] += 1
                    unknown["negative_a_outcome_amount"] += -a_profit
                if b_shadow_status == "FILLED":
                    if b_shadow_profit < 0:
                        metrics["avoided_loss_count"] += 1
                        metrics["avoided_loss_amount"] += -b_shadow_profit
                    elif b_shadow_profit > 0:
                        metrics["missed_gain_count"] += 1
                        metrics["missed_gain_amount"] += b_shadow_profit
                    else:
                        metrics["flat"] += 1
        _record(a, a_cash, a_status)
        _record(b, b_cash, b_status)
        pair_key = (a_status, b_status)
        paired_counts[pair_key] = paired_counts.get(pair_key, 0) + 1
        paired.append(dict(asof=day, symbol=ticket.symbol if ticket else None,
                           lot=LOT if ticket else 0, decision=decision,
                           a_status=a_status, b_status=b_status,
                           a_profit=a_profit, b_profit=b_profit,
                           b_skipped_counterfactual_status=b_shadow_status,
                           b_skipped_counterfactual_profit=b_shadow_profit,
                           a_cash=a_cash, b_cash=b_cash, profit_delta=b_profit-a_profit))
    for path in (a, b):
        path["profit_before_tax"] = path["cash"] - INITIAL_CASH
    # Unknown outcomes are descriptive only, never credited as news avoidance.
    # Data-quality holds are NOT credited as news risk filtering.
    unknown["negative_b_counterfactual_count"] = unknown.pop("avoided_loss_count")
    unknown["negative_b_counterfactual_amount"] = unknown.pop("avoided_loss_amount")
    return dict(synthetic_only=True, holdout_untouched=True, rights_verified=False,
                pit_verified=False, forward_authorized=False, forward_eligible=False,
                authorization="TRAIN_NOT_AUTHORIZED", official=False,
                causal_effect_estimated=False, predictive_proof=False,
                interpretation="SYNTHETIC_DESCRIPTIVE_ONLY_NO_CAUSAL_OR_MSE_CLAIM",
                sessions=len(days), a=a, b=b, paired=tuple(paired),
                paired_counts=paired_counts, news_veto=news, coverage_hold=unknown,
                cash_delta=b["cash"]-a["cash"])
