"""Two-stage, training-only comparison in the archived strict main-board replay."""
import argparse
import json
from datetime import date
from functools import lru_cache
from pathlib import Path
from unittest.mock import patch

import numpy as np
from research_strategy_refinement_20260905 import (
    BASELINE, CURRENT_RULE, Study, TRAIN_END, _modern_context, _old_context,
    engine, make_portfolio, period,
)
from stress_price_action_priority_candidate import _drop_gate


OUT = Path(__file__).resolve().parents[1] / "reports/robustness_20261118"
CAPITALS = (50_000, 500_000)
SPECS = {"base": {}, "min2500": {"minimum": 2500}, "min5000": {"minimum": 5000},
         "gap10": {"alpha": .10}, "gap20": {"alpha": .20},
         "brake6": {"brake": 6}, "brake8": {"brake": 8}}
PROTOCOL = {
    "training_end": TRAIN_END.isoformat(), "funds": CAPITALS,
    "round1": ["min2500", "min5000", "gap10", "gap20"],
    "rules": "整手后成交额不足2500/5000元跳过；或按个股过去20个开盘跳空绝对值均值，"
             "超过1.5%时将新仓降至90%/80%，仅缩不加。现有退出与路由不动。",
    "round2_trigger": "若训练的5万或50万基线在额外单边10bp或不可复用当日卖款时回撤达到12%，"
                      "另试前日组合回撤达到6%/8%时仅新增买入额乘0.75；不调止损、不清旧仓。",
    "selection": "只用截至2025-09-30的截断重放；两资金正常及10bp训练回撤均<12%，"
                 "正常收益均>=原收益95%、胜率不降超0.5百分点；按5万10bp收益选一。"
                 "无合格者仅展示10bp训练回撤最小的候选作为失败诊断。",
    "validation": "两资金全段和已反复使用的后段、重点段、旧段；阻止同日卖款、"
                  "额外10bp+10%漏买、实际面板参数+重建趋势源交叉核对；不自动上线。",
}


def write(name, obj):
    (OUT / name).write_text(json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")


def gap_size_factor(opens, closes, row, column, alpha):
    if not alpha or row < 21:
        return 1.
    previous = closes[row-21:row-1, column]
    opening = opens[row-20:row, column]
    if not np.all(np.isfinite(previous) & np.isfinite(opening) & (previous > 0) & (opening > 0)):
        return 1.
    return 1.-alpha if np.mean(np.abs(opening / previous - 1.)) > .015 else 1.


def run(study, name, capital, *, training=False, bp=0, miss=0, seed=0, lock=False, rule=CURRENT_RULE):
    market, dates, sources, weights, *_ = study.context
    if training:
        dates = tuple(day for day in dates if day <= TRAIN_END)
    config = SPECS[name]
    counters = {"min_skips":0, "gap_scaled":0, "cash_limited":0, "dd_scaled":0}

    @lru_cache(None)
    def gap(day, symbol):
        return gap_size_factor(market.open, market.close, market.date_index[day],
                               market.symbol_index[symbol], config.get("alpha", 0))

    class ResearchPortfolio(make_portfolio(market, study.features, BASELINE)):
        def rebalance_down(self, weights, prices, opens, trading_date):
            reserve_weight = config.get("reserve", 0)
            quarter = (trading_date.year, (trading_date.month-1)//3)
            if reserve_weight and not self.positions and getattr(self, "reserve_quarter", None)!=quarter:
                combined = self.cash + getattr(self, "reserve_cash", 0.)
                self.reserve_cash = reserve_weight * combined
                self.cash = combined-self.reserve_cash
                self.reserve_quarter = quarter
            self.available_at_open = self.cash
            self.peak = max(getattr(self, "peak", capital),
                            self.equity_curve[-1]["equity"] if self.equity_curve else capital)
            self.dd = 100*(1-(self.equity_curve[-1]["equity"] if self.equity_curve else capital)/self.peak)
            super().rebalance_down(weights, prices, opens, trading_date)

        def buy(self, strategy, symbol, name, price, target_value, trading_date, reason):
            before = self.cash
            if self.dd >= config.get("brake", 101):
                target_value *= .75
                counters["dd_scaled"] += 1
            factor = gap(trading_date, symbol)
            counters["gap_scaled"] += int(factor < 1.)
            target_value *= factor
            if lock:
                allowance = max(0., min(self.available_at_open - 5., self.available_at_open / 1.00025))
                counters["cash_limited"] += int(allowance < target_value)
                target_value = min(target_value, allowance)
            cash_gross = max(0., min(self.cash - 5., self.cash / 1.00025))
            whole_lots = int(min(target_value, cash_gross) / price / 100)
            if 0 < whole_lots * price * 100 < config.get("minimum", 0):
                counters["min_skips"] += 1
                self.skipped_buys += 1
                return
            super().buy(strategy, symbol, name, price, target_value, trading_date, reason)
            self.available_at_open = max(0., self.available_at_open - (before-self.cash))

        def mark(self, trading_date, prices):
            super().mark(trading_date, prices)
            if config.get("reserve"):
                mark = self.equity_curve[-1]
                mark["equity"] += self.reserve_cash
                mark["cash"] += self.reserve_cash
                mark["exposure_pct"] = 100 * mark["market_value"] / mark["equity"]

    with patch.object(engine, "ReplayPortfolio", ResearchPortfolio):
        replay = engine.run_variant(
            rule, market=market, dates=dates, source_results=sources, weights=weights[:len(dates)],
            initial_cash=capital, max_positions=18, switch_mode="strict",
            adverse_slippage_bps=bp, entry_gate=_drop_gate(miss, seed), entry_priority=study.original_rank,
            entry_fraction=study.fraction, max_position_fraction=.20,
            trend_profit_trail_activate_pct=25., trend_profit_trail_giveback_pct=15.)
    spans = {"all":(str(dates[0]), str(dates[-1])), "focus":("2024-10-10", str(dates[-1])),
             "hold":("2025-10-01",str(dates[-1])), "2026":("2026-01-01",str(dates[-1]))}
    return dict(name=name, capital=capital, bp=bp, miss=miss, seed=seed, lock=lock,
                first=str(dates[0]), last=str(dates[-1]), counters=counters,
                **{key:period(replay, start, end, capital) for key,(start,end) in spans.items() if start<=end})


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--cross",action="store_true")
    parser.add_argument("--current-runtime",action="store_true")
    args=parser.parse_args()
    OUT.mkdir(exist_ok=True,parents=True)
    if args.cross:
        from dataclasses import replace
        from research_market_proxy_substitution import _context_for_proxy, _bars_from_payload, EXPERIMENT
        payload=json.loads((OUT/"candidates.json").read_text(encoding="utf-8"))
        source=json.loads((EXPERIMENT/"trend_sources/a500/result.json").read_text(encoding="utf-8"))
        bars=_bars_from_payload(json.loads((EXPERIMENT/"index_bars/a500.json").read_text(encoding="utf-8")))
        ctx,audit=_context_for_proxy(_modern_context(),source,bars)
        study=Study(ctx)
        live=replace(CURRENT_RULE,volume_stagnation_baseline_days=20,volume_stagnation_max_return_pct=2.5)
        rows=[run(study,name,capital,bp=bp,rule=live) for name in ("base",payload["review"])
              for capital in CAPITALS for bp in (0,10)]
        write("cross.json",rows)
        return
    write("candidate_protocol.json",PROTOCOL)
    study=Study(_modern_context())
    rows=[]
    def train(names):
        for name in names:
            for capital in CAPITALS:
                for bp in (0,10):
                    rows.append(run(study,name,capital,training=True,bp=bp))
    train(["base"]+PROTOCOL["round1"])
    locked=[run(study,"base",capital,training=True,lock=True) for capital in CAPITALS]
    trigger=any(row["all"]["max_drawdown_pct"]>=12 for row in rows+locked if row["name"]=="base")
    write("round1_before_followup.json",dict(training=rows,locked=locked,trigger=trigger))
    if trigger:
        train(["brake6","brake8"])
    grid={(row["name"],row["capital"],row["bp"]):row["all"] for row in rows}
    names=sorted({row["name"] for row in rows}-{"base"})
    def passes(name):
        return all(grid[name,cap,bp]["max_drawdown_pct"]<12 for cap in CAPITALS for bp in (0,10)) and all(
            grid[name,cap,0]["return_pct"] >= .95*grid["base",cap,0]["return_pct"] and
            grid[name,cap,0]["win_rate_pct"] >= grid["base",cap,0]["win_rate_pct"]-.5 for cap in CAPITALS)
    eligible=[name for name in names if passes(name)]
    review=(max(eligible,key=lambda key:(grid[key,50000,10]["return_pct"],grid[key,50000,0]["win_rate_pct"])) if eligible
            else min(names,key=lambda key:max(grid[key,cap,10]["max_drawdown_pct"] for cap in CAPITALS)))
    result=dict(training=rows,trigger=trigger,eligible=eligible,review=review,robust=[])
    write("candidates.json",result)
    for name in ("base",review):
        for cap in CAPITALS:
            for bp,miss,seed,lock in [(0,0,0,False),(10,0,0,False),(0,0,0,True),(10,.1,17,True),(10,.1,47,True),(10,.1,83,True)]:
                result["robust"].append(run(study,name,cap,bp=bp,miss=miss,seed=seed,lock=lock))
    write("candidates.json",result)
    del study
    study=Study(_old_context())
    result["old"]=[run(study,name,cap) for name in ("base",review) for cap in CAPITALS]
    write("candidates.json",result)
    print("Eligible:",eligible,"Review:", review,"Round 2:",trigger,flush=True)


if __name__ == "__main__":
    main()
