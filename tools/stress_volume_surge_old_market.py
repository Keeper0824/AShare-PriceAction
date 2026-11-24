from __future__ import annotations

import json
import sys
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
RESTORE = ROOT / "cache" / "backtest_restore_tmp"
for item in (ROOT, ROOT / "tools", RESTORE):
    if str(item) not in sys.path:
        sys.path.insert(0, str(item))

from attribute_old_market_losses_2013_2017 import load_old  # noqa: E402
from audit_dynamic_router_transaction_replay import _prepared_events  # noqa: E402
from backtest_total_trend_exit_2018_2026 import run_variant  # noqa: E402
from optimize_activity_position_tilts import TARGETS, ActivityFeatures  # noqa: E402
from optimize_recent_full_board_overlay import FINAL_RULE  # noqa: E402
from optimize_recent_priority_route_overlays import Candidate, apply as apply_fade  # noqa: E402
from research_return_expansion_all_directions import PeerStrengthFeatures  # noqa: E402
from research_volume_surge_selection_overlay import VolumeSpec, VolumeSurgeFeatures  # noqa: E402
from validate_dual_confirmation_general_repair import apply as apply_general_guards  # noqa: E402
from validate_joint_return_expansion import WINNER, build_callback  # noqa: E402


OUTPUT = ROOT / "reports" / "volume_surge_old_market_stress.json"
REPORT = ROOT / "docs" / "倍量异动旧市场压力测试_2026-08-20.md"


def compact(result: dict[str, Any]) -> dict[str, Any]:
    return {
        "total_return_pct": result["total_return_pct"],
        "win_rate_pct": result["realized_exit_win_rate_pct"],
        "max_drawdown_pct": result["max_drawdown_pct"],
        "profit_factor": result["realized_profit_factor"],
        "average_exposure_pct": result["average_exposure_pct"],
        "transactions": result["transactions"],
        "year_breakdown": result["year_breakdown"],
    }


def main() -> int:
    market, all_dates, sources, state, _timeline, weights = load_old()
    weights, _ = apply_general_guards(weights, state, 2, 1)
    weights, _ = apply_fade(
        Candidate("fast_fade", "fast_fade", 4.0, 0.50, -4.0, 1, "cash"), weights, state
    )
    dates = tuple(current for current in all_dates if date(2013, 1, 1) <= current <= date(2017, 12, 31))
    start = all_dates.index(dates[0])
    stop = all_dates.index(dates[-1]) + 1
    weights = weights[start:stop]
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

    class StateSlice:
        pass

    sliced = StateSlice()
    sliced.bull_current = state.bull_current[start:stop]
    sliced.bull_breadth = state.bull_breadth[start:stop]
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
        state=sliced,
        date_index=date_index,
        density=density,
        hot_mode="no_heat",
    )
    volume = VolumeSurgeFeatures(market, dates)
    spec = VolumeSpec(20, 7, 1.75, 1, "inclusive")

    def candidate_fraction(
        strategy: str,
        trading_date: date,
        symbol: str,
        source_fraction: float,
    ) -> float:
        base = base_fraction(strategy, trading_date, symbol, source_fraction)
        if strategy not in {"trend", "small"}:
            return base
        active, _maximum, _count, _valid = volume.values(spec, trading_date, symbol)
        return min(1.0, base * 1.75) if active else base

    rows = []
    for label, fraction in (("当前基准", base_fraction), ("倍量候选", candidate_fraction)):
        for capital in (50_000.0, 500_000.0):
            result = run_variant(
                FINAL_RULE,
                market=market,
                dates=dates,
                source_results=sources,
                weights=weights,
                max_positions=18,
                switch_mode="strict",
                initial_cash=capital,
                entry_fraction=fraction,
                max_position_fraction=0.20,
            )
            metric = compact(result)
            rows.append({"variant": label, "capital": capital, "metrics": metric})
            print(
                f"{label} {capital/10000:g}万：{metric['total_return_pct']:+.2f}% "
                f"DD{metric['max_drawdown_pct']:.2f}% PF{metric['profit_factor']:.3f}",
                flush=True,
            )
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "period": [dates[0].isoformat(), dates[-1].isoformat()],
        "role": "pressure test only; never used for parameter selection",
        "candidate": {
            "baseline_days": 20,
            "recent_days": 7,
            "multiple": 1.75,
            "minimum_days": 1,
            "size_multiplier": 1.75,
            "targets": ["trend", "small"],
        },
        "results": rows,
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = [
        "# 倍量异动旧市场压力测试",
        "",
        "2013至2017只作压力，不参与选参。",
        "",
        "|方案|资金|收益|胜率|回撤|PF|平均仓位|",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for item in rows:
        metric = item["metrics"]
        lines.append(
            f"|{item['variant']}|{item['capital']/10000:g}万|{metric['total_return_pct']:+.2f}%|"
            f"{metric['win_rate_pct']:.2f}%|{metric['max_drawdown_pct']:.2f}%|"
            f"{metric['profit_factor']:.3f}|{metric['average_exposure_pct']:.2f}%|"
        )
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(OUTPUT)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
