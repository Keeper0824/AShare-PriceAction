from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import date, datetime
from itertools import product
from pathlib import Path
from typing import Any

import numpy as np

from backtest_total_trend_exit_2018_2026 import (
    KEYS,
    _build_state_timeline,
    load_inputs,
    run_variant,
)
from optimize_portfolio_stability_2018_2026 import CURRENT_RULE, stability_metrics
from validate_dual_confirmation_general_repair import apply as apply_general_guards


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "reports" / "recent_priority_route_overlay_search.json"
RECENT_START = date(2024, 10, 10)
RECENT_HOLDOUT_START = date(2025, 10, 1)


@dataclass(frozen=True)
class Candidate:
    name: str
    family: str
    return20: float
    breadth: float
    small_edge: float
    confirmation_days: int
    fallback: str


def candidates() -> list[Candidate]:
    output = [Candidate("baseline", "none", 0.0, 0.0, 0.0, 1, "cash")]
    for ret20, breadth, edge, confirmation, fallback in product(
        (0.0, -1.0, -3.0),
        (0.30, 0.40),
        (-4.0, -6.0),
        (1, 2),
        ("cash", "trend"),
    ):
        output.append(
            Candidate(
                f"small_weak_r{ret20:g}_b{breadth:g}_e{edge:g}_c{confirmation}_{fallback}",
                "small_weak",
                ret20,
                breadth,
                edge,
                confirmation,
                fallback,
            )
        )
    for ret20, breadth, edge, confirmation, fallback in product(
        (4.0, 6.0),
        (0.40, 0.50),
        (-2.0, -4.0),
        (1, 2),
        ("cash", "trend"),
    ):
        output.append(
            Candidate(
                f"fast_fade_r{ret20:g}_b{breadth:g}_e{edge:g}_c{confirmation}_{fallback}",
                "fast_fade",
                ret20,
                breadth,
                edge,
                confirmation,
                fallback,
            )
        )
    for ret20, breadth, edge, confirmation in product(
        (0.0, -1.0, -2.0),
        (0.45, 0.50, 0.55),
        (2.0, 4.0),
        (1, 2),
    ):
        output.append(
            Candidate(
                f"trend_small_r{ret20:g}_b{breadth:g}_e{edge:g}_c{confirmation}",
                "trend_to_small",
                ret20,
                breadth,
                edge,
                confirmation,
                "small",
            )
        )
    return output


def vector(strategy: str, source: np.ndarray) -> np.ndarray:
    output = np.zeros_like(source)
    if strategy != "cash":
        output[KEYS.index(strategy)] = float(source.sum()) or 1.0
    return output


def apply(candidate: Candidate, weights: np.ndarray, state) -> tuple[np.ndarray, dict[str, Any]]:
    if candidate.family == "none":
        return np.array(weights, copy=True), {"active_days": 0, "days_by_year": {}}
    output = np.array(weights, copy=True)
    prior_route: str | None = None
    active = False
    pending = False
    pending_days = 0
    active_days = 0
    years: dict[int, int] = {}
    for index in range(len(output)):
        current = np.flatnonzero(weights[index] > 1e-9)
        route = KEYS[int(current[0])] if len(current) else "cash"
        if route != prior_route:
            active = False
            pending = False
            pending_days = 0
            prior_route = route
        cutoff = max(0, index - 1)
        ret20 = float(state.a500_return20[cutoff])
        breadth = float(state.breadth[cutoff])
        edge = float(state.small_edge_pct[cutoff])
        raw = False
        if candidate.family == "small_weak" and route == "small":
            raw = ret20 <= candidate.return20 and breadth <= candidate.breadth and edge <= candidate.small_edge
        elif candidate.family == "fast_fade" and route == "fast":
            raw = ret20 >= candidate.return20 and breadth <= candidate.breadth and edge <= candidate.small_edge
        elif candidate.family == "trend_to_small" and route == "trend" and bool(state.range_market[cutoff]):
            raw = ret20 <= candidate.return20 and breadth <= candidate.breadth and edge >= candidate.small_edge

        required = candidate.confirmation_days if raw else 1
        if raw == active:
            pending = False
            pending_days = 0
        elif pending == raw and pending_days:
            pending_days += 1
        else:
            pending = raw
            pending_days = 1
        if pending_days >= required:
            active = raw
            pending = False
            pending_days = 0
        if active:
            output[index] = vector(candidate.fallback, output[index])
            active_days += 1
            year = state.dates[index].year
            years[year] = years.get(year, 0) + 1
    return output, {"active_days": active_days, "days_by_year": years}


def recent_trade_metrics(replay: dict[str, Any], start: date) -> dict[str, Any]:
    sells = [
        float(item.get("realized_pnl") or 0.0)
        for item in replay.get("transaction_details", [])
        if item.get("side") == "SELL" and date.fromisoformat(str(item["date"])[:10]) >= start
    ]
    gross_profit = sum(value for value in sells if value > 0)
    gross_loss = -sum(value for value in sells if value < 0)
    return {
        "sell_batches": len(sells),
        "win_rate_pct": round(sum(value > 0 for value in sells) / len(sells) * 100.0, 3) if sells else 0.0,
        "profit_factor": round(gross_profit / gross_loss, 4) if gross_loss > 0 else 0.0,
        "realized_pnl": round(sum(sells), 2),
    }


def summary(replay: dict[str, Any]) -> dict[str, Any]:
    return {
        key: replay[key]
        for key in (
            "total_return_pct",
            "max_drawdown_pct",
            "realized_exit_win_rate_pct",
            "realized_profit_factor",
        )
    }


def main() -> int:
    market, dates, sources, original_weights = load_inputs()
    state = _build_state_timeline(dates, sources, market=market)
    base_weights, _ = apply_general_guards(original_weights, state, 2, 1)
    recent_idx = np.asarray([i for i, value in enumerate(dates) if value >= RECENT_START], dtype=int)
    recent_dates = tuple(dates[i] for i in recent_idx)
    results = []
    all_candidates = candidates()
    for number, candidate in enumerate(all_candidates, 1):
        weights, activation = apply(candidate, base_weights, state)
        full = run_variant(
            CURRENT_RULE,
            market=market,
            dates=dates,
            source_results=sources,
            weights=weights,
            max_positions=18,
        )
        recent = run_variant(
            CURRENT_RULE,
            market=market,
            dates=recent_dates,
            source_results=sources,
            weights=weights[recent_idx],
            max_positions=18,
        )
        item = {
            "candidate": asdict(candidate),
            "activation": activation,
            "full": summary(full),
            "recent_continuous": stability_metrics(full["equity_curve"], start=RECENT_START),
            "recent_continuous_trades": recent_trade_metrics(full, RECENT_START),
            "recent_development": stability_metrics(full["equity_curve"], start=RECENT_START, end=date(2025, 9, 30)),
            "recent_holdout": stability_metrics(full["equity_curve"], start=RECENT_HOLDOUT_START),
            "recent_from_cash": summary(recent),
        }
        results.append(item)
        print(
            f"[{number}/{len(all_candidates)}] {candidate.name}",
            item["full"]["total_return_pct"],
            item["full"]["realized_exit_win_rate_pct"],
            item["recent_continuous"]["return_pct"],
            item["recent_from_cash"]["total_return_pct"],
            flush=True,
        )
    OUTPUT.write_text(
        json.dumps(
            {
                "generated_at": datetime.now().isoformat(timespec="seconds"),
                "recent_start": RECENT_START.isoformat(),
                "holdout_start": RECENT_HOLDOUT_START.isoformat(),
                "tested_count": len(results),
                "results": results,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
