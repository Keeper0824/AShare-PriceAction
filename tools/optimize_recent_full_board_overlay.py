from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable

import numpy as np


ROOT = Path(__file__).resolve().parents[1]
RESTORE = ROOT / "cache" / "backtest_restore_tmp"
for item in (ROOT, ROOT / "tools", RESTORE):
    if str(item) not in sys.path:
        sys.path.insert(0, str(item))

from backtest_dynamic_strategy_router_2018_2026 import _build_state_timeline  # noqa: E402
from backtest_total_trend_exit_2018_2026 import (  # noqa: E402
    ExitRule,
    load_inputs as load_main_inputs,
    run_variant,
)
from optimize_recent_priority_route_overlays import Candidate, apply as apply_fade  # noqa: E402
from run_full_a_share_strict_controlled_validation import (  # noqa: E402
    load_inputs as load_full_inputs,
)
from validate_dual_confirmation_general_repair import apply as apply_general_guards  # noqa: E402


OUTPUT = ROOT / "reports" / "recent_full_board_overlay_search.json"
INITIAL_CASH = 500_000.0
FINAL_RULE = ExitRule(
    "final_recent_priority",
    breakeven_r=1.12,
    max_chase_pct=3.0,
    hot_return5_pct=24.0,
    warm_chase_pct=2.0,
    warm_return5_pct=20.0,
)


def board(symbol: str) -> str:
    if symbol.startswith(("688", "689")):
        return "star"
    if symbol.startswith(("300", "301")):
        return "chinext"
    return "main"


def _merge_predictions(
    base_rows: list[dict[str, Any]],
    extra_rows: list[dict[str, Any]],
    allowed_boards: set[str],
    allowed_entry_dates: set[str] | None = None,
) -> list[dict[str, Any]]:
    extra_by_date = {str(item.get("trade_date")): item for item in extra_rows}
    merged: list[dict[str, Any]] = []
    for base in base_rows:
        row = dict(base)
        signals = list(base.get("signals") or ())
        extra = extra_by_date.get(str(base.get("trade_date")))
        trade_date = str(base.get("trade_date"))
        if extra and (allowed_entry_dates is None or trade_date in allowed_entry_dates):
            signals.extend(
                signal
                for signal in extra.get("signals") or ()
                if board(str(signal.get("symbol") or "")) in allowed_boards
            )
        row["signals"] = signals
        merged.append(row)
    return merged


def augment_strategy(
    base: dict[str, Any],
    extra: dict[str, Any],
    allowed_boards: Iterable[str],
    quantity_scale: float = 1.0,
    allowed_entry_dates: set[str] | None = None,
    min_date: str = "2018-01-01",
) -> dict[str, Any]:
    """Keep all main-board source orders first, then use new boards as spare candidates.

    Ordering matters in the replay: on a day with many entries, the original
    main-board candidates consume budget/position slots before an added board.
    This is the conservative form of expanding the universe.
    """

    allowed = set(allowed_boards)
    if not allowed:
        return base
    result = dict(base)
    additions: list[dict[str, Any]] = []
    permitted_quantity: dict[str, int] = defaultdict(int)
    for item in extra.get("transactions") or ():
        side = str(item.get("side") or "").upper()
        trading_date = str(item.get("date") or "")
        symbol = str(item.get("symbol") or "")
        if (
            board(symbol) not in allowed
            or trading_date < min_date
            or side not in {"BUY", "SELL"}
        ):
            continue
        if side == "BUY" and (
            allowed_entry_dates is not None and trading_date not in allowed_entry_dates
        ):
            continue
        scaled = dict(item)
        quantity = int(float(item.get("quantity") or 0) * quantity_scale)
        if symbol.startswith(("688", "689")):
            quantity = quantity if quantity >= 200 else 0
        else:
            quantity = int(quantity / 100) * 100
        if side == "SELL":
            quantity = min(quantity, permitted_quantity[symbol])
        if quantity <= 0:
            continue
        scaled["quantity"] = quantity
        additions.append(scaled)
        permitted_quantity[symbol] += quantity if side == "BUY" else -quantity
    result["transactions"] = list(base.get("transactions") or ()) + additions
    if base.get("daily_predictions") is not None:
        result["daily_predictions"] = _merge_predictions(
            list(base.get("daily_predictions") or ()),
            list(extra.get("daily_predictions") or ()),
            allowed,
            allowed_entry_dates,
        )
    return result


def sources_for_variant(
    name: str,
    main_sources: dict[str, dict[str, Any]],
    full_sources: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    sources = dict(main_sources)
    recipes: dict[str, dict[str, tuple[set[str], float]]] = {
        "main_only": {},
        "trend_chinext": {"trend": ({"chinext"}, 1.0)},
        "trend_chinext_q25": {"trend": ({"chinext"}, 0.25)},
        "trend_chinext_q50": {"trend": ({"chinext"}, 0.50)},
        "trend_chinext_q75": {"trend": ({"chinext"}, 0.75)},
        "trend_star": {"trend": ({"star"}, 1.0)},
        "trend_star_q25": {"trend": ({"star"}, 0.25)},
        "trend_star_q50": {"trend": ({"star"}, 0.50)},
        "trend_star_q75": {"trend": ({"star"}, 0.75)},
        "trend_new_boards": {"trend": ({"chinext", "star"}, 1.0)},
        "trend_new_boards_q25": {"trend": ({"chinext", "star"}, 0.25)},
        "trend_new_boards_q50": {"trend": ({"chinext", "star"}, 0.50)},
        "trend_new_boards_q75": {"trend": ({"chinext", "star"}, 0.75)},
        "small_star": {"small": ({"star"}, 1.0)},
        "trend_new_boards_small_star": {
            "trend": ({"chinext", "star"}, 1.0),
            "small": ({"star"}, 1.0),
        },
        "trend_chinext_small_star": {
            "trend": ({"chinext"}, 1.0),
            "small": ({"star"}, 1.0),
        },
        "fast_chinext": {"fast": ({"chinext"}, 1.0)},
        "trend_new_boards_fast_chinext": {
            "trend": ({"chinext", "star"}, 1.0),
            "fast": ({"chinext"}, 1.0),
        },
        "trend_new_boards_fast_chinext_small_star": {
            "trend": ({"chinext", "star"}, 1.0),
            "fast": ({"chinext"}, 1.0),
            "small": ({"star"}, 1.0),
        },
    }
    if name == "full_current":
        return full_sources
    if name == "full_sources_main_router":
        return full_sources
    for strategy, (boards, scale) in recipes[name].items():
        sources[strategy] = augment_strategy(
            main_sources[strategy], full_sources[strategy], boards, scale
        )
    return sources


def compact(result: dict[str, Any]) -> dict[str, Any]:
    realized_by_board: dict[str, float] = defaultdict(float)
    buys_by_board: dict[str, int] = defaultdict(int)
    for item in result.get("transaction_details") or ():
        group = board(str(item.get("symbol") or ""))
        if item.get("side") == "BUY":
            buys_by_board[group] += 1
        elif item.get("side") == "SELL":
            realized_by_board[group] += float(item.get("realized_pnl") or 0.0)
    return {
        "total_return_pct": result["total_return_pct"],
        "win_rate_pct": result["realized_exit_win_rate_pct"],
        "max_drawdown_pct": result["max_drawdown_pct"],
        "profit_factor": result["realized_profit_factor"],
        "average_exposure_pct": result.get("average_exposure_pct"),
        "negative_years": sum(
            float(item["return_pct"]) < 0 for item in result.get("year_breakdown") or ()
        ),
        "buys_by_board": dict(buys_by_board),
        "realized_pnl_by_board": {
            key: round(value, 2) for key, value in realized_by_board.items()
        },
    }


def segment(
    dates: tuple[date, ...],
    weights: np.ndarray,
    start: date,
    end: date,
) -> tuple[tuple[date, ...], np.ndarray]:
    indices = np.asarray(
        [index for index, current in enumerate(dates) if start <= current <= end],
        dtype=int,
    )
    return tuple(dates[index] for index in indices), weights[indices]


def evaluate(
    *,
    market: Any,
    dates: tuple[date, ...],
    sources: dict[str, dict[str, Any]],
    weights: np.ndarray,
    start: date,
    end: date,
    mode: str,
) -> dict[str, Any]:
    run_dates, run_weights = segment(dates, weights, start, end)
    result = run_variant(
        FINAL_RULE,
        market=market,
        dates=run_dates,
        source_results=sources,
        weights=run_weights,
        max_positions=18,
        switch_mode=mode,
        initial_cash=INITIAL_CASH,
    )
    return compact(result)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--short", action="store_true", help="只跑第一轮严格换仓探索")
    args = parser.parse_args()
    full_market, full_dates, full_sources, full_weights, _context = load_full_inputs()
    main_market, main_dates, main_sources, main_weights = load_main_inputs()
    main_state = _build_state_timeline(main_dates, main_sources, market=main_market)
    main_weights, _ = apply_general_guards(main_weights, main_state, 2, 1)
    fade = Candidate("fast_fade", "fast_fade", 4.0, 0.50, -4.0, 1, "cash")
    main_weights, _ = apply_fade(fade, main_weights, main_state)

    variants = (
        "main_only",
        "full_current",
        "full_sources_main_router",
        "trend_chinext",
        "trend_chinext_q25",
        "trend_chinext_q50",
        "trend_chinext_q75",
        "trend_star",
        "trend_star_q25",
        "trend_star_q50",
        "trend_star_q75",
        "trend_new_boards",
        "trend_new_boards_q25",
        "trend_new_boards_q50",
        "trend_new_boards_q75",
        "small_star",
        "trend_new_boards_small_star",
        "trend_chinext_small_star",
        "fast_chinext",
        "trend_new_boards_fast_chinext",
        "trend_new_boards_fast_chinext_small_star",
    )
    windows = {
        "focus_development": (date(2024, 10, 10), date(2025, 9, 30)),
        "recent_holdout": (date(2025, 10, 1), main_dates[-1]),
        "focus_total": (date(2024, 10, 10), main_dates[-1]),
    }
    results: dict[str, Any] = {}
    for variant in variants:
        print(f"探索 {variant}", flush=True)
        sources = sources_for_variant(variant, main_sources, full_sources)
        weights = full_weights[-len(main_dates) :] if variant == "full_current" else main_weights
        if variant == "full_sources_main_router":
            weights = main_weights
        variant_results: dict[str, Any] = {}
        for window, (start, end) in windows.items():
            metric = evaluate(
                market=full_market,
                dates=main_dates,
                sources=sources,
                weights=weights,
                start=start,
                end=end,
                mode="strict",
            )
            variant_results[f"{window}__strict"] = metric
            print(
                f"  {window}: {metric['total_return_pct']:+.2f}% / "
                f"{metric['win_rate_pct']:.2f}% / DD {metric['max_drawdown_pct']:.2f}% / "
                f"PF {metric['profit_factor']:.3f}",
                flush=True,
            )
        results[variant] = variant_results

    # Only variants that first prove themselves on both development and the
    # untouched recent holdout get the more expensive normal/controlled reruns.
    baseline = results["main_only"]
    finalists = ["main_only", "full_current"]
    for variant in variants:
        if variant in finalists:
            continue
        dev = results[variant]["focus_development__strict"]
        holdout = results[variant]["recent_holdout__strict"]
        if (
            dev["total_return_pct"] >= baseline["focus_development__strict"]["total_return_pct"] - 2.0
            and holdout["total_return_pct"] >= baseline["recent_holdout__strict"]["total_return_pct"] - 2.0
            and dev["win_rate_pct"] >= baseline["focus_development__strict"]["win_rate_pct"] - 1.0
            and holdout["win_rate_pct"] >= baseline["recent_holdout__strict"]["win_rate_pct"] - 1.0
        ):
            finalists.append(variant)
    if args.short:
        finalists = finalists[:2]
    print(f"复核候选: {finalists}", flush=True)
    extra_windows = {
        "normal": (date(2018, 1, 1), main_dates[-1]),
        "focus_total": (date(2024, 10, 10), main_dates[-1]),
    }
    for variant in finalists:
        sources = sources_for_variant(variant, main_sources, full_sources)
        weights = full_weights[-len(main_dates) :] if variant == "full_current" else main_weights
        if variant == "full_sources_main_router":
            weights = main_weights
        for window, (start, end) in extra_windows.items():
            for mode in ("strict", "controlled"):
                key = f"{window}__{mode}"
                if key in results[variant]:
                    continue
                metric = evaluate(
                    market=full_market,
                    dates=main_dates,
                    sources=sources,
                    weights=weights,
                    start=start,
                    end=end,
                    mode=mode,
                )
                results[variant][key] = metric
                print(
                    f"  {variant} / {key}: {metric['total_return_pct']:+.2f}% / "
                    f"{metric['win_rate_pct']:.2f}% / DD {metric['max_drawdown_pct']:.2f}% / "
                    f"PF {metric['profit_factor']:.3f}",
                    flush=True,
                )
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "method": {
            "development": "2024-10-10~2025-09-30",
            "holdout": f"2025-10-01~{main_dates[-1]}",
            "main_board_priority": True,
            "new_board_orders_are_spare_candidates": True,
        },
        "finalists": finalists,
        "results": results,
    }
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"结果: {OUTPUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
