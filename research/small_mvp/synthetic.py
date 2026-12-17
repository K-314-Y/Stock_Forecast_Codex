"""Deterministic invented weekday data; not a JP exchange calendar or real prices."""

from __future__ import annotations

import csv
import io
import math
import random
from datetime import date, datetime, timedelta, timezone

from . import CONTRACT_VERSION
from .artifacts import immutable_bytes, immutable_json
from .data import BAR_FIELDS, EVENT_FIELDS, ContractError


def csv_content(fields, rows) -> bytes:
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=fields, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return stream.getvalue().encode("utf-8")


def generate(folder, *, sessions_count=220, tickers_count=10, seed=20261023) -> dict:
    if not 120 <= sessions_count <= 600 or not 10 <= tickers_count <= 20:
        raise ContractError("synthetic generation supports 120-600 sessions and 10-20 tickers")
    sessions, day = [], date(2024, 1, 4)
    while len(sessions) < sessions_count:
        if day.weekday() < 5:
            sessions.append(day.isoformat())
        day += timedelta(days=1)
    tickers = [f"{1000 + j:04d}0" for j in range(tickers_count)]
    rng = random.Random(seed)
    closes = {t: [650.0 + j * 110] for j, t in enumerate(tickers)}
    rows, events = [], []
    split_index = 95
    for i, session in enumerate(sessions):
        for j, ticker in enumerate(tickers):
            split = i == split_index and j == 2
            factor = 0.5 if split else 1.0
            history = closes[ticker]
            recent_return = history[-1] / history[-6] - 1 if len(history) >= 6 else 0
            opening = round(history[-1] * factor * (1 + rng.uniform(-0.002, 0.002)), 1)
            intraday = -0.16 * recent_return + 0.0015 * math.sin(i / 8 + j) + rng.uniform(-0.0008, 0.0008)
            closing = round(opening * (1 + intraday), 1)
            # Maintain a continuous *synthetic latent process* for generation only.
            # The exported features never read this internal generator state.
            if split:
                history[:] = [v * factor for v in history]
            history.append(closing)
            row = dict(zip(BAR_FIELDS, (session, ticker, f"{opening:.1f}",
                       f"{max(opening, closing) + 1:.1f}", f"{min(opening, closing) - 1:.1f}",
                       f"{closing:.1f}", str((100000 + rng.randrange(20000)) * (2 if j == 2 and i >= split_index else 1)),
                       "0.1", "0.5" if split else "1", "EVENT" if split else "NONE")))
            rows.append(row)
            if split:
                events.append(dict(zip(EVENT_FIELDS, (session, ticker, "0.5",
                              sessions[i - 1] + "T00:00:00+00:00", "SYNTHETIC_INDEPENDENT_EVENT_001"))))
    retrieved = datetime.combine(date.fromisoformat(sessions[-1]) + timedelta(days=1),
                                 datetime.min.time(), timezone.utc).isoformat()
    source = {
        "contract_version": CONTRACT_VERSION, "provider": "SYNTHETIC", "transfer_mode": "SYNTHETIC_LOCAL",
        "synthetic": True, "rights_verified": True, "rights_evidence": "INVENTED_FIXTURE_NO_MARKET_DATA",
        "price_basis": "RAW_AS_TRADED", "adjustment_basis": "EVENT_PREVIOUS_CLOSE_MULTIPLIER",
        "tick_size_basis": "EXPLICIT_PER_BAR", "retrieved_at": retrieved,
        "provider_data_through": sessions[-1], "available_at": None, "pit_verified": False,
        "universe_as_of": sessions[-1], "universe_evidence": "SYNTHETIC_CODES_NOT_LISTING_ASSERTIONS",
        "calendar_evidence": "SYNTHETIC_WEEKDAYS_NOT_EXCHANGE_CALENDAR",
        "split_coverage_evidence": "SYNTHETIC_GENERATOR_ALL_EVENTS", "universe": tickers, "sessions": sessions,
    }
    immutable_json(folder / "source.json", source)
    immutable_bytes(folder / "bars.csv", csv_content(BAR_FIELDS, rows))
    immutable_bytes(folder / "events.csv", csv_content(EVENT_FIELDS, events))
    return {"sessions": sessions_count, "tickers": tickers_count, "train_end": sessions[129],
            "validation_end": sessions[169]} if sessions_count >= 180 else {
                "sessions": sessions_count, "tickers": tickers_count,
                "train_end": sessions[89], "validation_end": sessions[99]}
