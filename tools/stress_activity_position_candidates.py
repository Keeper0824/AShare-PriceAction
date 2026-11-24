from __future__ import annotations

import json
import sys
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
from optimize_recent_full_board_overlay import FINAL_RULE  # noqa: E402


OUTPUT = ROOT / "reports" / "activity_position_candidate_stress.json"
REPORT = ROOT / "docs" / "热门活跃仓位候选压力测试_2026-08-20.md"


def main() -> int:
    market, dates, sources, weights = load_inputs()
    weights = finalized_weights(market, dates, sources, weights)
    features = ActivityFeatures(market, dates)
    technical_scores = signal_scores(sources)
    schemes = {
        "baseline": None,
        "steady_active": Variant(
            "steady_active_y6_h400_hot1.40",
            "vote2",
            6,
            400,
            1.40,
            1.0,
            0.0,
            TARGETS,
        ),
        "growth_uniform": Variant(
            "growth_uniform_hot1.25",
            "heat",
            8,
            32767,
            1.25,
            1.25,
            0.0,
            TARGETS,
        ),
        "joint_balanced": Variant(
            "joint_balanced_y6_h400_base1.15_hot1.45",
            "vote2",
            6,
            400,
            1.45,
            1.15,
            0.0,
            TARGETS,
        ),
    }
    scenarios = []
    for cash in (50_000.0, 500_000.0, 2_000_000.0):
        scenarios.append((f"cash_{int(cash)}", cash, 0.0))
    for slippage in (10.0, 20.0, 30.0):
        scenarios.append((f"cash_500000_slip_{int(slippage)}bps", 500_000.0, slippage))
    results = []
    total = len(schemes) * len(scenarios)
    count = 0
    for scenario, cash, slippage in scenarios:
        for scheme, variant in schemes.items():
            count += 1
            print(f"[{count:02d}/{total:02d}] {scenario} {scheme}", flush=True)
            extra = {}
            if variant is not None:
                fraction, priority = callbacks(features, variant, technical_scores)
                extra = {"entry_fraction": fraction, "entry_priority": priority}
            replay = run_variant(
                FINAL_RULE,
                market=market,
                dates=dates,
                source_results=sources,
                weights=weights,
                max_positions=18,
                switch_mode="strict",
                initial_cash=cash,
                adverse_slippage_bps=slippage,
                max_position_fraction=0.15,
                **extra,
            )
            results.append(
                {
                    "scenario": scenario,
                    "initial_cash": cash,
                    "adverse_slippage_bps": slippage,
                    "scheme": scheme,
                    "metrics": metrics(replay, dates),
                }
            )
    payload = {"generated_at": datetime.now().isoformat(timespec="seconds"), "results": results}
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = [
        "# 热门活跃仓位候选压力测试",
        "",
        "|情景|方案|累计收益|胜率|回撤|PF|平均仓位|留出收益|重点期|",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for item in results:
        m = item["metrics"]
        lines.append(
            f"|{item['scenario']}|{item['scheme']}|{m['total_return_pct']:+.2f}%|{m['win_rate_pct']:.2f}%|{m['max_drawdown_pct']:.2f}%|{m['profit_factor']:.3f}|{m['average_exposure_pct']:.2f}%|{m['holdout']['return_pct']:+.2f}%|{m['focus']['return_pct']:+.2f}%|"
        )
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(json.dumps({"output": str(OUTPUT), "report": str(REPORT)}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
