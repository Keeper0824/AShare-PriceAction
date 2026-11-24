from __future__ import annotations

import json
import sys
from collections import defaultdict
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
RESTORE = ROOT / "cache" / "backtest_restore_tmp"
for item in (ROOT, ROOT / "tools", RESTORE):
    if str(item) not in sys.path:
        sys.path.insert(0, str(item))

from backtest_total_trend_exit_2018_2026 import load_inputs, run_variant  # noqa: E402
from optimize_activity_position_tilts import (  # noqa: E402
    LABELS,
    TARGETS,
    ActivityFeatures,
    Variant,
    callbacks,
    finalized_weights,
    metrics,
    signal_scores,
)
from optimize_recent_full_board_overlay import FINAL_RULE, INITIAL_CASH  # noqa: E402


OUTPUT = ROOT / "reports" / "activity_position_tilt_validation.json"
REPORT = ROOT / "docs" / "热门活跃选股柔性方案稳健性复核_2026-08-20.md"


def variants() -> list[Variant]:
    output: list[Variant] = []
    # Threshold neighborhood: a genuine effect should not exist at exactly one
    # annual count or one attention rank boundary.
    for annual in (5, 6, 7, 8):
        for heat in (200, 300, 400):
            for hot in (1.25, 1.40, 1.55):
                output.append(
                    Variant(
                        f"grid__y{annual}_h{heat}__hot{hot:.2f}",
                        "vote2",
                        annual,
                        heat,
                        hot,
                        1.0,
                        0.0,
                        TARGETS,
                    )
                )

    # Score sensitivity and strategy attribution.  Reordering is deliberately
    # mild; the frozen technical score remains the majority component.
    target_sets = (
        ("trend",),
        ("crowd",),
        ("trend", "crowd"),
        ("trend", "crowd", "fast"),
        TARGETS,
    )
    for target_set in target_sets:
        target_id = "_".join(target_set)
        for hot in (1.25, 1.40, 1.55):
            for rank in (0.0, 0.10, 0.20):
                output.append(
                    Variant(
                        f"targets_{target_id}__hot{hot:.2f}_rank{rank:.2f}",
                        "vote2",
                        6,
                        300,
                        hot,
                        1.0,
                        rank,
                        target_set,
                    )
                )
    # Deduplicate the all-target/no-rank rows already present in the threshold grid.
    unique: dict[tuple[Any, ...], Variant] = {}
    for item in output:
        key = (
            item.mode,
            item.annual_limit_count,
            item.heat_top_n,
            item.hot_multiplier,
            item.cold_multiplier,
            item.priority_weight,
            item.targets,
        )
        unique.setdefault(key, item)
    return list(unique.values())


def attribution(replay: dict[str, Any]) -> dict[str, dict[str, float]]:
    grouped: dict[str, list[float]] = defaultdict(list)
    for item in replay.get("transaction_details") or ():
        if item.get("side") != "SELL" or item.get("realized_pnl") is None:
            continue
        grouped[str(item.get("strategy") or "unknown")].append(float(item["realized_pnl"]))
    output = {}
    for strategy, values in grouped.items():
        profit = sum(value for value in values if value > 0)
        loss = -sum(value for value in values if value < 0)
        output[strategy] = {
            "sell_legs": len(values),
            "win_rate_pct": round(sum(value > 0 for value in values) / len(values) * 100.0, 3),
            "realized_pnl": round(sum(values), 2),
            "profit_factor": round(profit / loss, 4) if loss else 0.0,
        }
    return output


def report(payload: dict[str, Any]) -> None:
    base = payload["baseline"]["metrics"]
    accepted = payload["accepted"]
    ranked = sorted(
        payload["results"],
        key=lambda item: item["metrics"]["train"]["return_pct"],
        reverse=True,
    )
    lines = [
        "# 热门活跃选股柔性方案稳健性复核",
        "",
        f"生成时间：{payload['generated_at']}",
        "",
        "## 复核规则",
        "",
        "- 不硬过滤任何原信号；热门条件只加仓，冷门信号保持原仓位。",
        "- 单票不超过账户15%，小市值反转不参与活跃度加仓。",
        "- T日下单只读取T-1及更早数据。",
        "- 年内涨停阈值测试5、6、7、8次，活跃榜代理边界测试前200、300、400；同时检查加仓25%、40%、55%是否形成平台，而不是孤立尖峰。",
        "- 排序加分仅测试0%、10%、20%，技术分始终占主要权重。",
        "",
        f"公平基线（15%单票上限）：累计收益{base['total_return_pct']:+.2f}%，训练期{base['train']['return_pct']:+.2f}%，留出期{base['holdout']['return_pct']:+.2f}%，重点期{base['focus']['return_pct']:+.2f}%，胜率{base['win_rate_pct']:.2f}%，回撤{base['max_drawdown_pct']:.2f}%，PF {base['profit_factor']:.3f}。",
        "",
        f"同时超过基线训练收益、留出收益、重点期收益，且完整期回撤不高于原基线的方案：{int(accepted)}组。",
        "",
        "## 按训练收益排列前十五名",
        "",
        "|方案|训练收益|留出收益|重点期|完整收益|胜率|回撤|PF|",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for item in ranked[:15]:
        m = item["metrics"]
        lines.append(
            f"|{item['variant']['name']}|{m['train']['return_pct']:+.2f}%|{m['holdout']['return_pct']:+.2f}%|{m['focus']['return_pct']:+.2f}%|{m['total_return_pct']:+.2f}%|{m['win_rate_pct']:.2f}%|{m['max_drawdown_pct']:.2f}%|{m['profit_factor']:.3f}|"
        )
    if payload.get("recommended"):
        item = payload["recommended"]
        m = item["metrics"]
        lines.extend(
            (
                "",
                "## 候选基准",
                "",
                f"候选：{item['variant']['name']}。累计收益{m['total_return_pct']:+.2f}%，训练期{m['train']['return_pct']:+.2f}%，留出期{m['holdout']['return_pct']:+.2f}%，重点期{m['focus']['return_pct']:+.2f}%，胜率{m['win_rate_pct']:.2f}%，回撤{m['max_drawdown_pct']:.2f}%，PF {m['profit_factor']:.3f}。",
                "",
                "该行只是研究候选，不等于已写入实盘面板。是否采用还要结合PF下降幅度、逐年稳定性与真实同花顺热榜数据可得性。",
            )
        )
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
        "max_position_fraction": 0.15,
    }
    base_replay = run_variant(FINAL_RULE, **common)
    base_metrics = metrics(base_replay, dates)
    results = []
    for index, variant in enumerate(all_variants, 1):
        print(f"[{index:03d}/{len(all_variants):03d}] {variant.name}", flush=True)
        fraction, priority = callbacks(features, variant, technical_scores)
        replay = run_variant(
            FINAL_RULE,
            **common,
            entry_fraction=fraction,
            entry_priority=priority,
        )
        results.append({"variant": asdict(variant), "metrics": metrics(replay, dates)})

    accepted = [
        item
        for item in results
        if item["metrics"]["train"]["return_pct"] > base_metrics["train"]["return_pct"]
        and item["metrics"]["holdout"]["return_pct"] > base_metrics["holdout"]["return_pct"]
        and item["metrics"]["focus"]["return_pct"] > base_metrics["focus"]["return_pct"]
        and item["metrics"]["max_drawdown_pct"] <= 10.0584
    ]
    # Pick the middle 40% sizing point from the broad y5-y6 plateau.  Return
    # remains the user's first priority, while refusing the 55% edge value keeps
    # the result from silently selecting maximum aggressiveness.
    preferred = [
        item
        for item in accepted
        if item["variant"]["annual_limit_count"] in (5, 6)
        and item["variant"]["heat_top_n"] in (300, 400)
        and tuple(item["variant"]["targets"]) == TARGETS
        and item["variant"]["priority_weight"] == 0.0
        and abs(item["variant"]["hot_multiplier"] - 1.40) < 1e-9
    ]
    recommended = (
        max(preferred, key=lambda item: item["metrics"]["train"]["return_pct"])
        if preferred
        else (max(accepted, key=lambda item: item["metrics"]["train"]["return_pct"]) if accepted else None)
    )
    detailed = None
    if recommended is not None:
        variant = Variant(**recommended["variant"])
        fraction, priority = callbacks(features, variant, technical_scores)
        replay = run_variant(FINAL_RULE, **common, entry_fraction=fraction, entry_priority=priority)
        detailed = {
            "baseline_attribution": attribution(base_replay),
            "candidate_attribution": attribution(replay),
            "baseline_years": base_replay["year_breakdown"],
            "candidate_years": replay["year_breakdown"],
        }
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "period": {"start": dates[0].isoformat(), "end": dates[-1].isoformat()},
        "baseline": {"metrics": base_metrics},
        "results": results,
        "accepted": len(accepted),
        "recommended": recommended,
        "detail": detailed,
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    report(payload)
    print(
        json.dumps(
            {
                "output": str(OUTPUT),
                "report": str(REPORT),
                "variants": len(all_variants),
                "accepted": len(accepted),
                "recommended": recommended,
                "detail": detailed,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
