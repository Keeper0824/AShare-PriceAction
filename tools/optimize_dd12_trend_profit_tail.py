from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from research_price_action_29_documents import OverlayCase
from stress_price_action_priority_candidate import _modern_context, _run_modern


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "reports" / "dd12_trend_profit_tail_optimization.json"
REPORT = ROOT / "docs" / "趋势盈利回吐与12回撤优化_2026-08-23.md"
CASE = OverlayCase(
    "trend_fast_priority",
    "趋势回调与快速突破内部按价格行为质量重排",
    "baseline",
    priority=True,
    priority_strategies=("trend", "fast"),
)


def _under_12(metric):
    return bool(
        metric["max_drawdown_pct"] < 12.0
        and metric["train"]["max_drawdown_pct"] < 12.0
        and metric["holdout"]["max_drawdown_pct"] < 12.0
        and metric["focus"]["max_drawdown_pct"] < 12.0
    )


def _rank(row):
    train = row["metrics"]["train"]
    return (
        train["return_pct"],
        train["win_rate_pct"],
        -train["max_drawdown_pct"],
        train["profit_factor"],
    )


def _run(context, *, capital, period, partial, slippage=0.0, drop=0.0, salt=0):
    row = _run_modern(
        context,
        label=f"ma{period}_partial{partial:g}",
        candidate=True,
        capital=capital,
        slippage=slippage,
        drop_fraction=drop,
        drop_salt=salt,
        candidate_case=CASE,
        trend_tail_ma_period=period,
        trend_tail_partial_pct=partial,
    )
    row["tail"] = {"ma_period": period, "partial_fraction": partial}
    row["under_12"] = _under_12(row["metrics"])
    return row


def _compact(row):
    return {
        "label": row["label"],
        "capital": row["capital"],
        "slippage_bps": row["slippage_bps"],
        "drop_fraction": row["drop_fraction"],
        "drop_salt": row["drop_salt"],
        "tail": row.get("tail"),
        "under_12": row.get("under_12", _under_12(row["metrics"])),
        "metrics": row["metrics"],
    }


def main() -> int:
    context = _modern_context()
    baseline_50 = _run_modern(
        context, label="基线50万", candidate=False, capital=500_000.0, slippage=0.0
    )
    baseline_5 = _run_modern(
        context, label="基线5万", candidate=False, capital=50_000.0, slippage=0.0
    )
    rows_5 = []
    params = tuple((period, partial) for period in (2, 3, 4, 5) for partial in (0.0, 0.25, 0.50, 0.75))
    for index, (period, partial) in enumerate(params, 1):
        row = _run(context, capital=50_000.0, period=period, partial=partial)
        rows_5.append(row)
        metric = row["metrics"]
        print(
            f"5万 {index}/{len(params)} MA{period} 分段{partial:.0%}: "
            f"{metric['total_return_pct']:+.2f}% DD{metric['max_drawdown_pct']:.3f}% "
            f"训练{metric['train']['return_pct']:+.2f}%",
            flush=True,
        )
    feasible_5 = sorted(
        (
            row
            for row in rows_5
            if row["under_12"]
            and row["metrics"]["total_return_pct"] > baseline_5["metrics"]["total_return_pct"]
        ),
        key=_rank,
        reverse=True,
    )
    rows_50 = []
    for index, five in enumerate(feasible_5, 1):
        tail = five["tail"]
        row = _run(
            context,
            capital=500_000.0,
            period=int(tail["ma_period"]),
            partial=float(tail["partial_fraction"]),
        )
        rows_50.append(row)
        metric = row["metrics"]
        print(
            f"50万 {index}/{len(feasible_5)} {row['label']}: "
            f"{metric['total_return_pct']:+.2f}% DD{metric['max_drawdown_pct']:.3f}% "
            f"留出{metric['holdout']['return_pct']:+.2f}%",
            flush=True,
        )
    five_by_label = {row["label"]: row for row in feasible_5}
    accepted = sorted(
        (
            row
            for row in rows_50
            if row["under_12"]
            and row["metrics"]["total_return_pct"] > baseline_50["metrics"]["total_return_pct"]
            and row["metrics"]["holdout"]["return_pct"] >= baseline_50["metrics"]["holdout"]["return_pct"]
            and row["metrics"]["focus"]["return_pct"] >= baseline_50["metrics"]["focus"]["return_pct"]
        ),
        key=_rank,
        reverse=True,
    )
    winner_50 = accepted[0] if accepted else None
    winner_5 = five_by_label[winner_50["label"]] if winner_50 else None

    stress_baselines = []
    stress_candidates = []
    if winner_50 is not None:
        tail = winner_50["tail"]
        scenarios = [
            ("滑点10bp", 10.0, 0.0, 0),
            ("滑点20bp", 20.0, 0.0, 0),
            ("漏单5%-1", 0.0, 0.05, 0),
            ("漏单5%-2", 0.0, 0.05, 1),
            ("漏单5%-3", 0.0, 0.05, 2),
            ("漏单10%-1", 0.0, 0.10, 0),
            ("漏单10%-2", 0.0, 0.10, 1),
            ("漏单10%-3", 0.0, 0.10, 2),
        ]
        for label, slippage, drop, salt in scenarios:
            base = _run_modern(
                context,
                label=label,
                candidate=False,
                capital=500_000.0,
                slippage=slippage,
                drop_fraction=drop,
                drop_salt=salt,
            )
            candidate = _run(
                context,
                capital=500_000.0,
                period=int(tail["ma_period"]),
                partial=float(tail["partial_fraction"]),
                slippage=slippage,
                drop=drop,
                salt=salt,
            )
            stress_baselines.append(base)
            stress_candidates.append(candidate)
            print(
                f"压力 {label}: 基线{base['metrics']['total_return_pct']:+.2f}%/"
                f"DD{base['metrics']['max_drawdown_pct']:.2f}% 候选"
                f"{candidate['metrics']['total_return_pct']:+.2f}%/"
                f"DD{candidate['metrics']['max_drawdown_pct']:.2f}%",
                flush=True,
            )

    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "objective": "通过TP1后T+1分段兑现和更快均线跟踪，使50万元与5万元最大回撤均严格小于12%",
        "point_in_time": "T日仅在收盘后确认TP1或跌破均线，T+1开盘执行；当日新买不可当日卖",
        "baseline_500k": _compact({**baseline_50, "tail": None}),
        "baseline_50k": _compact({**baseline_5, "tail": None}),
        "results_50k": [_compact(row) for row in rows_5],
        "feasible_50k": len(feasible_5),
        "results_500k": [_compact(row) for row in rows_50],
        "accepted": len(accepted),
        "winner_500k": _compact(winner_50) if winner_50 else None,
        "winner_50k": _compact(winner_5) if winner_5 else None,
        "stress_baselines": [_compact({**row, "tail": None}) for row in stress_baselines],
        "stress_candidates": [_compact(row) for row in stress_candidates],
        "production_applied": False,
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = [
        "# 趋势盈利回吐与12%回撤优化",
        "",
        f"测试{len(rows_5)}组；5万元合格{len(feasible_5)}组；50万元、5万元和留出期全部合格{len(accepted)}组。",
        "",
    ]
    if winner_50 is None:
        lines.extend(("没有方案同时提升收益并满足两种资金回撤小于12%，生产版保持不变。", ""))
    else:
        tail = winner_50["tail"]
        lines.extend(
            (
                f"选中：TP1后分段兑现{tail['partial_fraction']:.0%}，剩余仓位收盘跌破MA{tail['ma_period']}后于T+1开盘退出。",
                "",
                "|资金|收益|胜率|回撤|PF|训练|留出|重点期|",
                "|---:|---:|---:|---:|---:|---:|---:|---:|",
            )
        )
        for capital, row in (("50万", winner_50), ("5万", winner_5)):
            metric = row["metrics"]
            lines.append(
                f"|{capital}|{metric['total_return_pct']:+.2f}%|{metric['win_rate_pct']:.2f}%|"
                f"{metric['max_drawdown_pct']:.3f}%|{metric['profit_factor']:.3f}|"
                f"{metric['train']['return_pct']:+.2f}%|{metric['holdout']['return_pct']:+.2f}%|"
                f"{metric['focus']['return_pct']:+.2f}%|"
            )
    lines.extend(("", "## 5万元全部结果", "", "|方案|收益|胜率|回撤|PF|训练|留出|重点期|", "|---|---:|---:|---:|---:|---:|---:|---:|"))
    for row in sorted(rows_5, key=_rank, reverse=True):
        metric = row["metrics"]
        lines.append(
            f"|{row['label']}|{metric['total_return_pct']:+.2f}%|{metric['win_rate_pct']:.2f}%|"
            f"{metric['max_drawdown_pct']:.3f}%|{metric['profit_factor']:.3f}|"
            f"{metric['train']['return_pct']:+.2f}%|{metric['holdout']['return_pct']:+.2f}%|"
            f"{metric['focus']['return_pct']:+.2f}%|"
        )
    if stress_candidates:
        lines.extend(("", "## 滑点与漏单", "", "|情景|基线收益/回撤|候选收益/回撤|", "|---|---:|---:|"))
        for base, candidate in zip(stress_baselines, stress_candidates):
            bm = base["metrics"]
            cm = candidate["metrics"]
            lines.append(
                f"|{base['label']}|{bm['total_return_pct']:+.2f}% / {bm['max_drawdown_pct']:.2f}%|"
                f"{cm['total_return_pct']:+.2f}% / {cm['max_drawdown_pct']:.2f}%|"
            )
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(OUTPUT, flush=True)
    print(REPORT, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
