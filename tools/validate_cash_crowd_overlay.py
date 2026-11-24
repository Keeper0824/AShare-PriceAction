from __future__ import annotations

import json
import sys
from collections import Counter
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable


ROOT = Path(__file__).resolve().parents[1]
RESTORE = ROOT / "cache" / "backtest_restore_tmp"
for item in (ROOT, ROOT / "tools", RESTORE):
    if str(item) not in sys.path:
        sys.path.insert(0, str(item))

from backtest_total_trend_exit_2018_2026 import load_inputs, run_variant  # noqa: E402
from optimize_activity_position_tilts import finalized_weights  # noqa: E402
from optimize_activity_scoring_and_concentration import metrics  # noqa: E402
from optimize_recent_full_board_overlay import FINAL_RULE  # noqa: E402
from research_weak_routes_and_bear_strategies import current_fraction, fill_cash  # noqa: E402


OUTPUT = ROOT / "reports" / "cash_crowd_overlay_robustness.json"
REPORT = ROOT / "docs" / "熊市风险日抱团信号放行稳健性复核_2026-08-21.md"


def transaction_key(item: dict[str, Any]) -> tuple[str, str, str]:
    return str(item.get("date")), str(item.get("strategy")), str(item.get("symbol"))


def main() -> int:
    market, dates, sources, weights = load_inputs()
    weights = finalized_weights(market, dates, sources, weights)
    fraction, _activity, _volume = current_fraction(market, dates, sources)

    def replay(
        exposure: float | None,
        *,
        capital: float = 500_000.0,
        slippage: float = 0.0,
        blocked_pair: tuple[date, str] | None = None,
    ) -> dict[str, Any]:
        run_weights = weights if exposure is None else fill_cash(weights, "crowd", exposure)

        def gate(strategy: str, trading_date: date, symbol: str) -> bool:
            return not (
                blocked_pair is not None
                and strategy == "crowd"
                and (trading_date, symbol) == blocked_pair
            )

        return run_variant(
            FINAL_RULE,
            market=market,
            dates=dates,
            source_results=sources,
            weights=run_weights,
            max_positions=18,
            switch_mode="strict",
            initial_cash=capital,
            adverse_slippage_bps=slippage,
            max_position_fraction=0.20,
            entry_fraction=fraction,
            entry_gate=gate if blocked_pair is not None else None,
        )

    baseline_replay = replay(None)
    candidate_replay = replay(1.0)
    baseline = metrics(baseline_replay, dates)
    candidate = metrics(candidate_replay, dates)

    base_buys = {
        transaction_key(item)
        for item in baseline_replay["transaction_details"]
        if item.get("side") == "BUY" and item.get("strategy") == "crowd"
    }
    candidate_buys = {
        transaction_key(item)
        for item in candidate_replay["transaction_details"]
        if item.get("side") == "BUY" and item.get("strategy") == "crowd"
    }
    extra_buy_keys = sorted(candidate_buys - base_buys)
    extra_buy_pairs = [(date.fromisoformat(item[0]), item[2]) for item in extra_buy_keys]
    extra_dates = {item[0] for item in extra_buy_keys}
    extra_sells = [
        item
        for item in candidate_replay["transaction_details"]
        if item.get("side") == "SELL"
        and item.get("strategy") == "crowd"
        and str(item.get("date")) >= min(extra_dates, default="9999-12-31")
    ]

    exposure_results = []
    for exposure in (0.20, 0.30, 0.40, 0.50, 0.75, 1.00):
        current = replay(exposure)
        exposure_results.append({"exposure": exposure, "metrics": metrics(current, dates)})
        print(f"exposure {exposure:.2f} {current['total_return_pct']:+.2f}%", flush=True)

    stress = []
    for capital in (50_000.0, 500_000.0):
        for slippage in (0.0, 10.0, 20.0):
            current = replay(1.0, capital=capital, slippage=slippage)
            stress.append(
                {
                    "capital": capital,
                    "slippage_bps": slippage,
                    "metrics": metrics(current, dates),
                }
            )
            print(f"stress {capital:.0f} {slippage:.0f}bp {current['total_return_pct']:+.2f}%", flush=True)

    leave_one_out = []
    for number, pair in enumerate(extra_buy_pairs, 1):
        current = replay(1.0, blocked_pair=pair)
        leave_one_out.append(
            {
                "blocked_date": pair[0].isoformat(),
                "blocked_symbol": pair[1],
                "metrics": metrics(current, dates),
            }
        )
        print(f"leave {number}/{len(extra_buy_pairs)} {pair} {current['total_return_pct']:+.2f}%", flush=True)

    crowd_sells = [
        item
        for item in candidate_replay["transaction_details"]
        if item.get("side") == "SELL" and item.get("strategy") == "crowd"
    ]
    pnl_by_year: Counter[int] = Counter()
    for item in crowd_sells:
        pnl_by_year[int(str(item["date"])[:4])] += float(item.get("realized_pnl") or 0.0)
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "baseline": baseline,
        "candidate": candidate,
        "extra_crowd_buy_count": len(extra_buy_keys),
        "extra_crowd_buys": [
            {"date": item[0], "strategy": item[1], "symbol": item[2]}
            for item in extra_buy_keys
        ],
        "candidate_crowd_sell_count": len(crowd_sells),
        "candidate_crowd_realized_pnl_by_year": {str(key): round(value, 2) for key, value in sorted(pnl_by_year.items())},
        "candidate_crowd_sells": extra_sells,
        "exposure_neighborhood": exposure_results,
        "capital_slippage_stress": stress,
        "leave_one_extra_entry_out": leave_one_out,
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    lines = [
        "# 熊市风险日抱团信号放行稳健性复核",
        "",
        f"生成时间：{payload['generated_at']}",
        "",
        "该方案不是熊市每天持仓，而是在原本空仓的日期，仅允许冻结抱团龙头源自身已经产生的T+1买入信号执行。无抱团信号时仍为空仓。",
        "",
        f"基准：完整{baseline['total_return_pct']:+.2f}%，训练{baseline['train']['return_pct']:+.2f}%，留出{baseline['holdout']['return_pct']:+.2f}%，重点期{baseline['focus']['return_pct']:+.2f}%，回撤{baseline['max_drawdown_pct']:.2f}%，PF {baseline['profit_factor']:.3f}。",
        f"候选：完整{candidate['total_return_pct']:+.2f}%，训练{candidate['train']['return_pct']:+.2f}%，留出{candidate['holdout']['return_pct']:+.2f}%，重点期{candidate['focus']['return_pct']:+.2f}%，回撤{candidate['max_drawdown_pct']:.2f}%，PF {candidate['profit_factor']:.3f}。",
        f"候选相对基准只新增{len(extra_buy_keys)}个抱团买入入口。",
        "",
        "## 仓位邻域",
        "",
        "|熊市风险日抱团预算|训练|留出|重点期|完整|胜率|回撤|PF|",
        "|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for item in exposure_results:
        m = item["metrics"]
        lines.append(
            f"|{item['exposure']*100:.0f}%|{m['train']['return_pct']:+.2f}%|{m['holdout']['return_pct']:+.2f}%|{m['focus']['return_pct']:+.2f}%|{m['total_return_pct']:+.2f}%|{m['win_rate_pct']:.2f}%|{m['max_drawdown_pct']:.2f}%|{m['profit_factor']:.3f}|"
        )
    lines.extend((
        "",
        "## 资金与滑点",
        "",
        "|资金|额外滑点|完整|留出|回撤|PF|",
        "|---:|---:|---:|---:|---:|---:|",
    ))
    for item in stress:
        m = item["metrics"]
        lines.append(
            f"|{item['capital']/10000:.0f}万|{item['slippage_bps']:.0f}bp|{m['total_return_pct']:+.2f}%|{m['holdout']['return_pct']:+.2f}%|{m['max_drawdown_pct']:.2f}%|{m['profit_factor']:.3f}|"
        )
    lines.extend((
        "",
        "## 单入口剔除",
        "",
        "|剔除日期|股票|完整收益|训练收益|",
        "|---|---|---:|---:|",
    ))
    for item in leave_one_out:
        lines.append(
            f"|{item['blocked_date']}|{item['blocked_symbol']}|{item['metrics']['total_return_pct']:+.2f}%|{item['metrics']['train']['return_pct']:+.2f}%|"
        )
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
