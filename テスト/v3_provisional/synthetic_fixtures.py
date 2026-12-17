"""Deterministic invented OHLCV; weekday calendar is NOT a JPX calendar."""
from dataclasses import dataclass
from datetime import date, timedelta
import math

SYNTHETIC_ONLY = 'PROVISIONAL_SYNTHETIC_ONLY'


@dataclass(frozen=True)
class Bar:
    symbol: str
    session: date
    open: float
    high: float
    low: float
    close: float
    volume: int
    source: str = SYNTHETIC_ONLY


def synthetic_weekdays(start=date(2024, 8, 1), end=date(2026, 3, 31)):
    """Fictional sessions: weekends skipped, holidays deliberately ignored."""
    days = []
    while start <= end:
        if start.weekday() < 5:
            days.append(start)
        start += timedelta(days=1)
    return days


def make_bars():
    result = []
    for i, day in enumerate(synthetic_weekdays()):
        for n in range(1, 11):
            base = 400 + n * 100
            if n == 10:
                base = 2100
            if n == 8 and day >= date(2025, 8, 1):
                base = 1650  # Crosses 1500 during the period.
            close = round(base + 12 * math.sin(i * .17 + n), 2)
            opening = round(close + 5 * math.sin(i * .31 + n), 2)
            if n == 1 and day == date(2025, 12, 1):
                opening = 1800.0  # Funding rejection, not split evidence.
            high, low = max(opening, close) + 8, min(opening, close) - 8
            if n == 2 and day == date(2025, 12, 2):
                opening = high = low = close
            volume = 0 if n == 3 and day == date(2025, 12, 3) else 10000 + i
            result.append(Bar(f'SYN{n:03}', day, opening, high, low, close, volume))
    return result
