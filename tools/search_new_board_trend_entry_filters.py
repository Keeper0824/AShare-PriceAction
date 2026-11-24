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
from optimize_recent_full_board_overlay import augment_strategy, board, evaluate  # noqa: E402
from optimize_recent_priority_route_overlays import Candidate as FadeCandidate  # noqa: E402
from optimize_recent_priority_route_overlays import apply as apply_fade  # noqa: E402
from run_full_a_share_strict_controlled_validation import load_inputs as load_full_inputs  # noqa: E402
from validate_dual_confirmation_general_repair import apply as apply_general_guards  # noqa: E402


OUTPUT = ROOT / "reports" / "new_board_trend_entry_filter_search.json"


@dataclass(frozen=True)
class EntryFilter:
    name: str
    pct_change_max: float | None = None
    volume_ratio_max: float | None = None
    strict_score_min: float | None = None
    quality_min: float | None = None


def _passes(item: dict[str, Any], rule: EntryFilter) -> bool:
    checks = (
        ("pct_change", rule.pct_change_max, lambda value, limit: value <= limit),
        ("volume_ratio_20", rule.volume_ratio_max, lambda value, limit: value <= limit),
        ("strict_trade_score", rule.strict_score_min, lambda value, limit: value >= limit),
        ("price_signal_quality", rule.quality_min, lambda value, limit: value >= limit),
    )
    for field, limit, operation in checks:
        if limit is None:
            continue
        value = item.get(field)
        if value is None or not np.isfinite(float(value)) or not operation(float(value), limit):
            return False
    return True


def filter_source(source: dict[str, Any], rule: EntryFilter) -> dict[str, Any]:
    if rule.name == "baseline":
        return source
    permitted_keys: set[tuple[str, str]] = set()
    predictions: list[dict[str, Any]] = []
    for row in source.get("daily_predictions") or ():
        trade_date = str(row.get("trade_date"))[:10]
        current = dict(row)
        signals = []
        for signal in row.get("signals") or ():
            symbol = str(signal.get("symbol") or "")
            if board(symbol) in {"chinext", "star"} and _passes(signal, rule):
                signals.append(signal)
                permitted_keys.add((trade_date, symbol))
            elif board(symbol) == "main":
                signals.append(signal)
        current["signals"] = signals
        predictions.append(current)

    transactions: list[dict[str, Any]] = []
    open_quantity: dict[str, int] = defaultdict(int)
    for item in source.get("transactions") or ():
        symbol = str(item.get("symbol") or "")
        if board(symbol) not in {"chinext", "star"}:
            transactions.append(item)
            continue
        side = str(item.get("side") or "").upper()
        quantity = int(item.get("quantity") or 0)
        trading_date = str(item.get("date") or "")[:10]
        if side == "BUY":
            if (trading_date, symbol) not in permitted_keys:
                continue
            transactions.append(item)
            open_quantity[symbol] += quantity
        elif side == "SELL" and open_quantity[symbol] > 0:
            sold = min(quantity, open_quantity[symbol])
            if sold <= 0:
                continue
            current = dict(item)
            current["quantity"] = sold
            transactions.append(current)
            open_quantity[symbol] -= sold
    result = dict(source)
    result["daily_predictions"] = predictions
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
    _main_market, dates, main_sources, weights = load_main_inputs()
    main_state = _build_state_timeline(dates, main_sources, market=_main_market)
    weights, _ = apply_general_guards(weights, main_state, 2, 1)
    weights, _ = apply_fade(
        FadeCandidate("fast_fade", "fast_fade", 4.0, 0.50, -4.0, 1, "cash"),
        weights,
        main_state,
    )
    offset = len(full_dates) - len(dates)
    allowed = allowed_dates(dates, main_state, context["state"], offset)

    candidates = [EntryFilter("baseline")]
    candidates.extend(EntryFilter(f"pct_max_{value:g}", pct_change_max=value) for value in (4, 6, 8, 10, 12, 15))
    candidates.extend(EntryFilter(f"volume_max_{value:g}", volume_ratio_max=value) for value in (1.5, 2, 2.5, 3, 4, 6))
    candidates.extend(EntryFilter(f"strict_min_{value:g}", strict_score_min=value) for value in (75, 80, 85, 90))
    candidates.extend(EntryFilter(f"quality_min_{value:g}", quality_min=value) for value in (80, 85, 90))
    candidates.extend(
        (
            EntryFilter("pct6_volume2", pct_change_max=6, volume_ratio_max=2),
            EntryFilter("pct8_volume2", pct_change_max=8, volume_ratio_max=2),
            EntryFilter("pct10_volume2_5", pct_change_max=10, volume_ratio_max=2.5),
            EntryFilter("pct12_volume3", pct_change_max=12, volume_ratio_max=3),
            EntryFilter("pct8_strict80", pct_change_max=8, strict_score_min=80),
            EntryFilter("volume2_quality85", volume_ratio_max=2, quality_min=85),
        )
    )
    results: dict[str, Any] = {}
    for number, candidate in enumerate(candidates, 1):
        filtered = filter_source(full_sources["trend"], candidate)
        sources = dict(main_sources)
        sources["trend"] = augment_strategy(
            main_sources["trend"], filtered, {"chinext", "star"}, 0.25, allowed
        )
        metrics = {}
        for window, start, end in (
            ("train", date(2018, 1, 1), date(2025, 9, 30)),
            ("development", date(2024, 10, 10), date(2025, 9, 30)),
        ):
            metrics[window] = evaluate(
                market=full_market, dates=dates, sources=sources, weights=weights,
                start=start, end=end, mode="strict",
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
            metric["train"]["total_return_pct"] >= baseline["train"]["total_return_pct"] - 2.0
            and metric["train"]["win_rate_pct"] >= baseline["train"]["win_rate_pct"] - 0.25
            and metric["development"]["total_return_pct"] >= baseline["development"]["total_return_pct"]
            and metric["development"]["win_rate_pct"] >= baseline["development"]["win_rate_pct"] - 0.25
        ):
            qualified.append((
                metric["development"]["total_return_pct"],
                metric["train"]["total_return_pct"],
                metric["development"]["win_rate_pct"],
                -metric["development"]["max_drawdown_pct"],
                name,
            ))
    qualified.sort(reverse=True)
    finalists = [item[-1] for item in qualified[:3]]
    print("Finalists selected without holdout:", finalists, flush=True)
    for name in ["baseline", *finalists]:
        item = results[name]
        candidate = EntryFilter(**item["candidate"])
        filtered = filter_source(full_sources["trend"], candidate)
        sources = dict(main_sources)
        sources["trend"] = augment_strategy(
            main_sources["trend"], filtered, {"chinext", "star"}, 0.25, allowed
        )
        for window, start, end in (
            ("holdout", date(2025, 10, 1), dates[-1]),
            ("focus", date(2024, 10, 10), dates[-1]),
            ("normal", date(2018, 1, 1), dates[-1]),
        ):
            for mode in (("strict", "controlled") if window != "holdout" else ("strict",)):
                key = f"{window}_{mode}"
                item["metrics"][key] = evaluate(
                    market=full_market, dates=dates, sources=sources, weights=weights,
                    start=start, end=end, mode=mode,
                )
                metric = item["metrics"][key]
                print(
                    name, key,
                    metric["total_return_pct"], metric["win_rate_pct"],
                    metric["max_drawdown_pct"], metric["profit_factor"],
                    flush=True,
                )
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "method": {
            "scope": "ChiNext/STAR additions to trend-pullback only",
            "selection_uses_holdout": False,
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
