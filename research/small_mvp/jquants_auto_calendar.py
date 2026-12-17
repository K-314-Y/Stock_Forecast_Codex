from __future__ import annotations

from datetime import date, datetime, timedelta
import re
from typing import Any

CALENDAR_ENDPOINT = "https://api.jquants.com/v2/markets/calendar"
CALENDAR_SOURCE = "https://jpx-jquants.com/ja/spec/mkt-cal"
VALID_HOL_DIVS = frozenset({"0", "1", "2", "3"})
TRADING_HOL_DIVS = frozenset({"1", "2"})
MAX_PAGES = 100
MAX_PAGINATION_KEY_LENGTH = 1024

_ISO_DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_SHA256_HEX_RE = re.compile(r"[0-9a-f]{64}")


class CalendarError(ValueError):
    """Fixed-message validation error for J-Quants calendar fetching."""


def _is_strict_date(value: Any) -> bool:
    return isinstance(value, date) and not isinstance(value, datetime)


def _is_aware_datetime(value: Any) -> bool:
    return (
        isinstance(value, datetime)
        and value.tzinfo is not None
        and value.utcoffset() is not None
    )


def _parse_aware_datetime(value: Any) -> datetime:
    if (
        not isinstance(value, str)
        or not value
        or ("T" not in value and "t" not in value and " " not in value)
    ):
        raise CalendarError("invalid receipt retrieved_at")
    normalized = f"{value[:-1]}+00:00" if value.endswith(("Z", "z")) else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        raise CalendarError("invalid receipt retrieved_at") from None
    if not _is_aware_datetime(parsed):
        raise CalendarError("receipt retrieved_at must be timezone-aware")
    return parsed


def _parse_iso_date(value: Any) -> date:
    if not isinstance(value, str) or _ISO_DATE_RE.fullmatch(value) is None:
        raise CalendarError("invalid calendar date format")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise CalendarError("invalid calendar date value") from None


def _validate_receipt(
    receipt: Any, now: datetime, page: int
) -> tuple[datetime, dict[str, Any]]:
    if not isinstance(receipt, dict):
        raise CalendarError("invalid page receipt")
    retrieved_at = _parse_aware_datetime(receipt.get("retrieved_at"))
    if retrieved_at > now:
        raise CalendarError("receipt retrieved_at is in the future")
    body_sha256 = receipt.get("response_body_sha256")
    if (
        not isinstance(body_sha256, str)
        or _SHA256_HEX_RE.fullmatch(body_sha256) is None
    ):
        raise CalendarError("invalid receipt response_body_sha256")
    body_bytes = receipt.get("response_body_bytes")
    if isinstance(body_bytes, bool) or not isinstance(body_bytes, int) or body_bytes < 0:
        raise CalendarError("invalid receipt response_body_bytes")
    return retrieved_at, {
        "page": page,
        "retrieved_at": retrieved_at.isoformat(),
        "response_body_sha256": body_sha256,
        "response_body_bytes": body_bytes,
    }


def _validate_pagination_key(value: Any) -> str:
    if (
        not isinstance(value, str)
        or not (1 <= len(value) <= MAX_PAGINATION_KEY_LENGTH)
        or value.strip() != value
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
    ):
        raise CalendarError("invalid pagination key")
    return value


def fetch_calendar(
    client: Any, start: date, end: date, now: datetime, *, clock=None
) -> dict[str, Any]:
    if not _is_strict_date(start) or not _is_strict_date(end):
        raise CalendarError("invalid calendar date range")
    if start > end:
        raise CalendarError("calendar start date exceeds end date")
    if not _is_aware_datetime(now):
        raise CalendarError("now must be timezone-aware datetime")
    page_fn = getattr(client, "_page", None)
    if not callable(page_fn):
        raise CalendarError("invalid calendar client")

    expected_days = (end - start).days + 1
    from_str = start.isoformat()
    to_str = end.isoformat()
    days_by_date: dict[date, str] = {}
    page_receipts: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    pagination_key: str | None = None
    max_retrieved_at: datetime | None = None
    total_rows = 0

    for page_num in range(1, MAX_PAGES + 1):
        params: dict[str, str] = {"from": from_str, "to": to_str}
        if pagination_key is not None:
            params["pagination_key"] = pagination_key

        page_result = page_fn(params, endpoint=CALENDAR_ENDPOINT)
        if not isinstance(page_result, tuple) or len(page_result) != 2:
            raise CalendarError("invalid page response")
        payload, receipt = page_result

        retrieved_at, normalized_receipt = _validate_receipt(receipt, clock() if clock is not None else now, page_num)
        page_receipts.append(normalized_receipt)
        if max_retrieved_at is None or retrieved_at > max_retrieved_at:
            max_retrieved_at = retrieved_at

        if not isinstance(payload, dict):
            raise CalendarError("invalid calendar payload")
        rows = payload.get("data")
        if not isinstance(rows, list):
            raise CalendarError("invalid calendar data list")

        total_rows += len(rows)
        if total_rows > expected_days:
            raise CalendarError("calendar row count exceeds date range")

        for row in rows:
            if not isinstance(row, dict):
                raise CalendarError("invalid calendar row")
            parsed_date = _parse_iso_date(row.get("Date"))
            if parsed_date < start or parsed_date > end:
                raise CalendarError("calendar date out of range")
            if parsed_date in days_by_date:
                raise CalendarError("duplicate calendar date")
            hol_div = row.get("HolDiv")
            if not isinstance(hol_div, str) or hol_div not in VALID_HOL_DIVS:
                raise CalendarError("invalid calendar HolDiv")
            days_by_date[parsed_date] = hol_div

        raw_next_key = payload.get("pagination_key")
        if raw_next_key is None:
            break
        next_key = _validate_pagination_key(raw_next_key)
        if next_key in seen_keys:
            raise CalendarError("duplicate pagination key")
        if page_num >= MAX_PAGES:
            raise CalendarError("pagination page limit exceeded")
        seen_keys.add(next_key)
        pagination_key = next_key

    if len(days_by_date) != expected_days or max_retrieved_at is None:
        raise CalendarError("missing calendar dates")

    days = [
        {"Date": day.isoformat(), "HolDiv": days_by_date[day]}
        for day in (start + timedelta(days=offset) for offset in range(expected_days))
    ]
    return {
        "from": from_str,
        "to": to_str,
        "source": CALENDAR_SOURCE,
        "retrieved_at": max_retrieved_at.isoformat(),
        "days": days,
        "page_receipts": page_receipts,
    }
