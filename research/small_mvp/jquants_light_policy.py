"""Offline Light rehearsal only. No configuration, journal, clock or client I/O."""
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import PurePosixPath
from stat import S_IMODE, S_ISREG

from .jquants_incremental_dataset import _parse_bar_row

JST = timezone(timedelta(hours=9))
DAY = timedelta(days=1)
BLOCK = 20


@dataclass(frozen=True)
class Contract:
    confirmed_on: date
    expires_on: date  # exclusive, JST
    confirmed: bool
    private_use: bool
    direct: bool
    exclusive: bool


def _local(now: datetime) -> datetime:
    if now.utcoffset() is None:
        raise ValueError("aware clock required")
    return now.astimezone(JST)


def check_contract(contract: Contract, now: datetime, *, metadata, owner_uid: int) -> None:
    """Check supplied lstat metadata only. Success never authorizes a request."""
    today = _local(now).date()
    if (not S_ISREG(metadata.st_mode) or S_IMODE(metadata.st_mode) not in (0o400, 0o600)
            or metadata.st_uid != owner_uid or metadata.st_nlink != 1):
        raise PermissionError("owner-only regular file required")
    if (not isinstance(contract, Contract)
            or type(contract.confirmed_on) is not date or type(contract.expires_on) is not date
            or not contract.confirmed_on <= today < contract.expires_on
            or any(flag is not True for flag in (
                contract.confirmed, contract.private_use, contract.direct, contract.exclusive))):
        raise PermissionError("Light contract unverified or expired")


@dataclass(frozen=True)
class Paths:
    raw: str
    catalog: str
    journal: str


def check_paths(light: Paths, free: Paths) -> None:
    """Lexical check only. A future opener must independently reject filesystem aliases."""
    seen = []
    for is_light, group in ((False, free), (True, light)):
        for name in (group.raw, group.catalog, group.journal):
            path = PurePosixPath(name)
            if (path.anchor != "/" or ".." in path.parts or "\x00" in name
                    or name != str(path) or path == PurePosixPath("/")):
                raise ValueError("canonical absolute path required")
            if is_light and any(
                path.is_relative_to(other) or other.is_relative_to(path) for other in seen
            ):
                raise ValueError("overlapping storage")
            seen.append(path)


@dataclass(frozen=True)
class Plan:
    chunks: tuple[tuple[date, date], ...]
    rpm: int
    profile: str = "LIGHT_OFFLINE_V1"


def plan(now: datetime, rpm: int = 4) -> Plan:
    if type(rpm) is not int or not 1 <= rpm <= 4:
        raise ValueError("rpm must be 1..4")
    local = _local(now)
    today = local.date()
    end = today - (1 if local.hour >= 6 else 2) * DAY
    while end.weekday() >= 5:  # synthetic calendar only
        end -= DAY
    return Plan(tuple(chunks(rolling_floor(today), end)), rpm)


def rolling_floor(today: date) -> date:
    # Round a Feb 29 anniversary up to March 1, then reserve two weeks.
    anniversary = today.replace(year=today.year - 5, day=1) + (today.day - 1) * DAY
    return anniversary + 14 * DAY


def chunks(start: date, end: date):
    while start <= end:
        stop = min(start + 729 * DAY, end)
        yield start, stop
        start = stop + DAY


def _sessions(days: tuple[date, ...]) -> None:
    if (any(type(d) is not date for d in days)
            or any(a >= b for a, b in zip(days, days[1:]))):
        raise ValueError("ordered unique sessions required")


def check_rows(rows, code: str, days: tuple[date, ...]) -> None:
    """One synthetic code, strict catalog schema, no repair or append."""
    _sessions(days)
    remaining = {d.isoformat() for d in days}
    if not remaining:
        raise ValueError("empty calendar")
    for row in rows:
        _parse_bar_row(row, expected_code=code, allowed_sessions=remaining)
        if row["AdjFactor"] != 1 or row["Vo"] <= 0:
            raise ValueError("adjustment or volume requires review")
        remaining.remove(row["Date"])
    if remaining:
        raise ValueError("missing sessions")


@dataclass(frozen=True)
class EvaluationPolicy:
    floor: date  # exclusive last Free label date, pinned independently of settings
    profile: str = "LIGHT_OFFLINE_V1"
    flags: tuple[str, ...] = ("PIT_UNVERIFIED", "NO_OFFICIAL_PROMOTION")

    def __post_init__(self):
        if (type(self.floor) is not date or self.profile != "LIGHT_OFFLINE_V1"
                or self.flags != ("PIT_UNVERIFIED", "NO_OFFICIAL_PROMOTION")):
            raise ValueError("invalid policy")


@dataclass(frozen=True)
class Sample:
    features: tuple[date, ...]
    prediction: date
    label_end: date


@dataclass(frozen=True)
class Split:
    early: tuple[Sample, ...]
    inner: tuple[Sample, ...]
    train: tuple[Sample, ...]
    outer: tuple[Sample, ...]


def split(days: tuple[date, ...], *, pinned: EvaluationPolicy, requested: EvaluationPolicy,
          free_label_end: date, previous_light_end: date | None = None) -> Split | None:
    """Complete exchange sessions only. None means HELD. No persisted state is read."""
    if (type(pinned) is not EvaluationPolicy or type(requested) is not EvaluationPolicy
            or requested != pinned
            or type(free_label_end) is not date or pinned.floor < free_label_end):
        raise ValueError("policy drift or Free overlap")
    floor = pinned.floor
    if previous_light_end is not None:
        if type(previous_light_end) is not date or previous_light_end <= floor:
            raise ValueError("invalid Light history")
        floor = previous_light_end
    _sessions(days)
    samples = tuple(Sample(tuple(days[i-BLOCK:i]), days[i], days[i+1])
                    for i in range(BLOCK, len(days)-1))
    unused = tuple(s for s in samples if s.prediction > floor)
    if len(unused) < BLOCK:
        return None
    outer = unused[-BLOCK:] if previous_light_end is None else unused[:BLOCK]
    train = tuple(s for s in samples if s.label_end < outer[0].prediction)
    if len(train) < BLOCK:
        return None
    inner = train[-BLOCK:]
    early = tuple(s for s in train if s.label_end < inner[0].prediction)
    return Split(early, inner, train, outer) if len(early) >= BLOCK else None
