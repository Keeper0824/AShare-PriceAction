from __future__ import annotations

import json
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from optimize_price_action_dd12_guard import Guard, Variant, _case, _compact, _rank, _run, _under_12
from stress_price_action_priority_candidate import _modern_context, _run_modern


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "reports" / "price_action_dd12_guard_refinement.json"
REPORT = ROOT / "docs" / "价格行为回撤减速器细网格_2026-08-23.md"
VARIANT = Variant("trend_fast_priority", True, ("trend", "fast"), "default", 0.20)


def main() -> int:
    context = _modern_context()
    baseline_50 = _run_modern(
        context, label="基线50万", candidate=False, capital=500_000.0, slippage=0.0
    )
    baseline_5 = _run_modern(
        context, label="基线5万", candidate=False, capital=50_000.0, slippage=0.0
    )
    guards = tuple(
        Guard(threshold, scale)
        for threshold in (6.50, 6.75, 7.00, 7.25, 7.50)
        for scale in (0.500, 0.525, 0.550, 0.575, 0.600, 0.625, 0.650, 0.675, 0.700, 0.725, 0.750)
    )
    rows_5 = []
    for index, guard in enumerate(guards, 1):
        row = _run(context, VARIANT, guard, capital=50_000.0)
        rows_5.append(row)
        metric = row["metrics"]
        print(
            f"细网格 {index}/{len(guards)} 阈值{guard.threshold_pct:.2f} 缩放{guard.entry_scale:.3f}: "
            f"训练{metric['train']['return_pct']:+.2f}% 完整{metric['total_return_pct']:+.2f}% "
            f"DD{metric['max_drawdown_pct']:.3f}%",
            flush=True,
        )
    feasible_5 = sorted(
        (
            row
            for row in rows_5
            if _under_12(row["metrics"])
            and row["metrics"]["total_return_pct"] > baseline_5["metrics"]["total_return_pct"]
        ),
        key=_rank,
        reverse=True,
    )
    finalists = feasible_5[:15]
    rows_50 = []
    for index, five in enumerate(finalists, 1):
        gd = five["guard"]
        guard = Guard(float(gd["threshold_pct"]), float(gd["entry_scale"]))
        row = _run(context, VARIANT, guard, capital=500_000.0)
        rows_50.append(row)
        metric = row["metrics"]
        print(
            f"50万 {index}/{len(finalists)} 阈值{guard.threshold_pct:.2f} 缩放{guard.entry_scale:.3f}: "
            f"{metric['total_return_pct']:+.2f}% DD{metric['max_drawdown_pct']:.3f}% "
            f"留出{metric['holdout']['return_pct']:+.2f}%",
            flush=True,
        )
    five_by_label = {row["label"]: row for row in finalists}
    accepted = sorted(
        (
            row
            for row in rows_50
            if _under_12(row["metrics"])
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
        gd = winner_50["guard"]
        guard = Guard(float(gd["threshold_pct"]), float(gd["entry_scale"]))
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
            baseline = _run_modern(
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
                VARIANT,
                guard,
                capital=500_000.0,
                slippage=slippage,
                drop_fraction=drop,
                drop_salt=salt,
            )
            stress_baselines.append(baseline)
            stress_candidates.append(candidate)
            print(
                f"压力 {label}: 基线{baseline['metrics']['total_return_pct']:+.2f}%/"
                f"DD{baseline['metrics']['max_drawdown_pct']:.2f}% 候选"
                f"{candidate['metrics']['total_return_pct']:+.2f}%/"
                f"DD{candidate['metrics']['max_drawdown_pct']:.2f}%",
                flush=True,
            )

    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "objective": "50万元与5万元完整、训练、留出、重点期最大回撤均严格小于12%",
        "variant": asdict(VARIANT),
        "baseline_500k": _compact(baseline_50),
        "baseline_50k": _compact(baseline_5),
        "searched": len(rows_5),
        "five_wan_feasible": len(feasible_5),
        "accepted": len(accepted),
        "winner_500k": _compact(winner_50) if winner_50 else None,
        "winner_50k": _compact(winner_5) if winner_5 else None,
        "all_50k": [_compact(row) for row in rows_5],
        "validated_500k": [_compact(row) for row in rows_50],
        "stress_baselines": [_compact(row) for row in stress_baselines],
        "stress_candidates": [_compact(row) for row in stress_candidates],
        "production_applied": False,
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = [
        "# 价格行为回撤减速器：12%细网格",
        "",
        f"搜索{len(rows_5)}组；5万元可行{len(feasible_5)}组；两种资金和留出期全部通过{len(accepted)}组。",
        "",
    ]
    if winner_50 is None:
        lines.extend(("未找到同时满足收益提升与回撤硬约束的方案，生产版保持不变。", ""))
    else:
        guard = winner_50["guard"]
        lines.extend(
            (
                f"选中阈值{guard['threshold_pct']:.2f}%、触线后新仓缩放至{guard['entry_scale']:.1%}。",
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
    if rows_50:
        lines.extend(("", "## 50万元验证", "", "|方案|收益|回撤|留出|重点期|", "|---|---:|---:|---:|---:|"))
        for row in rows_50:
            metric = row["metrics"]
            lines.append(
                f"|{row['label']}|{metric['total_return_pct']:+.2f}%|{metric['max_drawdown_pct']:.3f}%|"
                f"{metric['holdout']['return_pct']:+.2f}%|{metric['focus']['return_pct']:+.2f}%|"
            )
    if stress_candidates:
        lines.extend(("", "## 滑点与漏单", "", "|情景|基线收益/回撤|候选收益/回撤|", "|---|---:|---:|"))
        for baseline, candidate in zip(stress_baselines, stress_candidates):
            bm = baseline["metrics"]
            cm = candidate["metrics"]
            lines.append(
                f"|{baseline['label']}|{bm['total_return_pct']:+.2f}% / {bm['max_drawdown_pct']:.2f}%|"
                f"{cm['total_return_pct']:+.2f}% / {cm['max_drawdown_pct']:.2f}%|"
            )
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(OUTPUT, flush=True)
    print(REPORT, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
