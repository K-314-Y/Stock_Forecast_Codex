"""In-memory diagnostics for small synthetic v2 samples; no ingestion or I/O."""

from decimal import Decimal, InvalidOperation

from .data import ContractError, TICKER, iso_date


NOTICE = ("CANDIDATE_ONLY; rights_verified=false; pit_verified=false; "
          "live_forward_eligible=false")
MAX_ROWS = 1000


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        return None
    text = str(value)
    if len(text) > 64:
        return None
    try:
        result = Decimal(text)
    except InvalidOperation:
        return None
    if not result.is_finite():
        return None
    return result if result == 0 or Decimal("1e-9") <= result <= Decimal("1e15") else None


def _reference(value):
    return isinstance(value, str) and bool(value.strip()) and len(value) <= 256


def preview(rows, *, allowed_tickers, evidence):
    """Return reason codes, without repairing, converting, or certifying input.

    rows must be a list of at most MAX_ROWS mappings. evidence contains
    rights_verified=True and storage_use_rights (a reference), plus bars keyed
    by (Code, Date). Each bar supplies independent raw_price, tick,
    split_coverage and exrt references, and the independently confirmed
    exrt_value. References are caller assertions, never opened or authenticated.
    """
    reasons = []
    issues = []

    def add(code, index=None):
        if code not in reasons:
            reasons.append(code)
        if index is not None:
            issues.append({"row": index, "reason": code})

    result = {"notice": NOTICE, "rights_verified": False, "pit_verified": False,
              "live_forward_eligible": False, "reason_codes": reasons, "issues": issues}
    evidence = evidence if isinstance(evidence, dict) else {}
    if (evidence.get("rights_verified") is not True
            or not _reference(evidence.get("storage_use_rights"))):
        add("STORAGE_USE_RIGHTS_UNCONFIRMED")
    if not isinstance(rows, list) or not rows:
        add("INVALID_OR_EMPTY_ROWS")
        return result
    if len(rows) > MAX_ROWS:
        add("PREVIEW_LIMIT_EXCEEDED")
        return result
    allowed = {t for t in allowed_tickers if isinstance(t, str)}
    bars = evidence.get("bars", {})
    bars = bars if isinstance(bars, dict) else {}
    seen = set()
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            add("INVALID_ROW", index)
            continue
        code, session = row.get("Code"), row.get("Date")
        valid_code = isinstance(code, str) and bool(TICKER.fullmatch(code))
        if not valid_code or code not in allowed:
            add("INELIGIBLE_TICKER", index)
        try:
            iso_date(session)
            valid_date = True
        except ContractError:
            valid_date = False
            add("INVALID_DATE", index)
        bar_evidence = {}
        if valid_code and valid_date:
            key = (code, session)
            if key in seen:
                add("DUPLICATE_CODE_DATE", index)
            seen.add(key)
            bar_evidence = bars.get(key, {})
            if not isinstance(bar_evidence, dict):
                bar_evidence = {}
        values = {}
        for field in ("O", "H", "L", "C", "Vo"):
            value = _number(row.get(field))
            values[field] = value
            if value is None or (value == 0 and field != "Vo"):
                add("RAW_MISSING_OR_INVALID", index)
            elif field == "Vo" and value == 0:
                add("ZERO_VOLUME", index)
        o, h, low, c = (values[f] for f in ("O", "H", "L", "C"))
        if all(v is not None and v > 0 for v in (o, h, low, c)):
            if not low <= min(o, c) <= max(o, c) <= h:
                add("OHLC_INCONSISTENT", index)
        factor = _number(row.get("AdjFactor"))
        if factor is None or factor == 0:
            add("ADJ_FACTOR_MISSING_OR_INVALID", index)
        elif factor != 1:
            add("ADJ_FACTOR_NOT_ONE", index)
        exrt = row.get("ExRT")
        expected = bar_evidence.get("exrt_value")
        explicit_none = ("ExRT" in row and exrt is None
                         and "exrt_value" in bar_evidence and expected is None)
        if ((not explicit_none and not isinstance(exrt, (str, bool, int, float))) or exrt == ""
                or not _reference(bar_evidence.get("exrt"))
                or type(exrt) is not type(expected) or exrt != expected):
            add("EXRT_UNCONFIRMED", index)
        for field, reason in (("raw_price", "RAW_PRICE_EVIDENCE_MISSING"),
                              ("tick", "TICK_EVIDENCE_MISSING"),
                              ("split_coverage", "SPLIT_EVIDENCE_MISSING")):
            if not _reference(bar_evidence.get(field)):
                add(reason, index)
    return result
