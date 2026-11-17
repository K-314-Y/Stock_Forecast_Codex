"""Isolated, in-memory research audit. Supervising Gemini: CONDITIONAL GO.

Local byte agreement is not official authenticity, rights, PIT or model eligibility.
No integration, persistence, network, imputation, or automatic admission.
"""
import sys
sys.dont_write_bytecode = True
from pathlib import Path
WORKSPACE = Path(__file__).absolute().parents[1]
REPO = Path(__file__).absolute().parents[3]
sys.path[:0] = [str(WORKSPACE), str(REPO)]
import hashlib
import json
import math
import os
import re
import stat
from datetime import date
from scripts import v7_jpx_pdf_candidate_offline as pdf
from scripts.import_manual_jpx_offline import Rejected, unique_object

LIMIT = 8 * 1024 * 1024
GUIDE_URLS = [
    'https://www.jpx.co.jp/markets/statistics-equities/daily/01.html',
    'https://port.jpx.co.jp/jpxhp/portdocs/beginner_a_03.html',
]
# Exact immutable predecessor bytes, not external authenticity anchors.
CANDIDATE_HASHES = {'2026-09-14': '9fed844ac1ae7789c85f37e3fde055ca5c40e68c35352e6c4ddb19128d817917', '2026-09-16': 'f188ed230801e6fc3ce1c783fc9e5145dc955301aef18a69e5b3b184dc40a3f5', '2026-09-17': '3499ac4451ac8c18090247f8a667cd7ba4fb8e3a74110a6efa0c8f1f8b96abfc', '2026-09-30': '8d3932a544f28051d9f6c3e5f292ef678c3c780e9f3f82b5cb07ae8be1339692'}
DAYS = tuple(CANDIDATE_HASHES)
SOURCES = {d: (Path.home() / 'ダウンロード' if d == '2026-09-30'
               else REPO / 'data/outcome_input/manual_jpx') /
           ('stq_' + d.replace('-', '') + '.pdf') for d in DAYS}


def require(ok):
    if not ok:
        raise Rejected('RESEARCH_AUDIT_REJECTED')


def sha(data):
    return hashlib.sha256(data).hexdigest()


def read_only(path, limit=LIMIT):
    """Traverse every component without symlinks; stable bounded regular FD."""
    path = Path(path)
    require(path.is_absolute() and '..' not in path.parts)
    fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                            dir_fd=fd)
            os.close(fd)
            fd = child
        source = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                         dir_fd=fd)
        try:
            before = os.fstat(source)
            require(stat.S_ISREG(before.st_mode) and 0 < before.st_size <= limit)
            data = bytearray()
            while len(data) <= limit:
                chunk = os.read(source, min(65536, limit + 1 - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
            after = os.fstat(source)
            entry = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
            fingerprint = lambda s: (s.st_dev, s.st_ino, s.st_size,
                                     s.st_mtime_ns, s.st_ctime_ns, s.st_mode)
            require(fingerprint(before) == fingerprint(after) == fingerprint(entry)
                    and len(data) == before.st_size)
            return bytes(data)
        finally:
            os.close(source)
    finally:
        os.close(fd)


def one_session(line, ticker):
    match = re.fullmatch(r'\s*' + re.escape(ticker) +
                        r'\s+(D\s+)?100\s+\S+\s{2,}(.+?)\s*', line)
    require(match is not None)
    fields = match[2].split()
    require(len(fields) == 13 and fields[8] == '－')
    blocks = (fields[:4], fields[4:8])
    empty = [all(x == '－' for x in block) for block in blocks]
    require(empty in ([True, False], [False, True]))
    active = 1 if empty[0] else 0
    require(all(pdf.PRICE.fullmatch(x) for x in blocks[active]))
    values = [float(x.replace(',', '')) for x in blocks[active]]
    o, h, low, c = values
    require(all(math.isfinite(x) and x > 0 for x in values)
            and low <= min(o, c) <= max(o, c) <= h)
    return dict(zip(('open', 'high', 'low', 'close'), values)), ('morning', 'afternoon')[active]


def derive(day, candidate, text):
    require(day in DAYS and candidate.get('day') == candidate.get('session_date') == day)
    require(candidate.get('status') == 'UNVERIFIED_RESEARCH_ONLY'
            and candidate.get('source_publication_status') == 'UNKNOWN'
            and candidate.get('market_data_rights') == 'UNKNOWN'
            and candidate.get('adjusted_price_status') == 'PENDING')
    require(all(candidate.get(k) is False for k in
                ('training_allowed', 'scoring_allowed', 'official_allowed', 'PIT_verified')))
    codes = candidate['fixed_pilot_codes']
    require(len(codes) == 30 and sha(pdf.pilot.q.encoded(codes)) == pdf.COHORT_SHA
            and candidate['fixed_pilot_sha256'] == pdf.COHORT_SHA)
    targets = [(i, c) for i, c in enumerate(codes, 1) if i not in (15, 17)]
    require(candidate['target_codes'] == [c for _, c in targets])
    # Original parser validates first section, all page dates/headers and duplicates.
    parsed = pdf.parse_text(text, date.fromisoformat(day), targets)
    require(parsed == candidate['records'])
    held = [r for r in parsed if r['status'] == 'HELD']
    require(len(held) == candidate['held_count'] == 1
            and candidate['held'] == [dict(pilot_position=held[0]['pilot_position'],
                                           reason=held[0]['held_reason'])])
    row = held[0]
    missing = 'afternoon' if day == '2026-09-30' else 'morning'
    require(row['held_reason'] == 'INCOMPLETE_OR_INVALID_' + missing.upper()
            and row['source_section'] == pdf.SECTION
            and type(row['source_page']) is int and row['source_page'] > 0)
    pages = text.split('\f')
    require(row['source_page'] <= len(pages))
    lines = [line for line in pages[row['source_page']-1].splitlines()
             if re.match(r'^\s*' + re.escape(row['jpx_code']) + r'\s+', line)]
    require(len(lines) == 1)
    values, session = one_session(lines[0], row['jpx_code'])
    require(session != missing)
    return dict(values, status='RESEARCH_ONLY_ONE_SESSION_DERIVED',
        training_allowed=False, scoring_allowed=False, preregistration_allowed=False,
        official_allowed=False, PIT_verified=False, rights_verified=False,
        corporate_action_verified=False, adjusted_price_status='PENDING',
        market_data_rights='UNKNOWN', source_provenance='LOCAL_HASH_MATCH_NOT_AUTHENTICATED',
        source_sha256=candidate['source_sha256'], single_session=session,
        guide_urls=list(GUIDE_URLS))


def audit_day(day):
    require(day in DAYS)
    path = WORKSPACE / 'market_inputs/v7_jpx_legacy_daily' / day / 'candidate.json'
    original = read_only(path, 262144)
    require(sha(original) == CANDIDATE_HASHES[day])
    candidate = json.loads(original, object_pairs_hook=unique_object)
    data = read_only(SOURCES[day])
    require(data.startswith(b'%PDF-') and sha(data) == candidate['source_sha256']
            and len(data) == candidate['source_bytes'])
    derived = derive(day, candidate, pdf.pdf_text(data))
    require(read_only(path, 262144) == original and read_only(SOURCES[day]) == data)
    return derived


def run():
    """Only this safe aggregate crosses the public output boundary."""
    rows = []
    for day in DAYS:
        record = audit_day(day)
        rows.append(dict(day=day, held_count=1, derived_research_candidate_count=1,
                         missing_session='afternoon' if record['single_session'] == 'morning'
                         else 'morning', unchanged_original_hashes=True))
    return dict(days=rows, total=4)


if __name__ == '__main__':
    try:
        print(json.dumps(run(), sort_keys=True))
    except Exception:
        print(json.dumps({'audit_failed': True}))
        raise SystemExit(1) from None
