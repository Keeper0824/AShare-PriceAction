from __future__ import annotations

import json
import sys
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
    TARGETS,
    ActivityFeatures,
    Variant,
    callbacks,
    finalized_weights,
    metrics,
    signal_scores,
)
from optimize_recent_full_board_overlay import FINAL_RULE, INITIAL_CASH  # noqa: E402


OUTPUT = ROOT / "reports" / "activity_tilt_placebo_validation.json"
REPORT = ROOT / "docs" / "热门活跃加仓安慰剂检验_2026-08-20.md"


def variants() -> list[Variant]:
    output: list[Variant] = []
    for boost in (1.10, 1.25, 1.40, 1.55):
        output.append(
            Variant(
                f"uniform__hot{boost:.2f}",
                "heat",
                8,
                32767,
                boost,
                boost,
                0.0,
                TARGETS,
            )
        )
    for annual in (5, 6):
        for heat in (400, 500, 600, 800, 1000):
            for boost in (1.25, 1.40, 1.55):
                output.append(
                    Variant(
                        f"vote__y{annual}_h{heat}__hot{boost:.2f}",
                        "vote2",
                        annual,
                        heat,
                        boost,
                        1.0,
                        0.0,
                        TARGETS,
                    )
                )
    for annual in (5, 6, 7, 8):
        output.append(
            Variant(
                f"limit_only__y{annual}__hot1.40",
                "limit",
                annual,
                32767,
                1.40,
                1.0,
                0.0,
                TARGETS,
            )
        )
    for heat in (100, 200, 400, 800):
        output.append(
            Variant(
                f"heat_only__h{heat}__hot1.40",
                "heat",
                8,
                heat,
                1.40,
                1.0,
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
    common: dict[str, Any] = {
        "market": market,
        "dates": dates,
        "source_results": sources,
        "weights": weights,
        "max_positions": 18,
        "switch_mode": "strict",
        "initial_cash": INITIAL_CASH,
        "max_position_fraction": 0.15,
    }
    base = run_variant(FINAL_RULE, **common)
    results = []
    all_variants = variants()
    for index, variant in enumerate(all_variants, 1):
        print(f"[{index:02d}/{len(all_variants):02d}] {variant.name}", flush=True)
        fraction, priority = callbacks(features, variant, technical_scores)
        replay = run_variant(FINAL_RULE, **common, entry_fraction=fraction, entry_priority=priority)
        results.append({"variant": asdict(variant), "metrics": metrics(replay, dates)})
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "baseline": {"metrics": metrics(base, dates)},
        "results": results,
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    ranked = sorted(results, key=lambda item: item["metrics"]["train"]["return_pct"], reverse=True)
    lines = [
        "# 热门活跃加仓安慰剂检验",
        "",
        "所有方案使用同一严格总策略、15%单票上限和T-1信息。uniform为不分冷热一律加仓，用来检验收益是否只是仓位扩大造成。",
        "",
        "|方案|训练收益|留出收益|重点期|完整收益|胜率|回撤|PF|",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for item in ranked:
        m = item["metrics"]
        lines.append(
            f"|{item['variant']['name']}|{m['train']['return_pct']:+.2f}%|{m['holdout']['return_pct']:+.2f}%|{m['focus']['return_pct']:+.2f}%|{m['total_return_pct']:+.2f}%|{m['win_rate_pct']:.2f}%|{m['max_drawdown_pct']:.2f}%|{m['profit_factor']:.3f}|"
        )
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(json.dumps({"output": str(OUTPUT), "report": str(REPORT), "best_train": ranked[0]}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
