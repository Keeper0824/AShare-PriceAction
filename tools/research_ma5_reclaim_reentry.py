from __future__ import annotations

import json
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable

import numpy as np


ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT, ROOT / "tools", ROOT / ".deps"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from research_price_action_29_documents import OverlayCase  # noqa: E402
from stress_price_action_priority_candidate import _modern_context, _run_modern  # noqa: E402


OUTPUT = ROOT / "reports" / "ma5_reclaim_reentry_research.json"
REPORT = ROOT / "docs" / "MA5跌破退出_X日站回回补测试_2026-08-25.md"
CURRENT_CASE = OverlayCase(
    "trend_fast_priority",
    "趋势回调与快速突破内部按价格行为质量重排",
    "baseline",
    priority=True,
    priority_strategies=("trend", "fast"),
)
ALL = ("trend", "range", "fast", "crowd", "small")
TARGETS = (
    ("trend", "仅趋势回调", ("trend",)),
    ("trend_fast", "趋势回调＋快速突破", ("trend", "fast")),
    ("all", "五策略", ALL),
)
ENTRY_MODES = (
    ("fresh", "前一日刚上穿", 1),
    ("recent3", "近3日曾上穿且仍在MA5上", 3),
    ("recent5", "近5日曾上穿且仍在MA5上", 5),
    ("above", "当前位于MA5上方", 0),
)
WINDOWS = (3, 5, 7, 10)


def _ma5(market: Any, row: int, column: int) -> float | None:
    if row < 4:
        return None
    sample = np.asarray(market.close[row - 4 : row + 1, column], dtype=float)
    if sample.size != 5 or not np.all(np.isfinite(sample) & (sample > 0)):
        return None
    return float(sample.mean())


def build_entry_gate(
    market: Any,
    targets: tuple[str, ...],
    lookback_days: int,
) -> Callable[[str, date, str], bool]:
    target_set = set(targets)

    def allowed(strategy: str, trading_date: date, symbol: str) -> bool:
        if strategy not in target_set:
            return True
        execution_row = market.date_index.get(trading_date)
        column = market.symbol_index.get(symbol)
        if execution_row is None or column is None:
            return False
        signal_row = execution_row - 1
        close = float(market.close[signal_row, column]) if signal_row >= 0 else np.nan
        average = _ma5(market, signal_row, column)
        if average is None or not np.isfinite(close) or close <= average:
            return False
        if lookback_days <= 0:
            return True
        for offset in range(max(1, int(lookback_days))):
            cross_row = signal_row - offset
            if cross_row <= 0:
                break
            current_close = float(market.close[cross_row, column])
            previous_close = float(market.close[cross_row - 1, column])
            current_ma = _ma5(market, cross_row, column)
            previous_ma = _ma5(market, cross_row - 1, column)
            if (
                current_ma is not None
                and previous_ma is not None
                and np.isfinite(current_close)
                and np.isfinite(previous_close)
                and current_close > current_ma
                and previous_close <= previous_ma
            ):
                return True
        return False

    return allowed


def _compact(metric: dict[str, Any]) -> dict[str, Any]:
    return {
        "total_return_pct": metric["total_return_pct"],
        "win_rate_pct": metric["win_rate_pct"],
        "max_drawdown_pct": metric["max_drawdown_pct"],
        "profit_factor": metric["profit_factor"],
        "average_exposure_pct": metric["average_exposure_pct"],
        "transactions": metric["transactions"],
        "train": metric["train"],
        "holdout": metric["holdout"],
        "focus": metric["focus"],
    }


def _baseline(context: tuple[Any, ...], capital: float) -> dict[str, Any]:
    row = _run_modern(
        context,
        label="current_production",
        candidate=True,
        capital=capital,
        slippage=0.0,
        candidate_case=CURRENT_CASE,
        trend_profit_trail_activate_pct=25.0,
        trend_profit_trail_giveback_pct=15.0,
    )
    return {"capital": capital, "metrics": _compact(row["metrics"])}


def _run_case(
    context: tuple[Any, ...],
    *,
    key: str,
    target_label: str,
    targets: tuple[str, ...],
    entry_label: str,
    entry_lookback: int,
    window: int,
    capital: float,
    include_replay: bool,
) -> dict[str, Any]:
    market = context[0]
    row = _run_modern(
        context,
        label=key,
        candidate=True,
        capital=capital,
        slippage=0.0,
        candidate_case=CURRENT_CASE,
        trend_profit_trail_activate_pct=25.0,
        trend_profit_trail_giveback_pct=15.0,
        ma_scale_strategies=targets,
        ma_scale_fast_period=5,
        ma_scale_slow_period=10,
        ma_scale_reentry=False,
        ma_scale_replace_profit_exits=False,
        ma_scale_fast_full_exit=True,
        ma_fast_reentry_window_days=window,
        ma_fast_reentry_max_chase_pct=1.5,
        extra_entry_gate=build_entry_gate(market, targets, entry_lookback),
        include_replay=include_replay,
    )
    replay = row.pop("replay", None)
    output = {
        "key": key,
        "description": f"{target_label}：{entry_label}，跌破MA5退出，{window}日内站回回补",
        "capital": capital,
        "targets": list(targets),
        "entry_lookback_days": entry_lookback,
        "reentry_window_days": window,
        "reentry_max_chase_pct": 1.5,
        "metrics": _compact(row["metrics"]),
    }
    if replay is not None:
        output["entry_gate_skips"] = replay.get("entry_gate_strategy_skips", {})
        output["ma_stats"] = replay.get("ma_scale_stats", {})
        output["year_breakdown"] = replay.get("year_breakdown", [])
        output["audit"] = _audit(replay, market, set(targets), entry_lookback, window)
    return output


def _audit(
    replay: dict[str, Any],
    market: Any,
    targets: set[str],
    entry_lookback: int,
    window: int,
) -> dict[str, Any]:
    gate = build_entry_gate(market, tuple(targets), entry_lookback)
    initial_entries = 0
    reentries = 0
    exits = 0
    violations: list[dict[str, Any]] = []
    for transaction in replay.get("transaction_details", ()):
        strategy = str(transaction.get("strategy") or "")
        symbol = str(transaction.get("symbol") or "")
        if strategy not in targets:
            continue
        side = str(transaction.get("side") or "")
        overlay = str(transaction.get("overlay") or "")
        trading_date = date.fromisoformat(str(transaction["date"]))
        if side == "BUY" and overlay == "ma_fast_reclaim":
            reentries += 1
            signal_date = date.fromisoformat(str(transaction.get("signal_date")))
            row = market.date_index.get(signal_date)
            column = market.symbol_index.get(symbol)
            days_after = int(transaction.get("reentry_days_after_exit") or 0)
            valid = trading_date > signal_date and 1 <= days_after <= window
            if row is None or column is None:
                valid = False
            else:
                close = float(market.close[row, column])
                average = _ma5(market, row, column)
                valid = valid and average is not None and close >= average
            if not valid:
                violations.append({"kind": "reentry", "transaction": transaction})
        elif side == "BUY":
            initial_entries += 1
            if not gate(strategy, trading_date, symbol):
                violations.append({"kind": "initial_entry", "transaction": transaction})
        if side == "SELL" and overlay == "ma5_ma10_scale":
            exits += 1
            signal_date = date.fromisoformat(str(transaction.get("signal_date")))
            row = market.date_index.get(signal_date)
            column = market.symbol_index.get(symbol)
            valid = trading_date > signal_date
            if row is None or column is None:
                valid = False
            else:
                close = float(market.close[row, column])
                average = _ma5(market, row, column)
                valid = valid and average is not None and close < average
            if not valid:
                violations.append({"kind": "exit", "transaction": transaction})
    return {
        "initial_entries_checked": initial_entries,
        "reentries_checked": reentries,
        "exits_checked": exits,
        "violations": len(violations),
        "samples": violations[:10],
    }


def _rank(row: dict[str, Any]) -> tuple[float, float, float, float]:
    metric = row["metrics"]
    return (
        float(metric["total_return_pct"]),
        float(metric["win_rate_pct"]),
        -float(metric["max_drawdown_pct"]),
        float(metric["profit_factor"]),
    )


def _delta(row: dict[str, Any], baseline: dict[str, Any]) -> dict[str, float]:
    metric = row["metrics"]
    base = baseline["metrics"]
    return {
        "return_pct_points": round(metric["total_return_pct"] - base["total_return_pct"], 4),
        "win_rate_pct_points": round(metric["win_rate_pct"] - base["win_rate_pct"], 4),
        "drawdown_pct_points": round(metric["max_drawdown_pct"] - base["max_drawdown_pct"], 4),
        "profit_factor": round(metric["profit_factor"] - base["profit_factor"], 4),
        "focus_return_pct_points": round(
            metric["focus"]["return_pct"] - base["focus"]["return_pct"], 4
        ),
    }


def _write_report(payload: dict[str, Any]) -> None:
    base = payload["baseline_500k"]["metrics"]
    lines = [
        "# MA5跌破退出、X日站回回补：总策略联合测试",
        "",
        f"生成时间：{payload['generated_at']}。生产策略未覆盖。",
        "",
        "规则采用无未来数据的T/T+1口径：T日收盘跌破MA5，T+1开盘卖；卖出后的3/5/7/10个交易日内，若某日收盘重新站回MA5，则下一交易日开盘回补。计数只按交易日推进，重复扫描不会增加。回补沿用原股票已通过的评分档案，不要求再次达到完整新买评分；但市场挡位、严格单策略、资金预算、最大持仓和开盘追价不超过1.5%仍须重新检查。",
        "",
        "“适当放宽”分为三档：刚上穿；近3/5日曾上穿且仍在MA5上；只要当前在MA5上。历史趋势候选池最低原始分已经是103，缺少103分以下的时点候选，所以本轮没有伪造一个无法增加股票的‘100分回测’。",
        "",
        f"当前生产基线（50万元）：收益{base['total_return_pct']:+.2f}%，胜率{base['win_rate_pct']:.2f}%，回撤{base['max_drawdown_pct']:.3f}%，PF {base['profit_factor']:.3f}。",
        "",
        "## 50万元全网格（按收益优先）",
        "",
        "|方案|收益|胜率|回撤|PF|训练|留出|重点期|平均仓位|",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in sorted(payload["grid_500k"], key=_rank, reverse=True):
        metric = row["metrics"]
        lines.append(
            f"|{row['description']}|{metric['total_return_pct']:+.2f}%|"
            f"{metric['win_rate_pct']:.2f}%|{metric['max_drawdown_pct']:.3f}%|"
            f"{metric['profit_factor']:.3f}|{metric['train']['return_pct']:+.2f}%|"
            f"{metric['holdout']['return_pct']:+.2f}%|{metric['focus']['return_pct']:+.2f}%|"
            f"{metric['average_exposure_pct']:.2f}%|"
        )
    lines.extend((
        "",
        "## 5万元复核",
        "",
        "|方案|收益|胜率|回撤|PF|重点期|平均仓位|",
        "|---|---:|---:|---:|---:|---:|---:|",
    ))
    for row in sorted(payload["finalists_50k"], key=_rank, reverse=True):
        metric = row["metrics"]
        lines.append(
            f"|{row['description']}|{metric['total_return_pct']:+.2f}%|"
            f"{metric['win_rate_pct']:.2f}%|{metric['max_drawdown_pct']:.3f}%|"
            f"{metric['profit_factor']:.3f}|{metric['focus']['return_pct']:+.2f}%|"
            f"{metric['average_exposure_pct']:.2f}%|"
        )
    lines.extend(("", "## 结论", "", payload["decision"]["summary"], "", payload["decision"]["detail"], ""))
    REPORT.write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    context = _modern_context()
    baseline_500 = _baseline(context, 500_000.0)
    baseline_50 = _baseline(context, 50_000.0)
    grid: list[dict[str, Any]] = []
    combinations: list[tuple[str, str, tuple[str, ...], str, str, int, int]] = []
    for target_key, target_label, targets in TARGETS:
        for entry_key, entry_label, entry_lookback in ENTRY_MODES:
            for window in WINDOWS:
                combinations.append((target_key, target_label, targets, entry_key, entry_label, entry_lookback, window))
    for index, item in enumerate(combinations, 1):
        target_key, target_label, targets, entry_key, entry_label, entry_lookback, window = item
        key = f"{target_key}_{entry_key}_x{window}"
        row = _run_case(
            context,
            key=key,
            target_label=target_label,
            targets=targets,
            entry_label=entry_label,
            entry_lookback=entry_lookback,
            window=window,
            capital=500_000.0,
            include_replay=False,
        )
        row["delta"] = _delta(row, baseline_500)
        grid.append(row)
        metric = row["metrics"]
        print(
            f"[{index:02d}/{len(combinations)}] {row['description']}："
            f"{metric['total_return_pct']:+.2f}% DD{metric['max_drawdown_pct']:.2f}% "
            f"PF{metric['profit_factor']:.3f}",
            flush=True,
        )

    # Recheck the best two in each target family plus the global top two at
    # the user's actual 50k scale, retaining full transactions for audit.
    finalist_keys: set[str] = set()
    for target_key, _label, _targets in TARGETS:
        family = sorted(
            (row for row in grid if row["key"].startswith(f"{target_key}_")),
            key=_rank,
            reverse=True,
        )
        finalist_keys.update(row["key"] for row in family[:2])
    finalist_keys.update(row["key"] for row in sorted(grid, key=_rank, reverse=True)[:2])
    combo_map = {
        f"{target_key}_{entry_key}_x{window}": item
        for item in combinations
        for target_key, _target_label, _targets, entry_key, _entry_label, _lookback, window in (item,)
    }
    finalists_50: list[dict[str, Any]] = []
    audited_500: list[dict[str, Any]] = []
    for key in sorted(finalist_keys):
        target_key, target_label, targets, entry_key, entry_label, entry_lookback, window = combo_map[key]
        row_50 = _run_case(
            context,
            key=key,
            target_label=target_label,
            targets=targets,
            entry_label=entry_label,
            entry_lookback=entry_lookback,
            window=window,
            capital=50_000.0,
            include_replay=True,
        )
        row_50["delta"] = _delta(row_50, baseline_50)
        finalists_50.append(row_50)
        row_500 = _run_case(
            context,
            key=key,
            target_label=target_label,
            targets=targets,
            entry_label=entry_label,
            entry_lookback=entry_lookback,
            window=window,
            capital=500_000.0,
            include_replay=True,
        )
        row_500["delta"] = _delta(row_500, baseline_500)
        audited_500.append(row_500)

    best = max(grid, key=_rank)
    best_metric = best["metrics"]
    improves = (
        best_metric["total_return_pct"] > baseline_500["metrics"]["total_return_pct"]
        and best_metric["max_drawdown_pct"] < 12.0
    )
    audits = [row["audit"] for row in audited_500 + finalists_50]
    audit_summary = {
        "initial_entries": sum(item["initial_entries_checked"] for item in audits),
        "reentries": sum(item["reentries_checked"] for item in audits),
        "exits": sum(item["exits_checked"] for item in audits),
        "violations": sum(item["violations"] for item in audits),
    }
    if improves:
        summary = f"找到优于当前基线且回撤低于12%的候选：{best['description']}。"
        detail = "先保留为候选；本次请求是测试，未自动覆盖生产策略。"
    else:
        summary = f"最优测试为{best['description']}，但没有同时超过当前基线收益并守住12%回撤，因此不应用。"
        detail = "MA5适合作为部分策略的节奏过滤，但仍不能用一条均线统一接管五个风格不同的子策略。"
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "period": {"start": context[1][0].isoformat(), "end": context[1][-1].isoformat()},
        "baseline_500k": baseline_500,
        "baseline_50k": baseline_50,
        "grid_500k": grid,
        "audited_500k": audited_500,
        "finalists_50k": finalists_50,
        "audit_summary": audit_summary,
        "decision": {"applied": False, "summary": summary, "detail": detail},
        "limitations": [
            "趋势候选池在上游已截断到raw_trade_score>=103，无法用现存时点缓存诚实重建103分以下的新候选。",
            "回补免二次满分审核只适用于此前已经买过且在X日窗口内重新站回MA5的股票。",
            "使用当前前复权历史数据，仍保留既有复权与历史股票池局限。",
        ],
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    _write_report(payload)
    print(json.dumps({"best": best, "audit": audit_summary, "decision": payload["decision"]}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
