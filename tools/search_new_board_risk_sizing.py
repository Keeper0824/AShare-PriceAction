from __future__ import annotations

import json
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass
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
from optimize_recent_full_board_overlay import FINAL_RULE, augment_strategy, board, compact, segment  # noqa: E402
from optimize_recent_priority_route_overlays import Candidate as FadeCandidate  # noqa: E402
from optimize_recent_priority_route_overlays import apply as apply_fade  # noqa: E402
from run_full_a_share_strict_controlled_validation import load_inputs as load_full_inputs  # noqa: E402
from validate_dual_confirmation_general_repair import apply as apply_general_guards  # noqa: E402


OUTPUT = ROOT / "reports" / "new_board_risk_sizing_search.json"
INITIAL_CASH = 500_000.0
NEW_BOARD_SCALE = 0.25


@dataclass(frozen=True)
class RiskRule:
    name: str
    risk_cap_pct: float | None = None
    stop_reference_pct: float | None = None
    atr_reference_pct: float | None = None
    maximum_stop_pct: float | None = None


def _signal_map(source: dict[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    return {
        (str(row.get("trade_date"))[:10], str(signal.get("symbol") or "")): signal
        for row in source.get("daily_predictions") or ()
        for signal in row.get("signals") or ()
    }


def risk_size_source(source: dict[str, Any], rule: RiskRule) -> dict[str, Any]:
    if rule.name == "baseline":
        return source
    signals = _signal_map(source)
    position_scale: dict[str, float] = {}
    transactions: list[dict[str, Any]] = []
    open_quantity: dict[str, int] = defaultdict(int)
    for item in source.get("transactions") or ():
        symbol = str(item.get("symbol") or "")
        if board(symbol) not in {"chinext", "star"}:
            transactions.append(item)
            continue
        side = str(item.get("side") or "").upper()
        quantity = int(item.get("quantity") or 0)
        if side == "BUY":
            signal = signals.get((str(item.get("date") or "")[:10], symbol), {})
            entry = float(signal.get("entry") or item.get("price") or 0.0)
            stop = float(signal.get("stop") or 0.0)
            atr = float(signal.get("atr14") or 0.0)
            if entry <= 0 or stop <= 0 or stop >= entry:
                # Missing risk data is not granted a new-board exception.
                continue
            stop_pct = (entry - stop) / entry * 100.0
            atr_pct = atr / entry * 100.0 if atr > 0 else float("nan")
            multiplier = 1.0
            if rule.maximum_stop_pct is not None and stop_pct > rule.maximum_stop_pct:
                multiplier = 0.0
            if rule.stop_reference_pct is not None:
                multiplier = min(multiplier, rule.stop_reference_pct / stop_pct)
            if rule.atr_reference_pct is not None:
                if not np.isfinite(atr_pct) or atr_pct <= 0:
                    multiplier = 0.0
                else:
                    multiplier = min(multiplier, rule.atr_reference_pct / atr_pct)
            if rule.risk_cap_pct is not None:
                final_full_risk = NEW_BOARD_SCALE * quantity * (entry - stop)
                risk_cap = INITIAL_CASH * rule.risk_cap_pct / 100.0
                if final_full_risk > 0:
                    multiplier = min(multiplier, risk_cap / final_full_risk)
            multiplier = max(0.0, min(1.0, multiplier))
            scaled_quantity = int(quantity * multiplier)
            if scaled_quantity <= 0:
                continue
            current = dict(item)
            current["quantity"] = scaled_quantity
            transactions.append(current)
            position_scale[symbol] = multiplier
            open_quantity[symbol] += scaled_quantity
        elif side == "SELL" and open_quantity[symbol] > 0:
            multiplier = position_scale.get(symbol, 0.0)
            scaled_quantity = min(open_quantity[symbol], int(quantity * multiplier))
            if scaled_quantity <= 0:
                continue
            current = dict(item)
            current["quantity"] = scaled_quantity
            transactions.append(current)
            open_quantity[symbol] -= scaled_quantity
            if open_quantity[symbol] <= 0:
                position_scale.pop(symbol, None)
    result = dict(source)
    result["transactions"] = transactions
    return result


def allowed_dates(dates: tuple[date, ...], main_state: Any, full_state: Any, offset: int) -> set[str]:
    output: set[str] = set()
    for index in range(1, len(dates)):
        main = float(main_state.breadth[index - 1])
        full = float(full_state.breadth[offset + index - 1])
        if np.isfinite(main) and np.isfinite(full) and main >= 0.30 and full - main >= 0.0:
            output.add(dates[index].isoformat())
    return output


def main() -> int:
    full_market, full_dates, full_sources, _full_weights, context = load_full_inputs()
    main_market, dates, main_sources, weights = load_main_inputs()
    main_state = _build_state_timeline(dates, main_sources, market=main_market)
    weights, _ = apply_general_guards(weights, main_state, 2, 1)
    weights, _ = apply_fade(
        FadeCandidate("fast_fade", "fast_fade", 4.0, 0.50, -4.0, 1, "cash"),
        weights,
        main_state,
    )
    offset = len(full_dates) - len(dates)
    permitted_dates = allowed_dates(dates, main_state, context["state"], offset)
    candidates = [RiskRule("baseline")]
    candidates.extend(
        RiskRule(f"risk_cap_{value:g}pct", risk_cap_pct=value)
        for value in (0.25, 0.30, 0.35, 0.40, 0.45, 0.50, 0.55, 0.60, 0.80, 1.0, 1.2)
    )
    candidates.extend(
        RiskRule(f"stop_reference_{value:g}pct", stop_reference_pct=value)
        for value in (6.0, 8.0, 10.0, 12.0)
    )
    candidates.extend(
        RiskRule(f"atr_reference_{value:g}pct", atr_reference_pct=value)
        for value in (3.0, 4.0, 5.0)
    )
    candidates.extend(
        RiskRule(f"maximum_stop_{value:g}pct", maximum_stop_pct=value)
        for value in (12.0, 15.0, 18.0)
    )
    candidates.extend(
        (
            RiskRule("live_sizing_025risk_375allocation", risk_cap_pct=0.25),
            RiskRule("risk_cap_0.8_stop_ref_10", risk_cap_pct=0.8, stop_reference_pct=10.0),
            RiskRule("risk_cap_1.0_stop_ref_10", risk_cap_pct=1.0, stop_reference_pct=10.0),
            RiskRule("risk_cap_0.8_atr_ref_4", risk_cap_pct=0.8, atr_reference_pct=4.0),
        )
    )
    results: dict[str, Any] = {}

    def replay_metric(
        *, sources: dict[str, dict[str, Any]], start: date, end: date,
        mode: str, risk_cap_pct: float | None,
        maximum_allocation_pct: float | None = None,
    ) -> dict[str, Any]:
        run_dates, run_weights = segment(dates, weights, start, end)
        replay = run_variant(
            FINAL_RULE, market=full_market, dates=run_dates,
            source_results=sources, weights=run_weights, max_positions=18,
            switch_mode=mode, initial_cash=INITIAL_CASH,
            new_board_risk_cap_pct=risk_cap_pct,
            new_board_max_allocation_pct=maximum_allocation_pct,
        )
        metric = compact(replay)
        metric["risk_reduced_orders"] = replay.get("trend_new_board_risk_reduced", 0)
        metric["risk_skipped_orders"] = replay.get("trend_new_board_risk_skipped", 0)
        return metric

    for number, candidate in enumerate(candidates, 1):
        risk_sized = risk_size_source(full_sources["trend"], candidate)
        sources = dict(main_sources)
        sources["trend"] = augment_strategy(
            main_sources["trend"],
            risk_sized,
            {"chinext", "star"},
            NEW_BOARD_SCALE,
            permitted_dates,
        )
        metrics: dict[str, Any] = {}
        for window, start, end in (
            ("train", date(2018, 1, 1), date(2025, 9, 30)),
            ("development", date(2024, 10, 10), date(2025, 9, 30)),
        ):
            metrics[window] = replay_metric(
                sources=sources, start=start, end=end, mode="strict",
                risk_cap_pct=candidate.risk_cap_pct,
                maximum_allocation_pct=(3.75 if candidate.name == "live_sizing_025risk_375allocation" else None),
            )
        results[candidate.name] = {"candidate": asdict(candidate), "metrics": metrics}
        print(
            f"[{number:02d}/{len(candidates)}] {candidate.name}: "
            f"train {metrics['train']['total_return_pct']:+.2f}/{metrics['train']['win_rate_pct']:.2f}/"
            f"DD{metrics['train']['max_drawdown_pct']:.2f}/PF{metrics['train']['profit_factor']:.3f}; "
            f"dev {metrics['development']['total_return_pct']:+.2f}/{metrics['development']['win_rate_pct']:.2f}/"
            f"DD{metrics['development']['max_drawdown_pct']:.2f}/PF{metrics['development']['profit_factor']:.3f}",
            flush=True,
        )

    baseline = results["baseline"]["metrics"]
    qualified = []
    for name, item in results.items():
        if name == "baseline":
            continue
        metric = item["metrics"]
        if (
            metric["train"]["total_return_pct"] >= baseline["train"]["total_return_pct"] - 1.0
            and metric["train"]["win_rate_pct"] >= baseline["train"]["win_rate_pct"] - 0.20
            and metric["development"]["total_return_pct"] >= baseline["development"]["total_return_pct"]
            and metric["development"]["win_rate_pct"] >= baseline["development"]["win_rate_pct"] - 0.20
            and metric["development"]["max_drawdown_pct"] <= baseline["development"]["max_drawdown_pct"] + 0.05
        ):
            qualified.append(
                (
                    metric["development"]["total_return_pct"],
                    metric["train"]["total_return_pct"],
                    metric["development"]["win_rate_pct"],
                    -metric["development"]["max_drawdown_pct"],
                    name,
                )
            )
    qualified.sort(reverse=True)
    finalists = [item[-1] for item in qualified[:3]]
    print("Finalists selected without holdout:", finalists, flush=True)
    for name in ["baseline", *finalists]:
        item = results[name]
        candidate = RiskRule(**item["candidate"])
        risk_sized = risk_size_source(full_sources["trend"], candidate)
        sources = dict(main_sources)
        sources["trend"] = augment_strategy(
            main_sources["trend"], risk_sized, {"chinext", "star"},
            NEW_BOARD_SCALE, permitted_dates,
        )
        for window, start, end in (
            ("holdout", date(2025, 10, 1), dates[-1]),
            ("focus", date(2024, 10, 10), dates[-1]),
            ("normal", date(2018, 1, 1), dates[-1]),
        ):
            for mode in (("strict", "controlled") if window != "holdout" else ("strict",)):
                key = f"{window}_{mode}"
                item["metrics"][key] = replay_metric(
                    sources=sources, start=start, end=end, mode=mode,
                    risk_cap_pct=candidate.risk_cap_pct,
                    maximum_allocation_pct=(3.75 if candidate.name == "live_sizing_025risk_375allocation" else None),
                )
                metric = item["metrics"][key]
                print(
                    name, key, metric["total_return_pct"], metric["win_rate_pct"],
                    metric["max_drawdown_pct"], metric["profit_factor"], flush=True,
                )
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "method": {
            "scope": "ChiNext/STAR trend-pullback positions only",
            "selection_uses_holdout": False,
            "risk_basis": "T-1 signal entry minus stop; no future data",
            "holdout": "2025-10-01..latest",
        },
        "finalists": finalists,
        "results": results,
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print("Result:", OUTPUT)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
