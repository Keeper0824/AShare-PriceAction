from __future__ import annotations

import json
import sys
from dataclasses import asdict
from datetime import datetime
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
RESTORE = ROOT / "cache" / "backtest_restore_tmp"
for item in (ROOT, ROOT / "tools", RESTORE):
    if str(item) not in sys.path:
        sys.path.insert(0, str(item))

from backtest_total_trend_exit_2018_2026 import load_inputs, run_variant  # noqa: E402
from optimize_activity_position_tilts import (  # noqa: E402
    TARGETS,
    ActivityFeatures,
    Variant,
    callbacks,
    finalized_weights,
    metrics,
    signal_scores,
)
from optimize_recent_full_board_overlay import FINAL_RULE, INITIAL_CASH  # noqa: E402


OUTPUT = ROOT / "reports" / "activity_base_and_hot_tilt_search.json"
REPORT = ROOT / "docs" / "基础提仓与热门加分联合优化_2026-08-20.md"


def variants() -> list[Variant]:
    output = []
    for annual in (5, 6):
        for heat in (300, 400):
            for base in (1.05, 1.10, 1.15, 1.20, 1.25):
                for hot in (1.30, 1.45, 1.60):
                    if hot <= base:
                        continue
                    output.append(
                        Variant(
                            f"joint__y{annual}_h{heat}__base{base:.2f}_hot{hot:.2f}",
                            "vote2",
                            annual,
                            heat,
                            hot,
                            base,
                            0.0,
                            TARGETS,
                        )
                    )
    return output


def main() -> int:
    market, dates, sources, weights = load_inputs()
    weights = finalized_weights(market, dates, sources, weights)
    features = ActivityFeatures(market, dates)
    technical_scores = signal_scores(sources)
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
    baseline = run_variant(FINAL_RULE, **common)
    results = []
    all_variants = variants()
    for index, variant in enumerate(all_variants, 1):
        print(f"[{index:02d}/{len(all_variants):02d}] {variant.name}", flush=True)
        fraction, priority = callbacks(features, variant, technical_scores)
        replay = run_variant(FINAL_RULE, **common, entry_fraction=fraction, entry_priority=priority)
        results.append({"variant": asdict(variant), "metrics": metrics(replay, dates)})
    base_metrics = metrics(baseline, dates)
    accepted = [
        item
        for item in results
        if item["metrics"]["train"]["return_pct"] > base_metrics["train"]["return_pct"]
        and item["metrics"]["holdout"]["return_pct"] > base_metrics["holdout"]["return_pct"]
        and item["metrics"]["focus"]["return_pct"] > base_metrics["focus"]["return_pct"]
        and item["metrics"]["max_drawdown_pct"] <= 10.75
        and item["metrics"]["profit_factor"] >= 2.20
    ]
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
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "baseline": {"metrics": base_metrics},
        "accepted": len(accepted),
        "results": results,
        "best_train": ranked[0],
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = [
        "# 基础提仓与热门加分联合优化",
        "",
        "普通信号保留且提仓5%至25%，活跃信号提仓30%至60%；单票上限15%，小市值反转不变，T日只使用T-1活跃特征。",
        "",
        f"满足训练/留出/重点期均超过基线、回撤不高于10.75%、PF不低于2.20的方案：{len(accepted)}组。",
        "",
        "|方案|训练收益|留出收益|重点期|完整收益|胜率|回撤|PF|平均仓位|",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for item in ranked[:20]:
        m = item["metrics"]
        lines.append(
            f"|{item['variant']['name']}|{m['train']['return_pct']:+.2f}%|{m['holdout']['return_pct']:+.2f}%|{m['focus']['return_pct']:+.2f}%|{m['total_return_pct']:+.2f}%|{m['win_rate_pct']:.2f}%|{m['max_drawdown_pct']:.2f}%|{m['profit_factor']:.3f}|{m['average_exposure_pct']:.2f}%|"
        )
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(json.dumps({"output": str(OUTPUT), "report": str(REPORT), "accepted": len(accepted), "best_train": ranked[0]}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
