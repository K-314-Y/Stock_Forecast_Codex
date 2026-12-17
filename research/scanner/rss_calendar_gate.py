"""合成日足専用の独立検査。既存 scanner / Frozen への接続・I/O はない。

calendar_sessions は呼び出し側が外部根拠から収集した対象70営業日の
昇順リストを渡す。曜日からの生成、末尾70行への切り詰め、補完はしない。
検査成功は渡された列との一致だけを意味し、calendar の真正性・完全性、
Raw / PIT / 利用権 / 本番適格性を保証しない。未来は実時計ではなく
expected_last_session（呼び出し側が指定する前営業日）より後と定義する。
"""

from datetime import date
from math import isfinite


_FIELDS = frozenset(("date", "open", "high", "low", "close", "volume"))
_COUNT_KEYS = (
    "row_count", "calendar_count", "invalid_date_count",
    "invalid_calendar_date_count", "duplicate_date_count",
    "duplicate_calendar_date_count", "date_order_error_count",
    "calendar_order_error_count", "missing_session_count",
    "unexpected_session_count", "future_row_count", "future_calendar_count",
    "invalid_ohlc_count", "inconsistent_ohlc_count", "invalid_volume_count",
    "zero_volume_count",
)


def _valid_date(value):
    if type(value) is not str or len(value) != 10:
        return False
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _positive_number(value):
    # bool・数値文字列・ユーザー定義型は受け付けない。巨大intもfloat化しない。
    return (type(value) is int and value > 0) or (
        type(value) is float and isfinite(value) and value > 0
    )


def evaluate_calendar_gate(
    rows: list[dict], calendar_sessions: list[str], expected_last_session: str
) -> dict:
    """固定語彙と件数のみを返す、入力非変更の純粋関数。

    各行のkeyは date/open/high/low/close/volume のみ（全必須）。
    OHLCは正の有限int/float、volumeは0以上のintのみ（bool/float不可）。
    不正schemaも例外ではなく INVALID_INPUT を返す。値の不正・比較不一致は
    FAIL、全検査成功は SYNTHETIC_CHECK_PASS。成功も運用許可ではない。
    duplicate は有効日付の余剰出現数、order は隣接する有効日付の逆転数、
    missing/unexpected は有効日付集合の差の要素数。他の件数は該当行数。
    最終日比較不能はFalse。schema不正時は取得可能な入力件数以外は0で、
    未検査を意味する。日付・OHLCV・未知key/値を出力・ログに含めない。
    """
    result = {
        "status": "INVALID_INPUT", "reason_codes": [],
        "counts": {key: 0 for key in _COUNT_KEYS},
        "last_date_matches": False, "calendar_last_date_matches": False,
        "dates_match_calendar": False,
        "forward_eligible": False, "production_certified": False,
        "calendar_verified": False, "calendar_completeness_verified": False,
        "raw_basis_verified": False, "pit_verified": False,
        "price_basis": "UNKNOWN", "volume_basis": "UNKNOWN",
        "license_status": "UNKNOWN",
    }
    counts = result["counts"]
    counts["row_count"] = len(rows) if type(rows) is list else 0
    counts["calendar_count"] = len(calendar_sessions) if type(calendar_sessions) is list else 0
    if (type(rows) is not list or type(calendar_sessions) is not list
            or type(expected_last_session) is not str
            or any(type(s) is not str for s in calendar_sessions)
            or any(type(row) is not dict
                   or any(type(key) is not str for key in row)
                   or row.keys() != _FIELDS for row in rows)):
        result["reason_codes"] = ["INVALID_SCHEMA"]
        return result
    if not _valid_date(expected_last_session):
        result["reason_codes"] = ["INVALID_EXPECTED_LAST_SESSION"]
        return result

    dates = [row["date"] for row in rows]
    valid_dates = [value for value in dates if _valid_date(value)]
    valid_calendar = [value for value in calendar_sessions if _valid_date(value)]
    counts["invalid_date_count"] = len(dates) - len(valid_dates)
    counts["invalid_calendar_date_count"] = len(calendar_sessions) - len(valid_calendar)
    counts["duplicate_date_count"] = len(valid_dates) - len(set(valid_dates))
    counts["duplicate_calendar_date_count"] = len(valid_calendar) - len(set(valid_calendar))
    counts["date_order_error_count"] = sum(a > b for a, b in zip(valid_dates, valid_dates[1:]))
    counts["calendar_order_error_count"] = sum(a > b for a, b in zip(valid_calendar, valid_calendar[1:]))
    counts["missing_session_count"] = len(set(valid_calendar) - set(valid_dates))
    counts["unexpected_session_count"] = len(set(valid_dates) - set(valid_calendar))
    counts["future_row_count"] = sum(d > expected_last_session for d in valid_dates)
    counts["future_calendar_count"] = sum(d > expected_last_session for d in valid_calendar)
    result["last_date_matches"] = bool(dates and _valid_date(dates[-1]) and dates[-1] == expected_last_session)
    result["calendar_last_date_matches"] = bool(valid_calendar and _valid_date(calendar_sessions[-1]) and calendar_sessions[-1] == expected_last_session)
    result["dates_match_calendar"] = (
        not counts["invalid_date_count"] and not counts["invalid_calendar_date_count"]
        and dates == calendar_sessions
    )
    for row in rows:
        o, h, low, c = (row[key] for key in ("open", "high", "low", "close"))
        if not all(_positive_number(value) for value in (o, h, low, c)):
            counts["invalid_ohlc_count"] += 1
        elif h < max(o, c) or low > min(o, c) or h < low:
            counts["inconsistent_ohlc_count"] += 1
        volume = row["volume"]
        if type(volume) is not int or volume < 0:
            counts["invalid_volume_count"] += 1
        elif volume == 0:
            counts["zero_volume_count"] += 1

    checks = (
        (len(rows) != 70, "ROW_COUNT_NOT_70"),
        (len(calendar_sessions) != 70, "CALENDAR_COUNT_NOT_70"),
        (counts["invalid_date_count"], "INVALID_DATE"),
        (counts["invalid_calendar_date_count"], "INVALID_CALENDAR_DATE"),
        (counts["duplicate_date_count"], "DUPLICATE_DATE"),
        (counts["duplicate_calendar_date_count"], "DUPLICATE_CALENDAR_DATE"),
        (counts["date_order_error_count"], "DATE_ORDER_INVALID"),
        (counts["calendar_order_error_count"], "CALENDAR_ORDER_INVALID"),
        (counts["missing_session_count"], "MISSING_SESSION"),
        (counts["unexpected_session_count"], "UNEXPECTED_SESSION"),
        (counts["future_row_count"], "FUTURE_DATE"),
        (counts["future_calendar_count"], "FUTURE_CALENDAR_DATE"),
        (not result["last_date_matches"], "LAST_DATE_MISMATCH"),
        (not result["calendar_last_date_matches"], "CALENDAR_LAST_DATE_MISMATCH"),
        (not result["dates_match_calendar"], "CALENDAR_SEQUENCE_MISMATCH"),
        (counts["invalid_ohlc_count"], "INVALID_OHLC"),
        (counts["inconsistent_ohlc_count"], "INCONSISTENT_OHLC"),
        (counts["invalid_volume_count"], "INVALID_VOLUME"),
    )
    result["reason_codes"] = [code for failed, code in checks if failed]
    result["status"] = "FAIL" if result["reason_codes"] else "SYNTHETIC_CHECK_PASS"
    return result
