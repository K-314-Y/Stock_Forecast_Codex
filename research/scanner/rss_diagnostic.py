"""Bounded, local CSV syntax diagnostics; never produces market-data snapshots."""

import argparse
import csv
from datetime import date
import io
import json
import math
import os
import re
import stat
import sys

HEADER = ("Code", "Date", "Open", "High", "Low", "Close", "Volume")
MAX_BYTES = 8 * 1024 * 1024
MAX_ROWS = 50_000
MAX_FIELD_CHARS = 128
NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?\Z")
DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")


class DiagnosticError(Exception):
    """Carries only a fixed error identifier, never input content."""


class JsonParser(argparse.ArgumentParser):
    def error(self, message):
        raise DiagnosticError("INVALID_ARGUMENTS")


def _read_csv(path):
    # Nonblocking open prevents a named pipe from hanging before fstat.
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise DiagnosticError("NOT_REGULAR_FILE")
            if info.st_size > MAX_BYTES:
                raise DiagnosticError("FILE_TOO_LARGE")
            payload = stream.read(MAX_BYTES + 1)
    except (OSError, ValueError):
        raise DiagnosticError("FILE_READ_ERROR") from None
    return _decode_payload(payload)


def _read_stdin():
    try:
        payload = sys.stdin.buffer.read(MAX_BYTES + 1)
    except (OSError, ValueError, AttributeError):
        raise DiagnosticError("STDIN_READ_ERROR") from None
    return _decode_payload(payload)


def _decode_payload(payload):
    if len(payload) > MAX_BYTES:
        raise DiagnosticError("FILE_TOO_LARGE")
    try:
        return payload.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise DiagnosticError("INVALID_UTF8") from None


def _number(value):
    if not NUMBER.fullmatch(value):
        raise DiagnosticError("INVALID_NUMBER")
    number = float(value)
    if not math.isfinite(number):
        raise DiagnosticError("NONFINITE_NUMBER")
    return number


def diagnose(path):
    """Return aggregate syntax diagnostics, without data or basis assertions."""
    return _diagnose_content(_read_csv(path))


def _diagnose_content(content):
    previous_limit = csv.field_size_limit()
    csv.field_size_limit(MAX_FIELD_CHARS)
    try:
        reader = csv.reader(io.StringIO(content, newline=""), strict=True)
        header = next(reader, None)
        if header != list(HEADER):
            raise DiagnosticError("INVALID_HEADER")
        seen = set()
        observations = {}
        count = 0
        for row in reader:
            count += 1
            if count > MAX_ROWS:
                raise DiagnosticError("TOO_MANY_ROWS")
            if len(row) != len(HEADER):
                raise DiagnosticError("INVALID_COLUMN_COUNT")
            if any(not field or len(field) > MAX_FIELD_CHARS or field != field.strip()
                   for field in row):
                raise DiagnosticError("INVALID_FIELD")
            code, day = row[:2]
            if not code.isascii() or not code.isalnum() or len(code) > 32:
                raise DiagnosticError("INVALID_CODE")
            if not DAY.fullmatch(day):
                raise DiagnosticError("INVALID_DATE")
            try:
                date.fromisoformat(day)
            except ValueError:
                raise DiagnosticError("INVALID_DATE") from None
            key = (code, day)
            if key in seen:
                raise DiagnosticError("DUPLICATE_CODE_DATE")
            seen.add(key)
            opening, high, low, close, volume = map(_number, row[2:])
            if min(opening, high, low, close) <= 0:
                raise DiagnosticError("NONPOSITIVE_OHLC")
            if high < max(opening, close, low) or low > min(opening, close):
                raise DiagnosticError("INVALID_OHLC_RANGE")
            if volume < 0:
                raise DiagnosticError("NEGATIVE_VOLUME")
            observations.setdefault(code, []).append((day, opening, close))
        if count == 0:
            raise DiagnosticError("NO_DATA_ROWS")
    except csv.Error:
        raise DiagnosticError("INVALID_CSV_OR_FIELD_TOO_LARGE") from None
    finally:
        csv.field_size_limit(previous_limit)

    gaps = 0
    for series in observations.values():
        series.sort()
        for prior, current in zip(series, series[1:]):
            # Adjacent observed dates need not be consecutive trading sessions.
            if current[1] >= prior[2] * 2 or current[1] <= prior[2] / 2:
                gaps += 1
    warnings = []
    if gaps:
        warnings.append({"classification": "HEURISTIC",
                         "reason": "LARGE_ADJACENT_OBSERVATION_PRICE_GAP",
                         "count": gaps})
    return {"syntax_valid": True, "row_count": count, "warnings": warnings}


def main(argv=None):
    result = {"diagnostic_only": True, "forward_eligible": False,
              "raw_basis_verified": False, "volume_basis_verified": False,
              "reason": "UNVERIFIED_ADJUSTMENT_BASIS"}
    parser = JsonParser(add_help=False)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--csv")
    source.add_argument("--stdin", action="store_true")
    status = 0
    try:
        args = parser.parse_args(argv)
        result.update(_diagnose_content(_read_stdin()) if args.stdin else diagnose(args.csv))
    except DiagnosticError as exc:
        status = 2
        result.update(syntax_valid=False, error=str(exc))
    print(json.dumps(result, ensure_ascii=True, allow_nan=False, sort_keys=True))
    return status


if __name__ == "__main__":
    sys.exit(main())
