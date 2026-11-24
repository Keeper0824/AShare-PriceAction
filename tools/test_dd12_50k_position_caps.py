from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from optimize_price_action_dd12_guard import Variant, _compact, _rank, _run, _under_12
from stress_price_action_priority_candidate import _modern_context


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "reports" / "dd12_50k_position_cap_test.json"
REPORT = ROOT / "docs" / "五万元单票仓位上限与12回撤测试_2026-08-23.md"


def main() -> int:
    context = _modern_context()
    variants = (
        Variant("current", False, (), "default", 0.20),
        Variant("trend_fast_priority", True, ("trend", "fast"), "default", 0.20),
    )
    caps = tuple(value / 100.0 for value in range(5, 21))
    rows_5 = []
    for variant in variants:
        for cap in caps:
            configured = Variant(
                f"{variant.name}_cap{cap:.2f}",
                variant.candidate,
                variant.scope,
                variant.score_mode,
                cap,
            )
            row = _run(context, configured, None, capital=50_000.0)
            rows_5.append(row)
            metric = row["metrics"]
            print(
                f"{configured.name}: {metric['total_return_pct']:+.2f}% "
                f"DD{metric['max_drawdown_pct']:.3f}% 训练{metric['train']['return_pct']:+.2f}%",
                flush=True,
            )
    base = next(row for row in rows_5 if row["variant"]["name"] == "current_cap0.20")
    feasible_5 = sorted(
        (
            row
            for row in rows_5
            if _under_12(row["metrics"])
            and row["metrics"]["total_return_pct"] > base["metrics"]["total_return_pct"]
        ),
        key=_rank,
        reverse=True,
    )
    rows_50 = []
    for five in feasible_5[:10]:
        vd = five["variant"]
        variant = Variant(
            str(vd["name"]),
            bool(vd["candidate"]),
            tuple(vd["scope"]),
            str(vd["score_mode"]),
            float(vd["max_position_fraction"]),
        )
        rows_50.append(_run(context, variant, None, capital=500_000.0))
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "objective": "5万元最大回撤严格小于12%且收益高于当前5万元基线",
        "baseline_50k": _compact(base),
        "results_50k": [_compact(row) for row in rows_5],
        "feasible_50k": len(feasible_5),
        "validated_500k": [_compact(row) for row in rows_50],
        "production_applied": False,
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = [
        "# 五万元单票仓位上限与12%回撤测试",
        "",
        f"测试{len(rows_5)}组；收益高于当前且回撤严格小于12%的方案：{len(feasible_5)}组。",
        "",
        "|方案|收益|胜率|回撤|PF|训练|留出|重点期|",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in sorted(rows_5, key=_rank, reverse=True):
        metric = row["metrics"]
        lines.append(
            f"|{row['label']}|{metric['total_return_pct']:+.2f}%|{metric['win_rate_pct']:.2f}%|"
            f"{metric['max_drawdown_pct']:.3f}%|{metric['profit_factor']:.3f}|"
            f"{metric['train']['return_pct']:+.2f}%|{metric['holdout']['return_pct']:+.2f}%|"
            f"{metric['focus']['return_pct']:+.2f}%|"
        )
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(OUTPUT, flush=True)
    print(REPORT, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
