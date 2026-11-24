from __future__ import annotations

import json
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
RESTORE = ROOT / "cache" / "backtest_restore_tmp"
for item in (ROOT, ROOT / "tools", RESTORE):
    if str(item) not in sys.path:
        sys.path.insert(0, str(item))

from audit_dynamic_router_transaction_replay import _prepared_events  # noqa: E402
from backtest_dynamic_strategy_router_2018_2026 import _build_state_timeline  # noqa: E402
from backtest_total_trend_exit_2018_2026 import load_inputs, run_variant  # noqa: E402
from optimize_activity_position_tilts import TARGETS, ActivityFeatures, finalized_weights, metrics  # noqa: E402
from optimize_recent_full_board_overlay import FINAL_RULE  # noqa: E402
from research_return_expansion_all_directions import PeerStrengthFeatures  # noqa: E402
from run_live_readiness_stress_suite import _delay_sources, _drop_buy_lifecycles, _remove_symbols  # noqa: E402


OUTPUT = ROOT / "reports" / "return_expansion_joint_validation.json"
REPORT = ROOT / "docs" / "收益扩张联合方案稳健性验收_2026-08-20.md"


@dataclass(frozen=True)
class Variant:
    name: str
    cap: float
    ordinary: float
    isolated: float
    confirmed: float
    boost: float


BASELINE = Variant("当前基准", 0.15, 1.15, 1.45, 1.45, 1.0)
WINNER = Variant("联合候选", 0.20, 1.75, 1.60, 2.00, 1.10)


def build_callback(
    variant: Variant,
    *,
    activity: ActivityFeatures,
    peers: PeerStrengthFeatures,
    state: Any,
    date_index: dict[date, int],
    density: dict[tuple[date, str], int],
    hot_mode: str = "vote2_proxy",
    state_lag_sessions: int = 1,
):
    if state_lag_sessions not in (0, 1):
        raise ValueError("state_lag_sessions must be 1 (causal) or 0 (legacy audit only)")
    targets = set(TARGETS)

    def fraction(strategy: str, trading_date: date, symbol: str, source_fraction: float) -> float:
        if strategy not in targets:
            return source_fraction
        annual, recent, heat = activity.values(trading_date, symbol, 252)
        if hot_mode == "vote2_proxy":
            hot = int(annual >= 6) + int(recent >= 1) + int(heat <= 400) >= 2
        elif hot_mode == "no_heat":
            hot = annual >= 6 and recent >= 1
        elif hot_mode == "annual_only":
            hot = annual >= 6
        else:
            raise ValueError(hot_mode)
        if not hot:
            multiplier = variant.ordinary
        else:
            peer = peers.get(trading_date, symbol)
            confirmed = peer["peer_median20_pct"] >= 0.0 and peer["peer_breadth"] >= 0.70
            multiplier = variant.confirmed if confirmed else variant.isolated
        # StateTimeline rows contain that session's CLOSED index/breadth data.
        # An order executing on T must size from T-1, not the later T close.
        # Zero lag is retained only to quantify/reproduce legacy research bias.
        offset = date_index[trading_date] - state_lag_sessions
        strong = bool(offset >= 0 and (state.bull_current[offset] or state.bull_breadth[offset]))
        if strong and density[(trading_date, strategy)] >= 1:
            multiplier *= variant.boost
        return min(1.0, max(0.0, source_fraction * multiplier))

    return fraction


def main() -> int:
    market, dates, sources, weights = load_inputs()
    weights = finalized_weights(market, dates, sources, weights)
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
    state = _build_state_timeline(dates, sources, market=market)
    date_index = {current: index for index, current in enumerate(dates)}
    density: dict[tuple[date, str], int] = defaultdict(int)
    for trading_date, rows in events.items():
        for event in rows:
            if event["side"] == "BUY":
                density[(trading_date, str(event["strategy"]))] += 1

    def execute(
        variant: Variant,
        *,
        run_sources: dict[str, Any] = sources,
        capital: float = 500_000.0,
        slippage: float = 0.0,
        hot_mode: str = "vote2_proxy",
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        result = run_variant(
            FINAL_RULE,
            market=market,
            dates=dates,
            source_results=run_sources,
            weights=weights,
            max_positions=18,
            switch_mode="strict",
            initial_cash=capital,
            adverse_slippage_bps=slippage,
            entry_fraction=build_callback(
                variant,
                activity=activity,
                peers=peers,
                state=state,
                date_index=date_index,
                density=density,
                hot_mode=hot_mode,
            ),
            max_position_fraction=variant.cap,
        )
        return metrics(result, dates), result

    capital_slippage = []
    canonical: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    for variant in (BASELINE, WINNER):
        for capital in (50_000.0, 500_000.0):
            for slip in (0.0, 10.0, 20.0, 30.0):
                metric, result = execute(variant, capital=capital, slippage=slip)
                capital_slippage.append(
                    {
                        "variant": variant.name,
                        "capital": capital,
                        "slippage_bps": slip,
                        "metrics": metric,
                    }
                )
                if capital == 500_000.0 and slip == 0.0:
                    canonical[variant.name] = (metric, result)
                print(
                    f"{variant.name} {capital/10000:g}万 滑点{slip:g}bp："
                    f"{metric['total_return_pct']:+.2f}% DD{metric['max_drawdown_pct']:.2f}%",
                    flush=True,
                )

    data_proxy = []
    for hot_mode in ("vote2_proxy", "no_heat", "annual_only"):
        metric, _ = execute(WINNER, hot_mode=hot_mode)
        data_proxy.append({"case": hot_mode, "metrics": metric})
    for seed in (7, 29, 97):
        modified = _drop_buy_lifecycles(sources, 0.10, seed)
        metric, _ = execute(WINNER, run_sources=modified)
        data_proxy.append({"case": f"random_drop_10pct_seed{seed}", "metrics": metric})
    delayed = _delay_sources(sources, market, dates, 1)
    metric, _ = execute(WINNER, run_sources=delayed)
    data_proxy.append({"case": "all_signals_delayed_one_day", "metrics": metric})

    winner_result = canonical[WINNER.name][1]
    pnl_by_symbol: dict[str, float] = defaultdict(float)
    for item in winner_result.get("transaction_details") or ():
        if str(item.get("side") or "").upper() == "SELL":
            pnl_by_symbol[str(item.get("symbol") or "")] += float(item.get("realized_pnl") or 0.0)
    top_symbols = {
        symbol
        for symbol, _pnl in sorted(pnl_by_symbol.items(), key=lambda pair: pair[1], reverse=True)[:5]
    }
    modified = _remove_symbols(sources, top_symbols)
    metric, _ = execute(WINNER, run_sources=modified)
    data_proxy.append(
        {"case": "remove_top5_historical_contributors", "symbols": sorted(top_symbols), "metrics": metric}
    )

    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "period": [dates[0].isoformat(), dates[-1].isoformat()],
        "capital_and_slippage": capital_slippage,
        "data_quality_proxies": data_proxy,
        "limitations": [
            "dense market manifest explicitly identifies current-universe survivorship bias",
            "heat rank is a point-in-time liquidity/turnover/activity proxy, not historical Tonghuashun rank",
            "industry is a T-1 co-moving peer proxy, not official historical industry membership",
            "qfq prices remain subject to adjustment-factor interpretation risk",
        ],
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = [
        "# 收益扩张联合方案稳健性验收",
        "",
        "|方案|资金|滑点|完整收益|胜率|回撤|PF|平均仓位|",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in capital_slippage:
        m = row["metrics"]
        lines.append(
            f"|{row['variant']}|{row['capital']/10000:g}万|{row['slippage_bps']:g}bp|{m['total_return_pct']:+.2f}%|{m['win_rate_pct']:.2f}%|{m['max_drawdown_pct']:.2f}%|{m['profit_factor']:.3f}|{m['average_exposure_pct']:.2f}%|"
        )
    lines.extend(("", "## 数据质量代理压力", "", "|场景|训练|留出|完整|回撤|PF|", "|---|---:|---:|---:|---:|---:|"))
    for row in data_proxy:
        m = row["metrics"]
        lines.append(
            f"|{row['case']}|{m['train']['return_pct']:+.2f}%|{m['holdout']['return_pct']:+.2f}%|{m['total_return_pct']:+.2f}%|{m['max_drawdown_pct']:.2f}%|{m['profit_factor']:.3f}|"
        )
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(OUTPUT)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
