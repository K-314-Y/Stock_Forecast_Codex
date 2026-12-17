"""Same-session paired diagnostics and a fixed, conservative review schedule."""
import statistics as stats

from .specs import CHALLENGER, CHAMPION, SCANNERS, review_policy

PRIMARY = ('Top10', 'Top5pct')
METRICS = ('abnormal_mean', 'abnormal_median', 'realized_percentile',
           'large_move_precision', 'large_move_recall', 'enrichment')


def mean(values):
    known = [v for v in values if v is not None]
    return stats.mean(known) if known else None


def median(values):
    known = [v for v in values if v is not None]
    return stats.median(known) if known else None


def daily_comparison(ranking, outcomes):
    index = {r['ticker']: r for r in outcomes}
    observed = [r for r in outcomes if r['abnormal_move'] is not None]
    positives = sum(r['large_move_flag'] for r in observed)
    base_rate = positives/len(observed) if observed else None
    metrics = {}
    for scanner in SCANNERS:
        metrics[scanner] = {}
        for top, selected in ranking['selections'][scanner].items():
            known = [index[t] for t in selected if index[t]['abnormal_move'] is not None]
            hits = sum(r['large_move_flag'] for r in known)
            precision = hits/len(known) if known else None
            missing = len(selected)-len(known)
            metrics[scanner][top] = dict(
                requested_n=ranking['requested_n'][top], selected_n=len(selected),
                observed_n=len(known), missing_n=missing,
                unfilled_n=ranking['requested_n'][top]-len(selected),
                abnormal_mean=mean([r['abnormal_move'] for r in known]),
                abnormal_median=median([r['abnormal_move'] for r in known]),
                realized_percentile=mean([r['realized_percentile'] for r in known]),
                large_move_precision=precision,
                precision_lower_bound=hits/len(selected) if selected else None,
                precision_upper_bound=(hits+missing)/len(selected) if selected else None,
                large_move_recall=hits/positives if positives else None,
                enrichment=precision/base_rate if precision is not None and base_rate else None,
                universe_observed_n=len(observed), universe_large_move_n=positives,
                outcome_conditioned_metrics=True)
    paired = {}
    for top in ranking['requested_n']:
        a, b = metrics[CHAMPION][top], metrics[CHALLENGER][top]
        complete = (ranking['eligible_n'] > 0 and ranking['scorable_n'] == ranking['eligible_n']
                    and len(observed) == ranking['eligible_n']
                    and all(r['missing_n'] == 0 and r['unfilled_n'] == 0 for r in (a, b)))
        paired[top] = dict(complete_pair=complete, **{
            field+'_difference': b[field]-a[field] if a[field] is not None and b[field] is not None else None
            for field in METRICS})
    return dict(session_date=ranking['target_session'], eligible_n=ranking['eligible_n'],
                scorable_n=ranking['scorable_n'], universe_observed_n=len(observed),
                difference_direction='CHALLENGER_MINUS_CHAMPION', metrics=metrics, paired=paired)


def paired_summary(values):
    known = [v for v in values if v is not None]
    return dict(paired_n=len(known), missing_n=len(values)-len(known),
                mean_paired_difference=mean(known), median_paired_difference=median(known),
                win_rate=sum(v > 0 for v in known)/len(known) if known else None,
                tie_n=sum(v == 0 for v in known))


def _positive(summary):
    return (summary['paired_n'] > 0 and summary['mean_paired_difference'] > 0
            and summary['median_paired_difference'] > 0 and summary['win_rate'] > .5)


def summarize(entries):
    """Entries are (ranking, outcome-or-None), with one chronological slot per ranking."""
    entries = sorted(entries, key=lambda pair: pair[0]['target_session'])
    days = [r['target_session'] for r, _ in entries]
    if len(days) != len(set(days)):
        raise ValueError('DUPLICATE_TARGET_SESSION_IN_REVIEW')
    n = len(days)
    expected = sorted({s for r, _ in entries for s in r['input_snapshot']['sessions']
                       if days[0] <= s <= days[-1]}) if days else []
    gaps = sorted(set(expected)-set(days))
    count_complete = sum(o is not None and all(o['daily_comparison']['paired'][k]['complete_pair']
                                              for k in PRIMARY) for _, o in entries)
    stage = ('PIPELINE_ONLY_NO_PERFORMANCE_JUDGMENT' if n < 60 else
             'DESCRIPTIVE_TREND_ONLY_NO_WINNER' if n < 120 else
             'INTERIM_REVIEW_NO_ADOPTION' if n < 250 else 'PERFORMANCE_REVIEW_WINDOW')
    result = dict(champion=CHAMPION, challenger=CHALLENGER,
                  challenger_status='FORWARD_ONLY_CHALLENGER', past_oos_reused=False,
                  forward_ranking_sessions=n, outcome_sessions=sum(o is not None for _, o in entries),
                  complete_paired_sessions=count_complete, stage=stage, policy=review_policy(),
                  pipeline_checkpoint_30_reached=n >= 30,
                  pipeline=dict(missing_ranking_sessions=gaps,
                    missing_outcome_sessions=[r['target_session'] for r, o in entries if o is None],
                    median_eligible_n=median([r['eligible_n'] for r, _ in entries]),
                    median_scorable_n=median([r['scorable_n'] for r, _ in entries]),
                    eligible_unscorable_slots=sum(r['eligible_n']-r['scorable_n'] for r, _ in entries),
                    missing_outcome_slots=sum(x['missing_outcome'] for _, o in entries if o for x in o['rows']),
                    split_outcome_slots=sum(x['flags']['split_event'] == 'TRUE' for _, o in entries if o for x in o['rows']),
                    unknown_tradability_slots=sum(x['tradability'] == 'UNKNOWN' for _, o in entries if o for x in o['rows']),
                    ranking_reproducibility='VERIFIED_ON_ARTIFACT_LOAD',
                    calendar_completeness='PROVIDER_DECLARED_NOT_INDEPENDENTLY_CERTIFIED'),
                  performance=None, subperiods=None, candidate_checks=None,
                  performance_judgment_allowed=False, challenger_candidate=False,
                  decision='RETAIN_CHAMPION', automatic_promotion=False, official_integration=False)
    if n < 60:
        return result

    def comparison(subset):
        summary = {}
        for top in PRIMARY:
            summary[top] = {}
            for field in METRICS:
                values = [o['daily_comparison']['paired'][top][field+'_difference']
                          if o and o['daily_comparison']['paired'][top]['complete_pair'] else None
                          for _, o in subset]
                summary[top][field] = paired_summary(values)
        return summary

    scanner_summary = {s: {k: {field: mean([o['daily_comparison']['metrics'][s][k][field]
                                            for _, o in entries if o]) for field in METRICS}
                            for k in PRIMARY} for s in SCANNERS}
    result['performance'] = dict(paired=comparison(entries), scanner_daily_means=scanner_summary,
                                 descriptive_only=n < 250,
                                 daily_paired=[dict(target_session=r['target_session'],
                                                   paired=o['daily_comparison']['paired'] if o else None)
                                               for r, o in entries])
    if n < 250:
        return result
    # Four fixed contiguous periods, never chosen using observed differences.
    periods = []
    for p in range(4):
        subset = entries[p*n//4:(p+1)*n//4]
        periods.append(dict(period=p+1, first_session=subset[0][0]['target_session'],
                            last_session=subset[-1][0]['target_session'], sessions=len(subset),
                            paired=comparison(subset)))
    result['subperiods'] = periods
    checks = dict(minimum_250_complete_paired_sessions=count_complete >= 250,
                  no_missing_ranking_sessions=not gaps,
                  top10_and_top5pct_same_positive_direction=all(
                      _positive(result['performance']['paired'][k][field])
                      for k in PRIMARY for field in ('abnormal_mean', 'abnormal_median')),
                  all_four_subperiods_consistent=all(
                      _positive(p['paired'][k][field]) for p in periods
                      for k in PRIMARY for field in ('abnormal_mean', 'abnormal_median')))
    result['candidate_checks'] = checks
    result['performance_judgment_allowed'] = count_complete >= 250 and not gaps
    result['challenger_candidate'] = all(checks.values())
    if result['challenger_candidate']:
        result['decision'] = 'MANUAL_REVIEW_CANDIDATE_ONLY_CHAMPION_UNCHANGED'
    return result


def save_review(review_id):
    from . import storage
    from .engine import load_outcome, load_ranking, utc_now
    from .specs import spec_hashes
    path = storage.artifact_path('reviews', review_id)
    if path.exists():
        raise FileExistsError(path)
    folder = storage.safe_path('forward_shadow', 'rankings')
    entries, refs = [], []
    for file in sorted(folder.glob('*.json')):
        ranking = load_ranking(file.stem)
        outcome_path = storage.artifact_path('outcomes', file.stem)
        outcome = load_outcome(file.stem, ranking) if outcome_path.exists() else None
        entries.append((ranking, outcome))
        refs.append(dict(target_session=file.stem, ranking_hash=ranking['artifact_hash'],
                         outcome_hash=outcome['artifact_hash'] if outcome else None))
    return storage.write_once(path, dict(artifact_type='FORWARD_SHADOW_REVIEW',
                                        created_at=utc_now().isoformat(), references=refs,
                                        scanner_spec_hashes=spec_hashes(), **summarize(entries)))
