"""Isolated, predeclared refinement study; never changes the dashboard/config.

Replays archived source trades, NOT a fresh full-universe signal backtest.
Selection uses only data ending 2025-09-30. The subsequent period has already
been researched historically and is therefore a reused validation period.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if "--current-runtime" in sys.argv:
    # Production modules take precedence; only deleted historical helper modules
    # (e.g. alternative_strategies) may fall back to the restored package tree.
    sys.path.insert(0, str(ROOT))
    import pa_rule_engine
    pa_rule_engine.__path__.append(str(ROOT / "cache/backtest_restore_tmp/pa_rule_engine"))
for path in (ROOT, ROOT / "tools", ROOT / "cache" / "backtest_restore_tmp"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import backtest_total_trend_exit_2018_2026 as engine
from audit_dynamic_router_transaction_replay import ReplayPortfolio
from research_price_action_29_documents import CURRENT_RULE, OverlayCase, _current_fraction
from stress_price_action_priority_candidate import _modern_context, _old_context, _priority, _drop_gate
from optimize_activity_position_tilts import metrics
from pa_rule_engine.universe import price_limit_filter_pct

OUTPUT = ROOT / "reports" / "strategy_refinement_20260905.json"
DETAILS = ROOT / "reports" / "experiments" / "strategy_refinement_20260905"
TRAIN_END = date(2025, 9, 30)
CASE = OverlayCase("trend_fast_priority", "冻结趋势与快速突破价格行为排序", "baseline",
                   priority=True, priority_strategies=("trend", "fast"))


@dataclass(frozen=True)
class Proposal:
    name: str
    label: str
    volatility_target: float = 0.0  # ATR14 / close; allocation multiplier, not a stop
    volatility_floor: float = 0.60
    volatility_ceiling: float = 1.0
    targets: tuple[str, ...] = ("trend", "fast")
    efficiency_weight: float = 0.0
    downside_weight: float = 0.0
    stalled_days: int = 0
    # No extra exit after a favourable closing excursion >= this entry ATR.
    stalled_excursion_atr: float = 1.0
    single_position_cap: float = 0.20


BASELINE = Proposal("baseline", "归档冻结基线")


def proposals() -> list[Proposal]:
    """Freeze this list before observing this study's outcomes; no giant grid."""
    rows = [BASELINE]
    for target in (0.025, 0.035, 0.045):
        rows.append(Proposal(f"vol_tf_{target:.3f}", f"趋势/突破波动预算 {target:.1%}",
                             volatility_target=target))
    for target in (0.025, 0.035):
        rows.append(Proposal(f"vol_all_{target:.3f}", f"所有子策略波动预算 {target:.1%}",
                             volatility_target=target,
                             targets=("trend", "fast", "small", "range", "crowd")))
    for target in (0.025, 0.035):
        rows.append(Proposal(f"vol_balanced_{target:.3f}", f"波动再分配 {target:.1%}，最高1.2倍",
                             volatility_target=target, volatility_floor=0.75,
                             volatility_ceiling=1.20))
    for weight in (1.0, 2.0):
        rows.append(Proposal(f"efficiency_{weight:g}", f"趋势连贯度加分 {weight:g}",
                             efficiency_weight=weight))
        rows.append(Proposal(f"downside_{weight:g}", f"下跌波动扣分 {weight:g}",
                             downside_weight=weight))
    for days in (5, 8, 12):
        rows.append(Proposal(f"stalled_tf_{days}", f"趋势/突破 {days} 日无进展且走弱退出",
                             stalled_days=days))
        rows.append(Proposal(f"stalled_trend_{days}", f"仅趋势 {days} 日无进展且走弱退出",
                             stalled_days=days, targets=("trend",)))
    for cap in (0.12, 0.15, 0.18):
        rows.append(Proposal(f"cap_{cap:.2f}", f"单股上限 {cap:.0%}", single_position_cap=cap))
    # Two theory-led combinations fixed in advance, not assembled after validation.
    rows.append(Proposal("quality_vol", "连贯度加分1＋3.5%波动预算",
                         volatility_target=.035, efficiency_weight=1.0))
    rows.append(Proposal("quality_stalled", "连贯度加分1＋8日无进展退出",
                         efficiency_weight=1.0, stalled_days=8))
    return rows


class Features:
    def __init__(self, market: Any):
        self.market = market
        self.cache: dict[tuple[date, str], dict[str, float]] = {}

    def at(self, day: date, symbol: str) -> dict[str, float]:
        """Decision at day open: strictly reads rows BEFORE day, never day OHLC."""
        key = day, symbol
        if key in self.cache:
            return self.cache[key]
        row, col = self.market.date_index.get(day), self.market.symbol_index.get(symbol)
        result = {"atr": 0.0, "atr_pct": 0.0, "efficiency": 0.0, "downside": 0.0}
        if row is not None and col is not None and row >= 22:
            close = np.asarray(self.market.close[row - 22:row, col], dtype=float)
            high = np.asarray(self.market.high[row - 14:row, col], dtype=float)
            low = np.asarray(self.market.low[row - 14:row, col], dtype=float)
            if np.all(np.isfinite(close)) and np.all(close > 0):
                tr = np.maximum.reduce((high - low, abs(high - close[-15:-1]),
                                        abs(low - close[-15:-1])))
                if np.all(np.isfinite(tr)):
                    atr = float(np.mean(tr))
                    changes = np.diff(close[-21:])
                    path_length = float(np.sum(abs(changes)))
                    returns = changes / close[-21:-1]
                    downside = float(np.sqrt(np.mean(np.minimum(returns, 0.0) ** 2)))
                    result = {"atr": atr, "atr_pct": atr / close[-1],
                              "efficiency": float((close[-1] - close[-21]) / path_length)
                              if path_length > 0 else 0.0,
                              "downside": min(3.0, downside / .02)}
        self.cache[key] = result
        return result


def make_portfolio(market: Any, feature: Features, proposal: Proposal):
    class RefinedPortfolio(ReplayPortfolio):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.pending: dict[tuple[str, str], date] = {}
            self.entry_atr: dict[tuple[str, str], float] = {}
            self.best_close: dict[tuple[str, str], float] = {}
            self.blocked_today: set[tuple[str, str]] = set()

        def buy(self, strategy, symbol, name, price, target_value, trading_date, reason):
            key = strategy, symbol
            if key in self.blocked_today:
                self.skipped_buys += 1
                return
            new = key not in self.positions
            super().buy(strategy, symbol, name, price, target_value, trading_date, reason)
            if new and key in self.positions:
                self.entry_atr[key] = feature.at(trading_date, symbol)["atr"]
                self.best_close[key] = price

        def sell(self, key, price, quantity, trading_date, reason):
            super().sell(key, price, quantity, trading_date, reason)
            if key not in self.positions:
                self.pending.pop(key, None)
                self.entry_atr.pop(key, None)
                self.best_close.pop(key, None)

        def rebalance_down(self, weights, prices, opens, trading_date):
            self.blocked_today.clear()
            for key, signal_day in list(self.pending.items()):
                position = self.positions.get(key)
                if position is None:
                    self.pending.pop(key, None)
                    continue
                if signal_day >= trading_date or position.entry_date >= trading_date:
                    continue
                # Test raw opening price against inferred limit; opens already
                # includes extra stress slippage. No invented fill during suspension.
                r = market.date_index[trading_date]
                c = market.symbol_index[position.symbol]
                raw_open = float(market.open[r, c])
                previous = prices.get(position.symbol, 0.0)
                lower = 1.0 - price_limit_filter_pct(position.symbol, trading_date) / 100
                if not np.isfinite(raw_open) or raw_open <= 0 or previous <= 0:
                    continue
                if raw_open / previous <= lower:
                    continue
                execution_open = opens.get(position.symbol)
                if execution_open is None:
                    continue
                self.sell(key, execution_open * .9995, position.quantity, trading_date,
                          f"研究：无进展且走弱，{signal_day.isoformat()}收盘确认，次日开盘退出")
                self.blocked_today.add(key)
            super().rebalance_down(weights, prices, opens, trading_date)

        def mark(self, trading_date, prices):
            super().mark(trading_date, prices)
            if not proposal.stalled_days:
                return
            row = market.date_index[trading_date]
            for key, position in self.positions.items():
                if position.strategy not in proposal.targets or position.entry_date >= trading_date:
                    continue
                col = market.symbol_index[position.symbol]
                closes = np.asarray(market.close[max(0, row-9):row+1, col], dtype=float)
                if len(closes) != 10 or not np.all(np.isfinite(closes)) or closes[-1] <= 0:
                    continue
                self.best_close[key] = max(self.best_close.get(key, position.avg_cost), float(closes[-1]))
                held = row - market.date_index[position.entry_date]
                atr = self.entry_atr.get(key, 0.0)
                no_progress = self.best_close[key] < position.avg_cost + proposal.stalled_excursion_atr * atr
                if (held >= proposal.stalled_days and atr > 0 and no_progress
                        and closes[-1] < position.avg_cost and closes[-1] < float(np.mean(closes))):
                    self.pending.setdefault(key, trading_date)
    return RefinedPortfolio


def period(replay: dict[str, Any], start: str, end: str, initial: float) -> dict[str, Any]:
    curve = replay["equity_curve"]
    prior = [row for row in curve if row["date"] < start]
    rows = [row for row in curve if start <= row["date"] <= end]
    if not rows:
        return {}
    base = float(prior[-1]["equity"]) if prior else initial
    values = np.array([base] + [float(row["equity"]) for row in rows])
    pnl = [float(row["realized_pnl"]) for row in replay["transaction_details"]
           if row["side"] == "SELL" and start <= row["date"] <= end]
    gains, losses = sum(x for x in pnl if x > 0), -sum(x for x in pnl if x < 0)
    total = (values[-1] / base - 1) * 100
    return {"return_pct": round(total, 4),
            "annualized_pct": round(((values[-1] / base) ** (242 / len(rows)) - 1) * 100, 4),
            "max_drawdown_pct": round(float(np.max(1-values / np.maximum.accumulate(values))) * 100, 4),
            "win_rate_pct": round(sum(x > 0 for x in pnl) / len(pnl) * 100, 4) if pnl else 0,
            "profit_factor": round(gains / losses, 4) if losses else None,
            "sell_batches": len(pnl), "trading_days": len(rows)}


class Study:
    def __init__(self, context, *, lag_sizing_state=True):
        self.context = context
        self.lag_sizing_state = lag_sizing_state
        market, dates, sources, weights, state, features, activity, peers = context
        self.features = Features(market)
        self.original_rank = _priority(features, "default", CASE.priority_strategies)
        self.fraction = _current_fraction(sources=sources, market=market, dates=dates,
                                         state=state, features=features, activity=activity,
                                         peers=peers, case=CASE,
                                         sizing_state_lag_sessions=1 if lag_sizing_state else 0)

    def run(self, proposal: Proposal, capital=500_000.0, extra_slippage=0.0,
            train_only=False, drop=0.0, salt=0, live_volume=False, save=False):
        market, dates, sources, weights, *_ = self.context
        if train_only:
            dates = tuple(day for day in dates if day <= TRAIN_END)
            weights = weights[:len(dates)]

        def fraction(strategy, day, symbol, source_fraction):
            value = self.fraction(strategy, day, symbol, source_fraction)
            if proposal.volatility_target and strategy in proposal.targets:
                vol = self.features.at(day, symbol)["atr_pct"]
                if vol > 0:
                    value *= float(np.clip(proposal.volatility_target / vol,
                                           proposal.volatility_floor, proposal.volatility_ceiling))
            return min(1.0, max(0.0, value))

        def priority(strategy, day, symbol):
            value = self.original_rank(strategy, day, symbol)
            if strategy in proposal.targets and (proposal.efficiency_weight or proposal.downside_weight):
                f = self.features.at(day, symbol)
                value += proposal.efficiency_weight*f["efficiency"] - proposal.downside_weight*f["downside"]
            return value

        rule = replace(CURRENT_RULE, volume_stagnation_baseline_days=20,
                       volume_stagnation_max_return_pct=2.5) if live_volume else CURRENT_RULE
        portfolio_class = make_portfolio(market, self.features, proposal)
        with patch.object(engine, "ReplayPortfolio", portfolio_class):
            replay = engine.run_variant(
                rule, market=market, dates=dates, source_results=sources, weights=weights,
                initial_cash=capital, max_positions=18, switch_mode="strict",
                adverse_slippage_bps=extra_slippage, entry_gate=_drop_gate(drop, salt),
                entry_priority=priority, entry_fraction=fraction,
                max_position_fraction=proposal.single_position_cap,
                trend_profit_trail_activate_pct=25., trend_profit_trail_giveback_pct=15.)
        m = metrics(replay, dates)
        m["train_exact"] = period(replay, dates[0].isoformat(), TRAIN_END.isoformat(), capital)
        m["train_focus"] = period(replay, "2024-10-10", TRAIN_END.isoformat(), capital)
        m["year2026"] = period(replay, "2026-01-01", dates[-1].isoformat(), capital)
        m["annualized_pct"] = period(replay, dates[0].isoformat(), dates[-1].isoformat(), capital)["annualized_pct"]
        row = {"proposal": asdict(proposal), "capital": capital,
               "extra_slippage_bps": extra_slippage, "drop": drop, "salt": salt,
               "live_volume_parameters": live_volume, "train_only": train_only,
               "lag_sizing_state": self.lag_sizing_state,
               "first": dates[0].isoformat(), "last": dates[-1].isoformat(),
               "metrics": m,
               "stalled_exit_count": sum("研究：无进展" in t["reason"] for t in replay["transaction_details"]),
               "replay_sha256": hashlib.sha256(json.dumps(replay, sort_keys=True).encode()).hexdigest()}
        if save:
            DETAILS.mkdir(parents=True, exist_ok=True)
            tag = (f"{proposal.name}_{int(capital)}_{extra_slippage:g}bp_{drop:g}drop_live{int(live_volume)}"
                   f"_lag{int(self.lag_sizing_state)}")
            path = DETAILS / f"{tag}.json"
            path.write_text(json.dumps(replay, ensure_ascii=False, indent=2), encoding="utf-8")
            row["replay_path"] = str(path.relative_to(ROOT))
        print(json.dumps({"name": proposal.name, "capital": capital, "train": train_only,
                          "live_volume": live_volume, "extra_bp": extra_slippage,
                          "drop": drop, "return": m["total_return_pct"],
                          "win": m["win_rate_pct"], "dd": m["max_drawdown_pct"],
                          "pf": m["profit_factor"], "stalled_exits": row["stalled_exit_count"]}), flush=True)
        return row


def select(training: list[dict]) -> list[Proposal]:
    baseline = training[0]["metrics"]["train_exact"]
    # Priority remains return > win rate > drawdown > PF, after mandatory
    # drawdown and win-rate noninferiority screens. Holdout is NOT read here.
    valid = [r for r in training[1:] if r["metrics"]["train_exact"]["max_drawdown_pct"] < 12
             and r["metrics"]["train_exact"]["win_rate_pct"] >= baseline["win_rate_pct"] - .5
             and r["metrics"]["train_exact"]["return_pct"] >= baseline["return_pct"]*.97]
    valid.sort(key=lambda r: (r["metrics"]["train_exact"]["return_pct"],
                             r["metrics"]["train_exact"]["win_rate_pct"],
                             -r["metrics"]["train_exact"]["max_drawdown_pct"],
                             r["metrics"]["train_exact"]["profit_factor"] or 0), reverse=True)
    return [Proposal(**r["proposal"]) for r in valid[:3]]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--stage", choices=("main", "stress", "capital", "audit", "timing", "runtime"), default="main")
    parser.add_argument("--current-runtime", action="store_true")
    args = parser.parse_args()
    print("Loading archived 2018-2026 context", flush=True)
    # Main/stress/capital/audit reproduce the original comparative study.
    # Timing emits corrected comparisons. Normal shared research now defaults
    # to causal sizing; legacy access must be explicit.
    study = Study(_modern_context(), lag_sizing_state=False)
    if args.stage == "main":
        payload = {"started_at": datetime.now().isoformat(),
                   "research_only": True, "declared_candidates": [asdict(p) for p in proposals()],
                   "training": [], "validation": [], "data_cutoff": study.context[1][-1].isoformat()}
        OUTPUT.parent.mkdir(parents=True, exist_ok=True)
        # Persist the declaration before any result.
        def checkpoint():
            OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        checkpoint()
        for proposal in proposals():
            payload["training"].append(study.run(proposal, train_only=True))
            checkpoint()
        chosen = select(payload["training"])
        payload["selected_before_validation"] = [asdict(p) for p in chosen]
        checkpoint()
        for proposal in [BASELINE] + chosen:
            for capital in (500_000., 50_000.):
                payload["validation"].append(study.run(proposal, capital=capital, save=True))
                checkpoint()
        # Parameter mismatch is an AUDIT, not an additional optimized proposal.
        payload["volume_parameter_audit"] = [study.run(BASELINE, live_volume=True, save=True)]
        payload["completed_at"] = datetime.now().isoformat()
        checkpoint()
    elif args.stage == "stress":
        payload = json.loads(OUTPUT.read_text(encoding="utf-8"))
        chosen = [Proposal(**p) for p in payload["selected_before_validation"]]
        payload["stress"] = []
        for proposal in [BASELINE] + chosen:
            for capital, slip, drop, salt in ((500000., 10., 0., 0), (50000., 10., 0., 0),
                                            (500000., 20., 0., 0), (50000., 0., .05, 11),
                                            (50000., 0., .10, 29)):
                payload["stress"].append(study.run(proposal, capital=capital,
                                                   extra_slippage=slip, drop=drop, salt=salt))
                OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print("Loading 2013-2017 pressure context", flush=True)
        old = Study(_old_context(), lag_sizing_state=False)
        payload["old_market"] = [old.run(p) for p in [BASELINE] + chosen]
        OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    elif args.stage == "capital":
        payload = json.loads(OUTPUT.read_text(encoding="utf-8"))
        # A second, explicitly exploratory selection pass addresses small-account
        # lot constraints. Same declared proposals, no new fitted parameters.
        # Validation already observed in the first pass is NOT fresh holdout.
        payload["capital_selection_declaration"] = {
            "created_at": datetime.now().isoformat(), "exploratory": True,
            "rule": "Same proposals; both training DD<12, win loss<=0.5pp; "
                    "500k training return >=97% baseline; rank by 50k training return; "
                    "validate top two distinct behaviours not previously validated."}
        payload["capital_training"] = []
        def checkpoint():
            OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        checkpoint()
        for p in proposals():
            payload["capital_training"].append(study.run(p, capital=50000, train_only=True))
            checkpoint()
        large = {r["proposal"]["name"]: r for r in payload["training"]}
        base_large = large["baseline"]["metrics"]["train_exact"]
        base_small = payload["capital_training"][0]["metrics"]["train_exact"]
        prior = {r["proposal"]["name"] for r in payload["validation"]}
        valid = []
        for r in payload["capital_training"]:
            m = r["metrics"]["train_exact"]
            lm = large[r["proposal"]["name"]]["metrics"]["train_exact"]
            if (r["proposal"]["name"] not in prior and m["max_drawdown_pct"] < 12
                    and lm["max_drawdown_pct"] < 12
                    and m["win_rate_pct"] >= base_small["win_rate_pct"] - .5
                    and lm["win_rate_pct"] >= base_large["win_rate_pct"] - .5
                    and lm["return_pct"] >= .97 * base_large["return_pct"]):
                valid.append(r)
        valid.sort(key=lambda r: (r["metrics"]["train_exact"]["return_pct"],
                                 r["metrics"]["train_exact"]["win_rate_pct"]), reverse=True)
        chosen, behaviours = [], set()
        for r in valid:
            behaviour = tuple(r["metrics"]["train_exact"].values())
            if behaviour not in behaviours:
                chosen.append(Proposal(**r["proposal"]))
                behaviours.add(behaviour)
            if len(chosen) == 2:
                break
        payload["capital_selected_before_validation"] = [asdict(p) for p in chosen]
        payload["capital_validation"], payload["capital_stress"] = [], []
        checkpoint()
        for p in chosen:
            for capital in (500000., 50000.):
                payload["capital_validation"].append(study.run(p, capital=capital, save=True))
                checkpoint()
            for capital, slip, drop, salt in ((500000., 10., 0., 0), (50000., 10., 0., 0),
                                            (500000., 20., 0., 0), (50000., 0., .05, 11),
                                            (50000., 0., .10, 29)):
                payload["capital_stress"].append(study.run(p, capital=capital,
                                                           extra_slippage=slip, drop=drop, salt=salt))
                checkpoint()
        if chosen:
            old = Study(_old_context(), lag_sizing_state=False)
            payload["capital_old_market"] = [old.run(p) for p in chosen]
        checkpoint()
    elif args.stage == "runtime":
        if not args.current_runtime:
            raise RuntimeError("Runtime audit requires --current-runtime before imports")
        from research_market_proxy_substitution import _context_for_proxy, _bars_from_payload, EXPERIMENT
        import pa_rule_engine.market_regime as regime_module
        import pa_rule_engine.config as config_module
        payload = json.loads(OUTPUT.read_text(encoding="utf-8"))
        source = json.loads((EXPERIMENT / "trend_sources" / "a500" / "result.json").read_text(encoding="utf-8"))
        bars = _bars_from_payload(json.loads((EXPERIMENT / "index_bars" / "a500.json").read_text(encoding="utf-8")))
        context, _ = _context_for_proxy(study.context, source, bars)
        current = Study(context, lag_sizing_state=True)
        payload["runtime_audit"] = {"market_regime_module": regime_module.__file__,
                                    "config_module": config_module.__file__,
                                    "note": "Current package preferred, restored helpers as fallback; "
                                            "cached rebuilt trend trades, not new universe discovery.", "results": []}
        chosen = [BASELINE, next(p for p in proposals() if p.name == "vol_tf_0.045")]
        for p in chosen:
            for capital, slip in ((500000., 0.), (50000., 0.), (500000., 10.), (50000., 10.)):
                payload["runtime_audit"]["results"].append(current.run(p, capital=capital,
                                                                         extra_slippage=slip, live_volume=True))
        payload["audit_completed_at"] = datetime.now().isoformat()
        OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    elif args.stage == "timing":
        from audit_dynamic_router_transaction_replay import _prepared_events, KEYS
        from research_market_proxy_substitution import _context_for_proxy, _bars_from_payload, EXPERIMENT
        payload = json.loads(OUTPUT.read_text(encoding="utf-8"))
        causal = Study(study.context, lag_sizing_state=True)
        differences = []
        for day, events in _prepared_events(study.context[2], study.context[1]).items():
            for event in events:
                if event["side"] != "BUY":
                    continue
                strategy, symbol = str(event["strategy"]), str(event["symbol"])
                base = float(event["buy_fraction"])
                original = study.fraction(strategy, day, symbol, base)
                corrected = causal.fraction(strategy, day, symbol, base)
                if abs(original-corrected) > 1e-12:
                    i = study.context[1].index(day)
                    differences.append({"date": day.isoformat(), "strategy": strategy,
                                        "symbol": symbol, "old_fraction": original,
                                        "prior_day_fraction": corrected,
                                        "active_route": bool(study.context[3][i, KEYS.index(strategy)] > 1e-9)})
        payload["timing_audit"] = {"issue": "Strong-bull 1.10 sizing boost used T close state, "
                                            "not T-1. Routing is already lagged and unchanged.",
                                   "fraction_differences": differences, "frozen": [], "rebuilt": []}
        selected = [BASELINE] + [p for p in proposals() if p.name in ("vol_tf_0.035", "vol_tf_0.045")]
        for p in selected:
            for capital in (500000., 50000.):
                payload["timing_audit"]["frozen"].append(causal.run(p, capital=capital, save=True))
        source = json.loads((EXPERIMENT / "trend_sources" / "a500" / "result.json").read_text(encoding="utf-8"))
        bars = _bars_from_payload(json.loads((EXPERIMENT / "index_bars" / "a500.json").read_text(encoding="utf-8")))
        context, _ = _context_for_proxy(study.context, source, bars)
        rebuilt = Study(context, lag_sizing_state=True)
        for p in selected:
            for capital in (500000., 50000.):
                payload["timing_audit"]["rebuilt"].append(rebuilt.run(p, capital=capital, live_volume=True))
        OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    else:
        from research_market_proxy_substitution import _context_for_proxy, _bars_from_payload, EXPERIMENT
        payload = json.loads(OUTPUT.read_text(encoding="utf-8"))
        source = json.loads((EXPERIMENT / "trend_sources" / "a500" / "result.json").read_text(encoding="utf-8"))
        bars = _bars_from_payload(json.loads((EXPERIMENT / "index_bars" / "a500.json").read_text(encoding="utf-8")))
        context, audit = _context_for_proxy(study.context, source, bars)
        rebuilt = Study(context, lag_sizing_state=False)
        payload["current_route_audit"] = audit
        chosen = [Proposal(**p) for p in payload["selected_before_validation"]
                  + payload.get("capital_selected_before_validation", [])]
        payload["rebuilt_validation"] = []
        for p in [BASELINE] + chosen:
            for capital in (500000., 50000.):
                payload["rebuilt_validation"].append(rebuilt.run(p, capital=capital, live_volume=True))
                OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
