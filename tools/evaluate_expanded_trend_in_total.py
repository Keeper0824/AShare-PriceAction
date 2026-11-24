from __future__ import annotations

import json
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
RESTORE = ROOT / "cache" / "backtest_restore_tmp"
for item in (ROOT, ROOT / "tools", RESTORE):
    if str(item) not in sys.path:
        sys.path.insert(0, str(item))

from backtest_total_trend_exit_2018_2026 import load_inputs, run_variant  # noqa: E402
from optimize_activity_position_tilts import ActivityFeatures, finalized_weights, metrics  # noqa: E402
from optimize_recent_full_board_overlay import FINAL_RULE, INITIAL_CASH  # noqa: E402
from research_return_expansion_all_directions import activity_fraction  # noqa: E402


SOURCE_ROOT = ROOT / "reports" / "expanded_trend_candidate_sources"
OUTPUT = ROOT / "reports" / "expanded_trend_candidates_total_strategy.json"


def main() -> int:
    market, dates, original_sources, original_weights = load_inputs()
    features = ActivityFeatures(market, dates)
    rows = []
    for label, source_path in (
        ("Top10基准", None),
        ("Top20", SOURCE_ROOT / "top20" / "result.json"),
        ("Top30", SOURCE_ROOT / "top30" / "result.json"),
    ):
        sources = dict(original_sources)
        if source_path is not None:
            sources["trend"] = json.loads(source_path.read_text(encoding="utf-8"))
        weights = finalized_weights(market, dates, sources, original_weights.copy())
        for cap, ordinary, hot in (
            (0.15, 1.15, 1.45),
            (0.20, 1.50, 2.00),
        ):
            result = run_variant(
                FINAL_RULE,
                market=market,
                dates=dates,
                source_results=sources,
                weights=weights,
                max_positions=18,
                switch_mode="strict",
                initial_cash=INITIAL_CASH,
                entry_fraction=activity_fraction(features, cold=ordinary, hot=hot),
                max_position_fraction=cap,
            )
            rows.append(
                {
                    "candidate_pool": label,
                    "cap": cap,
                    "ordinary_multiplier": ordinary,
                    "hot_multiplier": hot,
                    "metrics": metrics(result, dates),
                }
            )
            metric = rows[-1]["metrics"]
            print(
                f"{label} cap={cap:.0%}: total={metric['total_return_pct']:+.2f}% "
                f"train={metric['train']['return_pct']:+.2f}% "
                f"holdout={metric['holdout']['return_pct']:+.2f}% "
                f"dd={metric['max_drawdown_pct']:.2f}% pf={metric['profit_factor']:.3f}",
                flush=True,
            )
    OUTPUT.write_text(
        json.dumps({"rows": rows}, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(OUTPUT)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
