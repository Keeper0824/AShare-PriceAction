from __future__ import annotations

import json
import math
import sys
from collections import Counter, defaultdict
from datetime import date, datetime
from pathlib import Path
from statistics import median
from typing import Any

import numpy as np


ROOT = Path(__file__).resolve().parents[1]
RESTORE = ROOT / "cache" / "backtest_restore_tmp"
for item in (ROOT, ROOT / "tools", RESTORE):
    if str(item) not in sys.path:
        sys.path.insert(0, str(item))

from audit_dynamic_router_transaction_replay import KEYS, _prepared_events  # noqa: E402
from backtest_dynamic_strategy_router_2018_2026 import (  # noqa: E402
    LABELS as ROUTER_LABELS,
    _build_state_timeline,
)
from backtest_total_trend_exit_2018_2026 import load_inputs, run_variant  # noqa: E402
from optimize_activity_position_tilts import (  # noqa: E402
    LABELS,
    TARGETS,
    ActivityFeatures,
    finalized_weights,
)
from optimize_activity_scoring_and_concentration import signal_scores  # noqa: E402
from optimize_recent_full_board_overlay import FINAL_RULE, INITIAL_CASH  # noqa: E402
from research_return_expansion_all_directions import PeerStrengthFeatures  # noqa: E402
from research_volume_surge_selection_overlay import VolumeSpec, VolumeSurgeFeatures  # noqa: E402
from validate_joint_return_expansion import WINNER, build_callback  # noqa: E402


OUTPUT = ROOT / "reports" / "current_return_bottleneck_diagnosis.json"
REPORT = ROOT / "docs" / "当前总策略收益瓶颈诊断_2026-08-21.md"
VOLUME_SPEC = VolumeSpec(20, 7, 1.75, 1, "inclusive")
VOLUME_TARGETS = {"trend", "small"}
STRATEGY_LABELS = {**ROUTER_LABELS, **LABELS, "cash": "存在熊市风险"}


def percentile(values: list[float], level: float) -> float:
    if not values:
        return 0.0
    return float(np.percentile(np.asarray(values, dtype=float), level))


def summarize_values(values: list[float]) -> dict[str, float]:
    return {
        "mean": round(float(np.mean(values)), 3) if values else 0.0,
        "median": round(float(median(values)), 3) if values else 0.0,
        "p75": round(percentile(values, 75), 3),
        "p90": round(percentile(values, 90), 3),
        "max": round(max(values), 3) if values else 0.0,
    }


def attribution(transactions: list[dict[str, Any]], field: str) -> dict[str, Any]:
    grouped: dict[str, list[float]] = defaultdict(list)
    for item in transactions:
        if item.get("side") != "SELL" or item.get("realized_pnl") is None:
            continue
        grouped[str(item.get(field) or "unknown")].append(float(item["realized_pnl"]))
    output: dict[str, Any] = {}
    for key, values in grouped.items():
        gross_profit = sum(value for value in values if value > 0)
        gross_loss = -sum(value for value in values if value < 0)
        output[key] = {
            "sell_legs": len(values),
            "win_rate_pct": round(sum(value > 0 for value in values) / max(1, len(values)) * 100, 3),
            "net_realized_pnl": round(sum(values), 2),
            "gross_profit": round(gross_profit, 2),
            "gross_loss": round(gross_loss, 2),
            "profit_factor": round(gross_profit / gross_loss, 4) if gross_loss else 0.0,
        }
    return dict(sorted(output.items(), key=lambda item: item[1]["net_realized_pnl"], reverse=True))


def main() -> int:
    market, dates, sources, weights = load_inputs()
    weights = finalized_weights(market, dates, sources, weights)
    events = _prepared_events(sources, dates)
    activity = ActivityFeatures(market, dates)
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
    base_fraction = build_callback(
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
        base = base_fraction(strategy, trading_date, symbol, source_fraction)
        if strategy in VOLUME_TARGETS:
            active, _maximum, _count, _valid = volume.values(VOLUME_SPEC, trading_date, symbol)
            if active:
                return min(1.0, base * 1.75)
        return base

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
    )

    curve = replay["equity_curve"]
    transactions = replay["transaction_details"]
    exposures = [float(row["exposure_pct"]) for row in curve]
    positions = [int(row["positions"]) for row in curve]
    elapsed_years = max(1e-9, (dates[-1] - dates[0]).days / 365.2425)
    gross = 1.0 + float(replay["total_return_pct"]) / 100.0
    cagr = (gross ** (1.0 / elapsed_years) - 1.0) * 100.0
    annual_log_return = math.log(gross) / elapsed_years
    exposure_fraction = max(1e-9, float(replay["average_exposure_pct"]) / 100.0)
    exposure_normalized_log_cagr = (math.exp(annual_log_return / exposure_fraction) - 1.0) * 100.0

    exposure_buckets = {
        "zero_or_1pct": sum(value <= 1.0 for value in exposures),
        "1_to_10pct": sum(1.0 < value < 10.0 for value in exposures),
        "10_to_25pct": sum(10.0 <= value < 25.0 for value in exposures),
        "25_to_50pct": sum(25.0 <= value < 50.0 for value in exposures),
        "50_to_75pct": sum(50.0 <= value < 75.0 for value in exposures),
        "75pct_plus": sum(value >= 75.0 for value in exposures),
    }
    exposure_buckets = {
        key: {"days": count, "pct": round(count / len(exposures) * 100.0, 3)}
        for key, count in exposure_buckets.items()
    }

    route_days: dict[str, list[int]] = defaultdict(list)
    routes: list[str] = []
    for row_index, row in enumerate(weights):
        active = np.flatnonzero(np.asarray(row, dtype=float) > 1e-9)
        if len(active) == 0:
            route = "cash"
        elif len(active) == 1:
            route = str(KEYS[int(active[0])])
        else:
            route = "mixed"
        routes.append(route)
        route_days[route].append(row_index)
    route_summary: dict[str, Any] = {}
    for route, indices in route_days.items():
        route_exposure = [exposures[index] for index in indices]
        route_positions = [positions[index] for index in indices]
        signal_days = 0
        buy_signals = 0
        for index in indices:
            if route in {"cash", "mixed"}:
                continue
            count = sum(
                event["side"] == "BUY" and str(event["strategy"]) == route
                for event in events.get(dates[index], ())
            )
            buy_signals += count
            signal_days += int(count > 0)
        route_summary[route] = {
            "label": STRATEGY_LABELS.get(route, route),
            "days": len(indices),
            "days_pct": round(len(indices) / len(dates) * 100.0, 3),
            "average_exposure_pct": round(float(np.mean(route_exposure)), 3),
            "zero_exposure_days": sum(value <= 1.0 for value in route_exposure),
            "average_positions": round(float(np.mean(route_positions)), 3),
            "buy_signal_days": signal_days,
            "buy_signals": buy_signals,
        }

    year_rows: list[dict[str, Any]] = []
    returns_by_year = {int(row["year"]): row for row in replay["year_breakdown"]}
    for year in sorted({current.year for current in dates}):
        indices = [index for index, current in enumerate(dates) if current.year == year]
        year_routes = Counter(routes[index] for index in indices)
        row = returns_by_year[year]
        year_rows.append(
            {
                "year": year,
                "return_pct": row["return_pct"],
                "average_exposure_pct": round(float(np.mean([exposures[index] for index in indices])), 3),
                "zero_exposure_days_pct": round(
                    sum(exposures[index] <= 1.0 for index in indices) / len(indices) * 100.0,
                    3,
                ),
                "dominant_route": STRATEGY_LABELS.get(year_routes.most_common(1)[0][0], year_routes.most_common(1)[0][0]),
                "dominant_route_days_pct": round(year_routes.most_common(1)[0][1] / len(indices) * 100.0, 3),
            }
        )

    strategy_attr = attribution(transactions, "strategy")
    reason_attr = attribution(transactions, "reason")
    symbol_attr = attribution(transactions, "symbol")
    symbol_ranked = list(symbol_attr.items())
    total_gross_profit = sum(row["gross_profit"] for row in symbol_attr.values())
    top5_gross_profit = sum(row["gross_profit"] for _symbol, row in symbol_ranked[:5])
    top10_gross_profit = sum(row["gross_profit"] for _symbol, row in symbol_ranked[:10])
    total_net_realized = sum(row["net_realized_pnl"] for row in symbol_attr.values())
    top5_net = sum(row["net_realized_pnl"] for _symbol, row in symbol_ranked[:5])
    top10_net = sum(row["net_realized_pnl"] for _symbol, row in symbol_ranked[:10])

    buy_transactions = [item for item in transactions if item.get("side") == "BUY"]
    sell_transactions = [item for item in transactions if item.get("side") == "SELL"]
    source_buy_signals = Counter()
    routed_buy_signals = Counter()
    volume_hits = Counter()
    activity_hits = Counter()
    for index, trading_date in enumerate(dates):
        route = routes[index]
        for event in events.get(trading_date, ()):
            if event["side"] != "BUY":
                continue
            strategy = str(event["strategy"])
            symbol = str(event["symbol"])
            source_buy_signals[strategy] += 1
            if route == strategy:
                routed_buy_signals[strategy] += 1
            if strategy in VOLUME_TARGETS:
                active, _maximum, _count, valid = volume.values(VOLUME_SPEC, trading_date, symbol)
                volume_hits[strategy] += int(valid and active)
            annual, recent, _heat = activity.values(trading_date, symbol, 252)
            activity_hits[strategy] += int(annual >= 6 and recent >= 1)

    executed_buys = Counter(str(item.get("strategy")) for item in buy_transactions)
    sizing_coverage: dict[str, Any] = {}
    for strategy in KEYS:
        count = source_buy_signals[strategy]
        routed = routed_buy_signals[strategy]
        sizing_coverage[strategy] = {
            "label": STRATEGY_LABELS.get(strategy, strategy),
            "source_buy_signals": count,
            "signals_while_selected": routed,
            "executed_buy_legs": executed_buys[strategy],
            "activity_hot_source_signals_pct": round(activity_hits[strategy] / max(1, count) * 100.0, 3),
            "volume_hot_source_signals_pct": round(volume_hits[strategy] / max(1, count) * 100.0, 3)
            if strategy in VOLUME_TARGETS
            else None,
        }

    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "period": {"start": dates[0].isoformat(), "end": dates[-1].isoformat(), "trading_days": len(dates)},
        "headline": {
            "total_return_pct": replay["total_return_pct"],
            "cagr_pct": round(cagr, 3),
            "win_rate_pct": replay["realized_exit_win_rate_pct"],
            "max_drawdown_pct": replay["max_drawdown_pct"],
            "profit_factor": replay["realized_profit_factor"],
            "average_exposure_pct": replay["average_exposure_pct"],
            "exposure_normalized_log_cagr_pct_theoretical_not_actionable": round(exposure_normalized_log_cagr, 3),
            "transactions": replay["transactions"],
            "buy_legs": len(buy_transactions),
            "sell_legs": len(sell_transactions),
            "strict_entry_blocked_days": replay["strict_entry_blocked_days"],
            "skipped_buys": replay["skipped_buys"],
            "trend_skipped_chase": replay["trend_skipped_chase"],
            "trend_skipped_hot": replay["trend_skipped_hot"],
            "strategy_entry_skips": replay["strategy_entry_skips"],
            "entry_gate_skips": replay["entry_gate_skips"],
            "strategy_position_limit_skips": replay["strategy_position_limit_skips"],
        },
        "capital_utilization": {
            "exposure_pct": summarize_values(exposures),
            "positions": summarize_values([float(value) for value in positions]),
            "days_at_position_cap_18": sum(value >= 18 for value in positions),
            "exposure_buckets": exposure_buckets,
        },
        "route_summary": route_summary,
        "year_breakdown": year_rows,
        "strategy_attribution": strategy_attr,
        "exit_reason_attribution": reason_attr,
        "concentration": {
            "total_net_realized_pnl": round(total_net_realized, 2),
            "top5_net_realized_pnl": round(top5_net, 2),
            "top10_net_realized_pnl": round(top10_net, 2),
            "top5_net_share_pct": round(top5_net / max(1e-9, total_net_realized) * 100.0, 3),
            "top10_net_share_pct": round(top10_net / max(1e-9, total_net_realized) * 100.0, 3),
            "top5_gross_profit_share_pct": round(top5_gross_profit / max(1e-9, total_gross_profit) * 100.0, 3),
            "top10_gross_profit_share_pct": round(top10_gross_profit / max(1e-9, total_gross_profit) * 100.0, 3),
            "top10_symbols": [
                {"symbol": symbol, **row} for symbol, row in symbol_ranked[:10]
            ],
            "bottom10_symbols": [
                {"symbol": symbol, **row}
                for symbol, row in sorted(symbol_attr.items(), key=lambda item: item[1]["net_realized_pnl"])[:10]
            ],
        },
        "signal_funnel": sizing_coverage,
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    h = payload["headline"]
    c = payload["capital_utilization"]
    lines = [
        "# 当前总策略收益瓶颈诊断",
        "",
        f"生成时间：{payload['generated_at']}",
        "",
        "## 结论",
        "",
        "当前策略的第一瓶颈是资金利用率和有效机会覆盖，不是胜率本身。严格单策略、弱势门和信号门槛把回撤压得很好，但也让大量资金长期闲置。第二瓶颈是子策略贡献不均：趋势回调与小市值反转承担主要收益，其他状态缺少同等级的独立收益源。第三瓶颈是结果对少数强行情、少数大赢家和成交质量仍较敏感。",
        "",
        "## 当前基线",
        "",
        f"- 完整期累计收益：{h['total_return_pct']:+.2f}%",
        f"- 折算年化：{h['cagr_pct']:.2f}%",
        f"- 胜率 / 最大回撤 / PF：{h['win_rate_pct']:.2f}% / {h['max_drawdown_pct']:.2f}% / {h['profit_factor']:.3f}",
        f"- 平均在场资金：{h['average_exposure_pct']:.2f}%",
        "",
        "## 资金利用率",
        "",
        f"- 暴露中位数：{c['exposure_pct']['median']:.2f}%；75分位：{c['exposure_pct']['p75']:.2f}%；90分位：{c['exposure_pct']['p90']:.2f}%。",
        f"- 空仓或近似空仓日：{c['exposure_buckets']['zero_or_1pct']['days']}天，占{c['exposure_buckets']['zero_or_1pct']['pct']:.2f}%。",
        f"- 仓位达到18只上限：{c['days_at_position_cap_18']}天。",
        "- 暴露归一化年化只是一项数学上限诊断，不能当作可实现收益；低暴露日恰恰往往是低质量市场，强行补满会改变胜率与回撤。",
        "",
        "## 逐年表现",
        "",
        "|年份|收益|平均在场资金|近似空仓日|主要运行状态|",
        "|---:|---:|---:|---:|---|",
    ]
    for row in year_rows:
        lines.append(
            f"|{row['year']}|{row['return_pct']:+.2f}%|{row['average_exposure_pct']:.2f}%|{row['zero_exposure_days_pct']:.2f}%|{row['dominant_route']}|"
        )
    lines.extend((
        "",
        "## 子策略贡献",
        "",
        "|子策略|卖出批次|胜率|已实现净利润|PF|",
        "|---|---:|---:|---:|---:|",
    ))
    for strategy, row in strategy_attr.items():
        lines.append(
            f"|{STRATEGY_LABELS.get(strategy, strategy)}|{row['sell_legs']}|{row['win_rate_pct']:.2f}%|{row['net_realized_pnl']:+.0f}|{row['profit_factor']:.3f}|"
        )
    lines.extend((
        "",
        "## 集中度与执行敏感性",
        "",
        f"- 前5只股票贡献已实现净利润的{payload['concentration']['top5_net_share_pct']:.2f}%，前10只贡献{payload['concentration']['top10_net_share_pct']:.2f}%。",
        f"- 严格换仓阻塞{h['strict_entry_blocked_days']}天；跳过买入{h['skipped_buys']}次；趋势过热/追价过滤分别跳过{h['trend_skipped_hot']} / {h['trend_skipped_chase']}次。",
        "- 历史稳健性报告中的滑点、延迟、漏单与股票池偏差仍需与本诊断一起解释，不能只看零滑点累计收益。",
        "",
        "## 诊断排序",
        "",
        "1. 资金利用率低，但这是风险门控的直接代价，不能靠全时段粗暴加仓解决。",
        "2. 2022—2024缺少能稳定接棒的独立收益源；这是当前最值得研究的真实策略空窗。",
        "3. 子策略强弱差距大，运行到弱子策略时机会成本高。",
        "4. 选股排名仍依赖冻结技术候选，活跃度与倍量主要只调仓位，尚未形成新的独立候选发现器。",
        "5. 回测对成交摩擦、信号延迟、幸存者股票池和前复权涨停识别敏感，名义收益高于可实盘预期。",
        "6. 年化200%与当前11.5%回撤目标并不在同一风险等级；若不使用杠杆，必须获得更多互不相关的高质量机会，而不是继续挤压同一套参数。",
    ))
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(json.dumps({
        "output": str(OUTPUT),
        "report": str(REPORT),
        "headline": payload["headline"],
        "capital_utilization": payload["capital_utilization"],
        "route_summary": payload["route_summary"],
        "year_breakdown": payload["year_breakdown"],
        "strategy_attribution": payload["strategy_attribution"],
        "concentration": payload["concentration"],
        "signal_funnel": payload["signal_funnel"],
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
