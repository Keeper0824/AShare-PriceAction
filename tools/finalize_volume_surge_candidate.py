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
from optimize_activity_position_tilts import TARGETS, ActivityFeatures, finalized_weights, metrics  # noqa: E402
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


OUTPUT = ROOT / "reports" / "volume_surge_final_boundary_validation.json"
REPORT = ROOT / "docs" / "倍量异动最终边界与压力验证_2026-08-20.md"


def main() -> int:
    market, dates, sources, weights = load_inputs()
    weights = finalized_weights(market, dates, sources, weights)
    activity = ActivityFeatures(market, dates)
    events = _prepared_events(sources, dates)
    pairs = {
        (trading_date, str(event["symbol"]))
        for trading_date, rows in events.items()
        for event in rows
        if event["side"] == "BUY" and str(event["strategy"]) in TARGETS
    }
    peers = PeerStrengthFeatures(market, dates)
    peers.precompute(pairs)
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

    def execute(
        variant: OverlayVariant | None,
        *,
        capital: float = INITIAL_CASH,
        slippage_bps: float = 0.0,
    ) -> dict[str, Any]:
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

        result = run_variant(
            FINAL_RULE,
            market=market,
            dates=dates,
            source_results=sources,
            weights=weights,
            max_positions=18,
            switch_mode="strict",
            initial_cash=capital,
            adverse_slippage_bps=slippage_bps,
            entry_fraction=fraction,
            max_position_fraction=0.20,
        )
        return metrics(result, dates)

    baseline = execute(None)
    boundary_variants = [
        OverlayVariant(
            name=(
                f"边界_b{baseline_days}_r{recent_days}_x{multiple:g}_n1"
                f"_加仓{size_multiplier:.2f}_trend+small"
            ),
            spec=VolumeSpec(baseline_days, recent_days, multiple, 1, "inclusive"),
            mode="size",
            size_multiplier=size_multiplier,
            rank_weight=0.0,
            targets=("trend", "small"),
        )
        for baseline_days in (15, 20, 25)
        for recent_days in (5, 7)
        for multiple in (1.5, 1.75, 2.0)
        for size_multiplier in (1.10, 1.15, 1.20, 1.25, 1.30, 1.40, 1.50, 1.75, 2.00)
    ]
    boundary_results = []
    for number, variant in enumerate(boundary_variants, 1):
        current = execute(variant)
        boundary_results.append({"variant": asdict(variant), "metrics": current})
        if number % 15 == 0 or number == len(boundary_variants):
            print(
                f"加仓边界 {number}/{len(boundary_variants)}："
                f"训练{current['train']['return_pct']:+.2f}% "
                f"留出{current['holdout']['return_pct']:+.2f}% "
                f"回撤{current['max_drawdown_pct']:.2f}%",
                flush=True,
            )

    standard_rows = [
        item
        for item in boundary_results
        if item["variant"]["spec"]["baseline_days"] == 20
        and item["variant"]["spec"]["recent_days"] == 7
        and _passes_acceptance(item["metrics"], baseline)
    ]
    recommended = sorted(standard_rows, key=_rank_key, reverse=True)[0]
    rec_data = recommended["variant"]
    rec_variant = OverlayVariant(
        name=rec_data["name"],
        spec=VolumeSpec(**rec_data["spec"]),
        mode=rec_data["mode"],
        size_multiplier=float(rec_data["size_multiplier"]),
        rank_weight=float(rec_data["rank_weight"]),
        targets=tuple(rec_data["targets"]),
    )

    target_results = []
    for targets in (("trend",), ("small",), ("trend", "small"), TARGETS, ALL_STRATEGIES):
        variant = OverlayVariant(
            name="最终范围_" + "+".join(targets),
            spec=rec_variant.spec,
            mode="size",
            size_multiplier=rec_variant.size_multiplier,
            rank_weight=0.0,
            targets=tuple(targets),
        )
        target_results.append({"variant": asdict(variant), "metrics": execute(variant)})

    stress = []
    for label, variant in (("当前基准", None), ("倍量建议", rec_variant)):
        for capital in (50_000.0, 500_000.0):
            for slippage in (0.0, 10.0, 20.0):
                stress.append(
                    {
                        "label": label,
                        "capital": capital,
                        "slippage_bps": slippage,
                        "metrics": execute(variant, capital=capital, slippage_bps=slippage),
                    }
                )

    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "period": [dates[0].isoformat(), dates[-1].isoformat()],
        "baseline": baseline,
        "boundary_count": len(boundary_results),
        "boundary_results": boundary_results,
        "top_by_train": sorted(boundary_results, key=_rank_key, reverse=True)[:30],
        "recommended": recommended,
        "recommended_delta": _metric_delta(recommended["metrics"], baseline),
        "target_results": target_results,
        "stress": stress,
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    lines = [
        "# 倍量异动最终边界与压力验证",
        "",
        f"生成时间：{payload['generated_at']}。",
        "",
        "## 加仓强度边界",
        "",
        "围绕15/20/25日均量、最近5/7日、1.5/1.75/2倍，将加仓从1.10一路扩到2.00；适用范围固定为趋势回调＋小市值反转。",
        "",
        "|方案|训练|留出|重点期|完整|胜率|回撤|PF|平均仓位|",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for item in sorted(boundary_results, key=_rank_key, reverse=True)[:15]:
        m = item["metrics"]
        lines.append(
            f"|{item['variant']['name']}|{m['train']['return_pct']:+.2f}%|"
            f"{m['holdout']['return_pct']:+.2f}%|{m['focus']['return_pct']:+.2f}%|"
            f"{m['total_return_pct']:+.2f}%|{m['win_rate_pct']:.2f}%|"
            f"{m['max_drawdown_pct']:.2f}%|{m['profit_factor']:.3f}|{m['average_exposure_pct']:.2f}%|"
        )
    m = recommended["metrics"]
    d = payload["recommended_delta"]
    lines.extend(
        (
            "",
            "## 标准20日口径下的训练优先建议",
            "",
            f"{recommended['variant']['name']}。",
            "",
            (
                f"完整{m['total_return_pct']:+.2f}%，训练{m['train']['return_pct']:+.2f}%，"
                f"留出{m['holdout']['return_pct']:+.2f}%，重点期{m['focus']['return_pct']:+.2f}%，"
                f"胜率{m['win_rate_pct']:.2f}%，回撤{m['max_drawdown_pct']:.2f}%，PF {m['profit_factor']:.3f}。"
            ),
            "",
            (
                f"相对基准：完整{d['total_return_pct']:+.2f}个百分点，训练{d['train_return_pct']:+.2f}，"
                f"留出{d['holdout_return_pct']:+.2f}，重点期{d['focus_return_pct']:+.2f}；"
                f"胜率{d['win_rate_pct']:+.2f}，回撤{d['max_drawdown_pct']:+.2f}，PF {d['profit_factor']:+.3f}。"
            ),
            "",
            "## 最终适用范围对照",
            "",
            "|范围|训练|留出|重点期|完整|胜率|回撤|PF|",
            "|---|---:|---:|---:|---:|---:|---:|---:|",
        )
    )
    for item in target_results:
        metric = item["metrics"]
        lines.append(
            f"|{'+'.join(item['variant']['targets'])}|{metric['train']['return_pct']:+.2f}%|"
            f"{metric['holdout']['return_pct']:+.2f}%|{metric['focus']['return_pct']:+.2f}%|"
            f"{metric['total_return_pct']:+.2f}%|{metric['win_rate_pct']:.2f}%|"
            f"{metric['max_drawdown_pct']:.2f}%|{metric['profit_factor']:.3f}|"
        )
    lines.extend(("", "## 资金与滑点压力", "", "|方案|资金|滑点|完整收益|胜率|回撤|PF|", "|---|---:|---:|---:|---:|---:|---:|"))
    for row in stress:
        metric = row["metrics"]
        lines.append(
            f"|{row['label']}|{row['capital']/10000:g}万|{row['slippage_bps']:g}bp|"
            f"{metric['total_return_pct']:+.2f}%|{metric['win_rate_pct']:.2f}%|"
            f"{metric['max_drawdown_pct']:.2f}%|{metric['profit_factor']:.3f}|"
        )
    lines.extend(
        (
            "",
            "## 上线边界",
            "",
            "只做柔性加仓，不删除非倍量信号；成交量条件只读信号日已收盘数据；单票仍受20%总上限和原策略预算约束。本验证不自动修改实盘配置。",
        )
    )
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(OUTPUT)
    print(REPORT)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
