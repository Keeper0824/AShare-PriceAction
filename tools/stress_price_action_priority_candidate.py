from __future__ import annotations

import hashlib
import json
import sys
from collections import defaultdict
from dataclasses import asdict
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable

import numpy as np


ROOT = Path(__file__).resolve().parents[1]
RESTORE = ROOT / "cache" / "backtest_restore_tmp"
for item in (ROOT, ROOT / "tools", RESTORE):
    if str(item) not in sys.path:
        sys.path.insert(0, str(item))

from attribute_old_market_losses_2013_2017 import load_old  # noqa: E402
from audit_dynamic_router_transaction_replay import _prepared_events  # noqa: E402
from backtest_dynamic_strategy_router_2018_2026 import _build_state_timeline  # noqa: E402
from backtest_total_trend_exit_2018_2026 import load_inputs, run_variant  # noqa: E402
from optimize_activity_position_tilts import ActivityFeatures, finalized_weights, metrics  # noqa: E402
from optimize_recent_priority_route_overlays import Candidate, apply as apply_fade  # noqa: E402
from research_price_action_29_documents import (  # noqa: E402
    CURRENT_RULE,
    INITIAL_CASH,
    OverlayCase,
    PriceActionFeatures,
    _current_fraction,
)
from research_return_expansion_all_directions import PeerStrengthFeatures  # noqa: E402
from validate_dual_confirmation_general_repair import apply as apply_general_guards  # noqa: E402


OUTPUT = ROOT / "reports" / "price_action_priority_stress.json"
REPORT = ROOT / "docs" / "价格行为趋势候选排序压力测试_2026-08-23.md"
BASE_CASE = OverlayCase("baseline", "当前生产基线", "baseline")
CANDIDATE_CASE = OverlayCase(
    "price_action_priority_trend",
    "只在趋势回调内部按价格行为质量重排同日候选",
    "baseline",
    priority=True,
    priority_strategies=("trend",),
)


def _pairs(sources: dict[str, Any], dates: tuple[date, ...]) -> set[tuple[date, str]]:
    return {
        (trading_date, str(event["symbol"]))
        for trading_date, rows in _prepared_events(sources, dates).items()
        for event in rows
        if event["side"] == "BUY"
    }


def _priority(
    features: PriceActionFeatures,
    mode: str,
    target_strategies: tuple[str, ...] = ("trend",),
) -> Callable[[str, date, str], float]:
    def score(strategy: str, trading_date: date, symbol: str) -> float:
        if strategy not in target_strategies:
            return 0.0
        value = features.values(trading_date, symbol)
        if not value.get("available"):
            return -999.0
        raw_score = float(value["score"])
        if mode == "default":
            return raw_score
        if mode == "bucket5":
            return float(raw_score >= 5.0)
        if mode == "bucket6":
            return float(raw_score >= 6.0)
        if mode == "bucket7":
            return float(raw_score >= 7.0)
        if mode.startswith("bucket_"):
            return float(raw_score >= float(mode.split("_", 1)[1]))
        if mode == "safe_bucket":
            unsafe = bool(value["barbwire"] or value["climax"] or value["final_flag"])
            return 2.0 if raw_score >= 5.0 and not unsafe else (1.0 if not unsafe else 0.0)
        structure = (
            2.0 * int(value["ail"])
            + 1.5 * int(value["hhhl"])
            + 1.0 * int(value["trend_bar"])
            + 1.2 * int(value["followthrough"])
            + 1.5 * int(value["h2_like"])
            + 1.2 * int(value["breakout_retest"])
        )
        return_component = min(2.0, max(0.0, float(value["ret20"])) / 10.0)
        volume_component = min(1.0, max(0.0, float(value["volume_ratio"]) - 1.0))
        penalty = (
            2.0 * int(value["barbwire"])
            + 2.0 * int(value["climax"])
            + 1.5 * int(value["final_flag"])
        )
        if mode == "no_volume":
            return structure + return_component - penalty
        if mode == "half_return":
            return structure + 0.5 * return_component + volume_component - penalty
        if mode == "heavy_safety":
            return structure + return_component + volume_component - 1.25 * penalty
        if mode == "structure_only":
            return structure - penalty
        raise ValueError(mode)

    return score


def _drop_gate(drop_fraction: float, salt: int = 0) -> Callable[[str, date, str], bool] | None:
    if drop_fraction <= 0:
        return None

    def allowed(strategy: str, trading_date: date, symbol: str) -> bool:
        token = f"{salt}|{strategy}|{trading_date.isoformat()}|{symbol}".encode("utf-8")
        bucket = int.from_bytes(hashlib.sha256(token).digest()[:8], "big") / 2**64
        return bucket >= drop_fraction

    return allowed


def _modern_context() -> tuple[Any, tuple[date, ...], dict[str, Any], np.ndarray, Any, Any, Any, Any]:
    market, dates, sources, weights = load_inputs()
    weights = finalized_weights(market, dates, sources, weights)
    state = _build_state_timeline(dates, sources, market=market)
    features = PriceActionFeatures(market)
    activity = ActivityFeatures(market, dates)
    peers = PeerStrengthFeatures(market, dates)
    peers.precompute(_pairs(sources, dates))
    return market, dates, sources, weights, state, features, activity, peers


def _run_modern(
    context: tuple[Any, tuple[date, ...], dict[str, Any], np.ndarray, Any, Any, Any, Any],
    *,
    label: str,
    candidate: bool,
    capital: float,
    slippage: float,
    drop_fraction: float = 0.0,
    drop_salt: int = 0,
    score_mode: str = "default",
    candidate_case: OverlayCase = CANDIDATE_CASE,
    max_position_fraction: float = 0.20,
    max_positions: int = 18,
    portfolio_guard: dict[str, Any] | None = None,
    include_replay: bool = False,
    trend_tail_ma_period: int | None = None,
    trend_tail_partial_pct: float = 0.0,
    trend_profit_trail_activate_pct: float | None = None,
    trend_profit_trail_giveback_pct: float | None = None,
    ma_scale_strategies: tuple[str, ...] = (),
    ma_scale_fast_period: int = 5,
    ma_scale_slow_period: int = 10,
    ma_scale_partial_fraction: float = 0.5,
    ma_scale_reentry: bool = True,
    ma_scale_replace_profit_exits: bool = False,
    ma_scale_fast_full_exit: bool = False,
    ma_fast_reentry_window_days: int = 0,
    ma_fast_reentry_max_chase_pct: float | None = None,
    extra_entry_gate: Callable[[str, date, str], bool] | None = None,
) -> dict[str, Any]:
    market, dates, sources, weights, state, features, activity, peers = context
    case = candidate_case if candidate else BASE_CASE
    replay = run_variant(
        CURRENT_RULE,
        market=market,
        dates=dates,
        source_results=sources,
        weights=weights,
        max_positions=max_positions,
        switch_mode="strict",
        initial_cash=capital,
        portfolio_guard=portfolio_guard,
        trend_tail_ma_period=trend_tail_ma_period,
        trend_tail_partial_pct=trend_tail_partial_pct,
        trend_profit_trail_activate_pct=trend_profit_trail_activate_pct,
        trend_profit_trail_giveback_pct=trend_profit_trail_giveback_pct,
        ma_scale_strategies=ma_scale_strategies,
        ma_scale_fast_period=ma_scale_fast_period,
        ma_scale_slow_period=ma_scale_slow_period,
        ma_scale_partial_fraction=ma_scale_partial_fraction,
        ma_scale_reentry=ma_scale_reentry,
        ma_scale_replace_profit_exits=ma_scale_replace_profit_exits,
        ma_scale_fast_full_exit=ma_scale_fast_full_exit,
        ma_fast_reentry_window_days=ma_fast_reentry_window_days,
        ma_fast_reentry_max_chase_pct=ma_fast_reentry_max_chase_pct,
        adverse_slippage_bps=slippage,
        entry_gate=(
            (
                lambda strategy, trading_date, symbol: (
                    (drop_gate is None or drop_gate(strategy, trading_date, symbol))
                    and (
                        extra_entry_gate is None
                        or extra_entry_gate(strategy, trading_date, symbol)
                    )
                )
            )
            if (
                (drop_gate := _drop_gate(drop_fraction, drop_salt)) is not None
                or extra_entry_gate is not None
            )
            else None
        ),
        entry_priority=(
            _priority(features, score_mode, candidate_case.priority_strategies)
            if candidate
            else None
        ),
        entry_fraction=_current_fraction(
            sources=sources,
            market=market,
            dates=dates,
            activity=activity,
            peers=peers,
            state=state,
            case=case,
            features=features,
        ),
        max_position_fraction=max_position_fraction,
    )
    output = {
        "label": label,
        "candidate": candidate,
        "capital": capital,
        "slippage_bps": slippage,
        "drop_fraction": drop_fraction,
        "drop_salt": drop_salt,
        "score_mode": score_mode,
        "max_position_fraction": max_position_fraction,
        "max_positions": max_positions,
        "portfolio_guard": portfolio_guard or {},
        "trend_tail_ma_period": trend_tail_ma_period,
        "trend_tail_partial_pct": trend_tail_partial_pct,
        "trend_profit_trail_activate_pct": trend_profit_trail_activate_pct,
        "trend_profit_trail_giveback_pct": trend_profit_trail_giveback_pct,
        "ma_scale_strategies": list(ma_scale_strategies),
        "ma_scale_fast_period": ma_scale_fast_period,
        "ma_scale_slow_period": ma_scale_slow_period,
        "ma_scale_partial_fraction": ma_scale_partial_fraction,
        "ma_scale_reentry": ma_scale_reentry,
        "ma_scale_replace_profit_exits": ma_scale_replace_profit_exits,
        "ma_scale_fast_full_exit": ma_scale_fast_full_exit,
        "metrics": metrics(replay, dates),
    }
    if include_replay:
        output["replay"] = replay
    return output


def _old_context() -> tuple[Any, tuple[date, ...], dict[str, Any], np.ndarray, Any, Any, Any, Any]:
    market, all_dates, sources, state, _timeline, weights = load_old()
    weights, _ = apply_general_guards(weights, state, 2, 1)
    weights, _ = apply_fade(
        Candidate("fast_fade", "fast_fade", 4.0, 0.50, -4.0, 1, "cash"), weights, state
    )
    dates = tuple(current for current in all_dates if date(2013, 1, 1) <= current <= date(2017, 12, 31))
    start = all_dates.index(dates[0])
    stop = all_dates.index(dates[-1]) + 1
    weights = weights[start:stop]

    class StateSlice:
        pass

    sliced = StateSlice()
    sliced.bull_current = state.bull_current[start:stop]
    sliced.bull_breadth = state.bull_breadth[start:stop]
    features = PriceActionFeatures(market)
    activity = ActivityFeatures(market, dates)
    peers = PeerStrengthFeatures(market, dates)
    peers.precompute(_pairs(sources, dates))
    return market, dates, sources, weights, sliced, features, activity, peers


def _compact_old(replay: dict[str, Any]) -> dict[str, Any]:
    return {
        "total_return_pct": replay["total_return_pct"],
        "win_rate_pct": replay["realized_exit_win_rate_pct"],
        "max_drawdown_pct": replay["max_drawdown_pct"],
        "profit_factor": replay["realized_profit_factor"],
        "average_exposure_pct": replay["average_exposure_pct"],
        "transactions": replay["transactions"],
        "year_breakdown": replay["year_breakdown"],
    }


def _run_old(
    context: tuple[Any, tuple[date, ...], dict[str, Any], np.ndarray, Any, Any, Any, Any],
    *,
    candidate: bool,
    capital: float,
    candidate_case: OverlayCase = CANDIDATE_CASE,
) -> dict[str, Any]:
    market, dates, sources, weights, state, features, activity, peers = context
    case = candidate_case if candidate else BASE_CASE
    replay = run_variant(
        CURRENT_RULE,
        market=market,
        dates=dates,
        source_results=sources,
        weights=weights,
        max_positions=18,
        switch_mode="strict",
        initial_cash=capital,
        entry_priority=(
            _priority(features, "default", candidate_case.priority_strategies)
            if candidate
            else None
        ),
        entry_fraction=_current_fraction(
            sources=sources,
            market=market,
            dates=dates,
            activity=activity,
            peers=peers,
            state=state,
            case=case,
            features=features,
        ),
        max_position_fraction=0.20,
    )
    return {
        "candidate": candidate,
        "capital": capital,
        "metrics": _compact_old(replay),
    }


def _paired(rows: list[dict[str, Any]], prefix: str) -> list[dict[str, Any]]:
    output = []
    labels = sorted({str(row["label"]) for row in rows if str(row["label"]).startswith(prefix)})
    for label in labels:
        pair = [row for row in rows if row["label"] == label]
        if len(pair) != 2:
            continue
        base = next(row for row in pair if not row["candidate"])["metrics"]
        candidate = next(row for row in pair if row["candidate"])["metrics"]
        output.append(
            {
                "label": label,
                "return_delta_pct": round(candidate["total_return_pct"] - base["total_return_pct"], 4),
                "win_rate_delta_pct": round(candidate["win_rate_pct"] - base["win_rate_pct"], 4),
                "drawdown_delta_pct": round(candidate["max_drawdown_pct"] - base["max_drawdown_pct"], 4),
                "pf_delta": round(candidate["profit_factor"] - base["profit_factor"], 4),
            }
        )
    return output


def main() -> int:
    modern = _modern_context()
    modern_rows: list[dict[str, Any]] = []
    scenarios = [
        ("标准50万", 500_000.0, 0.0, 0.0, 0),
        ("实盘5万", 50_000.0, 0.0, 0.0, 0),
        ("滑点10bp", 500_000.0, 10.0, 0.0, 0),
        ("滑点20bp", 500_000.0, 20.0, 0.0, 0),
    ]
    for drop in (0.05, 0.10):
        for salt in range(3):
            scenarios.append((f"随机漏单{drop:.0%}-样本{salt + 1}", 500_000.0, 0.0, drop, salt))
    for label, capital, slippage, drop, salt in scenarios:
        for candidate in (False, True):
            row = _run_modern(
                modern,
                label=label,
                candidate=candidate,
                capital=capital,
                slippage=slippage,
                drop_fraction=drop,
                drop_salt=salt,
            )
            modern_rows.append(row)
            metric = row["metrics"]
            print(
                f"{label} {'候选' if candidate else '基线'}：{metric['total_return_pct']:+.2f}% "
                f"DD{metric['max_drawdown_pct']:.2f}% PF{metric['profit_factor']:.3f}",
                flush=True,
            )

    neighborhood = []
    for mode in (
        "default",
        "bucket5",
        "bucket6",
        "bucket7",
        "safe_bucket",
        "no_volume",
        "half_return",
        "heavy_safety",
        "structure_only",
    ):
        row = _run_modern(
            modern,
            label=f"邻域-{mode}",
            candidate=True,
            capital=INITIAL_CASH,
            slippage=0.0,
            score_mode=mode,
        )
        neighborhood.append(row)
        metric = row["metrics"]
        print(f"邻域 {mode}：{metric['total_return_pct']:+.2f}% 留出{metric['holdout']['return_pct']:+.2f}%", flush=True)

    old = _old_context()
    old_rows = []
    for capital in (50_000.0, 500_000.0):
        for candidate in (False, True):
            row = _run_old(old, candidate=candidate, capital=capital)
            old_rows.append(row)
            metric = row["metrics"]
            print(
                f"旧市场{capital / 10000:g}万 {'候选' if candidate else '基线'}："
                f"{metric['total_return_pct']:+.2f}% DD{metric['max_drawdown_pct']:.2f}%",
                flush=True,
            )

    comparisons = _paired(modern_rows, "")
    stress_pass = bool(all(
        row["return_delta_pct"] > 0
        and row["drawdown_delta_pct"] <= 0.50
        and row["pf_delta"] >= -0.05
        for row in comparisons
    ))
    neighborhood_pass = bool(sum(
        row["metrics"]["total_return_pct"] > modern_rows[0]["metrics"]["total_return_pct"]
        and row["metrics"]["holdout"]["return_pct"] >= modern_rows[0]["metrics"]["holdout"]["return_pct"] - 0.50
        for row in neighborhood
    ) >= 3)
    old_comparisons = []
    for capital in (50_000.0, 500_000.0):
        pair = [row for row in old_rows if row["capital"] == capital]
        base = next(row for row in pair if not row["candidate"])["metrics"]
        candidate = next(row for row in pair if row["candidate"])["metrics"]
        old_comparisons.append(
            {
                "capital": capital,
                "return_delta_pct": round(candidate["total_return_pct"] - base["total_return_pct"], 4),
                "drawdown_delta_pct": round(candidate["max_drawdown_pct"] - base["max_drawdown_pct"], 4),
            }
        )
    old_pass = bool(all(row["return_delta_pct"] >= -5.0 and row["drawdown_delta_pct"] <= 2.0 for row in old_comparisons))
    accepted = bool(stress_pass and neighborhood_pass and old_pass)
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "candidate": asdict(CANDIDATE_CASE),
        "role": "2018-2025-09训练选参后的独立稳健性检查；2013-2017仅作压力，不参与选参",
        "modern_results": modern_rows,
        "paired_comparisons": comparisons,
        "parameter_neighborhood": neighborhood,
        "old_market_results": old_rows,
        "old_market_comparisons": old_comparisons,
        "acceptance": {
            "stress_pass": stress_pass,
            "neighborhood_pass": neighborhood_pass,
            "old_market_pass": old_pass,
            "accepted": accepted,
        },
    }
    OUTPUT.write_text(
        json.dumps(
            payload,
            ensure_ascii=False,
            indent=2,
            default=lambda value: value.item() if isinstance(value, np.generic) else str(value),
        ),
        encoding="utf-8",
    )
    lines = [
        "# 价格行为趋势候选排序：稳健性压力测试",
        "",
        f"结论：{'通过' if accepted else '不通过'}。候选只改变趋势回调同日候选的成交先后，不改变总控、仓位、入场门、止损与退出。",
        "",
        "## 现代市场情景",
        "",
        "|情景|方案|收益|胜率|回撤|PF|重点期|留出期|",
        "|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for row in modern_rows:
        metric = row["metrics"]
        lines.append(
            f"|{row['label']}|{'候选' if row['candidate'] else '基线'}|{metric['total_return_pct']:+.2f}%|"
            f"{metric['win_rate_pct']:.2f}%|{metric['max_drawdown_pct']:.2f}%|{metric['profit_factor']:.3f}|"
            f"{metric['focus']['return_pct']:+.2f}%|{metric['holdout']['return_pct']:+.2f}%|"
        )
    lines.extend(("", "## 参数邻域", "", "|排序分数|完整收益|留出收益|回撤|PF|", "|---|---:|---:|---:|---:|"))
    for row in neighborhood:
        metric = row["metrics"]
        lines.append(
            f"|{row['score_mode']}|{metric['total_return_pct']:+.2f}%|{metric['holdout']['return_pct']:+.2f}%|"
            f"{metric['max_drawdown_pct']:.2f}%|{metric['profit_factor']:.3f}|"
        )
    lines.extend(("", "## 2013—2017旧市场压力", "", "|资金|方案|收益|胜率|回撤|PF|", "|---:|---|---:|---:|---:|---:|"))
    for row in old_rows:
        metric = row["metrics"]
        lines.append(
            f"|{row['capital'] / 10000:g}万|{'候选' if row['candidate'] else '基线'}|"
            f"{metric['total_return_pct']:+.2f}%|{metric['win_rate_pct']:.2f}%|"
            f"{metric['max_drawdown_pct']:.2f}%|{metric['profit_factor']:.3f}|"
        )
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(OUTPUT, flush=True)
    print(REPORT, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
