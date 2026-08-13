from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from backtest_total_trend_exit_2018_2026 import ExitRule, compact, load_inputs, run_variant


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "reports" / "trend_entry_heat_chase_validation_2018_2026.json"


def rank(item):
    return (
        float(item["total_return_pct"]),
        float(item["realized_exit_win_rate_pct"]),
        -float(item["max_drawdown_pct"]),
        float(item["realized_profit_factor"]),
    )


def main() -> int:
    market, dates, source, weights = load_inputs()
    rules = [
        ExitRule("current", breakeven_r=1.12),
    ]
    # 过热阈值细网格。
    rules += [
        ExitRule(f"r5_{value:g}", breakeven_r=1.12, hot_return5_pct=value)
        for value in (20, 21, 22, 22.5, 23, 24, 25, 27.5, 30)
    ]
    # 普通股票最多追3%；已出现一项“偏热”的股票最多追1%~2%。
    rules += [
        ExitRule(
            f"layer_r5hot{hot:g}_warm{warm:g}_chase{chase:g}",
            breakeven_r=1.12,
            max_chase_pct=3.0,
            hot_return5_pct=hot,
            warm_chase_pct=chase,
            warm_return5_pct=warm,
        )
        for hot in (22, 22.5, 23, 24, 25)
        for warm in (10, 12.5, 15, 17.5, 20)
        for chase in (1.0, 1.25, 1.5, 1.75, 2.0)
    ]
    # 三项中至少两项偏热时收紧追价，三项极热则直接拒绝。
    rules += [
        ExitRule(
            f"layer_multi_r{r5:g}_v{volume:g}_e{extension:g}_chase{chase:g}",
            breakeven_r=1.12,
            max_chase_pct=3.0,
            hot_return5_pct=22.5,
            warm_chase_pct=chase,
            warm_return5_pct=r5,
            warm_volume_ratio=volume,
            warm_ema_extension_atr=extension,
            warm_min_conditions=2,
        )
        for r5 in (10, 15, 20)
        for volume in (2, 3, 5)
        for extension in (2.5, 3.5, 5)
        for chase in (1.0, 1.5, 2.0)
    ]
    results = []
    for index, rule in enumerate(rules, 1):
        print(f"[{index}/{len(rules)}] {rule.name}", flush=True)
        results.append(
            run_variant(
                rule,
                market=market,
                dates=dates,
                source_results=source,
                weights=weights,
            )
        )
    ranked = sorted(results, key=rank, reverse=True)
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "period": {"start": str(dates[0]), "end": str(dates[-1])},
        "tested_count": len(results),
        "current": compact(results[0]),
        "best": compact(ranked[0]),
        "top30": [compact(item) for item in ranked[:30]],
        "all": [compact(item) for item in ranked],
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"current": payload["current"], "best": payload["best"]}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
