from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

from pa_rule_engine.config import load_config
from pa_rule_engine.data import EastMoneyProvider
from pa_rule_engine.market_regime import A500SlowRegime
from pa_rule_engine.portfolio_router import (
    CrossSectionMetrics,
    StrictSingleCashGateRouter,
    TREND,
)
from research_trend_exit_2026 import RULES, _bars, _simulate, _summary


STOCKS = ROOT / "cache" / "research_2026_mainboard"
SIGNALS = ROOT / "reports" / "trend_signals_2026.json"
UNIVERSE = ROOT / "cache" / "main_board_universe.json"
OUTPUT = ROOT / "reports" / "trend_exit_portfolio_2026.json"


def main() -> None:
    config = load_config(ROOT / "config.json")
    signals = json.loads(SIGNALS.read_text(encoding="utf-8"))
    route_by_date = _route_timeline(config)
    compare_names = (
        "baseline_1.5R_BE",
        "early_BE_1.0R",
        "low5_after_1R",
        "turnover25",
        "early_BE_1R_turnover20",
        "early_BE_1R_turnover25",
        "early_BE_1R_turnover30",
        "ATR2_after_1R_turnover25",
        "low5_after_1R_turnover25",
    )
    rules = tuple(
        next(item for item in RULES if item.name == name) for name in compare_names
    )
    by_date: dict[str, list[dict]] = {}
    for signal in signals:
        if route_by_date.get(signal["signal_date"]) == TREND:
            by_date.setdefault(signal["signal_date"], []).append(signal)
    for rows in by_date.values():
        rows.sort(
            key=lambda item: (
                int(item["score"]),
                float(item["amount"]),
                float(item["plan"]["target1"] - item["plan"]["entry"]),
            ),
            reverse=True,
        )

    results = []
    for max_positions in (18, 20):
        for rule in rules:
            trades = _portfolio(by_date, rule, max_positions=max_positions)
            summary = _summary(rule, trades)
            summary.update(
                scope=f"strict_router_trend_days_top10_max{max_positions}",
                trend_route_days=sum(value == TREND for value in route_by_date.values()),
            )
            results.append(summary)
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "data_end": max(route_by_date) if route_by_date else None,
        "route_counts": {
            route: sum(value == route for value in route_by_date.values())
            for route in sorted(set(route_by_date.values()))
        },
        "assumptions": [
            "frozen strict-single/cash-gate router replayed by closed trading date",
            "only route=trend_pullback admits trend candidates",
            "daily Top10 by platform rank key proxy; maximum 18/20 concurrent positions",
            "1% equity risk per filled trade; 12bp round-trip cost proxy",
        ],
        "results": results,
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _portfolio(by_date: dict[str, list[dict]], rule, *, max_positions: int):
    cache: dict[str, list] = {}
    active: dict[str, int] = {}
    trades = []
    for signal_date in sorted(by_date):
        ordinal = datetime.fromisoformat(signal_date).date().toordinal()
        active = {symbol: exit_day for symbol, exit_day in active.items() if exit_day >= ordinal}
        room = max_positions - len(active)
        for signal in by_date[signal_date][:10]:
            if room <= 0:
                break
            symbol = signal["symbol"]
            if symbol in active:
                continue
            bars = cache.get(symbol)
            if bars is None:
                bars = _bars(pd.read_parquet(STOCKS / f"{symbol}.parquet"))
                cache[symbol] = bars
            index = next(
                (i for i, bar in enumerate(bars) if bar.time.date().isoformat() == signal_date),
                -1,
            )
            if index < 0:
                continue
            plan = type("Plan", (), signal["plan"])()
            simulated = _simulate(
                symbol,
                bars,
                signal_index=index,
                plan=plan,
                signal_atr=float(signal["atr14"]),
                rule=rule,
            )
            if simulated is None:
                continue
            trade, _ = simulated
            trades.append(trade)
            active[symbol] = datetime.fromisoformat(trade.exit_date).date().toordinal()
            room -= 1
    return trades


def _route_timeline(config) -> dict[str, str]:
    files = sorted(STOCKS.glob("*.parquet"))
    cap_items = json.loads(UNIVERSE.read_text(encoding="utf-8"))["items"]
    cap_map = {
        str(item["symbol"]): float(item.get("market_cap") or item.get("float_market_cap") or 0)
        for item in cap_items
    }
    frames = []
    symbols = []
    caps = []
    for path in files:
        frame = pd.read_parquet(path).sort_values("date")
        if len(frame) < 60 or cap_map.get(path.stem, 0) <= 0:
            continue
        frame = frame.set_index(pd.to_datetime(frame["date"]))
        frames.append(frame[["close", "amount"]].rename(columns=lambda col: f"{path.stem}:{col}"))
        symbols.append(path.stem)
        caps.append(cap_map[path.stem])
    combined = pd.concat(frames, axis=1).sort_index()
    closes = combined[[f"{symbol}:close" for symbol in symbols]].to_numpy(dtype=float)
    amounts = combined[[f"{symbol}:amount" for symbol in symbols]].to_numpy(dtype=float)
    caps_now = np.asarray(caps, dtype=float)
    final_close = closes[-1]
    dates = list(combined.index)

    a500 = EastMoneyProvider(timeout=12, attempts=3).fetch(
        config.market_regime.proxy, "1d", bars=500, adjust="qfq", closed_only=True
    ).bars
    slow = A500SlowRegime(a500, config.market_regime)
    a500_by_date = {bar.time.date(): index for index, bar in enumerate(a500)}
    router = StrictSingleCashGateRouter()
    output: dict[str, str] = {}
    for row_index, stamp in enumerate(dates):
        trading_date = stamp.date()
        if trading_date.year != 2026 or trading_date not in a500_by_date:
            continue
        cross = _cross(closes, amounts, caps_now, final_close, row_index)
        a500_index = a500_by_date[trading_date]
        result = router.evaluate(
            a500[: a500_index + 1], slow.state(trading_date), cross
        )
        output[trading_date.isoformat()] = str(result["route"])
    return output


def _cross(closes, amounts, caps_now, final_close, index: int) -> CrossSectionMetrics:
    if index < 59:
        return CrossSectionMetrics(available=False)
    current = closes[index]
    historical_cap = caps_now * current / final_close
    valid = np.isfinite(current) & np.isfinite(historical_cap) & (historical_cap > 0)
    ids = np.where(valid)[0]
    if len(ids) < 300:
        return CrossSectionMetrics(available=False, sample_size=len(ids))
    ids = ids[np.argsort(historical_cap[ids])]
    current = closes[index, ids]
    ma20 = np.nanmean(closes[index - 19 : index + 1, ids], axis=0)
    high60 = np.nanmax(closes[index - 59 : index + 1, ids], axis=0)
    ret20 = current / closes[index - 20, ids] - 1.0
    breadth = float(np.nanmean(current > ma20))
    new_high_mask = current >= high60 * 0.995
    new_high_fraction = float(np.nanmean(new_high_mask))
    new_high_cap = float(np.nansum(historical_cap[ids][new_high_mask]))
    top100 = np.zeros(len(ids), dtype=bool)
    top100[-100:] = True
    large_share = (
        float(np.nansum(historical_cap[ids][new_high_mask & top100])) / new_high_cap
        if new_high_cap > 0
        else 0.0
    )
    daily_amount = np.nan_to_num(amounts[index, ids], nan=0.0)
    total_amount = float(daily_amount.sum())
    amount_share = float(np.sort(daily_amount)[-10:].sum() / total_amount) if total_amount else 0.0
    top300 = ids[-300:]
    dispersion = float(np.nanstd(closes[index, top300] / closes[index - 20, top300] - 1.0))
    history_start = max(20, index - 199)
    history = []
    for historical_index in range(history_start, index + 1):
        values = closes[historical_index, top300] / closes[historical_index - 20, top300] - 1.0
        if np.isfinite(values).sum() >= 250:
            history.append(float(np.nanstd(values)))
    dispersion_80 = float(np.percentile(history, 80)) if history else float("nan")
    concentrated = 0.002 <= new_high_fraction <= 0.05 and large_share >= 0.50
    checks = sum((concentrated, breadth < 0.30, amount_share >= 0.08, len(history) >= 120 and dispersion >= dispersion_80))
    lower_cap = historical_cap[ids][max(0, int(len(ids) * 0.20) - 1)]
    upper_cap = historical_cap[ids][min(len(ids) - 1, int(len(ids) * 0.80))]
    small = ret20[historical_cap[ids] <= lower_cap]
    large = ret20[historical_cap[ids] >= upper_cap]
    return CrossSectionMetrics(
        available=True,
        sample_size=len(ids),
        breadth_above_ma20=breadth,
        new_high_fraction=new_high_fraction,
        large_new_high_cap_share=large_share,
        top10_amount_share=amount_share,
        top300_return_dispersion=dispersion,
        dispersion_80th=dispersion_80,
        crowd_raw=bool(concentrated and checks >= 3),
        small_edge_pct=float((np.nanmedian(small) - np.nanmedian(large)) * 100),
    )


if __name__ == "__main__":
    main()
