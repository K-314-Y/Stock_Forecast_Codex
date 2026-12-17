"""Resolve only requested logical inputs; failures are scoped to their consumers.

    fetch(target, context) is a trusted, already-authorized provider adapter.
    No provider is selected by a model and no network acquisition is automatic.
"""
import copy
from dataclasses import dataclass, field
from datetime import datetime, timezone
import math

from engine import minimal_trial as core


class GlobalStop(ValueError):
    """Only a proven common infrastructure failure belongs here."""


class CutoffReached(ValueError):
    pass


def utc(value):
    value = datetime.fromisoformat(value) if isinstance(value, str) else value
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError('INVALID_TIMESTAMP')
    return value.astimezone(timezone.utc)


@dataclass
class ResolutionContext:
    target_session: str
    previous_session: str
    started_at: datetime
    cutoff: datetime
    clock: object
    last_seen: datetime = field(init=False)

    def __post_init__(self):
        self.started_at, self.cutoff = utc(self.started_at), utc(self.cutoff)
        self.last_seen = self.started_at

    def now(self):
        try:
            current = utc(self.clock())
        except (TypeError, ValueError) as error:
            raise GlobalStop('SYSTEM_CLOCK_UNRELIABLE') from error
        if current < self.last_seen:
            raise GlobalStop('SYSTEM_CLOCK_ROLLBACK')
        self.last_seen = current
        return current

    def before_cutoff(self):
        current = self.now()
        if current >= self.cutoff:
            raise CutoffReached('FORWARD_CUTOFF_EXCEEDED')
        return current


@dataclass(frozen=True)
class InputValue:
    value: object
    session: str
    observed_at: str
    available_at: str
    source_hash: str
    reference: str
    source_hashes: dict = field(default_factory=dict)
    metadata: dict = field(default_factory=dict)


@dataclass(frozen=True)
class InputRoute:
    name: str
    provider: str
    fetch: object
    target_scoped: bool = True
    max_attempts: int = 1


def _finite(value):
    if value is None:
        raise ValueError('INPUT_MISSING')
    if isinstance(value, dict):
        for item in value.values():
            _finite(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _finite(item)
    elif isinstance(value, float) and not math.isfinite(value):
        raise ValueError('INPUT_NONFINITE')


def validate_input(concept, item, context):
    if not isinstance(item, InputValue):
        raise ValueError('INPUT_VALUE_REQUIRED')
    if item.session != context.previous_session:
        raise ValueError('INPUT_WRONG_SESSION')
    observed, available = utc(item.observed_at), utc(item.available_at)
    if not observed <= available <= context.now() or available >= context.cutoff:
        raise ValueError('INPUT_FUTURE_OR_UNAVAILABLE')
    if concept in ('JP_EQUITY_PRICE_FEATURES', 'JP_EQUITY_OHLC'):
        from zoneinfo import ZoneInfo
        session_close = utc(context.previous_session + 'T15:30:00+09:00')
        if (observed.astimezone(ZoneInfo('Asia/Tokyo')).date().isoformat() != context.previous_session
                or observed < session_close):
            raise ValueError('INPUT_PRICE_TIMESTAMP_WRONG_SESSION')
    from engine.parallel_data import hash_valid
    if not hash_valid(item.source_hash) or not item.reference:
        raise ValueError('INPUT_SOURCE_REFERENCE_REQUIRED')
    # The model consumes these features, never optional candidate/news fields.
    if concept == 'JP_EQUITY_PRICE_FEATURES':
        for name in core.REQUIRED_FEATURES:
            value = item.value[name]
            if name == 'MA_state':
                if value not in ('BULL', 'BEAR', 'NEUTRAL'):
                    raise ValueError('INPUT_PRICE_STATE_INVALID')
            elif (type(value) not in (int, float) or not math.isfinite(value)
                  or name in ('MA20', 'MA60', 'threshold') and value <= 0
                  or name == 'realized_vol_20d' and value < 0
                  or name in ('ret_1d', 'ret_5d', 'momentum_20d', 'momentum_60d') and value <= -1):
                raise ValueError('INPUT_PRICE_FEATURE_INVALID')
    elif concept != 'FROZEN_BASELINE_TABLES':
        _finite(item.value)
    if concept == 'JP_EQUITY_OHLC':
        o, h, l, c = (item.value[k] for k in ('open', 'high', 'low', 'close'))
        if (any(type(v) not in (int, float) for v in (o, h, l, c))
                or not 0 < l <= min(o, c) <= max(o, c) <= h):
            raise ValueError('INPUT_OHLC_CONTRADICTION')
    # Only immutable references actually used in this resolution are checked.
    for path, expected in item.source_hashes.items():
        if core.sha256(path) != expected:
            raise ValueError('INPUT_SOURCE_CHANGED')


class InputResolver:
    def __init__(self, routes, context):
        self.routes, self.context = routes, context
        self.cache, self.attempts = {}, []

    def resolve(self, concept, target):
        routes = self.routes.get(concept, ())
        scoped = not routes or routes[0].target_scoped
        key = concept, target if scoped else None
        if key in self.cache:
            return self.cache[key]
        failures = []
        for route in routes:
            if (route.target_scoped != scoped or not callable(route.fetch)
                    or type(route.max_attempts) is not int or not 1 <= route.max_attempts <= 3):
                raise ValueError('INPUT_ROUTE_CONFIGURATION_INVALID')
            for attempt in range(1, route.max_attempts + 1):
                self.context.before_cutoff()
                event = dict(input=concept, target=target if scoped else None,
                             route=route.name, provider=route.provider, attempt=attempt,
                             executed_at_utc=self.context.now().isoformat())
                try:
                    value = copy.deepcopy(route.fetch(target if scoped else None, self.context))
                    self.context.before_cutoff()
                    validate_input(concept, value, self.context)
                except (GlobalStop, CutoffReached):
                    event['status'] = 'CUTOFF_OR_CLOCK_STOP'
                    self.attempts.append(event)
                    raise
                except Exception as error:
                    # Provider exceptions can contain secrets/raw payloads. Keep
                    # only the class; validation failures have fixed code names.
                    event.update(status='UNAVAILABLE', reason=type(error).__name__)
                    failures.append(event)
                    self.attempts.append(event)
                    continue
                event['status'] = 'RESOLVED'
                self.attempts.append(event)
                result = dict(item=value, route=route.name, provider=route.provider,
                              target_scoped=scoped, attempts=copy.deepcopy(failures + [event]))
                self.cache[key] = result
                return result
        self.cache[key] = None
        return None
