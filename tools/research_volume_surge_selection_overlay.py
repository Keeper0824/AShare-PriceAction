from __future__ import annotations

import json
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable

import numpy as np


ROOT = Path(__file__).resolve().parents[1]
RESTORE = ROOT / "cache" / "backtest_restore_tmp"
for item in (ROOT, ROOT / "tools", RESTORE):
    if str(item) not in sys.path:
        sys.path.insert(0, str(item))

OUTPUT = ROOT / "reports" / "volume_surge_selection_overlay_search.json"
REPORT = ROOT / "docs" / "倍量异动选股增强测试_2026-08-20.md"
TARGETS = ("trend", "range", "fast", "crowd")
LABELS = {
    "trend": "趋势回调",
    "range": "横盘轮动",
    "fast": "快速突破",
    "crowd": "抱团龙头动量",
    "small": "小市值反转",
}
ALL_STRATEGIES = (*TARGETS, "small")


@dataclass(frozen=True)
class VolumeSpec:
    baseline_days: int
    recent_days: int
    multiple: float
    minimum_days: int
    denominator: str

    @property
    def label(self) -> str:
        suffix = "前置均量" if self.denominator == "prior" else "含异动月均量"
        return (
            f"b{self.baseline_days}_r{self.recent_days}_x{self.multiple:g}"
            f"_n{self.minimum_days}_{suffix}"
        )


@dataclass(frozen=True)
class OverlayVariant:
    name: str
    spec: VolumeSpec | None
    mode: str
    size_multiplier: float
    rank_weight: float
    targets: tuple[str, ...]


class VolumeSurgeFeatures:
    """Point-in-time raw-volume surge features.

    An order executed on T can only inspect the completed T-1 bar and earlier
    bars.  ``prior`` excludes the recent observation window from the baseline;
    ``inclusive`` implements the literal trailing-month average, including the
    observed surge days.
    """

    def __init__(self, market: Any, dates: tuple[date, ...]) -> None:
        self.market = market
        self.volume = np.asarray(market.volume, dtype=float)
        self.rows = {current: int(market.date_index[current]) - 1 for current in dates}
        self._cache: dict[tuple[VolumeSpec, date, str], tuple[bool, float, int, bool]] = {}

    def values(
        self,
        spec: VolumeSpec,
        trading_date: date,
        symbol: str,
    ) -> tuple[bool, float, int, bool]:
        key = (spec, trading_date, symbol)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        row = self.rows.get(trading_date, -1)
        column = self.market.symbol_index.get(symbol)
        if column is None or row < 0:
            result = (False, 0.0, 0, False)
            self._cache[key] = result
            return result
        recent_start = row - spec.recent_days + 1
        if spec.denominator == "prior":
            baseline_end = recent_start - 1
            baseline_start = baseline_end - spec.baseline_days + 1
        elif spec.denominator == "inclusive":
            baseline_end = row
            baseline_start = row - spec.baseline_days + 1
        else:
            raise ValueError(spec.denominator)
        if recent_start < 0 or baseline_start < 0:
            result = (False, 0.0, 0, False)
            self._cache[key] = result
            return result
        baseline = self.volume[baseline_start : baseline_end + 1, column]
        recent = self.volume[recent_start : row + 1, column]
        baseline_valid = np.isfinite(baseline) & (baseline > 0)
        recent_valid = np.isfinite(recent) & (recent > 0)
        required_baseline = max(10, int(np.ceil(spec.baseline_days * 0.80)))
        if int(baseline_valid.sum()) < required_baseline or int(recent_valid.sum()) < spec.recent_days:
            result = (False, 0.0, 0, False)
            self._cache[key] = result
            return result
        average = float(np.mean(baseline[baseline_valid]))
        if not np.isfinite(average) or average <= 0:
            result = (False, 0.0, 0, False)
            self._cache[key] = result
            return result
        ratios = recent / average
        count = int(np.sum(ratios >= spec.multiple))
        maximum = float(np.max(ratios))
        result = (count >= spec.minimum_days, maximum, count, True)
        self._cache[key] = result
        return result


def _rank_key(item: dict[str, Any]) -> tuple[float, float, float, float]:
    train = item["metrics"]["train"]
    return (
        float(train["return_pct"]),
        float(train["win_rate_pct"]),
        -float(train["max_drawdown_pct"]),
        float(train["profit_factor"]),
    )


def _metric_delta(candidate: dict[str, Any], baseline: dict[str, Any]) -> dict[str, float]:
    return {
        "total_return_pct": candidate["total_return_pct"] - baseline["total_return_pct"],
        "win_rate_pct": candidate["win_rate_pct"] - baseline["win_rate_pct"],
        "max_drawdown_pct": candidate["max_drawdown_pct"] - baseline["max_drawdown_pct"],
        "profit_factor": candidate["profit_factor"] - baseline["profit_factor"],
        "train_return_pct": candidate["train"]["return_pct"] - baseline["train"]["return_pct"],
        "holdout_return_pct": candidate["holdout"]["return_pct"] - baseline["holdout"]["return_pct"],
        "focus_return_pct": candidate["focus"]["return_pct"] - baseline["focus"]["return_pct"],
    }


def _passes_acceptance(candidate: dict[str, Any], baseline: dict[str, Any]) -> bool:
    return bool(
        candidate["train"]["return_pct"] > baseline["train"]["return_pct"]
        and candidate["holdout"]["return_pct"] >= baseline["holdout"]["return_pct"]
        and candidate["focus"]["return_pct"] >= baseline["focus"]["return_pct"]
        and candidate["total_return_pct"] > baseline["total_return_pct"]
        and candidate["win_rate_pct"] >= baseline["win_rate_pct"] - 0.15
        and candidate["max_drawdown_pct"] <= baseline["max_drawdown_pct"] + 0.30
        and candidate["profit_factor"] >= baseline["profit_factor"] - 0.03
    )


def _spec_grid() -> list[VolumeSpec]:
    output: list[VolumeSpec] = []
    for denominator in ("prior", "inclusive"):
        for baseline_days in (15, 20, 30):
            for recent_days in (1, 3, 5):
                counts = (1,) if recent_days == 1 else ((1, 2) if recent_days == 3 else (1, 2, 3))
                for minimum_days in counts:
                    for multiple in (1.5, 2.0, 2.5, 3.0):
                        output.append(
                            VolumeSpec(
                                baseline_days=baseline_days,
                                recent_days=recent_days,
                                multiple=multiple,
                                minimum_days=minimum_days,
                                denominator=denominator,
                            )
                        )
    return output


def _volume_coverage(
    features: VolumeSurgeFeatures,
    spec: VolumeSpec,
    buy_pairs: set[tuple[str, date, str]],
) -> dict[str, Any]:
    by_strategy: dict[str, dict[str, int]] = defaultdict(lambda: {"total": 0, "valid": 0, "active": 0})
    for strategy, trading_date, symbol in buy_pairs:
        active, _maximum, _count, valid = features.values(spec, trading_date, symbol)
        row = by_strategy[strategy]
        row["total"] += 1
        row["valid"] += int(valid)
        row["active"] += int(active)
    output: dict[str, Any] = {}
    for strategy, row in sorted(by_strategy.items()):
        output[strategy] = {
            **row,
            "valid_pct": round(row["valid"] / max(1, row["total"]) * 100.0, 3),
            "active_pct": round(row["active"] / max(1, row["valid"]) * 100.0, 3),
        }
    return output


def main() -> int:
    # Keep the point-in-time feature classes importable by unit tests without
    # loading the archived strategy implementation tree.  The heavy replay
    # dependencies are needed only when this research program is executed.
    from audit_dynamic_router_transaction_replay import _prepared_events
    from backtest_dynamic_strategy_router_2018_2026 import _build_state_timeline
    from backtest_total_trend_exit_2018_2026 import load_inputs, run_variant
    from optimize_activity_position_tilts import (
        ActivityFeatures,
        finalized_weights,
        metrics,
    )
    from optimize_activity_scoring_and_concentration import signal_scores
    from optimize_recent_full_board_overlay import FINAL_RULE, INITIAL_CASH
    from research_return_expansion_all_directions import PeerStrengthFeatures
    from validate_joint_return_expansion import WINNER, build_callback

    market, dates, sources, weights = load_inputs()
    weights = finalized_weights(market, dates, sources, weights)
    activity = ActivityFeatures(market, dates)
    events = _prepared_events(sources, dates)
    technical_pairs = {
        (trading_date, str(event["symbol"]))
        for trading_date, rows in events.items()
        for event in rows
        if event["side"] == "BUY" and str(event["strategy"]) in TARGETS
    }
    buy_pairs = {
        (str(event["strategy"]), trading_date, str(event["symbol"]))
        for trading_date, rows in events.items()
        for event in rows
        if event["side"] == "BUY" and str(event["strategy"]) in ALL_STRATEGIES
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
    technical_scores = signal_scores(sources)
    volume = VolumeSurgeFeatures(market, dates)
    base_fraction = build_callback(
        WINNER,
        activity=activity,
        peers=peers,
        state=state,
        date_index=date_index,
        density=density,
        hot_mode="no_heat",
    )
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

    def execute(
        variant: OverlayVariant | None,
        *,
        slippage_bps: float = 0.0,
        capital: float = INITIAL_CASH,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        if variant is None:
            fraction = base_fraction
            gate = None
            priority = None
        else:
            targets = set(variant.targets)

            def fraction(
                strategy: str,
                trading_date: date,
                symbol: str,
                source_fraction: float,
            ) -> float:
                base = base_fraction(strategy, trading_date, symbol, source_fraction)
                if variant.spec is None or strategy not in targets:
                    return base
                active, _maximum, _count, _valid = volume.values(variant.spec, trading_date, symbol)
                if active and variant.mode in {"size", "size_rank"}:
                    return min(1.0, base * variant.size_multiplier)
                return base

            def gate(strategy: str, trading_date: date, symbol: str) -> bool:
                if variant.mode != "gate" or variant.spec is None or strategy not in targets:
                    return True
                active, _maximum, _count, valid = volume.values(variant.spec, trading_date, symbol)
                return bool(valid and active)

            if variant.mode in {"rank", "size_rank", "technical_rank"}:
                def priority(strategy: str, trading_date: date, symbol: str) -> float:
                    technical = min(
                        1.0,
                        max(0.0, technical_scores.get((strategy, trading_date, symbol), 0.0) / 120.0),
                    )
                    if variant.mode == "technical_rank" or variant.spec is None or strategy not in targets:
                        return technical
                    active, maximum, _count, valid = volume.values(variant.spec, trading_date, symbol)
                    if not valid:
                        volume_score = 0.0
                    elif active:
                        volume_score = min(1.0, maximum / max(1e-9, variant.spec.multiple * 2.0))
                    else:
                        volume_score = min(0.49, maximum / max(1e-9, variant.spec.multiple * 2.0))
                    weight = variant.rank_weight
                    return (1.0 - weight) * technical + weight * volume_score
            else:
                priority = None

        result = run_variant(
            FINAL_RULE,
            **{**common, "initial_cash": capital},
            adverse_slippage_bps=slippage_bps,
            entry_fraction=fraction,
            entry_gate=gate,
            entry_priority=priority,
        )
        return metrics(result, dates), result

    baseline_metrics, baseline_result = execute(None)
    print(
        "当前基准："
        f"训练{baseline_metrics['train']['return_pct']:+.2f}% "
        f"留出{baseline_metrics['holdout']['return_pct']:+.2f}% "
        f"完整{baseline_metrics['total_return_pct']:+.2f}%",
        flush=True,
    )

    stage_one: list[dict[str, Any]] = []
    specs = _spec_grid()
    for number, spec in enumerate(specs, 1):
        variant = OverlayVariant(
            name=f"初筛_四技术_{spec.label}_加仓1.10",
            spec=spec,
            mode="size",
            size_multiplier=1.10,
            rank_weight=0.0,
            targets=TARGETS,
        )
        current_metrics, _ = execute(variant)
        stage_one.append({"variant": asdict(variant), "metrics": current_metrics})
        if number % 12 == 0 or number == len(specs):
            print(
                f"倍量参数初筛 {number}/{len(specs)}："
                f"训练{current_metrics['train']['return_pct']:+.2f}% "
                f"留出{current_metrics['holdout']['return_pct']:+.2f}%",
                flush=True,
            )

    top_specs: list[VolumeSpec] = []
    for item in sorted(stage_one, key=_rank_key, reverse=True):
        data = item["variant"]["spec"]
        spec = VolumeSpec(**data)
        if spec not in top_specs:
            top_specs.append(spec)
        if len(top_specs) >= 6:
            break

    stage_two_variants: list[OverlayVariant] = [
        OverlayVariant(
            name="技术分重新排序对照",
            spec=None,
            mode="technical_rank",
            size_multiplier=1.0,
            rank_weight=0.0,
            targets=TARGETS,
        )
    ]
    for spec in top_specs:
        for size_multiplier in (1.05, 1.15, 1.20):
            stage_two_variants.append(
                OverlayVariant(
                    name=f"四技术_{spec.label}_加仓{size_multiplier:.2f}",
                    spec=spec,
                    mode="size",
                    size_multiplier=size_multiplier,
                    rank_weight=0.0,
                    targets=TARGETS,
                )
            )
        for rank_weight in (0.05, 0.10, 0.20):
            stage_two_variants.append(
                OverlayVariant(
                    name=f"四技术_{spec.label}_排序权重{rank_weight:.2f}",
                    spec=spec,
                    mode="rank",
                    size_multiplier=1.0,
                    rank_weight=rank_weight,
                    targets=TARGETS,
                )
            )
        for rank_weight in (0.05, 0.10):
            stage_two_variants.append(
                OverlayVariant(
                    name=f"四技术_{spec.label}_加仓1.10_排序{rank_weight:.2f}",
                    spec=spec,
                    mode="size_rank",
                    size_multiplier=1.10,
                    rank_weight=rank_weight,
                    targets=TARGETS,
                )
            )
        stage_two_variants.append(
            OverlayVariant(
                name=f"四技术_{spec.label}_硬过滤",
                spec=spec,
                mode="gate",
                size_multiplier=1.0,
                rank_weight=0.0,
                targets=TARGETS,
            )
        )
    for spec in top_specs[:3]:
        for targets in (("trend",), ("range",), ("fast",), ("crowd",), ("small",), ALL_STRATEGIES):
            target_label = "+".join(LABELS[item] for item in targets)
            stage_two_variants.append(
                OverlayVariant(
                    name=f"分策略_{target_label}_{spec.label}_加仓1.15",
                    spec=spec,
                    mode="size",
                    size_multiplier=1.15,
                    rank_weight=0.0,
                    targets=tuple(targets),
                )
            )

    stage_two: list[dict[str, Any]] = []
    for number, variant in enumerate(stage_two_variants, 1):
        current_metrics, _ = execute(variant)
        stage_two.append({"variant": asdict(variant), "metrics": current_metrics})
        if number % 10 == 0 or number == len(stage_two_variants):
            print(
                f"接入方式复核 {number}/{len(stage_two_variants)}："
                f"训练{current_metrics['train']['return_pct']:+.2f}% "
                f"留出{current_metrics['holdout']['return_pct']:+.2f}%",
                flush=True,
            )

    all_results = stage_one + stage_two
    ranked = sorted(all_results, key=_rank_key, reverse=True)
    accepted = [item for item in ranked if _passes_acceptance(item["metrics"], baseline_metrics)]
    selected = accepted[0] if accepted else None

    stress: list[dict[str, Any]] = []
    stress_variants: list[tuple[str, OverlayVariant | None]] = [("当前基准", None)]
    if selected is not None:
        data = selected["variant"]
        spec = VolumeSpec(**data["spec"]) if data.get("spec") else None
        selected_variant = OverlayVariant(
            name=data["name"],
            spec=spec,
            mode=data["mode"],
            size_multiplier=float(data["size_multiplier"]),
            rank_weight=float(data["rank_weight"]),
            targets=tuple(data["targets"]),
        )
        stress_variants.append(("倍量候选", selected_variant))
    for label, variant in stress_variants:
        for capital in (50_000.0, 500_000.0):
            for slippage in (0.0, 10.0, 20.0):
                current_metrics, _ = execute(variant, capital=capital, slippage_bps=slippage)
                stress.append(
                    {
                        "label": label,
                        "capital": capital,
                        "slippage_bps": slippage,
                        "metrics": current_metrics,
                    }
                )

    coverage = (
        _volume_coverage(volume, VolumeSpec(**selected["variant"]["spec"]), buy_pairs)
        if selected is not None and selected["variant"].get("spec")
        else {}
    )
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "period": [dates[0].isoformat(), dates[-1].isoformat()],
        "data_field": "market.volume (raw historical volume field; unit cancels in ratios)",
        "point_in_time_rule": "execution T uses completed T-1 and earlier bars only",
        "search_space": {
            "baseline_days": [15, 20, 30],
            "recent_days": [1, 3, 5],
            "multiple": [1.5, 2.0, 2.5, 3.0],
            "minimum_days": "1; recent 3 also 2; recent 5 also 2 or 3",
            "denominator": ["prior", "inclusive"],
            "stage_one_count": len(stage_one),
            "stage_two_count": len(stage_two),
        },
        "baseline": {"metrics": baseline_metrics},
        "stage_one": stage_one,
        "stage_two": stage_two,
        "accepted_count": len(accepted),
        "selected": selected,
        "selected_delta": _metric_delta(selected["metrics"], baseline_metrics) if selected else None,
        "selected_coverage": coverage,
        "stress": stress,
        "limitations": [
            "The dense market cache identifies current-universe survivorship bias.",
            "Volume is true raw share volume, but historical float-share changes can alter comparability.",
            "Parameter selection is training-first; holdout and focus periods are acceptance checks, not ranking inputs.",
            "No production setting is changed by this research script.",
        ],
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    lines = [
        "# 倍量异动选股增强测试",
        "",
        f"生成时间：{payload['generated_at']}；回测区间：{payload['period'][0]}至{payload['period'][1]}。",
        "",
        "## 口径",
        "",
        "- 使用底层真实历史成交量字段，不拿成交额冒充成交量；倍数是无量纲比值，不依赖源字段按股还是按手计量。",
        "- T日执行只读取T-1及更早的完整日线。观察最近1、3、5个交易日，基准均量测试15、20、30日，倍数测试1.5、2、2.5、3倍。",
        "- 同时测试两种分母：前置均量会把异动观察日排除；含异动月均量按字面把最近异动日也计入月均量。",
        "- 第一阶段只给倍量股柔性加10%买入份额，不删除原信号；第二阶段再测试加仓强度、排序、小市值及硬过滤。",
        "- 参数只按2018至2025-09-30训练表现排序；2025-10-01以后留出段和2024-10-10以后重点段只作验收。",
        "",
        "## 当前已应用基准",
        "",
        (
            f"完整收益{baseline_metrics['total_return_pct']:+.2f}%，胜率{baseline_metrics['win_rate_pct']:.2f}%，"
            f"回撤{baseline_metrics['max_drawdown_pct']:.2f}%，PF {baseline_metrics['profit_factor']:.3f}；"
            f"训练{baseline_metrics['train']['return_pct']:+.2f}%，留出{baseline_metrics['holdout']['return_pct']:+.2f}%，"
            f"重点期{baseline_metrics['focus']['return_pct']:+.2f}%。"
        ),
        "",
        "## 训练优先排名前十五",
        "",
        "|方案|训练|留出|重点期|完整|胜率|回撤|PF|平均仓位|",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for item in ranked[:15]:
        m = item["metrics"]
        lines.append(
            f"|{item['variant']['name']}|{m['train']['return_pct']:+.2f}%|"
            f"{m['holdout']['return_pct']:+.2f}%|{m['focus']['return_pct']:+.2f}%|"
            f"{m['total_return_pct']:+.2f}%|{m['win_rate_pct']:.2f}%|"
            f"{m['max_drawdown_pct']:.2f}%|{m['profit_factor']:.3f}|{m['average_exposure_pct']:.2f}%|"
        )
    lines.extend(("", "## 分策略结果（各策略在训练排名靠前参数中的最佳一行）", "", "|接入范围|方案|训练|留出|完整|胜率|回撤|PF|", "|---|---|---:|---:|---:|---:|---:|---:|"))
    for strategy in ALL_STRATEGIES:
        rows = [
            item
            for item in stage_two
            if tuple(item["variant"]["targets"]) == (strategy,) and item["variant"]["mode"] == "size"
        ]
        if not rows:
            continue
        item = sorted(rows, key=_rank_key, reverse=True)[0]
        m = item["metrics"]
        lines.append(
            f"|{LABELS[strategy]}|{item['variant']['name']}|{m['train']['return_pct']:+.2f}%|"
            f"{m['holdout']['return_pct']:+.2f}%|{m['total_return_pct']:+.2f}%|"
            f"{m['win_rate_pct']:.2f}%|{m['max_drawdown_pct']:.2f}%|{m['profit_factor']:.3f}|"
        )
    lines.extend(("", "## 验收结论", ""))
    if selected is None:
        lines.extend(
            (
                "没有方案同时满足：训练、留出、重点期和完整收益均不低于当前基准，并守住胜率、回撤和PF容忍线。",
                "",
                "因此本轮不接入实盘。倍量异动可以作为解释标签继续显示，但不应单独获得更多仓位，更不能作为四个技术策略的统一硬门。",
            )
        )
    else:
        m = selected["metrics"]
        d = payload["selected_delta"]
        lines.extend(
            (
                f"通过验收的训练优先候选：{selected['variant']['name']}。",
                "",
                (
                    f"相对基准：完整收益{d['total_return_pct']:+.2f}个百分点，训练{d['train_return_pct']:+.2f}，"
                    f"留出{d['holdout_return_pct']:+.2f}，重点期{d['focus_return_pct']:+.2f}；"
                    f"胜率{d['win_rate_pct']:+.2f}，回撤{d['max_drawdown_pct']:+.2f}，PF {d['profit_factor']:+.3f}。"
                ),
                "",
                (
                    f"候选完整收益{m['total_return_pct']:+.2f}%，胜率{m['win_rate_pct']:.2f}%，"
                    f"回撤{m['max_drawdown_pct']:.2f}%，PF {m['profit_factor']:.3f}。"
                ),
                "",
                "该候选仍是研究结果，本脚本不会自动修改面板或实盘配置。",
            )
        )
    lines.extend(("", "## 滑点与资金压力", "", "|方案|资金|滑点|完整收益|胜率|回撤|PF|", "|---|---:|---:|---:|---:|---:|---:|"))
    for row in stress:
        m = row["metrics"]
        lines.append(
            f"|{row['label']}|{row['capital']/10000:g}万|{row['slippage_bps']:g}bp|"
            f"{m['total_return_pct']:+.2f}%|{m['win_rate_pct']:.2f}%|"
            f"{m['max_drawdown_pct']:.2f}%|{m['profit_factor']:.3f}|"
        )
    lines.extend(
        (
            "",
            "## 限制",
            "",
            "当前稠密行情缓存仍带有当前股票池幸存者偏差；原始成交量本身不受价格复权影响，但历史流通股本变化会让跨期量能可比性打折。这个结果适合做方案筛选，不等于实盘收益承诺。",
        )
    )
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(OUTPUT)
    print(REPORT)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
