"""Explicit J-Quants v2 daily HTTP connection to the existing candidate parser.

No network or credential access on import. Responses stay in memory; the CLI
prints a summary, while fetch_daily() returns the candidate bars to Python.
Historical ingestion code is hash-bound by existing research runs and is reused
only for its credential loader and sanitized HTTP error type.
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import gzip
import hashlib
import http.client
import io
import json
import math
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib

from . import jquants_v2_candidate as candidate
from . import jquants_v2_coverage as coverage
from .jquants_ingest import ApiError, is_ordinary_equity, load_env

ENDPOINT = "https://api.jquants.com/v2/equities/bars/daily"
MASTER_ENDPOINT = "https://api.jquants.com/v2/equities/master"
CALENDAR_ENDPOINT = "https://api.jquants.com/v2/markets/calendar"
RETRY_STATUSES = {429, 500, 502, 503, 504}
ACCOUNT_LIMIT_MIN_WAIT = 60


class ConnectionFailure(RuntimeError):
    """Fixed diagnostic codes only; never include credentials or response text."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # An API credential must only reach the configured HTTPS endpoint.
        return None


def _utc_now():
    return datetime.now(timezone.utc)


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ConnectionFailure("JQUANTS_DUPLICATE_JSON_KEY")
        result[key] = value
    return result


def _constant(_value):
    raise ConnectionFailure("JQUANTS_NONFINITE_JSON_NUMBER")


def _float(value):
    result = float(value)
    if not math.isfinite(result):
        raise ConnectionFailure("JQUANTS_NONFINITE_JSON_NUMBER")
    return result


def _read_body(response):
    body = response.read(candidate.MAX_PAGE_BYTES + 1)
    if len(body) > candidate.MAX_PAGE_BYTES:
        raise ConnectionFailure("JQUANTS_RESPONSE_TOO_LARGE")
    encoding = response.headers.get("Content-Encoding", "").strip().lower()
    if encoding == "gzip":
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(body)) as stream:
                body = stream.read(candidate.MAX_PAGE_BYTES + 1)
        except (OSError, EOFError, zlib.error):
            raise ConnectionFailure("JQUANTS_INVALID_GZIP") from None
    elif encoding not in ("", "identity"):
        raise ConnectionFailure("JQUANTS_UNSUPPORTED_CONTENT_ENCODING")
    if len(body) > candidate.MAX_PAGE_BYTES:
        raise ConnectionFailure("JQUANTS_RESPONSE_TOO_LARGE")
    return body


def _retry_delay(header, attempt, *, status=None):
    # Local conservative policy, not an official fixed 60-second requirement.
    delay = ACCOUNT_LIMIT_MIN_WAIT if status == 429 else min(60, 2 ** (attempt + 1))
    if header:
        try:
            value = header.strip()
            seconds = float(value) if value.isascii() and value.isdigit() else (
                parsedate_to_datetime(header) - _utc_now()).total_seconds()
        except (ValueError, TypeError, OverflowError):
            # An unparseable instruction is not permission to retry early.
            raise ConnectionFailure("JQUANTS_RETRY_AFTER_INVALID") from None
        if not math.isfinite(seconds) or seconds > 60:
            # Never shorten a provider's requested wait and retry too early.
            raise ConnectionFailure("JQUANTS_RETRY_AFTER_EXCEEDS_60_SECONDS") from None
        delay = max(delay, seconds)
    return delay


def _validate_options(rpm, timeout, max_attempts):
    if type(rpm) is not int or not 1 <= rpm <= 500:
        raise ConnectionFailure("JQUANTS_RPM_INVALID")
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 60:
        raise ConnectionFailure("JQUANTS_TIMEOUT_INVALID")
    if type(max_attempts) is not int or not 1 <= max_attempts <= 3:
        raise ConnectionFailure("JQUANTS_MAX_ATTEMPTS_INVALID")


class DailyConnection:
    """One synchronous client; default rate is compatible with Free's 5/min.

    An injected opener must implement open(request, timeout=...) and is intended
    for offline tests. A production client uses HTTPS with redirects disabled.
    Rate accounting is local to this instance, not shared across an account.
    Use serially; the caller must coordinate all other account consumers.
    """

    def __init__(self, api_key, *, rpm=5, timeout=15, max_attempts=3, opener=None):
        if (not isinstance(api_key, str) or not api_key.strip()
                or any(ord(char) < 33 or ord(char) > 126 for char in api_key)):
            raise ConnectionFailure("JQUANTS_API_KEY_INVALID")
        _validate_options(rpm, timeout, max_attempts)
        self._api_key = api_key
        self._opener = opener if opener is not None else urllib.request.build_opener(_NoRedirect())
        self.rpm, self.timeout, self.max_attempts = rpm, timeout, max_attempts
        self.request_count = 0
        self._last_request = None
        self._retry_not_before = 0.
        self._rate_limit_stopped = False

    def _wait_for_request(self):
        if self._rate_limit_stopped:
            raise ConnectionFailure("JQUANTS_RATE_LIMIT_STOPPED")
        deadline = self._retry_not_before
        if self._last_request is not None:
            deadline = max(deadline, self._last_request + 60 / self.rpm)
        wait = deadline - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        # Fail closed if a sleeper returns early; never spin or send early.
        if time.monotonic() < deadline:
            raise ConnectionFailure("JQUANTS_REQUEST_WAIT_INCOMPLETE")

    def _page(self, params, *, endpoint=ENDPOINT):
        if endpoint not in (ENDPOINT, MASTER_ENDPOINT, CALENDAR_ENDPOINT):
            raise ConnectionFailure("JQUANTS_ENDPOINT_NOT_ALLOWED")
        for attempt in range(self.max_attempts):
            request = urllib.request.Request(endpoint + "?" + urllib.parse.urlencode(params),
                headers={"x-api-key": self._api_key, "Accept": "application/json",
                         "Accept-Encoding": "gzip"})
            # Every send, including retries and the next page, passes this gate.
            self._wait_for_request()
            self._last_request = time.monotonic()
            self.request_count += 1
            try:
                with self._opener.open(request, timeout=self.timeout) as response:
                    body = _read_body(response)
                received = _utc_now().isoformat()
                try:
                    payload = json.loads(body, object_pairs_hook=_object,
                                         parse_constant=_constant, parse_float=_float)
                except (ValueError, TypeError, UnicodeError, RecursionError):
                    raise ConnectionFailure("JQUANTS_INVALID_JSON") from None
                if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
                    raise ConnectionFailure("JQUANTS_RESPONSE_DATA_REQUIRED")
                if self._api_key in json.dumps(payload, ensure_ascii=False):
                    raise ConnectionFailure("JQUANTS_RESPONSE_CONTAINS_CREDENTIAL")
                return payload, dict(retrieved_at=received, response_body_bytes=len(body),
                                     response_body_sha256=hashlib.sha256(body).hexdigest())
            except urllib.error.HTTPError as error:
                status, retry_after = error.code, (error.headers or {}).get("Retry-After", "")
                error.close()
                if status == 429:
                    # Keep this client stopped on excessive/invalid waits or
                    # exhaustion, even if the caller catches the exception.
                    self._rate_limit_stopped = True
                    delay = _retry_delay(retry_after, attempt, status=status)
                if status not in RETRY_STATUSES or attempt + 1 == self.max_attempts:
                    raise ApiError(status) from None
                if status == 429:
                    self._rate_limit_stopped = False
                else:
                    delay = _retry_delay(retry_after, attempt, status=status)
            except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException):
                if attempt + 1 == self.max_attempts:
                    raise ConnectionFailure("JQUANTS_TRANSPORT_FAILURE") from None
                delay = _retry_delay(None, attempt)
            # Store before sleeping so an interrupted wait cannot erase it.
            self._retry_not_before = time.monotonic() + delay
        raise AssertionError("unreachable")

    def fetch_daily(self, session_date):
        """Fetch every page for one exact date, then run the existing parser.

        Completion is a retrieval observation, not the provider's first
        publication time, a verified trading calendar, or Forward admission.
        """
        pages, acquisition = self._fetch_pages(session_date, ENDPOINT)
        return dict(candidate=candidate.normalize_daily_pages(session_date, pages),
                    acquisition=acquisition)

    def _fetch_pages(self, session_date, endpoint):
        """Shared bounded acquisition; no partial page chains are returned."""
        candidate._day(session_date)
        started = _utc_now().isoformat()
        initial_requests = self.request_count
        pages, evidence = [], []
        token, seen = None, set()
        total_rows = total_bytes = 0
        budget = [candidate.MAX_NODES]
        for _ in range(candidate.MAX_PAGES):
            params = {"date": session_date}
            if token is not None:
                params["pagination_key"] = token
            payload, receipt = self._page(params, endpoint=endpoint)
            page = dict(request_pagination_key=token, response=payload)
            candidate._bounded_json(page, budget)
            total_bytes += max(receipt["response_body_bytes"], candidate._encoded_size(page))
            total_rows += len(payload["data"])
            if total_bytes > candidate.MAX_TOTAL_BYTES or total_rows > candidate.MAX_ROWS:
                raise ConnectionFailure("JQUANTS_TOTAL_RESPONSE_LIMIT")
            seen.add(token)
            next_token = payload.get("pagination_key")
            candidate._token(next_token)
            if next_token is not None and next_token in seen:
                raise ConnectionFailure("JQUANTS_PAGINATION_CYCLE")
            pages.append(page)
            evidence.append(dict(page_number=len(pages), **receipt))
            if next_token is None:
                return pages, dict(
                    endpoint=endpoint, session_date=session_date,
                    started_at=started, completed_at=evidence[-1]["retrieved_at"],
                    request_count=self.request_count - initial_requests,
                    page_count=len(pages), pages=evidence,
                    timestamp_basis="LOCAL_HTTP_RESPONSE_RECEIVED_NOT_FIRST_PUBLICATION",
                    hash_basis="RECEIVED_JSON_BYTES_AFTER_HTTP_GZIP_DECOMPRESSION")
            token = next_token
        raise ConnectionFailure("JQUANTS_PAGE_COUNT_LIMIT")

    def fetch_with_master(self, session_date):
        """Return counts only for a same-source, same-date historical comparison.

        Master is validated in full before Daily. Neither the dated membership
        nor local receipt times establish PIT, revision vintage or permission.
        """
        pages, acquisition = self._fetch_pages(session_date, MASTER_ENDPOINT)
        members = {}
        for page in pages:
            for row in page["response"]["data"]:
                if type(row) is not dict:
                    raise ConnectionFailure("JQUANTS_MASTER_ROW_INVALID")
                code = row.get("Code")
                if type(code) is not str or candidate._CODE.fullmatch(code) is None:
                    raise ConnectionFailure("JQUANTS_MASTER_CODE_INVALID")
                if row.get("Date") != session_date:
                    raise ConnectionFailure("JQUANTS_MASTER_DATE_MISMATCH")
                for field, width in (("ProdCat", 3), ("Mkt", 4)):
                    value = row.get(field)
                    if (type(value) is not str or len(value) != width
                            or not value.isascii() or not value.isdigit()):
                        raise ConnectionFailure("JQUANTS_MASTER_CLASSIFICATION_INVALID")
                if code in members:
                    raise ConnectionFailure("JQUANTS_MASTER_DUPLICATE_CODE")
                members[code] = is_ordinary_equity(row)
        # Release names and other native metadata before fetching daily pages.
        del pages
        daily = self.fetch_daily(session_date)
        parsed = daily["candidate"]
        ordinary = [bar for bar in parsed["bars"] if members.get(bar["ticker"]) is True]
        expected = [code for code, ordinary_equity in members.items() if ordinary_equity]
        diagnosis = coverage.diagnose_coverage(
            session_date, [bar["ticker"] for bar in ordinary], expected,
            expected_session=session_date, page_status=parsed["pagination_status"],
            retrieved_at=daily["acquisition"]["completed_at"])
        if diagnosis["status"] != "DIAGNOSTIC_ONLY" or diagnosis["missing_codes"] is None:
            raise ConnectionFailure("JQUANTS_COVERAGE_INVALID")
        return dict(
            status="DIAGNOSTIC_ONLY", session_date=session_date,
            master_row_count=len(members), row_count=parsed["row_count"],
            ordinary_expected_count=len(expected), ordinary_candidate_count=len(ordinary),
            usable_row_count=sum(bar["raw_ohlcv_usable"] for bar in ordinary),
            missing_count=len(diagnosis["missing_codes"]),
            master_non_ordinary_count=len(members) - len(expected),
            daily_non_ordinary_count=sum(members.get(bar["ticker"]) is False
                                         for bar in parsed["bars"]),
            unclassified_count=sum(bar["ticker"] not in members for bar in parsed["bars"]),
            request_count=acquisition["request_count"] + daily["acquisition"]["request_count"],
            page_count=acquisition["page_count"] + daily["acquisition"]["page_count"],
            production_certified=False, forward_eligible=False, pit_verified=False,
            license_verified=False, calendar_verified=False, calendar_status="UNKNOWN")


def summary(result):
    parsed, acquisition = result["candidate"], result["acquisition"]
    usable = sum(bar["raw_ohlcv_usable"] for bar in parsed["bars"])
    return dict(status="CANDIDATE_RECEIVED" if parsed["row_count"] else "EMPTY_RESPONSE",
                session_date=parsed["session_date"], row_count=parsed["row_count"],
                usable_row_count=usable, unusable_row_count=parsed["row_count"] - usable,
                page_count=parsed["page_count"], request_count=acquisition["request_count"],
                retrieved_at=acquisition["completed_at"], forward_eligible=False,
                diagnostics=dict(Counter(issue for bar in parsed["bars"] for issue in bar["diagnostics"])))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", required=True, help="exact session date YYYY-MM-DD")
    parser.add_argument("--execute", action="store_true", help="connect and fetch all pages")
    parser.add_argument("--with-master", action="store_true",
                        help="compare dated Master ordinary equities with Daily; counts only")
    parser.add_argument("--rpm", type=int, default=5, help="request limit/minute for your plan (default: 5)")
    parser.add_argument("--timeout", type=float, default=15, help="timeout/HTTP request in seconds (max: 60)")
    parser.add_argument("--max-attempts", type=int, choices=(1, 2, 3), default=3)
    args = parser.parse_args(argv)
    try:
        candidate._day(args.date)
        _validate_options(args.rpm, args.timeout, args.max_attempts)
        if not args.execute:
            plan = dict(status="NOT_EXECUTED", endpoint=ENDPOINT,
                        session_date=args.date, rpm=args.rpm)
            if args.with_master:
                plan["master_endpoint"] = MASTER_ENDPOINT
            print(json.dumps(plan, ensure_ascii=False))
            return 0
        client = DailyConnection(load_env(), rpm=args.rpm, timeout=args.timeout,
                                 max_attempts=args.max_attempts)
        result = (client.fetch_with_master(args.date) if args.with_master
                  else summary(client.fetch_daily(args.date)))
    except (ConnectionFailure, ApiError, candidate.CandidateError) as error:
        print(json.dumps(dict(status="ERROR", reason=str(error)), ensure_ascii=False))
        return 1
    except (RuntimeError, OSError, ValueError) as error:
        # Credential loading/filesystem errors may carry local paths or values.
        reason = (str(error) if str(error) in ("JQUANTS_API_KEY_NOT_SET", "DOTENV_MUST_BE_GITIGNORED")
                  else "JQUANTS_CONFIGURATION_OR_LOCAL_IO_ERROR")
        print(json.dumps(dict(status="ERROR", reason=reason)))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    if args.with_master:
        return 0 if (result["usable_row_count"] and not result["missing_count"]
                     and not result["unclassified_count"]) else 1
    return 0 if result["row_count"] and result["usable_row_count"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
