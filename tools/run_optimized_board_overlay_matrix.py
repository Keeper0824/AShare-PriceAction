from __future__ import annotations

import json
import sys
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path
from typing import Any

import numpy as np


ROOT = Path(__file__).resolve().parents[1]
RESTORE = ROOT / "cache" / "backtest_restore_tmp"
for item in (ROOT, ROOT / "tools", RESTORE):
    if str(item) not in sys.path:
        sys.path.insert(0, str(item))

from attribute_old_market_losses_2013_2017 import load_old  # noqa: E402
from backtest_dynamic_strategy_router_2018_2026 import _build_state_timeline  # noqa: E402
from backtest_total_trend_exit_2018_2026 import (  # noqa: E402
    load_inputs as load_main_inputs,
    run_variant,
)
from optimize_recent_full_board_overlay import (  # noqa: E402
    FINAL_RULE,
    INITIAL_CASH,
    augment_strategy,
    board,
)
from optimize_recent_priority_route_overlays import Candidate, apply as apply_fade  # noqa: E402
from run_full_a_share_strict_controlled_validation import load_inputs as load_full_inputs  # noqa: E402
from search_recent_board_breadth_gate import allowed_dates  # noqa: E402
from validate_dual_confirmation_general_repair import apply as apply_general_guards  # noqa: E402


OUTPUT = ROOT / "reports" / "optimized_board_overlay_matrix.json"
DETAIL_DIR = ROOT / "reports" / "optimized_board_overlay_details"


def finalized_weights(
    market: Any,
    dates: tuple[date, ...],
    sources: dict[str, dict[str, Any]],
    weights: np.ndarray,
) -> tuple[np.ndarray, Any]:
    state = _build_state_timeline(dates, sources, market=market)
    output, _ = apply_general_guards(weights, state, 2, 1)
    fade = Candidate("fast_fade", "fast_fade", 4.0, 0.50, -4.0, 1, "cash")
    output, _ = apply_fade(fade, output, state)
    return output, state


def optimized_sources(
    main_sources: dict[str, dict[str, Any]],
    full_sources: dict[str, dict[str, Any]],
    dates: tuple[date, ...],
    main_state: Any,
    full_state: Any,
    *,
    full_offset: int,
    min_date: str,
) -> tuple[dict[str, dict[str, Any]], set[str]]:
    permitted = allowed_dates(
        dates,
        main_state,
        full_state,
        full_offset,
        minimum_main_breadth=0.30,
        minimum_breadth_delta=0.0,
    )
    sources = dict(main_sources)
    sources["trend"] = augment_strategy(
        main_sources["trend"],
        full_sources["trend"],
        {"chinext", "star"},
        0.25,
        permitted,
        min_date=min_date,
    )
    return sources, permitted


def metrics(replay: dict[str, Any]) -> dict[str, Any]:
    board_buys: defaultdict[str, int] = defaultdict(int)
    board_pnl: defaultdict[str, float] = defaultdict(float)
    strategy_board_pnl: defaultdict[str, float] = defaultdict(float)
    for item in replay.get("transaction_details") or ():
        group = board(str(item.get("symbol") or ""))
        if item.get("side") == "BUY":
            board_buys[group] += 1
        elif item.get("side") == "SELL":
            pnl = float(item.get("realized_pnl") or 0.0)
            board_pnl[group] += pnl
            strategy_board_pnl[f"{item.get('strategy')}__{group}"] += pnl
    return {
        "total_return_pct": replay["total_return_pct"],
        "win_rate_pct": replay["realized_exit_win_rate_pct"],
        "max_drawdown_pct": replay["max_drawdown_pct"],
        "profit_factor": replay["realized_profit_factor"],
        "annualized_pct": replay.get("annualized_pct"),
        "average_exposure_pct": replay.get("average_exposure_pct"),
        "negative_years": sum(
            float(item["return_pct"]) < 0 for item in replay.get("year_breakdown") or ()
        ),
        "transactions": replay.get("transactions"),
        "year_breakdown": replay.get("year_breakdown") or [],
        "board_buy_orders": dict(board_buys),
        "realized_pnl_by_board": {
            key: round(value, 2) for key, value in board_pnl.items()
        },
        "realized_pnl_by_strategy_board": {
            key: round(value, 2) for key, value in strategy_board_pnl.items()
        },
    }


def replay_period(
    *,
    name: str,
    market: Any,
    dates: tuple[date, ...],
    sources: dict[str, dict[str, Any]],
    weights: np.ndarray,
    start: date,
    end: date,
    mode: str,
) -> dict[str, Any]:
    indices = np.asarray(
        [index for index, current in enumerate(dates) if start <= current <= end],
        dtype=int,
    )
    run_dates = tuple(dates[index] for index in indices)
    replay = run_variant(
        FINAL_RULE,
        market=market,
        dates=run_dates,
        source_results=sources,
        weights=weights[indices],
        max_positions=18,
        switch_mode=mode,
        initial_cash=INITIAL_CASH,
    )
    DETAIL_DIR.mkdir(parents=True, exist_ok=True)
    (DETAIL_DIR / f"{name}.json").write_text(
        json.dumps(replay, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    return metrics(replay)


def main() -> int:
    full_market, full_dates, full_sources, full_weights, full_context = load_full_inputs()
    modern_market, modern_dates, modern_sources, modern_weights = load_main_inputs()
    modern_weights, modern_state = finalized_weights(
        modern_market, modern_dates, modern_sources, modern_weights
    )
    old_market, old_dates, old_sources, old_state, _timeline, old_weights = load_old()
    old_weights, old_state = finalized_weights(old_market, old_dates, old_sources, old_weights)

    modern_optimized_sources, modern_permitted = optimized_sources(
        modern_sources,
        full_sources,
        modern_dates,
        modern_state,
        full_context["state"],
        full_offset=len(full_dates) - len(modern_dates),
        min_date="2018-01-01",
    )
    old_optimized_sources, old_permitted = optimized_sources(
        old_sources,
        full_sources,
        old_dates,
        old_state,
        full_context["state"],
        full_offset=len(full_dates) - len(old_dates),
        min_date="2013-01-01",
    )
    periods = {
        "focus_2024_10_10_now": (date(2024, 10, 10), modern_dates[-1]),
        "normal_2018_now": (date(2018, 1, 1), modern_dates[-1]),
        "stress_2013_2017": (date(2013, 1, 1), date(2017, 12, 31)),
    }
    configurations = {
        "current_main": {
            "modern": (modern_market, modern_dates, modern_sources, modern_weights),
            "old": (old_market, old_dates, old_sources, old_weights),
        },
        # Main-board mode is intentionally unchanged by the optimization.
        "optimized_main": {
            "modern": (modern_market, modern_dates, modern_sources, modern_weights),
            "old": (old_market, old_dates, old_sources, old_weights),
        },
        "current_all_boards": {
            "modern": (full_market, full_dates, full_sources, full_weights),
            "old": (full_market, full_dates, full_sources, full_weights),
        },
        "optimized_all_boards": {
            "modern": (
                full_market,
                modern_dates,
                modern_optimized_sources,
                modern_weights,
            ),
            "old": (full_market, old_dates, old_optimized_sources, old_weights),
        },
    }
    results: dict[str, Any] = {}
    for configuration, payload in configurations.items():
        results[configuration] = {}
        for period, (start, end) in periods.items():
            source_key = "old" if period.startswith("stress") else "modern"
            market, dates, sources, weights = payload[source_key]
            for mode in ("strict", "controlled"):
                print(f"回放 {configuration}/{period}/{mode}", flush=True)
                result = replay_period(
                    name=f"{configuration}__{period}__{mode}",
                    market=market,
                    dates=dates,
                    sources=sources,
                    weights=weights,
                    start=start,
                    end=end,
                    mode=mode,
                )
                results[configuration][f"{period}__{mode}"] = result
                print(
                    f"  收益 {result['total_return_pct']:+.2f}% / 胜率 {result['win_rate_pct']:.2f}% / "
                    f"回撤 {result['max_drawdown_pct']:.2f}% / PF {result['profit_factor']:.3f}",
                    flush=True,
                )
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "data_end": modern_dates[-1].isoformat(),
        "initial_cash": INITIAL_CASH,
        "max_positions": 18,
        "optimized_rule": {
            "main_router_and_main_candidates_unchanged": True,
            "new_boards": ["chinext", "star"],
            "allowed_strategy": "trend_pullback",
            "main_candidates_first": True,
            "new_board_position_scale": 0.25,
            "t_minus_1_main_breadth_min": 0.30,
            "t_minus_1_full_minus_main_breadth_min": 0.0,
            "modern_permitted_days": len(modern_permitted),
            "stress_permitted_days": len(old_permitted),
        },
        "results": results,
        "limitations": [
            "2025-10-01之后为留出区间，未参与门槛选择。",
            "压力区间使用当前仍可识别股票池，存在幸存者偏差，仅用于压力测试。",
            "新增板缺少历史15分钟缓存，TP1后的14:45 MA5退出仍使用日收盘近似。",
            "行情截止2026-08-07。",
        ],
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"结果: {OUTPUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
