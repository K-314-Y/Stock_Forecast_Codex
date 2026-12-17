"""Optional, isolated US daily-data diagnostic. Never a Japan forecast input.

An explicitly configured callback may be tried in short-lived worker processes.
No callback, timeout, stale or invalid provider response blocks the caller.
This script does not save market prices, change the model, or run a forecast.
"""
from __future__ import annotations

import argparse
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, datetime, timezone
import importlib
import io
import json
import math
import os
import re
import subprocess
import sys

SYMBOLS = ("NVDA", "MU", "SPY", "QQQ", "SOXX")
MODEL_INPUT_ELIGIBLE = False
_CALLBACK = re.compile(r"[A-Za-z_][A-Za-z0-9_.]*:[A-Za-z_][A-Za-z0-9_]*\Z")
STATUSES = frozenset(("RECEIVED_UNVERIFIED", "UNAVAILABLE", "STALE",
                      "INVALID", "TIMEOUT", "FETCH_ERROR", "NOT_CONFIGURED"))


def _day(value):
    if not isinstance(value, str):
        raise ValueError("INVALID_EXPECTED_US_SESSION")
    try:
        if date.fromisoformat(value).isoformat() != value:
            raise ValueError
    except (ValueError, TypeError):
        raise ValueError("INVALID_EXPECTED_US_SESSION") from None
    return value


def _callback(value):
    if not isinstance(value, str) or not _CALLBACK.fullmatch(value) or ".." in value:
        raise ValueError("INVALID_US_FETCHER")
    return value


def validate_observation(symbol, expected_session, observation, now=None):
    """Validate a proposed daily observation, without certifying market close/PIT."""
    _day(expected_session)
    now = datetime.now(timezone.utc) if now is None else now
    if now.tzinfo is None:
        raise ValueError("NAIVE_VALIDATION_CLOCK")
    if observation is None:
        return "UNAVAILABLE"
    if type(observation) is not dict or set(observation) != {
        "symbol", "session_date", "close", "currency", "available_at", "source"
    }:
        return "INVALID"
    if observation["symbol"] != symbol or observation["currency"] != "USD":
        return "INVALID"
    seen = observation["session_date"]
    try:
        _day(seen)
    except ValueError:
        return "INVALID"
    if seen < expected_session:
        return "STALE"
    if seen != expected_session:
        return "INVALID"
    close = observation["close"]
    if type(close) not in (int, float) or not math.isfinite(close) or close <= 0:
        return "INVALID"
    source = observation["source"]
    if type(source) is not str or not source.strip() or len(source) > 100:
        return "INVALID"
    try:
        timestamp = datetime.fromisoformat(observation["available_at"])
        if timestamp.tzinfo is None or timestamp > now:
            return "INVALID"
    except (ValueError, TypeError, OverflowError):
        return "INVALID"
    return "RECEIVED_UNVERIFIED"


def _run_worker(fetcher, symbol, expected_session):
    """Provider runs only here. Suppress callback output, including secrets."""
    module_name, attr = _callback(fetcher).split(":", 1)
    try:
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            provider = getattr(importlib.import_module(module_name), attr)
            if not callable(provider):
                raise TypeError("NOT_CALLABLE")
            observation = provider(symbol=symbol, expected_session=expected_session)
        state = validate_observation(symbol, expected_session, observation)
    except Exception:
        state = "FETCH_ERROR"
    print(json.dumps({"state": state}, separators=(",", ":")))
    return 0


def _probe(fetcher, symbol, expected_session, timeout):
    """Kill a stuck worker; discard its stdout/stderr unless valid sanitized state."""
    command = [sys.executable, "-B", "-m", "scripts.optional_us_market",
               "--_worker", "--fetcher", fetcher, "--symbol", symbol,
               "--expected-us-session", expected_session]
    try:
        result = subprocess.run(command, cwd=os.path.dirname(os.path.dirname(__file__)),
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return "TIMEOUT"
    except (OSError, ValueError):
        return "FETCH_ERROR"
    if result.returncode != 0 or len(result.stdout) > 256:
        return "FETCH_ERROR"
    try:
        data = json.loads(result.stdout)
        if type(data) is not dict or set(data) != {"state"} or data["state"] not in STATUSES:
            return "FETCH_ERROR"
        return data["state"]
    except (ValueError, TypeError, UnicodeError):
        return "FETCH_ERROR"


def collect(expected_session=None, *, fetcher=None, execute=False, timeout=10):
    """Return audit-only states. Never return provider values or block JP execution."""
    if expected_session is not None:
        _day(expected_session)
    if fetcher is not None:
        _callback(fetcher)
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 30:
        raise ValueError("INVALID_US_TIMEOUT")
    active = bool(execute and fetcher and expected_session)
    statuses = {symbol: (_probe(fetcher, symbol, expected_session, timeout)
                         if active else "NOT_CONFIGURED") for symbol in SYMBOLS}
    good = sum(state == "RECEIVED_UNVERIFIED" for state in statuses.values())
    state = ("NOT_CONFIGURED" if not active else
             "COMPLETE_DIAGNOSTIC" if good == len(statuses) else
             "PARTIAL_DIAGNOSTIC" if good else "UNAVAILABLE")
    return {
        "schema_version": "optional-us-diagnostic-v1",
        "status": state,
        "expected_us_session": expected_session,
        "symbols": statuses,
        "received_count": good,
        "missing_count": len(statuses) - good,
        "japan_forecast_blocked": False,
        "forward_eligible": False,
        "market_values_persisted": False,
        "source_validation": "UNVERIFIED",
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expected-us-session")
    parser.add_argument("--fetcher", help="Explicit MODULE:CALLABLE, no defaults")
    parser.add_argument("--execute", action="store_true", help="Explicit optional API probe")
    parser.add_argument("--timeout", type=float, default=10, help="Seconds per symbol (max 30)")
    parser.add_argument("--_worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--symbol", choices=SYMBOLS, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        if args._worker:
            if not (args.fetcher and args.symbol and args.expected_us_session):
                raise ValueError("INVALID_WORKER")
            _day(args.expected_us_session)
            return _run_worker(args.fetcher, args.symbol, args.expected_us_session)
        report = collect(args.expected_us_session, fetcher=args.fetcher,
                         execute=args.execute, timeout=args.timeout)
    except ValueError as error:
        # Validation errors use fixed, non-provider diagnostic identifiers.
        parser.error(str(error))
    print(json.dumps(report, ensure_ascii=False, separators=(",", ":")))
    # This independent optional task never changes Japanese forecast success.
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
