"""Pure, bounded J-Quants v2 daily-page diagnostics; never a Forward snapshot.

Accept decoded synthetic JSON only. No credentials, clock, file or network I/O,
provider approval, calendar inference, adjusted-value fallback or split repair.
"""

import json
import math
import re
from datetime import date

MAX_PAGES = 64
MAX_PAGE_ROWS = 5000
MAX_ROWS = 10000
MAX_PAGE_BYTES = 4 * 1024 * 1024
MAX_TOTAL_BYTES = 16 * 1024 * 1024
MAX_STRING = 4096
MAX_NODES = 500000
_CODE = re.compile(r"[0-9A-Z]{4,5}", re.ASCII)
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", re.ASCII)
_RAW = {"O": "open", "H": "high", "L": "low", "C": "close",
        "Vo": "volume", "Va": "trading_value"}


class CandidateError(ValueError):
    """Structural rejection. Fixed reason only; never echo response contents."""


def _require(ok, reason):
    if not ok:
        raise CandidateError(reason)


def _day(value):
    _require(type(value) is str and _DATE.fullmatch(value) is not None,
             "INVALID_SESSION_DATE")
    try:
        date.fromisoformat(value)
    except ValueError:
        raise CandidateError("INVALID_SESSION_DATE") from None


def _token(value):
    _require(value is None or (type(value) is str and 0 < len(value) <= 1024),
             "INVALID_PAGINATION_KEY")


def _bounded_json(value, budget, depth=0):
    """Bound objects before encoding, including ignored/unknown native fields."""
    budget[0] -= 1
    _require(budget[0] >= 0 and depth <= 8, "INPUT_COMPLEXITY_LIMIT")
    kind = type(value)
    if kind is dict:
        _require(len(value) <= 64, "OBJECT_FIELD_LIMIT")
        for key, item in value.items():
            _require(type(key) is str and len(key) <= 128, "INVALID_JSON_KEY")
            _bounded_json(item, budget, depth + 1)
    elif kind is list:
        _require(len(value) <= MAX_PAGE_ROWS, "ARRAY_LIMIT")
        for item in value:
            _bounded_json(item, budget, depth + 1)
    elif kind is str:
        _require(len(value) <= MAX_STRING, "STRING_LIMIT")
    elif kind is int:
        _require(value.bit_length() <= 1024, "NUMBER_LIMIT")
    else:
        _require(value is None or kind in (float, bool), "NOT_DECODED_JSON")


def _encoded_size(value):
    # Each chunk is bounded by _bounded_json; never build the full encoded body.
    size = 0
    for chunk in json.JSONEncoder(ensure_ascii=True, separators=(",", ":")).iterencode(value):
        size += len(chunk)
        _require(size <= MAX_PAGE_BYTES, "PAGE_BYTE_LIMIT")
    return size


def _number(row, field, issues, *, positive=False):
    if field not in row:
        issues.append(field + "_MISSING")
        return None
    value = row[field]
    if value is None:
        issues.append(field + "_NULL")
        return None
    if type(value) not in (int, float):
        issues.append(field + "_INVALID_TYPE")
        return None
    try:
        finite = math.isfinite(value)
    except OverflowError:
        finite = False
    if not finite:
        issues.append(field + "_NON_FINITE")
        return None
    if value < 0 or (positive and value == 0):
        issues.append(field + "_NON_POSITIVE" if positive else field + "_NEGATIVE")
        return None
    return value


def _bar(row, session_date):
    _require(type(row) is dict, "ROW_OBJECT_REQUIRED")
    _require(type(row.get("Code")) is str and _CODE.fullmatch(row["Code"]) is not None,
             "INVALID_CODE")
    _require(row.get("Date") == session_date, "ROW_DATE_MISMATCH")
    issues = []
    bar = {name: _number(row, field, issues, positive=field in ("O", "H", "L", "C"))
           for field, name in _RAW.items()}
    prices = [bar[k] for k in ("open", "high", "low", "close")]
    valid_prices = all(v is not None for v in prices)
    if valid_prices:
        o, h, lo, c = prices
        if not lo <= min(o, c) <= max(o, c) <= h:
            issues.append("OHLC_ENVELOPE_INVALID")
            valid_prices = False
    volume, value = bar["volume"], bar["trading_value"]
    if volume == 0:
        issues.append("ZERO_VOLUME")
    if volume is not None and volume != int(volume):
        issues.append("VOLUME_UNIT_UNVERIFIED_FRACTIONAL")
    if volume == 0 and value not in (None, 0):
        issues.append("VALUE_WITH_ZERO_VOLUME")
    if valid_prices and volume is not None and volume > 0 and value is not None:
        # Diagnostic only: Va never replaces the Frozen Close*Volume proxy.
        average = value / volume
        if not bar["low"] * (1 - 1e-8) <= average <= bar["high"] * (1 + 1e-8):
            issues.append("TRADING_VALUE_OUTSIDE_RAW_RANGE")
    all_null = all(field in row and row[field] is None for field in ("O", "H", "L", "C"))
    trade_status = "UNKNOWN"
    if all_null and volume in (None, 0):
        trade_status = "UNCONFIRMED_NO_TRADE"
        issues.append("NO_TRADE_OR_HALT_NOT_PROVEN")
    elif not valid_prices:
        issues.append("RAW_PRICE_UNUSABLE")
    elif volume == 0:
        issues.append("PRICE_WITH_ZERO_VOLUME")
    factor = _number(row, "AdjFactor", issues, positive=True)
    if factor is not None and factor != 1:
        issues.append("NON_UNIT_NATIVE_FACTOR_REQUIRES_EVENT_EVIDENCE")
    exrt = row.get("ExRT")
    # Native ExRT semantics/effective date have not been independently verified.
    # Preserve an opaque scalar; do not turn it into split, dividend or halt flags.
    if "ExRT" not in row:
        issues.append("ExRT_MISSING")
    elif exrt is None:
        issues.append("ExRT_NULL")
    elif type(exrt) not in (str, int, float, bool) or (
            type(exrt) is float and not math.isfinite(exrt)):
        exrt = None
        issues.append("ExRT_INVALID_SCALAR")
    else:
        issues.append("ExRT_UNINTERPRETED")
    return {"ticker": row["Code"], "session_date": session_date, **bar,
            "adjustment_factor": factor, "ex_rights_native": exrt, "split": None,
            "halted": "UNKNOWN", "trade_status": trade_status,
            "raw_ohlcv_usable": valid_prices and volume is not None and volume > 0,
            "diagnostics": issues}


def normalize_daily_pages(session_date, pages):
    """Diagnose one date-query page chain and return an unverified CANDIDATE.

    pages is a list of {request_pagination_key: None|str, response: {data: [...],
    pagination_key?: str|None}}. The first request key must be None, subsequent
    keys must match the preceding response. Missing/null final key is a terminal
    provider claim, never independent proof that all listed securities arrived.
    Structural faults reject the entire call; numeric/missing-value faults are
    per-row diagnostics, with invalid scalars represented by None (never filled).
    Callers must reject duplicate JSON object keys before providing decoded data.
    """
    _day(session_date)  # Syntax only; does not certify an exchange session.
    _require(type(pages) is list and 0 < len(pages) <= MAX_PAGES, "PAGE_COUNT_LIMIT")
    total_rows = total_bytes = 0
    expected = None
    seen_keys, seen_rows = set(), set()
    bars = []
    budget = [MAX_NODES]
    for index, page in enumerate(pages):
        _require(type(page) is dict and set(page) == {"request_pagination_key", "response"},
                 "PAGE_ENVELOPE_INVALID")
        request_key, response = page["request_pagination_key"], page["response"]
        _token(request_key)
        _require(request_key == expected, "PAGE_KEY_MISSING_OR_MISMATCH")
        _require(request_key not in seen_keys, "DUPLICATE_OR_CYCLIC_PAGE")
        seen_keys.add(request_key)
        _require(type(response) is dict and "data" in response, "RESPONSE_DATA_REQUIRED")
        rows = response["data"]
        _require(type(rows) is list and len(rows) <= MAX_PAGE_ROWS, "PAGE_ROW_LIMIT")
        total_rows += len(rows)
        _require(total_rows <= MAX_ROWS, "TOTAL_ROW_LIMIT")
        _bounded_json(page, budget)
        total_bytes += _encoded_size(page)
        _require(total_bytes <= MAX_TOTAL_BYTES, "TOTAL_BYTE_LIMIT")
        next_key = response.get("pagination_key")
        _token(next_key)
        _require(next_key is None or next_key not in seen_keys, "DUPLICATE_OR_CYCLIC_PAGE")
        for row in rows:
            bar = _bar(row, session_date)
            identity = (bar["ticker"], bar["session_date"])
            _require(identity not in seen_rows, "DUPLICATE_CODE_DATE")
            seen_rows.add(identity)
            bars.append(bar)
        if index < len(pages) - 1:
            _require(next_key is not None, "PREMATURE_TERMINAL_PAGE")
        else:
            _require(next_key is None, "MISSING_CONTINUATION_PAGE")
        expected = next_key
    return {"schema_version": "jquants-v2-raw-daily-candidate-v1", "status": "CANDIDATE",
            "session_date": session_date, "page_count": len(pages), "row_count": total_rows,
            "pagination_status": "SUPPLIED_CHAIN_VALIDATED_TERMINAL_CLAIM_ONLY",
            "price_basis_verified": False, "volume_basis_verified": False,
            "pit_verified": False, "license_verified": False, "forward_eligible": False,
            "source_as_of": None, "available_at": None, "calendar": None,
            "point_in_time_universe": None, "universe_complete_verified": False,
            "bars": bars}
