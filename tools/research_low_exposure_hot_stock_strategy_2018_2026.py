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

from backtest_total_trend_exit_2018_2026 import load_inputs, run_variant  # noqa: E402
from optimize_recent_full_board_overlay import FINAL_RULE, INITIAL_CASH  # noqa: E402
from research_stock_activity_overlays_2018_2026 import (  # noqa: E402
    ActivityFeatures,
    FOCUS_START,
    HOLDOUT_START,
    TRAIN_END,
    Gate,
    _period,
    finalized_weights,
    make_gate,
    make_priority,
)


OUTPUT = ROOT / "reports" / "low_exposure_hot_stock_strategy_search_2018_2026.json"
REPORT = ROOT / "docs" / "热门活跃股低仓位策略优化测试_2026-08-20.md"
ALL_ACTIVE = ("trend", "fast", "crowd")
LABELS = {
    "trend": "趋势回调",
    "fast": "快速突破",
    "crowd": "抱团龙头",
    "trend_fast_crowd": "趋势＋快速＋抱团",
}


@dataclass(frozen=True)
class Variant:
    name: str
    targets: tuple[str, ...]
    exposure: float
    max_positions: int
    gate_mode: str
    year_count: int = 8
    recent_count: int = 1
    heat_top_n: int = 500


def variants() -> list[Variant]:
    output = [Variant("baseline", (), 1.0, 18, "none")]
    target_groups = (("trend",), ("fast",), ("crowd",), ALL_ACTIVE)
    # The broad grid deliberately includes 100% budget: that separates the
    # effect of fewer names from the effect of genuinely lower exposure.
    for targets in target_groups:
        prefix = "_".join(targets)
        for exposure in (0.30, 0.50, 0.70, 1.00):
            for positions in (3, 5, 8, 10):
                output.append(
                    Variant(
                        f"{prefix}__score__e{int(exposure*100)}__p{positions}",
                        targets,
                        exposure,
                        positions,
                        "score_combined",
                    )
                )
        # Hard gates are tested more narrowly; phase one already showed that
        # an exhaustive hard-gate grid destroys too much opportunity.
        for exposure in (0.30, 0.50, 0.70):
            for positions in (3, 5, 8):
                output.append(
                    Variant(
                        f"{prefix}__vote2__e{int(exposure*100)}__p{positions}",
                        targets,
                        exposure,
                        positions,
                        "vote2",
                        heat_top_n=300,
                    )
                )
    return output


def entry_scales(weights: np.ndarray, targets: tuple[str, ...], exposure: float) -> np.ndarray:
    if not targets or exposure >= 0.999:
        return np.ones(weights.shape[0], dtype=float)
    keys = ("trend", "range", "fast", "crowd", "small", "box")
    columns = [keys.index(item) for item in targets]
    active = np.any(weights[:, columns] > 1e-9, axis=1)
    output = np.ones(weights.shape[0], dtype=float)
    output[active] = float(exposure)
    return output


def compact(result: dict[str, Any], dates: tuple[date, ...]) -> dict[str, Any]:
    return {
        "total_return_pct": result["total_return_pct"],
        "win_rate_pct": result["realized_exit_win_rate_pct"],
        "max_drawdown_pct": result["max_drawdown_pct"],
        "profit_factor": result["realized_profit_factor"],
        "average_exposure_pct": result.get("average_exposure_pct"),
        "entry_gate_skips": result.get("entry_gate_skips"),
        "position_limit_skips": result.get("strategy_position_limit_skips"),
        "train": _period(result, dates[0], TRAIN_END),
        "holdout": _period(result, HOLDOUT_START, dates[-1]),
        "focus": _period(result, FOCUS_START, dates[-1]),
        "year_breakdown": result.get("year_breakdown") or [],
    }


def _train_key(item: dict[str, Any]) -> tuple[float, float, float, float]:
    metric = item["metrics"]["train"]
    return (
        float(metric["return_pct"]),
        float(metric["win_rate_pct"]),
        -float(metric["max_drawdown_pct"]),
        float(metric["profit_factor"]),
    )


def _write_report(payload: dict[str, Any]) -> None:
    baseline = payload["baseline"]["metrics"]
    candidates = sorted(payload["results"], key=_train_key, reverse=True)
    lines = [
        "# 热门活跃股低仓位策略优化测试",
        "",
        f"生成时间：{payload['generated_at']}",
        "",
        "## 测试设计",
        "",
        "- 热门活跃度不是统一选股门，而是只在趋势回调、快速突破、抱团龙头的指定路由内争夺有限仓位。",
        "- 总预算测试30%、50%、70%、100%；单策略持股上限测试3、5、8、10只。",
        "- 原候选顺序保留为同分次序；新增分由过去252日涨停次数、近22日涨停和活跃关注代理排名组成。",
        "- 2018年至2025-09-30用于排序方案；2025-10-01以后只作留出检验。小市值与横盘轮动不受低仓位热门层影响。",
        "",
        "## 原基线",
        "",
        f"累计收益{baseline['total_return_pct']:+.2f}%，胜率{baseline['win_rate_pct']:.2f}%，最大回撤{baseline['max_drawdown_pct']:.2f}%，PF {baseline['profit_factor']:.3f}。",
        "",
        "## 按训练期收益排序的前15名",
        "",
        "|方案|训练期|留出期|完整期|胜率|回撤|PF|平均仓位|",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for item in candidates[:15]:
        metric = item["metrics"]
        lines.append(
            f"|{item['variant']['name']}|{metric['train']['return_pct']:+.2f}%|{metric['holdout']['return_pct']:+.2f}%|{metric['total_return_pct']:+.2f}%|{metric['win_rate_pct']:.2f}%|{metric['max_drawdown_pct']:.2f}%|{metric['profit_factor']:.3f}|{metric['average_exposure_pct']:.2f}%|"
        )
    lines.extend(
        (
            "",
            "## 判断规则",
            "",
            "低仓位版本不能因为回撤更低就自动获胜。用户目标仍按累计收益优先，其次胜率、回撤、PF；同时留出期不能明显反向。若没有方案满足这些条件，就保留为手动观察策略，不替换自动总策略。",
            "",
        )
    )
    REPORT.write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    market, dates, sources, weights = load_inputs()
    weights, _state = finalized_weights(market, dates, sources, weights)
    features = ActivityFeatures(market, dates)
    results: list[dict[str, Any]] = []
    all_variants = variants()
    for index, variant in enumerate(all_variants, 1):
        print(f"[{index:03d}/{len(all_variants):03d}] {variant.name}", flush=True)
        gate = Gate(
            variant.name,
            variant.gate_mode,
            252,
            variant.year_count,
            variant.recent_count,
            variant.heat_top_n,
            variant.targets,
        )
        caps = {strategy: variant.max_positions for strategy in variant.targets}
        replay = run_variant(
            FINAL_RULE,
            market=market,
            dates=dates,
            source_results=sources,
            weights=weights,
            entry_scales=entry_scales(weights, variant.targets, variant.exposure),
            max_positions=18,
            switch_mode="strict",
            initial_cash=INITIAL_CASH,
            entry_gate=make_gate(features, gate),
            entry_priority=make_priority(features, gate),
            strategy_max_positions=caps,
        )
        item = {"variant": asdict(variant), "metrics": compact(replay, dates)}
        if variant.name == "baseline":
            baseline = item
        else:
            results.append(item)
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "period": {"start": dates[0].isoformat(), "end": dates[-1].isoformat()},
        "selection_period": {"start": dates[0].isoformat(), "end": TRAIN_END.isoformat()},
        "holdout_period": {"start": HOLDOUT_START.isoformat(), "end": dates[-1].isoformat()},
        "baseline": baseline,
        "results": results,
        "best_by_train_priority": sorted(results, key=_train_key, reverse=True)[0],
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    _write_report(payload)
    print(json.dumps(payload["best_by_train_priority"], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
