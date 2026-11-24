from __future__ import annotations

import json
import sys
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
from backtest_total_trend_exit_2018_2026 import KEYS, load_inputs as load_main_inputs  # noqa: E402
from optimize_recent_full_board_overlay import (  # noqa: E402
    augment_strategy,
    evaluate,
)
from optimize_recent_priority_route_overlays import Candidate as FadeCandidate  # noqa: E402
from optimize_recent_priority_route_overlays import apply as apply_fade  # noqa: E402
from run_full_a_share_strict_controlled_validation import load_inputs as load_full_inputs  # noqa: E402
from validate_dual_confirmation_general_repair import apply as apply_general_guards  # noqa: E402


OUTPUT = ROOT / "reports" / "cross_board_confirmation_overlay_search.json"


@dataclass(frozen=True)
class Candidate:
    name: str
    family: str
    threshold: float = 0.0
    confirmation_days: int = 1
    fallback: str = "cash"


def _route(row: np.ndarray) -> str:
    current = np.flatnonzero(row > 1e-9)
    return KEYS[int(current[0])] if len(current) else "cash"


def _vector(strategy: str, source: np.ndarray) -> np.ndarray:
    result = np.zeros_like(source)
    if strategy != "cash":
        result[KEYS.index(strategy)] = float(source.sum()) or 1.0
    return result


def apply_candidate(
    candidate: Candidate,
    *,
    guarded_weights: np.ndarray,
    base_weights: np.ndarray,
    main_state: Any,
    full_state: Any,
    full_offset: int,
) -> tuple[np.ndarray, dict[str, Any]]:
    if candidate.family == "none":
        return np.array(base_weights, copy=True), {"active_days": 0, "days_by_year": {}}
    output = np.array(base_weights, copy=True)
    prior_route: str | None = None
    pending = False
    pending_days = 0
    active = False
    active_days = 0
    days_by_year: dict[int, int] = {}

    for index in range(len(output)):
        guarded_route = _route(guarded_weights[index])
        base_route = _route(base_weights[index])
        if guarded_route != prior_route:
            pending = False
            pending_days = 0
            active = False
            prior_route = guarded_route
        cutoff = max(0, index - 1)
        main_breadth = float(main_state.breadth[cutoff])
        full_breadth = float(full_state.breadth[full_offset + cutoff])
        delta = full_breadth - main_breadth
        raw = False
        if np.isfinite(delta):
            if candidate.family == "fast_rescue":
                raw = guarded_route == "fast" and base_route == "cash" and delta >= candidate.threshold
            elif candidate.family == "fast_block":
                raw = base_route == "fast" and delta <= candidate.threshold
            elif candidate.family == "trend_block":
                raw = base_route == "trend" and delta <= candidate.threshold
            elif candidate.family == "small_block":
                raw = base_route == "small" and delta <= candidate.threshold
            elif candidate.family == "crowd_block":
                raw = base_route == "crowd" and delta <= candidate.threshold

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
            if candidate.family == "fast_rescue":
                output[index] = _vector("fast", output[index])
            else:
                output[index] = _vector(candidate.fallback, output[index])
            active_days += 1
            year = main_state.dates[index].year
            days_by_year[year] = days_by_year.get(year, 0) + 1
    return output, {"active_days": active_days, "days_by_year": days_by_year}


def _allowed_new_board_dates(
    dates: tuple[date, ...], main_state: Any, full_state: Any, offset: int
) -> set[str]:
    allowed: set[str] = set()
    for index in range(1, len(dates)):
        main = float(main_state.breadth[index - 1])
        full = float(full_state.breadth[offset + index - 1])
        if np.isfinite(main) and np.isfinite(full) and main >= 0.30 and full - main >= 0.0:
            allowed.add(dates[index].isoformat())
    return allowed


def _metric_tuple(metric: dict[str, Any]) -> tuple[float, float, float, float]:
    return (
        float(metric["total_return_pct"]),
        float(metric["win_rate_pct"]),
        float(metric["max_drawdown_pct"]),
        float(metric["profit_factor"]),
    )


def main() -> int:
    full_market, full_dates, full_sources, _full_weights, full_context = load_full_inputs()
    main_market, dates, main_sources, original_weights = load_main_inputs()
    main_state = _build_state_timeline(dates, main_sources, market=main_market)
    guarded_weights, _ = apply_general_guards(original_weights, main_state, 2, 1)
    base_weights, _ = apply_fade(
        FadeCandidate("fast_fade", "fast_fade", 4.0, 0.50, -4.0, 1, "cash"),
        guarded_weights,
        main_state,
    )
    full_state = full_context["state"]
    offset = len(full_dates) - len(dates)
    allowed = _allowed_new_board_dates(dates, main_state, full_state, offset)
    optimized_full_sources = dict(main_sources)
    optimized_full_sources["trend"] = augment_strategy(
        main_sources["trend"],
        full_sources["trend"],
        {"chinext", "star"},
        0.25,
        allowed,
    )

    candidates = [Candidate("baseline", "none")]
    for threshold in (0.0, 0.01, 0.02, 0.03, 0.04):
        for days in (1, 2):
            candidates.append(Candidate(f"fast_rescue_d{int(threshold*100):02d}_c{days}", "fast_rescue", threshold, days))
    for family, thresholds, fallbacks in (
        ("fast_block", (-0.04, -0.02, 0.0), ("cash",)),
        ("trend_block", (-0.06, -0.04, -0.02), ("cash", "small")),
        ("small_block", (-0.06, -0.04, -0.02), ("cash", "trend")),
        ("crowd_block", (-0.06, -0.04, -0.02), ("cash", "trend")),
    ):
        for threshold in thresholds:
            for days in (1, 2):
                for fallback in fallbacks:
                    candidates.append(
                        Candidate(
                            f"{family}_d{int(threshold*100):+03d}_c{days}_{fallback}",
                            family,
                            threshold,
                            days,
                            fallback,
                        )
                    )

    windows = (
        ("train", date(2018, 1, 1), date(2025, 9, 30)),
        ("development", date(2024, 10, 10), date(2025, 9, 30)),
    )
    results: dict[str, Any] = {}
    for number, candidate in enumerate(candidates, 1):
        weights, activation = apply_candidate(
            candidate,
            guarded_weights=guarded_weights,
            base_weights=base_weights,
            main_state=main_state,
            full_state=full_state,
            full_offset=offset,
        )
        metrics: dict[str, Any] = {}
        for window, start, end in windows:
            metrics[f"main_{window}"] = evaluate(
                market=main_market, dates=dates, sources=main_sources, weights=weights,
                start=start, end=end, mode="strict",
            )
            metrics[f"all_{window}"] = evaluate(
                market=full_market, dates=dates, sources=optimized_full_sources, weights=weights,
                start=start, end=end, mode="strict",
            )
        results[candidate.name] = {
            "candidate": asdict(candidate), "activation": activation, "metrics": metrics,
        }
        print(
            f"[{number:02d}/{len(candidates)}] {candidate.name}: "
            f"main train {_metric_tuple(metrics['main_train'])} dev {_metric_tuple(metrics['main_development'])}; "
            f"all train {_metric_tuple(metrics['all_train'])} dev {_metric_tuple(metrics['all_development'])}",
            flush=True,
        )

    base = results["baseline"]["metrics"]
    qualified: list[tuple[float, float, float, float, str]] = []
    for name, item in results.items():
        if name == "baseline":
            continue
        m = item["metrics"]
        # Select only on training/development. Holdout remains untouched below.
        if (
            m["main_train"]["total_return_pct"] >= base["main_train"]["total_return_pct"] - 2.0
            and m["main_train"]["win_rate_pct"] >= base["main_train"]["win_rate_pct"] - 0.35
            and m["all_train"]["total_return_pct"] >= base["all_train"]["total_return_pct"] - 2.0
            and m["all_train"]["win_rate_pct"] >= base["all_train"]["win_rate_pct"] - 0.35
            and m["main_development"]["total_return_pct"] >= base["main_development"]["total_return_pct"]
            and m["all_development"]["total_return_pct"] >= base["all_development"]["total_return_pct"]
        ):
            qualified.append((
                m["all_development"]["total_return_pct"],
                m["main_development"]["total_return_pct"],
                m["all_train"]["win_rate_pct"],
                -m["all_train"]["max_drawdown_pct"],
                name,
            ))
    qualified.sort(reverse=True)
    finalists = [row[-1] for row in qualified[:3]]
    print("Finalists selected without holdout:", finalists, flush=True)

    for name in ["baseline", *finalists]:
        item = results[name]
        candidate = Candidate(**item["candidate"])
        weights, _ = apply_candidate(
            candidate,
            guarded_weights=guarded_weights,
            base_weights=base_weights,
            main_state=main_state,
            full_state=full_state,
            full_offset=offset,
        )
        for universe, market, sources in (
            ("main", main_market, main_sources),
            ("all", full_market, optimized_full_sources),
        ):
            for window, start, end in (
                ("holdout", date(2025, 10, 1), dates[-1]),
                ("focus", date(2024, 10, 10), dates[-1]),
                ("normal", date(2018, 1, 1), dates[-1]),
                ("stress", date(2013, 1, 1), date(2017, 12, 31)),
            ):
                if window == "stress":
                    continue
                for mode in (("strict", "controlled") if window in {"focus", "normal"} else ("strict",)):
                    key = f"{universe}_{window}_{mode}"
                    item["metrics"][key] = evaluate(
                        market=market, dates=dates, sources=sources, weights=weights,
                        start=start, end=end, mode=mode,
                    )
                    print(name, key, _metric_tuple(item["metrics"][key]), flush=True)

    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "method": {
            "signal": "T-1 full-market breadth minus T-1 main-board breadth",
            "selection_uses_holdout": False,
            "selection_windows": ["2018-01-01..2025-09-30", "2024-10-10..2025-09-30"],
            "holdout": "2025-10-01..latest",
            "priority": ["return", "win_rate", "drawdown", "profit_factor"],
        },
        "finalists": finalists,
        "results": results,
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print("Result:", OUTPUT)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
