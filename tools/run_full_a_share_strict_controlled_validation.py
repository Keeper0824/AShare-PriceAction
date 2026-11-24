from __future__ import annotations

import json
import pickle
import sys
from collections import Counter, defaultdict
from dataclasses import asdict
from datetime import date, datetime
from pathlib import Path
from typing import Any

import numpy as np


ROOT = Path(__file__).resolve().parents[1]
RESTORE = ROOT / "cache" / "backtest_restore_tmp"
for item in (ROOT, RESTORE):
    if str(item) not in sys.path:
        sys.path.insert(0, str(item))

from backtest_alternative_strategies_2018_2026 import build_market_timeline  # noqa: E402
from backtest_depressed_range_box_overlay_2018_2026 import (  # noqa: E402
    BoxOverlayParams,
    _overlay_weights,
)
from backtest_dynamic_strategy_router_2018_2026 import (  # noqa: E402
    KEYS,
    _build_state_timeline,
)
from backtest_hierarchical_single_strategy_router_2018_2026 import (  # noqa: E402
    HierVariant,
    route_weights,
)
from backtest_total_trend_exit_2018_2026 import (  # noqa: E402
    ExitRule,
    load_inputs as load_current_main_inputs,
    run_variant,
)
from attribute_old_market_losses_2013_2017 import load_old  # noqa: E402
from optimize_recent_priority_route_overlays import Candidate, apply as apply_fade  # noqa: E402
from validate_dual_confirmation_general_repair import apply as apply_general_guards  # noqa: E402


DENSE = ROOT / "cache/full_a_share_backtest/full_a_share_dense_market_2012_2026.pkl"
SOURCES = {
    "trend": ROOT / "cache/full_a_share_backtest/source_results/trend/full_winner/result.json",
    "fast": ROOT / "cache/full_a_share_backtest/source_results/fast_range/runs/fast_breakout/result.json",
    "range": ROOT / "cache/full_a_share_backtest/source_results/fast_range/runs/range_rotation/result.json",
    "small": ROOT / "cache/full_a_share_backtest/source_results/small/result.json",
    "crowd": ROOT / "cache/full_a_share_backtest/source_results/crowd/result.json",
    "box": ROOT / "cache/full_a_share_backtest/source_results/box/result.json",
}
INTEGRATION = (
    RESTORE
    / "reports/experiments/hierarchical_single_strategy_router_2018_2026/strict_single_audit/"
    "six_strategy_box_integration/result.json"
)
GATE = (
    RESTORE
    / "reports/experiments/hierarchical_single_strategy_router_2018_2026/strict_single_audit/"
    "six_strategy_box_integration/depressed_range_cash_gate/final_audit.json"
)
OUTPUT = ROOT / "reports/full_a_share_strict_controlled_validation_2013_2026.json"
DETAIL_DIR = ROOT / "reports/full_a_share_strict_controlled_details"
INITIAL_CASH = 500_000.0


def board(symbol: str) -> str:
    if symbol.startswith(("688", "689")):
        return "科创板"
    if symbol.startswith(("300", "301")):
        return "创业板"
    return "沪深主板"


def load_inputs() -> tuple[Any, tuple[date, ...], dict[str, dict[str, Any]], np.ndarray, Any]:
    with DENSE.open("rb") as handle:
        payload = pickle.load(handle)
    market = payload.get("market") if isinstance(payload, dict) else payload
    sources = {
        key: json.loads(path.read_text(encoding="utf-8")) for key, path in SOURCES.items()
    }
    reference_curve = sources["trend"]["equity_curve"]
    dates = tuple(date.fromisoformat(str(item["date"])[:10]) for item in reference_curve)
    for key, result in sources.items():
        current = tuple(
            date.fromisoformat(str(item["date"])[:10]) for item in result["equity_curve"]
        )
        if current != dates:
            raise AssertionError(f"{key} 的逐日结果未与趋势源对齐")

    integration = json.loads(INTEGRATION.read_text(encoding="utf-8"))
    variant = HierVariant(**integration["reference"]["variant_parameters"])
    state = _build_state_timeline(dates, sources, market=market)
    timeline = build_market_timeline(market)
    base_weights, _switches, base_reasons = route_weights(variant, state, timeline)
    gate_payload = json.loads(GATE.read_text(encoding="utf-8"))
    params = BoxOverlayParams(**gate_payload["gate_parameters"])
    weights, _reasons, _switches, _days = _overlay_weights(
        params,
        dates=dates,
        base_weights=base_weights,
        base_reasons=base_reasons,
        state=state,
        market_timeline=timeline,
        market=market,
    )
    # Frozen production rule: the weak-range box signal is a cash gate.
    cash_rows = weights[:, KEYS.index("box")] > 1e-9
    weights[cash_rows] = 0.0
    weights, guard_counts = apply_general_guards(weights, state, 2, 1)
    fade = Candidate("fast_fade", "fast_fade", 4.0, 0.50, -4.0, 1, "cash")
    weights, fade_counts = apply_fade(fade, weights, state)
    audits = {"dual_guard": guard_counts, "fast_fade": fade_counts}
    return market, dates, sources, weights, {"state": state, "audits": audits}


def attribution(replay: dict[str, Any]) -> dict[str, Any]:
    buy_counts: Counter[str] = Counter()
    buy_value: defaultdict[str, float] = defaultdict(float)
    realized: defaultdict[str, float] = defaultdict(float)
    realized_batches: Counter[str] = Counter()
    strategy_realized: defaultdict[str, float] = defaultdict(float)
    for item in replay.get("transaction_details") or []:
        symbol = str(item.get("symbol") or "")
        group = board(symbol)
        if item.get("side") == "BUY":
            buy_counts[group] += 1
            buy_value[group] += float(item.get("quantity") or 0) * float(item.get("price") or 0)
        elif item.get("side") == "SELL":
            pnl = float(item.get("realized_pnl") or 0)
            realized[group] += pnl
            realized_batches[group] += 1
            strategy_realized[str(item.get("strategy") or "unknown")] += pnl
    return {
        "by_board": {
            group: {
                "buy_orders": buy_counts[group],
                "buy_value": round(buy_value[group], 2),
                "sell_batches": realized_batches[group],
                "realized_pnl": round(realized[group], 2),
            }
            for group in ("沪深主板", "创业板", "科创板")
        },
        "realized_pnl_by_strategy": {
            key: round(value, 2)
            for key, value in sorted(strategy_realized.items(), key=lambda item: item[1], reverse=True)
        },
    }


def compact(replay: dict[str, Any]) -> dict[str, Any]:
    keys = (
        "final_equity",
        "total_return_pct",
        "annualized_pct",
        "max_drawdown_pct",
        "sharpe",
        "realized_exit_win_rate_pct",
        "realized_profit_factor",
        "transactions",
        "realized_sell_batches",
        "forced_sells",
        "strict_entry_blocked_days",
        "skipped_buys",
        "average_exposure_pct",
    )
    output = {key: replay.get(key) for key in keys}
    output["negative_years"] = sum(
        float(item["return_pct"]) < 0 for item in replay.get("year_breakdown") or []
    )
    output["year_breakdown"] = replay.get("year_breakdown") or []
    output["attribution"] = attribution(replay)
    return output


def save_detail(name: str, replay: dict[str, Any]) -> None:
    DETAIL_DIR.mkdir(parents=True, exist_ok=True)
    (DETAIL_DIR / f"{name}.json").write_text(
        json.dumps(replay, ensure_ascii=False, separators=(",", ":")), encoding="utf-8"
    )


def main() -> int:
    market, dates, sources, weights, context = load_inputs()
    rule = ExitRule(
        "final_recent_priority",
        breakeven_r=1.12,
        max_chase_pct=3.0,
        hot_return5_pct=24.0,
        warm_chase_pct=2.0,
        warm_return5_pct=20.0,
    )
    periods = {
        "正常回测_2018至今": (date(2018, 1, 1), dates[-1]),
        "重点区间_2024_10_10至今": (date(2024, 10, 10), dates[-1]),
        "压力测试_2013_2017": (date(2013, 1, 1), date(2017, 12, 31)),
    }
    results: dict[str, Any] = {}
    for period_name, (start, end) in periods.items():
        indices = np.asarray(
            [i for i, value in enumerate(dates) if start <= value <= end], dtype=int
        )
        segment_dates = tuple(dates[i] for i in indices)
        for label, mode in (("严格换仓", "strict"), ("受控边退边换", "controlled")):
            print(f"回放 {period_name} / {label}：{segment_dates[0]}~{segment_dates[-1]}", flush=True)
            replay = run_variant(
                rule,
                market=market,
                dates=segment_dates,
                source_results=sources,
                weights=weights[indices],
                max_positions=18,
                switch_mode=mode,
                initial_cash=INITIAL_CASH,
            )
            key = f"{period_name}__{label}"
            results[key] = compact(replay)
            save_detail(key, replay)
            print(
                f"  收益={replay['total_return_pct']:+.2f}% 胜率={replay['realized_exit_win_rate_pct']:.2f}% "
                f"回撤={replay['max_drawdown_pct']:.2f}% PF={replay['realized_profit_factor']:.3f}",
                flush=True,
            )

    # Same-cash main-board reference.  This prevents minimum commission from
    # making the comparison subtly inconsistent with the 500k all-board run.
    modern_main_market, modern_main_dates, modern_main_sources, modern_main_weights = (
        load_current_main_inputs()
    )
    modern_main_state = _build_state_timeline(
        modern_main_dates, modern_main_sources, market=modern_main_market
    )
    modern_main_weights, _modern_guard_counts = apply_general_guards(
        modern_main_weights, modern_main_state, 2, 1
    )
    main_fade = Candidate("fast_fade", "fast_fade", 4.0, 0.50, -4.0, 1, "cash")
    modern_main_weights, _modern_fade_counts = apply_fade(
        main_fade, modern_main_weights, modern_main_state
    )
    old_main_market, old_main_dates, old_main_sources, old_main_state, _timeline, old_main_weights = load_old()
    old_main_weights, _old_guard_counts = apply_general_guards(
        old_main_weights, old_main_state, 2, 1
    )
    old_main_weights, _old_fade_counts = apply_fade(
        main_fade, old_main_weights, old_main_state
    )
    main_results: dict[str, Any] = {}
    for period_name, (start, end) in periods.items():
        if end.year <= 2017:
            main_market, main_dates, main_sources, main_weights = (
                old_main_market,
                old_main_dates,
                old_main_sources,
                old_main_weights,
            )
        else:
            main_market, main_dates, main_sources, main_weights = (
                modern_main_market,
                modern_main_dates,
                modern_main_sources,
                modern_main_weights,
            )
        indices = np.asarray(
            [i for i, value in enumerate(main_dates) if start <= value <= end],
            dtype=int,
        )
        segment_dates = tuple(main_dates[i] for i in indices)
        for label, mode in (("严格换仓", "strict"), ("受控边退边换", "controlled")):
            replay = run_variant(
                rule,
                market=main_market,
                dates=segment_dates,
                source_results=main_sources,
                weights=main_weights[indices],
                max_positions=18,
                switch_mode=mode,
                initial_cash=INITIAL_CASH,
            )
            key = f"{period_name}__{label}"
            main_results[key] = compact(replay)
            print(
                f"主板参考 {period_name} / {label}："
                f"收益={replay['total_return_pct']:+.2f}% "
                f"胜率={replay['realized_exit_win_rate_pct']:.2f}% "
                f"回撤={replay['max_drawdown_pct']:.2f}% "
                f"PF={replay['realized_profit_factor']:.3f}",
                flush=True,
            )

    active_routes = Counter()
    for row in weights:
        active = np.flatnonzero(row > 1e-9)
        active_routes[KEYS[int(active[0])] if len(active) else "cash"] += 1
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "data_period": {"start": dates[0].isoformat(), "end": dates[-1].isoformat()},
        "initial_cash": INITIAL_CASH,
        "max_positions": 18,
        "universe": {
            "symbols": len(market.symbols),
            "main": sum(board(str(symbol)) == "沪深主板" for symbol in market.symbols),
            "chinext": sum(board(str(symbol)) == "创业板" for symbol in market.symbols),
            "star": sum(board(str(symbol)) == "科创板" for symbol in market.symbols),
        },
        "rule": asdict(rule),
        "route_days": dict(active_routes),
        "guard_audits": context["audits"],
        "results": results,
        "mainboard_same_cash_reference": main_results,
        "limitations": [
            "股票池取当前仍可识别的A股，压力区间存在幸存者偏差。",
            "创业板在2020-08-24前按10%、此后按20%涨跌停模拟；科创板按20%，买单执行200股最低申报。",
            "新增板块缺少历史15分钟缓存时，TP1后的14:45 MA5退出用当日收盘近似。",
            "行情截止2026-08-07，不含之后交易日。",
        ],
    }
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"结果：{OUTPUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
