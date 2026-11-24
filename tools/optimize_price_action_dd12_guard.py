from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from research_price_action_29_documents import OverlayCase
from stress_price_action_priority_candidate import _modern_context, _run_modern


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "reports" / "price_action_dd12_guard_optimization.json"
REPORT = ROOT / "docs" / "价格行为排序与回撤减速器_2026-08-23.md"


@dataclass(frozen=True)
class Variant:
    name: str
    candidate: bool
    scope: tuple[str, ...]
    score_mode: str
    max_position_fraction: float


@dataclass(frozen=True)
class Guard:
    threshold_pct: float
    entry_scale: float

    def payload(self) -> dict[str, float]:
        return {
            "drawdown_threshold_pct": self.threshold_pct,
            "drawdown_entry_scale": self.entry_scale,
        }


VARIANTS = (
    Variant("current", False, (), "default", 0.20),
    Variant("trend_priority", True, ("trend",), "default", 0.20),
    Variant("trend_fast_priority", True, ("trend", "fast"), "default", 0.20),
    Variant("trend_fast_bucket6", True, ("trend", "fast"), "bucket_6", 0.20),
)
GUARDS = tuple(
    Guard(threshold, scale)
    for threshold in (6.0, 7.0, 8.0, 9.0, 10.0, 11.0)
    for scale in (0.0, 0.25, 0.50, 0.75)
)


def _case(variant: Variant) -> OverlayCase:
    return OverlayCase(
        variant.name,
        "价格行为同日候选排序",
        "baseline",
        priority=variant.candidate,
        priority_strategies=variant.scope,
    )


def _run(
    context: tuple[Any, ...],
    variant: Variant,
    guard: Guard | None,
    *,
    capital: float,
    slippage: float = 0.0,
    drop_fraction: float = 0.0,
    drop_salt: int = 0,
) -> dict[str, Any]:
    row = _run_modern(
        context,
        label=f"{variant.name}__guard_{guard.threshold_pct:g}_{guard.entry_scale:g}" if guard else variant.name,
        candidate=variant.candidate,
        capital=capital,
        slippage=slippage,
        drop_fraction=drop_fraction,
        drop_salt=drop_salt,
        score_mode=variant.score_mode,
        candidate_case=_case(variant),
        max_position_fraction=variant.max_position_fraction,
        portfolio_guard=guard.payload() if guard else None,
    )
    row["variant"] = asdict(variant)
    row["guard"] = asdict(guard) if guard else None
    return row


def _under_12(metric: dict[str, Any]) -> bool:
    return bool(
        metric["max_drawdown_pct"] < 12.0
        and metric["train"]["max_drawdown_pct"] < 12.0
        and metric["holdout"]["max_drawdown_pct"] < 12.0
        and metric["focus"]["max_drawdown_pct"] < 12.0
    )


def _rank(row: dict[str, Any]) -> tuple[float, float, float, float]:
    train = row["metrics"]["train"]
    return (
        float(train["return_pct"]),
        float(train["win_rate_pct"]),
        -float(train["max_drawdown_pct"]),
        float(train["profit_factor"]),
    )


def _compact(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "label": row["label"],
        "variant": row.get("variant"),
        "guard": row.get("guard"),
        "capital": row["capital"],
        "slippage_bps": row["slippage_bps"],
        "drop_fraction": row["drop_fraction"],
        "drop_salt": row["drop_salt"],
        "metrics": row["metrics"],
        "under_12": _under_12(row["metrics"]),
    }


def main() -> int:
    context = _modern_context()
    baseline_50 = _run(context, VARIANTS[0], None, capital=500_000.0)
    baseline_5 = _run(context, VARIANTS[0], None, capital=50_000.0)
    rows_5 = []
    total = len(VARIANTS) * len(GUARDS)
    for index, variant_guard in enumerate(
        ((variant, guard) for variant in VARIANTS for guard in GUARDS), 1
    ):
        variant, guard = variant_guard
        row = _run(context, variant, guard, capital=50_000.0)
        rows_5.append(row)
        metric = row["metrics"]
        print(
            f"5万 {index}/{total} {row['label']}: 训练{metric['train']['return_pct']:+.2f}% "
            f"完整{metric['total_return_pct']:+.2f}% DD{metric['max_drawdown_pct']:.2f}%",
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
    finalists_5 = feasible_5[:20]
    rows_50 = []
    for index, five in enumerate(finalists_5, 1):
        variant_data = five["variant"]
        guard_data = five["guard"]
        variant = Variant(
            str(variant_data["name"]),
            bool(variant_data["candidate"]),
            tuple(variant_data["scope"]),
            str(variant_data["score_mode"]),
            float(variant_data["max_position_fraction"]),
        )
        guard = Guard(float(guard_data["threshold_pct"]), float(guard_data["entry_scale"]))
        row = _run(context, variant, guard, capital=500_000.0)
        rows_50.append(row)
        metric = row["metrics"]
        print(
            f"50万验收 {index}/{len(finalists_5)} {row['label']}: "
            f"{metric['total_return_pct']:+.2f}% DD{metric['max_drawdown_pct']:.2f}% "
            f"留出{metric['holdout']['return_pct']:+.2f}%",
            flush=True,
        )

    five_by_label = {row["label"]: row for row in finalists_5}
    accepted = sorted(
        (
            row
            for row in rows_50
            if _under_12(row["metrics"])
            and row["metrics"]["total_return_pct"] > baseline_50["metrics"]["total_return_pct"]
            and row["metrics"]["holdout"]["return_pct"] >= baseline_50["metrics"]["holdout"]["return_pct"]
            and row["metrics"]["focus"]["return_pct"] >= baseline_50["metrics"]["focus"]["return_pct"]
            and five_by_label[row["label"]]["metrics"]["holdout"]["return_pct"]
            >= baseline_5["metrics"]["holdout"]["return_pct"]
        ),
        key=_rank,
        reverse=True,
    )
    winner_50 = accepted[0] if accepted else None
    winner_5 = five_by_label[winner_50["label"]] if winner_50 else None

    stress_baselines = []
    stress_candidates = []
    if winner_50 is not None:
        variant_data = winner_50["variant"]
        guard_data = winner_50["guard"]
        winner_variant = Variant(
            str(variant_data["name"]),
            bool(variant_data["candidate"]),
            tuple(variant_data["scope"]),
            str(variant_data["score_mode"]),
            float(variant_data["max_position_fraction"]),
        )
        winner_guard = Guard(float(guard_data["threshold_pct"]), float(guard_data["entry_scale"]))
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
                winner_variant,
                winner_guard,
                capital=500_000.0,
                slippage=slippage,
                drop_fraction=drop,
                drop_salt=salt,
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
        "objective": "标准50万元与实际5万元的完整、训练、留出、重点期最大回撤均严格小于12%",
        "point_in_time": "回撤减速器仅读取前一交易日净值；触线后只缩减新仓，不提前处理旧仓",
        "baseline_500k": _compact(baseline_50),
        "baseline_50k": _compact(baseline_5),
        "searched": len(rows_5),
        "five_wan_feasible": len(feasible_5),
        "accepted": len(accepted),
        "winner_500k": _compact(winner_50) if winner_50 else None,
        "winner_50k": _compact(winner_5) if winner_5 else None,
        "top_500k": [_compact(row) for row in rows_50],
        "top_50k": [_compact(row) for row in finalists_5],
        "stress_baselines": [_compact(row) for row in stress_baselines],
        "stress_candidates": [_compact(row) for row in stress_candidates],
        "production_applied": False,
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    lines = [
        "# 价格行为排序＋回撤减速器：12%硬约束",
        "",
        f"5万元搜索{len(rows_5)}组，5万元合格{len(feasible_5)}组，50万元、5万元与留出期全部合格{len(accepted)}组。",
        "",
    ]
    if winner_50 is None:
        lines.extend(("没有方案通过全部硬约束；生产策略保持不变。", ""))
    else:
        lines.extend(
            (
                f"选中：`{winner_50['label']}`。回撤减速器使用前一日净值，阈值{winner_50['guard']['threshold_pct']:.2f}%，触线后新仓缩放至{winner_50['guard']['entry_scale']:.0%}。",
                "",
                "|资金|收益|胜率|回撤|PF|训练|留出|重点期|",
                "|---:|---:|---:|---:|---:|---:|---:|---:|",
            )
        )
        for capital, row in (("50万", winner_50), ("5万", winner_5)):
            metric = row["metrics"]
            lines.append(
                f"|{capital}|{metric['total_return_pct']:+.2f}%|{metric['win_rate_pct']:.2f}%|"
                f"{metric['max_drawdown_pct']:.2f}%|{metric['profit_factor']:.3f}|"
                f"{metric['train']['return_pct']:+.2f}%|{metric['holdout']['return_pct']:+.2f}%|"
                f"{metric['focus']['return_pct']:+.2f}%|"
            )
    lines.extend(("", "## 50万元验收候选", "", "|方案|收益|胜率|回撤|PF|留出|重点期|", "|---|---:|---:|---:|---:|---:|---:|"))
    for row in rows_50:
        metric = row["metrics"]
        lines.append(
            f"|{row['label']}|{metric['total_return_pct']:+.2f}%|{metric['win_rate_pct']:.2f}%|"
            f"{metric['max_drawdown_pct']:.2f}%|{metric['profit_factor']:.3f}|"
            f"{metric['holdout']['return_pct']:+.2f}%|{metric['focus']['return_pct']:+.2f}%|"
        )
    if stress_candidates:
        lines.extend(("", "## 滑点与漏单压力", "", "|情景|基线收益/回撤|候选收益/回撤|", "|---|---:|---:|"))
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
