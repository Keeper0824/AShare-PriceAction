from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from research_price_action_29_documents import OverlayCase
from stress_price_action_priority_candidate import _modern_context, _run_modern


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "reports" / "price_action_priority_dd12_optimization.json"
REPORT = ROOT / "docs" / "价格行为排序回撤小于12优化_2026-08-23.md"


@dataclass(frozen=True)
class Config:
    scope: tuple[str, ...]
    score_mode: str
    max_position_fraction: float
    max_positions: int = 18

    @property
    def name(self) -> str:
        scope = "-".join(self.scope)
        cap = round(self.max_position_fraction * 100)
        return f"{scope}__{self.score_mode}__cap{cap}__slots{self.max_positions}"


def _case(config: Config) -> OverlayCase:
    return OverlayCase(
        config.name,
        "在指定动量子策略内部按T-1价格行为质量重排同日候选",
        "baseline",
        priority=True,
        priority_strategies=config.scope,
    )


def _rank(row: dict[str, Any]) -> tuple[float, float, float, float]:
    metric = row["metrics"]["train"]
    return (
        float(metric["return_pct"]),
        float(metric["win_rate_pct"]),
        -float(metric["max_drawdown_pct"]),
        float(metric["profit_factor"]),
    )


def _under_12(metric: dict[str, Any]) -> bool:
    return bool(
        metric["max_drawdown_pct"] < 12.0
        and metric["train"]["max_drawdown_pct"] < 12.0
        and metric["holdout"]["max_drawdown_pct"] < 12.0
        and metric["focus"]["max_drawdown_pct"] < 12.0
    )


def _run_config(
    context: tuple[Any, ...],
    config: Config,
    *,
    capital: float = 500_000.0,
    slippage: float = 0.0,
    drop_fraction: float = 0.0,
    drop_salt: int = 0,
) -> dict[str, Any]:
    row = _run_modern(
        context,
        label=config.name,
        candidate=True,
        capital=capital,
        slippage=slippage,
        drop_fraction=drop_fraction,
        drop_salt=drop_salt,
        score_mode=config.score_mode,
        candidate_case=_case(config),
        max_position_fraction=config.max_position_fraction,
        max_positions=config.max_positions,
    )
    row["config"] = asdict(config)
    row["under_12"] = _under_12(row["metrics"])
    return row


def _compact(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "config": row.get("config"),
        "label": row["label"],
        "capital": row["capital"],
        "slippage_bps": row["slippage_bps"],
        "drop_fraction": row["drop_fraction"],
        "drop_salt": row["drop_salt"],
        "metrics": row["metrics"],
        "under_12": row.get("under_12", _under_12(row["metrics"])),
    }


def main() -> int:
    context = _modern_context()
    baseline_50 = _run_modern(
        context,
        label="当前基线50万",
        candidate=False,
        capital=500_000.0,
        slippage=0.0,
    )
    baseline_5 = _run_modern(
        context,
        label="当前基线5万",
        candidate=False,
        capital=50_000.0,
        slippage=0.0,
    )
    base = baseline_50["metrics"]
    print(
        f"基线50万 {base['total_return_pct']:+.2f}% DD{base['max_drawdown_pct']:.3f}%；"
        f"5万 DD{baseline_5['metrics']['max_drawdown_pct']:.3f}%",
        flush=True,
    )

    scopes = (
        ("trend",),
        ("fast",),
        ("crowd",),
        ("trend", "fast"),
        ("trend", "crowd"),
        ("fast", "crowd"),
        ("trend", "fast", "crowd"),
    )
    multi_scopes = scopes[3:]
    bucket_modes = tuple(f"bucket_{value:g}" for value in (4.5, 4.75, 5.0, 5.25, 5.5, 5.75, 6.0, 6.25, 6.5))
    stage1_configs = [Config(scope, "default", 0.20) for scope in scopes]
    stage1_configs.extend(Config(scope, mode, 0.20) for scope in multi_scopes for mode in bucket_modes)

    evaluated: dict[Config, dict[str, Any]] = {}
    for index, config in enumerate(stage1_configs, 1):
        row = _run_config(context, config)
        evaluated[config] = row
        metric = row["metrics"]
        print(
            f"第一阶段 {index}/{len(stage1_configs)} {config.name}: "
            f"训练{metric['train']['return_pct']:+.2f}% 完整{metric['total_return_pct']:+.2f}% "
            f"DD{metric['max_drawdown_pct']:.2f}%",
            flush=True,
        )

    # Position-cap refinement is decided only by training metrics. Holdout and
    # the 2024-10-10 focus period remain untouched validation gates.
    stage1_ranked = sorted(evaluated.values(), key=_rank, reverse=True)
    seeds = [
        Config(
            tuple(row["config"]["scope"]),
            str(row["config"]["score_mode"]),
            float(row["config"]["max_position_fraction"]),
            int(row["config"]["max_positions"]),
        )
        for row in stage1_ranked[:5]
    ]
    cap_grid = (0.10, 0.12, 0.14, 0.15, 0.16, 0.17, 0.18, 0.19)
    stage2_configs = {
        Config(seed.scope, seed.score_mode, cap, seed.max_positions)
        for seed in seeds
        for cap in cap_grid
    }
    for index, config in enumerate(sorted(stage2_configs, key=lambda item: item.name), 1):
        if config in evaluated:
            continue
        row = _run_config(context, config)
        evaluated[config] = row
        metric = row["metrics"]
        print(
            f"仓位阶段 {index}/{len(stage2_configs)} {config.name}: "
            f"训练{metric['train']['return_pct']:+.2f}% 完整{metric['total_return_pct']:+.2f}% "
            f"DD{metric['max_drawdown_pct']:.2f}%",
            flush=True,
        )

    # A little extra diversification can sometimes reduce concentration
    # drawdown; test it only on the training-ranked leaders.
    interim_ranked = sorted(evaluated.values(), key=_rank, reverse=True)
    stage3_configs = set()
    for row in interim_ranked[:5]:
        cfg = row["config"]
        for slots in (20, 24):
            stage3_configs.add(
                Config(
                    tuple(cfg["scope"]),
                    str(cfg["score_mode"]),
                    float(cfg["max_position_fraction"]),
                    slots,
                )
            )
    for config in sorted(stage3_configs, key=lambda item: item.name):
        if config not in evaluated:
            evaluated[config] = _run_config(context, config)

    all_rows = sorted(evaluated.values(), key=_rank, reverse=True)
    standard_candidates = [
        row
        for row in all_rows
        if row["under_12"]
        and row["metrics"]["total_return_pct"] > base["total_return_pct"]
        and row["metrics"]["holdout"]["return_pct"] >= base["holdout"]["return_pct"]
        and row["metrics"]["focus"]["return_pct"] >= base["focus"]["return_pct"]
    ]
    finalists = standard_candidates[:12]
    five_wan_rows = []
    for index, row in enumerate(finalists, 1):
        cfg = row["config"]
        config = Config(
            tuple(cfg["scope"]),
            str(cfg["score_mode"]),
            float(cfg["max_position_fraction"]),
            int(cfg["max_positions"]),
        )
        five = _run_config(context, config, capital=50_000.0)
        five_wan_rows.append(five)
        print(
            f"5万元验收 {index}/{len(finalists)} {config.name}: "
            f"{five['metrics']['total_return_pct']:+.2f}% DD{five['metrics']['max_drawdown_pct']:.2f}%",
            flush=True,
        )

    five_map = {
        Config(
            tuple(row["config"]["scope"]),
            str(row["config"]["score_mode"]),
            float(row["config"]["max_position_fraction"]),
            int(row["config"]["max_positions"]),
        ): row
        for row in five_wan_rows
    }
    accepted = []
    for row in finalists:
        cfg = row["config"]
        config = Config(
            tuple(cfg["scope"]),
            str(cfg["score_mode"]),
            float(cfg["max_position_fraction"]),
            int(cfg["max_positions"]),
        )
        five = five_map.get(config)
        if five is None:
            continue
        if (
            five["metrics"]["max_drawdown_pct"] < 12.0
            and five["metrics"]["total_return_pct"] > baseline_5["metrics"]["total_return_pct"]
        ):
            accepted.append((row, five))
    winner_pair = accepted[0] if accepted else None

    stress_rows = []
    stress_baselines = []
    if winner_pair is not None:
        winner_cfg = winner_pair[0]["config"]
        winner = Config(
            tuple(winner_cfg["scope"]),
            str(winner_cfg["score_mode"]),
            float(winner_cfg["max_position_fraction"]),
            int(winner_cfg["max_positions"]),
        )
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
            candidate = _run_config(
                context,
                winner,
                slippage=slippage,
                drop_fraction=drop,
                drop_salt=salt,
            )
            stress_baselines.append(baseline)
            stress_rows.append(candidate)
            print(
                f"压力 {label}: 基线{baseline['metrics']['total_return_pct']:+.2f}%/"
                f"DD{baseline['metrics']['max_drawdown_pct']:.2f}% 候选"
                f"{candidate['metrics']['total_return_pct']:+.2f}%/"
                f"DD{candidate['metrics']['max_drawdown_pct']:.2f}%",
                flush=True,
            )

    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "objective": "在标准50万元和实际5万元口径均保持最大回撤严格小于12%；训练期按收益>胜率>回撤>PF排序",
        "baseline_500k": _compact(baseline_50),
        "baseline_50k": _compact(baseline_5),
        "search_count": len(all_rows),
        "search_results": [_compact(row) for row in all_rows],
        "standard_feasible_count": len(standard_candidates),
        "five_wan_results": [_compact(row) for row in five_wan_rows],
        "accepted_count": len(accepted),
        "winner_500k": _compact(winner_pair[0]) if winner_pair else None,
        "winner_50k": _compact(winner_pair[1]) if winner_pair else None,
        "stress_baselines": [_compact(row) for row in stress_baselines],
        "stress_results": [_compact(row) for row in stress_rows],
        "production_applied": False,
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    lines = [
        "# 价格行为排序：最大回撤小于12%约束优化",
        "",
        f"搜索{len(all_rows)}组，标准口径合格{len(standard_candidates)}组，标准与5万元同时合格{len(accepted)}组。",
        "",
    ]
    if winner_pair is None:
        lines.extend(("没有方案同时提升收益并让50万元、5万元最大回撤均严格小于12%，生产版保持不变。", ""))
    else:
        winner_50, winner_5 = winner_pair
        lines.extend(
            (
                f"选中：`{winner_50['label']}`。仅按训练期指标排序，留出期与重点期只负责否决。",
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
    lines.extend(("", "## 标准口径训练排名前十", "", "|方案|训练|完整|胜率|回撤|PF|留出|重点期|", "|---|---:|---:|---:|---:|---:|---:|---:|"))
    for row in standard_candidates[:10]:
        metric = row["metrics"]
        lines.append(
            f"|{row['label']}|{metric['train']['return_pct']:+.2f}%|{metric['total_return_pct']:+.2f}%|"
            f"{metric['win_rate_pct']:.2f}%|{metric['max_drawdown_pct']:.2f}%|{metric['profit_factor']:.3f}|"
            f"{metric['holdout']['return_pct']:+.2f}%|{metric['focus']['return_pct']:+.2f}%|"
        )
    if stress_rows:
        lines.extend(("", "## 滑点与漏单压力", "", "压力情景中当前基线本身可能超过12%；这里额外报告候选是否劣于同情景基线。", "", "|情景|基线收益/回撤|候选收益/回撤|", "|---|---:|---:|"))
        for baseline, candidate in zip(stress_baselines, stress_rows):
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
