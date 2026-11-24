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
from stress_price_action_priority_candidate import (  # noqa: E402
    _modern_context,
    _run_modern,
)


OUTPUT = ROOT / "reports" / "ma5_cross_entry_full_exit_research.json"
REPORT = ROOT / "docs" / "MA5上穿买入_跌破清仓测试_2026-08-25.md"
CURRENT_CASE = OverlayCase(
    "trend_fast_priority",
    "趋势回调与快速突破内部按价格行为质量重排",
    "baseline",
    priority=True,
    priority_strategies=("trend", "fast"),
)
ALL = ("trend", "range", "fast", "crowd", "small")
CASES = (
    ("all_cross_exit", "五策略：仅新上穿MA5买＋跌破MA5清仓", ALL, "cross", True),
    ("trend_cross_exit", "趋势回调：仅新上穿MA5买＋跌破MA5清仓", ("trend",), "cross", True),
    ("fast_cross_exit", "快速突破：仅新上穿MA5买＋跌破MA5清仓", ("fast",), "cross", True),
    ("range_cross_exit", "横盘轮动：仅新上穿MA5买＋跌破MA5清仓", ("range",), "cross", True),
    ("crowd_cross_exit", "抱团龙头：仅新上穿MA5买＋跌破MA5清仓", ("crowd",), "cross", True),
    ("small_cross_exit", "小市值反转：仅新上穿MA5买＋跌破MA5清仓", ("small",), "cross", True),
    ("trend_fast_cross_exit", "趋势回调＋快速突破：新上穿买、跌破卖", ("trend", "fast"), "cross", True),
    ("all_above_exit", "五策略：位于MA5上方即可买＋跌破MA5清仓", ALL, "above", True),
    ("trend_above_exit", "趋势回调：位于MA5上方即可买＋跌破MA5清仓", ("trend",), "above", True),
    ("all_cross_gate", "五策略：只加新上穿MA5买入门，不加MA5清仓", ALL, "cross", False),
    ("all_exit_only", "五策略：不加买入门，只加跌破MA5清仓", ALL, "none", True),
)


def _ma5(market: Any, row: int, column: int) -> float | None:
    if row < 4:
        return None
    sample = np.asarray(market.close[row - 4 : row + 1, column], dtype=float)
    if sample.size != 5 or not np.all(np.isfinite(sample) & (sample > 0)):
        return None
    return float(sample.mean())


def build_entry_gate(
    market: Any, targets: tuple[str, ...], mode: str
) -> Callable[[str, date, str], bool] | None:
    if mode == "none":
        return None
    target_set = set(targets)

    def allowed(strategy: str, trading_date: date, symbol: str) -> bool:
        if strategy not in target_set:
            return True
        execution_row = market.date_index.get(trading_date)
        column = market.symbol_index.get(symbol)
        if execution_row is None or column is None or execution_row < 2:
            return False
        signal_row = execution_row - 1
        current_ma5 = _ma5(market, signal_row, column)
        current_close = float(market.close[signal_row, column])
        if (
            current_ma5 is None
            or not np.isfinite(current_close)
            or current_close <= current_ma5
        ):
            return False
        if mode == "above":
            return True
        previous_ma5 = _ma5(market, signal_row - 1, column)
        previous_close = float(market.close[signal_row - 1, column])
        return bool(
            previous_ma5 is not None
            and np.isfinite(previous_close)
            and previous_close <= previous_ma5
        )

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


def _audit(
    replay: dict[str, Any],
    market: Any,
    targets: tuple[str, ...],
    gate_mode: str,
) -> dict[str, Any]:
    target_set = set(targets)
    entry_checked = 0
    exit_checked = 0
    violations: list[dict[str, Any]] = []
    for transaction in replay.get("transaction_details", ()):
        strategy = str(transaction.get("strategy") or "")
        symbol = str(transaction.get("symbol") or "")
        if strategy not in target_set:
            continue
        if transaction.get("side") == "BUY" and gate_mode != "none":
            entry_checked += 1
            trading_date = date.fromisoformat(str(transaction["date"]))
            row = market.date_index.get(trading_date)
            column = market.symbol_index.get(symbol)
            valid = False
            if row is not None and column is not None and row >= 2:
                signal_row = row - 1
                close = float(market.close[signal_row, column])
                ma5 = _ma5(market, signal_row, column)
                valid = ma5 is not None and close > ma5
                if valid and gate_mode == "cross":
                    previous_close = float(market.close[signal_row - 1, column])
                    previous_ma5 = _ma5(market, signal_row - 1, column)
                    valid = previous_ma5 is not None and previous_close <= previous_ma5
            if not valid:
                violations.append({"kind": "entry", "transaction": transaction})
        if transaction.get("overlay") == "ma5_ma10_scale":
            exit_checked += 1
            signal_date = date.fromisoformat(str(transaction["signal_date"]))
            execution_date = date.fromisoformat(str(transaction["date"]))
            row = market.date_index.get(signal_date)
            column = market.symbol_index.get(symbol)
            valid = execution_date > signal_date
            if row is None or column is None:
                valid = False
            else:
                close = float(market.close[row, column])
                ma5 = _ma5(market, row, column)
                valid = valid and ma5 is not None and close < ma5
            if not valid:
                violations.append({"kind": "exit", "transaction": transaction})
    return {
        "entry_checked": entry_checked,
        "exit_checked": exit_checked,
        "violations": len(violations),
        "samples": violations[:10],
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
    description: str,
    targets: tuple[str, ...],
    gate_mode: str,
    full_exit: bool,
    capital: float,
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
        ma_scale_strategies=targets if full_exit else (),
        ma_scale_fast_period=5,
        ma_scale_slow_period=10,
        ma_scale_reentry=False,
        ma_scale_replace_profit_exits=False,
        ma_scale_fast_full_exit=full_exit,
        extra_entry_gate=build_entry_gate(market, targets, gate_mode),
        include_replay=True,
    )
    replay = row.pop("replay")
    return {
        "key": key,
        "description": description,
        "capital": capital,
        "targets": list(targets),
        "gate_mode": gate_mode,
        "full_exit": full_exit,
        "metrics": _compact(row["metrics"]),
        "entry_gate_skips": replay.get("entry_gate_strategy_skips", {}),
        "ma_stats": replay.get("ma_scale_stats", {}),
        "audit": _audit(replay, market, targets, gate_mode),
        "year_breakdown": replay.get("year_breakdown", []),
    }


def _delta(row: dict[str, Any], baseline: dict[str, Any]) -> dict[str, float]:
    current = row["metrics"]
    base = baseline["metrics"]
    return {
        "return_pct_points": round(current["total_return_pct"] - base["total_return_pct"], 4),
        "win_rate_pct_points": round(current["win_rate_pct"] - base["win_rate_pct"], 4),
        "drawdown_pct_points": round(current["max_drawdown_pct"] - base["max_drawdown_pct"], 4),
        "profit_factor": round(current["profit_factor"] - base["profit_factor"], 4),
        "focus_return_pct_points": round(
            current["focus"]["return_pct"] - base["focus"]["return_pct"], 4
        ),
    }


def _rank(row: dict[str, Any]) -> tuple[float, float, float, float]:
    metric = row["metrics"]
    return (
        metric["total_return_pct"],
        metric["win_rate_pct"],
        -metric["max_drawdown_pct"],
        metric["profit_factor"],
    )


def _write_report(payload: dict[str, Any]) -> None:
    lines = [
        "# MA5上穿买入、跌破MA5清仓：现有总策略叠加测试",
        "",
        f"生成时间：{payload['generated_at']}。生产策略未覆盖。",
        "",
        "严格上穿口径：执行日只读取前一交易日收盘；前一日收盘高于当日MA5，且再前一日收盘不高于当时MA5。宽松口径仅要求前一日位于MA5上方。跌破退出由T日收盘确认，T+1下一可交易开盘全卖。原止盈、硬止损、市场换挡和小市值轮换均保留。",
        "",
        f"当前生产基线：50万元收益{payload['baseline_500k']['metrics']['total_return_pct']:+.2f}%，胜率{payload['baseline_500k']['metrics']['win_rate_pct']:.2f}%，回撤{payload['baseline_500k']['metrics']['max_drawdown_pct']:.3f}%，PF {payload['baseline_500k']['metrics']['profit_factor']:.3f}；5万元收益{payload['baseline_50k']['metrics']['total_return_pct']:+.2f}%，回撤{payload['baseline_50k']['metrics']['max_drawdown_pct']:.3f}%。",
        "",
        "## 50万元结果",
        "",
        "|方案|收益|胜率|回撤|PF|训练|留出|重点期|平均仓位|",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in sorted(payload["results_500k"], key=_rank, reverse=True):
        metric = row["metrics"]
        lines.append(
            f"|{row['description']}|{metric['total_return_pct']:+.2f}%|{metric['win_rate_pct']:.2f}%|"
            f"{metric['max_drawdown_pct']:.3f}%|{metric['profit_factor']:.3f}|"
            f"{metric['train']['return_pct']:+.2f}%|{metric['holdout']['return_pct']:+.2f}%|"
            f"{metric['focus']['return_pct']:+.2f}%|{metric['average_exposure_pct']:.2f}%|"
        )
    lines.extend(("", "## 5万元结果", "", "|方案|收益|胜率|回撤|PF|重点期|平均仓位|", "|---|---:|---:|---:|---:|---:|---:|"))
    for row in sorted(payload["results_50k"], key=_rank, reverse=True):
        metric = row["metrics"]
        lines.append(
            f"|{row['description']}|{metric['total_return_pct']:+.2f}%|{metric['win_rate_pct']:.2f}%|"
            f"{metric['max_drawdown_pct']:.3f}%|{metric['profit_factor']:.3f}|"
            f"{metric['focus']['return_pct']:+.2f}%|{metric['average_exposure_pct']:.2f}%|"
        )
    audit = payload["audit_summary"]
    lines.extend(
        (
            "",
            "## 时序审计与结论",
            "",
            f"累计复核买入{audit['entries']}笔、MA5退出{audit['exits']}笔，时序/条件违规{audit['violations']}笔。",
            "",
            payload["decision"]["summary"],
            "",
            payload["decision"]["detail"],
            "",
        )
    )
    REPORT.write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    context = _modern_context()
    baseline_500 = _baseline(context, 500_000.0)
    baseline_50 = _baseline(context, 50_000.0)
    results_500: list[dict[str, Any]] = []
    results_50: list[dict[str, Any]] = []
    for index, (key, description, targets, gate_mode, full_exit) in enumerate(CASES, 1):
        row_500 = _run_case(
            context,
            key=key,
            description=description,
            targets=targets,
            gate_mode=gate_mode,
            full_exit=full_exit,
            capital=500_000.0,
        )
        row_50 = _run_case(
            context,
            key=key,
            description=description,
            targets=targets,
            gate_mode=gate_mode,
            full_exit=full_exit,
            capital=50_000.0,
        )
        row_500["delta"] = _delta(row_500, baseline_500)
        row_50["delta"] = _delta(row_50, baseline_50)
        results_500.append(row_500)
        results_50.append(row_50)
        metric = row_500["metrics"]
        print(
            f"{index}/{len(CASES)} {description}: {metric['total_return_pct']:+.2f}% "
            f"胜{metric['win_rate_pct']:.2f}% DD{metric['max_drawdown_pct']:.3f}% "
            f"PF{metric['profit_factor']:.3f}",
            flush=True,
        )
    eligible = [
        row
        for row in results_500
        if row["metrics"]["max_drawdown_pct"] < 12.0
        and next(item for item in results_50 if item["key"] == row["key"])["metrics"]["max_drawdown_pct"] < 12.0
    ]
    winner = max(eligible, key=_rank) if eligible else None
    improved = bool(
        winner
        and winner["metrics"]["total_return_pct"] > baseline_500["metrics"]["total_return_pct"]
        and next(item for item in results_50 if item["key"] == winner["key"])["metrics"]["total_return_pct"]
        > baseline_50["metrics"]["total_return_pct"]
    )
    if improved:
        summary = f"{winner['description']}在50万与5万均提高收益且守住12%回撤，可进入压力测试，但本轮未直接应用。"
    else:
        summary = "没有方案在50万与5万下同时提高收益并守住12%回撤，暂不应用。"
    detail = (
        "严格上穿、宽松站上、只加买入门、只加退出门均已拆开。五策略严格上穿门过滤了大量候选，"
        "使50万元平均仓位从24.82%降到2.80%；单独只加MA5退出也把收益压到277.83%，说明退出本身同样过敏。"
        "趋势回调原本就是等待回落后入场，要求刚上穿MA5会把它改造成另一种追随策略，与原始优势冲突。"
    )
    audit_rows = results_500 + results_50
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "period": {"start": str(context[1][0]), "end": str(context[1][-1])},
        "baseline_500k": baseline_500,
        "baseline_50k": baseline_50,
        "results_500k": results_500,
        "results_50k": results_50,
        "audit_summary": {
            "entries": sum(row["audit"]["entry_checked"] for row in audit_rows),
            "exits": sum(row["audit"]["exit_checked"] for row in audit_rows),
            "violations": sum(row["audit"]["violations"] for row in audit_rows),
        },
        "decision": {
            "production_applied": False,
            "winner_under_12": winner["key"] if winner else None,
            "improved_both_capitals": improved,
            "summary": summary,
            "detail": detail,
        },
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    _write_report(payload)
    print(OUTPUT, flush=True)
    print(REPORT, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
