"""Research-only conditional sensitivity of the frozen main-board source events."""
from __future__ import annotations

import hashlib
import json
import sys
from collections import Counter
from pathlib import Path
from unittest.mock import patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import pa_rule_engine
pa_rule_engine.__path__.append(str(ROOT / "cache/backtest_restore_tmp/pa_rule_engine"))
from research_strategy_refinement_20260905 import BASELINE, Study, _drop_gate, _modern_context, _old_context, engine, make_portfolio, period
from research_price_action_29_documents import CURRENT_RULE

OUT = ROOT / "reports/robustness_20261118"
SEEDS = list(range(20261118, 20261130))
PLAN = {"capitals": [50000, 500000], "single_leg_extra_bps": [5, 10, 20, 40],
        "drop_fraction": .10, "seeds": SEEDS, "combined_drop_slip": [0.10, 10],
        "neighbors": {"trail_activation_pct": [22, 28], "giveback_pct": [12, 18],
                      "name_cap_pct": [18, 22], "max_positions": [16, 20]},
        "posthoc_adversaries": ["remove 1 and 5 most profitable symbols in baseline realized PnL, entire period"],
        "timing": ["shift all routed weights one extra session", "no same-session sale proceeds for buys except open rebalance"],
        "bootstrap": {"stationary_circular_blocks_days": [10, 20, 40], "paths_each": 1000, "seed": 20261118},
        "limits": "Archived main-board trade source, not fresh stock/technical signal rebuild. Net win by sell batch. All windows overlapping unless stated. Bootstrap is conditional on historical path, not a forecast or probability of real loss."}


def write(filename, value):
    target = OUT / filename
    target.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")


def bootstrap(path, capital, mean_block, seed=20261118, runs=1000):
    returns = np.diff(np.log(np.array([capital] + [row["equity"] for row in path])))
    generator = np.random.default_rng(seed)
    number = len(returns)
    restart = generator.random((runs, number)) < 1 / mean_block
    draws = generator.integers(0, number, size=(runs, number))
    picks = draws[:, 0].copy()
    log_equity = np.zeros(runs)
    peaks = np.zeros(runs)
    worst = np.zeros(runs)
    for index in range(number):
        if index:
            picks = np.where(restart[:, index], draws[:, index], (picks + 1) % number)
        log_equity += returns[picks]
        peaks = np.maximum(peaks, log_equity)
        worst = np.maximum(worst, 1 - np.exp(log_equity - peaks))
    total = np.expm1(log_equity) * 100
    return {"block_days": mean_block, "paths": runs, "seed": seed,
            "dd_p05_p50_p95": np.round(np.percentile(worst*100, [5,50,95]), 3).tolist(),
            "return_p05_p50_p95": np.round(np.percentile(total, [5,50,95]), 3).tolist(),
            "share_drawdown_ge12_pct": round(float(np.mean(worst >= .12)*100), 2),
            "share_nonpositive_pct": round(float(np.mean(total <= 0)*100), 2)}


def run(study, capital, *, slip=0, drop=0, seed=0, max_positions=18, cap=.20,
        activate=25, giveback=15, shift_route=False, exclusions=(), liquidity=False):
    market, dates, sources, weights, *_ = study.context
    if shift_route:
        weights = np.concatenate((np.zeros_like(weights[:1]), weights[:-1]))
    gate = _drop_gate(drop, seed)
    portfolio = make_portfolio(market, study.features, BASELINE)
    if liquidity:
        class CashConservative(portfolio):
            def rebalance_down(self, weights, prices, opens, trading_date):
                super().rebalance_down(weights, prices, opens, trading_date)
                self.starting_cash_limit = self.cash

            def buy(self, strategy, symbol, name, price, target_value, trading_date, reason):
                balance = self.cash
                self.cash = min(balance, self.starting_cash_limit)
                unavailable = balance - self.cash
                super().buy(strategy, symbol, name, price, target_value, trading_date, reason)
                self.starting_cash_limit = self.cash
                self.cash += unavailable
        portfolio = CashConservative
    with patch.object(engine, "ReplayPortfolio", portfolio):
        return engine.run_variant(CURRENT_RULE, market=market, dates=dates, source_results=sources,
            weights=weights, initial_cash=capital, max_positions=max_positions, switch_mode="strict",
            adverse_slippage_bps=slip, entry_priority=study.original_rank, entry_fraction=study.fraction,
            entry_gate=lambda strategy, day, symbol: symbol not in exclusions and (gate is None or gate(strategy, day, symbol)),
            max_position_fraction=cap, trend_profit_trail_activate_pct=activate,
            trend_profit_trail_giveback_pct=giveback)


def summarize(replay, capital):
    dates = [row["date"] for row in replay["equity_curve"]]
    periods = {"full": (dates[0],dates[-1]), "train": (dates[0],"2025-09-30"),
               "validation": ("2025-10-01",dates[-1]), "focus": ("2024-10-10",dates[-1]),
               "2026": ("2026-01-01",dates[-1])}
    return {key: period(replay, start, stop, capital) for key, (start,stop) in periods.items()
            if start <= stop and dates[-1] >= start}


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    write("perturb_plan.json", PLAN)
    study = Study(_modern_context(), lag_sizing_state=True)
    for capital in PLAN["capitals"]:
        filename = f"perturb_{capital}.json"
        results = {"capital": capital, "cases": {}}
        def execute(label, **kwargs):
            replay = run(study, capital, **kwargs)
            results["cases"][label] = {"inputs": kwargs, "periods": summarize(replay, capital),
                                      "gate_skips": replay["entry_gate_skips"]}
            write(filename, results)
            print(capital, label, results["cases"][label]["periods"]["full"]["return_pct"], flush=True)
            return replay
        base = execute("baseline")
        prior = ROOT / f"reports/experiments/strategy_refinement_20260905/baseline_{capital}_0bp_0drop_live0_lag1.json"
        archived = json.loads(prior.read_text(encoding="utf-8"))
        results["baseline_audit"] = {"source": str(prior.relative_to(ROOT)), "daily_equity_identical": base["equity_curve"] == archived["equity_curve"],
                                     "transactions_identical": base["transaction_details"] == archived["transaction_details"],
                                     "source_sha256": hashlib.sha256(prior.read_bytes()).hexdigest()}
        results["bootstrap"] = [bootstrap(base["equity_curve"], capital, block) for block in (10,20,40)]
        pnl = Counter()
        for trade in base["transaction_details"]:
            if trade["side"] == "SELL":
                pnl[trade["symbol"]] += trade["realized_pnl"]
        top = [symbol for symbol, _ in pnl.most_common(5)]
        results["winning_symbols_ex_post"] = [{"symbol": symbol, "realized_pnl": round(pnl[symbol],2)} for symbol in top]
        for size in (1,5):
            execute(f"omit_top_{size}", exclusions=top[:size])
        for bp in PLAN["single_leg_extra_bps"]:
            execute(f"cost_{bp}bp", slip=bp)
        execute("route_lag1", shift_route=True)
        execute("cash_only_at_open", liquidity=True)
        for name, values in {"activate": [22,28], "giveback": [12,18], "cap": [.18,.22], "max_positions": [16,20]}.items():
            for value in values:
                execute(f"{name}_{value}", **{name:value})
        for seed in SEEDS:
            execute(f"drop10_seed{seed}", drop=.10, seed=seed)
            execute(f"cost10_drop10_seed{seed}", slip=10, drop=.10, seed=seed)
        for prefix in ("drop10_seed", "cost10_drop10_seed"):
            subset = [value["periods"] for key,value in results["cases"].items() if key.startswith(prefix)]
            results[prefix] = {window: {
                "return_min_median_max": np.round(np.percentile([row[window]["return_pct"] for row in subset],[0,50,100]),3).tolist(),
                "dd_min_median_max": np.round(np.percentile([row[window]["max_drawdown_pct"] for row in subset],[0,50,100]),3).tolist(),
                "dd_ge12_count": sum(row[window]["max_drawdown_pct"] >= 12 for row in subset)
                } for window in subset[0]}
        write(filename, results)
    del study
    old = Study(_old_context(), lag_sizing_state=True)
    old_result = {}
    for capital in PLAN["capitals"]:
        for label,kwargs in [("base",{}), ("cost10_drop10", {"slip":10,"drop":.10,"seed":SEEDS[0]})]:
            replay = run(old, capital, **kwargs)
            old_result[f"{capital}_{label}"] = summarize(replay, capital)["full"]
            write("perturb_old.json", old_result)


if __name__ == "__main__":
    main()
