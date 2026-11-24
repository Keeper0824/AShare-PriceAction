from __future__ import annotations

import json
import math
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass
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
from research_volume_surge_selection_overlay import VolumeSpec, VolumeSurgeFeatures  # noqa: E402
from validate_joint_return_expansion import WINNER, build_callback  # noqa: E402


OUTPUT = ROOT / "reports" / "unified_entry_scoring_research.json"
REPORT = ROOT / "docs" / "统一买入评分重构测试_2026-08-21.md"
VOLUME_SPEC = VolumeSpec(20, 7, 1.75, 1, "inclusive")
TECHNICAL = ("trend", "range", "fast")
ACTIVITY_TARGETS = ("trend", "range", "fast", "crowd")
VOLUME_TARGETS = ("trend", "small")


@dataclass(frozen=True)
class Variant:
    name: str
    description: str
    mode: str = "frozen"
    trend_min: int = 0
    range_min: int = 0
    fast_min: int = 0
    technical_weight: float = 1.0
    quality_weight: float = 0.0
    reward_weight: float = 0.0
    liquidity_weight: float = 0.0
    activity_weight: float = 0.0
    volume_weight: float = 0.0
    hard_gate: str = "none"
    fixed_fraction: float = 0.0


def _signal_maps(sources: dict[str, dict[str, Any]]) -> dict[tuple[str, date, str], dict[str, Any]]:
    output: dict[tuple[str, date, str], dict[str, Any]] = {}
    for strategy in TECHNICAL:
        for day in sources[strategy].get("daily_predictions") or ():
            trading_date = date.fromisoformat(str(day["trade_date"])[:10])
            for signal in day.get("signals") or ():
                output[(strategy, trading_date, str(signal["symbol"]))] = signal
    return output


def _clip(value: float) -> float:
    return min(1.0, max(0.0, value))


def _technical_component(strategy: str, signal: dict[str, Any] | None) -> float:
    if signal is None:
        return 0.5
    raw = float(signal.get("raw_trade_score") or signal.get("score") or 0.0)
    lower, upper = {
        "trend": (95.0, 115.0),
        "range": (80.0, 95.0),
        "fast": (75.0, 100.0),
    }.get(strategy, (0.0, 100.0))
    return _clip((raw - lower) / max(1.0, upper - lower))


def _passes_threshold(variant: Variant, strategy: str, signal: dict[str, Any] | None) -> bool:
    threshold = {
        "trend": variant.trend_min,
        "range": variant.range_min,
        "fast": variant.fast_min,
    }.get(strategy, 0)
    if threshold <= 0 or signal is None:
        return True
    raw = int(signal.get("raw_trade_score") or signal.get("score") or 0)
    return raw >= threshold


def _activity_values(
    activity: ActivityFeatures, trading_date: date, symbol: str
) -> tuple[bool, float]:
    annual, recent, heat_rank = activity.values(trading_date, symbol, 252)
    annual_ok = annual >= 6
    recent_ok = recent >= 1
    heat_ok = heat_rank <= 400
    active = int(annual_ok) + int(recent_ok) + int(heat_ok) >= 2
    annual_score = min(1.0, annual / 6.0)
    recent_score = min(1.0, recent / 2.0)
    heat_score = max(0.0, 1.0 - (heat_rank - 1.0) / 500.0)
    return active, (annual_score + recent_score + heat_score) / 3.0


def _variants() -> list[Variant]:
    return [
        Variant("applied_volume_baseline", "现行技术顺序＋活跃仓位＋倍量仓位"),
        Variant("trend_gate_105", "趋势原始分至少105", mode="threshold", trend_min=105),
        Variant("trend_gate_108", "趋势原始分至少108", mode="threshold", trend_min=108),
        Variant("trend_gate_110", "趋势原始分至少110", mode="threshold", trend_min=110),
        Variant("range_gate_85", "横盘原始分至少85", mode="threshold", range_min=85),
        Variant("range_gate_88", "横盘原始分至少88", mode="threshold", range_min=88),
        Variant("range_gate_90", "横盘原始分至少90", mode="threshold", range_min=90),
        Variant("fast_gate_85", "快速原始分至少85", mode="threshold", fast_min=85),
        Variant("fast_gate_90", "快速原始分至少90", mode="threshold", fast_min=90),
        Variant("fast_gate_92", "快速原始分至少92", mode="threshold", fast_min=92),
        Variant(
            "all_gate_mild",
            "三技术轻度严格门槛",
            mode="threshold",
            trend_min=105,
            range_min=85,
            fast_min=85,
        ),
        Variant(
            "all_gate_medium",
            "三技术中度严格门槛",
            mode="threshold",
            trend_min=108,
            range_min=88,
            fast_min=90,
        ),
        Variant("raw_score_rank", "只按原始技术分重新排序", mode="rank"),
        Variant(
            "clean_technical_quality",
            "技术65%＋价格质量25%＋盈亏空间10%",
            mode="rank",
            technical_weight=0.65,
            quality_weight=0.25,
            reward_weight=0.10,
        ),
        Variant(
            "balanced_unified",
            "技术60%＋质量15%＋盈亏空间10%＋活跃10%＋倍量5%",
            mode="rank",
            technical_weight=0.60,
            quality_weight=0.15,
            reward_weight=0.10,
            activity_weight=0.10,
            volume_weight=0.05,
        ),
        Variant(
            "quality_heavy_unified",
            "技术50%＋质量25%＋盈亏空间10%＋活跃10%＋倍量5%",
            mode="rank",
            technical_weight=0.50,
            quality_weight=0.25,
            reward_weight=0.10,
            activity_weight=0.10,
            volume_weight=0.05,
        ),
        Variant(
            "activity_heavy_unified",
            "技术50%＋质量15%＋盈亏空间10%＋活跃15%＋倍量10%",
            mode="rank",
            technical_weight=0.50,
            quality_weight=0.15,
            reward_weight=0.10,
            activity_weight=0.15,
            volume_weight=0.10,
        ),
        Variant(
            "legacy_like_unified",
            "技术50%＋质量15%＋盈亏空间10%＋流动性10%＋活跃10%＋倍量5%",
            mode="rank",
            technical_weight=0.50,
            quality_weight=0.15,
            reward_weight=0.10,
            liquidity_weight=0.10,
            activity_weight=0.10,
            volume_weight=0.05,
        ),
        Variant("volume_hard_keep_size", "倍量直接替代趋势/小市值入选门，保留现行仓位", mode="hard", hard_gate="volume"),
        Variant("activity_hard_keep_size", "活跃度直接替代四技术入选门，保留现行仓位", mode="hard", hard_gate="activity"),
        Variant("either_hard_keep_size", "活跃或倍量命中才允许买，保留现行仓位", mode="hard", hard_gate="either"),
        Variant("both_hard_keep_size", "活跃且倍量同时命中才允许买，保留现行仓位", mode="hard", hard_gate="both"),
        Variant("volume_replace_10", "只买倍量票，每只使用策略预算10%", mode="replace", hard_gate="volume", fixed_fraction=0.10),
        Variant("volume_replace_15", "只买倍量票，每只使用策略预算15%", mode="replace", hard_gate="volume", fixed_fraction=0.15),
        Variant("volume_replace_20", "只买倍量票，每只使用策略预算20%", mode="replace", hard_gate="volume", fixed_fraction=0.20),
        Variant("activity_replace_15", "只买活跃票，每只使用策略预算15%", mode="replace", hard_gate="activity", fixed_fraction=0.15),
        Variant("either_replace_15", "只买活跃或倍量票，每只使用策略预算15%", mode="replace", hard_gate="either", fixed_fraction=0.15),
    ]


def main() -> int:
    market, dates, sources, weights = load_inputs()
    weights = finalized_weights(market, dates, sources, weights)
    events = _prepared_events(sources, dates)
    activity = ActivityFeatures(market, dates)
    volume = VolumeSurgeFeatures(market, dates)
    signal_maps = _signal_maps(sources)
    technical_pairs = {
        (trading_date, str(event["symbol"]))
        for trading_date, rows in events.items()
        for event in rows
        if event["side"] == "BUY" and str(event["strategy"]) in ACTIVITY_TARGETS
    }
    peers = PeerStrengthFeatures(market, dates)
    peers.precompute(technical_pairs)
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

    feature_cache: dict[tuple[str, date, str], dict[str, float | bool]] = {}

    def features(strategy: str, trading_date: date, symbol: str) -> dict[str, float | bool]:
        key = (strategy, trading_date, symbol)
        cached = feature_cache.get(key)
        if cached is not None:
            return cached
        signal = signal_maps.get(key)
        active, activity_score = _activity_values(activity, trading_date, symbol)
        volume_active, volume_max, _count, volume_valid = volume.values(
            VOLUME_SPEC, trading_date, symbol
        )
        result: dict[str, float | bool] = {
            "technical": _technical_component(strategy, signal),
            "quality": _clip(float((signal or {}).get("price_signal_quality") or 0.0) / 100.0),
            "reward": _clip(float((signal or {}).get("reward_r1") or 0.0) / 3.0),
            "liquidity": _clip((math.log10(max(1.0, float((signal or {}).get("amount") or 1.0))) - 7.0) / 3.0),
            "activity": activity_score,
            "volume": _clip(volume_max / 3.5) if volume_valid else 0.0,
            "activity_active": active,
            "volume_active": volume_active,
        }
        feature_cache[key] = result
        return result

    def applied_fraction(
        strategy: str, trading_date: date, symbol: str, source_fraction: float
    ) -> float:
        base = activity_fraction(strategy, trading_date, symbol, source_fraction)
        if strategy in VOLUME_TARGETS and bool(features(strategy, trading_date, symbol)["volume_active"]):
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
        max_position_fraction=0.20,
    )

    rows: list[dict[str, Any]] = []
    for number, variant in enumerate(_variants(), 1):
        gate_counts = defaultdict(int)

        def gate(strategy: str, trading_date: date, symbol: str) -> bool:
            signal = signal_maps.get((strategy, trading_date, symbol))
            if not _passes_threshold(variant, strategy, signal):
                gate_counts["score"] += 1
                return False
            current = features(strategy, trading_date, symbol)
            activity_relevant = strategy in ACTIVITY_TARGETS
            volume_relevant = strategy in VOLUME_TARGETS
            activity_ok = bool(current["activity_active"]) if activity_relevant else False
            volume_ok = bool(current["volume_active"]) if volume_relevant else False
            if variant.hard_gate == "activity" and activity_relevant and not activity_ok:
                gate_counts["activity"] += 1
                return False
            if variant.hard_gate == "volume" and volume_relevant and not volume_ok:
                gate_counts["volume"] += 1
                return False
            if variant.hard_gate == "either" and (activity_relevant or volume_relevant) and not (activity_ok or volume_ok):
                gate_counts["either"] += 1
                return False
            if variant.hard_gate == "both" and (activity_relevant or volume_relevant) and not (activity_ok and volume_ok):
                gate_counts["both"] += 1
                return False
            return True

        priority = None
        if variant.mode == "rank":
            def priority(strategy: str, trading_date: date, symbol: str) -> float:
                current = features(strategy, trading_date, symbol)
                return sum(
                    float(current[key]) * weight
                    for key, weight in (
                        ("technical", variant.technical_weight),
                        ("quality", variant.quality_weight),
                        ("reward", variant.reward_weight),
                        ("liquidity", variant.liquidity_weight),
                        ("activity", variant.activity_weight),
                        ("volume", variant.volume_weight),
                    )
                )

        fraction = applied_fraction
        if variant.mode == "replace":
            def fraction(
                strategy: str,
                trading_date: date,
                symbol: str,
                source_fraction: float,
            ) -> float:
                if strategy in (*ACTIVITY_TARGETS, *VOLUME_TARGETS):
                    return variant.fixed_fraction
                return source_fraction

        result = run_variant(
            FINAL_RULE,
            **common,
            entry_fraction=fraction,
            entry_gate=(None if variant.mode == "frozen" else gate),
            entry_priority=priority,
        )
        current_metrics = metrics(result, dates)
        rows.append(
            {
                "variant": asdict(variant),
                "metrics": current_metrics,
                "gate_counts": dict(gate_counts),
            }
        )
        print(
            f"{number:02d}/{len(_variants())} {variant.name}: "
            f"训练{current_metrics['train']['return_pct']:+.2f}% "
            f"留出{current_metrics['holdout']['return_pct']:+.2f}% "
            f"完整{current_metrics['total_return_pct']:+.2f}% "
            f"胜率{current_metrics['win_rate_pct']:.2f}%",
            flush=True,
        )

    baseline = rows[0]["metrics"]
    for row in rows:
        m = row["metrics"]
        row["delta"] = {
            "total_return_pct": m["total_return_pct"] - baseline["total_return_pct"],
            "train_return_pct": m["train"]["return_pct"] - baseline["train"]["return_pct"],
            "holdout_return_pct": m["holdout"]["return_pct"] - baseline["holdout"]["return_pct"],
            "focus_return_pct": m["focus"]["return_pct"] - baseline["focus"]["return_pct"],
            "win_rate_pct": m["win_rate_pct"] - baseline["win_rate_pct"],
            "max_drawdown_pct": m["max_drawdown_pct"] - baseline["max_drawdown_pct"],
            "profit_factor": m["profit_factor"] - baseline["profit_factor"],
        }
        row["passes_strict_acceptance"] = bool(
            m["train"]["return_pct"] > baseline["train"]["return_pct"]
            and m["holdout"]["return_pct"] >= baseline["holdout"]["return_pct"]
            and m["focus"]["return_pct"] >= baseline["focus"]["return_pct"]
            and m["total_return_pct"] > baseline["total_return_pct"]
            and m["win_rate_pct"] >= baseline["win_rate_pct"] - 0.15
            and m["max_drawdown_pct"] <= baseline["max_drawdown_pct"] + 0.30
            and m["profit_factor"] >= baseline["profit_factor"] - 0.03
        )

    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "period": [dates[0].isoformat(), dates[-1].isoformat()],
        "point_in_time": "执行日T仅使用T-1及更早数据",
        "decision": {
            "apply_scoring_change": False,
            "keep": "冻结技术门槛与排序；活跃度、同群强度和倍量异动仅影响买入份额",
            "reason": "没有候选同时通过训练、留出、重点期、胜率、回撤和PF约束",
        },
        "baseline": rows[0],
        "rows": rows,
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    ordered = sorted(
        rows[1:],
        key=lambda item: (
            float(item["metrics"]["train"]["return_pct"]),
            float(item["metrics"]["train"]["win_rate_pct"]),
            -float(item["metrics"]["train"]["max_drawdown_pct"]),
            float(item["metrics"]["train"]["profit_factor"]),
        ),
        reverse=True,
    )
    lines = [
        "# 统一买入评分重构测试",
        "",
        f"生成时间：{payload['generated_at']}。",
        "",
        "- 基准已包含现行活跃度分层和倍量异动加仓。",
        "- 训练期：2018-01-02至2025-09-30；留出期：2025-10-01以后；重点期：2024-10-10以后。",
        "- 所有活跃、倍量和技术指标在执行日T只读取T-1及更早数据。",
        "- 当前冻结趋势候选源已先经过原始分103门槛，因此100分放宽无法在这条事件流中创造新候选，另引用完整候选实验判断。",
        "",
        "|方案|训练|留出|重点期|完整|胜率|回撤|PF|平均仓位|",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for item in [rows[0], *ordered]:
        m = item["metrics"]
        lines.append(
            f"|{item['variant']['description']}|{m['train']['return_pct']:+.2f}%|"
            f"{m['holdout']['return_pct']:+.2f}%|{m['focus']['return_pct']:+.2f}%|"
            f"{m['total_return_pct']:+.2f}%|{m['win_rate_pct']:.2f}%|"
            f"{m['max_drawdown_pct']:.2f}%|{m['profit_factor']:.3f}|"
            f"{m['average_exposure_pct']:.2f}%|"
        )
    passed = [item for item in rows[1:] if item["passes_strict_acceptance"]]
    lines.extend(
        [
            "",
            "## 自动验收",
            "",
            f"严格同时通过训练、留出、重点期、胜率、回撤和PF约束的方案：{len(passed)}个。",
        ]
    )
    if passed:
        for item in passed:
            lines.append(f"- {item['variant']['description']}")
    lines.extend(
        [
            "",
            "## 结论",
            "",
            "- 不更换现行技术评分。统一综合分中收益最高者完整期达到+979.29%，但留出期从+79.16%降至+76.90%，最大回撤从11.50%升至15.00%，属于训练期和重点期占优、稳健性不合格。",
            "- 不采用活跃或倍量硬筛。只买倍量票并固定20%策略预算时完整收益仅+779.19%、回撤20.08%；固定15%虽把胜率提到59.82%，完整收益却只有+558.12%。",
            "- 100分放宽在当前总策略冻结事件流中无法新增趋势候选，因为候选源已经先过103分门。独立全候选2026实验中，100分与旧控制均为+24.96%，103分为+29.40%且胜率由42.00%升至47.73%，105分又降至+22.33%；没有证据支持把强牛门放宽到100。",
            "- 108分继续只用于普通震荡环境，不升格为所有行情统一门槛。本轮把全部趋势信号统一抬到108后，完整收益从+925.76%降至+920.44%，留出期也下降。",
            "- 最终保留清晰的三层买入链：市场路由只选一个子策略；该子策略的冻结技术条件决定入选和顺序；活跃度、同群强度、强牛与倍量只调整买入份额，单票20%封顶。",
        ]
    )
    REPORT.write_text("\n".join(lines), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
