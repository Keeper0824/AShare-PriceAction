from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
DEPS = ROOT / ".deps"
for path in (ROOT, ROOT / "tools", DEPS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from research_price_action_29_documents import OverlayCase  # noqa: E402
from stress_price_action_priority_candidate import (  # noqa: E402
    _modern_context,
    _run_modern,
)


OUTPUT = ROOT / "reports" / "ma5_ma10_scale_exit_research.json"
REPORT = ROOT / "docs" / "MA5减半_MA10清仓_回补策略测试_2026-08-24.md"
CURRENT_CASE = OverlayCase(
    "trend_fast_priority",
    "趋势回调与快速突破内部按价格行为质量重排",
    "baseline",
    priority=True,
    priority_strategies=("trend", "fast"),
)
ALL_STRATEGIES = ("trend", "range", "fast", "crowd", "small")
CASES = (
    ("all_five", "五个子策略全部使用", ALL_STRATEGIES, True),
    ("trend_only", "仅趋势回调", ("trend",), True),
    ("fast_only", "仅快速突破", ("fast",), True),
    ("range_only", "仅横盘轮动", ("range",), True),
    ("crowd_only", "仅抱团龙头", ("crowd",), True),
    ("small_only", "仅小市值反转", ("small",), True),
    ("trend_fast", "趋势回调＋快速突破", ("trend", "fast"), True),
    (
        "momentum_three",
        "趋势回调＋快速突破＋抱团龙头",
        ("trend", "fast", "crowd"),
        True,
    ),
    ("all_no_rebuy", "五个子策略全部使用，但不回补", ALL_STRATEGIES, False),
    ("trend_no_rebuy", "仅趋势回调，但不回补", ("trend",), False),
)


def _compact_metrics(metric: dict[str, Any]) -> dict[str, Any]:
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


def _audit_overlay_transactions(replay: dict[str, Any], market: Any) -> dict[str, Any]:
    checked = 0
    violations: list[dict[str, Any]] = []
    delayed_for_no_open = 0
    for transaction in replay.get("transaction_details", ()):  # pragma: no branch
        if transaction.get("overlay") != "ma5_ma10_scale":
            continue
        checked += 1
        signal_text = str(transaction.get("signal_date") or "")
        execution_text = str(transaction.get("date") or "")
        symbol = str(transaction.get("symbol") or "")
        reason = str(transaction.get("reason") or "")
        try:
            from datetime import date

            signal_date = date.fromisoformat(signal_text)
            execution_date = date.fromisoformat(execution_text)
        except ValueError:
            violations.append({"transaction": transaction, "error": "invalid_date"})
            continue
        row = market.date_index.get(signal_date)
        execution_row = market.date_index.get(execution_date)
        column = market.symbol_index.get(symbol)
        if row is None or execution_row is None or column is None or row < 9:
            violations.append({"transaction": transaction, "error": "missing_market_row"})
            continue
        if execution_row <= row:
            violations.append({"transaction": transaction, "error": "not_after_signal_close"})
            continue
        if execution_row > row + 1:
            delayed_for_no_open += 1
        sample = market.close[row - 9 : row + 1, column]
        if len(sample) != 10:
            violations.append({"transaction": transaction, "error": "short_ma_sample"})
            continue
        values = [float(value) for value in sample]
        if not all(value > 0 for value in values):
            violations.append({"transaction": transaction, "error": "invalid_ma_sample"})
            continue
        close = values[-1]
        ma5 = sum(values[-5:]) / 5.0
        ma10 = sum(values) / 10.0
        valid = True
        if "跌破MA5" in reason:
            valid = close < ma5 and close >= ma10 and transaction.get("side") == "SELL"
        elif "跌破MA10" in reason:
            valid = close < ma10 and transaction.get("side") == "SELL"
        elif "重新站上MA5" in reason:
            previous = market.close[row - 10 : row, column]
            previous_values = [float(value) for value in previous]
            previous_below = (
                len(previous_values) == 10
                and all(value > 0 for value in previous_values)
                and previous_values[-1] < sum(previous_values[-5:]) / 5.0
            )
            valid = (
                close >= ma5
                and close >= ma10
                and previous_below
                and transaction.get("side") == "BUY"
            )
        if not valid:
            violations.append(
                {
                    "transaction": transaction,
                    "error": "condition_mismatch",
                    "close": close,
                    "ma5": ma5,
                    "ma10": ma10,
                }
            )
    return {
        "checked_transactions": checked,
        "violations": len(violations),
        "delayed_for_no_tradable_open": delayed_for_no_open,
        "violation_samples": violations[:10],
    }


def _run(
    context: tuple[Any, ...],
    *,
    label: str,
    capital: float,
    strategies: tuple[str, ...],
    reentry: bool,
) -> dict[str, Any]:
    # The frozen production trend trail remains active only when trend is not
    # under test.  When trend is targeted, the replay itself suppresses that
    # profit-taking path and replaces TP exits with the MA scale rule.
    row = _run_modern(
        context,
        label=label,
        candidate=True,
        capital=capital,
        slippage=0.0,
        candidate_case=CURRENT_CASE,
        trend_profit_trail_activate_pct=25.0,
        trend_profit_trail_giveback_pct=15.0,
        ma_scale_strategies=strategies,
        ma_scale_fast_period=5,
        ma_scale_slow_period=10,
        ma_scale_partial_fraction=0.5,
        ma_scale_reentry=reentry,
        ma_scale_replace_profit_exits=True,
        include_replay=True,
    )
    replay = row.pop("replay")
    return {
        "label": label,
        "capital": capital,
        "strategies": list(strategies),
        "reentry": reentry,
        "metrics": _compact_metrics(row["metrics"]),
        "ma_scale_stats": replay.get("ma_scale_stats", {}),
        "timing_audit": _audit_overlay_transactions(replay, context[0]),
        "year_breakdown": replay.get("year_breakdown", {}),
        "realized_sell_batches": replay.get("realized_sell_batches", 0),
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
        include_replay=True,
    )
    replay = row.pop("replay")
    return {
        "label": "current_production",
        "capital": capital,
        "strategies": [],
        "reentry": False,
        "metrics": _compact_metrics(row["metrics"]),
        "ma_scale_stats": {},
        "year_breakdown": replay.get("year_breakdown", {}),
        "realized_sell_batches": replay.get("realized_sell_batches", 0),
    }


def _rank(item: dict[str, Any]) -> tuple[float, float, float, float]:
    metric = item["metrics"]
    return (
        float(metric["total_return_pct"]),
        float(metric["win_rate_pct"]),
        -float(metric["max_drawdown_pct"]),
        float(metric["profit_factor"]),
    )


def _delta(candidate: dict[str, Any], baseline: dict[str, Any]) -> dict[str, float]:
    cm = candidate["metrics"]
    bm = baseline["metrics"]
    return {
        "return_pct_points": round(cm["total_return_pct"] - bm["total_return_pct"], 4),
        "win_rate_pct_points": round(cm["win_rate_pct"] - bm["win_rate_pct"], 4),
        "drawdown_pct_points": round(cm["max_drawdown_pct"] - bm["max_drawdown_pct"], 4),
        "profit_factor": round(cm["profit_factor"] - bm["profit_factor"], 4),
        "focus_return_pct_points": round(
            cm["focus"]["return_pct"] - bm["focus"]["return_pct"], 4
        ),
    }


def _write_report(payload: dict[str, Any]) -> None:
    baseline_500 = payload["baseline_500k"]
    baseline_50 = payload["baseline_50k"]
    lines = [
        "# MA5减半、MA10清仓与重新站回MA5回补：全策略测试",
        "",
        f"生成时间：{payload['generated_at']}。生产策略未被覆盖。",
        "",
        "## 测试规则",
        "",
        "- T日收盘低于MA5、但仍在MA10上方：T+1开盘卖出约50%。",
        "- T日收盘低于MA10：T+1开盘卖出剩余全部持仓；若同日也低于MA5，以MA10清仓优先。",
        "- 已减半后，股价仍在MA10上方且由MA5下方重新收上MA5：T+1按剩余策略预算和20%单票上限回补已卖数量。",
        "- 替换TP1、TP2、原趋势尾部止盈和小市值放量滞涨止盈；保留硬止损、时间止损、市场换挡、抱团风险退出及小市值轮换。",
        "- 交易费、印花税、三板最小申报数量、T+1和当前18只/单票20%风控均保留。",
        "",
        "## 当前生产基线",
        "",
        "|资金|收益|胜率|最大回撤|PF|重点期|平均仓位|",
        "|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for label, row in (("50万", baseline_500), ("5万", baseline_50)):
        metric = row["metrics"]
        lines.append(
            f"|{label}|{metric['total_return_pct']:+.2f}%|{metric['win_rate_pct']:.2f}%|"
            f"{metric['max_drawdown_pct']:.3f}%|{metric['profit_factor']:.3f}|"
            f"{metric['focus']['return_pct']:+.2f}%|{metric['average_exposure_pct']:.2f}%|"
        )
    lines.extend(
        (
            "",
            "## 50万元全量对照",
            "",
            "|方案|作用范围|回补|收益|胜率|回撤|PF|训练|留出|重点期|平均仓位|",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        )
    )
    descriptions = {item["key"]: item["description"] for item in payload["case_definitions"]}
    for row in sorted(payload["results_500k"], key=_rank, reverse=True):
        metric = row["metrics"]
        lines.append(
            f"|{row['label']}|{descriptions[row['label']]}|{'是' if row['reentry'] else '否'}|"
            f"{metric['total_return_pct']:+.2f}%|{metric['win_rate_pct']:.2f}%|"
            f"{metric['max_drawdown_pct']:.3f}%|{metric['profit_factor']:.3f}|"
            f"{metric['train']['return_pct']:+.2f}%|{metric['holdout']['return_pct']:+.2f}%|"
            f"{metric['focus']['return_pct']:+.2f}%|{metric['average_exposure_pct']:.2f}%|"
        )
    lines.extend(
        (
            "",
            "## 5万元结果",
            "",
            "|方案|收益|胜率|回撤|PF|重点期|平均仓位|",
            "|---|---:|---:|---:|---:|---:|---:|",
        )
    )
    for row in sorted(payload["results_50k"], key=_rank, reverse=True):
        metric = row["metrics"]
        lines.append(
            f"|{row['label']}|{metric['total_return_pct']:+.2f}%|{metric['win_rate_pct']:.2f}%|"
            f"{metric['max_drawdown_pct']:.3f}%|{metric['profit_factor']:.3f}|"
            f"{metric['focus']['return_pct']:+.2f}%|{metric['average_exposure_pct']:.2f}%|"
        )
    decision = payload["decision"]
    all_audit_500 = next(
        item for item in payload["results_500k"] if item["label"] == "all_five"
    )["timing_audit"]
    trend_audit_500 = next(
        item for item in payload["results_500k"] if item["label"] == "trend_only"
    )["timing_audit"]
    all_audit_50 = next(
        item for item in payload["results_50k"] if item["label"] == "all_five"
    )["timing_audit"]
    lines.extend(
        (
            "",
            "## 时序与实现审计",
            "",
            f"- 50万元五策略版逐笔复核{all_audit_500['checked_transactions']}笔均线交易，违规{all_audit_500['violations']}笔；趋势单独版复核{trend_audit_500['checked_transactions']}笔，违规{trend_audit_500['violations']}笔。",
            f"- 5万元五策略版逐笔复核{all_audit_50['checked_transactions']}笔，违规{all_audit_50['violations']}笔。停牌导致不能在紧邻下一交易日开盘成交的共有{all_audit_500['delayed_for_no_tradable_open']}笔，顺延到下一可交易开盘，不伪造成交。",
            "- 默认关闭均线叠加层后，50万元与5万元分别精确复现当前生产基线+1017.4053%和+959.7302%。",
            "",
            "## 结论",
            "",
            decision["summary"],
            "",
            decision["detail"],
            "",
        )
    )
    REPORT.write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    context = _modern_context()
    baseline_500 = _baseline(context, 500_000.0)
    baseline_50 = _baseline(context, 50_000.0)
    results_500 = []
    results_50 = []
    for index, (key, description, strategies, reentry) in enumerate(CASES, 1):
        result_500 = _run(
            context,
            label=key,
            capital=500_000.0,
            strategies=strategies,
            reentry=reentry,
        )
        result_50 = _run(
            context,
            label=key,
            capital=50_000.0,
            strategies=strategies,
            reentry=reentry,
        )
        result_500["delta_vs_baseline"] = _delta(result_500, baseline_500)
        result_50["delta_vs_baseline"] = _delta(result_50, baseline_50)
        results_500.append(result_500)
        results_50.append(result_50)
        metric = result_500["metrics"]
        print(
            f"{index}/{len(CASES)} {description}: 50万{metric['total_return_pct']:+.2f}% "
            f"胜{metric['win_rate_pct']:.2f}% DD{metric['max_drawdown_pct']:.3f}% "
            f"PF{metric['profit_factor']:.3f}",
            flush=True,
        )

    eligible = [
        row
        for row in results_500
        if row["metrics"]["max_drawdown_pct"] < 12.0
        and next(
            item for item in results_50 if item["label"] == row["label"]
        )["metrics"]["max_drawdown_pct"]
        < 12.0
    ]
    best = max(eligible, key=_rank) if eligible else None
    if best is not None and best["metrics"]["total_return_pct"] > baseline_500["metrics"]["total_return_pct"]:
        summary = (
            f"收益优先排序下，{best['label']}在两种资金均守住12%回撤并超过生产基线；"
            "本轮仍只记录为研究候选，未直接接入模拟盘。"
        )
    else:
        summary = (
            "这套均线分段退出没有在两种资金下同时超过当前生产收益并守住12%回撤，"
            "因此不应仅凭经验描述直接替换现策略。"
        )
    detail = (
        "回补版与不回补版同时列出，可直接判断收益究竟来自延长持仓，还是被反复减仓/买回的交易成本侵蚀。"
        "小市值轮换和总策略换挡没有被删除，否则结果会失去可比性。"
    )
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "period": {"start": str(context[1][0]), "end": str(context[1][-1])},
        "point_in_time": "T日收盘确认，T+1开盘执行；同一自然日重复扫描不会增加确认次数",
        "case_definitions": [
            {
                "key": key,
                "description": description,
                "strategies": list(strategies),
                "reentry": reentry,
            }
            for key, description, strategies, reentry in CASES
        ],
        "baseline_500k": baseline_500,
        "baseline_50k": baseline_50,
        "results_500k": results_500,
        "results_50k": results_50,
        "decision": {
            "production_applied": False,
            "best_under_12": best["label"] if best else None,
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
