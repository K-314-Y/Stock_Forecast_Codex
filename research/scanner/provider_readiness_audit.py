"""Metadata-only, fail-closed provider audit; independent of Frozen and Official."""

import json
import re
import sys
from datetime import date, datetime, time, timedelta, timezone

MAX_INPUT_BYTES = 16 * 1024
SCHEMA_VERSION = "provider-readiness-v1"
_TOP = frozenset(("schema_version", "target_session", "previous_exchange_session",
                  "planned_run_at", "frozen_cutoff", "provider", "evidence"))
_PROVIDER = frozenset(("provider_id", "product_tier", "price_basis", "volume_basis",
                       "capacity_symbols", "previous_session_available", "split_identifiable",
                       "calendar_status", "pit_membership_status", "license_status"))
_EVIDENCE = frozenset(("raw_basis_ref", "license_ref", "freshness_observed_at",
                       "coverage_observed_symbols", "data_through_session"))
_ID = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}", re.ASCII)
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", re.ASCII)
_STAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
                    r"(?:\.[0-9]{1,6})?(?:Z|[+-][0-9]{2}:[0-9]{2})", re.ASCII)
_JST = timezone(timedelta(hours=9))


def _result(status, problems, actions):
    return {"scanner_action": "SKIP", "official_action": "UNTOUCHED",
            "forward_eligible": False, "production_certified": False,
            "audit_level": "METADATA_ONLY", "frozen_cutoff": "08:15:00",
            "problems": problems, "next_actions": actions, "status": status}


def _invalid(reason="INVALID_SCHEMA"):
    return _result("INVALID_INPUT", [reason], ["SUPPLY_VALID_METADATA"])


def _keys(value, keys):
    return type(value) is dict and value.keys() == keys


def _identifier(value):
    return type(value) is str and _ID.fullmatch(value) is not None


def _day(value):
    if type(value) is not str or not _DATE.fullmatch(value):
        raise ValueError
    return date.fromisoformat(value)


def _stamp(value):
    if type(value) is not str or not _STAMP.fullmatch(value):
        raise ValueError
    # ISO numeric offsets must have valid hour/minute components.
    if value[-1] != "Z" and (int(value[-5:-3]) > 23 or int(value[-2:]) > 59):
        raise ValueError
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _bounded_int(value):
    return type(value) is int and 0 <= value <= 10000


def evaluate_readiness(payload: dict) -> dict:
    """Evaluate bounded declarations only. Never authorize or invoke a scanner."""
    if not _keys(payload, _TOP):
        return _invalid()
    p, e = payload["provider"], payload["evidence"]
    if not _keys(p, _PROVIDER) or not _keys(e, _EVIDENCE):
        return _invalid()
    if (payload["schema_version"] != SCHEMA_VERSION
            or payload["frozen_cutoff"] != "08:15:00"
            or not _identifier(p["provider_id"]) or not _identifier(p["product_tier"])
            or not _bounded_int(p["capacity_symbols"])
            or not _bounded_int(e["coverage_observed_symbols"])
            or e["coverage_observed_symbols"] > p["capacity_symbols"]
            or type(p["previous_session_available"]) is not bool
            or type(p["split_identifiable"]) is not bool):
        return _invalid()
    enums = {"price_basis": ("UNKNOWN", "RAW_OHLC", "ADJUSTED"),
             "volume_basis": ("UNKNOWN", "RAW_SHARES", "ADJUSTED"),
             "calendar_status": ("UNKNOWN", "DECLARED"),
             "pit_membership_status": ("UNKNOWN", "PARTIAL", "DECLARED"),
             "license_status": ("UNKNOWN", "DOCUMENTED_PRIVATE_NONCOMMERCIAL")}
    for key, choices in enums.items():
        if type(p[key]) is not str or p[key] not in choices:
            return _invalid()
    for key in ("raw_basis_ref", "license_ref"):
        if e[key] is not None and not _identifier(e[key]):
            return _invalid()
    try:
        target = _day(payload["target_session"])
        previous = _day(payload["previous_exchange_session"])
        planned = _stamp(payload["planned_run_at"])
        through = None if e["data_through_session"] is None else _day(e["data_through_session"])
        observed = None if e["freshness_observed_at"] is None else _stamp(e["freshness_observed_at"])
        if (not payload["planned_run_at"].endswith("+09:00")
                or planned.date() != target or previous >= target):
            return _invalid()
    except (ValueError, TypeError, OverflowError):
        return _invalid()
    if observed is not None and observed > planned:
        return _invalid("TIMESTAMP_AFTER_PLANNED_RUN")
    if planned.timetz().replace(tzinfo=None) > time(8, 15):
        return _result("BLOCKED_CUTOFF_CONFLICT", ["FROZEN_CUTOFF_08:15_CONFLICT"],
                       ["RECONCILE_SCHEDULE_WITH_FROZEN_SPEC",
                        "EVALUATE_SEPARATE_APPROVED_FREEZE_VERSION"])
    problems = []
    checks = (
        (p["provider_id"] != "UNSELECTED", "PROVIDER_UNSELECTED"),
        (p["product_tier"] != "UNSET", "PRODUCT_TIER_UNSET"),
        (p["price_basis"] == "RAW_OHLC", "RAW_PRICE_NOT_DECLARED"),
        (p["volume_basis"] == "RAW_SHARES", "RAW_VOLUME_NOT_DECLARED"),
        (p["capacity_symbols"] >= 500, "CAPACITY_BELOW_500"),
        (p["previous_session_available"], "PREVIOUS_SESSION_UNAVAILABLE"),
        (p["split_identifiable"], "SPLIT_NOT_IDENTIFIABLE"),
        (p["calendar_status"] == "DECLARED", "CALENDAR_NOT_DECLARED"),
        (p["pit_membership_status"] == "DECLARED", "PIT_MEMBERSHIP_INCOMPLETE"),
        (p["license_status"] == "DOCUMENTED_PRIVATE_NONCOMMERCIAL", "LICENSE_NOT_DOCUMENTED"),
        (e["raw_basis_ref"] is not None, "RAW_BASIS_REFERENCE_MISSING"),
        (e["license_ref"] is not None, "LICENSE_REFERENCE_MISSING"),
        (e["coverage_observed_symbols"] >= 500, "OBSERVED_COVERAGE_BELOW_500"),
        (through == previous, "DATA_THROUGH_PREVIOUS_SESSION_MISMATCH"),
        (observed is not None, "FRESHNESS_OBSERVATION_MISSING"),
    )
    for satisfied, reason in checks:
        if not satisfied:
            problems.append(reason)
    if observed is not None:
        earliest = datetime.combine(previous, time(15, 30), _JST)
        if observed < earliest:
            problems.append("FRESHNESS_BEFORE_PREVIOUS_SESSION_CLOSE")
    if problems:
        return _result("DATA_NOT_READY", problems, ["RESOLVE_METADATA_BLOCKERS",
                       "INDEPENDENTLY_VERIFY_PROVIDER_AND_EVIDENCE"])
    return _result("PRELIMINARY_ONLY", ["METADATA_ASSERTIONS_NOT_VERIFIED"],
                   ["INDEPENDENTLY_VERIFY_PROVIDER_AND_EVIDENCE"])


def _unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError
        obj[key] = value
    return obj


def _reject_constant(value):
    raise ValueError


def main(argv=None):
    """Read at most 16 KiB + one overflow byte; print fixed vocabulary only."""
    args = sys.argv[1:] if argv is None else argv
    if args != ["--stdin"]:
        result = _invalid("INVALID_CLI")
    else:
        try:
            raw = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
            if len(raw) > MAX_INPUT_BYTES:
                result = _invalid("INPUT_TOO_LARGE")
            else:
                try:
                    payload = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object,
                                         parse_constant=_reject_constant)
                except (ValueError, UnicodeError, RecursionError):
                    result = _invalid("INVALID_JSON")
                else:
                    result = evaluate_readiness(payload)
        except (OSError, ValueError):
            result = _invalid("INPUT_IO_ERROR")
    print(json.dumps(result, sort_keys=True, separators=(",", ":")))
    # No metadata-only result authorizes a downstream ranking process.
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
