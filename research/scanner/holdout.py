"""Raw-only Research CLI: calibrate on Dev, then evaluate one immutable Test.

python -m research.scanner.holdout calibrate --run-id NAME --bars-csv RAW.csv --manifest MANIFEST.json
python -m research.scanner.holdout evaluate --run-id NAME
"""
import argparse
import gzip
import hashlib
import json
import math
import statistics as stats
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from .data import available, digest_file, price_valid
from .features import METHODS, VARIANTS, percentiles, prior_window, quantile, random_score
from .holdout_data import Panel, load_raw, read_manifest, split_sessions
from .holdout_metrics import (aggregate, daily_metrics, decision, mean, paired_differences,
                              period_labels, strongest_baseline)

HERE = Path(__file__).resolve().parent


def config():
    # No CLI parameter search. Any later change requires a new prospective study.
    return dict(version='jp-raw-scanner-holdout-v1', feature_cutoff='08:15:00',
        assumed_bar_available_time='18:00:00', burn_in=65, dev_fraction=.6,
        universe=dict(max_members=500, minimum_price_jpy=500,
            minimum_median_turnover_jpy=500_000_000, turnover_window=20,
            minimum_history_sessions=65),
        abnormal_move=dict(A_window=20, robust_window=60, excluded_recent_sessions=5,
            C_quantile=.67, scale_floor=.001, range_scale_floor=.001, volume_floor=1,
            recent_jump_abs=.05, large_move_threshold=2.),
        outcome=dict(primary='INTRADAY_OPEN_TO_CLOSE', late_open_after='09:30:00',
                     extreme_close_change_abs=.3),
        random_seed=1729,
        policy=dict(bootstrap_block=20, bootstrap_replicates=1000, seed=2718,
                    minimum_relative_improvement=.05, minimum_median_universe=400,
                    test_periods=4, minimum_winning_periods=3),
        scale_selection_rule='EXCESS_FLOOR_THEN_POST_JUMP_INFLATION_THEN_DAILY_INSTABILITY',
        floor_policy='PREDECLARED_0.001_RETAINED_AND_DIAGNOSED_ON_DEV_NO_PERFORMANCE_SEARCH',
        simple_spec='MEAN_OF_THREE_AVERAGE_TIE_PERCENTILES_EQUAL_WEIGHTS',
        missing_policy='UNIVERSE_CAP_BEFORE_COMMON_SCORABLE_COHORT_NO_OUTCOME_FILTER',
        official_integration=False, ml_implemented=False, network_requests=0)


def universe_row(panel, ticker, i):
    p, cfg = panel.tickers[ticker], panel.config
    u, bars, cutoff = cfg['universe'], p['bars'], panel.cutoffs[i]
    previous = bars[i-1] if i else None
    visible = price_valid(previous) and available(previous, cutoff, cfg)
    history = prior_window(p['turnover'], bars, i-u['turnover_window'], i, cutoff, cfg)
    turnover = stats.median(history) if history else None
    reasons = []
    if p['member']['exchange'] not in ('XTKS', 'XJPX') or p['member']['currency'] != 'JPY' or p['member']['security_type'] != 'ORDINARY_EQUITY':
        reasons.append('NOT_DECLARED_JAPANESE_ORDINARY_EQUITY')
    if p['visible_history_count'][i] < u['minimum_history_sessions']:
        reasons.append('LESS_THAN_65_OBSERVED_LISTED_SESSIONS')
    if not visible:
        reasons.append('PREVIOUS_RAW_CLOSE_MISSING_OR_UNAVAILABLE')
    elif previous['close'] < u['minimum_price_jpy']:
        reasons.append('RAW_CLOSE_BELOW_500')
    if turnover is None:
        reasons.append('TURNOVER_WINDOW_INCOMPLETE_OR_UNAVAILABLE')
    elif turnover < u['minimum_median_turnover_jpy']:
        reasons.append('MEDIAN_TURNOVER_BELOW_500_MILLION')
    return dict(session_date=panel.sessions[i], ticker=ticker,
        universe_status='ELIGIBLE' if not reasons else 'INELIGIBLE', universe_reasons=reasons,
        previous_raw_close=previous['close'] if visible else None,
        median_turnover_20d=turnover, visible_history_count=p['visible_history_count'][i],
        feature_latest_session=panel.sessions[i-1] if i else None,
        feature_cutoff_jst=cutoff.isoformat(), turnover_basis=panel.dataset['metadata']['turnover_basis'])


def universe(panel, i):
    rows = [universe_row(panel, ticker, i) for ticker in sorted(panel.tickers)]
    eligible = sorted([r for r in rows if r['universe_status'] == 'ELIGIBLE'],
                      key=lambda r: (-r['median_turnover_20d'], r['ticker']))
    for row in eligible[panel.config['universe']['max_members']:]:
        row['universe_status'] = 'INELIGIBLE'
        row['universe_reasons'].append('BELOW_LIQUIDITY_TOP_500')
    return rows


def health_diagnostics(panel, dev_sessions):
    """Uses scales, floor flags, and past jumps only; no Scanner scores or payoffs."""
    dev_set = set(dev_sessions)
    indices = [i for i, s in enumerate(panel.sessions) if s in dev_set]
    floor = panel.config['abnormal_move']['scale_floor']
    pools = {v: dict(floors=[], changes=[], jump_ratios=[], cvs=[]) for v in VARIANTS}
    # Fix the diagnostic cohort using only raw eligibility (before feature scoring).
    eligible = {i: {r['ticker'] for r in universe(panel, i) if r['universe_status'] == 'ELIGIBLE'} for i in indices}
    for ticker, p in panel.tickers.items():
        scales = {v: {} for v in VARIANTS}
        raw = {v: {} for v in VARIANTS}
        for i in indices:
            r = panel.scales(ticker, i)
            for v in VARIANTS:
                if r[v] is not None:
                    raw[v][i] = r[v]
                    scales[v][i] = max(r[v], floor)
        for v in VARIANTS:
            pool = pools[v]
            values = [s for i, s in scales[v].items() if ticker in eligible[i]]
            pool['floors'].extend(raw[v][i] < floor for i in scales[v] if ticker in eligible[i])
            if len(values) > 1 and stats.mean(values):
                pool['cvs'].append(stats.stdev(values)/stats.mean(values))
            for i in indices:
                if ticker in eligible[i] and i in scales[v] and i-1 in scales[v]:
                    pool['changes'].append(abs(math.log(scales[v][i]/scales[v][i-1])))
                # Both the event and every follow-up must be Dev observations.
                if ticker in eligible[i] and p['oc'][i] is not None and abs(p['oc'][i]) >= panel.config['abnormal_move']['recent_jump_abs'] and i in scales[v]:
                    for lag in range(1, 21):
                        if i+lag in scales[v] and ticker in eligible[i+lag]:
                            pool['jump_ratios'].append(scales[v][i+lag]/scales[v][i])
    result = {}
    for v, pool in pools.items():
        result[v] = dict(scale_observations=len(pool['floors']), floor_fraction=mean(pool['floors']),
            p95_abs_daily_log_scale_change=quantile(pool['changes'], .95),
            median_ticker_scale_cv=quantile(pool['cvs'], .5),
            post_jump_1_to_20_sessions_n=len(pool['jump_ratios']),
            post_jump_p95_scale_ratio=quantile(pool['jump_ratios'], .95),
            post_jump_doubling_fraction=mean([r >= 2 for r in pool['jump_ratios']]))
    candidates = [v for v in VARIANTS if result[v]['scale_observations'] and result[v]['p95_abs_daily_log_scale_change'] is not None]
    if not candidates:
        raise ValueError('NO_DEV_RAW_ELIGIBLE_SCALE_OBSERVATIONS')

    def key(v):
        d = result[v]
        return (d['floor_fraction'] > .05,
            d['post_jump_doubling_fraction'] or 0.,
            d['post_jump_p95_scale_ratio'] or 1.,
            d['p95_abs_daily_log_scale_change'], d['floor_fraction'],
            d['median_ticker_scale_cv'] or 0., VARIANTS.index(v))

    chosen = min(candidates, key=key)
    return dict(selected_variant=chosen, scale_floor=floor, candidates=result,
        used_scanner_performance=False, used_test_values=False,
        acceptable=bool(result[chosen]['floor_fraction'] <= .05),
        ordering=['floor_fraction_exceeds_5pct', 'post_jump_doubling_fraction',
                  'post_jump_p95_scale_ratio', 'p95_abs_daily_log_scale_change',
                  'floor_fraction', 'median_ticker_scale_cv', 'A_B_C_tie_order'])


def session_rows(panel, i, variant):
    cfg, cutoff = panel.config, panel.cutoffs[i]
    a = cfg['abnormal_move']
    rows = universe(panel, i)
    for row in rows:
        p = panel.tickers[row['ticker']]
        raw = panel.scales(row['ticker'], i)[variant]
        scale = max(raw, a['scale_floor']) if raw is not None else None
        prev_raw = panel.scales(row['ticker'], i-1)[variant] if i else None
        prev_scale = max(prev_raw, a['scale_floor']) if prev_raw is not None else None
        prev_bar = p['bars'][i-1] if i else None
        prev_visible = available(prev_bar, cutoff, cfg)
        prev_oc = p['oc'][i-1] if i and prev_visible else None
        previous_abnormal = abs(prev_oc)/prev_scale if prev_oc is not None and prev_scale else None
        vw = prior_window(p['volumes'], p['bars'], i-21, i-1, cutoff, cfg)
        volume = p['volumes'][i-1] if i and prev_visible else None
        volume_ratio = volume/max(stats.median(vw), a['volume_floor']) if volume is not None and vw else None
        rw = prior_window(p['ranges'], p['bars'], i-1-a['excluded_recent_sessions']-a['robust_window'],
                          i-1-a['excluded_recent_sessions'], cutoff, cfg)
        range_scale = max(stats.median(rw), a['range_scale_floor']) if rw else None
        previous_range = p['ranges'][i-1] if i and prev_visible else None
        range_abnormal = previous_range/range_scale if previous_range is not None and range_scale else None
        oc = p['oc'][i]
        outcome = dict(p['outcomes'][i])
        # No trading is not a zero-return label. Keep the source values and flags.
        if oc is None:
            outcome.update(gap=None, intraday_return=None, close_to_close_return=None)
        features = dict(previous_abnormal=previous_abnormal, volume_ratio=volume_ratio,
                        range_abnormal=range_abnormal)
        current = p['bars'][i]
        row.update(scorable=all(v is not None for v in features.values()), features=features,
            raw_ohlcv={k: current[k] if current else None for k in ('open', 'high', 'low', 'close', 'volume')},
            raw_intraday_return=p['outcomes'][i]['intraday_return'],
            scale_raw=raw, scale=scale, scale_floor_applied=raw is not None and raw < a['scale_floor'],
            previous_abnormal_scale=prev_scale, previous_range_scale=range_scale,
            abnormal_move=abs(oc)/scale if oc is not None and scale else None,
            realized_percentile=None, realized_rank=None, scores={}, ranks={}, **outcome)
    cohort = [r for r in rows if r['universe_status'] == 'ELIGIBLE' and r['scorable']]
    components = {b: percentiles([r['features'][b] for r in cohort])
                  for b in ('previous_abnormal', 'volume_ratio', 'range_abnormal')}
    for j, row in enumerate(cohort):
        row['scores'] = dict(row['features'], simple=stats.mean(c[j] for c in components.values()),
            random=random_score(cfg['random_seed'], panel.sessions[i], row['ticker']))
    return rows


def write_json(path, value):
    with Path(path).open('x', encoding='utf-8') as stream:
        json.dump(value, stream, indent=2, ensure_ascii=False, allow_nan=False)
        stream.write('\n')


def write_csv(path, rows):
    import csv
    with Path(path).open('x', encoding='utf-8', newline='') as stream:
        if rows:
            writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)


def run_phase(panel, sessions, variant, phase, output):
    output.mkdir()
    metrics, counts, issues = [], [], Counter()
    periods = period_labels(sessions)
    with gzip.open(output/'stock_dates.jsonl.gz', 'xt', encoding='utf-8') as stream:
        for i, session in enumerate(panel.sessions):
            if session not in periods:
                continue
            rows = session_rows(panel, i, variant)
            metrics.extend(daily_metrics(rows, session, phase, periods[session], panel.config['abnormal_move']['large_move_threshold']))
            counts.append(dict(session_date=session, universe_n=sum(r['universe_status'] == 'ELIGIBLE' for r in rows),
                scorable_n=sum(r['universe_status'] == 'ELIGIBLE' and r['scorable'] for r in rows)))
            for row in rows:
                issues.update(row['flags']['quality_issues'])
                row.update(phase=phase, period=periods[session], variant=variant,
                           model_id='RAW_PRICE_VOLUME_SCANNER_RESEARCH', run_mode='OFFLINE_RESEARCH')
                stream.write(json.dumps(row, ensure_ascii=False, separators=(',', ':'), allow_nan=False)+'\n')
    return metrics, dict(counts=counts, input_quality_flags=dict(issues))


def code_hashes():
    return {name: digest_file(HERE/name) for name in
            ('holdout.py', 'holdout_data.py', 'holdout_metrics.py', 'data.py', 'features.py')}


def spec_digest(spec):
    return hashlib.sha256(json.dumps(spec, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def destination(run_id):
    if not run_id or any(c not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-' for c in run_id):
        raise ValueError('SIMPLE_RUN_ID_REQUIRED')
    allowed = HERE/'runs'
    if allowed.resolve() != allowed or allowed.is_symlink():
        raise ValueError('RESEARCH_OUTPUT_SYMLINK_FORBIDDEN')
    target = allowed/run_id
    if target.is_symlink() or target.resolve() != target:
        raise ValueError('RESEARCH_OUTPUT_SYMLINK_FORBIDDEN')
    return target


def calibrate(run_id, bars_csv, manifest_path):
    target = destination(run_id)
    if target.exists():
        raise FileExistsError('RESEARCH_RUN_EXISTS_CREATE_ONLY')
    manifest = read_manifest(manifest_path)
    split = split_sessions(manifest['sessions'])
    dataset = load_raw(bars_csv, manifest_path, through=split['dev'][-1])
    panel = Panel(dataset, config())
    diagnostics = health_diagnostics(panel, split['dev'])
    # All candidate selection ends before any Scanner performance is calculated.
    target.mkdir(parents=True)
    write_json(target/'dev_scale_diagnostics.json', diagnostics)
    dev, coverage = run_phase(panel, split['dev'], diagnostics['selected_variant'], 'Dev', target/'dev')
    best, scores = strongest_baseline(dev)
    if best is None:
        raise ValueError('NO_OBSERVED_DEV_BASELINE_RESULTS')
    spec = dict(config=config(), split=split, selected_variant=diagnostics['selected_variant'],
        selected_floor=diagnostics['scale_floor'], dev_baseline=best,
        dev_baseline_primary_scores=scores, scale_health_acceptable=diagnostics['acceptable'],
        input_provenance=dataset['provenance'], metadata=dataset['metadata'], code_hashes=code_hashes())
    write_csv(target/'dev'/'daily_metrics.csv', dev)
    write_csv(target/'dev'/'daily_paired_differences.csv', paired_differences(dev, best))
    write_json(target/'dev'/'summary.json', dict(aggregate=aggregate(dev), coverage=coverage))
    write_json(target/'spec_lock.json', dict(specification=spec, sha256=spec_digest(spec),
        locked_at_utc=datetime.now(timezone.utc).isoformat(), test_outcomes_read=False))
    write_json(target/'dev_checksums.json', {str(p.relative_to(target)): digest_file(p)
               for p in sorted(target.rglob('*')) if p.is_file()})
    return target


def evaluate(run_id):
    target = destination(run_id)
    lock = json.loads((target/'spec_lock.json').read_text(encoding='utf-8'))
    spec = lock['specification']
    if spec_digest(spec) != lock['sha256'] or code_hashes() != spec['code_hashes'] or config() != spec['config']:
        raise ValueError('LOCKED_SPEC_OR_CODE_CHANGED_TEST_REFUSED')
    for rel, expected in json.loads((target/'dev_checksums.json').read_text()).items():
        if digest_file(target/rel) != expected:
            raise ValueError('DEV_ARTIFACT_CHANGED_TEST_REFUSED')
    source = spec['input_provenance']['raw_input']
    if digest_file(source['path']) != source['sha256'] or digest_file(source['manifest_path']) != source['manifest_sha256']:
        raise ValueError('FROZEN_INPUT_CHANGED_TEST_REFUSED')
    # Reserve before reading Test values. A partial/failed evaluation cannot be reused.
    with (target/'test_started.json').open('x', encoding='utf-8') as stream:
        json.dump(dict(spec_sha256=lock['sha256'], started_at_utc=datetime.now(timezone.utc).isoformat()), stream)
    dataset = load_raw(source['path'], source['manifest_path'])
    panel = Panel(dataset, spec['config'])
    test, coverage = run_phase(panel, spec['split']['test'], spec['selected_variant'], 'Test', target/'test')
    best_test, _ = strongest_baseline(test)
    paired = paired_differences(test, spec['dev_baseline'], best_test)
    verdict = decision(test, paired, spec['dev_baseline'], spec['config']['policy'])
    if not spec['scale_health_acceptable']:
        verdict.update(simple_adoption_candidate=False, candidate=best_test,
                       strongest_test_baseline_is_fallback_research_candidate=best_test,
                       scale_health_gate_failed=True, ml_next='NO_EVIDENCE_TO_JUSTIFY_ML')
    summary = dict(status='EVALUATED_RESEARCH_ONLY', spec_sha256=lock['sha256'],
        candidate_tickers=len(dataset['members']), source_sessions=len(dataset['sessions']),
        source_period=[dataset['sessions'][0], dataset['sessions'][-1]],
        used_tickers=0,
        split=spec['split'], selected_variant=spec['selected_variant'], selected_floor=spec['selected_floor'],
        coverage=coverage, aggregate=aggregate(test), decision=verdict, metadata=dataset['metadata'],
        leakage_checks=dict(raw_only_input_contract=True, explicit_calendar_slots=True,
            eligibility_latest_information='t-1', selection_uses_current_outcome=False,
            denominator_selection_uses_scanner_performance=False, test_used_for_calibration=False,
            locked_spec_and_input_and_code_verified=True,
            historical_availability='ROW_TIMESTAMP_OR_18_00_JST_ASSUMPTION_NOT_VERIFIED',
            complete_point_in_time_universe=False, survivorship_bias_removed=False),
        official_integration=False, ml_implemented=False, network_requests=0)
    # Count unique eligible names from the saved ex-ante membership, not label availability.
    names = set()
    with gzip.open(target/'test'/'stock_dates.jsonl.gz', 'rt', encoding='utf-8') as stream:
        for line in stream:
            row = json.loads(line)
            if row['universe_status'] == 'ELIGIBLE':
                names.add(row['ticker'])
    summary['used_tickers'] = len(names)
    write_csv(target/'test'/'daily_metrics.csv', test)
    write_csv(target/'test'/'daily_paired_differences.csv', paired)
    write_json(target/'test'/'summary.json', summary)
    with (target/'report.md').open('x', encoding='utf-8') as stream:
        stream.write(render_report(summary, spec))
    write_json(target/'checksums.json', {str(p.relative_to(target)): digest_file(p)
               for p in sorted(target.rglob('*')) if p.is_file()})
    return summary


def render_report(summary, spec):
    lines = ['# Raw Scanner holdout research', '',
        'Research only。Official / Core6 / Freeze / Scheduler / Runner / Providerへ接続なし。', '',
        f"入力候補{summary['candidate_tickers']}銘柄、Testで適格となった銘柄{summary['used_tickers']}。",
        f"分母={summary['selected_variant']}、floor={summary['selected_floor']}。主対象=|Intraday Return|の異常度。",
        f"Burn-in={len(spec['split']['burn_in'])}、Dev={len(spec['split']['dev'])}、Test={len(spec['split']['test'])}営業日。", '',
        'Raw Close>=500円、直前20営業日の中央値売買代金>=5億円、既知の観測履歴65営業日以上。',
        't-1以前だけで適格化し売買代金上位500件を確定。特徴量欠損による補充なし。',
        f"売買代金基準: {summary['metadata']['turnover_basis']}。",
        '固定候補リストのため過去の全上場・廃止銘柄の網羅性、PIT真正性は未保証。',
        'Raw基準は入力側の証拠・宣言を記録するが、Harnessによる供給元監査ではない。', '',
        '| Test | Scanner | abnormal平均 | 日次中央値の平均 | 実現percentile | Large Move Recall |',
        '|---|---|---:|---:|---:|---:|']
    def fmt(value):
        return 'NA' if value is None else f'{value:.6f}'
    for row in summary['aggregate']:
        if row['period'] == 'ALL' and row['top_k'] in ('Top10', 'Top5pct'):
            lines.append('| ' + ' | '.join([row['top_k'], row['method']] + [fmt(row[k]) for k in
                ('abnormal_mean', 'abnormal_median_daily_mean', 'realized_percentile_mean', 'large_move_recall')]) + ' |')
    verdict = summary['decision']
    lines.extend(['', f"Dev固定単独Baseline={verdict['strongest_single_baseline_dev']}。",
        f"Test最強単独Baseline（記述的）={verdict['strongest_single_baseline_test_descriptive']}。",
        f"Simple採用候補={verdict['simple_adoption_candidate']}。", '',
        f"Research Scanner候補={verdict['candidate']}（Test最強Baselineの事後選択を含み、本番採用ではない）。", '',
        '採用は3 BaselineそれぞれにTop10とTop5%双方で、日次平均差・中央値差が正、',
        '4分割中3期間以上で平均/中央値が改善、平均差95% block区間下限>0、平均改善率>=5%を必要とする。',
        '20営業日block、1000回。多重比較・winner選択の補正なし。独立銘柄×日iid検定は使わない。',
        '当日Outcome欠損を選定後に除去・補充しない。欠損件数とRecall分母を日次保存。',
        'Large Moveはabnormal>=2。実現rankは1が最大、percentileは1が最大。',
        '異常度の改善は符号付き収益・約定可能性・利益の証明ではない。', '',
        'Testの4分割と全Baselineへのpaired比較はtest/summary.json、Top3参考値もdaily_metrics.csvに保存。',
        '実データのPIT完全保証、上場廃止網羅性、過去取得時刻、取引コストは未検証。MLは追加しない。', ''])
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    cal = sub.add_parser('calibrate')
    cal.add_argument('--run-id', required=True)
    cal.add_argument('--bars-csv', type=Path, required=True)
    cal.add_argument('--manifest', type=Path, required=True)
    test = sub.add_parser('evaluate')
    test.add_argument('--run-id', required=True)
    args = parser.parse_args(argv)
    if args.command == 'calibrate':
        target = calibrate(args.run_id, args.bars_csv, args.manifest)
        print(json.dumps(dict(status='DEV_LOCKED_TEST_NOT_READ', output=str(target)), ensure_ascii=False))
    else:
        summary = evaluate(args.run_id)
        print(json.dumps(dict(output=str(destination(args.run_id)), decision=summary['decision']), ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
