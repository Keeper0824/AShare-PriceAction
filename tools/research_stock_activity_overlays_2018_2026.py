from __future__ import annotations

import json
import sys
from dataclasses import dataclass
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
from backtest_total_trend_exit_2018_2026 import run_variant  # noqa: E402
from optimize_recent_full_board_overlay import FINAL_RULE, INITIAL_CASH  # noqa: E402
from optimize_recent_priority_route_overlays import Candidate, apply as apply_fade  # noqa: E402
from run_full_a_share_strict_controlled_validation import load_inputs as load_full_inputs  # noqa: E402
from run_optimized_board_overlay_matrix import optimized_sources  # noqa: E402
from backtest_total_trend_exit_2018_2026 import load_inputs as load_main_inputs  # noqa: E402
from validate_dual_confirmation_general_repair import apply as apply_general_guards  # noqa: E402


OUTPUT = ROOT / "reports" / "stock_activity_overlay_research_2018_2026.json"
REPORT = ROOT / "docs" / "涨停活跃度与热度选股改进测试_2026-08-20.md"
STRATEGIES = ("trend", "range", "fast", "crowd", "small")
LABELS = {
    "trend": "趋势回调",
    "range": "横盘轮动",
    "fast": "快速突破",
    "crowd": "抱团龙头动量",
    "small": "小市值反转",
}
TRAIN_END = date(2025, 9, 30)
HOLDOUT_START = date(2025, 10, 1)
FOCUS_START = date(2024, 10, 10)


@dataclass(frozen=True)
class Gate:
    name: str
    mode: str = "none"
    year_days: int = 252
    year_limit_count: int = 0
    month_limit_count: int = 0
    heat_top_n: int = 0
    targets: tuple[str, ...] = ("trend", "range", "fast", "crowd")


def finalized_weights(market: Any, dates: tuple[date, ...], sources: dict[str, Any], weights: np.ndarray) -> tuple[np.ndarray, Any]:
    state = _build_state_timeline(dates, sources, market=market)
    output, _ = apply_general_guards(weights, state, 2, 1)
    fade = Candidate("fast_fade", "fast_fade", 4.0, 0.50, -4.0, 1, "cash")
    output, _ = apply_fade(fade, output, state)
    return output, state


def _percentiles(values: np.ndarray, valid: np.ndarray) -> np.ndarray:
    output = np.zeros(values.shape, dtype=np.float32)
    indices = np.flatnonzero(valid & np.isfinite(values))
    if indices.size <= 1:
        return output
    order = indices[np.argsort(values[indices], kind="stable")]
    output[order] = np.linspace(0.0, 1.0, order.size, dtype=np.float32)
    return output


class ActivityFeatures:
    """Point-in-time activity features; an entry on T only sees data through T-1."""

    def __init__(self, market: Any, dates: tuple[date, ...]) -> None:
        self.market = market
        self.rows = {current: max(0, int(market.date_index[current]) - 1) for current in dates}
        close = np.asarray(market.close, dtype=np.float64)
        amount = np.asarray(market.amount, dtype=np.float64)
        cap = np.asarray(market.cap, dtype=np.float64)
        symbols = np.asarray([str(item) for item in market.symbols], dtype=object)
        previous = np.roll(close, 1, axis=0)
        returns = np.divide(close, previous, out=np.full_like(close, np.nan), where=previous > 0) - 1.0
        returns[0] = np.nan
        st = np.asarray(market.is_st, dtype=bool)
        if st.ndim == 1:
            st = np.broadcast_to(st, close.shape)
        board20 = np.asarray([item.startswith(("300", "301", "688", "689")) for item in symbols])
        board20 = np.broadcast_to(board20, close.shape)
        dates_array = np.asarray(market.dates)
        reform = np.asarray([item >= date(2020, 8, 24) for item in dates_array])[:, None]
        twenty_limit = board20 & (reform | np.asarray([item.startswith(("688", "689")) for item in symbols])[None, :])
        threshold = np.where(st, 0.047, np.where(twenty_limit, 0.195, 0.095))
        ceiling = np.where(st, 0.07, np.where(twenty_limit, 0.22, 0.12))
        valid = np.isfinite(returns) & np.isfinite(close) & (close > 0) & np.isfinite(amount) & (amount > 0)
        limit_up = valid & (returns >= threshold) & (returns <= ceiling)
        cumulative = np.cumsum(limit_up, axis=0, dtype=np.int16)

        self.limit_counts: dict[int, dict[int, np.ndarray]] = {22: {}, 120: {}, 180: {}, 252: {}}
        unique_rows = sorted(set(self.rows.values()))
        for row in unique_rows:
            for window in self.limit_counts:
                before = cumulative[row - window] if row >= window else 0
                self.limit_counts[window][row] = (cumulative[row] - before).astype(np.int16, copy=False)

        self.heat_rank: dict[int, np.ndarray] = {}
        amount_cumulative = np.nancumsum(np.where(np.isfinite(amount), amount, 0.0), axis=0)
        for row in unique_rows:
            start = max(0, row - 19)
            total = amount_cumulative[row] - (amount_cumulative[start - 1] if start else 0.0)
            mean20 = total / max(1, row - start + 1)
            amount_ratio = np.divide(amount[row], mean20, out=np.zeros_like(mean20), where=mean20 > 0)
            turnover = np.divide(amount[row], cap[row], out=np.zeros_like(cap[row]), where=cap[row] > 0)
            prior5 = close[max(0, row - 5)]
            move5 = np.abs(np.divide(close[row], prior5, out=np.ones_like(prior5), where=prior5 > 0) - 1.0)
            row_valid = valid[row] & np.isfinite(cap[row]) & (cap[row] > 0)
            score = (
                0.35 * _percentiles(np.log1p(np.maximum(0.0, amount[row])), row_valid)
                + 0.25 * _percentiles(turnover, row_valid)
                + 0.20 * _percentiles(amount_ratio, row_valid)
                + 0.10 * _percentiles(move5, row_valid)
                + 0.10 * _percentiles(self.limit_counts[22][row].astype(float), row_valid)
            )
            ranks = np.full(close.shape[1], 32767, dtype=np.int16)
            indices = np.flatnonzero(row_valid)
            order = indices[np.argsort(score[indices], kind="stable")[::-1]]
            ranks[order] = np.arange(1, order.size + 1, dtype=np.int16)
            self.heat_rank[row] = ranks

    def values(self, trading_date: date, symbol: str, year_days: int = 252) -> tuple[int, int, int]:
        row = self.rows.get(trading_date)
        column = self.market.symbol_index.get(symbol)
        if row is None or column is None:
            return 0, 0, 32767
        return (
            int(self.limit_counts[year_days][row][column]),
            int(self.limit_counts[22][row][column]),
            int(self.heat_rank[row][column]),
        )


def make_gate(features: ActivityFeatures, gate: Gate):
    targets = set(gate.targets)

    def accepted(strategy: str, trading_date: date, symbol: str) -> bool:
        if gate.mode == "none" or gate.mode.startswith("score_") or strategy not in targets:
            return True
        year_count, month_count, heat_rank = features.values(trading_date, symbol, gate.year_days)
        year_ok = gate.year_limit_count <= 0 or year_count >= gate.year_limit_count
        month_ok = gate.month_limit_count <= 0 or month_count >= gate.month_limit_count
        heat_ok = gate.heat_top_n <= 0 or heat_rank <= gate.heat_top_n
        if gate.mode == "limit":
            return year_ok and month_ok
        if gate.mode == "heat":
            return heat_ok
        if gate.mode == "and":
            return year_ok and month_ok and heat_ok
        if gate.mode == "vote2":
            checks = []
            if gate.year_limit_count > 0:
                checks.append(year_ok)
            if gate.month_limit_count > 0:
                checks.append(month_ok)
            if gate.heat_top_n > 0:
                checks.append(heat_ok)
            return sum(checks) >= min(2, len(checks))
        raise ValueError(gate.mode)

    return accepted


def make_priority(features: ActivityFeatures, gate: Gate):
    targets = set(gate.targets)

    def priority(strategy: str, trading_date: date, symbol: str) -> float:
        if not gate.mode.startswith("score_") or strategy not in targets:
            return 0.0
        year_count, month_count, heat_rank = features.values(trading_date, symbol, gate.year_days)
        limit_score = min(1.0, year_count / max(1.0, float(gate.year_limit_count or 8)))
        recent_score = 1.0 if month_count >= max(1, gate.month_limit_count) else 0.0
        heat_score = max(0.0, 1.0 - (heat_rank - 1) / max(1.0, float(gate.heat_top_n or 500)))
        if gate.mode == "score_limit":
            return limit_score + recent_score
        if gate.mode == "score_heat":
            return heat_score
        if gate.mode == "score_combined":
            return limit_score + recent_score + heat_score
        raise ValueError(gate.mode)

    return priority


def _period(result: dict[str, Any], start: date, end: date) -> dict[str, float]:
    curve = [item for item in result["equity_curve"] if start <= date.fromisoformat(str(item["date"])[:10]) <= end]
    if not curve:
        return {"return_pct": 0.0, "win_rate_pct": 0.0, "max_drawdown_pct": 0.0, "profit_factor": 0.0}
    equity = np.asarray([float(item["equity"]) for item in curve])
    peak = np.maximum.accumulate(equity)
    drawdown = np.divide(peak - equity, peak, out=np.zeros_like(equity), where=peak > 0) * 100.0
    sells = [
        float(item["realized_pnl"])
        for item in result.get("transaction_details") or ()
        if item.get("side") == "SELL"
        and item.get("realized_pnl") is not None
        and start <= date.fromisoformat(str(item["date"])[:10]) <= end
    ]
    profit = sum(item for item in sells if item > 0)
    loss = -sum(item for item in sells if item < 0)
    return {
        "return_pct": round((equity[-1] / equity[0] - 1.0) * 100.0, 4),
        "win_rate_pct": round(sum(item > 0 for item in sells) / len(sells) * 100.0, 3) if sells else 0.0,
        "max_drawdown_pct": round(float(drawdown.max()), 4),
        "profit_factor": round(profit / loss, 4) if loss else 0.0,
    }


def _strategy_attribution(result: dict[str, Any]) -> dict[str, dict[str, float]]:
    output: dict[str, dict[str, float]] = {}
    for strategy in STRATEGIES:
        sells = [
            float(item["realized_pnl"])
            for item in result.get("transaction_details") or ()
            if item.get("side") == "SELL" and item.get("strategy") == strategy and item.get("realized_pnl") is not None
        ]
        profit = sum(item for item in sells if item > 0)
        loss = -sum(item for item in sells if item < 0)
        output[strategy] = {
            "sell_batches": len(sells),
            "win_rate_pct": round(sum(item > 0 for item in sells) / len(sells) * 100.0, 3) if sells else 0.0,
            "profit_factor": round(profit / loss, 4) if loss else 0.0,
            "realized_pnl": round(sum(sells), 2),
        }
    return output


def compact(result: dict[str, Any], dates: tuple[date, ...]) -> dict[str, Any]:
    return {
        "total_return_pct": result["total_return_pct"],
        "win_rate_pct": result["realized_exit_win_rate_pct"],
        "max_drawdown_pct": result["max_drawdown_pct"],
        "profit_factor": result["realized_profit_factor"],
        "average_exposure_pct": result.get("average_exposure_pct"),
        "entry_gate_skips": result.get("entry_gate_skips"),
        "entry_gate_strategy_skips": result.get("entry_gate_strategy_skips"),
        "train": _period(result, dates[0], TRAIN_END),
        "holdout": _period(result, HOLDOUT_START, dates[-1]),
        "focus": _period(result, FOCUS_START, dates[-1]),
        "by_strategy": _strategy_attribution(result),
        "year_breakdown": result.get("year_breakdown") or [],
    }


def gates() -> list[Gate]:
    output = [Gate("baseline")]
    for days in (120, 180, 252):
        for count in (4, 6, 8, 10):
            output.append(Gate(f"limit_{days}d_{count}_recent1", "limit", days, count, 1))
    output.append(Gate("recent22d_1", "limit", 252, 0, 1))
    for top in (50, 100, 200, 300, 500):
        output.append(Gate(f"heat_proxy_top{top}", "heat", heat_top_n=top))
    output.extend(
        (
            Gate("score_limit_y8_m1", "score_limit", 252, 8, 1),
            Gate("score_heat500", "score_heat", heat_top_n=500),
            Gate("score_combined_y8_m1_h500", "score_combined", 252, 8, 1, 500),
        )
    )
    for count in (6, 8, 10):
        for top in (100, 200, 300):
            output.append(Gate(f"activity_vote2_y{count}_m1_h{top}", "vote2", 252, count, 1, top))
            output.append(Gate(f"activity_and_y{count}_m1_h{top}", "and", 252, count, 1, top))
    for strategy in STRATEGIES:
        target = (strategy,)
        output.extend(
            (
                Gate(f"{strategy}__limit_y8_m1", "limit", 252, 8, 1, targets=target),
                Gate(f"{strategy}__heat100", "heat", heat_top_n=100, targets=target),
                Gate(f"{strategy}__vote2_y8_m1_h200", "vote2", 252, 8, 1, 200, target),
                Gate(f"{strategy}__score_combined", "score_combined", 252, 8, 1, 500, target),
            )
        )
    return output


def _write_report(payload: dict[str, Any]) -> None:
    baseline = payload["results"][0]
    ranked = sorted(payload["results"][1:], key=lambda item: (item["metrics"]["total_return_pct"], item["metrics"]["win_rate_pct"]), reverse=True)
    lines = [
        "# 涨停活跃度与热度选股改进测试",
        "",
        f"生成时间：{payload['generated_at']}",
        "",
        "## 口径",
        "",
        "- 所有入场特征只使用买入日前一交易日及更早的数据，没有使用未来行情。",
        "- ‘涨停’用所属板块和当时ST状态对应的日涨幅阈值近似识别；采用前复权数据，因此避开依赖未复权整数涨停价的错误判断。",
        "- ‘热度代理榜’不是同花顺原始热榜。它用当时已知的成交额、换手、放量、近5日波动和近月涨停合成，仅验证‘市场关注度是否值得加入’。没有同花顺历史快照时，不能声称完成了原榜回测。",
        "- 默认不改小市值反转；小市值只做单独对照，因为热度过滤会天然排斥它要捕捉的低关注小票。",
        "",
        "## 当前基线",
        "",
        f"累计收益 {baseline['metrics']['total_return_pct']:+.2f}%，胜率 {baseline['metrics']['win_rate_pct']:.2f}%，最大回撤 {baseline['metrics']['max_drawdown_pct']:.2f}%，PF {baseline['metrics']['profit_factor']:.3f}。",
        "",
        "## 累计收益最高的十个研究方案（尚未自动应用）",
        "",
        "|方案|累计收益|胜率|最大回撤|PF|重点期|留出期|过滤买单|",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for item in ranked[:10]:
        metric = item["metrics"]
        lines.append(
            f"|{item['gate']['name']}|{metric['total_return_pct']:+.2f}%|{metric['win_rate_pct']:.2f}%|{metric['max_drawdown_pct']:.2f}%|{metric['profit_factor']:.3f}|{metric['focus']['return_pct']:+.2f}%|{metric['holdout']['return_pct']:+.2f}%|{metric['entry_gate_skips']}|"
        )
    lines.extend(("", "## 五个子策略的固定建议条件对照", "", "|子策略|条件|累计收益|胜率|回撤|PF|该策略过滤数|", "|---|---|---:|---:|---:|---:|---:|"))
    by_name = {item["gate"]["name"]: item for item in payload["results"]}
    for strategy in STRATEGIES:
        for suffix in ("limit_y8_m1", "heat100", "vote2_y8_m1_h200", "score_combined"):
            item = by_name[f"{strategy}__{suffix}"]
            metric = item["metrics"]
            lines.append(
                f"|{LABELS[strategy]}|{suffix}|{metric['total_return_pct']:+.2f}%|{metric['win_rate_pct']:.2f}%|{metric['max_drawdown_pct']:.2f}%|{metric['profit_factor']:.3f}|{metric['entry_gate_strategy_skips'].get(strategy, 0)}|"
            )
    lines.extend(("", "## 应用纪律", "", "只有同时满足以下条件才建议进入平台：完整期累计收益不明显受损、留出期没有反向崩坏、重点期改善、回撤和PF至少不恶化到不可接受。精确同花顺热榜在取得历史授权数据前只允许作为实时提示，不允许拿代理榜结果冒充。", ""))
    REPORT.write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    market, dates, sources, weights = load_main_inputs()
    weights, state = finalized_weights(market, dates, sources, weights)
    features = ActivityFeatures(market, dates)
    results = []
    for index, gate in enumerate(gates(), 1):
        print(f"[{index:02d}] {gate.name}", flush=True)
        replay = run_variant(
            FINAL_RULE,
            market=market,
            dates=dates,
            source_results=sources,
            weights=weights,
            max_positions=18,
            switch_mode="strict",
            initial_cash=INITIAL_CASH,
            entry_gate=make_gate(features, gate),
            entry_priority=make_priority(features, gate),
        )
        results.append({"gate": gate.__dict__, "metrics": compact(replay, dates)})

    # Confirm the best main-board overlay on the permission-expanded source set.
    full_market, full_dates, full_sources, _full_weights, full_context = load_full_inputs()
    optimized, _ = optimized_sources(
        sources,
        full_sources,
        dates,
        state,
        full_context["state"],
        full_offset=len(full_dates) - len(dates),
        min_date="2018-01-01",
    )
    ranked = sorted(results[1:], key=lambda item: (item["metrics"]["total_return_pct"], item["metrics"]["win_rate_pct"]), reverse=True)
    best_gate_dict = ranked[0]["gate"]
    best_gate = Gate(**best_gate_dict)
    full_features = ActivityFeatures(full_market, dates)
    expanded = run_variant(
        FINAL_RULE,
        market=full_market,
        dates=dates,
        source_results=optimized,
        weights=weights,
        max_positions=18,
        switch_mode="strict",
        initial_cash=INITIAL_CASH,
        entry_gate=make_gate(full_features, best_gate),
        entry_priority=make_priority(full_features, best_gate),
    )
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "period": {"start": dates[0].isoformat(), "end": dates[-1].isoformat()},
        "feature_cutoff": "T日买入只使用T-1及更早数据",
        "heat_data_status": "无同花顺历史每日热榜快照；使用可回放活跃关注代理榜，不冒充原榜",
        "results": results,
        "best_main_gate_expanded_permission_check": {
            "gate": best_gate.__dict__,
            "metrics": compact(expanded, dates),
        },
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    _write_report(payload)
    print(json.dumps({"output": str(OUTPUT), "report": str(REPORT), "best": ranked[0]}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
