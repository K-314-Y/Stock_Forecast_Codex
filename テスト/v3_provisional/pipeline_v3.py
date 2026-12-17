"""Offline provisional experiment. No file readers, network, or production imports."""
from dataclasses import dataclass
from datetime import date
import json
import math
from synthetic_fixtures import Bar, SYNTHETIC_ONLY, make_bars, synthetic_weekdays

HOLDOUT = date(2026, 4, 1)
TRAIN_START, TRAIN_END = date(2024, 11, 18), date(2025, 10, 30)
VAL_START, VAL_END = date(2025, 11, 4), date(2026, 3, 30)
AUTHORIZATION = 'TRAIN_NOT_AUTHORIZED'
LOT, INITIAL_CASH = 100, 150000.0
TICK, FEE_RATE, RIDGE_ALPHA = 1.0, .001, 10.0
# Fixed invented tick, symmetric proportional fee, no exchange/PIT claim.


@dataclass(frozen=True)
class Row:
    symbol: str
    asof: date
    label_day: date
    features: tuple
    previous_close: float
    r_cc: float
    r_oc: float
    next_bar: Bar


def validate_input(bars, *, rights_verified=False, pit_verified=False,
                   forward_eligible=False, authorization=AUTHORIZATION):
    if (rights_verified is not False or pit_verified is not False
            or forward_eligible is not False or authorization != AUTHORIZATION):
        raise ValueError('Unexpected rights/eligibility/authorization flag')
    if not bars:
        raise ValueError('Empty synthetic input')
    seen, previous = set(), {}
    for b in bars:
        if type(b) is not Bar or b.source != SYNTHETIC_ONLY:
            raise ValueError('Synthetic fixture type/source required')
        if type(b.session) is not date or b.session >= HOLDOUT:
            raise ValueError('Holdout or invalid session rejected, never filtered')
        if b.symbol not in {f'SYN{i:03}' for i in range(1, 11)}:
            raise ValueError('Synthetic symbol required')
        if b.session not in SESSION_SET:
            raise ValueError('Session outside invented calendar')
        if (b.symbol, b.session) in seen or b.session <= previous.get(b.symbol, date.min):
            raise ValueError('Duplicate or out-of-order session')
        prices = (b.open, b.high, b.low, b.close)
        if any(type(p) not in (int, float) or not math.isfinite(p) or p <= 0 for p in prices):
            raise ValueError('Invalid prices')
        if b.low > min(b.open, b.close) or b.high < max(b.open, b.close) or b.low > b.high:
            raise ValueError('Invalid OHLC envelope')
        if type(b.volume) is not int or b.volume < 0:
            raise ValueError('Invalid volume')
        seen.add((b.symbol, b.session))
        previous[b.symbol] = b.session
    for symbol in previous:
        actual = [b.session for b in bars if b.symbol == symbol]
        if actual != SESSIONS:
            raise ValueError('Missing invented session')


SESSIONS = synthetic_weekdays()
SESSION_SET = set(SESSIONS)


def features_at(history):
    """Only completed closes through as-of; 60 previous sessions required."""
    if len(history) < 61:
        raise ValueError('60-session burnin required')
    closes = [b.close for b in history]
    return (closes[-1] / closes[-6] - 1,
            closes[-1] / closes[-21] - 1,
            closes[-1] / closes[-61] - 1)


def build_rows(bars, **flags):
    validate_input(bars, **flags)
    groups = {}
    for b in bars:
        groups.setdefault(b.symbol, []).append(b)
    rows = []
    for symbol, history in groups.items():
        for i in range(60, len(history) - 1):
            current, following = history[i:i + 2]
            if current.session > VAL_END:
                continue
            rows.append(Row(symbol, current.session, following.session,
                            features_at(history[:i + 1]), current.close,
                            following.close / current.close - 1,
                            following.close / following.open - 1, following))
    return rows


def split_rows(rows):
    train = [r for r in rows if TRAIN_START <= r.asof <= TRAIN_END
             and r.label_day <= date(2025, 10, 31)]
    validation = [r for r in rows if VAL_START <= r.asof <= VAL_END
                  and r.label_day <= date(2026, 3, 31)]
    return train, validation


@dataclass(frozen=True)
class Ridge:
    means: tuple
    scales: tuple
    intercept: float
    coefficients: tuple
    target: str

    def predict(self, features):
        return self.intercept + sum(w * (x - m) / s for w, x, m, s in
                                    zip(self.coefficients, features, self.means, self.scales))


def fit_ridge(rows, target='r_cc'):
    """Training-only standardization; fixed positive alpha; Cholesky solve."""
    if target not in ('r_cc', 'r_oc') or not rows:
        raise ValueError('Invalid training target/input')
    if any(not TRAIN_START <= r.asof <= TRAIN_END
           or r.label_day > date(2025, 10, 31) for r in rows):
        raise ValueError('Only train rows may fit model or scaler')
    if any(r.label_day <= r.asof or r.label_day != r.next_bar.session
           or len(r.features) != 3
           or any(type(v) not in (int, float) or not math.isfinite(v)
                  for v in r.features)
           or any(type(v) not in (int, float) or not math.isfinite(v)
                  for v in (r.r_cc, r.r_oc, r.previous_close))
           or r.previous_close <= 0 for r in rows):
        raise ValueError('Invalid training row chronology or numeric features')
    n, p = len(rows), 3
    means = tuple(sum(r.features[j] for r in rows) / n for j in range(p))
    scales = tuple(max(math.sqrt(sum((r.features[j] - means[j]) ** 2 for r in rows) / n), 1e-12)
                   for j in range(p))
    x = [tuple((v - m) / s for v, m, s in zip(r.features, means, scales)) for r in rows]
    y = [getattr(r, target) for r in rows]
    intercept = sum(y) / n
    a = [[sum(v[j] * v[k] for v in x) + (RIDGE_ALPHA if j == k else 0)
          for k in range(p)] for j in range(p)]
    b = [sum(v[j] * (value - intercept) for v, value in zip(x, y)) for j in range(p)]
    lower = [[0.0] * p for _ in range(p)]
    for j in range(p):
        for k in range(j + 1):
            value = a[j][k] - sum(lower[j][q] * lower[k][q] for q in range(k))
            lower[j][k] = math.sqrt(value) if j == k else value / lower[k][k]
    z = [0.0] * p
    for j in range(p):
        z[j] = (b[j] - sum(lower[j][k] * z[k] for k in range(j))) / lower[j][j]
    w = [0.0] * p
    for j in reversed(range(p)):
        w[j] = (z[j] - sum(lower[k][j] * w[k] for k in range(j + 1, p))) / lower[j][j]
    return Ridge(means, scales, intercept, tuple(w), target)


def select_candidate(rows, cash, score):
    """Selection reads as-of fields only. Never inspect labels or next_bar."""
    eligible = [r for r in rows if r.previous_close * LOT * 1.05 <= cash]
    return min(eligible, key=lambda r: (-score(r.features), r.symbol)) if eligible else None


def execute(row, cash):
    """One long lot, flat at close; buy and sell each worsen by invented tick."""
    b = row.next_bar
    if b.high == b.low:
        return cash, 'NO_FILL_SINGLE_PRICE', 0.0
    if b.volume == 0:
        return cash, 'NO_FILL_ZERO_VOLUME', 0.0
    # A same-day round trip requires two distinct executions of LOT shares.
    # Total daily matched volume < 2*LOT cannot support both fills.
    # This is necessary, never sufficient: OHLCV alone cannot prove liquidity.
    if b.volume < 2 * LOT:
        return cash, 'NO_FILL_INSUFFICIENT_DAILY_VOLUME', 0.0
    cost = (b.open + TICK) * LOT * (1 + FEE_RATE)
    if cost > cash:
        return cash, 'NO_FILL_FUNDING', 0.0
    proceeds = max(0, b.close - TICK) * LOT * (1 - FEE_RATE)
    ending = cash - cost + proceeds
    assert ending >= 0
    return ending, 'FILLED', proceeds - cost


def evaluate(rows, score):
    if any(not VAL_START <= r.asof <= VAL_END or r.label_day >= HOLDOUT
           or r.label_day <= r.asof or r.label_day != r.next_bar.session
           for r in rows):
        raise ValueError('Detailed evaluation requires aligned next-session labels')
    days = {}
    for r in rows:
        days.setdefault(r.asof, []).append(r)
    cash, trades, no_trade, streak, longest = INITIAL_CASH, 0, 0, 0, 0
    peak_cash, max_eod_drawdown_jpy, max_eod_drawdown_pct = cash, 0.0, 0.0
    reasons = {}
    cc_error, oc_error, count = 0.0, 0.0, 0
    for day in sorted(days):
        daily = days[day]
        for r in daily:
            prediction = score(r.features)
            cc_error += (prediction - r.r_cc) ** 2
            oc_error += (prediction - r.r_oc) ** 2
            count += 1
        choice = select_candidate(daily, cash, score)
        if choice is None:
            status, profit = 'NO_CANDIDATE', 0.0
        else:
            cash, status, profit = execute(choice, cash)
        # End-of-day cash-equity drawdown. No claim about intraday excursions.
        peak_cash = max(peak_cash, cash)
        max_eod_drawdown_jpy = max(max_eod_drawdown_jpy, peak_cash - cash)
        max_eod_drawdown_pct = max(max_eod_drawdown_pct,
                                   (peak_cash - cash) / peak_cash)
        reasons[status] = reasons.get(status, 0) + 1
        if status == 'FILLED':
            trades += 1
            streak = streak + 1 if profit < 0 else 0
            longest = max(longest, streak)
        else:
            no_trade += 1  # No trade does not break a consecutive-trade losing streak.
    gross_profit = cash - INITIAL_CASH
    tax = max(0, gross_profit) * .20315
    return dict(sessions=len(days), observations=count, trades=trades,
                no_trade=no_trade, reasons=reasons, max_losing_streak=longest,
                ending_cash=cash, profit_before_tax=gross_profit, estimated_tax=tax,
                ending_cash_after_tax=cash - tax,
                max_eod_drawdown_jpy=max_eod_drawdown_jpy,
                max_eod_drawdown_pct=max_eod_drawdown_pct,
                mse_cc=cc_error / count if count else None,
                mse_oc=oc_error / count if count else None)


def run(bars=None, **flags):
    rows = build_rows(make_bars() if bars is None else bars, **flags)
    train, validation = split_rows(rows)
    models = {target: fit_ridge(train, target) for target in ('r_cc', 'r_oc')}
    scores = {'five_day_reversal': lambda x: -x[0],
              **{f'ridge_{target}': model.predict for target, model in models.items()}}
    metrics = {name: evaluate(validation, score) for name, score in scores.items()}
    baseline = metrics['five_day_reversal']['ending_cash_after_tax']
    for value in metrics.values():
        value['cash_difference_vs_baseline'] = value['ending_cash_after_tax'] - baseline
    return dict(status=SYNTHETIC_ONLY, authorization=AUTHORIZATION,
                rights_verified=False, pit_verified=False, forward_eligible=False,
                real_model_qualified=False, real_trading=False, holdout_read=False,
                train_count=len(train), validation_count=len(validation), metrics=metrics)


if __name__ == '__main__':
    print(json.dumps(run(), sort_keys=True, indent=2))
