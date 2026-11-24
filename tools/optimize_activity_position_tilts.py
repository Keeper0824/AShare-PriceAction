from __future__ import annotations

import json
import sys
from dataclasses import asdict, dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable

import numpy as np


ROOT = Path(__file__).resolve().parents[1]
RESTORE = ROOT / "cache" / "backtest_restore_tmp"
for item in (ROOT, ROOT / "tools", RESTORE):
    if str(item) not in sys.path:
        sys.path.insert(0, str(item))

from backtest_total_trend_exit_2018_2026 import load_inputs, run_variant  # noqa: E402
from optimize_activity_scoring_and_concentration import (  # noqa: E402
    ActivityFeatures,
    finalized_weights,
    metrics,
    signal_scores,
)
from optimize_recent_full_board_overlay import FINAL_RULE, INITIAL_CASH  # noqa: E402


OUTPUT = ROOT / "reports" / "activity_position_tilt_search.json"
REPORT = ROOT / "docs" / "热门活跃选股柔性加分与仓位倾斜_2026-08-20.md"
TARGETS = ("trend", "range", "fast", "crowd")
LABELS = {
    "trend": "趋势回调",
    "range": "横盘轮动",
    "fast": "快速突破",
    "crowd": "抱团龙头动量",
    "small": "小市值反转",
}


@dataclass(frozen=True)
class Variant:
    name: str
    mode: str
    annual_limit_count: int
    heat_top_n: int
    hot_multiplier: float
    cold_multiplier: float
    priority_weight: float
    targets: tuple[str, ...]


def _activity_parts(
    features: ActivityFeatures,
    variant: Variant,
    trading_date: date,
    symbol: str,
) -> tuple[float, bool]:
    annual, recent, heat_rank = features.values(trading_date, symbol, 252)
    annual_ok = annual >= variant.annual_limit_count
    recent_ok = recent >= 1
    heat_ok = heat_rank <= variant.heat_top_n
    annual_score = min(1.0, annual / max(1.0, float(variant.annual_limit_count)))
    recent_score = min(1.0, recent / 2.0)
    heat_score = max(0.0, 1.0 - (heat_rank - 1) / 500.0)
    score = (annual_score + recent_score + heat_score) / 3.0
    if variant.mode == "limit":
        hot = annual_ok and recent_ok
    elif variant.mode == "heat":
        hot = heat_ok
    elif variant.mode == "vote2":
        hot = int(annual_ok) + int(recent_ok) + int(heat_ok) >= 2
    elif variant.mode == "continuous":
        hot = score >= 0.50
    else:
        hot = False
    return score, hot


def callbacks(
    features: ActivityFeatures,
    variant: Variant,
    technical_scores: dict[tuple[str, date, str], float],
) -> tuple[
    Callable[[str, date, str, float], float],
    Callable[[str, date, str], float] | None,
]:
    targets = set(variant.targets)

    def fraction(strategy: str, trading_date: date, symbol: str, source_fraction: float) -> float:
        if strategy not in targets:
            return source_fraction
        active_score, hot = _activity_parts(features, variant, trading_date, symbol)
        if variant.mode == "continuous":
            # Preserve the source strategy's sizing and make only a bounded tilt.
            # hot_multiplier acts as tilt strength here, not an absolute target.
            multiplier = 1.0 + variant.hot_multiplier * (active_score - 0.50)
            multiplier = min(1.50, max(0.75, multiplier))
        else:
            multiplier = variant.hot_multiplier if hot else variant.cold_multiplier
        return min(1.0, max(0.0, source_fraction * multiplier))

    if variant.priority_weight <= 0:
        return fraction, None

    def priority(strategy: str, trading_date: date, symbol: str) -> float:
        # Inactive strategies are skipped by the router later; a high constant
        # keeps their frozen relative order from being accidentally inverted.
        if strategy not in targets:
            return 10.0
        active_score, _hot = _activity_parts(features, variant, trading_date, symbol)
        technical = min(
            1.0,
            max(0.0, technical_scores.get((strategy, trading_date, symbol), 0.0) / 120.0),
        )
        weight = variant.priority_weight
        return (1.0 - weight) * technical + weight * active_score

    return fraction, priority


def variants() -> list[Variant]:
    output: list[Variant] = []
    definitions = (
        ("limit8_recent", "limit", 8, 500),
        ("heat100", "heat", 8, 100),
        ("vote_y8_h200", "vote2", 8, 200),
        ("vote_y6_h300", "vote2", 6, 300),
    )
    for label, mode, annual, heat in definitions:
        for hot in (1.10, 1.25, 1.40, 1.60):
            for cold in (1.00, 0.90):
                for priority in (0.00, 0.35):
                    output.append(
                        Variant(
                            f"all__{label}__hot{hot:.2f}_cold{cold:.2f}_rank{priority:.2f}",
                            mode,
                            annual,
                            heat,
                            hot,
                            cold,
                            priority,
                            TARGETS,
                        )
                    )

    # A continuous score avoids the cliff at rank 100 or at the eighth limit-up.
    for strength in (0.25, 0.50, 0.75, 1.00):
        for priority in (0.00, 0.35):
            output.append(
                Variant(
                    f"all__continuous__tilt{strength:.2f}_rank{priority:.2f}",
                    "continuous",
                    8,
                    200,
                    strength,
                    1.0,
                    priority,
                    TARGETS,
                )
            )

    # The practical effect may be strategy-specific.  Test one strategy at a
    # time so a useful signal is not hidden by damage to another strategy.
    for target in TARGETS:
        for hot in (1.25, 1.50):
            for cold in (1.00, 0.90):
                for priority in (0.00, 0.35):
                    output.append(
                        Variant(
                            f"{target}__vote_y6_h300__hot{hot:.2f}_cold{cold:.2f}_rank{priority:.2f}",
                            "vote2",
                            6,
                            300,
                            hot,
                            cold,
                            priority,
                            (target,),
                        )
                    )
    return output


def _row(item: dict[str, Any]) -> str:
    variant, m = item["variant"], item["metrics"]
    targets = "、".join(LABELS[key] for key in variant["targets"])
    return (
        f"|{variant['name']}|{targets}|{m['train']['return_pct']:+.2f}%|"
        f"{m['holdout']['return_pct']:+.2f}%|{m['focus']['return_pct']:+.2f}%|"
        f"{m['total_return_pct']:+.2f}%|{m['win_rate_pct']:.2f}%|"
        f"{m['max_drawdown_pct']:.2f}%|{m['profit_factor']:.3f}|"
        f"{m['average_exposure_pct']:.2f}%|"
    )


def write_report(payload: dict[str, Any]) -> None:
    original = payload["baseline_original"]["metrics"]
    capped = payload["baseline_cap15"]["metrics"]
    ranked = sorted(
        payload["results"],
        key=lambda item: (
            item["metrics"]["train"]["return_pct"],
            item["metrics"]["train"]["win_rate_pct"],
            -item["metrics"]["train"]["max_drawdown_pct"],
            item["metrics"]["train"]["profit_factor"],
        ),
        reverse=True,
    )
    full_ranked = sorted(payload["results"], key=lambda item: item["metrics"]["total_return_pct"], reverse=True)
    lines = [
        "# 热门活跃选股：柔性加分与仓位倾斜",
        "",
        f"生成时间：{payload['generated_at']}",
        "",
        "## 测试目的",
        "",
        "不再把热门条件当统一准入门，也不把原策略改造成低仓位版本。保留严格单策略路由、五个子策略的原始信号、原打分和原买入比例，仅对趋势回调、横盘轮动、快速突破、抱团龙头动量中的活跃股票做有限加分/加仓；小市值反转完全不动。所有活跃特征在T日下单时只读取T-1及更早数据。",
        "",
        "## 公平基线",
        "",
        f"原冻结基线：累计收益{original['total_return_pct']:+.2f}%，胜率{original['win_rate_pct']:.2f}%，最大回撤{original['max_drawdown_pct']:.2f}%，PF {original['profit_factor']:.3f}。",
        f"增加15%单票上限但不改选股的公平基线：累计收益{capped['total_return_pct']:+.2f}%，胜率{capped['win_rate_pct']:.2f}%，最大回撤{capped['max_drawdown_pct']:.2f}%，PF {capped['profit_factor']:.3f}。",
        "",
        "## 按训练期筛选的前十五名",
        "",
        "参数只按2018年至2025-09-30选择，2025-10-01以后为留出验收，2024-10-10以后另列重点区间。",
        "",
        "|方案|作用策略|训练收益|留出收益|重点期收益|完整收益|胜率|回撤|PF|平均仓位|",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    lines.extend(_row(item) for item in ranked[:15])
    lines.extend(
        (
            "",
            "## 完整期收益最高的前十名（只作旁证，不用它选参数）",
            "",
            "|方案|作用策略|训练收益|留出收益|重点期收益|完整收益|胜率|回撤|PF|平均仓位|",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
        )
    )
    lines.extend(_row(item) for item in full_ranked[:10])
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    market, dates, sources, weights = load_inputs()
    weights = finalized_weights(market, dates, sources, weights)
    features = ActivityFeatures(market, dates)
    technical_scores = signal_scores(sources)
    all_variants = variants()

    common = {
        "market": market,
        "dates": dates,
        "source_results": sources,
        "weights": weights,
        "max_positions": 18,
        "switch_mode": "strict",
        "initial_cash": INITIAL_CASH,
    }
    original = run_variant(FINAL_RULE, **common)
    cap15 = run_variant(FINAL_RULE, **common, max_position_fraction=0.15)
    results = []
    for index, variant in enumerate(all_variants, 1):
        print(f"[{index:03d}/{len(all_variants):03d}] {variant.name}", flush=True)
        fraction, priority = callbacks(features, variant, technical_scores)
        replay = run_variant(
            FINAL_RULE,
            **common,
            entry_fraction=fraction,
            entry_priority=priority,
            max_position_fraction=0.15,
        )
        results.append({"variant": asdict(variant), "metrics": metrics(replay, dates)})

    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "period": {"start": dates[0].isoformat(), "end": dates[-1].isoformat()},
        "training_end": "2025-09-30",
        "holdout_start": "2025-10-01",
        "rules": {
            "selection_behavior": "不硬过滤，保留原信号和原比例，仅柔性排序与仓位倾斜",
            "point_in_time": "T日买入只使用T-1及更早的活跃特征",
            "single_stock_cap_pct": 15,
            "small_cap_strategy_unchanged": True,
            "exact_ths_history_available": False,
        },
        "baseline_original": {"metrics": metrics(original, dates)},
        "baseline_cap15": {"metrics": metrics(cap15, dates)},
        "results": results,
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    write_report(payload)
    ranked = sorted(
        results,
        key=lambda item: (
            item["metrics"]["train"]["return_pct"],
            item["metrics"]["train"]["win_rate_pct"],
            -item["metrics"]["train"]["max_drawdown_pct"],
            item["metrics"]["train"]["profit_factor"],
        ),
        reverse=True,
    )
    print(
        json.dumps(
            {
                "output": str(OUTPUT),
                "report": str(REPORT),
                "variants": len(all_variants),
                "baseline_original": payload["baseline_original"],
                "baseline_cap15": payload["baseline_cap15"],
                "best_train": ranked[0],
                "best_full": max(results, key=lambda item: item["metrics"]["total_return_pct"]),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
