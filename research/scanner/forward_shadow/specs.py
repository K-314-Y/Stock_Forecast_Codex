"""The only two permitted scanners and their fixed prospective protocol."""
import copy
import hashlib
import json

CHAMPION = 'range-anomaly-1d-v1'
CHALLENGER = 'range-anomaly-5d-v1'
SCANNERS = (CHAMPION, CHALLENGER)
FILENAMES = {CHAMPION: 'range_anomaly_1d_v1.json', CHALLENGER: 'range_anomaly_5d_v1.json'}
SOURCE_RUN = 'research/scanner/runs/kaggle_jqfree_oos_20261017_v1'
SOURCE_FILES = {
    SOURCE_RUN + '/spec_freeze.json': '6774c28c2bb629853c5c4e3c04294242527b97d1f3b7865ece4443c055e55f69',
    SOURCE_RUN + '/test/summary.json': '322dd1c320836d40e2ec453d9e2ec81128bd316c12eca50fa5190a6db2dd254f',
    'research/scanner/reports/kaggle_jqfree_oos_20261017.md': 'd3732e2ed76e3492f9e2c39ec5d38f43f945645d4d2b8eb91ba289c4e535bef3',
}
OOS_CONCLUSION = {
    'locked': True, 'comparison': 'previous_day_range_anomaly > simple',
    'simple_adopted': False, 'simple_period_wins': {'Top10': 0, 'Top5pct': 0, 'periods': 4},
    'best_among_tested_single_baselines': 'previous_day_range_anomaly',
    'proceed_to_ml': False, 'new_baselines_on_past_test_permitted': False,
    'challenger_tested_on_past_oos': False,
}


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False,
                      allow_nan=False).encode('utf-8')


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def specification(scanner_id):
    if scanner_id not in SCANNERS:
        raise ValueError('ONLY_FROZEN_1D_AND_5D_SCANNERS_PERMITTED')
    return dict(
        schema_version='range-forward-spec-v1', scanner_id=scanner_id,
        status='RESEARCH_FROZEN_CHAMPION' if scanner_id == CHAMPION else 'FORWARD_ONLY_CHALLENGER',
        past_oos_validated=scanner_id == CHAMPION,
        raw_range='R[s] = (RawHigh[s] - RawLow[s]) / RawOpen[s]',
        range_scale='S[s] = max(median(R[s-65], ..., R[s-6]), 0.001)',
        range_scale_sessions=60, excluded_recent_sessions=5, range_scale_floor=0.001,
        score=('R[t-1] / S[t-1]' if scanner_id == CHAMPION else
               'mean(R[s] / S[s] for s in [t-5,t-4,t-3,t-2,t-1])'),
        window_sessions=1 if scanner_id == CHAMPION else 5,
        required_score_history_sessions=66 if scanner_id == CHAMPION else 70,
        normalization='EACH_DAY_OWN_CAUSAL_SCALE_NOT_RATIO_OF_AVERAGES',
        indexing='EXPLICIT_EXCHANGE_SESSIONS_NO_MISSING_SLOT_COMPRESSION',
        universe=dict(raw_close_min_jpy=500, median_turnover_20d_min_jpy=500_000_000,
                      minimum_observed_history_sessions=65, liquidity_cap=500,
                      turnover_basis='RAW_CLOSE_TIMES_RAW_VOLUME_PROXY',
                      instrument='JAPANESE_ORDINARY_EQUITY',
                      cap_before_common_scorable_cohort=True),
        missing_policy='RETAIN_ELIGIBLE_NO_IMPUTATION_NO_REFILL_COMMON_SCORABLE_RANKS',
        rank_order='SCORE_DESC_TICKER_ASC',
        selection=dict(primary='Top10', secondary='Top5pct', reference='Top3',
                       top5pct='ceil(eligible_n * 0.05)', cap_at_eligible_n=True),
        outcome=dict(abnormal_move_denominator='B',
                     scale='max(median(abs(RawClose[s]/RawOpen[s]-1) for s=t-65..t-6),0.001)',
                     floor=0.001, large_move_threshold=2.0,
                     raw_prices_never_split_adjusted=True,
                     split_gap='KEEP_RAW_GAP_AND_CC; MASK_USABLE_GAP_AND_CC_ON_SPLIT_OR_UNKNOWN'),
        feature_cutoff_jst='08:15:00', target_session_open_jst='09:00:00',
        target_session_close_jst='15:30:00',
        input_policy='EXPLICIT_ROW_AVAILABILITY_AND_VINTAGE_AS_OF_NO_ASSUMED_TIMESTAMPS',
        review_policy=review_policy(), official_integration=False,
        model_search_permitted=False, automatic_promotion=False)


def review_policy():
    return dict(pipeline_only_before_sessions=60, pipeline_checkpoint=30,
                trend_only_from_sessions=60, interim_from_sessions=120,
                performance_review_min_sessions=250, preferred_sessions=[250, 500],
                minimum_complete_paired_sessions=250, subperiods=4,
                subperiods_only_from_sessions=250,
                paired_difference='CHALLENGER_MINUS_CHAMPION_SAME_SESSION',
                candidate_requires='BOTH_TOP10_AND_TOP5PCT_MEAN_AND_MEDIAN_METRICS: '
                'MEAN_DIFF>0,MEDIAN_DIFF>0,WIN_RATE>0.5; SAME_IN_ALL_4_SUBPERIODS',
                missing_policy='NO_BACKFILL_OR_OUTCOME_BASED_REFILL; COMPLETE_PAIRED_DAYS_FOR_CANDIDACY',
                automatic_promotion=False)


def spec_hashes():
    return {s: digest(specification(s)) for s in SCANNERS}


def oos_conclusion():
    return copy.deepcopy(OOS_CONCLUSION)
