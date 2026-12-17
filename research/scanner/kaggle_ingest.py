"""Local-only Kaggle conversion. Retain duplicates; never select a winning row."""
import argparse
import csv
import hashlib
import json
import sqlite3
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .jquants_ingest import atomic_json, input_directory
from .raw_schema import FIELDS, normalize_bar, normalize_ticker

FILES = ('train_files/stock_prices.csv', 'train_files/secondary_stock_prices.csv',
         'supplemental_files/stock_prices.csv', 'supplemental_files/secondary_stock_prices.csv')
RAW = ('Open', 'High', 'Low', 'Close', 'Volume', 'AdjustmentFactor')


def sha(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def holiday_check(sessions, holiday_csv):
    holidays = set()
    with Path(holiday_csv).open(encoding='cp932', newline='') as stream:
        reader = csv.reader(stream); next(reader)
        for row in reader:
            y, m, d = map(int, row[0].split('/'))
            holidays.add(date(y, m, d))
    first, last = map(date.fromisoformat, (sessions[0], sessions[-1]))
    expected = set()
    day = first
    while day <= last:
        if day.weekday() < 5 and day not in holidays and not (day.month == 1 and day.day <= 3) and not (day.month == 12 and day.day == 31):
            expected.add(day.isoformat())
        day += timedelta(days=1)
    return dict(expected_but_unobserved=sorted(expected-set(sessions)),
                observed_on_closed_day=sorted(set(sessions)-expected),
                observed_session_count=len(sessions), expected_session_count=len(expected),
                holiday_csv_sha256=sha(holiday_csv),
                evidence=['https://www8.cao.go.jp/chosei/shukujitsu/syukujitsu.csv',
                          'https://www.jpx.co.jp/english/corporate/about-jpx/calendar/index.html'])


def build(source, output, holidays):
    source, output = Path(source), input_directory(output)
    source_hashes = {name: sha(source/name) for name in FILES + ('stock_list.csv', 'data_specifications/stock_price_spec.csv')}
    saved = None
    if (output/'manifest.json').exists():
        manifest=json.loads((output/'manifest.json').read_text())
        if manifest['source_hashes'] != source_hashes or manifest['bars_csv_sha256'] != sha(output/'bars.csv'):
            raise ValueError('COMPLETE_KAGGLE_INPUT_CHANGED')
        if manifest.get('normalization_version') == 'RAW_SCHEMA_V2_EFFECTIVE_FACTOR_ALIGNMENT':
            print('REUSED_COMPLETE_KAGGLE_DATASET'); return
        saved=manifest
    dbpath=output/'concat.sqlite'
    db=sqlite3.connect(dbpath)
    if saved:
        profiles=saved['source_profiles']
    else:
        db.execute('DROP TABLE IF EXISTS raw')
        db.execute('CREATE TABLE raw (day TEXT, code TEXT, o TEXT, h TEXT, l TEXT, c TEXT, vo TEXT, factor TEXT, source TEXT, line INTEGER, signature TEXT)')
        profiles=[]
        for name in FILES:
            counts=Counter(); first=last=None; batch=[]; n=0
            with (source/name).open(encoding='utf-8',newline='') as stream:
                for line,row in enumerate(csv.DictReader(stream),2):
                    day,code=row['Date'],row['SecuritiesCode']
                    n+=1; first=min(first or day,day); last=max(last or day,day);counts[day]+=1
                    values=[row[k] for k in RAW]
                    signature=hashlib.sha256(json.dumps(values,separators=(',',':')).encode()).hexdigest()
                    batch.append((day,code,*values,name,line,signature))
                    if len(batch)>=10000:
                        db.executemany('INSERT INTO raw VALUES (?,?,?,?,?,?,?,?,?,?,?)',batch);batch=[]
                if batch:db.executemany('INSERT INTO raw VALUES (?,?,?,?,?,?,?,?,?,?,?)',batch)
            db.commit()
            profiles.append(dict(file=name,rows=n,actual_period=[first,last],sessions=len(counts)))
            print(f'LOADED {name} rows={n} period={first}..{last}',flush=True)
        db.execute('CREATE INDEX raw_key ON raw(day,code)');db.commit()
    duplicates=[dict(session_date=d,source_ticker=c,rows=n,distinct_raw_versions=v)
                for d,c,n,v in db.execute('SELECT day,code,COUNT(*),COUNT(DISTINCT signature) FROM raw GROUP BY day,code HAVING COUNT(*)>1')]
    atomic_json(output/'duplicates.json',dict(duplicate_keys=len(duplicates),conflicting_keys=sum(r['distinct_raw_versions']>1 for r in duplicates),
                                             policy='ALL_ROWS_RETAINED_HARNESS_INVALIDATES_DUPLICATE_SLOT',keys=duplicates))
    identities={}
    with (source/'stock_list.csv').open(encoding='utf-8',newline='') as stream:
        for r in csv.DictReader(stream):
            ticker=normalize_ticker(r['SecuritiesCode'],'KAGGLE_JPX_COMPETITION')
            # Product identity only: never use the market section, size/rank, or Universe0.
            # Static identity is not proof of historical PIT membership.
            domestic='Domestic' in r['Section/Products'] and ticker.endswith('0')
            identities[ticker]=dict(name=r['Name'],ordinary_candidate=domestic)
    all_days=[r[0] for r in db.execute('SELECT DISTINCT day FROM raw ORDER BY day')]
    prior_session={d:all_days[i-1] if i else None for i,d in enumerate(all_days)}
    duplicate_set={(r['session_date'],r['source_ticker']) for r in duplicates}
    previous={}
    for code,day,factor in db.execute("SELECT r.code,r.day,r.factor FROM raw r JOIN (SELECT code,MAX(day) AS last_day FROM raw WHERE day<'2020-01-01' GROUP BY code) x ON r.code=x.code AND r.day=x.last_day"):
        previous[code]=(day,factor)
    count=0; days=set(); codes=set(); unknown=[]
    temporary=output/'bars.csv.tmp'
    with temporary.open('w',encoding='utf-8',newline='') as stream:
        writer=csv.DictWriter(stream,fieldnames=FIELDS);writer.writeheader()
        for d,c,o,h,l,close,vo,factor,name,line in db.execute("SELECT day,code,o,h,l,c,vo,factor,source,line FROM raw WHERE day >= '2020-01-01' AND day <= '2022-06-24' ORDER BY day,code,source,line"):
            raw=dict(Date=d,SecuritiesCode=c,Open=o,High=h,Low=l,Close=close,Volume=vo,AdjustmentFactor=factor)
            prior=previous.get(c)
            aligned=prior if prior and prior[0]==prior_session[d] else None
            try: row=normalize_bar(raw,'KAGGLE_JPX_COMPETITION', aligned[1] if aligned else None, aligned[0] if aligned else None)
            except ValueError:
                unknown.append(dict(source=name,line=line,code=c));continue
            if d=='2020-10-01':row['halted']='TRUE'
            writer.writerow(row);count+=1;days.add(d);codes.add(row['ticker'])
            previous[c]=(d,None if (d,c) in duplicate_set else factor)
    if unknown:
        atomic_json(output/'unknown_tickers.json',unknown)
        raise ValueError('UNKNOWN_KAGGLE_TICKER_FORMAT_NO_CONVERSION')
    temporary.replace(output/'bars.csv')
    sessions=sorted(days)
    calendar=holiday_check(sessions,holidays)
    members=[]
    for code in sorted(codes):
        identity=identities.get(code,{})
        members.append(dict(ticker=code,exchange='XTKS',currency='JPY',
                            security_type='ORDINARY_EQUITY' if identity.get('ordinary_candidate') else 'NON_ORDINARY_OR_IDENTITY_UNKNOWN'))
    manifest=dict(provider='KAGGLE_JPX_COMPETITION',retrieved_at=datetime.now(timezone.utc).isoformat(),
        price_basis='RAW_OHLC',volume_basis='RAW_SHARES',turnover_basis='RAW_CLOSE_TIMES_RAW_VOLUME_PROXY',
        universe_point_in_time_status='PARTIAL',session_calendar_status='OBSERVED_UNION_CROSSCHECKED_CABINET_HOLIDAYS_AND_JPX_CLOSURE_RULES',
        raw_basis_evidence=[str((source/'data_specifications/stock_price_spec.csv').resolve()),
                            'https://www.kaggle.com/competitions/jpx-tokyo-stock-exchange-prediction/data'],
        normalization_version='RAW_SCHEMA_V2_EFFECTIVE_FACTOR_ALIGNMENT',
        factor_alignment='KAGGLE_NATIVE_FACTOR_ON_CUM_RIGHTS_ROW_APPLIES_NEXT_EXCHANGE_SESSION; NATIVE_PRESERVED_SEPARATELY; FIRST_ROW_UNKNOWN_NOT_IMPUTED',
        requested_period=['2020-01-01','2022-06-24'],actual_bar_period=[sessions[0],sessions[-1]],actual_session_count=len(sessions),
        raw_bar_count=count,members=members,sessions=sessions,source_profiles=profiles,source_hashes=source_hashes,
        bars_csv_sha256=sha(output/'bars.csv'),local_only=True,
        stock_list_usage=dict(identity_fields=['SecuritiesCode','Name','Section/Products: DOMESTIC_SECURITY_IDENTITY_ONLY'],
            prohibited_fields_used=False,market_section_used_for_selection=False,
            identity_limitation='Domestic security identity extracted only; no historical as-of membership guarantee'),
        ignored_future_columns=['Target','ExpectedDividend','Universe0','NewIndexSeriesSize','MarketCapitalization','NewMarketSegment'],
        calendar_check=calendar,market_halt_20201001='PRESERVED_SESSION_RAW_OHLC_MISSING_VOLUME_ZERO_NOT_IMPUTED')
    atomic_json(output/'manifest.json',manifest)
    db.close()
    print(json.dumps(dict(status='KAGGLE_NORMALIZED',sessions=len(sessions),tickers=len(codes),rows=count,
                          duplicate_keys=len(duplicates),calendar=calendar),ensure_ascii=False),flush=True)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source',type=Path,required=True);parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--holidays',type=Path,required=True)
    a=parser.parse_args();build(a.source,a.output,a.holidays)


if __name__=='__main__':main()
