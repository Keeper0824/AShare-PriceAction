from __future__ import annotations

import json
import sys
from dataclasses import asdict, dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

import numpy as np


ROOT = Path(__file__).resolve().parents[1]
RESTORE = ROOT / "cache" / "backtest_restore_tmp"
for item in (ROOT, ROOT / "tools", RESTORE):
    if str(item) not in sys.path:
        sys.path.insert(0, str(item))

from audit_dynamic_router_transaction_replay import _prepared_events  # noqa: E402
from backtest_dynamic_strategy_router_2018_2026 import _build_state_timeline  # noqa: E402
from backtest_total_trend_exit_2018_2026 import load_inputs, run_variant  # noqa: E402
from optimize_recent_full_board_overlay import FINAL_RULE, INITIAL_CASH  # noqa: E402
from optimize_recent_priority_route_overlays import Candidate, apply as apply_fade  # noqa: E402
from research_stock_activity_overlays_2018_2026 import ActivityFeatures, _period  # noqa: E402
from validate_dual_confirmation_general_repair import apply as apply_general_guards  # noqa: E402


OUTPUT = ROOT / "reports" / "activity_scoring_concentration_search.json"
REPORT = ROOT / "docs" / "热门活跃选股仓位与打分联合优化_2026-08-20.md"
TARGETS = ("trend", "range", "fast", "crowd")
TRAIN_END = date(2025, 9, 30)
HOLDOUT_START = date(2025, 10, 1)
FOCUS_START = date(2024, 10, 10)


@dataclass(frozen=True)
class Variant:
    name: str
    eligibility: str
    annual_limit_count: int
    heat_top_n: int
    activity_weight: float
    daily_top_k: int
    sleeve_exposure: float
    strategy_slots: int

    @property
    def per_position_fraction(self) -> float:
        return min(0.15, self.sleeve_exposure / max(1, self.strategy_slots))


def finalized_weights(market: Any, dates: tuple[date, ...], sources: dict[str, Any], weights: np.ndarray) -> np.ndarray:
    state = _build_state_timeline(dates, sources, market=market)
    output, _ = apply_general_guards(weights, state, 2, 1)
    fade = Candidate("fast_fade", "fast_fade", 4.0, 0.50, -4.0, 1, "cash")
    output, _ = apply_fade(fade, output, state)
    return output


def signal_scores(sources: dict[str, dict[str, Any]]) -> dict[tuple[str, date, str], float]:
    output: dict[tuple[str, date, str], float] = {}
    for strategy, source in sources.items():
        if strategy not in (*TARGETS, "small"):
            continue
        for row in source.get("daily_predictions") or ():
            trading_date = date.fromisoformat(str(row["trade_date"])[:10])
            for signal in row.get("signals") or ():
                score = signal.get("raw_trade_score")
                if score is None:
                    score = signal.get("score")
                output[(strategy, trading_date, str(signal["symbol"]))] = float(score or 0.0)
    return output


def eligible(features: ActivityFeatures, variant: Variant, trading_date: date, symbol: str) -> bool:
    annual, recent, heat_rank = features.values(trading_date, symbol, 252)
    annual_ok = annual >= variant.annual_limit_count
    recent_ok = recent >= 1
    heat_ok = heat_rank <= variant.heat_top_n
    if variant.eligibility == "none":
        return True
    if variant.eligibility == "limit":
        return annual_ok and recent_ok
    if variant.eligibility == "heat":
        return heat_ok
    if variant.eligibility == "vote2":
        return int(annual_ok) + int(recent_ok) + int(heat_ok) >= 2
    raise ValueError(variant.eligibility)


def activity_score(features: ActivityFeatures, variant: Variant, trading_date: date, symbol: str) -> float:
    annual, recent, heat_rank = features.values(trading_date, symbol, 252)
    annual_score = min(1.0, annual / max(1.0, float(variant.annual_limit_count)))
    recent_score = min(1.0, recent / 2.0)
    heat_score = max(0.0, 1.0 - (heat_rank - 1) / 500.0)
    return (annual_score + recent_score + heat_score) / 3.0


def selection_gate(
    variant: Variant,
    *,
    dates: tuple[date, ...],
    sources: dict[str, dict[str, Any]],
    features: ActivityFeatures,
) -> tuple[Any, dict[str, Any]]:
    events = _prepared_events(sources, dates)
    scores = signal_scores(sources)
    selected: set[tuple[str, date, str]] = set()
    available = 0
    eligible_count = 0
    selected_count = 0
    for trading_date in dates:
        by_strategy: dict[str, list[dict[str, Any]]] = {key: [] for key in TARGETS}
        for event in events.get(trading_date, ()):
            strategy = str(event["strategy"])
            if event["side"] == "BUY" and strategy in by_strategy:
                by_strategy[strategy].append(event)
        for strategy, rows in by_strategy.items():
            if not rows:
                continue
            available += len(rows)
            candidates = [
                event
                for event in rows
                if eligible(features, variant, trading_date, str(event["symbol"]))
            ]
            eligible_count += len(candidates)
            ranked = []
            for source_order, event in enumerate(candidates):
                symbol = str(event["symbol"])
                technical = min(1.0, scores.get((strategy, trading_date, symbol), 0.0) / 120.0)
                active = activity_score(features, variant, trading_date, symbol)
                combined = (1.0 - variant.activity_weight) * technical + variant.activity_weight * active
                ranked.append((combined, -source_order, symbol))
            ranked.sort(reverse=True)
            for _score, _order, symbol in ranked[: variant.daily_top_k]:
                selected.add((strategy, trading_date, symbol))
                selected_count += 1

    def gate(strategy: str, trading_date: date, symbol: str) -> bool:
        if strategy not in TARGETS:
            return True
        return (strategy, trading_date, symbol) in selected

    return gate, {
        "available_signals": available,
        "eligible_signals": eligible_count,
        "selected_signals": selected_count,
    }


def fraction_callback(variant: Variant):
    def fraction(strategy: str, _date: date, _symbol: str, source_fraction: float) -> float:
        if strategy not in TARGETS:
            return source_fraction
        return variant.per_position_fraction

    return fraction


def metrics(result: dict[str, Any], dates: tuple[date, ...]) -> dict[str, Any]:
    return {
        "total_return_pct": result["total_return_pct"],
        "win_rate_pct": result["realized_exit_win_rate_pct"],
        "max_drawdown_pct": result["max_drawdown_pct"],
        "profit_factor": result["realized_profit_factor"],
        "average_exposure_pct": result["average_exposure_pct"],
        "transactions": result["transactions"],
        "skipped_buys": result["skipped_buys"],
        "train": _period(result, dates[0], TRAIN_END),
        "holdout": _period(result, HOLDOUT_START, dates[-1]),
        "focus": _period(result, FOCUS_START, dates[-1]),
        "year_breakdown": result["year_breakdown"],
    }


def variants() -> list[Variant]:
    output = [Variant("baseline", "none", 8, 500, 0.0, 99, 0.0, 18)]
    allocation_grid = []
    for slots in (3, 5, 8, 12):
        for exposure in (0.30, 0.50, 0.70, 0.90):
            if exposure / slots <= 0.15 + 1e-9:
                allocation_grid.append((slots, exposure))

    hard_rules = (
        ("limit8_recent", "limit", 8, 500),
        ("heat100", "heat", 8, 100),
        ("vote_y8_h200", "vote2", 8, 200),
        ("vote_y6_h300", "vote2", 6, 300),
    )
    for label, mode, annual, heat in hard_rules:
        for slots, exposure in allocation_grid:
            output.append(
                Variant(
                    f"{label}__slots{slots}_exp{int(exposure*100)}",
                    mode,
                    annual,
                    heat,
                    0.50,
                    max(3, slots),
                    exposure,
                    slots,
                )
            )

    # No hard exclusion: combine frozen technical score with activity, then
    # admit only the top K new signals of that strategy/day.
    for weight in (0.25, 0.50, 0.75):
        for slots, exposure in allocation_grid:
            output.append(
                Variant(
                    f"hybrid_w{int(weight*100)}__slots{slots}_exp{int(exposure*100)}",
                    "none",
                    8,
                    500,
                    weight,
                    min(5, slots),
                    exposure,
                    slots,
                )
            )

    # A looser active-stock gate plus ranking: at least two of annual activity,
    # recent limit-up and top-300 proxy attention, rather than requiring all.
    for weight in (0.50, 0.75):
        for slots, exposure in allocation_grid:
            output.append(
                Variant(
                    f"vote_rank_w{int(weight*100)}__slots{slots}_exp{int(exposure*100)}",
                    "vote2",
                    6,
                    300,
                    weight,
                    min(5, slots),
                    exposure,
                    slots,
                )
            )
    return output


def write_report(payload: dict[str, Any]) -> None:
    baseline = payload["baseline"]["metrics"]
    train_ranked = sorted(payload["results"], key=lambda item: item["metrics"]["train"]["return_pct"], reverse=True)
    full_ranked = sorted(payload["results"], key=lambda item: item["metrics"]["total_return_pct"], reverse=True)
    lines = [
        "# 热门活跃选股：仓位与打分联合优化",
        "",
        f"生成时间：{payload['generated_at']}",
        "",
        "## 这次和上一轮的区别",
        "",
        "上一轮过滤后仍沿用源策略的分散买入比例，合格股票减少后资金自然闲置。本轮把目标持仓数、热门策略总投入比例、单票上限和技术分/活跃分权重一起回放；单票始终不超过账户15%，不加杠杆，小市值反转保持原样。",
        "",
        f"基线：累计收益{baseline['total_return_pct']:+.2f}%，胜率{baseline['win_rate_pct']:.2f}%，回撤{baseline['max_drawdown_pct']:.2f}%，PF {baseline['profit_factor']:.3f}，平均仓位{baseline['average_exposure_pct']:.2f}%。",
        "",
        "## 训练期排名前十及其真正留出表现",
        "",
        "参数只按2018至2025-09-30训练期排序；2025-10-01之后只用于验收。",
        "",
        "|方案|槽位/投入|训练收益|留出收益|完整收益|胜率|回撤|PF|平均仓位|",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for item in train_ranked[:10]:
        v, m = item["variant"], item["metrics"]
        lines.append(
            f"|{v['name']}|{v['strategy_slots']} / {v['sleeve_exposure']*100:.0f}%|{m['train']['return_pct']:+.2f}%|{m['holdout']['return_pct']:+.2f}%|{m['total_return_pct']:+.2f}%|{m['win_rate_pct']:.2f}%|{m['max_drawdown_pct']:.2f}%|{m['profit_factor']:.3f}|{m['average_exposure_pct']:.2f}%|"
        )
    lines.extend(("", "## 完整期收益最高的十个方案（仅辅助查看）", "", "|方案|完整收益|重点期|留出期|胜率|回撤|PF|", "|---|---:|---:|---:|---:|---:|---:|"))
    for item in full_ranked[:10]:
        v, m = item["variant"], item["metrics"]
        lines.append(
            f"|{v['name']}|{m['total_return_pct']:+.2f}%|{m['focus']['return_pct']:+.2f}%|{m['holdout']['return_pct']:+.2f}%|{m['win_rate_pct']:.2f}%|{m['max_drawdown_pct']:.2f}%|{m['profit_factor']:.3f}|"
        )
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    market, dates, sources, weights = load_inputs()
    weights = finalized_weights(market, dates, sources, weights)
    features = ActivityFeatures(market, dates)
    all_variants = variants()

    baseline_replay = run_variant(
        FINAL_RULE,
        market=market,
        dates=dates,
        source_results=sources,
        weights=weights,
        max_positions=18,
        switch_mode="strict",
        initial_cash=INITIAL_CASH,
    )
    baseline = {"variant": asdict(all_variants[0]), "metrics": metrics(baseline_replay, dates)}
    results = []
    for index, variant in enumerate(all_variants[1:], 1):
        print(f"[{index:03d}/{len(all_variants)-1:03d}] {variant.name}", flush=True)
        gate, selection = selection_gate(variant, dates=dates, sources=sources, features=features)
        replay = run_variant(
            FINAL_RULE,
            market=market,
            dates=dates,
            source_results=sources,
            weights=weights,
            max_positions=18,
            switch_mode="strict",
            initial_cash=INITIAL_CASH,
            entry_gate=gate,
            entry_fraction=fraction_callback(variant),
            strategy_max_positions={key: variant.strategy_slots for key in TARGETS},
            max_position_fraction=0.15,
        )
        results.append({"variant": asdict(variant), "selection": selection, "metrics": metrics(replay, dates)})

    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "period": {"start": dates[0].isoformat(), "end": dates[-1].isoformat()},
        "training_end": TRAIN_END.isoformat(),
        "holdout_start": HOLDOUT_START.isoformat(),
        "rules": {
            "point_in_time": "T日买入只用T-1及更早数据",
            "single_stock_cap_pct": 15,
            "leverage": False,
            "small_cap_strategy_unchanged": True,
            "exact_ths_history_available": False,
        },
        "baseline": baseline,
        "results": results,
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    write_report(payload)
    best_train = max(results, key=lambda item: item["metrics"]["train"]["return_pct"])
    best_full = max(results, key=lambda item: item["metrics"]["total_return_pct"])
    print(json.dumps({"output": str(OUTPUT), "report": str(REPORT), "best_train": best_train, "best_full": best_full}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
