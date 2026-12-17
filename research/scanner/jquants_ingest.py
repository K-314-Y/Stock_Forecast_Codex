"""Resumable J-Quants V2 acquisition, confined to Scanner research inputs.

Raw API pages are cached before conversion. No Universe or Scanner calculation
is performed here. Credentials and HTTP response error bodies are never saved.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import json
import math
import os
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timezone
from pathlib import Path

from .raw_schema import factor_to_split

BASE = "https://api.jquants.com/v2"
ROOT = Path(__file__).resolve().parents[2]
INPUTS = Path(__file__).resolve().parent / "inputs"
# Include the market names/codes used before the April 2022 restructuring.
ALLOWED_MARKETS = {"0101", "0102", "0104", "0106", "0107", "0111", "0112", "0113"}
SOURCE_DOCS = ["https://jpx-jquants.com/en/spec/eq-bars-daily",
               "https://jpx-jquants.com/en/spec/eq-master",
               "https://jpx-jquants.com/en/spec/mkt-cal",
               "https://jpx-jquants.com/en/help/data"]


def load_env() -> str:
    key = os.getenv("JQUANTS_API_KEY", "").strip()
    if key:
        return key
    env = ROOT / ".env"
    if env.exists():
        ignored = subprocess.run(["git", "check-ignore", "-q", str(env)], cwd=ROOT,
                                 capture_output=True).returncode == 0
        if not ignored:
            raise RuntimeError("DOTENV_MUST_BE_GITIGNORED")
        for line in env.read_text(encoding="utf-8").splitlines():
            match = re.match(r"\s*(?:export\s+)?JQUANTS_API_KEY\s*=\s*(.*?)\s*$", line)
            if match:
                key = match[1].strip().strip('"').strip("'")
                break
    if not key:
        raise RuntimeError("JQUANTS_API_KEY_NOT_SET")
    return key


class ApiError(RuntimeError):
    def __init__(self, status, allowed_period=None):
        self.status, self.allowed_period = status, allowed_period
        super().__init__(f"JQUANTS_HTTP_{status}" +
                         (f" ALLOWED_PERIOD={allowed_period[0]}..{allowed_period[1]}" if allowed_period else ""))


def atomic_json(path, value):
    path = Path(path)
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write("\n")
    temporary.replace(path)


def file_digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def input_directory(output):
    output = Path(output).absolute()
    if output.resolve() != output or not output.is_relative_to(INPUTS):
        raise ValueError("OUTPUT_MUST_BE_WITHIN_RESEARCH_SCANNER_INPUTS_WITHOUT_SYMLINKS")
    if subprocess.run(["git", "check-ignore", "-q", str(output / "bars.csv")],
                      cwd=ROOT, capture_output=True).returncode:
        raise ValueError("RAW_OUTPUT_MUST_BE_GITIGNORED")
    output.mkdir(parents=True, exist_ok=True)
    return output


class Client:
    def __init__(self, key: str, rpm: int = 5, cache: Path | None = None):
        if not 1 <= rpm <= 60:
            raise ValueError("RPM_MUST_BE_1_TO_60")
        self.key, self.cache = key, Path(cache) if cache else None
        self.min_interval, self.last_request = 60.0 / rpm, 0.0
        self.requests = self.cache_hits = 0
        if self.cache:
            self.cache.mkdir(parents=True, exist_ok=True)

    def _request(self, path, params):
        for attempt in range(6):
            wait = self.min_interval - (time.monotonic() - self.last_request)
            if wait > 0:
                time.sleep(wait)
            req = urllib.request.Request(BASE + path + "?" + urllib.parse.urlencode(params),
                                         headers={"x-api-key": self.key, "Accept-Encoding": "gzip"})
            self.last_request = time.monotonic()
            self.requests += 1
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    body = resp.read()
                    if resp.headers.get("Content-Encoding") == "gzip":
                        body = gzip.decompress(body)
                    payload = json.loads(body)
                if not isinstance(payload.get("data"), list):
                    raise RuntimeError("JQUANTS_UNEXPECTED_RESPONSE_SCHEMA")
                if self.key and self.key in json.dumps(payload):
                    raise RuntimeError("JQUANTS_RESPONSE_CONTAINS_CREDENTIAL_REFUSED")
                return payload
            except urllib.error.HTTPError as exc:
                # Only extract date bounds; never log/save an error body or request headers.
                error_bytes = exc.read()
                if exc.headers.get("Content-Encoding") == "gzip":
                    error_bytes = gzip.decompress(error_bytes)
                body = error_bytes.decode("utf-8", errors="replace")
                period = re.search(r"covers the following dates:\s*(\d{4}-\d{2}-\d{2})\s*~\s*(\d{4}-\d{2}-\d{2})", body)
                if exc.code not in (429, 500, 502, 503, 504) or attempt == 5:
                    raise ApiError(exc.code, list(period.groups()) if period else None) from None
                retry = exc.headers.get("Retry-After", "")
                time.sleep(max(float(retry) if retry.isdigit() else 0, min(60, 2 ** (attempt + 1))))
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                if attempt == 5:
                    raise RuntimeError("JQUANTS_TRANSPORT_FAILURE_RESUME_FROM_CACHE") from None
                time.sleep(min(60, 2 ** (attempt + 1)))
        raise AssertionError("unreachable")

    def get(self, path: str, params: dict[str, str] | None = None) -> list[dict]:
        original = dict(params or {})
        params, out, seen = dict(original), [], set()
        signature = hashlib.sha256(json.dumps([path, original], sort_keys=True).encode()).hexdigest()
        page = 0
        while True:
            destination = self.cache / f"{signature}_{page:04d}.json.gz" if self.cache else None
            if destination and destination.exists():
                with gzip.open(destination, "rt", encoding="utf-8") as stream:
                    receipt = json.load(stream)
                if receipt["endpoint"] != path or receipt["params"] != original:
                    raise RuntimeError("CACHE_REQUEST_MISMATCH")
                payload = receipt["response"]
                self.cache_hits += 1
            else:
                payload = self._request(path, params)
                if destination:
                    temporary = destination.with_name(destination.name + ".tmp")
                    with gzip.open(temporary, "wt", encoding="utf-8") as stream:
                        json.dump(dict(endpoint=path, params=original, page=page,
                                       retrieved_at=datetime.now(timezone.utc).isoformat(),
                                       response=payload), stream, ensure_ascii=False, allow_nan=False)
                    temporary.replace(destination)
            out.extend(payload["data"])
            token = payload.get("pagination_key")
            if not token:
                return out
            if token in seen:
                raise RuntimeError("JQUANTS_PAGINATION_CYCLE")
            seen.add(token)
            params["pagination_key"] = token
            page += 1


def discover_range(client, start, end, output):
    """Use provider bounds, then verify actual bar dates; never infer a plan name."""
    request = dict(code="72030", **{"from": start, "to": end})
    receipt = dict(requested_period=[start, end], probe_ticker="72030", source=BASE + "/equities/bars/daily")
    try:
        rows = client.get("/equities/bars/daily", request)
    except ApiError as exc:
        if exc.status != 400 or not exc.allowed_period:
            raise
        receipt.update(provider_allowed_period=exc.allowed_period, bounds_response_status=400)
        atomic_json(output / "availability.json", receipt)
        start, end = max(start, exc.allowed_period[0]), min(end, exc.allowed_period[1])
        if start > end:
            atomic_json(output / "availability.json", receipt)
            raise RuntimeError("REQUESTED_PERIOD_OUTSIDE_SUBSCRIPTION")
        rows = client.get("/equities/bars/daily", dict(code="72030", **{"from": start, "to": end}))
    days = sorted({r["Date"] for r in rows})
    if not days:
        raise RuntimeError("NO_BARS_IN_AVAILABILITY_PROBE")
    receipt.update(probe_actual_bar_period=[days[0], days[-1]], probe_sessions=len(days),
                   resolved_request_period=[start, end], confirmed_by_successful_api_response=True,
                   full_five_years_available=(date.fromisoformat(end)-date.fromisoformat(start)).days >= 1800)
    atomic_json(output / "availability.json", receipt)
    return start, end


def trading_sessions(client: Client, start: str, end: str) -> list[str]:
    rows = client.get("/markets/calendar", {"from": start, "to": end})
    return sorted({r["Date"] for r in rows if str(r.get("HolDiv")) in ("1", "2")})


def is_ordinary_equity(master: dict) -> bool:
    code = str(master.get("Code", ""))
    return bool(len(code) == 5 and code.endswith("0") and master.get("ProdCat") == "011"
                and master.get("Mkt") in ALLOWED_MARKETS)


def first_sessions_by_month(sessions: list[str]) -> set[str]:
    first: dict[str, str] = {}
    for day in sessions:
        first.setdefault(day[:7], day)
    return set(first.values())


def converted_bar(row):
    factor = row.get("AdjFactor")
    # API factor=0.5 denotes a 2-for-1 split; preserve native factor separately.
    split = factor_to_split(factor)
    return dict(session_date=row.get("Date"), ticker=str(row.get("Code", "")),
                open=row.get("O"), high=row.get("H"), low=row.get("L"), close=row.get("C"),
                volume=row.get("Vo"), trading_value=row.get("Va"), adjustment_factor=factor,
                split=split, dividend="", available_at="", open_time="",
                opening_unavailable="UNKNOWN", special_quote="UNKNOWN", limit_up="UNKNOWN",
                limit_down="UNKNOWN", halted="UNKNOWN")


def write_dataset(client: Client, start: str, end: str, output: Path) -> None:
    output = input_directory(output)
    final_manifest, final_bars = output / "manifest.json", output / "bars.csv"
    if final_manifest.exists():
        saved = json.loads(final_manifest.read_text(encoding="utf-8"))
        if (saved.get("acquisition_status") != "COMPLETE" or saved.get("requested_period") != [start, end]
                or not final_bars.exists()
                or file_digest(final_bars) != saved.get("bars_csv_sha256")):
            raise RuntimeError("EXISTING_FINAL_DATASET_MISMATCH_REFUSED")
        print("DONE_REUSED_COMPLETE_DATASET_NO_REQUESTS", flush=True)
        return
    # Output assembly is atomic; complete cached pages survive any interruption.
    sessions = trading_sessions(client, start, end)
    if not sessions:
        raise RuntimeError("NO_TRADING_SESSIONS")
    members, snapshots, bar_days, rejected = {}, [], set(), set()
    master_days = first_sessions_by_month(sessions)
    temporary = output / "bars.csv.tmp"
    fields = list(converted_bar({}))
    count = 0
    with temporary.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for n, day in enumerate(sessions, 1):
            rows = client.get("/equities/bars/daily", {"date": day})
            # A dated monthly snapshot plus a dated lookup for every unseen bar code
            # retains mid-month IPOs and subsequently delisted issues without daily
            # master downloads. Membership stays PARTIAL; no PIT claim is inferred.
            if day in master_days:
                master_rows = client.get("/equities/master", {"date": day})
                snapshots.append(dict(date=day, rows=len(master_rows), kind="MONTHLY"))
                rejected = {str(r["Code"]) for r in master_rows if not is_ordinary_equity(r)}
                for row in master_rows:
                    if is_ordinary_equity(row):
                        members.setdefault(str(row["Code"]), dict(ticker=str(row["Code"]), exchange="XTKS",
                            currency="JPY", security_type="ORDINARY_EQUITY"))
            for code in sorted({str(r.get("Code", "")) for r in rows} - set(members)):
                if len(code) != 5 or not code.endswith("0"):
                    continue
                # Cache rejected security identities for this month too.
                if code in rejected:
                    continue
                extra = client.get("/equities/master", {"date": day, "code": code})
                snapshots.append(dict(date=day, code=code, rows=len(extra), kind="UNSEEN_BAR_CODE"))
                if any(is_ordinary_equity(r) for r in extra):
                    members[code] = dict(ticker=code, exchange="XTKS", currency="JPY", security_type="ORDINARY_EQUITY")
                else:
                    rejected.add(code)
            for row in rows:
                if str(row.get("Code", "")) in members:
                    writer.writerow(converted_bar(row))
                    bar_days.add(row.get("Date"))
                    count += 1
            print(f"{n}/{len(sessions)} {day}: raw_bars={len(rows)} members_union={len(members)}", flush=True)
    if not count:
        raise RuntimeError("NO_ORDINARY_CANDIDATE_BARS")
    temporary.replace(final_bars)
    availability = output / "availability.json"
    manifest = dict(provider="JQUANTS_V2_API", retrieved_at=datetime.now(timezone.utc).isoformat(),
        price_basis="RAW_OHLC", volume_basis="RAW_SHARES", raw_basis_evidence=SOURCE_DOCS,
        turnover_basis="ACTUAL_RAW_JPY", universe_point_in_time_status="PARTIAL",
        session_calendar_status="JQUANTS_MARKETS_CALENDAR_HOLDIV_1_OR_2",
        terms_status="USER_AUTHORIZED_JQUANTS_ACCOUNT_RESEARCH_ONLY",
        membership_method="DATED_MONTHLY_MASTER_UNION_PLUS_UNSEEN_BAR_CODE_LOOKUP; ProdCat=011; fifth character=0; pre/post-2022 TSE markets",
        pit_limitations=["Union membership, not daily as-of filtering", "Historical publication timestamps and correction vintages unavailable",
                         "Delisted coverage and code identity continuity not independently verified"],
        members=sorted(members.values(), key=lambda x: x["ticker"]), sessions=sessions,
        master_snapshots=snapshots, requested_period=[start, end], actual_bar_period=[min(bar_days), max(bar_days)],
        actual_session_count=len(bar_days), raw_bar_count=count, acquisition_status="COMPLETE",
        bars_csv_sha256=file_digest(final_bars),
        availability=json.loads(availability.read_text()) if availability.exists() else None)
    atomic_json(output / "manifest.json", manifest)
    print(f"DONE sessions={len(sessions)} members={len(members)} raw_rows={count}", flush=True)


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--from", dest="start", required=True, help="YYYY-MM-DD")
    p.add_argument("--to", dest="end", required=True, help="YYYY-MM-DD")
    p.add_argument("--output", required=True)
    p.add_argument("--rpm", type=int, default=5, help="Use 60 only for confirmed Light access; default 5")
    p.add_argument("--probe-only", action="store_true", help="Record API range evidence without full acquisition")
    args = p.parse_args()
    output = input_directory(args.output)
    client = Client(load_env(), args.rpm, output / "raw")
    if not args.probe_only and (output / "availability.json").exists():
        saved = json.loads((output / "availability.json").read_text(encoding="utf-8"))
        if saved.get("requested_period") != [args.start, args.end] or not saved.get("confirmed_by_successful_api_response"):
            raise RuntimeError("SAVED_RANGE_MISMATCH_RUN_PROBE_OR_USE_NEW_OUTPUT")
        start, end = saved["resolved_request_period"]
    else:
        start, end = discover_range(client, args.start, args.end, output)
    if args.probe_only:
        print(json.dumps(dict(status="RANGE_PROBED", available_period=[start, end]), ensure_ascii=False))
        return
    write_dataset(client, start, end, output)


if __name__ == "__main__":
    main()
