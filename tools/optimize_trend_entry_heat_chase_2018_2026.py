from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

from backtest_total_trend_exit_2018_2026 import ExitRule, compact, load_inputs, run_variant


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "reports" / "trend_entry_heat_chase_optimization_2018_2026.json"


def score(item: dict[str, Any]) -> tuple[float, float, float, float]:
    return (
        float(item["total_return_pct"]),
        float(item["realized_exit_win_rate_pct"]),
        -float(item["max_drawdown_pct"]),
        float(item["realized_profit_factor"]),
    )


def evaluate(rules: list[ExitRule], market: Any, dates: tuple, source: dict, weights: Any):
    output = []
    for index, rule in enumerate(rules, 1):
        print(f"[{index}/{len(rules)}] {rule.name}", flush=True)
        output.append(
            run_variant(
                rule,
                market=market,
                dates=dates,
                source_results=source,
                weights=weights,
            )
        )
    return output


def main() -> int:
    market, dates, source, weights = load_inputs()
    rules: list[ExitRule] = [
        ExitRule("current_1.12R", breakeven_r=1.12),
    ]
    rules += [
        ExitRule(f"chase_{chase:g}", breakeven_r=1.12, max_chase_pct=chase)
        for chase in (0.5, 0.75, 1.0, 1.25, 1.5, 2.0, 2.5, 3.0, 4.0, 5.0)
    ]
    rules += [
        ExitRule(f"hot_r5_{r5:g}", breakeven_r=1.12, hot_return5_pct=r5)
        for r5 in (12.5, 15, 17.5, 20, 22.5, 25, 30, 35, 40, 45)
    ]
    rules += [
        ExitRule(f"hot_vol_{volume:g}", breakeven_r=1.12, hot_volume_ratio=volume)
        for volume in (2.5, 3, 4, 5, 6, 8, 10, 12, 15)
    ]
    rules += [
        ExitRule(f"hot_ext_{extension:g}", breakeven_r=1.12, hot_ema_extension_atr=extension)
        for extension in (2.5, 3, 3.5, 4, 4.5, 5, 5.5, 6, 7)
    ]
    # 组合边界：任一过热即拒绝，或三项中至少两项过热才拒绝。
    rules += [
        ExitRule(
            f"hot_combo_r{r5:g}_v{volume:g}_e{extension:g}_m{minimum}",
            breakeven_r=1.12,
            hot_return5_pct=r5,
            hot_volume_ratio=volume,
            hot_ema_extension_atr=extension,
            hot_min_conditions=minimum,
        )
        for r5 in (15, 20, 25, 30, 35)
        for volume in (3, 5, 8, 10)
        for extension in (3, 4, 5, 6)
        for minimum in (1, 2)
    ]
    stage1 = evaluate(rules, market, dates, source, weights)
    best_heat = sorted(
        (
            item for item in stage1
            if item["rule"]["hot_return5_pct"] is not None
            or item["rule"]["hot_volume_ratio"] is not None
            or item["rule"]["hot_ema_extension_atr"] is not None
        ),
        key=score,
        reverse=True,
    )[:12]
    combo_rules = []
    for heat in best_heat:
        params = heat["rule"]
        for chase in (0.75, 1.0, 1.25, 1.5, 2.0, 2.5, 3.0):
            combo_rules.append(
                ExitRule(
                    f"heat_chase_{heat['name']}_{chase:g}",
                    breakeven_r=1.12,
                    max_chase_pct=chase,
                    hot_return5_pct=params["hot_return5_pct"],
                    hot_volume_ratio=params["hot_volume_ratio"],
                    hot_ema_extension_atr=params["hot_ema_extension_atr"],
                    hot_min_conditions=int(params["hot_min_conditions"]),
                )
            )
    stage2 = evaluate(combo_rules, market, dates, source, weights)
    ranked = sorted(stage1 + stage2, key=score, reverse=True)
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "period": {"start": str(dates[0]), "end": str(dates[-1])},
        "objective": ["total_return_pct", "win_rate", "max_drawdown_pct", "profit_factor"],
        "tested_count": len(ranked),
        "current": compact(stage1[0]),
        "best": compact(ranked[0]),
        "top30": [compact(item) for item in ranked[:30]],
        "chase_top10": [
            compact(item)
            for item in sorted(
                (item for item in stage1 if item["rule"]["max_chase_pct"] is not None),
                key=score,
                reverse=True,
            )[:10]
        ],
        "heat_top20": [compact(item) for item in best_heat[:20]],
        "combined_top20": [
            compact(item) for item in sorted(stage2, key=score, reverse=True)[:20]
        ],
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"current": payload["current"], "best": payload["best"]}, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
