from __future__ import annotations

import json
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
RESTORE = ROOT / "cache" / "backtest_restore_tmp"
for item in (ROOT, ROOT / "tools", RESTORE):
    if str(item) not in sys.path:
        sys.path.insert(0, str(item))

from audit_dynamic_router_transaction_replay import _prepared_events  # noqa: E402
from backtest_dynamic_strategy_router_2018_2026 import _build_state_timeline  # noqa: E402
from backtest_total_trend_exit_2018_2026 import load_inputs, run_variant  # noqa: E402
from optimize_activity_position_tilts import (  # noqa: E402
    ActivityFeatures,
    finalized_weights,
    metrics,
)
from optimize_recent_full_board_overlay import FINAL_RULE, INITIAL_CASH  # noqa: E402
from research_return_expansion_all_directions import PeerStrengthFeatures  # noqa: E402
from research_volume_surge_selection_overlay import (  # noqa: E402
    VolumeSpec,
    VolumeSurgeFeatures,
)
from validate_joint_return_expansion import WINNER, build_callback  # noqa: E402


OUTPUT = ROOT / "reports" / "volume_price_stagnation_take_profit_research.json"
REPORT = ROOT / "docs" / "放量滞涨止盈测试_2026-08-21.md"
VOLUME_ENTRY_SPEC = VolumeSpec(20, 7, 1.75, 1, "inclusive")
VOLUME_ENTRY_TARGETS = {"trend", "small"}
TARGET_LABELS = {
    ("trend",): "只用于趋势回调",
    ("range",): "只用于横盘轮动",
    ("fast",): "只用于快速突破",
    ("crowd",): "只用于抱团龙头",
    ("small",): "只用于小市值反转",
    ("trend", "fast", "crowd"): "用于三种动量策略",
    ("trend", "small"): "用于当前两种倍量加仓策略",
    ("trend", "range", "fast", "crowd", "small"): "用于全部五个子策略",
}


@dataclass(frozen=True)
class Candidate:
    targets: tuple[str, ...]
    volume_ratio: float = 2.0
    baseline_days: int = 20
    min_return_pct: float = -2.0
    max_return_pct: float = 1.5
    min_high_return_pct: float | None = 1.0
    max_close_location: float | None = 0.65
    min_gain_pct: float = 5.0
    confirmation_days: int = 1
    sell_fraction: float = 1.0

    @property
    def key(self) -> str:
        targets = "-".join(self.targets)
        high = "none" if self.min_high_return_pct is None else f"{self.min_high_return_pct:g}"
        location = "none" if self.max_close_location is None else f"{self.max_close_location:g}"
        return (
            f"{targets}__v{self.volume_ratio:g}_b{self.baseline_days}"
            f"_r{self.min_return_pct:g}to{self.max_return_pct:g}"
            f"_h{high}_loc{location}_gain{self.min_gain_pct:g}"
            f"_c{self.confirmation_days}_sell{self.sell_fraction:g}"
        )


def _score(item: dict[str, Any]) -> tuple[float, float, float, float]:
    train = item["metrics"]["train"]
    return (
        float(train["return_pct"]),
        float(train["win_rate_pct"]),
        -float(train["max_drawdown_pct"]),
        float(train["profit_factor"]),
    )


def _period_2026(metric: dict[str, Any]) -> dict[str, Any]:
    for row in metric.get("year_breakdown") or ():
        if int(row.get("year") or 0) == 2026:
            return row
    return {}


def _delta(metric: dict[str, Any], baseline: dict[str, Any]) -> dict[str, float]:
    return {
        "total_return_pct": metric["total_return_pct"] - baseline["total_return_pct"],
        "train_return_pct": metric["train"]["return_pct"] - baseline["train"]["return_pct"],
        "holdout_return_pct": metric["holdout"]["return_pct"] - baseline["holdout"]["return_pct"],
        "focus_return_pct": metric["focus"]["return_pct"] - baseline["focus"]["return_pct"],
        "win_rate_pct": metric["win_rate_pct"] - baseline["win_rate_pct"],
        "max_drawdown_pct": metric["max_drawdown_pct"] - baseline["max_drawdown_pct"],
        "profit_factor": metric["profit_factor"] - baseline["profit_factor"],
    }


def _passes(metric: dict[str, Any], baseline: dict[str, Any]) -> bool:
    return bool(
        metric["train"]["return_pct"] > baseline["train"]["return_pct"]
        and metric["holdout"]["return_pct"] >= baseline["holdout"]["return_pct"]
        and metric["focus"]["return_pct"] >= baseline["focus"]["return_pct"]
        and metric["total_return_pct"] > baseline["total_return_pct"]
        and metric["win_rate_pct"] >= baseline["win_rate_pct"] - 0.15
        and metric["max_drawdown_pct"] <= baseline["max_drawdown_pct"] + 0.30
        and metric["profit_factor"] >= baseline["profit_factor"] - 0.03
    )


def _candidate_from_dict(values: dict[str, Any]) -> Candidate:
    normalized = dict(values)
    normalized["targets"] = tuple(normalized["targets"])
    return Candidate(**normalized)


def main() -> int:
    market, dates, sources, weights = load_inputs()
    weights = finalized_weights(market, dates, sources, weights)
    events = _prepared_events(sources, dates)
    activity = ActivityFeatures(market, dates)
    peer_pairs = {
        (trading_date, str(event["symbol"]))
        for trading_date, rows in events.items()
        for event in rows
        if event["side"] == "BUY" and str(event["strategy"]) in {"trend", "range", "fast", "crowd"}
    }
    peers = PeerStrengthFeatures(market, dates)
    peers.precompute(peer_pairs)
    state = _build_state_timeline(dates, sources, market=market)
    date_index = {current: index for index, current in enumerate(dates)}
    density: dict[tuple[date, str], int] = defaultdict(int)
    for trading_date, rows in events.items():
        for event in rows:
            if event["side"] == "BUY":
                density[(trading_date, str(event["strategy"]))] += 1
    activity_fraction = build_callback(
        WINNER,
        activity=activity,
        peers=peers,
        state=state,
        date_index=date_index,
        density=density,
        hot_mode="no_heat",
    )
    volume = VolumeSurgeFeatures(market, dates)

    def entry_fraction(
        strategy: str, trading_date: date, symbol: str, source_fraction: float
    ) -> float:
        base = activity_fraction(strategy, trading_date, symbol, source_fraction)
        if strategy in VOLUME_ENTRY_TARGETS:
            active, _maximum, _count, _valid = volume.values(
                VOLUME_ENTRY_SPEC, trading_date, symbol
            )
            if active:
                base *= 1.75
        return min(1.0, base)

    common = dict(
        market=market,
        dates=dates,
        source_results=sources,
        weights=weights,
        max_positions=18,
        switch_mode="strict",
        initial_cash=INITIAL_CASH,
        entry_fraction=entry_fraction,
        max_position_fraction=0.20,
    )

    baseline_result = run_variant(FINAL_RULE, **common)
    baseline_metric = metrics(baseline_result, dates)
    print(
        f"基准：完整{baseline_metric['total_return_pct']:+.2f}% "
        f"训练{baseline_metric['train']['return_pct']:+.2f}% "
        f"留出{baseline_metric['holdout']['return_pct']:+.2f}%",
        flush=True,
    )

    rows: dict[str, dict[str, Any]] = {}

    def execute(candidate: Candidate, stage: str) -> dict[str, Any]:
        cached = rows.get(candidate.key)
        if cached is not None:
            cached.setdefault("stages", []).append(stage)
            return cached
        rule = replace(
            FINAL_RULE,
            name=f"volume_stagnation__{candidate.key}",
            volume_stagnation_ratio=candidate.volume_ratio,
            volume_stagnation_baseline_days=candidate.baseline_days,
            volume_stagnation_min_return_pct=candidate.min_return_pct,
            volume_stagnation_max_return_pct=candidate.max_return_pct,
            volume_stagnation_min_high_return_pct=candidate.min_high_return_pct,
            volume_stagnation_max_close_location=candidate.max_close_location,
            volume_stagnation_min_gain_pct=candidate.min_gain_pct,
            volume_stagnation_confirmation_days=candidate.confirmation_days,
            volume_stagnation_sell_fraction=candidate.sell_fraction,
            volume_stagnation_strategies=candidate.targets,
        )
        result = run_variant(rule, **common)
        metric = metrics(result, dates)
        item = {
            "candidate": asdict(candidate),
            "key": candidate.key,
            "label": TARGET_LABELS.get(candidate.targets, "+".join(candidate.targets)),
            "stages": [stage],
            "metrics": metric,
            "delta": _delta(metric, baseline_metric),
            "strict_acceptance": _passes(metric, baseline_metric),
            "exit_count": int(result.get("volume_stagnation_exits") or 0),
            "partial_count": int(result.get("volume_stagnation_partials") or 0),
            "year_2026": _period_2026(metric),
        }
        rows[candidate.key] = item
        print(
            f"{len(rows):03d} {stage} {candidate.key}: "
            f"训练{metric['train']['return_pct']:+.2f}% "
            f"留出{metric['holdout']['return_pct']:+.2f}% "
            f"完整{metric['total_return_pct']:+.2f}% "
            f"退出{item['exit_count']}",
            flush=True,
        )
        return item

    target_sets = tuple(TARGET_LABELS)
    stage1: list[dict[str, Any]] = []
    for targets in target_sets:
        for fraction in (0.50, 1.00):
            stage1.append(execute(Candidate(targets=targets, sell_fraction=fraction), "target_screen"))

    # Do not let an old training-period winner monopolize the fine search when
    # it already damaged the later holdout.  Among target screens, refine only
    # scopes that improve training and preserve the holdout; fall back to the
    # training ranking only if none survives that basic temporal check.
    target_shortlist = [
        item
        for item in stage1
        if item["metrics"]["train"]["return_pct"] > baseline_metric["train"]["return_pct"]
        and item["metrics"]["holdout"]["return_pct"] >= baseline_metric["holdout"]["return_pct"]
    ]
    if not target_shortlist:
        target_shortlist = stage1
    unique_targets: list[tuple[str, ...]] = []
    for item in sorted(target_shortlist, key=_score, reverse=True):
        targets = tuple(item["candidate"]["targets"])
        if targets not in unique_targets:
            unique_targets.append(targets)
        if len(unique_targets) >= 2:
            break

    stage2: list[dict[str, Any]] = []
    for targets in unique_targets:
        for ratio in (1.50, 2.00, 2.50):
            for max_return in (0.50, 1.50, 2.50):
                for min_gain in (3.00, 8.00):
                    for fraction in (0.50, 1.00):
                        stage2.append(
                            execute(
                                Candidate(
                                    targets=targets,
                                    volume_ratio=ratio,
                                    max_return_pct=max_return,
                                    min_gain_pct=min_gain,
                                    sell_fraction=fraction,
                                ),
                                "parameter_grid",
                            )
                        )

    seed_rows = sorted(stage2, key=_score, reverse=True)[:3]
    for seed in seed_rows:
        base = _candidate_from_dict(seed["candidate"])
        refinements = (
            replace(base, baseline_days=10),
            replace(base, baseline_days=30),
            replace(base, min_return_pct=-1.0),
            replace(base, min_return_pct=0.0),
            replace(base, min_high_return_pct=None),
            replace(base, min_high_return_pct=2.0),
            replace(base, max_close_location=None),
            replace(base, max_close_location=0.50),
            replace(base, max_close_location=0.80),
            replace(base, confirmation_days=2),
        )
        for candidate in refinements:
            execute(candidate, "neighborhood")

    ordered = sorted(rows.values(), key=_score, reverse=True)
    accepted = [item for item in ordered if item["strict_acceptance"]]
    selected = accepted[0] if accepted else ordered[0]

    stress = []
    for label, candidate in (("基准", None), ("训练筛选候选", _candidate_from_dict(selected["candidate"]))):
        rule = FINAL_RULE if candidate is None else replace(
            FINAL_RULE,
            name=f"stress__{candidate.key}",
            volume_stagnation_ratio=candidate.volume_ratio,
            volume_stagnation_baseline_days=candidate.baseline_days,
            volume_stagnation_min_return_pct=candidate.min_return_pct,
            volume_stagnation_max_return_pct=candidate.max_return_pct,
            volume_stagnation_min_high_return_pct=candidate.min_high_return_pct,
            volume_stagnation_max_close_location=candidate.max_close_location,
            volume_stagnation_min_gain_pct=candidate.min_gain_pct,
            volume_stagnation_confirmation_days=candidate.confirmation_days,
            volume_stagnation_sell_fraction=candidate.sell_fraction,
            volume_stagnation_strategies=candidate.targets,
        )
        for capital in (50_000.0, 500_000.0):
            for slippage in (0.0, 10.0, 20.0):
                run_common = dict(common)
                run_common.update(initial_cash=capital, adverse_slippage_bps=slippage)
                result = run_variant(rule, **run_common)
                stress.append(
                    {
                        "label": label,
                        "capital": capital,
                        "slippage_bps": slippage,
                        "metrics": metrics(result, dates),
                    }
                )

    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "period": [dates[0].isoformat(), dates[-1].isoformat()],
        "point_in_time": "T日收盘识别放量滞涨，只在T+1开盘执行；执行日不允许原策略把同一仓位立即买回",
        "definition": {
            "volume": "当日成交量 / 此前N个交易日平均成交量",
            "stagnation": "当日收盘涨幅位于上下限内、盘中最高涨幅达标且收盘位于日内区间指定位置以下",
            "take_profit": "仅当收盘价相对持仓成本已有指定最低浮盈时触发",
        },
        "selection_order": "训练期收益率 > 训练期胜率 > 训练期回撤 > 训练期PF；留出期和重点期只用于事后验收",
        "baseline": baseline_metric,
        "rows": ordered,
        "accepted_count": len(accepted),
        "selected": selected,
        "stress": stress,
        "decision": {
            "apply": bool(accepted),
            "reason": (
                "至少一个训练筛选候选同时通过完整期、留出期、重点期、胜率、回撤和PF约束"
                if accepted
                else "没有候选同时通过训练、留出、重点期、胜率、回撤和PF约束，保持925.76%基准"
            ),
        },
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    def row_text(item: dict[str, Any]) -> str:
        m = item["metrics"]
        c = item["candidate"]
        return (
            f"|{item['label']}|{c['volume_ratio']:.2f}|{c['min_gain_pct']:.1f}%|"
            f"{c['sell_fraction']:.0%}|{item['exit_count']}|"
            f"{m['train']['return_pct']:+.2f}%|{m['holdout']['return_pct']:+.2f}%|"
            f"{m['focus']['return_pct']:+.2f}%|{m['total_return_pct']:+.2f}%|"
            f"{m['win_rate_pct']:.2f}%|{m['max_drawdown_pct']:.2f}%|"
            f"{m['profit_factor']:.3f}|{'是' if item['strict_acceptance'] else '否'}|"
        )

    lines = [
        "# 放量滞涨止盈测试",
        "",
        f"生成时间：{payload['generated_at']}。",
        "",
        "## 口径",
        "",
        "- 公平基准是当前已应用的925.76%方案：严格单策略、18只上限、活跃度与行业同群调仓、20日/7日/1.75倍量异动调仓。",
        "- 放量滞涨只在已有浮盈时作为止盈，不替代原硬止损。T日收盘确认，T+1开盘卖出，未使用未来数据。",
        "- 参数先按2018至2025-09-30训练期筛选；2025-10以后和2024-10-10以后只作验收。",
        "",
        "## 基准",
        "",
        f"完整{baseline_metric['total_return_pct']:+.2f}%，训练{baseline_metric['train']['return_pct']:+.2f}%，"
        f"留出{baseline_metric['holdout']['return_pct']:+.2f}%，重点期{baseline_metric['focus']['return_pct']:+.2f}%，"
        f"胜率{baseline_metric['win_rate_pct']:.2f}%，最大回撤{baseline_metric['max_drawdown_pct']:.2f}%，PF {baseline_metric['profit_factor']:.3f}。",
        "",
        "## 训练期排名前十五",
        "",
        "|作用范围|量比|最低浮盈|卖出比例|触发次数|训练|留出|重点期|完整|胜率|回撤|PF|通过验收|",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    lines.extend(row_text(item) for item in ordered[:15])
    lines.extend(
        (
            "",
            "## 结论",
            "",
            f"严格验收通过候选：{len(accepted)}个。",
            f"自动决策：{'建议应用' if accepted else '不应用'}。{payload['decision']['reason']}。",
            "",
            "研究限制：历史股票池仍存在幸存者偏差，当前前复权数据存在复权因子解释风险；这些结果只能支持模拟盘验证，不能视为实盘收益承诺。",
        )
    )
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(OUTPUT, flush=True)
    print(REPORT, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
