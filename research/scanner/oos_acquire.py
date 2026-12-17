"""Freeze-gated daily whole-market J-Quants Free acquisition; resumable."""
import argparse
import csv
import gzip
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path

from . import holdout as h
from .cross_source import file_hash, verify_freeze
from .jquants_ingest import (Client, ApiError, load_env, input_directory, atomic_json,
                             trading_sessions, first_sessions_by_month, is_ordinary_equity)
from .raw_schema import FIELDS, normalize_bar, normalize_ticker, factor_to_split

HERE=Path(__file__).resolve().parent


def legacy_day(path):
    """Known pre-resume ingester stored native AdjFactor in its misnamed split column.

    This migration preserves source OHLCV and factor, records the exact source hashes,
    and avoids reacquiring the successful 2026-07-24 ordinary-share snapshot.
    """
    manifest=json.loads((path/'manifest.json').read_text())
    if manifest.get('provider')!='JQUANTS_V2_API' or manifest.get('price_basis')!='RAW_OHLC' or len(manifest['sessions'])!=1:
        raise ValueError('LEGACY_JQUANTS_SOURCE_CONTRACT_MISMATCH')
    rows=[]
    with (path/'bars.csv').open(newline='') as stream:
        for raw in csv.DictReader(stream):
            factor=raw.get('adjustment_factor',raw.get('split'))
            row={f:raw.get(f,'') for f in FIELDS}
            row.update(ticker=normalize_ticker(raw['ticker'],'JQUANTS_V2_API'),adjustment_factor=factor,
                       source_adjustment_factor=factor,factor_source_session=raw['session_date'],split=factor_to_split(factor))
            rows.append(row)
    return manifest,rows


def acquire(run_id,output):
    target=h.destination(run_id);lock=verify_freeze(target)
    output=input_directory(output)
    if (output/'manifest.json').exists():
        saved=json.loads((output/'manifest.json').read_text())
        if saved.get('bars_csv_sha256')!=file_hash(output/'bars.csv'):raise ValueError('COMPLETE_TEST_INPUT_CHANGED')
        print('REUSED_COMPLETE_TEST_INPUT_NO_REQUESTS');return
    started=target/'test_acquisition_started.json'
    if started.exists():
        if json.loads(started.read_text())['spec_sha256']!=lock['sha256']:raise ValueError('ACQUISITION_SPEC_MISMATCH')
    else:
        h.write_json(started,dict(spec_sha256=lock['sha256'],started_at_utc=datetime.now(timezone.utc).isoformat(),
                                 test_performance_examined=False,mode='FREE_DAILY_ALL_CODES_RPM5'))
    cache=output/'raw';cache.mkdir(exist_ok=True)
    # Reuse previous complete raw pages by exact endpoint/parameter-derived filename.
    for prior in (HERE/'inputs'/'jquants_light_20261016'/'raw',):
        if prior.exists():
            for src in prior.glob('*.json.gz'):
                if not (cache/src.name).exists():shutil.copyfile(src,cache/src.name)
    client=Client(load_env(),5,cache)
    availability=output/'availability.json'
    if availability.exists():
        bounds=json.loads(availability.read_text())['provider_allowed_period']
    else:
        # Deliberately out-of-range date: discover current Free bounds without any code request.
        today=datetime.now().date().isoformat()
        try:
            rows=client.get('/equities/bars/daily',{'date':today})
        except ApiError as exc:
            if exc.status!=400 or not exc.allowed_period:raise
            bounds=exc.allowed_period
        else:
            raise ValueError('FREE_RANGE_DISCOVERY_REQUIRES_EXPLICIT_PROVIDER_BOUNDS')
        atomic_json(availability,dict(provider_allowed_period=bounds,confirmed_by_api_status=400,
                                    requested_probe_date=today,individual_ticker_requests=False))
    sessions=trading_sessions(client,*bounds)
    if len(sessions)<=65:raise ValueError('INSUFFICIENT_FREE_TEST_SESSIONS')
    legacy=HERE/'inputs'/'jquants_smoke_20261016'
    legacy_manifest=None;legacy_rows=[]
    if (legacy/'manifest.json').exists():legacy_manifest,legacy_rows=legacy_day(legacy)
    legacy_date=legacy_manifest['sessions'][0] if legacy_manifest else None
    members={}; snapshots=[]; master_days=first_sessions_by_month(sessions) | {sessions[-1]}
    actual_days=set(); all_codes=set(); count=0; reused=[]
    with (output/'bars.csv.tmp').open('w',encoding='utf-8',newline='') as stream:
        writer=csv.DictWriter(stream,fieldnames=FIELDS);writer.writeheader()
        for n,day in enumerate(sessions,1):
            if day==legacy_date:
                raw_rows=None
                normalized=legacy_rows
                reused.append(dict(session_date=day,source=str(legacy.resolve()),
                    bars_sha256=file_hash(legacy/'bars.csv'),manifest_sha256=file_hash(legacy/'manifest.json'),
                    native_factor_source='LEGACY_COLUMN_SPLIT_CONTAINED_API_ADJFACTOR',
                    scope='PREVIOUSLY_ACQUIRED_ORDINARY_SHARE_SNAPSHOT_ONLY'))
                for m in legacy_manifest['members']:members.setdefault(m['ticker'],m)
            else:
                raw_rows=client.get('/equities/bars/daily',{'date':day})
                normalized=None
            if day in master_days:
                master=client.get('/equities/master',{'date':day})
                snapshots.append(dict(requested_date=day,rows=len(master),kind='MONTHLY_PLUS_FINAL_WHOLE_MASTER'))
                for r in master:
                    if is_ordinary_equity(r):
                        code=normalize_ticker(r['Code'],'JQUANTS_V2_API')
                        members.setdefault(code,dict(ticker=code,exchange='XTKS',currency='JPY',security_type='ORDINARY_EQUITY'))
            if normalized is None:
                # Retain every raw security, including bars before its first monthly
                # master observation. Classification never drops price history.
                normalized=[normalize_bar(r,'JQUANTS_V2_API') for r in raw_rows]
            for row in normalized:
                writer.writerow(row);actual_days.add(row['session_date']);all_codes.add(row['ticker']);count+=1
            print(f'ACQUIRE {n}/{len(sessions)} {day} rows={len(normalized)} members={len(members)} requests={client.requests} cache_hits={client.cache_hits}',flush=True)
    (output/'bars.csv.tmp').replace(output/'bars.csv')
    for code in all_codes:
        members.setdefault(code,dict(ticker=code,exchange='XTKS',currency='JPY',security_type='NON_ORDINARY_OR_IDENTITY_UNKNOWN'))
    manifest=dict(provider='JQUANTS_V2_API',retrieved_at=datetime.now(timezone.utc).isoformat(),
        price_basis='RAW_OHLC',volume_basis='RAW_SHARES',turnover_basis='RAW_CLOSE_TIMES_RAW_VOLUME_PROXY',
        universe_point_in_time_status='PARTIAL',session_calendar_status='JQUANTS_MARKETS_CALENDAR_HOLDIV_1_OR_2',
        raw_basis_evidence=['https://jpx-jquants.com/en/spec/eq-bars-daily','https://jpx-jquants.com/en/spec/eq-master'],
        actual_bar_period=[min(actual_days),max(actual_days)],actual_session_count=len(actual_days),raw_bar_count=count,
        members=sorted(members.values(),key=lambda r:r['ticker']),sessions=sessions,
        requested_period=bounds,availability=json.loads(availability.read_text()),master_snapshots=snapshots,
        reused_legacy_dates=reused,bars_csv_sha256=file_hash(output/'bars.csv'),
        test_spec_sha256=lock['sha256'],local_only=True,individual_bar_ticker_requests=False,
        membership_method='DATED_MONTHLY_PLUS_FINAL_WHOLE_MASTER_UNION; ALL_BAR_CODES_RETAINED; NO_PRICE_OR_LIQUIDITY_SELECTION_IN_INGEST',
        historical_pit_limitations=['Static union, not daily membership', 'No historical publication/correction vintages',
                                   'Legacy one-day snapshot excluded nonordinary instruments before storage'],
        actual_trading_value_usage='RETAINED_FOR_QUALITY_ONLY_NEVER_UNIVERSE')
    atomic_json(output/'manifest.json',manifest)
    print('JQUANTS_FREE_ACQUISITION_COMPLETE',flush=True)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-id',required=True);parser.add_argument('--output',type=Path,required=True)
    a=parser.parse_args();acquire(a.run_id,a.output)


if __name__=='__main__':main()
