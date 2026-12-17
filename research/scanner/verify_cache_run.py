"""Independent arithmetic check for a Core/local yfinance cache run; read-only.

Does not import the harness's data, feature or evaluation calculations.
Run: python -m research.scanner.verify_cache_run research/scanner/runs/RUN_ID
"""
import csv
import hashlib
import json
import math
import statistics as stats
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo


def verify(run):
    run = Path(run)
    summary = json.loads((run/'summary.json').read_text())
    assert summary['dataset']['metadata']['input_kind'] == 'EXISTING_CORE_CACHE_FIXED_COHORT'
    config = summary['config']
    assert config['abnormal_move']['robust_window'] == 60
    assert config['abnormal_move']['excluded_recent_sessions'] == 5
    assert config['universe']['minimum_history_sessions'] == 66
    assert config['universe']['max_members'] >= len(summary['provenance'])
    sources = {}
    for ticker, reference in summary['provenance'].items():
        path = Path(reference['path'])
        assert hashlib.sha256(path.read_bytes()).hexdigest() == reference['sha256']
        with path.open(newline='') as stream:
            raw = list(csv.DictReader(stream))
        bars = {}
        for r in raw:
            day = datetime.fromisoformat(r['Date']).astimezone(ZoneInfo('Asia/Tokyo')).date().isoformat()
            values = [float(r[k]) for k in ('Open','High','Low','Close','Volume')]
            o,h,low,c,v = values
            valid = all(math.isfinite(x) for x in values) and min(o,low,c)>0 and low <= min(o,c)+1e-6 and h+1e-6 >= max(o,c)
            bars[day] = dict(o=o,h=h,low=low,c=c,v=v,oc=c/o-1 if valid else None, valid=valid)
        sources[ticker] = bars
    sessions = sorted({d for bars in sources.values() for d in bars})
    positions = {day:i for i,day in enumerate(sessions)}
    outcomes, daily, n_eligible, checked = [], defaultdict(list), 0, 0
    with (run/'stock_dates.jsonl').open() as stream:
        for line in stream:
            row = json.loads(line)
            day,ticker = row['session_date'],row['ticker']
            i = positions[day]
            bars = [sources[ticker].get(d) for d in sessions]
            history = bars[i-66:i] if i >= 66 else []
            eligible = len(history)==66 and all(b and b['valid'] for b in history)
            eligible = eligible and bars[i-1]['c'] >= config['universe']['minimum_price_jpy']
            if eligible:
                eligible = all(b['v']>0 for b in bars[i-21:i]) and stats.median(b['c']*b['v'] for b in bars[i-20:i]) >= config['universe']['minimum_median_turnover_jpy']
            assert (row['universe_status']=='ELIGIBLE') == bool(eligible), (ticker,day,'eligibility')
            if not eligible:
                continue
            n_eligible += 1
            current,prior = bars[i],bars[i-1]
            def near(a,b):
                assert math.isclose(a,b,rel_tol=1e-11,abs_tol=1e-12), (ticker,day,a,b)
            scale = max(stats.median(abs(b['oc']) for b in bars[i-65:i-5]),config['abnormal_move']['scale_floor'])
            previous_scale = max(stats.median(abs(b['oc']) for b in bars[i-66:i-6]),config['abnormal_move']['scale_floor'])
            near(row['features']['previous_abnormal']['B'],abs(prior['oc'])/previous_scale)
            near(row['features']['previous_volume_ratio'],prior['v']/max(stats.median(b['v'] for b in bars[i-21:i-1]),config['abnormal_move']['volume_floor']))
            past_range = stats.median((b['h']-b['low'])/b['o'] for b in bars[i-66:i-6])
            near(row['features']['previous_range_abnormal'],((prior['h']-prior['low'])/prior['o'])/max(past_range,config['abnormal_move']['range_scale_floor']))
            if current['valid']:
                gap,oc,cc = current['o']/prior['c']-1,current['oc'],current['c']/prior['c']-1
                near(row['gap'],gap); near(row['intraday_return'],oc); near(row['close_to_close_return'],cc)
                near((1+gap)*(1+oc)-1,cc)
                near(row['abnormal_move']['B'],abs(oc)/scale)
                outcomes.append((gap,oc,cc))
                checked += 1
            else:
                assert row['intraday_return'] is None
            daily[day].append(row)
    h0=summary['hypothesis_zero']
    for field,index in (('gap',0),('intraday',1),('close_to_close',2)):
        calculated=stats.mean(abs(r[index]) for r in outcomes)
        assert math.isclose(calculated,h0['distributions'][field]['mean_abs'],abs_tol=1e-12)
    gap_fraction=stats.mean(abs(r[0])>abs(r[1]) for r in outcomes)
    assert gap_fraction==h0['gap_exceeds_intraday_fraction']
    daily_results=defaultdict(list)
    for rows in daily.values():
        for top,setting in config['top_k'].items():
            k=min(len(rows),setting if isinstance(setting,int) else math.ceil(len(rows)*setting))
            for method in ('random','previous_abnormal','volume_ratio','range_abnormal','simple'):
                selected=sorted(rows,key=lambda r:(-r['scores']['B'][method],r['ticker']))[:k]
                observed=[r['abnormal_move']['B'] for r in selected if r['abnormal_move']['B'] is not None]
                daily_results[top,method].append(stats.mean(observed) if observed else None)
    for aggregate in summary['scanner_aggregate']:
        if aggregate['variant']=='B':
            values=daily_results[aggregate['top_k'],aggregate['method']]
            calculated=stats.mean(v for v in values if v is not None)
            assert math.isclose(calculated,aggregate['abnormal_mean'],abs_tol=1e-12)
    for name,expected in json.loads((run/'checksums.json').read_text()).items():
        assert hashlib.sha256((run/name).read_bytes()).hexdigest()==expected
    return dict(status='PASS',scope='EXISTING_LOCAL_CACHE_ONLY',eligible_stock_dates=n_eligible,
                independently_checked_outcomes=checked,baseline_features_checked=n_eligible,
                B_top_k_aggregates_checked=15,all_output_checksums_valid=True,
                note='Independent raw CSV eligibility/OC/Gap/CC/B scale/lag features and aggregate arithmetic; no PIT guarantee.')


if __name__=='__main__':
    print(json.dumps(verify(sys.argv[1]),ensure_ascii=False,indent=2))
