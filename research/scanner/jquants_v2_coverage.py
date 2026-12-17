"""Offline set diagnostics only; no market data, I/O, or execution permission."""

from collections import Counter

from . import jquants_v2_candidate as candidate
from . import provider_readiness_audit as readiness


def normalize_and_diagnose_coverage(session_date, pages, expected_codes=None, *,
                                   expected_session=None, calendar_sessions=None,
                                   retrieved_at=None):
    """Join the existing parser and set diagnosis once, without I/O or approval.

    Supply expected codes independently; never derive them from the daily pages.
    Structural CandidateError propagates without partial results. Malformed
    coverage evidence raises ValueError with a fixed reason, also without results.
    Missing evidence is diagnostic, not malformed. Return both original results
    so row-quality problems cannot disappear behind a matching code set.
    """
    parsed = candidate.normalize_daily_pages(session_date, pages)
    coverage = diagnose_coverage(
        parsed["session_date"], [bar["ticker"] for bar in parsed["bars"]],
        expected_codes, expected_session=expected_session,
        calendar_sessions=calendar_sessions,
        page_status=parsed["pagination_status"], retrieved_at=retrieved_at)
    if coverage["status"] == "INVALID_INPUT":
        raise ValueError("INVALID_COVERAGE_INPUT")
    return {"candidate": parsed, "coverage": coverage}


def diagnose_coverage(session_date, candidate_codes, expected_codes=None, *,
                      expected_session=None, calendar_sessions=None,
                      page_status="UNKNOWN", retrieved_at=None):
    """Compare synthetic codes against separately supplied ordinary-equity evidence.

    None means unknown, including for expected_codes; [] is a declared empty set.
    page_status carries an existing parser diagnosis, never parses pages again.
    Evidence is caller-declared, never independently authenticated by this function.
    """
    result = {
        "status": "DIAGNOSTIC_ONLY", "forward_eligible": False,
        "production_certified": False, "universe_complete_verified": False,
        "missing_codes": None, "extra_codes": None, "unconfirmed_codes": [],
        "duplicate_candidate_codes": [], "duplicate_expected_codes": [],
        "calendar_status": "UNKNOWN", "page_status": page_status,
        "retrieval_evidence_status": "UNKNOWN", "problems": [],
    }
    # Reuse existing bounded code/date/timestamp rules, not the page parser or gate.
    def counts(codes):
        if (type(codes) is not list or len(codes) > candidate.MAX_ROWS
                or any(type(code) is not str or candidate._CODE.fullmatch(code) is None
                       for code in codes)):
            raise ValueError
        return Counter(codes)

    try:
        readiness._day(session_date)
        observed = counts(candidate_codes)
        expected = None if expected_codes is None else counts(expected_codes)
        if expected_session is not None:
            readiness._day(expected_session)
        if calendar_sessions is not None:
            if type(calendar_sessions) is not list or len(calendar_sessions) > candidate.MAX_ROWS:
                raise ValueError
            for day in calendar_sessions:
                readiness._day(day)
            if calendar_sessions != sorted(set(calendar_sessions)):
                raise ValueError
        if type(page_status) is not str or page_status not in (
                "UNKNOWN", "MISSING", "REJECTED",
                "SUPPLIED_CHAIN_VALIDATED_TERMINAL_CLAIM_ONLY"):
            raise ValueError
        if retrieved_at is not None:
            readiness._stamp(retrieved_at)
    except (ValueError, TypeError, OverflowError):
        result.update(status="INVALID_INPUT", page_status="UNKNOWN",
                      problems=["INVALID_INPUT"])
        return result

    problems = result["problems"]
    for label, counter in (("candidate", observed), ("expected", expected)):
        duplicates = sorted(code for code, n in (counter or {}).items() if n > 1)
        result["duplicate_" + label + "_codes"] = duplicates
        if duplicates:
            problems.append("DUPLICATE_" + label.upper() + "_CODES")
    if expected is not None and not expected:
        problems.append("EXPECTED_SET_EMPTY")
    if expected is None or expected_session != session_date:
        result["unconfirmed_codes"] = sorted(observed)
        problems.append("EXPECTED_SET_UNKNOWN" if expected is None
                        else "EXPECTED_SESSION_UNCONFIRMED")
    else:
        result["missing_codes"] = sorted(expected.keys() - observed.keys())
        result["extra_codes"] = sorted(observed.keys() - expected.keys())
        if result["missing_codes"]:
            problems.append("MISSING_CODES")
        if result["extra_codes"]:
            problems.append("EXTRA_CODES")
    if calendar_sessions is None:
        problems.append("CALENDAR_EVIDENCE_UNKNOWN")
    elif session_date not in calendar_sessions:
        result["calendar_status"] = "SESSION_ABSENT"
        problems.append("SESSION_ABSENT_FROM_CALENDAR")
    else:
        result["calendar_status"] = "SUPPLIED_SESSION_PRESENT"
    problems.append({
        "UNKNOWN": "PAGE_EVIDENCE_UNKNOWN", "MISSING": "PAGE_MISSING",
        "REJECTED": "PAGE_PARSE_REJECTED",
        "SUPPLIED_CHAIN_VALIDATED_TERMINAL_CLAIM_ONLY": "PAGE_TERMINAL_CLAIM_ONLY",
    }[page_status])
    if retrieved_at is None:
        problems.append("RETRIEVAL_TIME_EVIDENCE_UNKNOWN")
    else:
        result["retrieval_evidence_status"] = "SUPPLIED_TIMESTAMP_ONLY"
    problems.append("INDEPENDENT_EVIDENCE_NOT_AUTHENTICATED")
    return result
