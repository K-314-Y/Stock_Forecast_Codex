"""python -m research.scanner.harness --run-id NAME (offline, create-only)."""
import argparse
import csv
import json
import math
import subprocess
from datetime import datetime, time, timezone
from pathlib import Path

from .data import DEFAULT_CACHE, ROOT, coverage, digest_file, load_cache, load_csv
from .evaluation import (daily_evaluation, direction_summary, hypothesis_zero,
                         scale_diagnostics, summarize)
from .features import build_records
from .report import render_report

HERE = Path(__file__).resolve().parent


def load_config(path=HERE / 'config.json'):
    config = json.loads(Path(path).read_text(encoding='utf-8'))
    if config['timezone'] != 'Asia/Tokyo':
        raise ValueError('JST_REQUIRED')
    cutoff, freeze = time.fromisoformat(config['feature_cutoff']), time.fromisoformat(config['official_freeze_reference'])
    if cutoff.tzinfo or freeze.tzinfo or cutoff > time(8, 15) or freeze != time(8, 35):
        raise ValueError('RESEARCH_TIME_CONTRACT_INVALID')
    for t in (config['assumed_bar_available_time'], config['outcome']['late_open_after']):
        if time.fromisoformat(t).tzinfo:
            raise ValueError('LOCAL_JST_TIME_REQUIRED')
    u, a, d, s = (config[k] for k in ('universe', 'abnormal_move', 'direction', 'statistics'))
    for value in (u['max_members'], u['turnover_window'], u['minimum_history_sessions'],
                  a['A_window'], a['robust_window'], s['block_sessions'],
                  d['minimum_training_labels'], d['minimum_conditional_labels']):
        if type(value) is not int or value < 1:
            raise ValueError('POSITIVE_INTEGER_WINDOW_REQUIRED')
    if a['A_window'] < 2 or a['robust_window'] < 2 or type(a['excluded_recent_sessions']) is not int or a['excluded_recent_sessions'] < 0:
        raise ValueError('INVALID_SCALE_WINDOW')
    if u['minimum_history_sessions'] < a['robust_window'] + a['excluded_recent_sessions'] + 1:
        raise ValueError('MINIMUM_HISTORY_MUST_COVER_PREVIOUS_DENOMINATOR')
    for value in (u['minimum_price_jpy'], u['minimum_median_turnover_jpy'], a['scale_floor'],
                  a['range_scale_floor'], a['volume_floor'], a['large_move_threshold'], d['flat_threshold'], d['laplace_alpha']):
        if not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
            raise ValueError('POSITIVE_FINITE_THRESHOLD_REQUIRED')
    if not 0 < a['C_quantile'] < 1 or not .5 <= d['trend_binary_probability'] < 1:
        raise ValueError('INVALID_PROBABILITY')
    for name, setting in config['top_k'].items():
        if not ((type(setting) is int and setting > 0) or (type(setting) is float and 0 < setting <= 1)):
            raise ValueError('INVALID_TOP_K_' + name)
    if not {'Top3', 'Top10', 'Top5pct'} <= config['top_k'].keys():
        raise ValueError('REQUIRED_TOP_K_MISSING')
    if (type(config['baseline']['random_seed']) is not int or type(s['bootstrap_seed']) is not int
            or type(s['bootstrap_replicates']) is not int or s['bootstrap_replicates'] < 0):
        raise ValueError('INTEGER_SEEDS_AND_NONNEGATIVE_REPLICATES_REQUIRED')
    if not 0 < config['outcome']['top_outcome_fraction'] <= 1:
        raise ValueError('INVALID_OUTCOME_TOP_FRACTION')
    return config


def evidence_decision(summary, config):
    eligible_counts = summary['eligible_counts_by_session']
    gate = config['evidence_gate']
    enough = (len(eligible_counts) >= gate['minimum_evaluation_days']
              and summary['median_eligible'] >= gate['minimum_median_eligible'])
    if not enough:
        return 'DEFER_ML_INSUFFICIENT_UNIVERSE_OR_DAYS'
    h0 = summary['hypothesis_zero']
    remaining = h0['top_realized_outcomes']['abs_close_to_close']['remaining_intraday_above_threshold_fraction']
    if h0['gap_exceeds_intraday_fraction'] is not None and h0['gap_exceeds_intraday_fraction'] > .8 and remaining is not None and remaining < .2:
        return 'REVISIT_INTRADAY_TARGET_BEFORE_ML'
    primary = [r for r in summary['paired_block_bootstrap'] if r['variant'] == 'B'
               and r['method'] == 'simple' and r['top_k'] == 'Top3']
    if len(primary) == 4 and all(r['ci95'] and r['ci95'][0] > 0 for r in primary):
        return 'PRICE_ONLY_HOLDOUT_STUDY_BEFORE_ANY_SHADOW_ML'
    return 'NO_EVIDENCE_TO_ADD_ML_OVER_BASELINES'


def analyze(dataset, config):
    records = build_records(dataset, config)
    h0 = hypothesis_zero(records, config)
    diagnostics = scale_diagnostics(records)
    daily, direction_daily = daily_evaluation(records, config)
    aggregate, paired, intervals = summarize(daily, config)
    eligible_by_date = {}
    for row in records:
        if row['universe_status'] == 'ELIGIBLE':
            eligible_by_date[row['session_date']] = eligible_by_date.get(row['session_date'], 0) + 1
    from .features import quantile
    summary = dict(model_version=config['version'], config=config, dataset=coverage(dataset),
                   provenance=dataset['provenance'], eligible_counts_by_session=eligible_by_date,
                   median_eligible=quantile(list(eligible_by_date.values()), .5) or 0,
                   hypothesis_zero=h0, scale_diagnostics=diagnostics,
                   scanner_aggregate=aggregate, paired_block_bootstrap=intervals,
                   direction_aggregate=direction_summary(direction_daily),
                   leakage_checks=dict(feature_session_strictly_before_target=all(
                       r['feature_latest_session'] is None or r['feature_latest_session'] < r['session_date'] for r in records),
                       selection_uses_outcomes=False, missing_target_keeps_ex_ante_rank=True,
                       feature_normalization='ONLY_LAGGED_FEATURES_IN_EX_ANTE_ELIGIBLE_COHORT',
                       historical_information_availability='NOT_VERIFIED_RETROSPECTIVE_CACHE_OR_SUPPLIED_TIMESTAMPS',
                       price_adjustment_point_in_time='NOT_VERIFIED'),
                   official_integration=False, network_requests=0, ml_implemented=False)
    summary['decision'] = evidence_decision(summary, config)
    strongest = [r for r in aggregate if r['variant'] == 'B' and r['top_k'] == 'Top3' and r['method'] != 'simple' and r['abnormal_mean'] is not None]
    summary['strongest_baseline_B_Top3_descriptive'] = max(strongest, key=lambda r: r['abnormal_mean'])['method'] if strongest else None
    return records, daily, paired, direction_daily, summary


def write_json(path, value):
    with path.open('x', encoding='utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write('\n')


def write_jsonl(path, rows):
    with path.open('x', encoding='utf-8') as stream:
        for row in rows:
            stream.write(json.dumps(row, ensure_ascii=False, separators=(',', ':'), allow_nan=False) + '\n')


def write_csv(path, rows):
    with path.open('x', encoding='utf-8', newline='') as stream:
        if rows:
            writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)


def destination(run_id):
    if not run_id or any(c not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-' for c in run_id):
        raise ValueError('RUN_ID_MUST_BE_A_SIMPLE_NAME')
    allowed = HERE / 'runs'
    # Reject even a runs symlink to an Official/data directory.
    if allowed.resolve() != allowed or allowed.is_symlink():
        raise ValueError('OUTPUT_RUNS_SYMLINK_FORBIDDEN')
    target = allowed / run_id
    if target.exists() or target.is_symlink():
        raise FileExistsError('RESEARCH_RUN_EXISTS_CREATE_ONLY')
    return target


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-id', required=True)
    parser.add_argument('--config', type=Path, default=HERE / 'config.json')
    parser.add_argument('--cache-dir', type=Path)
    parser.add_argument('--bars-csv', type=Path)
    parser.add_argument('--manifest', type=Path)
    args = parser.parse_args(argv)
    if bool(args.bars_csv) != bool(args.manifest) or (args.bars_csv and args.cache_dir):
        parser.error('Use cache-dir OR bars-csv + manifest')
    target = destination(args.run_id)
    config = load_config(args.config)
    dataset = load_csv(args.bars_csv, args.manifest) if args.bars_csv else load_cache(args.cache_dir or DEFAULT_CACHE)
    records, daily, paired, direction, summary = analyze(dataset, config)
    summary['run_id'] = args.run_id
    summary['generated_at_utc'] = datetime.now(timezone.utc).isoformat()
    summary['code_hashes'] = {p.name: digest_file(p) for p in sorted(HERE.glob('*.py'))}
    summary['config_sha256'] = digest_file(args.config)
    try:
        summary['git_commit'] = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        summary['git_commit'] = 'UNKNOWN'
    report = render_report(summary)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.mkdir()  # No existing run is ever reused, even after a partial failure.
    write_json(target / 'config.json', config)
    write_json(target / 'summary.json', summary)
    write_jsonl(target / 'stock_dates.jsonl', records)
    write_csv(target / 'daily_metrics.csv', daily)
    write_csv(target / 'daily_paired_differences.csv', paired)
    write_jsonl(target / 'direction_daily.jsonl', direction)
    with (target / 'report.md').open('x', encoding='utf-8') as stream:
        stream.write(report)
    write_json(target / 'checksums.json', {p.name: digest_file(p) for p in sorted(target.iterdir())})
    print(json.dumps(dict(output=str(target), decision=summary['decision'],
                          coverage=summary['dataset'], median_eligible=summary['median_eligible']), ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
