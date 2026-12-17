"""Strict local input contract and causal, event-aware features. No I/O adapters."""

from __future__ import annotations

import csv
import hashlib
import json
import math
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from . import CONTRACT_VERSION

BAR_FIELDS = (
    "session_date", "ticker", "raw_open", "raw_high", "raw_low", "raw_close",
    "raw_volume", "tick_size", "adjustment_factor", "split_status",
)
EVENT_FIELDS = ("session_date", "ticker", "price_factor", "verified_at", "evidence_id")
SOURCE_FIELDS = {
    "contract_version", "provider", "transfer_mode", "synthetic", "rights_verified",
    "rights_evidence", "price_basis", "adjustment_basis", "tick_size_basis",
    "retrieved_at", "provider_data_through", "available_at", "pit_verified",
    "universe_as_of", "universe_evidence", "calendar_evidence", "split_coverage_evidence",
    "universe", "sessions",
}
FEATURE_NAMES = ("return_5", "return_20", "return_60", "volatility_20_over_60", "volume_ratio_20")
TICKER = re.compile(r"[0-9][0-9ACDFGHJKLMNPRSTUWXY][0-9][0-9ACDFGHJKLMNPRSTUWXY]0")
WARMUP = 70


class ContractError(ValueError):
    """Invalid or unverified local research input; never silently repair it."""


def iso_date(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ContractError("expected ISO date YYYY-MM-DD")
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise ContractError("invalid calendar date") from exc
    return value


def timestamp(value: str) -> datetime:
    if not isinstance(value, str) or "T" not in value:
        raise ContractError("expected timezone-aware ISO timestamp")
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ContractError("invalid timestamp") from exc
    if result.tzinfo is None or result.utcoffset() is None:
        raise ContractError("naive timestamp prohibited")
    return result.astimezone(timezone.utc)


def cutoff(session: str) -> datetime:
    # 15:30 JST. Only an explicit research information cutoff, not a publication claim.
    return datetime.combine(date.fromisoformat(session), time(6, 30), timezone.utc)


def canonical(value) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                       allow_nan=False) + "\n").encode("utf-8")


def digest(value) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


def read_json(path: Path):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ContractError("duplicate JSON key")
            result[key] = value
        return result

    def invalid_constant(_):
        raise ContractError("nonfinite JSON number")

    if path.is_symlink() or path.stat().st_size > 4 * 1024 * 1024:
        raise ContractError("unsafe or oversized JSON input")
    try:
        return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=pairs,
                          parse_constant=invalid_constant)
    except (ValueError, UnicodeError) as exc:
        raise ContractError("invalid JSON input") from exc


def number(value: str) -> Decimal | None:
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        result = Decimal(value)
    except InvalidOperation:
        return None
    # A finite bound also prevents malicious exponents/overflow in float features.
    return result if result.is_finite() and Decimal("1e-9") <= result <= Decimal("1e15") else None


@dataclass(frozen=True)
class Bar:
    session: str
    ticker: str
    open: Decimal | None
    high: Decimal | None
    low: Decimal | None
    close: Decimal | None
    volume: Decimal | None
    tick: Decimal | None
    factor: Decimal | None
    split_status: str

    @property
    def valid(self) -> bool:
        values = (self.open, self.high, self.low, self.close, self.volume, self.tick)
        return (all(v is not None for v in values)
                and self.low <= min(self.open, self.close) <= max(self.open, self.close) <= self.high)

    def record(self) -> dict:
        return dict(zip(BAR_FIELDS, (self.session, self.ticker,
                    *(str(v) if v is not None else None for v in
                      (self.open, self.high, self.low, self.close, self.volume, self.tick, self.factor)),
                    self.split_status)))


@dataclass(frozen=True)
class Event:
    session: str
    ticker: str
    factor: Decimal
    verified_at: datetime
    evidence_id: str

    def record(self) -> dict:
        return {"session_date": self.session, "ticker": self.ticker,
                "price_factor": str(self.factor), "verified_at": self.verified_at.isoformat(),
                "evidence_id": self.evidence_id}


def validate_source(source: dict) -> None:
    if not isinstance(source, dict) or set(source) != SOURCE_FIELDS:
        raise ContractError("source.json fields must exactly match the input contract")
    if source["contract_version"] != CONTRACT_VERSION:
        raise ContractError("unsupported input contract")
    for flag in ("synthetic", "rights_verified", "pit_verified"):
        if type(source[flag]) is not bool:
            raise ContractError("source flags must be JSON booleans")
    for field in SOURCE_FIELDS - {"synthetic", "rights_verified", "pit_verified", "available_at", "universe", "sessions"}:
        if not isinstance(source[field], str):
            raise ContractError("source metadata must be strings")
    if source["available_at"] is not None or source["pit_verified"]:
        raise ContractError("this increment cannot certify point-in-time availability")
    if (source["price_basis"] != "RAW_AS_TRADED"
            or source["adjustment_basis"] != "EVENT_PREVIOUS_CLOSE_MULTIPLIER"
            or source["tick_size_basis"] != "EXPLICIT_PER_BAR"):
        raise ContractError("unknown price/adjustment/tick basis")
    for key in ("rights_evidence", "universe_evidence", "calendar_evidence", "split_coverage_evidence"):
        if not isinstance(source[key], str) or not source[key].strip() or len(source[key]) > 256:
            raise ContractError("explicit local evidence references required")
    if not source["rights_verified"]:
        raise ContractError("unverified local storage/use rights")
    if source["synthetic"]:
        if (source["provider"], source["transfer_mode"]) != ("SYNTHETIC", "SYNTHETIC_LOCAL"):
            raise ContractError("synthetic source mismatch")
    elif (source["provider"], source["transfer_mode"]) not in {
        ("JQUANTS_FREE_LOCAL", "PERMITTED_LOCAL_TRANSFER"),
        ("RAKUTEN_LOCAL", "PERMITTED_LOCAL_TRANSFER"),
    }:
        raise ContractError("source route is not permitted for Linux local input")
    retrieved = timestamp(source["retrieved_at"])
    through = iso_date(source["provider_data_through"])
    if through > retrieved.date().isoformat():
        raise ContractError("data through date is later than retrieval")
    if iso_date(source["universe_as_of"]) > retrieved.date().isoformat():
        raise ContractError("universe evidence date is later than retrieval")
    universe = source["universe"]
    if (not isinstance(universe, list) or not 10 <= len(universe) <= 20
            or any(not isinstance(t, str) or not TICKER.fullmatch(t) for t in universe)
            or universe != sorted(set(universe))):
        raise ContractError("require 10-20 sorted unique explicit JP ordinary-share codes")
    sessions = source["sessions"]
    if not isinstance(sessions, list) or len(sessions) < WARMUP + 3:
        raise ContractError("explicit research session calendar required")
    for session in sessions:
        iso_date(session)
    if sessions != sorted(set(sessions)) or through not in sessions:
        raise ContractError("calendar must be ordered, unique, and include data-through date")


def csv_rows(path: Path, fields: tuple):
    if path.is_symlink() or path.stat().st_size > 32 * 1024 * 1024:
        raise ContractError("unsafe or oversized CSV input")
    with path.open(encoding="utf-8", newline="") as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames != list(fields):
            raise ContractError("CSV header/order differs from contract")
        for row in reader:
            if None in row or any(v is None or len(v) > 512 for v in row.values()):
                raise ContractError("ragged or oversized CSV row")
            yield row


@dataclass
class Dataset:
    source: dict
    bars: dict[tuple[str, str], Bar]
    events: dict[tuple[str, str], Event]
    input_hashes: dict[str, str]

    @property
    def sessions(self):
        return self.source["sessions"]

    @property
    def universe(self):
        return self.source["universe"]

    def event_ok(self, bar: Bar, as_of: str) -> bool:
        event = self.events.get((bar.session, bar.ticker))
        if bar.split_status == "NONE":
            return bar.factor == 1 and event is None
        return (bar.split_status == "EVENT" and event is not None and bar.factor == event.factor
                and event.verified_at <= cutoff(as_of))

    def history_hash(self, through: str) -> str:
        # Future OHLCV, future events and calendar extensions cannot affect a freeze/prediction.
        semantics = {k: v for k, v in self.source.items()
                     if k not in {"sessions", "provider_data_through", "retrieved_at"}}
        return digest({"source": semantics,
                       "sessions": [s for s in self.sessions if s <= through],
                       "bars": [b.record() for (s, _), b in sorted(self.bars.items()) if s <= through],
                       "events": [e.record() for (s, _), e in sorted(self.events.items())
                                  if s <= through and e.verified_at <= cutoff(through)]})

    def features(self, as_of: str, ticker: str) -> tuple[tuple[float, ...] | None, str]:
        index = self.sessions.index(as_of)
        if index < WARMUP - 1:
            return None, "WARMUP_70"
        window = [self.bars.get((s, ticker)) for s in self.sessions[index - WARMUP + 1:index + 1]]
        if any(b is None for b in window):
            return None, "MISSING_HISTORY"
        if any(not b.valid for b in window):
            return None, "INVALID_RAW_HISTORY"
        if any(not self.event_ok(b, as_of) for b in window):
            return None, "UNVERIFIED_SPLIT_OR_BASIS"
        # No adjusted-price vintage: normalize each consecutive return using only the
        # independently evidenced factor for that event, known by this as-of cutoff.
        returns = [float(b.close / (a.close * b.factor) - 1) for a, b in zip(window, window[1:])]
        if any(not math.isfinite(r) or r <= -1 or abs(r) > 10 for r in returns):
            return None, "INVALID_EVENT_NORMALIZED_RETURN"
        def compound(n):
            return math.prod(1 + r for r in returns[-n:]) - 1
        def vol(n):
            values = returns[-n:]
            mean = math.fsum(values) / n
            return math.sqrt(math.fsum((v - mean) ** 2 for v in values) / n)
        v60 = vol(60)
        if v60 <= 1e-12:
            return None, "ZERO_VOLATILITY_60"
        # Convert prior volumes to the as-of share basis using those same events.
        adjusted_volumes, multiplier = [], Decimal(1)
        for b in reversed(window[-21:]):
            adjusted_volumes.append(float(b.volume * multiplier))
            multiplier /= b.factor
        volume_ratio = adjusted_volumes[0] / (math.fsum(adjusted_volumes[1:]) / 20)
        values = (compound(5), compound(20), compound(60), vol(20) / v60, volume_ratio)
        if not all(math.isfinite(v) for v in values):
            return None, "NONFINITE_FEATURE"
        return values, "OK"


def load_dataset(folder: Path) -> Dataset:
    source_path, bars_path, events_path = (folder / n for n in ("source.json", "bars.csv", "events.csv"))
    source = read_json(source_path)
    validate_source(source)
    sessions, universe = set(source["sessions"]), set(source["universe"])
    bars, events = {}, {}
    previous = None
    for row in csv_rows(bars_path, BAR_FIELDS):
        session, ticker = iso_date(row["session_date"]), row["ticker"]
        key = session, ticker
        if (session not in sessions or ticker not in universe
                or session > source["provider_data_through"]):
            raise ContractError("bar outside declared calendar/universe/data coverage")
        if previous is not None and key <= previous:
            raise ContractError("bars must be unique and strictly ordered by session_date,ticker")
        previous = key
        if row["split_status"] not in {"NONE", "EVENT", "UNKNOWN"}:
            raise ContractError("unknown split_status enum")
        bars[key] = Bar(session, ticker, *(number(row[f]) for f in BAR_FIELDS[2:9]), row["split_status"])
    if not bars:
        raise ContractError("empty bars.csv")
    if events_path.exists():
        previous = None
        for row in csv_rows(events_path, EVENT_FIELDS):
            session, ticker = iso_date(row["session_date"]), row["ticker"]
            key = session, ticker
            if key not in bars or (previous is not None and key <= previous):
                raise ContractError("events must be ordered, unique, and reference existing bars")
            previous = key
            factor = number(row["price_factor"])
            if factor is None or factor == 1 or not row["evidence_id"].strip():
                raise ContractError("event requires a non-unit factor and independent evidence reference")
            verified = timestamp(row["verified_at"])
            if verified > timestamp(source["retrieved_at"]):
                raise ContractError("event verification is later than dataset retrieval")
            events[key] = Event(session, ticker, factor, verified, row["evidence_id"])
    hashes = {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
              for p in (source_path, bars_path, events_path) if p.exists()}
    return Dataset(source, bars, events, hashes)
