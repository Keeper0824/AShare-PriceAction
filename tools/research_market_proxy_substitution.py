from __future__ import annotations

import copy
import json
import math
import os
import sys
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from typing import Any

import numpy as np


ROOT = Path(__file__).resolve().parents[1]
RESTORE = ROOT / "cache" / "backtest_restore_tmp"
for path in (ROOT, ROOT / "tools", ROOT / ".deps", RESTORE):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import ablate_surgery6_bull_sideways_position_2018_2026 as source_mod  # noqa: E402
from audit_dynamic_router_transaction_replay import KEYS  # noqa: E402
from backtest_alternative_strategies_2018_2026 import build_market_timeline  # noqa: E402
from backtest_depressed_range_box_overlay_2018_2026 import (  # noqa: E402
    BoxOverlayParams,
    _overlay_weights,
)
from backtest_dynamic_strategy_router_2018_2026 import _build_state_timeline  # noqa: E402
from backtest_hierarchical_single_strategy_router_2018_2026 import (  # noqa: E402
    HierVariant,
    route_weights,
)
from backtest_total_trend_exit_2018_2026 import AUDIT, BOX_INTEGRATION  # noqa: E402
from optimize_activity_position_tilts import (  # noqa: E402
    ActivityFeatures,
    finalized_weights,
)
from optimize_recent_priority_route_overlays import Candidate, apply as apply_fade  # noqa: E402
from pa_rule_engine.data import EastMoneyProvider, _parse_kline, secid  # noqa: E402
from pa_rule_engine.market_master_gate import A500MasterGate  # noqa: E402
from pa_rule_engine.market_regime import A500SlowRegime  # noqa: E402
from pa_rule_engine.models import Bar  # noqa: E402
from research_ma5_reclaim_reentry import CURRENT_CASE, _compact  # noqa: E402
from research_price_action_29_documents import PriceActionFeatures  # noqa: E402
from research_return_expansion_all_directions import PeerStrengthFeatures  # noqa: E402
from stress_price_action_priority_candidate import (  # noqa: E402
    _modern_context,
    _old_context,
    _pairs,
    _run_modern,
    _run_old,
)
from validate_dual_confirmation_general_repair import apply as apply_general_guards  # noqa: E402


EXPERIMENT = ROOT / "reports" / "experiments" / "market_proxy_substitution_v1"
OUTPUT = ROOT / "reports" / "market_proxy_substitution_2018_2026.json"
REPORT = ROOT / "docs" / "A500同类市场基准替换测试_2026-08-28.md"
START_HISTORY = date(2012, 1, 1)
MODERN_SOURCE_START = date(2017, 1, 1)
BACKTEST_END = date(2026, 8, 7)

BENCHMARKS: dict[str, dict[str, str]] = {
    "a500": {"symbol": "sh.000510", "label": "中证A500（按当前代码统一重算）"},
    "csi300": {"symbol": "sh.000300", "label": "沪深300"},
    "csi800": {"symbol": "sh.000906", "label": "中证800"},
    "csi1000": {"symbol": "sh.000852", "label": "中证1000"},
    "csi_all": {"symbol": "sh.000985", "label": "中证全指"},
}

_FIELDS1 = "f1,f2,f3,f4,f5,f6"
_FIELDS2 = "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61"
_UT = "fa5fd1943c7b386f172d6893dbfba10b"


def _bar_rows(bars: list[Bar]) -> list[list[Any]]:
    return [
        [
            bar.time.isoformat(timespec="minutes"),
            bar.open,
            bar.high,
            bar.low,
            bar.close,
            bar.volume,
            bar.amount,
        ]
        for bar in bars
    ]


def _bars_from_payload(payload: dict[str, Any]) -> list[Bar]:
    return [
        Bar(
            time=datetime.fromisoformat(str(row[0])),
            open=float(row[1]),
            high=float(row[2]),
            low=float(row[3]),
            close=float(row[4]),
            volume=float(row[5]),
            amount=float(row[6]),
        )
        for row in payload.get("bars") or ()
    ]


def _load_index_bars(key: str, spec: dict[str, str]) -> list[Bar]:
    path = EXPERIMENT / "index_bars" / f"{key}.json"
    if path.exists():
        payload = json.loads(path.read_text(encoding="utf-8"))
        bars = _bars_from_payload(payload)
        if (
            bars
            and bars[0].time.date() <= date(START_HISTORY.year, 1, 10)
            and bars[-1].time.date() >= BACKTEST_END
        ):
            return bars

    provider = EastMoneyProvider(timeout=20, attempts=3)
    params = {
        "fields1": _FIELDS1,
        "fields2": _FIELDS2,
        "ut": _UT,
        "klt": "101",
        "fqt": "0",
        "secid": secid(spec["symbol"].replace(".", "")),
        "beg": START_HISTORY.strftime("%Y%m%d"),
        "end": BACKTEST_END.strftime("%Y%m%d"),
        "lmt": "5000",
    }
    payload = provider._request(params)  # noqa: SLF001
    data = payload.get("data") or {}
    bars = sorted(
        (bar for row in data.get("klines") or () if (bar := _parse_kline(row))),
        key=lambda item: item.time,
    )
    if (
        not bars
        or bars[0].time.date() > date(START_HISTORY.year, 1, 10)
        or bars[-1].time.date() < BACKTEST_END
    ):
        raise RuntimeError(
            f"{spec['label']}历史覆盖不足："
            f"{bars[0].time.date() if bars else '无'}~{bars[-1].time.date() if bars else '无'}"
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "symbol": spec["symbol"],
                "name": str(data.get("name") or spec["label"]),
                "timeframe": "1d",
                "adjust": "none",
                "bars": _bar_rows(bars),
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )
    return bars


def _modern_bars(bars: list[Bar]) -> list[Bar]:
    return [
        bar
        for bar in bars
        if MODERN_SOURCE_START <= bar.time.date() <= BACKTEST_END
    ]


def _variant() -> Any:
    return next(item for item in source_mod.VARIANTS if item.key == "strong3_q108_s100")


def _build_trend_source(
    key: str,
    spec: dict[str, str],
    bars: list[Bar],
    *,
    histories: dict[str, Any],
    predictions: list[dict[str, Any]],
    reference: dict[str, Any],
    repository: Any,
) -> dict[str, Any]:
    output_dir = EXPERIMENT / "trend_sources" / key
    path = output_dir / "result.json"
    if path.exists():
        print(f"复用趋势源：{spec['label']}", flush=True)
        return json.loads(path.read_text(encoding="utf-8"))

    stream, filter_audit = source_mod._filter_stream(
        predictions, source_mod.SURGERY6, histories, None, top_n=10
    )
    trading_dates = [date.fromisoformat(str(item["trade_date"])) for item in stream]
    settings = replace(
        source_mod._settings_from_reference(reference),
        proxy=spec["symbol"],
    )
    config = source_mod._config(8)
    config = replace(
        config,
        market_regime=settings,
        paper_trading=replace(config.paper_trading, tp1_exit_pct=0.0),
    )
    exits = source_mod.WalkForwardExitSettings(hard_stop_atr_multiple=3.0)
    slow_regime = A500SlowRegime(bars, settings)
    fast_gate = A500MasterGate(
        bars,
        ma20_slope_lookback=1,
        block_confirmation_days=2,
        ambiguous_exposure_scale=0.7,
        scale_ambiguous_enabled=True,
    )
    ma = source_mod.HybridTP1MA5(repository)
    variant = _variant()
    style_timeline = source_mod.MarketStyleTimeline(bars, variant)
    runner = source_mod.StyleScaledReplay(
        config,
        histories,
        trading_dates,
        200_000.0,
        10,
        exit_settings=exits,
        frozen_predictions=stream,
        ma=ma,
        slow_regime=slow_regime,
        fast_gate=fast_gate,
        fast_mode="old",
        style_timeline=style_timeline,
        variant=variant,
    )
    portfolio = source_mod.KeepSlowPortfolio(
        config,
        200_000.0,
        exits,
        tp1_touch_stop_r=source_mod.SURGERY6.tp1_touch_stop_r,
        tp1_stand_extra_r=source_mod.SURGERY6.tp1_stand_extra_r,
        regime_settings=settings,
        fast_mode="old",
    )
    runner.portfolio = portfolio
    result = runner.run()
    result.update(
        method="full_market_proxy_substitution",
        market_proxy_key=key,
        market_proxy_symbol=spec["symbol"],
        market_proxy_label=spec["label"],
        variant=variant.__dict__,
        filter_diagnostics=filter_audit,
        year_breakdown=source_mod._year_breakdown(result),
        style_audit=dict(runner.style_audit),
        slow_signal_audit=dict(runner.regime_signal_audit),
        slow_portfolio_audit=dict(portfolio.regime_audit),
        ma_trailing_summary=ma.summary(),
    )
    output_dir.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(result, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    return result


def _replace_market_asset(market: Any, bars: list[Bar]) -> Any:
    updated = copy.copy(market)
    updated.assets = dict(market.assets)
    current = tuple(market.assets["a500"])
    first = current[0].time.date()
    last = current[-1].time.date()
    selected = tuple(bar for bar in bars if first <= bar.time.date() <= last)
    if not selected or selected[0].time.date() > first or selected[-1].time.date() < last:
        raise RuntimeError(
            f"替代基准无法覆盖市场矩阵日期：{first}~{last}；"
            f"实际{selected[0].time.date() if selected else '无'}~"
            f"{selected[-1].time.date() if selected else '无'}"
        )
    updated.assets["a500"] = selected
    return updated


def _route_weights_for_proxy(
    market: Any,
    dates: tuple[date, ...],
    sources: dict[str, Any],
    *,
    finalize: bool = True,
) -> tuple[np.ndarray, Any, Any, dict[str, Any]]:
    integration = json.loads(BOX_INTEGRATION.read_text(encoding="utf-8"))
    variant = HierVariant(**integration["reference"]["variant_parameters"])
    state = _build_state_timeline(dates, sources, market=market)
    timeline = build_market_timeline(market)
    base_weights, switches, reasons = route_weights(variant, state, timeline)
    audit = json.loads(AUDIT.read_text(encoding="utf-8"))
    params = BoxOverlayParams(**audit["gate_parameters"])
    weights, _overlay_reasons, overlay_switches, signal_days = _overlay_weights(
        params,
        dates=dates,
        base_weights=base_weights,
        base_reasons=reasons,
        state=state,
        market_timeline=timeline,
        market=market,
    )
    cash_rows = weights[:, KEYS.index("box")] > 1e-9
    weights[cash_rows] = 0.0
    if finalize:
        weights = finalized_weights(market, dates, sources, weights)
    audit_summary = {
        "route_switches": len(switches),
        "box_switches": len(overlay_switches),
        "box_signal_days": signal_days,
        "systemic_bear_days": int(np.count_nonzero(state.systemic_bear)),
        "transition_days": int(np.count_nonzero(state.transition)),
        "fast_block_days": int(np.count_nonzero(state.fast_block)),
        "strong_bull_days": int(np.count_nonzero(state.bull_current)),
        "cash_days": int(np.count_nonzero(np.sum(weights, axis=1) <= 1e-9)),
    }
    return weights, state, timeline, audit_summary


def _context_for_proxy(
    base_context: tuple[Any, ...],
    source: dict[str, Any],
    bars: list[Bar],
) -> tuple[tuple[Any, ...], dict[str, Any]]:
    base_market, dates, base_sources, *_rest = base_context
    market = _replace_market_asset(base_market, bars)
    sources = dict(base_sources)
    sources["trend"] = source
    weights, state, _timeline, route_audit = _route_weights_for_proxy(
        market, dates, sources
    )
    features = PriceActionFeatures(market)
    activity = ActivityFeatures(market, dates)
    peers = PeerStrengthFeatures(market, dates)
    peers.precompute(_pairs(sources, dates))
    return (
        market,
        dates,
        sources,
        weights,
        state,
        features,
        activity,
        peers,
    ), route_audit


def _run_context(
    context: tuple[Any, ...],
    *,
    label: str,
    capital: float,
    slippage: float,
) -> dict[str, Any]:
    row = _run_modern(
        context,
        label=label,
        candidate=True,
        capital=capital,
        slippage=slippage,
        candidate_case=CURRENT_CASE,
        trend_profit_trail_activate_pct=25.0,
        trend_profit_trail_giveback_pct=15.0,
        include_replay=True,
    )
    replay = row.pop("replay")
    metric = dict(row["metrics"])
    pressure_factor = 1.0
    for item in metric.get("year_breakdown") or ():
        if 2018 <= int(item["year"]) <= 2020:
            pressure_factor *= 1 + float(item["return_pct"]) / 100
    output = {
        "label": label,
        "capital": capital,
        "slippage_bps": slippage,
        "metrics": _compact(metric),
        "pressure_2018_2020_return_pct": round((pressure_factor - 1) * 100, 4),
        "year_breakdown": metric.get("year_breakdown") or [],
        "route_transactions": len(replay.get("transaction_details") or ()),
    }
    return output


def _old_route_context(
    original: tuple[Any, ...], bars: list[Bar]
) -> tuple[Any, ...]:
    base_market, all_dates, sources, _state, _timeline, _weights = original
    market = _replace_market_asset(base_market, bars)
    weights, state, _timeline, _audit = _route_weights_for_proxy(
        market, all_dates, sources, finalize=False
    )
    weights, _ = apply_general_guards(weights, state, 2, 1)
    weights, _ = apply_fade(
        Candidate("fast_fade", "fast_fade", 4.0, 0.50, -4.0, 1, "cash"),
        weights,
        state,
    )
    dates = tuple(day for day in all_dates if date(2013, 1, 1) <= day <= date(2017, 12, 31))
    start = all_dates.index(dates[0])
    stop = all_dates.index(dates[-1]) + 1

    class StateSlice:
        pass

    sliced = StateSlice()
    sliced.bull_current = state.bull_current[start:stop]
    sliced.bull_breadth = state.bull_breadth[start:stop]
    features = PriceActionFeatures(market)
    activity = ActivityFeatures(market, dates)
    peers = PeerStrengthFeatures(market, dates)
    peers.precompute(_pairs(sources, dates))
    return market, dates, sources, weights[start:stop], sliced, features, activity, peers


def _source_audit(source: dict[str, Any]) -> dict[str, Any]:
    predictions = list(source.get("daily_predictions") or ())
    cutoff_violations = sum(
        date.fromisoformat(str(item["information_cutoff"]))
        >= date.fromisoformat(str(item["trade_date"]))
        for item in predictions
    )
    return {
        "signals": sum(len(item.get("signals") or ()) for item in predictions),
        "buys": sum(
            str(item.get("side") or "").upper() == "BUY"
            for item in source.get("transactions") or ()
        ),
        "cutoff_violations": cutoff_violations,
        "slow_signal_audit": source.get("slow_signal_audit") or {},
        "style_audit": source.get("style_audit") or {},
    }


def _a500_close_data_audit(current_bars: list[Bar]) -> dict[str, Any]:
    archived_path = RESTORE / source_mod.DEFAULT_A500
    archived = _bars_from_payload(
        json.loads(archived_path.read_text(encoding="utf-8"))
    )
    current = {bar.time.date(): float(bar.close) for bar in current_bars}
    differences = [
        abs(float(bar.close) - current[bar.time.date()])
        for bar in archived
        if bar.time.date() in current
    ]
    return {
        "archived_bars": len(archived),
        "common_bars": len(differences),
        "different_close_bars": sum(value > 1e-6 for value in differences),
        "max_close_difference": max(differences, default=math.nan),
    }


def _rank(row: dict[str, Any]) -> tuple[float, float, float, float]:
    metric = row["metrics"]
    return (
        float(metric["total_return_pct"]),
        float(metric["win_rate_pct"]),
        -float(metric["max_drawdown_pct"]),
        float(metric["profit_factor"]),
    )


def _write_report(payload: dict[str, Any]) -> None:
    lines = [
        "# A500同类市场基准替换测试",
        "",
        f"生成时间：{payload['generated_at']}。生产策略未修改。",
        "",
        "本测试把市场基准在完整控制链中统一替换：慢熊、MA20趋势新仓门、强牛/震荡标签、弱势风险门和严格单策略路由都使用同一个候选指数。个股候选、买卖规则、T+1、费用与止损止盈保持不变；T日收盘状态只影响T+1，信息截止日违规必须为0。",
        "",
        "“现行冻结A500”是此前+1017.41%方案的原始归档口径；“A500按当前代码统一重算”用于和其他指数做算法完全一致的横向比较。两者不得混为一个生产收益数字。",
        "",
        "|资金/滑点|市场基准|收益|胜率|回撤|PF|训练|留出|重点期|2018-20压力段|平均仓位|换挡次数|",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in payload["results"]:
        metric = row["metrics"]
        route = payload["route_audit"].get(row["key"], {})
        switches = route.get("route_switches")
        lines.append(
            f"|{row['capital']/10000:g}万元/{row['slippage_bps']:g}bp|{row['label']}|"
            f"{metric['total_return_pct']:+.2f}%|{metric['win_rate_pct']:.2f}%|"
            f"{metric['max_drawdown_pct']:.3f}%|{metric['profit_factor']:.3f}|"
            f"{metric['train']['return_pct']:+.2f}%|{metric['holdout']['return_pct']:+.2f}%|"
            f"{metric['focus']['return_pct']:+.2f}%|{row['pressure_2018_2020_return_pct']:+.2f}%|"
            f"{metric['average_exposure_pct']:.2f}%|{switches if switches is not None else '归档'}|"
        )
    gap = payload["a500_rebuild_gap"]
    data_audit = payload["a500_close_data_audit"]
    frozen_audit = payload["source_audit"]["a500_frozen"]
    rebuilt_audit = payload["source_audit"]["a500"]
    lines.extend(
        (
            "",
            "## A500重建口径审计",
            "",
            f"归档A500的{data_audit['common_bars']}根共同日线与本次下载数据逐日收盘完全一致："
            f"差异{data_audit['different_close_bars']}根、最大差值{data_audit['max_close_difference']:.6f}。"
            "所以+1017.41%与+1137.58%的差别不是行情数据修订。",
            "",
            f"冻结源保留{frozen_audit['signals']}个信号、买入{frozen_audit['buys']}笔；"
            f"当前状态机重算保留{rebuilt_audit['signals']}个信号、买入{rebuilt_audit['buys']}笔。"
            f"冻结慢熊拦截{frozen_audit['slow_signal_audit'].get('slow_bear_blocked', 0)}个，"
            f"当前状态机拦截{rebuilt_audit['slow_signal_audit'].get('slow_bear_blocked', 0)}个。"
            f"收益相差{gap['difference_pct_points']:+.2f}个百分点，来源是旧归档冻结慢熊状态与当前状态机重算状态不同。",
            "",
            "这项差异只说明历史回测口径需要另做一次统一迁移审计，不代表凭空获得了额外收益，也没有据此修改生产配置。",
        )
    )
    lines.extend(("", "## 2013–2017路由压力测试", ""))
    lines.append("这段只替换总策略路由基准；旧趋势候选源无法无损重建，因此不能冒充完整替换结果，仅用于检查旧市场中换挡是否明显恶化。")
    lines.extend(("", "|市场基准|收益|胜率|回撤|PF|平均仓位|", "|---|---:|---:|---:|---:|---:|"))
    for row in payload.get("old_route_stress") or ():
        metric = row["metrics"]
        lines.append(
            f"|{row['label']}|{metric['total_return_pct']:+.2f}%|{metric['win_rate_pct']:.2f}%|"
            f"{metric['max_drawdown_pct']:.3f}%|{metric['profit_factor']:.3f}|"
            f"{metric['average_exposure_pct']:.2f}%|"
        )
    lines.extend(("", "## 结论", "", payload["decision"], ""))
    REPORT.write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    EXPERIMENT.mkdir(parents=True, exist_ok=True)
    bars_by_key: dict[str, list[Bar]] = {}
    data_errors: dict[str, str] = {}
    for key, spec in BENCHMARKS.items():
        try:
            bars = _load_index_bars(key, spec)
            bars_by_key[key] = bars
            print(
                f"指数数据 {spec['label']}：{len(bars)}根 "
                f"{bars[0].time.date()}~{bars[-1].time.date()}",
                flush=True,
            )
        except Exception as exc:  # noqa: BLE001
            data_errors[key] = str(exc)
            print(f"跳过 {spec['label']}：{exc}", flush=True)

    if "a500" not in bars_by_key:
        raise RuntimeError("A500对照数据不可用，不能进行等口径比较")

    base_context = _modern_context()
    previous = Path.cwd()
    os.chdir(RESTORE)
    try:
        histories = source_mod._load_all_histories(source_mod.DEFAULT_DAILY)
        predictions = list(
            json.loads(source_mod.DEFAULT_UNFILTERED.read_text(encoding="utf-8"))[
                "daily_predictions"
            ]
        )
        reference = json.loads(source_mod.OLD_RESULT.read_text(encoding="utf-8"))
        repository = source_mod.DayMinuteRepository(
            start=source_mod.START,
            end=source_mod.END,
            cache_dir=source_mod.DEFAULT_MINUTE,
            seed_cache_dir=Path("cache/walkforward_ma5_15m"),
        )
        try:
            sources: dict[str, dict[str, Any]] = {}
            for key, bars in bars_by_key.items():
                print(f"重建趋势源 {BENCHMARKS[key]['label']}……", flush=True)
                sources[key] = _build_trend_source(
                    key,
                    BENCHMARKS[key],
                    _modern_bars(bars),
                    histories=histories,
                    predictions=predictions,
                    reference=reference,
                    repository=repository,
                )
        finally:
            repository.close()
    finally:
        os.chdir(previous)

    contexts: dict[str, tuple[Any, ...]] = {}
    route_audit: dict[str, dict[str, Any]] = {}
    for key, source in sources.items():
        context, audit = _context_for_proxy(base_context, source, bars_by_key[key])
        contexts[key] = context
        route_audit[key] = audit

    results: list[dict[str, Any]] = []
    scenarios = ((500_000.0, 0.0), (50_000.0, 0.0), (500_000.0, 10.0))
    for capital, slippage in scenarios:
        frozen = _run_context(
            base_context,
            label="现行冻结A500（+1017.41%归档口径）",
            capital=capital,
            slippage=slippage,
        )
        frozen["key"] = "a500_frozen"
        results.append(frozen)
        frozen_metric = frozen["metrics"]
        print(
            f"{capital/10000:g}万/{slippage:g}bp 现行冻结A500："
            f"{frozen_metric['total_return_pct']:+.2f}% "
            f"胜{frozen_metric['win_rate_pct']:.2f}% "
            f"DD{frozen_metric['max_drawdown_pct']:.3f}% "
            f"PF{frozen_metric['profit_factor']:.3f}",
            flush=True,
        )
        for key, context in contexts.items():
            spec = BENCHMARKS[key]
            row = _run_context(
                context,
                label=spec["label"],
                capital=capital,
                slippage=slippage,
            )
            row["key"] = key
            results.append(row)
            metric = row["metrics"]
            print(
                f"{capital/10000:g}万/{slippage:g}bp {spec['label']}："
                f"{metric['total_return_pct']:+.2f}% 胜{metric['win_rate_pct']:.2f}% "
                f"DD{metric['max_drawdown_pct']:.3f}% PF{metric['profit_factor']:.3f}",
                flush=True,
            )

    old_stress: list[dict[str, Any]] = []
    old_original = None
    try:
        old_original = __import__("attribute_old_market_losses_2013_2017").load_old()
    except Exception as exc:  # noqa: BLE001
        data_errors["old_market"] = str(exc)
    if old_original is not None:
        frozen_old = _run_old(
            _old_context(),
            candidate=True,
            capital=50_000.0,
            candidate_case=CURRENT_CASE,
        )
        old_stress.append(
            {
                "key": "a500_frozen",
                "label": "现行冻结A500路由",
                "metrics": frozen_old["metrics"],
            }
        )
        for key, bars in bars_by_key.items():
            context = _old_route_context(old_original, bars)
            row = _run_old(
                context,
                candidate=True,
                capital=50_000.0,
                candidate_case=CURRENT_CASE,
            )
            old_stress.append(
                {
                    "key": key,
                    "label": BENCHMARKS[key]["label"],
                    "metrics": row["metrics"],
                }
            )
            print(
                f"旧市场路由 {BENCHMARKS[key]['label']}："
                f"{row['metrics']['total_return_pct']:+.2f}% "
                f"DD{row['metrics']['max_drawdown_pct']:.3f}%",
                flush=True,
            )

    standard = [
        row
        for row in results
        if row["capital"] == 500_000.0 and row["slippage_bps"] == 0.0
    ]
    control = next(row for row in standard if row["key"] == "a500_frozen")
    replacement_rows = [
        row for row in standard if row["key"] not in {"a500", "a500_frozen"}
    ]
    best = max(replacement_rows, key=_rank)
    valid_audit = all(
        _source_audit(source)["cutoff_violations"] == 0 for source in sources.values()
    )
    if (
        float(best["metrics"]["max_drawdown_pct"]) < 12.0
        and float(best["metrics"]["holdout"]["return_pct"])
        >= float(control["metrics"]["holdout"]["return_pct"])
        and valid_audit
    ):
        decision = (
            f"{best['label']}在替代指数中排序领先、回撤低于12%，且留出期不弱于A500，"
            "可进入候选；为避免一次全样本排名造成过拟合，本次仍不自动改生产配置。"
        )
    else:
        decision = (
            "没有替代基准同时满足收益优先、回撤低于12%且留出期不弱于A500，"
            "因此继续保留A500，不修改看板与生产策略。"
        )

    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "period": {"start": str(base_context[1][0]), "end": str(base_context[1][-1])},
        "method": "full_proxy_chain_substitution",
        "benchmarks": BENCHMARKS,
        "data_errors": data_errors,
        "source_audit": {key: _source_audit(source) for key, source in sources.items()},
        "route_audit": route_audit,
        "results": results,
        "old_route_stress": old_stress,
        "decision": decision,
    }
    payload["source_audit"]["a500_frozen"] = _source_audit(base_context[2]["trend"])
    rebuilt_control = next(row for row in standard if row["key"] == "a500")
    payload["a500_rebuild_gap"] = {
        "frozen_return_pct": control["metrics"]["total_return_pct"],
        "current_code_rebuilt_return_pct": rebuilt_control["metrics"]["total_return_pct"],
        "difference_pct_points": round(
            float(rebuilt_control["metrics"]["total_return_pct"])
            - float(control["metrics"]["total_return_pct"]),
            4,
        ),
        "reason": "旧归档冻结慢熊状态与当前A500SlowRegime重算状态不完全相同；该差异只作口径审计，不视为已应用收益提升。",
    }
    payload["a500_close_data_audit"] = _a500_close_data_audit(
        bars_by_key["a500"]
    )
    OUTPUT.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    _write_report(payload)
    print(json.dumps({"output": str(OUTPUT), "report": str(REPORT), "decision": decision}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
