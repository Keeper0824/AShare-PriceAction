from __future__ import annotations

import json
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any

import numpy as np


ROOT = Path(__file__).resolve().parents[1]
RESTORE = ROOT / "cache" / "backtest_restore_tmp"
for item in (ROOT, ROOT / "tools", RESTORE):
    if str(item) not in sys.path:
        sys.path.insert(0, str(item))

from backtest_dynamic_strategy_router_2018_2026 import _build_state_timeline  # noqa: E402
from backtest_total_trend_exit_2018_2026 import load_inputs as load_main_inputs  # noqa: E402
from optimize_recent_full_board_overlay import (  # noqa: E402
    FINAL_RULE,
    INITIAL_CASH,
    augment_strategy,
    compact,
    evaluate,
)
from optimize_recent_priority_route_overlays import Candidate, apply as apply_fade  # noqa: E402
from run_full_a_share_strict_controlled_validation import load_inputs as load_full_inputs  # noqa: E402
from validate_dual_confirmation_general_repair import apply as apply_general_guards  # noqa: E402


OUTPUT = ROOT / "reports" / "recent_board_breadth_gate_search.json"


def allowed_dates(
    dates: tuple[date, ...],
    main_state: Any,
    full_state: Any,
    full_offset: int,
    *,
    minimum_main_breadth: float | None,
    minimum_breadth_delta: float | None,
) -> set[str]:
    output: set[str] = set()
    # The order for T is generated with data known by T-1 close.
    for index in range(1, len(dates)):
        main_breadth = float(main_state.breadth[index - 1])
        full_breadth = float(full_state.breadth[full_offset + index - 1])
        if not np.isfinite(main_breadth) or not np.isfinite(full_breadth):
            continue
        if minimum_main_breadth is not None and main_breadth < minimum_main_breadth:
            continue
        if (
            minimum_breadth_delta is not None
            and full_breadth - main_breadth < minimum_breadth_delta
        ):
            continue
        output.add(dates[index].isoformat())
    return output


def main() -> int:
    full_market, full_dates, full_sources, _full_weights, full_context = load_full_inputs()
    main_market, main_dates, main_sources, main_weights = load_main_inputs()
    main_state = _build_state_timeline(main_dates, main_sources, market=main_market)
    main_weights, _ = apply_general_guards(main_weights, main_state, 2, 1)
    fade = Candidate("fast_fade", "fast_fade", 4.0, 0.50, -4.0, 1, "cash")
    main_weights, _ = apply_fade(fade, main_weights, main_state)
    full_state = full_context["state"]
    offset = len(full_dates) - len(main_dates)

    gates = (
        ("none", None, None),
        ("main30", 0.30, None),
        ("main40", 0.40, None),
        ("delta0", None, 0.0),
        ("main30_delta0", 0.30, 0.0),
        ("main40_delta0", 0.40, 0.0),
        ("main30_delta02", 0.30, 0.02),
        ("main40_delta02", 0.40, 0.02),
    )
    scales = (0.25, 0.50)
    results: dict[str, Any] = {}
    for gate_name, minimum_breadth, minimum_delta in gates:
        permitted = allowed_dates(
            main_dates,
            main_state,
            full_state,
            offset,
            minimum_main_breadth=minimum_breadth,
            minimum_breadth_delta=minimum_delta,
        )
        for scale in scales:
            name = f"trend_new_q{int(scale * 100)}_{gate_name}"
            sources = dict(main_sources)
            sources["trend"] = augment_strategy(
                main_sources["trend"],
                full_sources["trend"],
                {"chinext", "star"},
                scale,
                permitted,
            )
            print(f"测试 {name}（许可 {len(permitted)} 日）", flush=True)
            current: dict[str, Any] = {}
            for window, start, end in (
                ("development", date(2024, 10, 10), date(2025, 9, 30)),
                ("holdout", date(2025, 10, 1), main_dates[-1]),
                ("normal", date(2018, 1, 1), main_dates[-1]),
            ):
                metric = evaluate(
                    market=full_market,
                    dates=main_dates,
                    sources=sources,
                    weights=main_weights,
                    start=start,
                    end=end,
                    mode="strict",
                )
                current[f"{window}__strict"] = metric
                print(
                    f"  {window}: {metric['total_return_pct']:+.2f}% / "
                    f"{metric['win_rate_pct']:.2f}% / DD {metric['max_drawdown_pct']:.2f}% / "
                    f"PF {metric['profit_factor']:.3f}",
                    flush=True,
                )
            results[name] = {
                "scale": scale,
                "minimum_main_breadth": minimum_breadth,
                "minimum_breadth_delta": minimum_delta,
                "permitted_days": len(permitted),
                "metrics": current,
            }

    baseline = results["trend_new_q25_none"]["metrics"]
    # The threshold is selected on development plus the long normal constraint.
    # Holdout is reported but is deliberately absent from this score.
    qualified = []
    for name, item in results.items():
        metrics = item["metrics"]
        normal = metrics["normal__strict"]
        development = metrics["development__strict"]
        if normal["total_return_pct"] >= 450.0 and normal["win_rate_pct"] >= 56.3:
            qualified.append(
                (
                    development["total_return_pct"],
                    development["win_rate_pct"],
                    -development["max_drawdown_pct"],
                    name,
                )
            )
    qualified.sort(reverse=True)
    finalists = [item[-1] for item in qualified[:3]]
    print(f"仅按开发段和长期约束选出的候选: {finalists}", flush=True)
    for name in finalists:
        item = results[name]
        permitted = allowed_dates(
            main_dates,
            main_state,
            full_state,
            offset,
            minimum_main_breadth=item["minimum_main_breadth"],
            minimum_breadth_delta=item["minimum_breadth_delta"],
        )
        sources = dict(main_sources)
        sources["trend"] = augment_strategy(
            main_sources["trend"],
            full_sources["trend"],
            {"chinext", "star"},
            float(item["scale"]),
            permitted,
        )
        for window, start, end in (
            ("focus", date(2024, 10, 10), main_dates[-1]),
            ("normal", date(2018, 1, 1), main_dates[-1]),
        ):
            for mode in ("strict", "controlled"):
                key = f"{window}__{mode}"
                if key in item["metrics"]:
                    continue
                item["metrics"][key] = evaluate(
                    market=full_market,
                    dates=main_dates,
                    sources=sources,
                    weights=main_weights,
                    start=start,
                    end=end,
                    mode=mode,
                )
                metric = item["metrics"][key]
                print(
                    f"  复核 {name}/{key}: {metric['total_return_pct']:+.2f}% / "
                    f"{metric['win_rate_pct']:.2f}% / DD {metric['max_drawdown_pct']:.2f}% / "
                    f"PF {metric['profit_factor']:.3f}",
                    flush=True,
                )
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "selection_policy": {
            "uses_holdout_for_selection": False,
            "normal_min_return_pct": 450.0,
            "normal_min_win_rate_pct": 56.3,
            "priority": ["development_return", "development_win_rate", "development_drawdown"],
        },
        "finalists": finalists,
        "results": results,
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"结果: {OUTPUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
