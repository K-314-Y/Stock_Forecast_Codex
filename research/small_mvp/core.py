"""Train/validation selection, frozen predictors, and raw-price cash simulation."""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from decimal import Decimal, ROUND_HALF_UP

from . import CONTRACT_VERSION
from .data import ContractError, Dataset, FEATURE_NAMES, WARMUP, digest, iso_date


@dataclass(frozen=True)
class Config:
    train_end: str
    validation_end: str
    fee_per_side: str = "0"
    signal_threshold: float = 0.0005
    ridge_alpha: float = 10.0
    diagnostic_flat_band: float = 0.002
    initial_cash_jpy: int = 150000
    lot_size: int = 100
    warmup_sessions: int = WARMUP

    def validate(self, data: Dataset) -> None:
        if any(type(v) is not int for v in (self.initial_cash_jpy, self.lot_size, self.warmup_sessions)):
            raise ContractError("capital/lot/warmup must be integers")
        if not isinstance(self.fee_per_side, str):
            raise ContractError("fee must be a decimal string")
        for value in (self.signal_threshold, self.ridge_alpha, self.diagnostic_flat_band):
            if type(value) not in (int, float):
                raise ContractError("model parameters must be numbers")
        iso_date(self.train_end)
        iso_date(self.validation_end)
        if self.train_end not in data.sessions or self.validation_end not in data.sessions:
            raise ContractError("split boundaries must be declared sessions")
        a, b = data.sessions.index(self.train_end), data.sessions.index(self.validation_end)
        if a < WARMUP + 19 or b - a < 10 or len(data.sessions) - b - 1 < 10:
            raise ContractError("require 70-session warmup, >=20 train, >=10 validation, >=10 holdout targets")
        if (self.initial_cash_jpy, self.lot_size, self.warmup_sessions) != (150000, 100, WARMUP):
            raise ContractError("v1 fixes capital=150000, lot=100, warmup=70")
        try:
            fee = Decimal(self.fee_per_side)
        except ArithmeticError as exc:
            raise ContractError("invalid fee") from exc
        if not fee.is_finite() or not 0 <= fee <= 10000:
            raise ContractError("fee must be finite and between 0 and 10000 JPY per side")
        if (not math.isfinite(self.signal_threshold) or self.signal_threshold < 0
                or not math.isfinite(self.ridge_alpha) or self.ridge_alpha <= 0
                or not math.isfinite(self.diagnostic_flat_band) or self.diagnostic_flat_band < 0):
            raise ContractError("invalid fixed model/diagnostic parameters")


def fold_sessions(data: Dataset, config: Config) -> dict[str, list[str]]:
    return {
        "train": [s for s in data.sessions[WARMUP:] if s <= config.train_end],
        "validation": [s for s in data.sessions if config.train_end < s <= config.validation_end],
        "holdout": [s for s in data.sessions if s > config.validation_end],
    }


def feature_table(data: Dataset, targets: list[str]) -> dict:
    table = {}
    indexes = {s: i for i, s in enumerate(data.sessions)}
    for target in targets:
        i = indexes[target]
        if i < 1:
            raise ContractError("target has no prior declared session")
        as_of = data.sessions[i - 1]
        table[target] = {ticker: data.features(as_of, ticker) for ticker in data.universe}
    return table


def training_examples(data: Dataset, targets: list[str], table: dict) -> tuple[list, list, list]:
    xs, ys, keys = [], [], []
    for target in targets:
        as_of = data.sessions[data.sessions.index(target) - 1]
        for ticker in data.universe:
            features, _ = table[target][ticker]
            outcome = data.bars.get((target, ticker))
            if (features is None or outcome is None or not outcome.valid
                    or not data.event_ok(outcome, as_of)):
                continue
            y = float(outcome.close / outcome.open - 1)
            if math.isfinite(y):
                xs.append(features)
                ys.append(y)
                keys.append((target, ticker))
    return xs, ys, keys


def baseline_model() -> dict:
    # Fixed 5-session reversal, in return units. No validation parameter search.
    return {"kind": "fixed_reversal", "coefficient_return_5": -0.10}


def fit_ridge(xs: list, ys: list, alpha: float) -> dict | None:
    try:
        import numpy as np
    except ImportError:
        return None
    if len(xs) < 20:
        raise ContractError("too few valid training examples")
    x, y = np.asarray(xs, dtype=float), np.asarray(ys, dtype=float)
    mean, scale = x.mean(axis=0), x.std(axis=0)
    scale = np.where(scale > 1e-12, scale, 1.0)
    z, intercept = (x - mean) / scale, float(y.mean())
    weights = np.linalg.solve(z.T @ z + alpha * np.eye(x.shape[1]), z.T @ (y - intercept))
    if not np.all(np.isfinite(weights)):
        raise ContractError("nonfinite ridge fit")
    return {"kind": "ridge", "alpha": alpha, "numpy_version": np.__version__, "mean": mean.tolist(), "scale": scale.tolist(),
            "weights": weights.tolist(), "intercept": intercept}


def predict(model: dict, features: tuple) -> float:
    if model["kind"] == "fixed_reversal":
        value = model["coefficient_return_5"] * features[0]
    elif model["kind"] == "ridge":
        value = model["intercept"] + math.fsum(
            w * (x - m) / s for x, m, s, w in
            zip(features, model["mean"], model["scale"], model["weights"], strict=True))
    else:
        raise ContractError("unsupported frozen model")
    if not math.isfinite(value):
        raise ContractError("nonfinite model score")
    return value


def money(value: Decimal) -> float:
    return float(value.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP))


def simulate(data: Dataset, config: Config, targets: list[str], table: dict, model: dict,
             *, conservative: bool, abstain_all: bool = False, naive: bool = False) -> dict:
    """Rank with t information; test affordability at t+1 open; never rank by t+1 close."""
    cash, fee = Decimal(config.initial_cash_jpy), Decimal(config.fee_per_side)
    peak, drawdown = cash, Decimal(0)
    days, unresolved = [], None
    for target in targets:
        as_of = data.sessions[data.sessions.index(target) - 1]
        candidates = []
        if not abstain_all:
            for ticker, (features, _) in table[target].items():
                if features is None:
                    continue
                score = 1.0 if naive else predict(model, features)
                if score > (0 if naive else config.signal_threshold):
                    candidates.append((score, ticker))
        candidates.sort(key=(lambda item: item[1]) if naive else (lambda item: (-item[0], item[1])))
        selected = None
        entry_rejections = []
        for score, ticker in candidates:
            bar = data.bars.get((target, ticker))
            # Do not inspect the target close/high/low/volume to select a runner-up.
            if (bar is None or bar.open is None or bar.tick is None
                    or not data.event_ok(bar, as_of)):
                entry_rejections.append({"ticker": ticker, "reason": "UNVERIFIED_OR_MISSING_OPEN"})
                continue
            buy = bar.open + (bar.tick if conservative else 0)
            cost = buy * config.lot_size + fee
            if cost > cash:
                entry_rejections.append({"ticker": ticker, "reason": "UNAFFORDABLE_100_SHARES"})
                continue
            selected = score, ticker, bar, buy, cost
            break
        day = {"target_session": target, "as_of_session": as_of, "entry_rejections": entry_rejections}
        if selected is None:
            day.update(status="ABSTAIN", cash_jpy=money(cash),
                       reason="VALIDATION_NO_TRADE" if abstain_all else "NO_ELIGIBLE_AFFORDABLE_SIGNAL")
            days.append(day)
            continue
        score, ticker, bar, buy, cost = selected
        sell = None if bar.close is None else bar.close - (bar.tick if conservative else 0)
        if not bar.valid or sell is None or sell <= 0:
            # The open would already have been selected. Missing outcomes cannot be
            # filled or used to move to another ticker. Remaining equity is unknown.
            day.update(status="UNRESOLVED_OUTCOME", ticker=ticker, score=score,
                       buy_price=str(buy), reason="INVALID_RAW_OUTCOME_NO_FABRICATED_FILL")
            days.append(day)
            unresolved = target
            break
        pnl = sell * config.lot_size - fee - cost
        cash += pnl
        peak = max(peak, cash)
        drawdown = max(drawdown, peak - cash)
        day.update(status="TRADE", ticker=ticker, score=score, shares=config.lot_size,
                   buy_price=str(buy), sell_price=str(sell), fees_jpy=money(2 * fee),
                   net_pnl_jpy=money(pnl), cash_jpy=money(cash))
        days.append(day)
    profit = cash - config.initial_cash_jpy
    tax = (max(Decimal(0), profit) * Decimal("0.20315")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    complete = unresolved is None
    return {"fill_assumption": "ONE_SUPPLIED_TICK_PER_SIDE" if conservative else "EXACT_RAW_BAR_OPEN_CLOSE",
            "complete": complete, "halted_at": unresolved, "requested_sessions": len(targets),
            "processed_sessions": len(days), "trade_count": sum(d["status"] == "TRADE" for d in days),
            "ending_cash_before_tax_jpy": money(cash) if complete else None,
            "net_profit_before_tax_jpy": money(profit) if complete else None,
            "simplistic_period_tax_jpy": money(tax) if complete else None,
            "net_profit_after_tax_jpy": money(profit - tax) if complete else None,
            "max_close_equity_drawdown_jpy": money(drawdown) if complete else None,
            "exploratory_1600_jpy_reached": profit - tax >= 1600 if complete else None,
            "days": days}


def both_fills(data, config, targets, table, model, **kwargs) -> dict:
    return {name: simulate(data, config, targets, table, model, conservative=flag, **kwargs)
            for name, flag in (("optimistic", False), ("conservative", True))}


def develop(data: Dataset, config: Config, implementation_hash: str) -> tuple[dict, dict]:
    """Only training labels and validation performance may reach the frozen payload."""
    config.validate(data)
    folds = fold_sessions(data, config)
    train_table = feature_table(data, folds["train"])
    xs, ys, keys = training_examples(data, folds["train"], train_table)
    if len({k[0] for k in keys}) < 20:
        raise ContractError("require >=20 training target sessions with valid labels")
    models = [baseline_model()]
    ridge = fit_ridge(xs, ys, config.ridge_alpha)
    if ridge is not None:
        models.append(ridge)
    validation_table = feature_table(data, folds["validation"])
    if sum(any(features is not None for features, _ in entries.values())
           for entries in validation_table.values()) < 10:
        raise ContractError("require >=10 validation sessions with usable features")
    validation = {m["kind"]: both_fills(data, config, folds["validation"], validation_table, m)
                  for m in models}
    eligible = [m for m in models if validation[m["kind"]]["conservative"]["complete"]
                and validation[m["kind"]]["optimistic"]["complete"]]
    if not eligible:
        raise ContractError("no candidate has complete validation execution outcomes")
    # Stable tie-break: fixed baseline before ridge. No parameter sweep/refit.
    best = max(eligible, key=lambda m: validation[m["kind"]]["conservative"]["net_profit_after_tax_jpy"])
    best_profit = validation[best["kind"]]["conservative"]["net_profit_after_tax_jpy"]
    payload = {
        "contract_version": CONTRACT_VERSION, "implementation_sha256": implementation_hash,
        "config": asdict(config), "feature_names": list(FEATURE_NAMES), "target": "NEXT_SESSION_RAW_CLOSE/RAW_OPEN-1",
        "model": best, "abstain_all": best_profit <= 0,
        "selection_rule": "max validation conservative after-tax PnL; fixed baseline wins ties; no-trade if <=0",
        "development_hash": data.history_hash(config.validation_end),
        "training": {"example_count": len(xs), "first_target": keys[0][0], "last_target": keys[-1][0],
                     "label_keys_sha256": digest(keys), "scaler_fit": "TRAIN_ONLY"},
        "validation_candidate_profit_jpy": {
            name: result["conservative"]["net_profit_after_tax_jpy"] for name, result in validation.items()},
        "ridge_status": "TRAINED" if ridge is not None else "NUMPY_UNAVAILABLE_FIXED_BASELINE_ONLY",
        "no_retraining": True, "forward_eligible": False, "pit_verified": False,
    }
    freeze = {**payload, "freeze_id": digest(payload)}
    return freeze, {"validation": validation, "folds": {k: {"first": v[0], "last": v[-1], "sessions": len(v)}
                                                         for k, v in folds.items()}}


def verify_freeze(freeze: dict, data: Dataset, implementation_hash: str) -> Config:
    if not isinstance(freeze, dict) or "freeze_id" not in freeze:
        raise ContractError("invalid freeze")
    if freeze["freeze_id"] != digest({k: v for k, v in freeze.items() if k != "freeze_id"}):
        raise ContractError("freeze integrity mismatch")
    if (freeze.get("contract_version") != CONTRACT_VERSION
            or freeze.get("implementation_sha256") != implementation_hash
            or freeze.get("feature_names") != list(FEATURE_NAMES)
            or freeze.get("no_retraining") is not True or freeze.get("forward_eligible") is not False):
        raise ContractError("freeze implementation/contract mismatch")
    try:
        config = Config(**freeze["config"])
    except (KeyError, TypeError) as exc:
        raise ContractError("invalid frozen config") from exc
    config.validate(data)
    if data.history_hash(config.validation_end) != freeze.get("development_hash"):
        raise ContractError("training/validation input changed since freeze")
    return config


def evaluate_holdout(data: Dataset, freeze: dict, development: dict) -> dict:
    config = Config(**freeze["config"])
    targets = fold_sessions(data, config)["holdout"]
    table = feature_table(data, targets)
    selected = both_fills(data, config, targets, table, freeze["model"], abstain_all=freeze["abstain_all"])
    naive = both_fills(data, config, targets, table, baseline_model(), naive=True)
    # Direction classes use realized close-to-close returns and are descriptive only.
    direction_counts = {"UP": 0, "FLAT": 0, "DOWN": 0, "SKIP": 0}
    for target in targets:
        as_of = data.sessions[data.sessions.index(target) - 1]
        for ticker in data.universe:
            previous, bar = data.bars.get((as_of, ticker)), data.bars.get((target, ticker))
            if (previous is None or bar is None or not previous.valid or not bar.valid
                    or not data.event_ok(previous, as_of) or not data.event_ok(bar, as_of)):
                direction_counts["SKIP"] += 1
                continue
            ret = float(bar.close / (previous.close * bar.factor) - 1)
            label = "UP" if ret > config.diagnostic_flat_band else "DOWN" if ret < -config.diagnostic_flat_band else "FLAT"
            direction_counts[label] += 1
    invalid_features = {}
    for entries in table.values():
        for _, reason in entries.values():
            invalid_features[reason] = invalid_features.get(reason, 0) + 1
    holdout_bars = [b for (s, _), b in data.bars.items() if s in targets]
    expected_rows = len(targets) * len(data.universe)
    valid_rows = sum(b.valid for b in holdout_bars)
    coverage_complete = len(holdout_bars) == valid_rows == expected_rows
    return {
        "contract_version": CONTRACT_VERSION, "freeze_id": freeze["freeze_id"],
        "status": "SYNTHETIC_RESEARCH" if data.source["synthetic"] else "RETROSPECTIVE_LOCAL_RESEARCH",
        "evaluation_status": "COMPLETE" if coverage_complete and all(r["complete"] for r in selected.values())
                             else "INCOMPLETE_INPUT_OR_OUTCOME",
        "forward_eligible": False, "pit_verified": False, "selected_model": freeze["model"]["kind"],
        "validation_chose_no_trade": freeze["abstain_all"], **development,
        "holdout": selected, "holdout_naive_first_affordable": naive,
        "holdout_no_trade": {"net_profit_after_tax_jpy": 0, "max_close_equity_drawdown_jpy": 0, "trade_count": 0},
        "holdout_feature_status_counts": invalid_features,
        "holdout_raw_coverage": {"complete_ohlcv_tick_coverage": coverage_complete, "expected_rows": expected_rows,
                                 "observed_rows": len(holdout_bars),
                                 "valid_ohlcv_tick_rows": valid_rows},
        "diagnostic_only_close_to_close": {"flat_band": config.diagnostic_flat_band, "realized_class_counts": direction_counts,
                                           "used_for_trade_pnl_or_model_selection": False},
        "tax_assumption": "max(0,total period realized profit after fees/slippage)*20.315%; terminal sensitivity only",
        "limitations": ["Retrospective replay; retrieved_at is not initial publication time or PIT evidence.",
                        "Exact bar fills and supplied one-tick fills are assumptions; no liquidity/auction guarantee.",
                        "Drawdown uses realized end-of-session equity; no intraday stops or intraday drawdown.",
                        "1600 JPY is an exploratory whole-holdout target, not a monthly forecast or assurance.",
                        "Current-listing universe may create survivorship bias; rights/evidence are caller attestations."],
    }


def forward_record(data: Dataset, freeze: dict, as_of: str, target: str, implementation_hash: str) -> dict:
    config = verify_freeze(freeze, data, implementation_hash)
    iso_date(as_of)
    iso_date(target)
    if as_of not in data.sessions or target not in data.sessions:
        raise ContractError("forward dates outside explicit calendar")
    if data.sessions.index(target) != data.sessions.index(as_of) + 1 or as_of < config.validation_end:
        raise ContractError("forward requires next session and a post-validation information cutoff")
    predictions = []
    for ticker in data.universe:
        features, reason = data.features(as_of, ticker)
        score = predict(freeze["model"], features) if features is not None else None
        predictions.append({"ticker": ticker, "status": reason, "features": list(features) if features else None,
                            "score": score, "signal_eligible": score is not None
                            and score > config.signal_threshold and not freeze["abstain_all"]})
    predictions.sort(key=lambda p: (p["score"] is None, -(p["score"] or 0), p["ticker"]))
    return {"contract_version": CONTRACT_VERSION, "freeze_id": freeze["freeze_id"],
            "as_of_session": as_of, "target_session": target, "mode": "OFFLINE_REPLAY_ONLY",
            "forward_eligible": False, "pit_verified": False,
            "history_sha256": data.history_hash(as_of), "provider": data.source["provider"],
            "retrieved_at": data.source["retrieved_at"], "available_at": None,
            "affordability": "CHECK_RAW_OPEN_AND_CASH_AT_TARGET_OPEN; ranking is not an order",
            "predictions": predictions}
