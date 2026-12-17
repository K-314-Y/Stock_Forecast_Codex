"""Kaggle Development -> frozen specification -> independent J-Quants OOS.

Existing Scanner/Universe/metrics functions are called without changing definitions.
Only phase wiring, storage caches, and supplemental reporting are added.
"""
import argparse
from array import array
import functools
import gzip
import hashlib
import json
import math
import statistics as stats
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from . import data, holdout as h, holdout_data as hd, holdout_metrics as hm
from .jquants_ingest import atomic_json

HERE=Path(__file__).resolve().parent
SOURCE_FILES=('holdout.py','holdout_data.py','holdout_metrics.py','data.py','features.py',
              'raw_schema.py','kaggle_ingest.py','jquants_ingest.py','jquants_quality.py','cross_source.py','oos_acquire.py')


def file_hash(path):
    with Path(path).open('rb') as stream:return hashlib.file_digest(stream,'sha256').hexdigest()


def source_hashes():return {name:file_hash(HERE/name) for name in SOURCE_FILES}


def timestamp_cache():
    # Pure timestamp parsing is shared across millions of repeated session labels.
    if not hasattr(data.aware,'cache_info'):
        cached=functools.lru_cache(maxsize=65536)(data.aware)
        data.aware=hd.aware=cached


def load_panel_input(path):
    # Storage only: intern repeated identifiers/flags before the unchanged parser.
    # This avoids millions of duplicate UNKNOWN/date/ticker string objects.
    original=hd.bar
    def compact(raw,day,provenance):
        raw['ticker']=sys.intern(raw['ticker'])
        for f in ('open_time','opening_unavailable','special_quote','limit_up','limit_down','halted'):
            if raw.get(f):raw[f]=sys.intern(raw[f])
        return original(raw,sys.intern(day),provenance)
    hd.bar=compact
    try:return hd.load_raw(path/'bars.csv',path/'manifest.json')
    finally:hd.bar=original


class CachedPanel(hd.Panel):
    """Memoize the original scale calculation, retaining exact IEEE double values."""
    def __init__(self,dataset,config):
        super().__init__(dataset,config)
        self._scale_values={t:array('d',[math.nan])*(3*len(self.sessions)) for t in self.tickers}
        self._scale_ready={t:bytearray(len(self.sessions)) for t in self.tickers}

    def scales(self,ticker,i):
        values=self._scale_values[ticker]
        if not self._scale_ready[ticker][i]:
            raw=super().scales(ticker,i)
            for j,v in enumerate(('A','B','C')):values[3*i+j]=raw[v] if raw[v] is not None else math.nan
            self._scale_ready[ticker][i]=1
        return {v:None if math.isnan(values[3*i+j]) else values[3*i+j] for j,v in enumerate(('A','B','C'))}


def extended_metrics(rows):
    for r in rows:
        known, selected=r['selected_observed_n'],r['selected_n']
        r['large_move_precision']=r['large_move_hits']/known if known else None
        r['large_move_precision_lower']=r['large_move_hits']/selected if selected else None
        r['large_move_precision_upper']=(r['large_move_hits']+r['selected_missing_n'])/selected if selected else None
        base=r['universe_large_moves']/r['universe_observed_n'] if r['universe_observed_n'] else None
        r['universe_large_move_rate']=base
        r['enrichment']=r['large_move_precision']/base if base and r['large_move_precision'] is not None else None
    return rows


def aggregate(rows):
    result=hm.aggregate(rows)
    index=defaultdict(list)
    for r in rows:
        for p in (r['period'],'ALL'):index[(r['phase'],p,r['method'],r['top_k'])].append(r)
    for a in result:
        group=index[a['phase'],a['period'],a['method'],a['top_k']]
        for f in ('large_move_precision','large_move_precision_lower','large_move_precision_upper','enrichment','universe_large_move_rate'):
            a[f]=hm.mean([r[f] for r in group])
    return result


def metadata_counts(coverage):
    return dict(median_eligible=stats.median(r['universe_n'] for r in coverage['counts']),
                median_scorable=stats.median(r['scorable_n'] for r in coverage['counts']),
                calendar_evaluation_sessions=len(coverage['counts']))


def adoption_decision(daily,paired,dev_baseline,policy,first_test_session):
    # Fixed before Test: the 66-slot Range lookback makes i=65 unscorable.
    # Preserve that calendar slot in metrics, paired differences and bootstrap.
    # The coverage gate is applied to scoring opportunities; it must not be
    # made impossible solely by the mandated 65-session burn-in boundary.
    coverage_daily=[r for r in daily if not (r['session_date']==first_test_session and r['scorable_n']==0)]
    result=hm.decision(coverage_daily,paired,dev_baseline,policy)
    result['structural_initial_unscorable_session']=first_test_session
    result['initial_session_preserved_in_metrics_paired_and_bootstrap']=True
    result['coverage_gate_excludes_only_structurally_unscorable_initial_session']=True
    return result


def verify_freeze(target):
    lock=json.loads((target/'spec_freeze.json').read_text())
    spec=lock['specification']
    if h.spec_digest(spec)!=lock['sha256'] or source_hashes()!=spec['code_hashes'] or h.config()!=spec['config']:
        raise ValueError('FROZEN_SPEC_OR_CODE_CHANGED')
    for rel,expected in json.loads((target/'dev_checksums.json').read_text()).items():
        if file_hash(target/rel)!=expected:raise ValueError('FROZEN_DEV_ARTIFACT_CHANGED')
    for name,expected in spec['development_input_hashes'].items():
        if file_hash(Path(spec['development_input'])/name)!=expected:raise ValueError('FROZEN_KAGGLE_INPUT_CHANGED')
    return lock


def develop(run_id,input_path):
    target=h.destination(run_id)
    if target.exists():raise FileExistsError('CREATE_ONLY_RESEARCH_RUN')
    timestamp_cache()
    dataset=load_panel_input(input_path)
    if dataset['metadata']['turnover_basis']!='RAW_CLOSE_TIMES_RAW_VOLUME_PROXY':raise ValueError('COMMON_PROXY_REQUIRED')
    panel=CachedPanel(dataset,h.config())
    sessions=panel.sessions[65:]
    print(f'DEV_PANEL_READY tickers={len(panel.tickers)} sessions={len(panel.sessions)}',flush=True)
    diagnostics=h.health_diagnostics(panel,sessions)
    target.mkdir(parents=True)
    h.write_json(target/'dev_scale_diagnostics.json',diagnostics)
    print('DEV_SCALE_SELECTED '+diagnostics['selected_variant'],flush=True)
    daily,coverage=h.run_phase(panel,sessions,diagnostics['selected_variant'],'Dev',target/'dev')
    extended_metrics(daily)
    best,scores=hm.strongest_baseline(daily)
    h.write_csv(target/'dev'/'daily_metrics.csv',daily)
    h.write_csv(target/'dev'/'daily_paired_differences.csv',hm.paired_differences(daily,best))
    h.write_json(target/'dev'/'summary.json',dict(aggregate=aggregate(daily),coverage=coverage,counts=metadata_counts(coverage)))
    spec=dict(version='KAGGLE_DEV_JQUANTS_FREE_OOS_V1',config=h.config(),selected_variant=diagnostics['selected_variant'],
        selected_floor=diagnostics['scale_floor'],scale_health_acceptable=diagnostics['acceptable'],dev_baseline=best,
        dev_baseline_scores=scores,development_input=str(input_path.resolve()),
        development_input_hashes={name:file_hash(input_path/name) for name in ('bars.csv','manifest.json','data_quality.json')},
        dev_burn_in=panel.sessions[:65],dev_evaluation_sessions=sessions,
        code_hashes=source_hashes(),test_protocol=dict(source='JQUANTS_FREE_CURRENT_API_RANGE',warmup_sessions=65,
            evaluation='ALL_ACTUAL_SESSIONS_AFTER_FIRST_65',internal_60_40_split_used=False,
            turnover_basis='RAW_CLOSE_TIMES_RAW_VOLUME_PROXY',periods=4,
            no_gap_fill_between_sources=True,no_specification_change_after_test=True,
            first_post_burn_in_unscorable_session='PRESERVE_CALENDAR_SLOT_NO_BACKFILL_NO_EXTRA_BURN_IN'),
        ticker_schema='FIVE_CHAR_JPX_CODE; Kaggle 4-char appends class 0; JQuants 5-char preserves class',
        adjustment_policy='SHARED_RAW_SCHEMA_AND_FACTOR_TO_SPLIT; KAGGLE_PRIOR_SESSION_NATIVE_FACTOR_JQUANTS_SAME_SESSION_NATIVE_FACTOR; SOURCE_FACTOR_PRESERVED; RAW_INTRADAY_RANGE; EXISTING_SPLIT_GAP_CC_NULL_POLICY',
        storage_cache='REPEATED_STRING_INTERNING_PURE_TIMESTAMP_AND_BIT_EXACT_ORIGINAL_SCALE_MEMOIZATION',
        adoption_policy='HOLDOUT_CONSERVATIVE_GATES_INCLUDING_5_PERCENT_AND_ALL_THREE_BASELINES; INITIAL_STRUCTURAL_UNSCORABLE_SLOT_EXCLUDED_FROM_COVERAGE_GATE_ONLY_RETAINED_IN_PAIRED_BOOTSTRAP',
        historical_pit='PARTIAL',test_performance_read=False,official_integration=False,ml_implemented=False)
    lock=dict(specification=spec,sha256=h.spec_digest(spec),frozen_at_utc=datetime.now(timezone.utc).isoformat())
    h.write_json(target/'spec_freeze.json',lock)
    with (target/'SPEC_FREEZE.md').open('x') as stream:
        stream.write('# Kaggle Development specification freeze\n\n'+
            f"Frozen UTC: {lock['frozen_at_utc']}\n\nSHA256: {lock['sha256']}\n\n"+
            f"Denominator: {spec['selected_variant']}; floor: {spec['selected_floor']}; Dev strongest baseline: {best}.\n\n"+
            'Raw Close>=500 JPY; 20-session median Raw Close x Raw Volume>=500 million JPY; history>=65 sessions; liquidity top500.\n\n'+
            'Simple=equal-weight mean of three cross-sectional feature percentiles. Existing three baselines and Random unchanged.\n\n'+
            'Top10/Top5% primary; Top3 reference. Large Move>=2. Test first65 sessions burn-in only; then four chronological periods.\n\n'+
            'No Kaggle/J-Quants history concatenation. All post-burn-in Kaggle sessions are Development; no internal 60/40 split.\n\n'+
            'Existing adoption gates retained: positive daily paired mean/median measures, >=3/4 periods, >=5% improvement, positive bootstrap lower bound, and coverage gates.\n\n'+
            'Range requires 66 prior slots: preserve/report the initial post-burn-in unscorable slot in all daily metrics, paired differences and bootstrap. Exclude this structural initial slot only from the coverage gate. Burn-in remains exactly65.\n\n'+
            'Both sources PARTIAL PIT. No weighting/feature/Universe/threshold optimization; Test has not been used for selection.\n')
    h.write_json(target/'dev_checksums.json',{str(p.relative_to(target)):file_hash(p) for p in sorted(target.rglob('*')) if p.is_file()})
    print(json.dumps(dict(status='SPEC_FROZEN_BEFORE_JQUANTS_TEST',output=str(target),selected_variant=spec['selected_variant'],dev_baseline=best)),flush=True)


def evaluate(run_id,input_path):
    target=h.destination(run_id);lock=verify_freeze(target);spec=lock['specification']
    manifest=hd.read_manifest(input_path/'manifest.json')
    if manifest['provider']!='JQUANTS_V2_API' or manifest['turnover_basis']!='RAW_CLOSE_TIMES_RAW_VOLUME_PROXY':raise ValueError('JQUANTS_PROXY_TEST_REQUIRED')
    if manifest['sessions'][0] <= spec['dev_evaluation_sessions'][-1]:raise ValueError('SOURCE_DATE_OVERLAP')
    quality=json.loads((input_path/'data_quality.json').read_text())
    # Integrity failures are not repaired; the original Harness flags/invalidates them.
    if quality['issue_counts'].get('MISSING_OR_INVALID_ADJUSTMENT_FACTOR') or quality['missing_sessions']:
        raise ValueError('TEST_FACTOR_OR_CALENDAR_INTEGRITY_FAILURE')
    with (target/'test_started.json').open('x') as stream:
        json.dump(dict(spec_sha256=lock['sha256'],started_at_utc=datetime.now(timezone.utc).isoformat(),
                       test_input=str(input_path.resolve()),input_hashes={f:file_hash(input_path/f) for f in ('bars.csv','manifest.json','data_quality.json')}),stream)
    timestamp_cache()
    dataset=load_panel_input(input_path)
    panel=CachedPanel(dataset,spec['config'])
    print(f'TEST_PANEL_READY tickers={len(panel.tickers)} sessions={len(panel.sessions)}',flush=True)
    daily,coverage=h.run_phase(panel,panel.sessions[65:],spec['selected_variant'],'Test',target/'test')
    extended_metrics(daily)
    best,_=hm.strongest_baseline(daily)
    paired=hm.paired_differences(daily,spec['dev_baseline'],best)
    verdict=adoption_decision(daily,paired,spec['dev_baseline'],spec['config']['policy'],panel.sessions[65])
    if not spec['scale_health_acceptable']:
        verdict.update(simple_adoption_candidate=False,candidate=best,scale_health_gate_failed=True,ml_next='NO_EVIDENCE_TO_JUSTIFY_ML')
    summary=dict(status='OOS_TEST_EVALUATED_ONCE',spec_sha256=lock['sha256'],
        development_period=[spec['dev_burn_in'][0],spec['dev_evaluation_sessions'][-1]],
        test_source_period=[panel.sessions[0],panel.sessions[-1]],test_burn_in=panel.sessions[:65],
        test_evaluation_sessions=panel.sessions[65:],selected_variant=spec['selected_variant'],selected_floor=spec['selected_floor'],
        aggregate=aggregate(daily),decision=verdict,coverage=coverage,counts=metadata_counts(coverage),
        candidate_tickers=len(panel.tickers),pit_status='PARTIAL',test_data_quality=quality,
        leakage_checks=dict(test_not_used_for_calibration=True,independent_source_periods=True,
            current_outcome_used_in_selection=False,universe_information_latest='t-1',
            shared_turnover_proxy=True,shared_raw_factor_schema=True,historical_availability_verified=False,
            retrospective_data_vintage_and_complete_pit_verified=False),official_integration=False,ml_implemented=False)
    h.write_csv(target/'test'/'daily_metrics.csv',daily)
    h.write_csv(target/'test'/'daily_paired_differences.csv',paired)
    h.write_json(target/'test'/'summary.json',summary)
    h.write_json(target/'checksums.json',{str(p.relative_to(target)):file_hash(p) for p in sorted(target.rglob('*')) if p.is_file()})
    print(json.dumps(dict(status=summary['status'],output=str(target),candidate=verdict['candidate'],simple_adoption_candidate=verdict['simple_adoption_candidate'])),flush=True)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase',choices=['develop','evaluate']);parser.add_argument('--run-id',required=True)
    parser.add_argument('--input',type=Path,required=True)
    a=parser.parse_args();(develop if a.phase=='develop' else evaluate)(a.run_id,a.input)


if __name__=='__main__':main()
