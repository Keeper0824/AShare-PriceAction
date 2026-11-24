from __future__ import annotations

import itertools
import json
import math
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable

import numpy as np


ROOT = Path(__file__).resolve().parents[1]
RESTORE = ROOT / "cache" / "backtest_restore_tmp"
for item in (ROOT, ROOT / "tools", RESTORE):
    if str(item) not in sys.path:
        sys.path.insert(0, str(item))

from audit_dynamic_router_transaction_replay import KEYS, _prepared_events  # noqa: E402
from backtest_dynamic_strategy_router_2018_2026 import _build_state_timeline  # noqa: E402
from backtest_total_trend_exit_2018_2026 import load_inputs, run_variant  # noqa: E402
from optimize_activity_position_tilts import (  # noqa: E402
    TARGETS,
    ActivityFeatures,
    finalized_weights,
)
from optimize_activity_scoring_and_concentration import metrics, signal_scores  # noqa: E402
from optimize_recent_full_board_overlay import FINAL_RULE, INITIAL_CASH  # noqa: E402
from research_return_expansion_all_directions import PeerStrengthFeatures  # noqa: E402
from research_volume_surge_selection_overlay import VolumeSpec, VolumeSurgeFeatures  # noqa: E402
from research_weak_index_leader_strategy import (  # noqa: E402
    Variant as WeakLeaderVariant,
    build_candidate_cache,
    make_source_and_weights,
)
from validate_joint_return_expansion import WINNER, build_callback  # noqa: E402


OUTPUT = ROOT / "reports" / "weak_routes_and_bear_strategies_search.json"
REPORT = ROOT / "docs" / "弱子策略替换与熊市策略联合测试_2026-08-21.md"
WEAK_ROUTES = ("fast", "crowd", "range")
LABELS = {
    "trend": "趋势回调",
    "small": "小市值反转",
    "fast": "快速突破",
    "crowd": "抱团龙头",
    "range": "横盘轮动",
    "box": "箱体/熊市候选",
    "cash": "存在熊市风险",
}
VOLUME_SPEC = VolumeSpec(20, 7, 1.75, 1, "inclusive")


@dataclass(frozen=True)
class BearSpec:
    name: str
    kind: str
    exposure: float
    slots: int
    stop_pct: float
    max_hold_days: int
    min_amount20: float = 50_000_000.0


@dataclass
class Held:
    column: int
    quantity: int
    entry_row: int
    entry_price: float


def matrix(value: Any, shape: tuple[int, int], dtype: Any) -> np.ndarray:
    array = np.asarray(value, dtype=dtype)
    return np.broadcast_to(array, shape) if array.ndim == 1 else array


def current_fraction(
    market: Any,
    dates: tuple[date, ...],
    sources: dict[str, Any],
) -> tuple[Callable[[str, date, str, float], float], ActivityFeatures, VolumeSurgeFeatures]:
    activity = ActivityFeatures(market, dates)
    events = _prepared_events(sources, dates)
    technical_pairs = {
        (trading_date, str(event["symbol"]))
        for trading_date, rows in events.items()
        for event in rows
        if event["side"] == "BUY" and str(event["strategy"]) in TARGETS
    }
    peers = PeerStrengthFeatures(market, dates)
    peers.precompute(technical_pairs)
    state = _build_state_timeline(dates, sources, market=market)
    date_index = {current: index for index, current in enumerate(dates)}
    density: dict[tuple[date, str], int] = defaultdict(int)
    for trading_date, rows in events.items():
        for event in rows:
            if event["side"] == "BUY":
                density[(trading_date, str(event["strategy"]))] += 1
    base = build_callback(
        WINNER,
        activity=activity,
        peers=peers,
        state=state,
        date_index=date_index,
        density=density,
        hot_mode="no_heat",
    )
    volume = VolumeSurgeFeatures(market, dates)

    def fraction(strategy: str, trading_date: date, symbol: str, source_fraction: float) -> float:
        value = base(strategy, trading_date, symbol, source_fraction)
        if strategy in {"trend", "small"}:
            active, _maximum, _count, _valid = volume.values(VOLUME_SPEC, trading_date, symbol)
            if active:
                value *= 1.75
        return min(1.0, value)

    return fraction, activity, volume


def execute(
    *,
    market: Any,
    dates: tuple[date, ...],
    sources: dict[str, Any],
    weights: np.ndarray,
    fraction: Callable[[str, date, str, float], float],
    gate: Callable[[str, date, str], bool] | None = None,
    strategy_max_positions: dict[str, int] | None = None,
) -> dict[str, Any]:
    replay = run_variant(
        FINAL_RULE,
        market=market,
        dates=dates,
        source_results=sources,
        weights=weights,
        max_positions=18,
        switch_mode="strict",
        initial_cash=INITIAL_CASH,
        max_position_fraction=0.20,
        entry_fraction=fraction,
        entry_gate=gate,
        strategy_max_positions=strategy_max_positions,
    )
    return metrics(replay, dates)


def remap(weights: np.ndarray, mapping: dict[str, str]) -> np.ndarray:
    output = np.zeros_like(weights)
    for source_index, source in enumerate(KEYS):
        target = mapping.get(source, source)
        output[:, KEYS.index(target)] += weights[:, source_index]
    return output


def fill_cash(weights: np.ndarray, strategy: str, exposure: float = 1.0) -> np.ndarray:
    output = weights.copy()
    rows = np.sum(output, axis=1) <= 1e-9
    output[rows, KEYS.index(strategy)] = exposure
    return output


def build_bear_source(
    spec: BearSpec,
    *,
    market: Any,
    dates: tuple[date, ...],
    base_weights: np.ndarray,
) -> tuple[dict[str, Any], np.ndarray, dict[str, int]]:
    close = np.asarray(market.close, dtype=float)
    open_ = np.asarray(market.open, dtype=float)
    low = np.asarray(market.low, dtype=float)
    amount = np.asarray(market.amount, dtype=float)
    cap = matrix(market.cap, close.shape, float)
    pe = matrix(market.pe, close.shape, float)
    pb = matrix(market.pb, close.shape, float)
    st = matrix(market.is_st, close.shape, bool)
    status = matrix(market.trade_status, close.shape, bool)
    symbols = np.asarray([str(item) for item in market.symbols], dtype=object)
    main = np.asarray(
        [symbol.startswith(("000", "001", "002", "003", "600", "601", "603", "605")) for symbol in symbols],
        dtype=bool,
    )
    output_weights = base_weights.copy()
    output_weights[:, KEYS.index("box")] = 0.0
    held: dict[str, Held] = {}
    transactions: list[dict[str, Any]] = []
    last_week: tuple[int, int] | None = None
    selected: list[int] = []
    audit = {"active_days": 0, "source_buys": 0, "source_sells": 0}

    def sell(symbol: str, price: float, trading_date: date, reason: str) -> None:
        position = held.pop(symbol)
        transactions.append(
            {
                "date": trading_date.isoformat(),
                "strategy": "box",
                "symbol": symbol,
                "name": str(market.names[position.column]),
                "side": "SELL",
                "quantity": position.quantity,
                "price": round(float(price), 6),
                "reason": reason,
            }
        )
        audit["source_sells"] += 1

    for index, trading_date in enumerate(dates):
        row = int(market.date_index[trading_date])
        cutoff = row - 1
        base_cash = float(np.sum(base_weights[index])) <= 1e-9
        ranked: list[int] = []
        if base_cash and cutoff >= 125:
            current = close[cutoff]
            prior5 = close[cutoff - 5]
            prior20 = close[cutoff - 20]
            prior60 = close[cutoff - 60]
            ret5 = np.divide(current, prior5, out=np.full_like(current, np.nan), where=prior5 > 0) - 1.0
            ret20 = np.divide(current, prior20, out=np.full_like(current, np.nan), where=prior20 > 0) - 1.0
            ret60 = np.divide(current, prior60, out=np.full_like(current, np.nan), where=prior60 > 0) - 1.0
            ma5 = np.nanmean(close[cutoff - 4 : cutoff + 1], axis=0)
            ma20 = np.nanmean(close[cutoff - 19 : cutoff + 1], axis=0)
            ma60 = np.nanmean(close[cutoff - 59 : cutoff + 1], axis=0)
            ma120 = np.nanmean(close[cutoff - 119 : cutoff + 1], axis=0)
            amount20 = np.nanmean(amount[cutoff - 19 : cutoff + 1], axis=0)
            daily = np.divide(
                close[cutoff - 19 : cutoff + 1],
                close[cutoff - 20 : cutoff],
                out=np.full((20, close.shape[1]), np.nan),
                where=close[cutoff - 20 : cutoff] > 0,
            ) - 1.0
            volatility = np.nanstd(daily, axis=0)
            valid = (
                main
                & status[cutoff]
                & (~st[cutoff])
                & np.isfinite(current)
                & (current >= 2.0)
                & np.isfinite(open_[row])
                & (open_[row] > 0)
                & np.isfinite(amount20)
                & (amount20 >= spec.min_amount20)
                & np.isfinite(cap[cutoff])
                & (cap[cutoff] >= 1_000_000_000.0)
                & np.isfinite(ret20)
                & np.isfinite(ret60)
                & np.isfinite(volatility)
            )
            indices = np.flatnonzero(valid)
            if len(indices) >= 30:
                median20 = float(np.nanmedian(ret20[indices]))
                median60 = float(np.nanmedian(ret60[indices]))
                vol40 = float(np.nanpercentile(volatility[indices], 40))
                vol60 = float(np.nanpercentile(volatility[indices], 60))
                if spec.kind == "relative_lowvol":
                    candidate = valid & (ret20 >= max(0.0, median20 + 0.05)) & (current > ma20) & (volatility <= vol60) & (ret5 <= 0.25)
                    score = 2.0 * ret20 + ret60 - 4.0 * volatility
                elif spec.kind == "trend_lowvol":
                    candidate = valid & (ret20 > 0) & (ret60 > max(0.0, median60)) & (current > ma20) & (ma20 > ma60) & (volatility <= vol60)
                    score = ret20 + ret60 - 3.0 * volatility
                elif spec.kind == "value_lowvol":
                    candidate = (
                        valid
                        & (cap[cutoff] >= 5_000_000_000.0)
                        & (pe[cutoff] > 0)
                        & (pe[cutoff] <= 20)
                        & (pb[cutoff] > 0)
                        & (pb[cutoff] <= 2.5)
                        & (volatility <= vol40)
                        & (ret20 >= median20)
                        & (current > ma20)
                    )
                    score = -0.03 * pe[cutoff] - 0.20 * pb[cutoff] - 4.0 * volatility + ret20
                elif spec.kind == "oversold_reversal":
                    candidate = (
                        valid
                        & (ret5 <= -0.06)
                        & (ret5 >= -0.18)
                        & (ret60 >= median60)
                        & (current >= ma120 * 0.90)
                        & (volatility <= vol60)
                    )
                    score = -ret5 + 0.5 * (ret60 - median60) - 2.0 * volatility
                else:
                    raise ValueError(spec.kind)
                columns = np.flatnonzero(candidate)
                if len(columns):
                    ranked = [int(value) for value in columns[np.argsort(score[columns], kind="stable")[::-1]]]

        week = (trading_date.isocalendar().year, trading_date.isocalendar().week)
        rebalance_day = week != last_week
        if rebalance_day:
            selected = ranked[: spec.slots]
            last_week = week
        route_active = bool(base_cash and (selected or held))
        if route_active:
            output_weights[index] = 0.0
            output_weights[index, KEYS.index("box")] = spec.exposure
            audit["active_days"] += 1

        selected_symbols = {str(symbols[column]) for column in selected}
        for symbol, position in list(held.items()):
            if position.entry_row >= row:
                continue
            day_open = float(open_[row, position.column])
            day_low = float(low[row, position.column])
            if not np.isfinite(day_open) or day_open <= 0:
                continue
            if not route_active:
                sell(symbol, day_open * 0.9995, trading_date, "熊市候选路由关闭")
                continue
            stop = position.entry_price * (1.0 - spec.stop_pct)
            if np.isfinite(day_low) and day_low <= stop:
                sell(symbol, min(day_open, stop) * 0.9995, trading_date, "熊市候选硬止损")
                continue
            prior_close = float(close[cutoff, position.column])
            prior_ma5 = float(np.nanmean(close[max(0, cutoff - 4) : cutoff + 1, position.column]))
            if spec.kind == "oversold_reversal" and prior_close >= prior_ma5:
                sell(symbol, day_open * 0.9995, trading_date, "超跌反转回到5日均价")
            elif row - position.entry_row >= spec.max_hold_days:
                sell(symbol, day_open * 0.9995, trading_date, "熊市候选到期退出")
            elif rebalance_day and symbol not in selected_symbols:
                sell(symbol, day_open * 0.9995, trading_date, "熊市候选周频轮换")

        if not route_active:
            continue
        for column in selected:
            if len(held) >= spec.slots:
                break
            symbol = str(symbols[column])
            if symbol in held:
                continue
            day_open = float(open_[row, column])
            prior_close = float(close[cutoff, column])
            if not np.isfinite(day_open) or day_open <= 0 or prior_close <= 0:
                continue
            if day_open > prior_close * 1.02:
                continue
            target_value = INITIAL_CASH * spec.exposure / max(1, spec.slots)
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
                    "reason": f"聚宽启发熊市候选：{spec.kind}",
                }
            )
            audit["source_buys"] += 1

    curve = [
        {
            "date": current.isoformat(),
            "cash": INITIAL_CASH,
            "market_value": 0.0,
            "equity": INITIAL_CASH,
            "positions": 0,
            "exposure_pct": 0.0,
        }
        for current in dates
    ]
    return (
        {"transactions": transactions, "equity_curve": curve, "daily_predictions": []},
        output_weights,
        audit,
    )


def accepted(candidate: dict[str, Any], baseline: dict[str, Any]) -> bool:
    return bool(
        candidate["total_return_pct"] > baseline["total_return_pct"]
        and candidate["train"]["return_pct"] > baseline["train"]["return_pct"]
        and candidate["holdout"]["return_pct"] >= baseline["holdout"]["return_pct"]
        and candidate["focus"]["return_pct"] >= baseline["focus"]["return_pct"]
        and candidate["win_rate_pct"] >= baseline["win_rate_pct"] - 0.15
        and candidate["max_drawdown_pct"] <= baseline["max_drawdown_pct"] + 0.30
        and candidate["profit_factor"] >= baseline["profit_factor"] - 0.03
    )


def main() -> int:
    market, dates, sources, weights = load_inputs()
    weights = finalized_weights(market, dates, sources, weights)
    fraction, activity, volume = current_fraction(market, dates, sources)
    baseline = execute(
        market=market,
        dates=dates,
        sources=sources,
        weights=weights,
        fraction=fraction,
    )
    print(f"baseline {baseline['total_return_pct']:+.2f}%", flush=True)

    route_results: list[dict[str, Any]] = []
    choices = ("keep", "trend", "small")
    for number, selected in enumerate(itertools.product(choices, repeat=3), 1):
        mapping = {
            strategy: target
            for strategy, target in zip(WEAK_ROUTES, selected)
            if target != "keep"
        }
        if not mapping:
            continue
        name = ",".join(f"{LABELS[key]}→{LABELS.get(value, value)}" for key, value in mapping.items())
        current = execute(
            market=market,
            dates=dates,
            sources=sources,
            weights=remap(weights, mapping),
            fraction=fraction,
        )
        route_results.append({"name": name, "mapping": mapping, "metrics": current})
        print(f"route {number:02d}/27 {name} {current['total_return_pct']:+.2f}%", flush=True)

    scores = signal_scores(sources)

    def score_gate(target: str, threshold: float):
        def gate(strategy: str, trading_date: date, symbol: str) -> bool:
            return strategy != target or scores.get((strategy, trading_date, symbol), -math.inf) >= threshold
        return gate

    def activity_gate(targets: set[str], mode: str):
        def gate(strategy: str, trading_date: date, symbol: str) -> bool:
            if strategy not in targets:
                return True
            annual, recent, _heat = activity.values(trading_date, symbol, 252)
            if mode == "recent":
                return recent >= 1
            return annual >= 6 and recent >= 1
        return gate

    def volume_gate(targets: set[str]):
        def gate(strategy: str, trading_date: date, symbol: str) -> bool:
            if strategy not in targets:
                return True
            active, _maximum, _count, valid = volume.values(VOLUME_SPEC, trading_date, symbol)
            return bool(valid and active)
        return gate

    gate_variants: list[tuple[str, Callable[[str, date, str], bool]]] = []
    for threshold in (85, 88, 90, 92):
        gate_variants.append((f"快速突破原始分≥{threshold}", score_gate("fast", threshold)))
    for threshold in (85, 88, 90):
        gate_variants.append((f"横盘轮动原始分≥{threshold}", score_gate("range", threshold)))
    gate_variants.extend(
        (
            ("抱团龙头近22日有涨停", activity_gate({"crowd"}, "recent")),
            ("抱团龙头年内活跃且近22日有涨停", activity_gate({"crowd"}, "strict")),
            ("抱团龙头必须倍量", volume_gate({"crowd"})),
            ("三个弱策略均需活跃确认", activity_gate(set(WEAK_ROUTES), "strict")),
            ("三个弱策略均需倍量确认", volume_gate(set(WEAK_ROUTES))),
        )
    )
    gate_results: list[dict[str, Any]] = []
    for number, (name, gate) in enumerate(gate_variants, 1):
        current = execute(
            market=market,
            dates=dates,
            sources=sources,
            weights=weights,
            fraction=fraction,
            gate=gate,
        )
        gate_results.append({"name": name, "metrics": current})
        print(f"gate {number:02d}/{len(gate_variants):02d} {name} {current['total_return_pct']:+.2f}%", flush=True)

    bear_results: list[dict[str, Any]] = []
    for target in ("trend", "small", "fast", "crowd", "range", "box"):
        current = execute(
            market=market,
            dates=dates,
            sources=sources,
            weights=fill_cash(weights, target),
            fraction=fraction,
        )
        bear_results.append({"name": f"全部熊市风险日改用{LABELS[target]}", "kind": "existing", "metrics": current})
        print(f"bear existing {target} {current['total_return_pct']:+.2f}%", flush=True)

    weak_cache = build_candidate_cache(market, dates, weights, activity)
    weak_variants = (
        WeakLeaderVariant("逆势龙头10%", 0.10, 3, 0.08, 0.08, 0.55, -0.02, True, 20, 0.10, 15),
        WeakLeaderVariant("逆势龙头20%", 0.20, 3, 0.08, 0.08, 0.55, -0.02, True, 20, 0.10, 15),
    )
    for variant in weak_variants:
        source, candidate_weights, audit = make_source_and_weights(
            variant,
            market=market,
            dates=dates,
            base_weights=weights,
            cache=weak_cache,
        )
        combined = dict(sources)
        combined["box"] = source
        current = execute(
            market=market,
            dates=dates,
            sources=combined,
            weights=candidate_weights,
            fraction=fraction,
            strategy_max_positions={"box": variant.slots},
        )
        bear_results.append({"name": variant.name, "kind": "weak_leader", "audit": audit, "metrics": current})
        print(f"bear weak {variant.name} {current['total_return_pct']:+.2f}%", flush=True)

    bear_specs = (
        BearSpec("低波相对强势10%", "relative_lowvol", 0.10, 3, 0.08, 15),
        BearSpec("低波相对强势20%", "relative_lowvol", 0.20, 3, 0.08, 15),
        BearSpec("均线趋势低波10%", "trend_lowvol", 0.10, 3, 0.08, 20),
        BearSpec("均线趋势低波20%", "trend_lowvol", 0.20, 5, 0.08, 20),
        BearSpec("价值低波10%", "value_lowvol", 0.10, 5, 0.08, 30),
        BearSpec("价值低波20%", "value_lowvol", 0.20, 5, 0.08, 30),
        BearSpec("超跌反转10%", "oversold_reversal", 0.10, 3, 0.08, 5),
        BearSpec("超跌反转20%", "oversold_reversal", 0.20, 3, 0.08, 5),
    )
    for spec in bear_specs:
        source, candidate_weights, audit = build_bear_source(
            spec,
            market=market,
            dates=dates,
            base_weights=weights,
        )
        combined = dict(sources)
        combined["box"] = source
        current = execute(
            market=market,
            dates=dates,
            sources=combined,
            weights=candidate_weights,
            fraction=fraction,
            strategy_max_positions={"box": spec.slots},
        )
        bear_results.append({"name": spec.name, "kind": spec.kind, "spec": asdict(spec), "audit": audit, "metrics": current})
        print(f"bear new {spec.name} {current['total_return_pct']:+.2f}%", flush=True)

    all_results = route_results + gate_results + bear_results
    accepted_results = [item for item in all_results if accepted(item["metrics"], baseline)]
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "period": {"start": dates[0].isoformat(), "end": dates[-1].isoformat()},
        "baseline": baseline,
        "route_replacements": route_results,
        "strict_entry_gates": gate_results,
        "bear_strategies": bear_results,
        "accepted": accepted_results,
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    def ranked(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return sorted(rows, key=lambda item: item["metrics"]["train"]["return_pct"], reverse=True)

    lines = [
        "# 弱子策略替换与熊市策略联合测试",
        "",
        f"生成时间：{payload['generated_at']}",
        "",
        "所有新增日线规则均以T-1及更早收盘数据决策，T日开盘执行；继续使用严格单策略、50万元、18只上限、当前活跃度与倍量仓位规则。",
        "",
        f"当前基线：完整{baseline['total_return_pct']:+.2f}%，训练{baseline['train']['return_pct']:+.2f}%，留出{baseline['holdout']['return_pct']:+.2f}%，重点期{baseline['focus']['return_pct']:+.2f}%，胜率{baseline['win_rate_pct']:.2f}%，回撤{baseline['max_drawdown_pct']:.2f}%，PF {baseline['profit_factor']:.3f}。",
        "",
        f"严格同时超过完整期、训练期、留出期和重点期，并满足胜率、回撤、PF保护的方案：{len(accepted_results)}组。",
    ]
    for title, rows in (
        ("弱策略路由替换", route_results),
        ("弱策略收紧买入条件", gate_results),
        ("熊市风险日替代策略", bear_results),
    ):
        lines.extend((
            "",
            f"## {title}",
            "",
            "|方案|训练|留出|重点期|完整|胜率|回撤|PF|平均仓位|",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
        ))
        for item in ranked(rows)[:15]:
            m = item["metrics"]
            lines.append(
                f"|{item['name']}|{m['train']['return_pct']:+.2f}%|{m['holdout']['return_pct']:+.2f}%|{m['focus']['return_pct']:+.2f}%|{m['total_return_pct']:+.2f}%|{m['win_rate_pct']:.2f}%|{m['max_drawdown_pct']:.2f}%|{m['profit_factor']:.3f}|{m['average_exposure_pct']:.2f}%|"
            )
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(json.dumps({
        "output": str(OUTPUT),
        "report": str(REPORT),
        "baseline": baseline,
        "accepted": accepted_results,
        "top_routes": ranked(route_results)[:5],
        "top_gates": ranked(gate_results)[:5],
        "top_bear": ranked(bear_results)[:8],
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
