from __future__ import annotations

import json
import random
import sys
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path
from typing import Any

import numpy as np


ROOT = Path(__file__).resolve().parents[1]
RESTORE = ROOT / "cache" / "backtest_restore_tmp"
for item in (ROOT, ROOT / "tools", RESTORE):
    if str(item) not in sys.path:
        sys.path.insert(0, str(item))

from backtest_dynamic_strategy_router_2018_2026 import _build_state_timeline  # noqa: E402
from backtest_total_trend_exit_2018_2026 import load_inputs as load_main_inputs  # noqa: E402
from backtest_total_trend_exit_2018_2026 import run_variant  # noqa: E402
from optimize_recent_full_board_overlay import FINAL_RULE, compact  # noqa: E402
from optimize_recent_priority_route_overlays import Candidate, apply as apply_fade  # noqa: E402
from run_full_a_share_strict_controlled_validation import load_inputs as load_full_inputs  # noqa: E402
from run_live_readiness_stress_suite import (  # noqa: E402
    _delay_sources,
    _drop_buy_lifecycles,
    _indices,
    _path_stability,
    _summary_distribution,
)
from run_optimized_board_overlay_matrix import optimized_sources  # noqa: E402
from validate_dual_confirmation_general_repair import apply as apply_general_guards  # noqa: E402


OUTPUT = ROOT / "reports" / "live_readiness_followup_50k_and_audit.json"


def _light(replay: dict[str, Any]) -> dict[str, Any]:
    result = compact(replay)
    result.update(
        {
            "final_equity": round(float(replay["final_equity"]), 2),
            "transactions": int(replay["transactions"]),
            "realized_sell_batches": int(replay["realized_sell_batches"]),
        }
    )
    return result


def _run(
    market: Any,
    dates: tuple[date, ...],
    sources: dict[str, dict[str, Any]],
    weights: np.ndarray,
    *,
    initial_cash: float,
    slippage_bps: float = 0.0,
) -> dict[str, Any]:
    return run_variant(
        FINAL_RULE,
        market=market,
        dates=dates,
        source_results=sources,
        weights=weights,
        max_positions=18,
        switch_mode="strict",
        initial_cash=initial_cash,
        new_board_risk_cap_pct=0.25,
        new_board_max_allocation_pct=3.75,
        adverse_slippage_bps=slippage_bps,
    )


def _remove_strategy(
    sources: dict[str, dict[str, Any]], removed: str
) -> dict[str, dict[str, Any]]:
    output: dict[str, dict[str, Any]] = {}
    for strategy, source in sources.items():
        current = dict(source)
        if strategy == removed:
            current["transactions"] = []
            current["daily_predictions"] = []
        output[strategy] = current
    return output


def _signal_date_audit(sources: dict[str, dict[str, Any]]) -> dict[str, Any]:
    output: dict[str, Any] = {}
    for strategy, source in sources.items():
        predictions = source.get("daily_predictions") or []
        signals = [signal for row in predictions for signal in (row.get("signals") or [])]
        invalid: list[dict[str, str]] = []
        missing = 0
        for signal in signals:
            signal_raw = signal.get("signal_date")
            trade_raw = signal.get("trade_date")
            if not signal_raw or not trade_raw:
                missing += 1
                continue
            signal_date = date.fromisoformat(str(signal_raw)[:10])
            trade_date = date.fromisoformat(str(trade_raw)[:10])
            if signal_date >= trade_date:
                invalid.append(
                    {
                        "symbol": str(signal.get("symbol") or ""),
                        "signal_date": signal_date.isoformat(),
                        "trade_date": trade_date.isoformat(),
                    }
                )
        output[strategy] = {
            "prediction_days": len(predictions),
            "signals": len(signals),
            "missing_signal_or_trade_date": missing,
            "signal_date_not_before_trade_date": len(invalid),
            "invalid_examples": invalid[:10],
            "implementation_note": (
                "无逐日信号表；该策略在源码中用 cutoff=row-1 计算后，于 row 开盘交易。"
                if not predictions
                else "逐日信号表应满足 signal_date < trade_date。"
            ),
        }
    return output


def _universe_audit() -> dict[str, Any]:
    universe_path = ROOT / "cache" / "a_share_universe.json"
    manifest_path = ROOT / "cache" / "full_a_share_backtest" / "prepare_manifest.json"
    universe = json.loads(universe_path.read_text(encoding="utf-8"))
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    return {
        "universe_file": str(universe_path),
        "universe_fetched_at": universe.get("fetched_at"),
        "raw_current_rows": len(universe.get("items") or []),
        "research_selected_symbols": manifest.get("symbols"),
        "selected_by_board": {
            "main": manifest.get("main"),
            "chinext": manifest.get("chinext"),
            "star": manifest.get("star"),
        },
        "daily_history_reused": manifest.get("daily_reused"),
        "factor_history_reused": manifest.get("factor_reused"),
        "survivorship_bias_status": "存在",
        "reason": (
            "研究缓存由当前 a_share_universe.json 反向拉取历史行情，并过滤当前名称含 ST/退市及无当前报价/市值的标的；"
            "历史上已退市且不在当前名单中的股票不会进入当年股票池。"
        ),
    }


def _bootstrap_horizon(
    equity_curve: list[dict[str, Any]], *, horizon_days: int, simulations: int = 5000,
    block_days: int = 20, seed: int = 20260814,
) -> dict[str, Any]:
    equity = np.asarray([float(item["equity"]) for item in equity_curve], dtype=float)
    daily = equity[1:] / equity[:-1] - 1.0
    rng = np.random.default_rng(seed + horizon_days)
    terminal = np.empty(simulations, dtype=float)
    drawdowns = np.empty(simulations, dtype=float)
    for simulation in range(simulations):
        blocks = []
        remaining = horizon_days
        while remaining > 0:
            start = int(rng.integers(0, max(1, len(daily) - block_days + 1)))
            block = daily[start : start + min(block_days, remaining)]
            blocks.append(block)
            remaining -= len(block)
        sampled = np.concatenate(blocks)[:horizon_days]
        path = np.cumprod(1.0 + sampled)
        terminal[simulation] = (path[-1] - 1.0) * 100.0
        peaks = np.maximum.accumulate(path)
        drawdowns[simulation] = float(np.max(1.0 - path / peaks) * 100.0)
    return {
        "horizon_trading_days": horizon_days,
        "block_days": block_days,
        "simulations": simulations,
        "loss_probability_pct": round(float(np.mean(terminal < 0) * 100.0), 3),
        "loss_below_minus_10pct_probability_pct": round(
            float(np.mean(terminal < -10.0) * 100.0), 3
        ),
        "terminal_return_quantiles_pct": {
            key: round(float(value), 3)
            for key, value in zip(
                ("p01", "p05", "p25", "median", "p75", "p95", "p99"),
                np.quantile(terminal, (.01, .05, .25, .5, .75, .95, .99)),
            )
        },
        "max_drawdown_quantiles_pct": {
            key: round(float(value), 3)
            for key, value in zip(
                ("p50", "p75", "p90", "p95", "p99"),
                np.quantile(drawdowns, (.5, .75, .9, .95, .99)),
            )
        },
    }


def main() -> int:
    full_market, full_dates, full_sources, _full_weights, full_context = load_full_inputs()
    main_market, dates, main_sources, weights = load_main_inputs()
    state = _build_state_timeline(dates, main_sources, market=main_market)
    weights, _ = apply_general_guards(weights, state, 2, 1)
    weights, _ = apply_fade(
        Candidate("fast_fade", "fast_fade", 4.0, 0.50, -4.0, 1, "cash"), weights, state
    )
    sources, _ = optimized_sources(
        main_sources,
        full_sources,
        dates,
        state,
        full_context["state"],
        full_offset=len(full_dates) - len(dates),
        min_date="2018-01-01",
    )
    index = _indices(dates, date(2018, 1, 1), dates[-1])
    run_dates = tuple(dates[i] for i in index)
    run_weights = weights[index]

    payload: dict[str, Any] = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "period": {"start": run_dates[0].isoformat(), "end": run_dates[-1].isoformat()},
        "configuration": {
            "max_positions": 18,
            "switch_mode": "strict",
            "new_board_risk_cap_pct": 0.25,
            "new_board_max_allocation_pct": 3.75,
        },
    }

    print("50k baseline and slippage", flush=True)
    fifty_baseline = _run(
        full_market, run_dates, sources, run_weights, initial_cash=50_000.0
    )
    fifty: dict[str, Any] = {
        "baseline": _light(fifty_baseline),
        "path_stability": _path_stability(
            fifty_baseline["equity_curve"], initial_cash=50_000.0
        ),
        "adverse_slippage_bps_each_side": {},
        "execution_delay_trading_days": {},
    }
    for bps in (10, 20, 50):
        replay = _run(
            full_market,
            run_dates,
            sources,
            run_weights,
            initial_cash=50_000.0,
            slippage_bps=bps,
        )
        fifty["adverse_slippage_bps_each_side"][str(bps)] = _light(replay)
        print("slippage", bps, replay["total_return_pct"], flush=True)

    print("50k delayed execution", flush=True)
    for delay in (1, 2):
        changed = _delay_sources(sources, full_market, dates, delay)
        replay = _run(full_market, run_dates, changed, run_weights, initial_cash=50_000.0)
        fifty["execution_delay_trading_days"][str(delay)] = _light(replay)
        print("delay", delay, replay["total_return_pct"], flush=True)

    print("50k random missing 10%", flush=True)
    missing_runs = []
    for seed in range(10):
        changed = _drop_buy_lifecycles(sources, 0.10, 9200 + seed)
        missing_runs.append(
            _light(_run(full_market, run_dates, changed, run_weights, initial_cash=50_000.0))
        )
    fifty["random_missing_10pct_buy_lifecycles"] = {
        "distribution": _summary_distribution(missing_runs),
        "runs": missing_runs,
    }
    payload["fifty_thousand_execution_stress"] = fifty

    print("bootstrap horizons and stale router", flush=True)
    payload["bootstrap_horizons_50k"] = {
        "one_year": _bootstrap_horizon(
            fifty_baseline["equity_curve"], horizon_days=252
        ),
        "two_years": _bootstrap_horizon(
            fifty_baseline["equity_curve"], horizon_days=504
        ),
    }
    stale = {}
    for delay in (1, 2):
        shifted = np.zeros_like(run_weights)
        shifted[delay:] = run_weights[:-delay]
        replay = _run(
            full_market, run_dates, sources, shifted, initial_cash=50_000.0
        )
        stale[str(delay)] = _light(replay)
        print("stale router", delay, replay["total_return_pct"], flush=True)
    payload["stale_router_decision_days_50k"] = stale

    print("strategy ablation at 500k", flush=True)
    ablation = {}
    for strategy in ("trend", "small", "fast", "range", "crowd"):
        changed = _remove_strategy(sources, strategy)
        replay = _run(full_market, run_dates, changed, run_weights, initial_cash=500_000.0)
        ablation[strategy] = _light(replay)
        print("remove", strategy, replay["total_return_pct"], flush=True)
    payload["strategy_ablation_500k"] = ablation
    payload["causality_audit"] = _signal_date_audit(sources)
    payload["universe_audit"] = _universe_audit()
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print("Result", OUTPUT, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
