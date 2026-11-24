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

from backtest_total_trend_exit_2018_2026 import (  # noqa: E402
    load_inputs as load_main_inputs,
    run_variant,
)
from optimize_recent_full_board_overlay import FINAL_RULE  # noqa: E402
from optimize_recent_priority_route_overlays import Candidate, apply as apply_fade  # noqa: E402
from run_full_a_share_strict_controlled_validation import load_inputs as load_full_inputs  # noqa: E402
from run_optimized_board_overlay_matrix import optimized_sources  # noqa: E402
from validate_dual_confirmation_general_repair import apply as apply_general_guards  # noqa: E402
from backtest_dynamic_strategy_router_2018_2026 import _build_state_timeline  # noqa: E402


OUTPUT = ROOT / "reports" / "capital_capacity_stress_10k_20m.json"
CAPITALS = (
    10_000.0,
    20_000.0,
    30_000.0,
    50_000.0,
    100_000.0,
    200_000.0,
    300_000.0,
    500_000.0,
    1_000_000.0,
    2_000_000.0,
    3_000_000.0,
    5_000_000.0,
    10_000_000.0,
    20_000_000.0,
)


def _segment(
    dates: tuple[date, ...], weights: np.ndarray, start: date, end: date
) -> tuple[tuple[date, ...], np.ndarray]:
    indices = np.asarray(
        [index for index, current in enumerate(dates) if start <= current <= end],
        dtype=int,
    )
    return tuple(dates[index] for index in indices), weights[indices]


def _liquidity_audit(replay: dict[str, Any], market: Any) -> dict[str, Any]:
    order_values: list[float] = []
    daily_amount_ratios: list[float] = []
    missing_amount = 0
    for item in replay.get("transaction_details") or ():
        if item.get("side") != "BUY":
            continue
        value = float(item.get("quantity") or 0) * float(item.get("price") or 0)
        order_values.append(value)
        trading_date = date.fromisoformat(str(item["date"]))
        row = market.date_index.get(trading_date)
        column = market.symbol_index.get(str(item.get("symbol") or ""))
        amount = (
            float(market.amount[row, column])
            if row is not None and column is not None and hasattr(market, "amount")
            else float("nan")
        )
        if np.isfinite(amount) and amount > 0:
            daily_amount_ratios.append(value / amount * 100.0)
        else:
            missing_amount += 1
    values = np.asarray(order_values, dtype=float)
    ratios = np.asarray(daily_amount_ratios, dtype=float)
    return {
        "buy_orders": len(order_values),
        "median_buy_value": round(float(np.median(values)), 2) if values.size else 0.0,
        "p95_buy_value": round(float(np.quantile(values, 0.95)), 2) if values.size else 0.0,
        "max_buy_value": round(float(np.max(values)), 2) if values.size else 0.0,
        "median_buy_to_daily_amount_pct": (
            round(float(np.median(ratios)), 4) if ratios.size else None
        ),
        "p95_buy_to_daily_amount_pct": (
            round(float(np.quantile(ratios, 0.95)), 4) if ratios.size else None
        ),
        "max_buy_to_daily_amount_pct": (
            round(float(np.max(ratios)), 4) if ratios.size else None
        ),
        "orders_over_1pct_daily_amount": int(np.sum(ratios > 1.0)),
        "orders_over_2pct_daily_amount": int(np.sum(ratios > 2.0)),
        "orders_over_5pct_daily_amount": int(np.sum(ratios > 5.0)),
        "missing_daily_amount_orders": missing_amount,
    }


def _execution_audit(replay: dict[str, Any], initial_cash: float) -> dict[str, Any]:
    total_fees = 0.0
    total_turnover = 0.0
    holdings: dict[tuple[str, str], int] = {}
    max_active_positions = 0
    for item in replay.get("transaction_details") or ():
        quantity = int(item.get("quantity") or 0)
        price = float(item.get("price") or 0.0)
        total_fees += float(item.get("fee") or 0.0)
        total_turnover += quantity * price
        key = (str(item.get("strategy") or ""), str(item.get("symbol") or ""))
        if item.get("side") == "BUY":
            holdings[key] = holdings.get(key, 0) + quantity
        elif item.get("side") == "SELL":
            holdings[key] = max(0, holdings.get(key, 0) - quantity)
            if holdings[key] == 0:
                holdings.pop(key, None)
        max_active_positions = max(max_active_positions, len(holdings))
    return {
        "total_fees": round(total_fees, 2),
        "fees_pct_initial_cash": round(total_fees / initial_cash * 100.0, 3),
        "total_turnover": round(total_turnover, 2),
        "turnover_multiple_initial_cash": round(total_turnover / initial_cash, 3),
        "max_active_positions": max_active_positions,
    }


def _compact(
    replay: dict[str, Any], market: Any, initial_cash: float | None = None
) -> dict[str, Any]:
    capital = float(initial_cash or 0.0)
    return {
        "final_equity": replay["final_equity"],
        "total_return_pct": replay["total_return_pct"],
        "annualized_pct": replay.get("annualized_pct"),
        "win_rate_pct": replay["realized_exit_win_rate_pct"],
        "max_drawdown_pct": replay["max_drawdown_pct"],
        "profit_factor": replay["realized_profit_factor"],
        "average_exposure_pct": replay.get("average_exposure_pct"),
        "transactions": replay.get("transactions"),
        "realized_sell_batches": replay.get("realized_sell_batches"),
        "skipped_buys": replay.get("skipped_buys"),
        "strict_entry_blocked_days": replay.get("strict_entry_blocked_days"),
        "negative_years": sum(
            float(item["return_pct"]) < 0 for item in replay.get("year_breakdown") or ()
        ),
        "liquidity": _liquidity_audit(replay, market),
        "execution": _execution_audit(replay, capital) if capital > 0 else {},
    }


def main() -> int:
    full_market, full_dates, full_sources, _full_weights, full_context = load_full_inputs()
    main_market, dates, main_sources, main_weights = load_main_inputs()
    main_state = _build_state_timeline(dates, main_sources, market=main_market)
    main_weights, _ = apply_general_guards(main_weights, main_state, 2, 1)
    fade = Candidate("fast_fade", "fast_fade", 4.0, 0.50, -4.0, 1, "cash")
    main_weights, _ = apply_fade(fade, main_weights, main_state)
    all_sources, permitted_dates = optimized_sources(
        main_sources,
        full_sources,
        dates,
        main_state,
        full_context["state"],
        full_offset=len(full_dates) - len(dates),
        min_date="2018-01-01",
    )

    configurations = {
        "main_board": (main_market, main_sources),
        "optimized_all_boards": (full_market, all_sources),
    }
    periods = {
        "normal_2018_now": (date(2018, 1, 1), dates[-1]),
        "focus_2024_10_10_now": (date(2024, 10, 10), dates[-1]),
    }
    results: dict[str, Any] = {}
    for configuration, (market, sources) in configurations.items():
        results[configuration] = {}
        for period, (start, end) in periods.items():
            run_dates, run_weights = _segment(dates, main_weights, start, end)
            results[configuration][period] = {}
            for mode in ("strict", "controlled"):
                by_capital: dict[str, Any] = {}
                for capital in CAPITALS:
                    print(
                        f"回放 {configuration}/{period}/{mode}/资金{capital / 10_000:g}万",
                        flush=True,
                    )
                    replay = run_variant(
                        FINAL_RULE,
                        market=market,
                        dates=run_dates,
                        source_results=sources,
                        weights=run_weights,
                        max_positions=18,
                        switch_mode=mode,
                        initial_cash=capital,
                    )
                    metric = _compact(replay, market, capital)
                    by_capital[str(int(capital))] = metric
                    print(
                        f"  收益{metric['total_return_pct']:+.2f}% 胜率{metric['win_rate_pct']:.2f}% "
                        f"回撤{metric['max_drawdown_pct']:.2f}% PF{metric['profit_factor']:.3f} "
                        f"成交{metric['liquidity']['buy_orders']}笔",
                        flush=True,
                    )
                results[configuration][period][mode] = by_capital

    # Stability is measured against the platform's 500k reference. This is a
    # diagnostic label, not another optimized rule.
    stability: dict[str, Any] = {}
    for configuration, period_payload in results.items():
        stability[configuration] = {}
        for period, mode_payload in period_payload.items():
            stability[configuration][period] = {}
            for mode, by_capital in mode_payload.items():
                reference = by_capital["500000"]
                rows = []
                for capital in CAPITALS:
                    metric = by_capital[str(int(capital))]
                    rows.append(
                        {
                            "capital": capital,
                            "return_delta_vs_500k_pct_points": round(
                                metric["total_return_pct"]
                                - reference["total_return_pct"],
                                4,
                            ),
                            "win_rate_delta_vs_500k_pct_points": round(
                                metric["win_rate_pct"] - reference["win_rate_pct"],
                                4,
                            ),
                            "drawdown_delta_vs_500k_pct_points": round(
                                metric["max_drawdown_pct"]
                                - reference["max_drawdown_pct"],
                                4,
                            ),
                        }
                    )
                stability[configuration][period][mode] = rows

    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "data_end": dates[-1].isoformat(),
        "capital_levels": CAPITALS,
        "max_positions": 18,
        "new_board_permitted_days": len(permitted_dates),
        "results": results,
        "stability_vs_500k": stability,
        "limitations": [
            "回测包含最小5元佣金、印花税、100股整手与科创板200股最低申报。",
            "流动性审计使用买单金额/当日成交额，但成交模型未模拟订单本身造成的冲击成本。",
            "行情截止2026-08-07；新增板TP1后的14:45 MA5退出仍使用日收盘近似。",
        ],
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"结果: {OUTPUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
