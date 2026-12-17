"""Offline, unadmitted Core6 candidates. No scoring, adjustment, or PIT inference."""
import argparse
from contextlib import ExitStack
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import subprocess
import time

from scripts.import_manual_jpx_offline import (
    Rejected, open_root, open_child, read_file, create_file, parse_day,
    unique_object, MAX_BYTES,
)

ROOT = Path(__file__).absolute().parents[1]
TICKERS = ('1605', '3197', '6857', '7203', '8306', '9433')
TEXT_CAP = 16 * 1024 * 1024
TIMEOUT = 20
PRICE = re.compile(r'(?:[0-9]+|[1-9][0-9]{0,2}(?:,[0-9]{3})+)\.[0-9]{2}')


def pdf_text(data):
    """Bound stdout while reading; no unbounded communicate or filesystem temp."""
    fd = os.memfd_create('jpx-public-pdf', os.MFD_CLOEXEC)
    try:
        view = memoryview(data)
        while view:
            n = os.write(fd, view)
            if n <= 0:
                raise Rejected('HOLD_PDF')
            view = view[n:]
        os.lseek(fd, 0, os.SEEK_SET)
        with subprocess.Popen(['/usr/bin/pdftotext', '-layout', '-', '-'],
                              stdin=fd, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, env={'LC_ALL': 'C.UTF-8'}) as proc:
            try:
                result = bytearray()
                deadline = time.monotonic() + TIMEOUT
                with selectors.DefaultSelector() as selector:
                    selector.register(proc.stdout, selectors.EVENT_READ)
                    while True:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0 or not selector.select(remaining):
                            raise Rejected('HOLD_PDF_TIMEOUT')
                        chunk = os.read(proc.stdout.fileno(), 65536)
                        if not chunk:
                            break
                        result.extend(chunk)
                        if len(result) > TEXT_CAP:
                            raise Rejected('HOLD_TEXT_LIMIT')
                if proc.wait(timeout=max(0.001, deadline-time.monotonic())):
                    raise Rejected('HOLD_PDF')
                return result.decode('utf-8', errors='strict')
            finally:
                if proc.poll() is None:
                    proc.kill()
                proc.wait()
    finally:
        os.close(fd)


def parse_text(text, day):
    if len(text.encode('utf-8')) > TEXT_CAP:
        raise Rejected('HOLD_TEXT_LIMIT')
    pages = text.split('\f')
    compact = re.sub(r'\s+', '', pages[0])
    if not all(s in compact for s in ('株式相場表', '立会市場普通取引',
                                      'AuctionTradesRegularWay', '内国株式', 'DomesticStock')):
        raise Rejected('HOLD_SECTION')
    records = {}
    ended = False
    for page_no, page in enumerate(pages, 1):
        # Explicit first-section terminator; never search subsequent markets.
        if 'Domestic Preferred Stock' in page:
            prefix = page.split('Domestic Preferred Stock', 1)[0]
            if re.search(r'^\s*(1605|3197|6857|7203|8306|9433)\b', prefix, re.MULTILINE):
                raise Rejected('HOLD_SECTION')
            ended = True
            break
        compact = re.sub(r'\s+', '', page)
        dates = re.findall(r'([0-9]{4})年([0-9]{1,2})月([0-9]{1,2})日', compact)
        if not dates or {(int(y), int(m), int(d)) for y,m,d in dates} != {(day.year,day.month,day.day)}:
            raise Rejected('HOLD_PDF_DAY')
        if not re.search(r'Open\s+High\s+Low\s+Close\s+Open\s+High\s+Low\s+Close\s+Final special quote', page):
            raise Rejected('HOLD_COLUMNS')
        if page_no > 1 and ('Auction Trades' in page or 'Domestic Stock' in page):
            raise Rejected('HOLD_SECTION')
        for line in page.splitlines():
            found = re.match(r'^\s*(1605|3197|6857|7203|8306|9433)(?=\s|[^0-9A-Za-z])', line)
            if not found:
                continue
            ticker = found[1]
            if ticker in records:
                raise Rejected('HOLD_DUPLICATE')
            row = re.fullmatch(r'\s*([0-9]{4})\s+100\s+([^\s]+)\s{2,}(.+?)\s*', line)
            if not row:
                raise Rejected('HOLD_COLUMNS')
            fields = row[3].split()
            if len(fields) != 13 or fields[8] != '－' or not all(PRICE.fullmatch(v) for v in fields[:8]):
                raise Rejected('HOLD_COLUMNS')
            values = [float(v.replace(',', '')) for v in fields[:8]]
            sessions = []
            for start in (0,4):
                o,h,l,c = values[start:start+4]
                if not 0 < l <= min(o,c) <= max(o,c) <= h:
                    raise Rejected('HOLD_RANGE')
                sessions.append(dict(zip(('open','high','low','close'), (o,h,l,c))))
            am,pm = sessions
            records[ticker] = dict(ticker=ticker, session_date=day.isoformat(),
                source_page=page_no, source_section='Auction Trades Regular Way / Domestic Stock',
                trading_unit_shares=100, currency='JPY', series_type='RAW_OHLC',
                morning=am, afternoon=pm, open=am['open'], close=pm['close'],
                high=max(am['high'],pm['high']), low=min(am['low'],pm['low']),
                corporate_action_status='UNKNOWN', source_code_annotation='NONE_VISIBLE')
    if not ended or set(records) != set(TICKERS):
        raise Rejected('HOLD_INCOMPLETE')
    return [records[t] for t in TICKERS]


def encode(value):
    return (json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)+'\n').encode()


def capture(day_text, dry_run=False):
    day = parse_day(day_text)
    with ExitStack() as stack:
        root = stack.enter_context(open_root(ROOT))
        local = stack.enter_context(open_child(root, 'local_results'))
        inbox = stack.enter_context(open_child(local, 'manual_jpx_inbox', private=True))
        source = stack.enter_context(open_child(inbox, day_text, private=True))
        data = read_file(source, f'stq_{day:%Y%m%d}.pdf', MAX_BYTES, private=True)
        raw_receipt = read_file(source, 'receipt.json', 16384, private=True)
        receipt = json.loads(raw_receipt, object_pairs_hook=unique_object)
        digest = hashlib.sha256(data).hexdigest()
        if (not isinstance(receipt, dict) or receipt.get('source_session') != day_text
                or type(receipt.get('bytes')) is not int or receipt['bytes'] != len(data)
                or receipt.get('sha256') != digest):
            raise Rejected('HOLD_RECEIPT')
        if not data.startswith(b'%PDF-'):
            raise Rejected('HOLD_PDF_MAGIC')
        records = parse_text(pdf_text(data), day)
        candidate = dict(schema_version='local-core6-candidate-v1', status='LOCAL_CANDIDATE_ONLY',
            session_date=day_text, source_sha256=digest,
            receipt_sha256=hashlib.sha256(raw_receipt).hexdigest(), source_bytes=len(data),
            market_data_rights='UNKNOWN', corporate_action_status='UNKNOWN',
            training_allowed=False, scoring_allowed=False, PIT_verified=False,
            source_publication_at=None, source_publication_status='UNKNOWN',
            full_day_rule='open=morning.open;close=afternoon.close;high=max(session highs);low=min(session lows)',
            records=records)
        candidate['candidate_content_sha256'] = hashlib.sha256(encode(candidate)).hexdigest()
        try:
            output = stack.enter_context(open_child(local, 'jpx_core6_candidates', private=True))
        except FileNotFoundError:
            if dry_run:
                return 'DRY_RUN'
            try:
                os.mkdir('jpx_core6_candidates', 0o700, dir_fd=local)
                os.fsync(local)
            except FileExistsError:
                pass
            output = stack.enter_context(open_child(local, 'jpx_core6_candidates', private=True))
        try:
            dest = stack.enter_context(open_child(output, day_text, private=True))
        except FileNotFoundError:
            dest = None
        if dest is not None:
            try:
                saved = json.loads(read_file(dest, 'candidate.json', 65536, private=True), object_pairs_hook=unique_object)
                observed = saved.pop('local_extracted_at_utc')
                if datetime.fromisoformat(observed).utcoffset().total_seconds() != 0 or saved != candidate:
                    raise ValueError()
            except (OSError, ValueError, TypeError, KeyError, AttributeError, Rejected):
                raise Rejected('CONFLICT') from None
            return 'ALREADY_CAPTURED'
        if dry_run:
            return 'DRY_RUN'
        try:
            os.mkdir(day_text, 0o700, dir_fd=output)
        except FileExistsError:
            raise Rejected('CONFLICT') from None
        os.fsync(output)
        dest = stack.enter_context(open_child(output, day_text, private=True))
        candidate['local_extracted_at_utc'] = datetime.now(timezone.utc).isoformat()
        create_file(dest, 'candidate.json', encode(candidate))
        return 'CAPTURED'


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Rejected('HOLD_ARGUMENTS')


def main(argv=None):
    try:
        parser = Parser(add_help=False, allow_abbrev=False)
        parser.add_argument('--day', required=True)
        parser.add_argument('--dry-run', action='store_true')
        args = parser.parse_args(argv)
        status = capture(args.day, args.dry_run)
    except Rejected as exc:
        status = str(exc)
    except Exception:
        status = 'HOLD_FAILURE'
    ok = status in ('CAPTURED','ALREADY_CAPTURED','DRY_RUN')
    print(json.dumps(dict(status=status, record_count=6 if ok else 0,
                          saved_count=int(status == 'CAPTURED')), sort_keys=True))
    return 0 if ok else 1


if __name__ == '__main__':
    raise SystemExit(main())
