from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

import numpy as np

from backtest_total_trend_exit_2018_2026 import ExitRule, build_market_timeline, load_inputs, run_variant


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "reports" / "portfolio_stability_optimization_2018_2026.json"
TRAIN_END = date(2025, 9, 30)
RECENT_TEST_START = date(2025, 10, 1)

CURRENT_RULE = ExitRule(
    "current_415_77",
    breakeven_r=1.12,
    max_chase_pct=3.0,
    hot_return5_pct=24.0,
    warm_chase_pct=1.5,
    warm_return5_pct=20.0,
)


@dataclass(frozen=True)
class RiskOverlay:
    name: str
    mild_return20: float | None = None
    mild_scale: float = 1.0
    severe_return20: float | None = None
    severe_scale: float = 1.0
    require_below_ma20: bool = True
    vol20_threshold: float | None = None
    vol_scale: float = 1.0


def stability_metrics(curve: list[dict[str, Any]], start: date | None = None, end: date | None = None) -> dict[str, Any]:
    points = [
        item for item in curve
        if (start is None or date.fromisoformat(item["date"]) >= start)
        and (end is None or date.fromisoformat(item["date"]) <= end)
    ]
    if not points:
        return {}
    first_index = curve.index(points[0])
    initial = float(curve[first_index - 1]["equity"]) if first_index else 200_000.0
    values = np.asarray([initial] + [float(item["equity"]) for item in points], dtype=float)
    returns = values[1:] / values[:-1] - 1.0
    peaks = np.maximum.accumulate(values)
    drawdowns = values / peaks - 1.0

    monthly: list[float] = []
    previous = initial
    month_key = None
    month_end = previous
    for item in points:
        key = item["date"][:7]
        if month_key is not None and key != month_key:
            monthly.append(month_end / previous - 1.0)
            previous = month_end
        month_key = key
        month_end = float(item["equity"])
    monthly.append(month_end / previous - 1.0)

    longest_underwater = 0
    current_underwater = 0
    for dd in drawdowns:
        if dd < -1e-10:
            current_underwater += 1
            longest_underwater = max(longest_underwater, current_underwater)
        else:
            current_underwater = 0
    longest_negative_months = 0
    current_negative_months = 0
    for value in monthly:
        if value < 0:
            current_negative_months += 1
            longest_negative_months = max(longest_negative_months, current_negative_months)
        else:
            current_negative_months = 0

    rolling252 = []
    if len(values) > 252:
        rolling252 = values[252:] / values[:-252] - 1.0
    years = max(1.0 / 252.0, len(returns) / 252.0)
    annualized = (values[-1] / initial) ** (1.0 / years) - 1.0
    max_dd = float(-drawdowns.min())
    return {
        "return_pct": round((values[-1] / initial - 1.0) * 100.0, 4),
        "annualized_pct": round(annualized * 100.0, 4),
        "max_drawdown_pct": round(max_dd * 100.0, 4),
        "calmar": round(annualized / max_dd, 4) if max_dd > 0 else 0.0,
        "ulcer_index": round(float(np.sqrt(np.mean(np.square(drawdowns * 100.0)))), 4),
        "negative_months": int(sum(value < 0 for value in monthly)),
        "month_count": len(monthly),
        "negative_month_rate_pct": round(sum(value < 0 for value in monthly) / len(monthly) * 100.0, 3),
        "longest_negative_months": longest_negative_months,
        "worst_month_pct": round(min(monthly) * 100.0, 4),
        "longest_underwater_trading_days": longest_underwater,
        "negative_rolling_12m_rate_pct": round(float(np.mean(np.asarray(rolling252) < 0)) * 100.0, 3) if len(rolling252) else 0.0,
        "daily_down_rate_pct": round(float(np.mean(returns < 0)) * 100.0, 3),
        "daily_volatility_annualized_pct": round(float(np.std(returns, ddof=0) * math.sqrt(252) * 100.0), 4),
    }


def apply_overlay(
    overlay: RiskOverlay,
    *,
    market: Any,
    dates: tuple[date, ...],
    base_weights: np.ndarray,
    timeline: Any,
) -> tuple[np.ndarray, dict[str, int]]:
    entry_scales = np.ones(len(dates), dtype=float)
    counts = {"mild_days": 0, "severe_days": 0, "vol_days": 0, "reduced_days": 0}
    a500 = np.asarray(timeline.a500_close, dtype=float)
    daily_returns = np.divide(a500[1:], a500[:-1], out=np.ones(len(a500) - 1), where=a500[:-1] > 0) - 1.0
    for index, trading_date in enumerate(dates):
        row = market.date_index[trading_date]
        feature_row = max(0, row - 1)  # T日交易只使用T-1收盘及更早数据
        scale = 1.0
        below_ma20 = bool(
            np.isfinite(timeline.a500_close[feature_row])
            and np.isfinite(timeline.a500_ma20[feature_row])
            and timeline.a500_close[feature_row] < timeline.a500_ma20[feature_row]
        )
        gate = below_ma20 or not overlay.require_below_ma20
        ret20 = float(timeline.a500_return20[feature_row])
        if gate and overlay.mild_return20 is not None and ret20 <= overlay.mild_return20:
            scale = min(scale, overlay.mild_scale)
            counts["mild_days"] += 1
        if gate and overlay.severe_return20 is not None and ret20 <= overlay.severe_return20:
            scale = min(scale, overlay.severe_scale)
            counts["severe_days"] += 1
        if overlay.vol20_threshold is not None and feature_row >= 20:
            sample = daily_returns[feature_row - 20:feature_row]
            vol20 = float(np.std(sample, ddof=0) * math.sqrt(252) * 100.0)
            if vol20 >= overlay.vol20_threshold:
                scale = min(scale, overlay.vol_scale)
                counts["vol_days"] += 1
        if scale < 0.999999:
            entry_scales[index] = scale
            counts["reduced_days"] += 1
    return entry_scales, counts


def compact_result(replay: dict[str, Any], overlay: RiskOverlay, counts: dict[str, int]) -> dict[str, Any]:
    curve = replay["equity_curve"]
    return {
        "name": overlay.name,
        "overlay": asdict(overlay),
        "activation": counts,
        "headline": {
            key: replay[key]
            for key in (
                "total_return_pct", "annualized_pct", "max_drawdown_pct", "sharpe",
                "realized_exit_win_rate_pct", "realized_profit_factor", "average_exposure_pct",
            )
        },
        "full": stability_metrics(curve),
        "train": stability_metrics(curve, end=TRAIN_END),
        "recent_test": stability_metrics(curve, start=RECENT_TEST_START),
        "year_breakdown": replay["year_breakdown"],
    }


def variants() -> list[RiskOverlay]:
    output = [RiskOverlay("baseline")]
    for threshold in (2.0, 0.0, -2.0, -4.0, -6.0, -8.0):
        for scale in (0.4, 0.55, 0.7, 0.85):
            output.append(RiskOverlay(f"ret{threshold:g}_scale{scale:g}", mild_return20=threshold, mild_scale=scale))
    for mild in (2.0, 0.0, -2.0):
        for severe in (-4.0, -6.0, -8.0):
            if severe >= mild:
                continue
            for mild_scale, severe_scale in ((0.85, 0.55), (0.8, 0.4), (0.7, 0.25)):
                output.append(RiskOverlay(
                    f"tier_m{mild:g}_{mild_scale:g}_s{severe:g}_{severe_scale:g}",
                    mild_return20=mild, mild_scale=mild_scale,
                    severe_return20=severe, severe_scale=severe_scale,
                ))
    for threshold in (18.0, 22.0, 26.0, 30.0):
        for scale in (0.5, 0.7, 0.85):
            output.append(RiskOverlay(f"vol{threshold:g}_scale{scale:g}", vol20_threshold=threshold, vol_scale=scale))
    return output


def main() -> int:
    market, dates, source_results, base_weights = load_inputs()
    timeline = build_market_timeline(market)
    results = []
    for number, overlay in enumerate(variants(), start=1):
        entry_scales, counts = apply_overlay(
            overlay, market=market, dates=dates, base_weights=base_weights, timeline=timeline
        )
        replay = run_variant(
            CURRENT_RULE,
            market=market,
            dates=dates,
            source_results=source_results,
            weights=base_weights,
            entry_scales=entry_scales,
        )
        results.append(compact_result(replay, overlay, counts))
        print(number, overlay.name, replay["total_return_pct"], replay["max_drawdown_pct"], flush=True)
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "period": {"start": dates[0].isoformat(), "end": dates[-1].isoformat()},
        "train_end": TRAIN_END.isoformat(),
        "recent_test_start": RECENT_TEST_START.isoformat(),
        "current_rule": asdict(CURRENT_RULE),
        "tested_count": len(results),
        "results": results,
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
