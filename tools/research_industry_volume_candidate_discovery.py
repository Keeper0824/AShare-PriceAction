from __future__ import annotations

import gc
import argparse
import json
import os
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

import ablate_surgery6_bull_sideways_position_2018_2026 as frozen_trend  # noqa: E402
from ablate_seven_surgeries_2026 import _filter_stream  # noqa: E402
from ablate_strict_score_2026 import _load_all_histories  # noqa: E402
from audit_dynamic_router_transaction_replay import _prepared_events  # noqa: E402
from backtest_dynamic_strategy_router_2018_2026 import _build_state_timeline  # noqa: E402
from backtest_total_trend_exit_2018_2026 import load_inputs, run_variant  # noqa: E402
from compare_surgery6_7_2018_2026 import DayMinuteRepository, load_a500_bars  # noqa: E402
from optimize_activity_position_tilts import (  # noqa: E402
    TARGETS,
    ActivityFeatures,
    finalized_weights,
    metrics,
)
from optimize_recent_full_board_overlay import FINAL_RULE, INITIAL_CASH  # noqa: E402
from research_official_industry_activity_confirmation import (  # noqa: E402
    IndustryValue,
    OfficialIndustryFeatures,
)
from research_return_expansion_all_directions import PeerStrengthFeatures  # noqa: E402
from research_volume_surge_selection_overlay import (  # noqa: E402
    VolumeSpec,
    VolumeSurgeFeatures,
)
from validate_joint_return_expansion import WINNER, build_callback  # noqa: E402


START = date(2018, 1, 2)
END = date(2026, 8, 7)
TRAIN_END = date(2025, 9, 30)
HOLDOUT_START = date(2025, 10, 1)
FOCUS_START = date(2024, 10, 10)
ALL_CANDIDATES = (
    RESTORE
    / "reports"
    / "experiments"
    / "surgery6_master_gate_2018_2026"
    / "all_candidates_without_old_a500_filter_2018_2026.json"
)
SOURCE_OUTPUT = ROOT / "reports" / "industry_volume_candidate_discovery_sources"
OUTPUT = ROOT / "reports" / "industry_volume_candidate_discovery_research.json"
REPORT = ROOT / "docs" / "行业强度倍量活跃前置候选发现测试_2026-08-21.md"
VOLUME_TARGETS = {"trend", "small"}


@dataclass(frozen=True)
class DiscoveryVariant:
    name: str
    mode: str
    minimum_breadth: float
    volume_multiple: float
    discovery_pool: int
    minimum_median20_pct: float = 0.0
    minimum_relative20_pct: float = 0.0
    minimum_amount_share_change_pct: float = -10.0
    minimum_signed_balance: float = 0.0
    reserve_slots: int = 0


VARIANTS = (
    DiscoveryVariant("strict_b60_v150_pool30", "strict_both", 0.60, 1.50, 30),
    DiscoveryVariant("strict_b60_v175_pool30", "strict_both", 0.60, 1.75, 30),
    DiscoveryVariant("strict_b70_v175_pool30", "strict_both", 0.70, 1.75, 30),
    DiscoveryVariant("tiered_b60_v175_pool20", "tiered", 0.60, 1.75, 20),
    DiscoveryVariant("tiered_b60_v175_pool30", "tiered", 0.60, 1.75, 30),
    DiscoveryVariant("tiered_b60_v175_pool50", "tiered", 0.60, 1.75, 50),
    DiscoveryVariant("tiered_b70_v175_pool30", "tiered", 0.70, 1.75, 30),
    DiscoveryVariant("tiered_b60_v200_pool30", "tiered", 0.60, 2.00, 30),
    DiscoveryVariant("reserve1_b55_v150", "reserve", 0.55, 1.50, 100, reserve_slots=1),
    DiscoveryVariant("reserve1_b60_v150", "reserve", 0.60, 1.50, 100, reserve_slots=1),
    DiscoveryVariant("reserve1_b60_v175", "reserve", 0.60, 1.75, 100, reserve_slots=1),
    DiscoveryVariant("reserve2_b55_v150", "reserve", 0.55, 1.50, 100, reserve_slots=2),
    DiscoveryVariant("reserve2_b60_v150", "reserve", 0.60, 1.50, 100, reserve_slots=2),
    DiscoveryVariant("reserve2_b60_v175", "reserve", 0.60, 1.75, 100, reserve_slots=2),
    DiscoveryVariant("append1_b55_v150", "append", 0.55, 1.50, 100, reserve_slots=1),
    DiscoveryVariant("append1_b60_v175", "append", 0.60, 1.75, 100, reserve_slots=1),
    DiscoveryVariant("append2_b60_v175", "append", 0.60, 1.75, 100, reserve_slots=2),
)


def _technical_key(signal: dict[str, Any]) -> tuple[float, float, float, float]:
    """The frozen scanner's technical/quality ordering, without new factors."""
    return (
        float(signal.get("raw_trade_score") or signal.get("score") or 0.0),
        float(signal.get("amount") or 0.0),
        float(signal.get("reward_r1") or 0.0),
        -abs(float(signal.get("pct_change") or 0.0)),
    )


def _industry_strong(value: IndustryValue | None, variant: DiscoveryVariant) -> bool:
    return bool(
        value is not None
        and value.member_count >= 10
        and value.median_return20_pct >= variant.minimum_median20_pct
        and value.relative_return20_pct >= variant.minimum_relative20_pct
        and value.breadth_above_ma20 >= variant.minimum_breadth
        and value.amount_share_change_pct >= variant.minimum_amount_share_change_pct
        and value.signed_amount_balance >= variant.minimum_signed_balance
    )


def _discovery_key(
    *,
    industry: IndustryValue | None,
    industry_ok: bool,
    volume_ok: bool,
    volume_maximum: float,
) -> tuple[float, float, float, float, float, float]:
    tier = 3 if industry_ok and volume_ok else 2 if industry_ok else 1 if volume_ok else 0
    return (
        float(tier),
        float(industry.breadth_above_ma20 if industry is not None else -1.0),
        float(industry.relative_return20_pct if industry is not None else -999.0),
        float(industry.median_return20_pct if industry is not None else -999.0),
        float(volume_maximum),
        float(industry.signed_amount_balance if industry is not None else -1.0),
    )


def build_discovery_stream(
    predictions: list[dict[str, Any]],
    *,
    variant: DiscoveryVariant,
    industry: OfficialIndustryFeatures,
    volume: VolumeSurgeFeatures,
    technical_rows: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    spec = VolumeSpec(20, 7, variant.volume_multiple, 1, "inclusive")
    output: list[dict[str, Any]] = []
    audit: dict[str, Any] = {
        "input_signals": 0,
        "industry_valid": 0,
        "industry_strong": 0,
        "volume_valid": 0,
        "volume_active": 0,
        "both": 0,
        "discovery_selected": 0,
        "empty_days": 0,
        "shortfall_days_before_technical_filter": 0,
        "reserve_outside_top10_selected": 0,
        "reserve_shortfall_days": 0,
    }
    selected_scores: list[float] = []
    for number, day in enumerate(predictions, 1):
        trading_date = date.fromisoformat(str(day["trade_date"])[:10])
        discovered: list[tuple[tuple[float, ...], int, dict[str, Any]]] = []
        for source_order, signal in enumerate(day.get("signals") or ()):
            symbol = str(signal.get("symbol") or "")
            if not symbol:
                continue
            audit["input_signals"] += 1
            industry_value = industry.get(trading_date, symbol)
            industry_ok = _industry_strong(industry_value, variant)
            volume_ok, volume_maximum, _volume_days, volume_valid = volume.values(
                spec, trading_date, symbol
            )
            audit["industry_valid"] += int(industry_value is not None)
            audit["industry_strong"] += int(industry_ok)
            audit["volume_valid"] += int(volume_valid)
            audit["volume_active"] += int(volume_ok)
            audit["both"] += int(industry_ok and volume_ok)
            if variant.mode == "strict_both" and not (industry_ok and volume_ok):
                continue
            key = _discovery_key(
                industry=industry_value,
                industry_ok=industry_ok,
                volume_ok=volume_ok,
                volume_maximum=volume_maximum,
            )
            discovered.append((key, -source_order, signal))

        if variant.mode in {"reserve", "append"}:
            technical_day = (technical_rows or {}).get(str(day["trade_date"])) or {}
            technical = list(technical_day.get("signals") or ())
            base = technical[:10]
            base_symbols = {str(item.get("symbol") or "") for item in base}
            eligible_symbols = {
                str(item[2].get("symbol") or "")
                for item in discovered
                if item[0][0] >= 3
            }
            outsiders = [
                item
                for item in technical[10:]
                if str(item.get("symbol") or "") in eligible_symbols
                and str(item.get("symbol") or "") not in base_symbols
            ]
            reserve_count = min(variant.reserve_slots, len(outsiders))
            keep_count = 10 if variant.mode == "append" else max(0, 10 - reserve_count)
            primary = [*base[:keep_count], *outsiders[:reserve_count]]
            audit["reserve_outside_top10_selected"] += reserve_count
            audit["reserve_shortfall_days"] += int(reserve_count < variant.reserve_slots)
        else:
            discovered.sort(key=lambda item: (item[0], item[1]), reverse=True)
            primary = [item[2] for item in discovered[: variant.discovery_pool]]
            # Stage two deliberately removes the new factors from the ordering.
            # Only the frozen technical/quality key determines which discovered
            # names are passed to the unchanged source strategy implementation.
            primary.sort(key=_technical_key, reverse=True)
        audit["discovery_selected"] += len(primary)
        audit["empty_days"] += int(not primary)
        audit["shortfall_days_before_technical_filter"] += int(
            len(primary) < variant.discovery_pool
        )
        selected_scores.extend(float(item.get("raw_trade_score") or 0.0) for item in primary)
        output.append(
            {
                **day,
                "eligible": len(primary),
                "orders_created": 0,
                "signals": primary,
                "candidate_discovery": {
                    "variant": variant.name,
                    "input": len(day.get("signals") or ()),
                    "selected": len(primary),
                },
            }
        )
        if number % 400 == 0 or number == len(predictions):
            print(
                f"  候选发现 {variant.name}: {number}/{len(predictions)}",
                flush=True,
            )
    audit["selected_raw_score_mean"] = (
        round(sum(selected_scores) / len(selected_scores), 4) if selected_scores else None
    )
    return output, audit


def _current_fraction(
    *,
    market: Any,
    dates: tuple[date, ...],
    sources: dict[str, dict[str, Any]],
):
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
    base = build_callback(
        WINNER,
        activity=activity,
        peers=peers,
        state=state,
        date_index=date_index,
        density=density,
        hot_mode="no_heat",
    )
    volume = VolumeSurgeFeatures(market, dates)
    spec = VolumeSpec(20, 7, 1.75, 1, "inclusive")

    def fraction(strategy: str, trading_date: date, symbol: str, source_fraction: float) -> float:
        value = base(strategy, trading_date, symbol, source_fraction)
        if strategy in VOLUME_TARGETS:
            active, _maximum, _count, _valid = volume.values(spec, trading_date, symbol)
            if active:
                value = min(1.0, value * 1.75)
        return value

    return fraction


def evaluate_total(
    *,
    market: Any,
    dates: tuple[date, ...],
    sources: dict[str, dict[str, Any]],
    original_weights: Any,
    capital: float = INITIAL_CASH,
    slippage_bps: float = 0.0,
) -> tuple[dict[str, Any], dict[str, Any]]:
    weights = finalized_weights(market, dates, sources, original_weights.copy())
    result = run_variant(
        FINAL_RULE,
        market=market,
        dates=dates,
        source_results=sources,
        weights=weights,
        max_positions=18,
        switch_mode="strict",
        initial_cash=capital,
        max_position_fraction=0.20,
        adverse_slippage_bps=slippage_bps,
        entry_fraction=_current_fraction(market=market, dates=dates, sources=sources),
    )
    return metrics(result, dates), result


def _rank_key(item: dict[str, Any]) -> tuple[float, float, float, float]:
    metric = item["metrics"]["train"]
    return (
        float(metric["return_pct"]),
        float(metric["win_rate_pct"]),
        -float(metric["max_drawdown_pct"]),
        float(metric["profit_factor"]),
    )


def _delta(candidate: dict[str, Any], baseline: dict[str, Any]) -> dict[str, float]:
    return {
        "total_return_pct": candidate["total_return_pct"] - baseline["total_return_pct"],
        "win_rate_pct": candidate["win_rate_pct"] - baseline["win_rate_pct"],
        "max_drawdown_pct": candidate["max_drawdown_pct"] - baseline["max_drawdown_pct"],
        "profit_factor": candidate["profit_factor"] - baseline["profit_factor"],
        "train_return_pct": candidate["train"]["return_pct"] - baseline["train"]["return_pct"],
        "holdout_return_pct": candidate["holdout"]["return_pct"] - baseline["holdout"]["return_pct"],
        "focus_return_pct": candidate["focus"]["return_pct"] - baseline["focus"]["return_pct"],
    }


def _write_report(payload: dict[str, Any]) -> None:
    baseline = payload["baseline"]
    ranked = sorted(payload["results"], key=_rank_key, reverse=True)
    lines = [
        "# 行业强度＋倍量活跃前置候选发现测试",
        "",
        f"生成时间：{payload['generated_at']}。",
        "",
        "## 测试方法",
        "",
        "本次不再只对旧候选命中后加仓。第一层从全量趋势候选流中，使用T-1正式行业强度和近20日/7日倍量异动发现候选；第二层完全移除行业和倍量排序，仅按原始技术分、成交额、盈亏比与涨跌幅偏离排序，再交给原趋势策略、退出规则和严格单策略总控。小市值、快速突破、横盘轮动和抱团策略保持原源策略不变。",
        "",
        "正式行业归属来自BaoStock历史快照，只沿用当时已经公布的最近快照；行业成交额份额与涨跌成交额差是资金活跃代理，并非真实主力净流入。",
        "",
        "## 当前基准",
        "",
        f"完整{baseline['total_return_pct']:+.2f}%，训练{baseline['train']['return_pct']:+.2f}%，留出{baseline['holdout']['return_pct']:+.2f}%，重点期{baseline['focus']['return_pct']:+.2f}%，胜率{baseline['win_rate_pct']:.2f}%，回撤{baseline['max_drawdown_pct']:.2f}%，PF {baseline['profit_factor']:.3f}。",
        "",
        "## 参数结果（按训练期排序）",
        "",
        "|方案|训练|留出|重点期|完整|胜率|回撤|PF|平均仓位|",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for item in ranked:
        metric = item["metrics"]
        lines.append(
            f"|{item['variant']['name']}|{metric['train']['return_pct']:+.2f}%|"
            f"{metric['holdout']['return_pct']:+.2f}%|{metric['focus']['return_pct']:+.2f}%|"
            f"{metric['total_return_pct']:+.2f}%|{metric['win_rate_pct']:.2f}%|"
            f"{metric['max_drawdown_pct']:.2f}%|{metric['profit_factor']:.3f}|"
            f"{metric['average_exposure_pct']:.2f}%|"
        )
    winner = payload.get("winner")
    lines.extend(("", "## 结论", ""))
    if winner is None:
        lines.append("没有候选同时通过训练、留出和重点期验收，因此不建议替换当前线上候选链路。")
    else:
        metric = winner["metrics"]
        delta = winner["delta"]
        lines.extend(
            (
                f"建议候选：{winner['variant']['name']}。完整{metric['total_return_pct']:+.2f}%，胜率{metric['win_rate_pct']:.2f}%，回撤{metric['max_drawdown_pct']:.2f}%，PF {metric['profit_factor']:.3f}。",
                "",
                f"相对基准：完整收益{delta['total_return_pct']:+.2f}个百分点，训练{delta['train_return_pct']:+.2f}，留出{delta['holdout_return_pct']:+.2f}，重点期{delta['focus_return_pct']:+.2f}；胜率{delta['win_rate_pct']:+.2f}，回撤{delta['max_drawdown_pct']:+.2f}，PF {delta['profit_factor']:+.3f}。",
            )
        )
    lines.extend(("", "## 资金与滑点压力", "", "|方案|资金|滑点|完整收益|胜率|回撤|PF|", "|---|---:|---:|---:|---:|---:|---:|"))
    for row in payload.get("stress") or ():
        metric = row["metrics"]
        lines.append(
            f"|{row['label']}|{row['capital']/10000:g}万|{row['slippage_bps']:g}bp|"
            f"{metric['total_return_pct']:+.2f}%|{metric['win_rate_pct']:.2f}%|"
            f"{metric['max_drawdown_pct']:.2f}%|{metric['profit_factor']:.3f}|"
        )
    lines.extend(
        (
            "",
            "## 边界",
            "",
            "参数只按2018-01-02至2025-09-30训练期排序；2025-10-01以后是留出验收，2024-10-10以后另列重点期。本实验不会自动修改线上配置。行业历史快照存在缺口，最久沿用过去分类可达859天，因此即使结果改善也必须通过留出期和滑点压力后才可应用。",
        )
    )
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--variants",
        choices=("all", "replacement", "reserve", "append", "insertion", "validate"),
        default="all",
    )
    args = parser.parse_args()
    selected_variants = tuple(
        item
        for item in VARIANTS
        if args.variants == "all"
        or (args.variants == "reserve" and item.mode == "reserve")
        or (args.variants == "append" and item.mode == "append")
        or (args.variants == "insertion" and item.mode in {"reserve", "append"})
        or (args.variants == "replacement" and item.mode not in {"reserve", "append"})
    )
    market, dates, original_sources, original_weights = load_inputs()
    baseline_metric, _baseline_result = evaluate_total(
        market=market,
        dates=dates,
        sources=original_sources,
        original_weights=original_weights,
    )
    print(
        f"当前基准：完整{baseline_metric['total_return_pct']:+.2f}% "
        f"训练{baseline_metric['train']['return_pct']:+.2f}% "
        f"留出{baseline_metric['holdout']['return_pct']:+.2f}%",
        flush=True,
    )

    payload = json.loads(ALL_CANDIDATES.read_text(encoding="utf-8"))
    predictions = [
        item
        for item in payload.get("daily_predictions") or ()
        if START <= date.fromisoformat(str(item["trade_date"])[:10]) <= END
    ]
    del payload
    if args.variants == "validate":
        previous = Path.cwd()
        try:
            os.chdir(RESTORE)
            histories = _load_all_histories(frozen_trend.DEFAULT_DAILY)
            a500_bars = load_a500_bars(frozen_trend.DEFAULT_A500, refresh=False)
            reference = json.loads(frozen_trend.OLD_RESULT.read_text(encoding="utf-8"))
        finally:
            os.chdir(previous)
        source_variant = frozen_trend.Variant(**original_sources["trend"]["variant"])
        repository = DayMinuteRepository(
            start=START,
            end=END,
            cache_dir=RESTORE / frozen_trend.DEFAULT_MINUTE,
            seed_cache_dir=RESTORE / "cache" / "walkforward_ma5_15m",
        )
        try:
            rebuilt = frozen_trend.run_variant(
                source_variant,
                predictions=predictions,
                histories=histories,
                repository=repository,
                a500_bars=a500_bars,
                reference=reference,
                initial_cash=200_000.0,
                max_positions=8,
                output_dir=SOURCE_OUTPUT / "current_source_rebuild_validation",
            )
        finally:
            repository.close()
        rebuilt_sources = dict(original_sources)
        rebuilt_sources["trend"] = rebuilt
        rebuilt_metric, _ = evaluate_total(
            market=market,
            dates=dates,
            sources=rebuilt_sources,
            original_weights=original_weights,
        )
        print(json.dumps({
            "original_source": {
                key: original_sources["trend"].get(key)
                for key in ("total_return_pct", "win_rate_pct", "max_drawdown_pct", "profit_factor")
            },
            "rebuilt_source": {
                key: rebuilt.get(key)
                for key in ("total_return_pct", "win_rate_pct", "max_drawdown_pct", "profit_factor")
            },
            "current_total": baseline_metric,
            "rebuilt_total": rebuilt_metric,
        }, ensure_ascii=False, indent=2))
        return 0
    pairs = {
        (date.fromisoformat(str(day["trade_date"])[:10]), str(signal["symbol"]))
        for day in predictions
        for signal in day.get("signals") or ()
    }
    print(f"前置候选时点对：{len(pairs):,}", flush=True)
    industry = OfficialIndustryFeatures(market, dates)
    industry_coverage = industry.precompute(pairs)
    volume = VolumeSurgeFeatures(market, dates)
    del pairs
    gc.collect()

    previous = Path.cwd()
    try:
        os.chdir(RESTORE)
        histories = _load_all_histories(frozen_trend.DEFAULT_DAILY)
        a500_bars = load_a500_bars(frozen_trend.DEFAULT_A500, refresh=False)
        reference = json.loads(frozen_trend.OLD_RESULT.read_text(encoding="utf-8"))
    finally:
        os.chdir(previous)
    source_variant = frozen_trend.Variant(**original_sources["trend"]["variant"])
    technical_rows = None
    if any(item.mode in {"reserve", "append"} for item in selected_variants):
        technical_stream, _technical_audit = _filter_stream(
            predictions,
            frozen_trend.SURGERY6,
            histories,
            None,
            top_n=100,
        )
        technical_rows = {
            str(item["trade_date"]): item for item in technical_stream
        }
    repository = DayMinuteRepository(
        start=START,
        end=END,
        cache_dir=RESTORE / frozen_trend.DEFAULT_MINUTE,
        seed_cache_dir=RESTORE / "cache" / "walkforward_ma5_15m",
    )

    results: list[dict[str, Any]] = []
    candidate_sources: dict[str, dict[str, Any]] = {}
    try:
        for number, variant in enumerate(selected_variants, 1):
            print(f"[{number}/{len(selected_variants)}] {variant.name}", flush=True)
            stream, discovery_audit = build_discovery_stream(
                predictions,
                variant=variant,
                industry=industry,
                volume=volume,
                technical_rows=technical_rows,
            )
            variant_root = SOURCE_OUTPUT / variant.name
            trend_source = frozen_trend.run_variant(
                source_variant,
                predictions=stream,
                histories=histories,
                repository=repository,
                a500_bars=a500_bars,
                reference=reference,
                initial_cash=200_000.0,
                max_positions=8,
                output_dir=variant_root,
            )
            sources = dict(original_sources)
            sources["trend"] = trend_source
            metric, _result = evaluate_total(
                market=market,
                dates=dates,
                sources=sources,
                original_weights=original_weights,
            )
            item = {
                "variant": asdict(variant),
                "discovery_audit": discovery_audit,
                "source_metrics": {
                    "total_return_pct": trend_source.get("total_return_pct"),
                    "win_rate_pct": trend_source.get("win_rate_pct"),
                    "max_drawdown_pct": trend_source.get("max_drawdown_pct"),
                    "profit_factor": trend_source.get("profit_factor"),
                    "transactions": len(trend_source.get("transactions") or ()),
                },
                "metrics": metric,
            }
            results.append(item)
            candidate_sources[variant.name] = sources
            print(
                f"  总策略：完整{metric['total_return_pct']:+.2f}% "
                f"训练{metric['train']['return_pct']:+.2f}% "
                f"留出{metric['holdout']['return_pct']:+.2f}% "
                f"重点{metric['focus']['return_pct']:+.2f}% "
                f"DD{metric['max_drawdown_pct']:.2f}% PF{metric['profit_factor']:.3f}",
                flush=True,
            )
            del stream, trend_source
            gc.collect()
    finally:
        repository.close()

    accepted = [
        item
        for item in results
        if item["metrics"]["train"]["return_pct"] > baseline_metric["train"]["return_pct"]
        and item["metrics"]["holdout"]["return_pct"] >= baseline_metric["holdout"]["return_pct"]
        and item["metrics"]["focus"]["return_pct"] >= baseline_metric["focus"]["return_pct"]
        and item["metrics"]["total_return_pct"] > baseline_metric["total_return_pct"]
        and item["metrics"]["win_rate_pct"] >= baseline_metric["win_rate_pct"] - 0.30
        and item["metrics"]["max_drawdown_pct"] <= baseline_metric["max_drawdown_pct"] + 0.50
        and item["metrics"]["profit_factor"] >= baseline_metric["profit_factor"] - 0.05
    ]
    winner = sorted(accepted, key=_rank_key, reverse=True)[0] if accepted else None
    winner_payload = None
    if winner is not None:
        winner_payload = {**winner, "delta": _delta(winner["metrics"], baseline_metric)}

    stress: list[dict[str, Any]] = []
    stress_variants: list[tuple[str, dict[str, dict[str, Any]]]] = [
        ("当前基准", original_sources)
    ]
    if winner is not None:
        stress_variants.append(
            ("前置发现候选", candidate_sources[winner["variant"]["name"]])
        )
    for label, sources in stress_variants:
        for capital in (50_000.0, 500_000.0):
            for slippage in (0.0, 10.0, 20.0):
                metric, _ = evaluate_total(
                    market=market,
                    dates=dates,
                    sources=sources,
                    original_weights=original_weights,
                    capital=capital,
                    slippage_bps=slippage,
                )
                stress.append(
                    {
                        "label": label,
                        "capital": capital,
                        "slippage_bps": slippage,
                        "metrics": metric,
                    }
                )

    final = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "period": [dates[0].isoformat(), dates[-1].isoformat()],
        "training_end": TRAIN_END.isoformat(),
        "holdout_start": HOLDOUT_START.isoformat(),
        "focus_start": FOCUS_START.isoformat(),
        "method": {
            "stage_1": "T-1 official point-in-time industry strength plus trailing-volume surge candidate discovery",
            "stage_2": "frozen technical key and unchanged trend strategy filters/exits",
            "lookahead": False,
            "changed_source": "trend only",
            "unchanged_sources": ["range", "fast", "crowd", "small"],
            "online_config_modified": False,
            "variant_group": args.variants,
        },
        "industry_coverage": industry_coverage,
        "baseline": baseline_metric,
        "results": results,
        "accepted_count": len(accepted),
        "winner": winner_payload,
        "stress": stress,
    }
    OUTPUT.write_text(json.dumps(final, ensure_ascii=False, indent=2), encoding="utf-8")
    _write_report(final)
    print(json.dumps({
        "output": str(OUTPUT),
        "report": str(REPORT),
        "baseline": baseline_metric,
        "winner": winner_payload,
        "accepted_count": len(accepted),
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
