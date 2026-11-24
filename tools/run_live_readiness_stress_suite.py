from __future__ import annotations

import hashlib
import json
import random
import sys
from collections import defaultdict
from dataclasses import asdict, replace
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
from run_optimized_board_overlay_matrix import optimized_sources  # noqa: E402
from validate_dual_confirmation_general_repair import apply as apply_general_guards  # noqa: E402


OUTPUT = ROOT / "reports" / "live_readiness_stress_suite.json"
INITIAL_CASH = 500_000.0
MAX_POSITIONS = 18
RISK_CAP = 0.25
ALLOCATION_CAP = 3.75


def _indices(dates: tuple[date, ...], start: date, end: date) -> np.ndarray:
    return np.asarray([i for i, current in enumerate(dates) if start <= current <= end], dtype=int)


def _run(
    *, market: Any, dates: tuple[date, ...], sources: dict[str, dict[str, Any]],
    weights: np.ndarray, rule=FINAL_RULE, mode: str = "strict",
    slippage_bps: float = 0.0, max_positions: int = MAX_POSITIONS,
) -> dict[str, Any]:
    replay = run_variant(
        rule, market=market, dates=dates, source_results=sources, weights=weights,
        max_positions=max_positions, switch_mode=mode, initial_cash=INITIAL_CASH,
        new_board_risk_cap_pct=RISK_CAP,
        new_board_max_allocation_pct=ALLOCATION_CAP,
        adverse_slippage_bps=slippage_bps,
    )
    metric = compact(replay)
    metric.update(
        {
            "final_equity": round(float(replay["final_equity"]), 2),
            "transactions": int(replay["transactions"]),
            "realized_sell_batches": int(replay["realized_sell_batches"]),
            "equity_curve": replay["equity_curve"],
            "year_breakdown": replay["year_breakdown"],
            "transaction_details": replay["transaction_details"],
        }
    )
    return metric


def _light(metric: dict[str, Any]) -> dict[str, Any]:
    return {
        key: value
        for key, value in metric.items()
        if key not in {"equity_curve", "transaction_details"}
    }


def _delay_sources(
    sources: dict[str, dict[str, Any]], market: Any, dates: tuple[date, ...], delay: int
) -> dict[str, dict[str, Any]]:
    position = {current: index for index, current in enumerate(dates)}
    output: dict[str, dict[str, Any]] = {}
    for strategy, source in sources.items():
        current = dict(source)
        transactions = []
        for item in source.get("transactions") or ():
            trading_date = date.fromisoformat(str(item.get("date"))[:10])
            index = position.get(trading_date)
            symbol = str(item.get("symbol") or "")
            column = market.symbol_index.get(symbol)
            if index is None or column is None or index + delay >= len(dates):
                continue
            delayed_date = dates[index + delay]
            market_row = market.date_index.get(delayed_date)
            price = float(market.open[market_row, column]) if market_row is not None else float("nan")
            if not np.isfinite(price) or price <= 0:
                continue
            changed = dict(item)
            changed["date"] = delayed_date.isoformat()
            changed["price"] = price
            transactions.append(changed)
        current["transactions"] = transactions
        predictions = []
        for row in source.get("daily_predictions") or ():
            trading_date = date.fromisoformat(str(row.get("trade_date"))[:10])
            index = position.get(trading_date)
            if index is None or index + delay >= len(dates):
                continue
            delayed_date = dates[index + delay].isoformat()
            changed_row = dict(row)
            changed_row["trade_date"] = delayed_date
            changed_signals = []
            for signal in row.get("signals") or ():
                changed_signal = dict(signal)
                changed_signal["trade_date"] = delayed_date
                changed_signals.append(changed_signal)
            changed_row["signals"] = changed_signals
            predictions.append(changed_row)
        current["daily_predictions"] = predictions
        output[strategy] = current
    return output


def _drop_buy_lifecycles(
    sources: dict[str, dict[str, Any]], probability: float, seed: int
) -> dict[str, dict[str, Any]]:
    rng = random.Random(seed)
    output: dict[str, dict[str, Any]] = {}
    for strategy, source in sources.items():
        current = dict(source)
        dropped: dict[str, int] = defaultdict(int)
        transactions = []
        for item in source.get("transactions") or ():
            side = str(item.get("side") or "").upper()
            symbol = str(item.get("symbol") or "")
            quantity = int(item.get("quantity") or 0)
            if side == "BUY" and rng.random() < probability:
                dropped[symbol] += quantity
                continue
            if side == "SELL" and dropped[symbol] > 0:
                excluded = min(quantity, dropped[symbol])
                dropped[symbol] -= excluded
                quantity -= excluded
                if quantity <= 0:
                    continue
                changed = dict(item)
                changed["quantity"] = quantity
                transactions.append(changed)
            else:
                transactions.append(item)
        current["transactions"] = transactions
        output[strategy] = current
    return output


def _remove_symbols(
    sources: dict[str, dict[str, Any]], symbols: set[str]
) -> dict[str, dict[str, Any]]:
    output: dict[str, dict[str, Any]] = {}
    for strategy, source in sources.items():
        current = dict(source)
        current["transactions"] = [
            item for item in source.get("transactions") or ()
            if str(item.get("symbol") or "") not in symbols
        ]
        predictions = []
        for row in source.get("daily_predictions") or ():
            changed = dict(row)
            changed["signals"] = [
                signal for signal in row.get("signals") or ()
                if str(signal.get("symbol") or "") not in symbols
            ]
            predictions.append(changed)
        current["daily_predictions"] = predictions
        output[strategy] = current
    return output


def _rolling(equity_curve: list[dict[str, Any]], days: int) -> dict[str, Any]:
    equity = np.asarray([float(item["equity"]) for item in equity_curve], dtype=float)
    if equity.size <= days:
        return {}
    values = (equity[days:] / equity[:-days] - 1.0) * 100.0
    quantiles = np.quantile(values, (0, 0.05, 0.25, 0.5, 0.75, 0.95, 1.0))
    return {
        "window_trading_days": days,
        "observations": int(values.size),
        "positive_fraction_pct": round(float(np.mean(values > 0) * 100.0), 3),
        "loss_below_minus_10pct_fraction_pct": round(float(np.mean(values < -10) * 100.0), 3),
        "quantiles_pct": {
            label: round(float(value), 3)
            for label, value in zip(("min", "p05", "p25", "median", "p75", "p95", "max"), quantiles)
        },
    }


def _path_stability(
    equity_curve: list[dict[str, Any]], *, initial_cash: float
) -> dict[str, Any]:
    dates = [date.fromisoformat(str(item["date"])[:10]) for item in equity_curve]
    equity = np.asarray([float(item["equity"]) for item in equity_curve], dtype=float)
    month_ends: list[tuple[date, float]] = []
    quarter_ends: list[tuple[date, float]] = []
    for index, current in enumerate(dates):
        if index == len(dates) - 1 or dates[index + 1].strftime("%Y-%m") != current.strftime("%Y-%m"):
            month_ends.append((current, float(equity[index])))
        current_quarter = (current.year, (current.month - 1) // 3)
        next_quarter = (
            (dates[index + 1].year, (dates[index + 1].month - 1) // 3)
            if index < len(dates) - 1
            else None
        )
        if next_quarter != current_quarter:
            quarter_ends.append((current, float(equity[index])))

    def period_returns(points: list[tuple[date, float]]) -> list[dict[str, Any]]:
        previous = float(initial_cash)
        rows = []
        for current, value in points:
            result = (value / previous - 1.0) * 100.0 if previous > 0 else 0.0
            rows.append({"end_date": current.isoformat(), "return_pct": round(float(result), 4)})
            previous = value
        return rows

    months = period_returns(month_ends)
    quarters = period_returns(quarter_ends)
    peaks = np.maximum.accumulate(equity)
    underwater = equity < peaks - 1e-8
    longest = 0
    current_streak = 0
    current_start: date | None = None
    longest_start: date | None = None
    longest_end: date | None = None
    for index, below in enumerate(underwater):
        if below:
            if current_streak == 0:
                current_start = dates[index]
            current_streak += 1
            if current_streak > longest:
                longest = current_streak
                longest_start = current_start
                longest_end = dates[index]
        else:
            current_streak = 0
            current_start = None
    month_values = np.asarray([float(item["return_pct"]) for item in months], dtype=float)
    quarter_values = np.asarray([float(item["return_pct"]) for item in quarters], dtype=float)
    return {
        "calendar_months": len(months),
        "positive_month_fraction_pct": round(float(np.mean(month_values > 0) * 100.0), 3),
        "negative_month_fraction_pct": round(float(np.mean(month_values < 0) * 100.0), 3),
        "monthly_return_quantiles_pct": {
            key: round(float(value), 3)
            for key, value in zip(
                ("min", "p05", "p25", "median", "p75", "p95", "max"),
                np.quantile(month_values, (0, .05, .25, .5, .75, .95, 1)),
            )
        },
        "worst_months": sorted(months, key=lambda item: float(item["return_pct"]))[:10],
        "calendar_quarters": len(quarters),
        "positive_quarter_fraction_pct": round(float(np.mean(quarter_values > 0) * 100.0), 3),
        "longest_underwater_trading_days": int(longest),
        "longest_underwater_start": longest_start.isoformat() if longest_start else None,
        "longest_underwater_end": longest_end.isoformat() if longest_end else None,
        "currently_underwater": bool(underwater[-1]) if len(underwater) else False,
    }


def _max_drawdown(returns: np.ndarray) -> float:
    path = np.cumprod(1.0 + returns)
    peaks = np.maximum.accumulate(path)
    return float(np.max(1.0 - path / peaks) * 100.0)


def _block_bootstrap(
    equity_curve: list[dict[str, Any]], *, block_days: int = 20, simulations: int = 2000, seed: int = 20260814
) -> dict[str, Any]:
    equity = np.asarray([float(item["equity"]) for item in equity_curve], dtype=float)
    daily = equity[1:] / equity[:-1] - 1.0
    rng = np.random.default_rng(seed)
    n = daily.size
    terminal = np.empty(simulations)
    drawdowns = np.empty(simulations)
    for simulation in range(simulations):
        pieces = []
        while sum(len(piece) for piece in pieces) < n:
            start = int(rng.integers(0, max(1, n - block_days + 1)))
            pieces.append(daily[start : start + block_days])
        sampled = np.concatenate(pieces)[:n]
        terminal[simulation] = (np.prod(1.0 + sampled) - 1.0) * 100.0
        drawdowns[simulation] = _max_drawdown(sampled)
    return {
        "block_days": block_days,
        "simulations": simulations,
        "terminal_loss_probability_pct": round(float(np.mean(terminal < 0) * 100.0), 3),
        "terminal_return_quantiles_pct": {
            key: round(float(value), 3)
            for key, value in zip(("p01", "p05", "p25", "median", "p75", "p95", "p99"), np.quantile(terminal, (.01, .05, .25, .5, .75, .95, .99)))
        },
        "max_drawdown_quantiles_pct": {
            key: round(float(value), 3)
            for key, value in zip(("p50", "p75", "p90", "p95", "p99"), np.quantile(drawdowns, (.5, .75, .9, .95, .99)))
        },
    }


def _summary_distribution(items: list[dict[str, Any]]) -> dict[str, Any]:
    output = {"runs": len(items)}
    for key in ("total_return_pct", "win_rate_pct", "max_drawdown_pct", "profit_factor"):
        values = np.asarray([float(item[key]) for item in items])
        output[key] = {
            "min": round(float(np.min(values)), 3),
            "p10": round(float(np.quantile(values, .10)), 3),
            "median": round(float(np.median(values)), 3),
            "p90": round(float(np.quantile(values, .90)), 3),
            "max": round(float(np.max(values)), 3),
        }
    return output


def main() -> int:
    full_market, full_dates, full_sources, _full_weights, full_context = load_full_inputs()
    main_market, dates, main_sources, weights = load_main_inputs()
    state = _build_state_timeline(dates, main_sources, market=main_market)
    weights, _ = apply_general_guards(weights, state, 2, 1)
    weights, _ = apply_fade(
        Candidate("fast_fade", "fast_fade", 4.0, 0.50, -4.0, 1, "cash"), weights, state
    )
    sources, _ = optimized_sources(
        main_sources, full_sources, dates, state, full_context["state"],
        full_offset=len(full_dates) - len(dates), min_date="2018-01-01",
    )
    normal_index = _indices(dates, date(2018, 1, 1), dates[-1])
    run_dates = tuple(dates[i] for i in normal_index)
    run_weights = weights[normal_index]
    payload: dict[str, Any] = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "period": {"start": run_dates[0].isoformat(), "end": run_dates[-1].isoformat()},
        "baseline_configuration": {
            "initial_cash": INITIAL_CASH, "max_positions": MAX_POSITIONS,
            "switch_mode": "strict", "new_board_risk_cap_pct": RISK_CAP,
            "new_board_max_allocation_pct": ALLOCATION_CAP,
        },
        "tests": {},
    }
    print("Baseline", flush=True)
    baseline = _run(market=full_market, dates=run_dates, sources=sources, weights=run_weights)
    payload["baseline"] = _light(baseline)
    payload["tests"]["path_stability"] = _path_stability(
        baseline["equity_curve"], initial_cash=INITIAL_CASH
    )
    payload["tests"]["rolling_windows"] = {
        "six_months": _rolling(baseline["equity_curve"], 126),
        "twelve_months": _rolling(baseline["equity_curve"], 252),
        "twenty_four_months": _rolling(baseline["equity_curve"], 504),
    }
    payload["tests"]["block_bootstrap"] = _block_bootstrap(baseline["equity_curve"])

    print("Adverse slippage", flush=True)
    slippage = {}
    for bps in (5, 10, 20, 50):
        metric = _run(
            market=full_market, dates=run_dates, sources=sources, weights=run_weights,
            slippage_bps=bps,
        )
        slippage[str(bps)] = _light(metric)
        print(bps, metric["total_return_pct"], metric["profit_factor"], flush=True)
    payload["tests"]["adverse_slippage_bps_each_side"] = slippage

    print("Delayed execution", flush=True)
    delay_results = {}
    for delay in (1, 2):
        changed = _delay_sources(sources, full_market, dates, delay)
        metric = _run(market=full_market, dates=run_dates, sources=changed, weights=run_weights)
        delay_results[str(delay)] = _light(metric)
        print(delay, metric["total_return_pct"], metric["profit_factor"], flush=True)
    payload["tests"]["signal_execution_delay_trading_days"] = delay_results

    print("Random missing buys", flush=True)
    missing = {}
    for probability in (.05, .10, .20):
        runs = []
        for seed in range(10):
            changed = _drop_buy_lifecycles(sources, probability, 8100 + seed)
            runs.append(_light(_run(market=full_market, dates=run_dates, sources=changed, weights=run_weights)))
        missing[str(probability)] = {"distribution": _summary_distribution(runs), "runs": runs}
        print(probability, missing[str(probability)]["distribution"]["total_return_pct"], flush=True)
    payload["tests"]["random_missing_buy_lifecycles"] = missing

    print("Winner concentration", flush=True)
    pnl_by_symbol: dict[str, float] = defaultdict(float)
    pnl_by_strategy: dict[str, float] = defaultdict(float)
    for item in baseline["transaction_details"]:
        if item.get("side") == "SELL":
            pnl = float(item.get("realized_pnl") or 0.0)
            pnl_by_symbol[str(item.get("symbol") or "")] += pnl
            pnl_by_strategy[str(item.get("strategy") or "")] += pnl
    winners = sorted(pnl_by_symbol.items(), key=lambda item: item[1], reverse=True)
    positive_total = sum(max(0.0, value) for value in pnl_by_symbol.values())
    concentration = {
        "positive_realized_pnl": round(positive_total, 2),
        "top_symbols": [{"symbol": symbol, "realized_pnl": round(value, 2)} for symbol, value in winners[:20]],
        "top1_positive_profit_share_pct": round(sum(max(0, v) for _, v in winners[:1]) / positive_total * 100, 3),
        "top5_positive_profit_share_pct": round(sum(max(0, v) for _, v in winners[:5]) / positive_total * 100, 3),
        "top10_positive_profit_share_pct": round(sum(max(0, v) for _, v in winners[:10]) / positive_total * 100, 3),
        "realized_pnl_by_strategy": {key: round(value, 2) for key, value in pnl_by_strategy.items()},
        "remove_top_winners": {},
    }
    for count in (1, 3, 5, 10):
        removed = {symbol for symbol, _ in winners[:count]}
        changed = _remove_symbols(sources, removed)
        concentration["remove_top_winners"][str(count)] = _light(
            _run(market=full_market, dates=run_dates, sources=changed, weights=run_weights)
        )
    payload["tests"]["winner_concentration"] = concentration

    print("Parameter neighborhood", flush=True)
    parameter_rules = {
        "breakeven_0.95": replace(FINAL_RULE, name="breakeven_0.95", breakeven_r=.95),
        "breakeven_1.00": replace(FINAL_RULE, name="breakeven_1.00", breakeven_r=1.0),
        "breakeven_1.25": replace(FINAL_RULE, name="breakeven_1.25", breakeven_r=1.25),
        "breakeven_1.35": replace(FINAL_RULE, name="breakeven_1.35", breakeven_r=1.35),
        "max_chase_2.5": replace(FINAL_RULE, name="max_chase_2.5", max_chase_pct=2.5),
        "max_chase_3.5": replace(FINAL_RULE, name="max_chase_3.5", max_chase_pct=3.5),
        "hot_return5_22": replace(FINAL_RULE, name="hot_return5_22", hot_return5_pct=22.0),
        "hot_return5_26": replace(FINAL_RULE, name="hot_return5_26", hot_return5_pct=26.0),
        "warm_return5_18": replace(FINAL_RULE, name="warm_return5_18", warm_return5_pct=18.0),
        "warm_return5_22": replace(FINAL_RULE, name="warm_return5_22", warm_return5_pct=22.0),
    }
    neighborhood = {}
    for name, rule in parameter_rules.items():
        neighborhood[name] = _light(
            _run(market=full_market, dates=run_dates, sources=sources, weights=run_weights, rule=rule)
        )
    payload["tests"]["parameter_neighborhood"] = neighborhood

    print("Position and switch mode", flush=True)
    structure = {}
    for positions in (16, 17, 19, 20):
        structure[f"positions_{positions}"] = _light(
            _run(
                market=full_market, dates=run_dates, sources=sources, weights=run_weights,
                max_positions=positions,
            )
        )
    structure["controlled_switch"] = _light(
        _run(market=full_market, dates=run_dates, sources=sources, weights=run_weights, mode="controlled")
    )
    payload["tests"]["portfolio_structure"] = structure

    payload["checksums"] = {
        "source_transaction_sha256": hashlib.sha256(
            json.dumps(
                {key: value.get("transactions") or [] for key, value in sources.items()},
                ensure_ascii=False, sort_keys=True,
            ).encode("utf-8")
        ).hexdigest(),
        "weights_sha256": hashlib.sha256(np.asarray(run_weights, dtype=np.float64).tobytes()).hexdigest(),
    }
    payload["generated_at"] = datetime.now().isoformat(timespec="seconds")
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print("Result", OUTPUT)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
