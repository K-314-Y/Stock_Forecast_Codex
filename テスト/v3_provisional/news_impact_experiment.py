"""Synthetic NEWS-impact falsification study. No actual news, market data or licensing claims.

The 'oracle' arms are DELIBERATE FUTURE-OUTCOME LEAKAGE used only to test
upper/lower bounds. NEVER train or select a deployable model from those arms.
"""
from datetime import datetime, time, timedelta
from random import Random
from statistics import median

from event_contract import (
    CONFIRMED, CoverageWindow, EventVersion, IssuerMappingVersion, LockContext,
)
from event_challenger import (
    HOLD_COVERAGE_UNKNOWN, JST, REQUIRED_RISK_KINDS,
    compare_price_vs_event,
)
from pipeline_v3 import (
    INITIAL_CASH, VAL_START, VAL_END, build_rows, execute,
    fit_ridge, select_candidate, split_rows,
)
from synthetic_fixtures import make_bars

KIND = "guidance_revision"
SYNTHETIC_ONLY = True


def _bundle(day, symbol, *, kind=None, coverage_missing=False):
    lock_at = datetime.combine(day, time(21), JST)
    start = datetime.combine(day, time(15, 30), JST)
    result = []
    for typ in sorted(REQUIRED_RISK_KINDS):
        issuer = "invented-issuer-" + symbol
        event_id = "invented-event-" + typ
        source = "invented-source"
        mapping_id = "invented-mapping"
        context = LockContext(lock_at, event_id, issuer, source, typ, symbol)
        mapping = IssuerMappingVersion(
            mapping_id, issuer, symbol,
            start - timedelta(days=1), None, start, CONFIRMED, True,
        )
        is_news = typ == kind
        state = ("unknown" if coverage_missing and typ == KIND
                 else ("observed" if is_news else "verified_empty"))
        coverage = CoverageWindow(
            source, issuer, typ, start, lock_at, lock_at,
            state, CONFIRMED, True,
        )
        editions = ()
        if is_news:
            editions = (EventVersion(
                event_id, "invented-edition-1", 1, issuer, source, typ,
                "released", mapping_id,
                start, start, start, CONFIRMED, True,
            ),)
        result.append(__import__("event_challenger").EventEvidence(
            issuer, symbol, source, typ, event_id,
            editions, (mapping,), (coverage,), day, start, context,
        ))
    return tuple(result)


def _baseline_inputs():
    """Train on invented Train only; never train using Validation or Holdout."""
    train, validation = split_rows(build_rows(make_bars()))
    model = fit_ridge(train, "r_oc")
    days = {}
    for row in validation:
        assert VAL_START <= row.asof <= VAL_END
        days.setdefault(row.asof, []).append(row)
    cash = INITIAL_CASH
    tickets, outcomes = {}, {}
    for day, daily in sorted(days.items()):
        choice = select_candidate(daily, cash, model.predict)
        if choice is None:
            continue
        tickets[day] = choice
        cash, status, profit = execute(choice, cash)
        if status == "FILLED":
            outcomes[day] = profit
    assert len(outcomes) > 24
    return train, validation, model.predict, tickets, outcomes


def _description(comparison):
    a, b = comparison["a"], comparison["b"]
    veto, hold = comparison["news_veto"], comparison["coverage_hold"]
    return {
        "a_end_jpy": round(a["cash"], 2),
        "b_end_jpy": round(b["cash"], 2),
        "b_minus_a_jpy": round(b["cash"] - a["cash"], 2),
        "a_trades": a["trades"],
        "b_trades": b["trades"],
        "news_veto_days": veto["skips"],
        "unknown_coverage_days": hold["skips"],
        "b_max_eod_dd_jpy": round(b["max_eod_drawdown_jpy"], 2),
        "b_avoided_loss_days": veto["avoided_loss_count"],
        "b_missed_gain_days": veto["missed_gain_count"],
        "b_counterfactual_unfillable": veto["b_counterfactual_unfillable"],
    }


def _run_arm(validation, score, tickets, empty, event, missing, dates, mode):
    # Event construction is fixed before this evaluator is called.
    # All decisions flow through the real synthetic PIT gate.
    evidence = dict(empty)
    for day in dates:
        evidence[day] = missing[day] if mode == "hold" else event[day]
    outcome = compare_price_vs_event(validation, score, evidence)
    assert outcome["synthetic_only"] is True
    assert outcome["forward_authorized"] is False
    assert outcome["holdout_untouched"] is True
    return _description(outcome)


def _random_flags(scheduled_days, seed, n_days):
    """Randomize from scheduled dates, never from future fill/return labels."""
    dates = sorted(set(scheduled_days))
    if not 0 <= n_days <= len(dates):
        raise ValueError("invalid random sample size")
    return frozenset(Random(seed).sample(dates, n_days))


def _price_proxy_flags(train, tickets, max_days):
    """Frozen Train threshold; chronological as-of 5-day-return trigger."""
    history = sorted(abs(r.features[0]) for r in train)
    threshold = history[int((len(history) - 1) * 0.975)]
    days = set()
    for day, ticket in sorted(tickets.items()):
        if len(days) >= max_days:
            break
        if abs(ticket.features[0]) > threshold:
            days.add(day)
    return frozenset(days), threshold


def _quantile(values, frac):
    data = sorted(values)
    return data[round((len(data) - 1) * frac)]


def experiment(*, n_placebo=80, veto_days=12, random_seed=20261024):
    if type(n_placebo) is not int or not 1 <= n_placebo <= 1000:
        raise ValueError("invalid placebo count")
    if type(veto_days) is not int or not 1 <= veto_days <= 24:
        raise ValueError("invalid veto count")
    train, validation, score, tickets, realized = _baseline_inputs()
    assert len(realized) > veto_days

    # All constructed evidence is unrelated to actual news data.
    empty = {d: _bundle(d, r.symbol) for d, r in tickets.items()}
    news = {d: _bundle(d, r.symbol, kind=KIND) for d, r in tickets.items()}
    missing = {d: _bundle(d, r.symbol, coverage_missing=True)
               for d, r in tickets.items()}

    base = _run_arm(validation, score, tickets, empty, news, missing, (), "news")
    assert base["a_end_jpy"] == base["b_end_jpy"]
    eligible_days = sorted(realized)
    assert len(eligible_days) > veto_days

    # Price-only heuristic: freeze a threshold from Train rows, then make
    # individual day decisions chronologically from as-of features ONLY.
    # A pre-fixed veto budget limits the number of candidate days; no ranking
    # across Validation days and no use of next-session outcomes occurs here.
    price_proxy_dates, threshold = _price_proxy_flags(train, tickets, veto_days)

    # INVALID AS PREDICTOR: hindsight oracle deliberately leaks next day's PnL.
    oracle_loss_dates = set(sorted(
        eligible_days, key=lambda d: (realized[d], d)
    )[:veto_days])
    oracle_gain_dates = set(sorted(
        eligible_days, key=lambda d: (-realized[d], d)
    )[:veto_days])

    prices_only = _run_arm(
        validation, score, tickets, empty, news, missing,
        price_proxy_dates, "news",
    )
    oracle_loss = _run_arm(
        validation, score, tickets, empty, news, missing,
        oracle_loss_dates, "news",
    )
    oracle_gain = _run_arm(
        validation, score, tickets, empty, news, missing,
        oracle_gain_dates, "news",
    )
    rng = Random(random_seed)
    proposal_days = sorted(tickets)
    scheduled_days = sorted({r.asof for r in validation})
    placebo = []
    missing_cases = []
    for _ in range(n_placebo):
        # Draw from the known validation calendar, not A's future fills.
        draw = _random_flags(scheduled_days, rng.randrange(2 ** 63), veto_days)
        placebo.append(_run_arm(
            validation, score, tickets, empty, news, missing, draw, "news",
        )["b_minus_a_jpy"])
        missing_cases.append(_run_arm(
            validation, score, tickets, empty, news, missing, draw, "hold",
        ))
    no_feed_any_day = _run_arm(
        validation, score, tickets, empty, news, missing,
        set(tickets), "hold",
    )
    assert no_feed_any_day["news_veto_days"] == 0
    assert no_feed_any_day["b_trades"] == 0
    # Missingness must never register as news risk-filter skill.
    assert all(x["news_veto_days"] == 0
               and x["unknown_coverage_days"] == veto_days
               for x in missing_cases)

    return {
        "synthetic_only": True,
        "risk_filter_does_not_change_forecast_MSE": True,
        "actual_news_tested": False,
        "actual_market_prices_tested": False,
        "lookahead_oracle_for_diagnostic_only": True,
        "holdout_used": False,
        "train_model_frozen": True,
        "experiment_seed": random_seed,
        "synthetic_session_count": len({r.asof for r in validation}),
        "a_filled_trade_count": len(eligible_days),
        "a_proposal_day_count": len(proposal_days),
        "eligible_random_pool_scheduled_days": len(scheduled_days),
        "comparison_profit_tax_basis": "BEFORE_TAX_AFTER_SYNTHETIC_FEES_AND_TICKS",
        "random_sampling_does_not_condition_on_next_day_fill": True,
        "asof_proxy_train_quantile": 0.975,
        "asof_proxy_train_threshold": round(threshold, 8),
        "asof_proxy_veto_days": len(price_proxy_dates),
        "methodology_is_exploratory_not_preregistered": True,
        "risk_filter_veto_days": veto_days,
        "baseline_no_news": base,
        "asof_abs_5day_return_proxy_not_news": prices_only,
        "hindsight_worst_trades_oracle_NOT_VALID": oracle_loss,
        "hindsight_best_trades_anti_oracle_NOT_VALID": oracle_gain,
        "random_news_placebo": {
            "repetitions": n_placebo,
            "median_delta_jpy": round(median(placebo), 2),
            "p10_delta_jpy": round(_quantile(placebo, 0.1), 2),
            "p90_delta_jpy": round(_quantile(placebo, 0.9), 2),
            "min_delta_jpy": round(min(placebo), 2),
            "max_delta_jpy": round(max(placebo), 2),
            "fraction_positive": round(sum(x > 0 for x in placebo) / len(placebo), 3),
        },
        "all_news_sources_missing_diagnostic": no_feed_any_day,
        "random_missing_coverage_placebo": {
            "news_veto_count": 0,
            "unknown_coverage_per_run": veto_days,
            "median_delta_jpy": round(median(
                [x["b_minus_a_jpy"] for x in missing_cases]), 2),
        },
    }


if __name__ == "__main__":
    import json
    print(json.dumps(experiment(), indent=2, sort_keys=True, ensure_ascii=False))
