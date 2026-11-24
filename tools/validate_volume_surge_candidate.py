from __future__ import annotations

import json
import sys
from collections import defaultdict
from dataclasses import asdict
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
    TARGETS,
    ActivityFeatures,
    finalized_weights,
    metrics,
)
from optimize_recent_full_board_overlay import FINAL_RULE, INITIAL_CASH  # noqa: E402
from research_return_expansion_all_directions import PeerStrengthFeatures  # noqa: E402
from research_volume_surge_selection_overlay import (  # noqa: E402
    ALL_STRATEGIES,
    OverlayVariant,
    VolumeSpec,
    VolumeSurgeFeatures,
    _metric_delta,
    _passes_acceptance,
    _rank_key,
)
from validate_joint_return_expansion import WINNER, build_callback  # noqa: E402


OUTPUT = ROOT / "reports" / "volume_surge_candidate_validation.json"
REPORT = ROOT / "docs" / "倍量异动候选参数平台复核_2026-08-20.md"


def main() -> int:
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
    peers = PeerStrengthFeatures(market, dates)
    peers.precompute(technical_pairs)
    state = _build_state_timeline(dates, sources, market=market)
    date_index = {current: index for index, current in enumerate(dates)}
    density: dict[tuple[date, str], int] = defaultdict(int)
    for trading_date, rows in events.items():
        for event in rows:
            if event["side"] == "BUY":
                density[(trading_date, str(event["strategy"]))] += 1
    base_fraction = build_callback(
        WINNER,
        activity=activity,
        peers=peers,
        state=state,
        date_index=date_index,
        density=density,
        hot_mode="no_heat",
    )
    volume = VolumeSurgeFeatures(market, dates)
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

    def execute(variant: OverlayVariant | None) -> dict[str, Any]:
        if variant is None:
            fraction = base_fraction
        else:
            targets = set(variant.targets)

            def fraction(
                strategy: str,
                trading_date: date,
                symbol: str,
                source_fraction: float,
            ) -> float:
                base = base_fraction(strategy, trading_date, symbol, source_fraction)
                if strategy not in targets or variant.spec is None:
                    return base
                active, _maximum, _count, _valid = volume.values(variant.spec, trading_date, symbol)
                return min(1.0, base * variant.size_multiplier) if active else base

        result = run_variant(FINAL_RULE, **common, entry_fraction=fraction)
        return metrics(result, dates)

    baseline = execute(None)
    canonical_spec = VolumeSpec(15, 5, 2.0, 1, "inclusive")

    target_sets = (
        ("trend",),
        ("small",),
        ("trend", "small"),
        ("trend", "range", "small"),
        ("trend", "fast", "small"),
        ("trend", "crowd", "small"),
        TARGETS,
        ALL_STRATEGIES,
    )
    target_results = []
    for targets in target_sets:
        variant = OverlayVariant(
            name="目标_" + "+".join(targets),
            spec=canonical_spec,
            mode="size",
            size_multiplier=1.15,
            rank_weight=0.0,
            targets=tuple(targets),
        )
        current = execute(variant)
        target_results.append({"variant": asdict(variant), "metrics": current})
        print(
            f"{variant.name}：训练{current['train']['return_pct']:+.2f}% "
            f"留出{current['holdout']['return_pct']:+.2f}% 完整{current['total_return_pct']:+.2f}%",
            flush=True,
        )

    surface_variants: list[OverlayVariant] = []
    for baseline_days in (10, 15, 20, 25, 30):
        for recent_days in (3, 5, 7):
            for multiple in (1.75, 2.0, 2.25):
                for size_multiplier in (1.10, 1.15, 1.20):
                    surface_variants.append(
                        OverlayVariant(
                            name=(
                                f"平台_b{baseline_days}_r{recent_days}_x{multiple:g}"
                                f"_n1_含异动_加仓{size_multiplier:.2f}"
                            ),
                            spec=VolumeSpec(
                                baseline_days,
                                recent_days,
                                multiple,
                                1,
                                "inclusive",
                            ),
                            mode="size",
                            size_multiplier=size_multiplier,
                            rank_weight=0.0,
                            targets=ALL_STRATEGIES,
                        )
                    )
    # Consecutive/multiple-event variants around the canonical 2x rule.
    for baseline_days in (10, 15, 20, 25, 30):
        for recent_days in (3, 5, 7):
            for size_multiplier in (1.10, 1.15, 1.20):
                surface_variants.append(
                    OverlayVariant(
                        name=(
                            f"平台_b{baseline_days}_r{recent_days}_x2_n2_含异动"
                            f"_加仓{size_multiplier:.2f}"
                        ),
                        spec=VolumeSpec(baseline_days, recent_days, 2.0, 2, "inclusive"),
                        mode="size",
                        size_multiplier=size_multiplier,
                        rank_weight=0.0,
                        targets=ALL_STRATEGIES,
                    )
                )
    # A smaller prior-average neighborhood checks that the result is not solely
    # caused by including the surge in its own denominator.
    for baseline_days in (15, 20):
        for recent_days in (3, 5):
            for multiple in (1.75, 2.0, 2.25):
                for size_multiplier in (1.10, 1.15, 1.20):
                    surface_variants.append(
                        OverlayVariant(
                            name=(
                                f"平台_b{baseline_days}_r{recent_days}_x{multiple:g}"
                                f"_n1_前置_加仓{size_multiplier:.2f}"
                            ),
                            spec=VolumeSpec(baseline_days, recent_days, multiple, 1, "prior"),
                            mode="size",
                            size_multiplier=size_multiplier,
                            rank_weight=0.0,
                            targets=ALL_STRATEGIES,
                        )
                    )

    surface_results = []
    for number, variant in enumerate(surface_variants, 1):
        current = execute(variant)
        surface_results.append({"variant": asdict(variant), "metrics": current})
        if number % 15 == 0 or number == len(surface_variants):
            print(
                f"参数平台 {number}/{len(surface_variants)}："
                f"训练{current['train']['return_pct']:+.2f}% "
                f"留出{current['holdout']['return_pct']:+.2f}%",
                flush=True,
            )

    accepted = [item for item in surface_results if _passes_acceptance(item["metrics"], baseline)]
    canonical = next(
        item
        for item in surface_results
        if item["variant"]["name"] == "平台_b15_r5_x2_n1_含异动_加仓1.15"
    )
    simpler = sorted(target_results, key=_rank_key, reverse=True)[0]
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "period": [dates[0].isoformat(), dates[-1].isoformat()],
        "baseline": baseline,
        "canonical": canonical,
        "canonical_delta": _metric_delta(canonical["metrics"], baseline),
        "target_results": target_results,
        "best_target_set_by_train": simpler,
        "surface_count": len(surface_results),
        "accepted_count": len(accepted),
        "accepted_pct": round(len(accepted) / len(surface_results) * 100.0, 3),
        "surface_top_by_train": sorted(surface_results, key=_rank_key, reverse=True)[:30],
        "surface_results": surface_results,
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    lines = [
        "# 倍量异动候选参数平台复核",
        "",
        f"生成时间：{payload['generated_at']}。本轮冻结首轮候选逻辑，只检查邻近参数和适用子策略，不用留出段追新参数。",
        "",
        "## 参数平台",
        "",
        (
            f"共回放{len(surface_results)}组邻近参数，其中{len(accepted)}组（{payload['accepted_pct']:.2f}%）"
            "同时超过当前基准的训练、留出、重点期和完整收益，并守住胜率、回撤、PF容忍线。"
        ),
        "",
        "|方案|训练|留出|重点期|完整|胜率|回撤|PF|",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for item in sorted(surface_results, key=_rank_key, reverse=True)[:15]:
        m = item["metrics"]
        lines.append(
            f"|{item['variant']['name']}|{m['train']['return_pct']:+.2f}%|"
            f"{m['holdout']['return_pct']:+.2f}%|{m['focus']['return_pct']:+.2f}%|"
            f"{m['total_return_pct']:+.2f}%|{m['win_rate_pct']:.2f}%|"
            f"{m['max_drawdown_pct']:.2f}%|{m['profit_factor']:.3f}|"
        )
    lines.extend(("", "## 子策略适用范围", "", "|范围|训练|留出|重点期|完整|胜率|回撤|PF|", "|---|---:|---:|---:|---:|---:|---:|---:|"))
    for item in target_results:
        m = item["metrics"]
        lines.append(
            f"|{'+'.join(item['variant']['targets'])}|{m['train']['return_pct']:+.2f}%|"
            f"{m['holdout']['return_pct']:+.2f}%|{m['focus']['return_pct']:+.2f}%|"
            f"{m['total_return_pct']:+.2f}%|{m['win_rate_pct']:.2f}%|"
            f"{m['max_drawdown_pct']:.2f}%|{m['profit_factor']:.3f}|"
        )
    m = canonical["metrics"]
    d = payload["canonical_delta"]
    lines.extend(
        (
            "",
            "## 冻结候选复核",
            "",
            (
                f"15日含异动均量、最近5日内至少1日达到2倍、命中后买入份额×1.15："
                f"完整{m['total_return_pct']:+.2f}%，训练{m['train']['return_pct']:+.2f}%，"
                f"留出{m['holdout']['return_pct']:+.2f}%，重点期{m['focus']['return_pct']:+.2f}%，"
                f"胜率{m['win_rate_pct']:.2f}%，回撤{m['max_drawdown_pct']:.2f}%，PF {m['profit_factor']:.3f}。"
            ),
            "",
            (
                f"相对当前基准：完整{d['total_return_pct']:+.2f}个百分点，训练{d['train_return_pct']:+.2f}，"
                f"留出{d['holdout_return_pct']:+.2f}，重点期{d['focus_return_pct']:+.2f}；"
                f"胜率{d['win_rate_pct']:+.2f}，回撤{d['max_drawdown_pct']:+.2f}，PF {d['profit_factor']:+.3f}。"
            ),
            "",
            "本轮只做验证，不自动改实盘。若要上线，应把该信号做成柔性仓位增强，不做硬过滤。",
        )
    )
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(OUTPUT)
    print(REPORT)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
