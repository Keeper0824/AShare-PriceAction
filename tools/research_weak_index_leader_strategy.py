from __future__ import annotations

import json
import math
import sys
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime
from pathlib import Path
from typing import Any

import numpy as np


ROOT = Path(__file__).resolve().parents[1]
RESTORE = ROOT / "cache" / "backtest_restore_tmp"
for item in (ROOT, ROOT / "tools", RESTORE):
    if str(item) not in sys.path:
        sys.path.insert(0, str(item))

from backtest_total_trend_exit_2018_2026 import load_inputs, run_variant  # noqa: E402
from optimize_activity_position_tilts import ActivityFeatures, finalized_weights, metrics  # noqa: E402
from optimize_recent_full_board_overlay import FINAL_RULE, INITIAL_CASH  # noqa: E402
from research_return_expansion_all_directions import activity_fraction  # noqa: E402


OUTPUT = ROOT / "reports" / "weak_index_leader_strategy_search.json"
REPORT = ROOT / "docs" / "弱指数逆势行业龙头低仓位策略测试_2026-08-20.md"
KEYS = ("trend", "range", "fast", "crowd", "small", "box")


@dataclass(frozen=True)
class Variant:
    name: str
    exposure: float
    slots: int
    minimum_return20: float
    minimum_relative20: float
    minimum_breadth20: float
    minimum_market_return20: float = -0.10
    require_ma20_above_ma60: bool = True
    exit_ma: int = 10
    stop_pct: float = 0.08
    max_hold_days: int = 20


@dataclass
class Held:
    column: int
    quantity: int
    entry_row: int
    entry_price: float


def _matrix(value: Any, shape: tuple[int, int], dtype: Any) -> np.ndarray:
    array = np.asarray(value, dtype=dtype)
    return np.broadcast_to(array, shape) if array.ndim == 1 else array


def _moving_average(close: np.ndarray, row: int, window: int) -> np.ndarray:
    start = max(0, row - window + 1)
    with np.errstate(all="ignore"):
        return np.nanmean(close[start : row + 1], axis=0)


def build_candidate_cache(
    market: Any,
    dates: tuple[date, ...],
    weights: np.ndarray,
    activity: ActivityFeatures,
) -> dict[int, dict[str, Any]]:
    close = np.asarray(market.close, dtype=float)
    amount = np.asarray(market.amount, dtype=float)
    cap = np.asarray(market.cap, dtype=float)
    st = _matrix(market.is_st, close.shape, bool)
    status = _matrix(market.trade_status, close.shape, float)
    symbols = np.asarray([str(item) for item in market.symbols], dtype=object)
    main_board = np.asarray(
        [item.startswith(("000", "001", "002", "003", "600", "601", "603", "605")) for item in symbols],
        dtype=bool,
    )
    cache: dict[int, dict[str, Any]] = {}
    for index, trading_date in enumerate(dates):
        if float(np.sum(weights[index])) > 1e-9:
            continue
        row = int(market.date_index[trading_date]) - 1
        execution_row = row + 1
        if row < 60 or execution_row >= close.shape[0]:
            continue
        current = close[row]
        prior20 = close[row - 20]
        prior5 = close[row - 5]
        ret20 = np.divide(current, prior20, out=np.full_like(current, np.nan), where=prior20 > 0) - 1.0
        ret5 = np.divide(current, prior5, out=np.full_like(current, np.nan), where=prior5 > 0) - 1.0
        ma20 = _moving_average(close, row, 20)
        ma60 = _moving_average(close, row, 60)
        amount20 = np.nanmean(amount[row - 19 : row + 1], axis=0)
        amount_ratio = np.divide(amount[row], amount20, out=np.zeros_like(amount20), where=amount20 > 0)
        high60 = np.nanmax(close[row - 59 : row + 1], axis=0)
        valid = (
            main_board
            & np.isfinite(current)
            & (current > 0)
            & np.isfinite(ret20)
            & np.isfinite(ma20)
            & np.isfinite(ma60)
            & (status[row] > 0)
            & (~st[row])
            & np.isfinite(amount[row])
            & (amount[row] >= 50_000_000.0)
            & np.isfinite(cap[row])
            & (cap[row] >= 1_000_000_000.0)
            & np.isfinite(market.open[execution_row])
            & (np.asarray(market.open[execution_row], dtype=float) > 0)
        )
        market_valid = valid & np.isfinite(ret20)
        if not np.any(market_valid):
            continue
        median20 = float(np.nanmedian(ret20[market_valid]))
        breadth20 = float(np.mean((current[market_valid] > ma20[market_valid]).astype(float)))
        relative20 = ret20 - median20
        activity_row = activity.rows[trading_date]
        annual = activity.limit_counts[252][activity_row]
        recent = activity.limit_counts[22][activity_row]
        heat = activity.heat_rank[activity_row]
        vote2 = (
            (annual >= 6).astype(np.int8)
            + (recent >= 1).astype(np.int8)
            + (heat <= 400).astype(np.int8)
        ) >= 2
        candidate = (
            valid
            & vote2
            & (current > ma20)
            & (ret20 >= 0.08)
            & (relative20 >= 0.08)
            & (ret5 <= 0.30)
            & (amount_ratio <= 8.0)
            & (current >= high60 * 0.85)
        )
        columns = np.flatnonzero(candidate)
        if columns.size:
            heat_score = np.maximum(0.0, 1.0 - heat.astype(float) / 800.0)
            score = (
                45.0 * relative20
                + 20.0 * ret20
                + 0.20 * np.minimum(1.0, annual.astype(float) / 10.0)
                + 0.15 * np.minimum(1.0, recent.astype(float) / 2.0)
                + 0.20 * heat_score
            )
            columns = columns[np.argsort(score[columns], kind="stable")[::-1]]
        cache[index] = {
            "row": row,
            "median_return20": median20,
            "breadth20": breadth20,
            "ret20": ret20,
            "relative20": relative20,
            "ma20": ma20,
            "ma60": ma60,
            "ranked_columns": columns.tolist(),
        }
    return cache


def make_source_and_weights(
    variant: Variant,
    *,
    market: Any,
    dates: tuple[date, ...],
    base_weights: np.ndarray,
    cache: dict[int, dict[str, Any]],
) -> tuple[dict[str, Any], np.ndarray, dict[str, int]]:
    close = np.asarray(market.close, dtype=float)
    output_weights = base_weights.copy()
    output_weights[:, KEYS.index("box")] = 0.0
    transactions: list[dict[str, Any]] = []
    held: dict[str, Held] = {}
    active_days = 0
    signal_days = 0
    buy_count = 0

    def sell(symbol: str, price: float, trading_date: date, reason: str) -> None:
        nonlocal held
        position = held.pop(symbol)
        transactions.append(
            {
                "date": trading_date.isoformat(),
                "strategy": "box",
                "symbol": symbol,
                "name": str(market.names[position.column]),
                "side": "SELL",
                "quantity": position.quantity,
                "price": round(float(price) * 0.9995, 6),
                "reason": reason,
            }
        )

    for index, trading_date in enumerate(dates):
        item = cache.get(index)
        row = int(market.date_index[trading_date])
        ranked: list[int] = []
        route_active = False
        if item is not None:
            ranked = [
                column
                for column in item["ranked_columns"]
                if float(item["ret20"][column]) >= variant.minimum_return20
                and float(item["relative20"][column]) >= variant.minimum_relative20
                and (
                    not variant.require_ma20_above_ma60
                    or float(item["ma20"][column]) > float(item["ma60"][column])
                )
            ]
            route_active = bool(
                ranked
                and float(item["breadth20"]) >= variant.minimum_breadth20
                and float(item["median_return20"]) >= variant.minimum_market_return20
            )
        if route_active:
            output_weights[index] = 0.0
            output_weights[index, KEYS.index("box")] = variant.exposure
            active_days += 1
            signal_days += 1

        for symbol, position in list(held.items()):
            if position.entry_row >= row:
                continue
            day_open = float(market.open[row, position.column])
            day_low = float(market.low[row, position.column])
            if not np.isfinite(day_open) or day_open <= 0:
                continue
            if not route_active:
                sell(symbol, day_open, trading_date, "弱势领涨路由关闭")
                continue
            stop = position.entry_price * (1.0 - variant.stop_pct)
            if np.isfinite(day_low) and day_low <= stop:
                sell(symbol, min(day_open, stop), trading_date, "逆势领涨硬止损")
                continue
            decision_row = row - 1
            ma_start = max(0, decision_row - variant.exit_ma + 1)
            exit_ma = float(np.nanmean(close[ma_start : decision_row + 1, position.column]))
            prior_close = float(close[decision_row, position.column])
            if prior_close < exit_ma:
                sell(symbol, day_open, trading_date, f"前日跌破{variant.exit_ma}日均价")
            elif row - position.entry_row >= variant.max_hold_days:
                sell(symbol, day_open, trading_date, "逆势领涨到期退出")

        if not route_active:
            continue
        for column in ranked:
            if len(held) >= variant.slots:
                break
            symbol = str(market.symbols[column])
            if symbol in held:
                continue
            day_open = float(market.open[row, column])
            prior_close = float(close[row - 1, column])
            if not np.isfinite(day_open) or day_open <= 0 or not np.isfinite(prior_close) or prior_close <= 0:
                continue
            if day_open > prior_close * 1.03:
                continue
            target_value = INITIAL_CASH / max(1, variant.slots)
            quantity = int(target_value / (day_open * 1.0005) / 100) * 100
            if quantity < 100:
                continue
            buy_price = day_open * 1.0005
            held[symbol] = Held(column, quantity, row, buy_price)
            transactions.append(
                {
                    "date": trading_date.isoformat(),
                    "strategy": "box",
                    "symbol": symbol,
                    "name": str(market.names[column]),
                    "side": "BUY",
                    "quantity": quantity,
                    "price": round(buy_price, 6),
                    "reason": "弱指数中的逆势活跃龙头",
                }
            )
            buy_count += 1

    curve = [
        {
            "date": trading_date.isoformat(),
            "cash": INITIAL_CASH,
            "market_value": 0.0,
            "equity": INITIAL_CASH,
            "positions": 0,
            "exposure_pct": 0.0,
        }
        for trading_date in dates
    ]
    source = {"transactions": transactions, "equity_curve": curve, "daily_predictions": []}
    audit = {"active_days": active_days, "signal_days": signal_days, "source_buys": buy_count}
    return source, output_weights, audit


def _train_key(item: dict[str, Any]) -> tuple[float, float, float, float]:
    value = item["metrics"]["train"]
    return (
        float(value["return_pct"]),
        float(value["win_rate_pct"]),
        -float(value["max_drawdown_pct"]),
        float(value["profit_factor"]),
    )


def main() -> int:
    market, dates, sources, weights = load_inputs()
    weights = finalized_weights(market, dates, sources, weights)
    activity = ActivityFeatures(market, dates)
    candidate_cache = build_candidate_cache(market, dates, weights, activity)
    baseline = run_variant(
        FINAL_RULE,
        market=market,
        dates=dates,
        source_results=sources,
        weights=weights,
        max_positions=18,
        switch_mode="strict",
        initial_cash=INITIAL_CASH,
        entry_fraction=activity_fraction(activity),
        max_position_fraction=0.15,
    )
    variants = []
    for exposure in (0.30, 0.50):
        for slots in (3, 5):
            for minimum_return20 in (0.08, 0.12):
                for minimum_relative20 in (0.08, 0.12):
                    for breadth in (0.25, 0.35):
                        variants.append(
                            Variant(
                                f"e{int(exposure*100)}_p{slots}_r{int(minimum_return20*100)}_rel{int(minimum_relative20*100)}_b{int(breadth*100)}",
                                exposure,
                                slots,
                                minimum_return20,
                                minimum_relative20,
                                breadth,
                            )
                        )
    results = []
    for number, variant in enumerate(variants, 1):
        source, candidate_weights, audit = make_source_and_weights(
            variant,
            market=market,
            dates=dates,
            base_weights=weights,
            cache=candidate_cache,
        )
        combined_sources = dict(sources)
        combined_sources["box"] = source
        result = run_variant(
            FINAL_RULE,
            market=market,
            dates=dates,
            source_results=combined_sources,
            weights=candidate_weights,
            max_positions=18,
            switch_mode="strict",
            initial_cash=INITIAL_CASH,
            entry_fraction=activity_fraction(activity),
            max_position_fraction=0.15,
            strategy_max_positions={"box": variant.slots},
        )
        item = {"variant": asdict(variant), "audit": audit, "metrics": metrics(result, dates)}
        results.append(item)
        metric = item["metrics"]
        print(
            f"[{number:02d}/{len(variants):02d}] {variant.name} "
            f"train={metric['train']['return_pct']:+.2f}% hold={metric['holdout']['return_pct']:+.2f}% "
            f"total={metric['total_return_pct']:+.2f}% dd={metric['max_drawdown_pct']:.2f}%",
            flush=True,
        )

    best = sorted(results, key=_train_key, reverse=True)[:6]
    # Exit rules are optimized only around the best training candidate, and are
    # still judged on the untouched holdout afterwards.
    seed = Variant(**best[0]["variant"])
    refinements = []
    for exit_ma in (5, 10, 20):
        for stop in (0.06, 0.08, 0.10):
            for max_hold in (15, 25):
                variant = replace(
                    seed,
                    name=f"{seed.name}_ma{exit_ma}_s{int(stop*100)}_h{max_hold}",
                    exit_ma=exit_ma,
                    stop_pct=stop,
                    max_hold_days=max_hold,
                )
                source, candidate_weights, audit = make_source_and_weights(
                    variant, market=market, dates=dates, base_weights=weights, cache=candidate_cache
                )
                combined_sources = dict(sources)
                combined_sources["box"] = source
                result = run_variant(
                    FINAL_RULE,
                    market=market,
                    dates=dates,
                    source_results=combined_sources,
                    weights=candidate_weights,
                    max_positions=18,
                    switch_mode="strict",
                    initial_cash=INITIAL_CASH,
                    entry_fraction=activity_fraction(activity),
                    max_position_fraction=0.15,
                    strategy_max_positions={"box": variant.slots},
                )
                refinements.append(
                    {"variant": asdict(variant), "audit": audit, "metrics": metrics(result, dates)}
                )
    safer_results = []
    for exposure in (0.10, 0.20, 0.30):
        for breadth in (0.45, 0.55):
            for market_return in (-0.02, 0.00, 0.02):
                variant = Variant(
                    name=(
                        f"safe_e{int(exposure*100)}_p3_b{int(breadth*100)}_"
                        f"m{int(market_return*100):+d}_ma20_s10_h15"
                    ),
                    exposure=exposure,
                    slots=3,
                    minimum_return20=0.08,
                    minimum_relative20=0.08,
                    minimum_breadth20=breadth,
                    minimum_market_return20=market_return,
                    exit_ma=20,
                    stop_pct=0.10,
                    max_hold_days=15,
                )
                source, candidate_weights, audit = make_source_and_weights(
                    variant, market=market, dates=dates, base_weights=weights, cache=candidate_cache
                )
                combined_sources = dict(sources)
                combined_sources["box"] = source
                result = run_variant(
                    FINAL_RULE,
                    market=market,
                    dates=dates,
                    source_results=combined_sources,
                    weights=candidate_weights,
                    max_positions=18,
                    switch_mode="strict",
                    initial_cash=INITIAL_CASH,
                    entry_fraction=activity_fraction(activity),
                    max_position_fraction=0.15,
                    strategy_max_positions={"box": variant.slots},
                )
                safer_results.append(
                    {"variant": asdict(variant), "audit": audit, "metrics": metrics(result, dates)}
                )
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "method": "T-1 data only; fills current cash days with active relative-strength leaders; main board only",
        "baseline": metrics(baseline, dates),
        "coarse_results": results,
        "exit_refinements": refinements,
        "safer_results": safer_results,
        "best_coarse_by_train": best[0],
        "best_exit_by_train": sorted(refinements, key=_train_key, reverse=True)[0],
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    ranked = sorted(results + refinements + safer_results, key=_train_key, reverse=True)[:12]
    lines = [
        "# 弱指数逆势活跃龙头低仓位策略测试",
        "",
        "只填补原总策略空仓日；深熊仍需市场宽度门，买点只使用T-1数据，T日开盘成交。候选要求主板、非ST、流动性、20日相对强势、活跃度三项中至少两项，并限制高开追价。",
        "",
        f"基准：累计{payload['baseline']['total_return_pct']:+.2f}%，训练{payload['baseline']['train']['return_pct']:+.2f}%，留出{payload['baseline']['holdout']['return_pct']:+.2f}%，回撤{payload['baseline']['max_drawdown_pct']:.2f}%。",
        "",
        "|方案|训练|留出|重点期|完整|胜率|回撤|PF|平均仓位|启用天数|",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for item in ranked:
        m = item["metrics"]
        lines.append(
            f"|{item['variant']['name']}|{m['train']['return_pct']:+.2f}%|{m['holdout']['return_pct']:+.2f}%|{m['focus']['return_pct']:+.2f}%|{m['total_return_pct']:+.2f}%|{m['win_rate_pct']:.2f}%|{m['max_drawdown_pct']:.2f}%|{m['profit_factor']:.3f}|{m['average_exposure_pct']:.2f}%|{item['audit']['active_days']}|"
        )
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(json.dumps(payload["best_exit_by_train"], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
