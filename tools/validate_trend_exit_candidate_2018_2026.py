from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from typing import Any

from backtest_total_trend_exit_2018_2026 import ExitRule, compact, load_inputs, run_variant


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "reports" / "trend_exit_candidate_validation_2018_2026.json"


def score(item: dict[str, Any]) -> tuple[float, float, float, float]:
    return (
        float(item["total_return_pct"]),
        float(item["realized_exit_win_rate_pct"]),
        -float(item["max_drawdown_pct"]),
        float(item["realized_profit_factor"]),
    )


def run_all(rules: list[ExitRule], market: Any, dates: tuple, source: dict, weights: Any):
    output = []
    for index, rule in enumerate(rules, 1):
        print(f"[{index}/{len(rules)}] {rule.name}", flush=True)
        output.append(
            run_variant(
                rule,
                market=market,
                dates=dates,
                source_results=source,
                weights=weights,
            )
        )
    return output


def period_stats(result: dict[str, Any], start: date, end: date) -> dict[str, Any]:
    curve = [
        item
        for item in result["equity_curve"]
        if start <= date.fromisoformat(str(item["date"])) <= end
    ]
    if not curve:
        return {}
    values = [float(item["equity"]) for item in curve]
    peak = values[0]
    drawdown = 0.0
    for value in values:
        peak = max(peak, value)
        drawdown = max(drawdown, (peak - value) / peak * 100 if peak else 0.0)
    transactions = [
        item
        for item in result["transaction_details"]
        if item.get("side") == "SELL"
        and start <= date.fromisoformat(str(item["date"])) <= end
        and item.get("realized_pnl") is not None
    ]
    realized = [float(item["realized_pnl"]) for item in transactions]
    wins = [value for value in realized if value > 0]
    losses = [value for value in realized if value < 0]
    return {
        "start": str(start),
        "end": str(end),
        "return_pct": round((values[-1] / values[0] - 1) * 100, 4),
        "max_drawdown_pct": round(drawdown, 4),
        "sell_batches": len(realized),
        "win_rate_pct": round(len(wins) / len(realized) * 100, 3) if realized else 0.0,
        "profit_factor": round(sum(wins) / -sum(losses), 4) if losses else 0.0,
    }


def with_validation(item: dict[str, Any]) -> dict[str, Any]:
    output = compact(item)
    output["subperiods"] = {
        "early_2018_2022": period_stats(
            item, date(2018, 1, 1), date(2022, 12, 31)
        ),
        "recent_2023_2026": period_stats(
            item, date(2023, 1, 1), date(2026, 12, 31)
        ),
    }
    output["positive_years"] = sum(
        float(year["return_pct"]) > 0 for year in item["year_breakdown"]
    )
    return output


def main() -> int:
    market, dates, source, weights = load_inputs()
    breakeven_rules = [
        ExitRule(f"be_{value:.2f}R", breakeven_r=value)
        for value in (1.02, 1.05, 1.08, 1.10, 1.12, 1.15, 1.18, 1.20, 1.22, 1.25, 1.28, 1.30, 1.35)
    ]
    turnover_rules = [
        ExitRule(
            f"turn_{threshold:g}_{filter_name}_g{gain if gain is not None else 'any'}",
            turnover_threshold=threshold,
            turnover_filter=filter_name,
            turnover_min_gain_pct=gain,
        )
        for threshold in (25.0, 27.5, 30.0, 32.5, 35.0, 37.5)
        for filter_name, gain in (
            ("plain", 5.0),
            ("plain", 10.0),
            ("close_down", 0.0),
            ("close_down", 5.0),
            ("upper_shadow", 0.0),
            ("distribution", 0.0),
            ("distribution", 5.0),
        )
    ]
    first = run_all(
        breakeven_rules + turnover_rules, market, dates, source, weights
    )
    useful_turn = sorted(
        (
            item
            for item in first
            if item["rule"]["turnover_threshold"] is not None
            and int(item["trend_turnover_exits"]) > 0
        ),
        key=score,
        reverse=True,
    )[:8]
    combo_rules = [
        ExitRule(
            f"combo_be{be:g}_{turn['name']}",
            breakeven_r=be,
            turnover_threshold=float(turn["rule"]["turnover_threshold"]),
            turnover_filter=str(turn["rule"]["turnover_filter"]),
            turnover_confirmation_days=int(turn["rule"]["turnover_confirmation_days"]),
            turnover_min_gain_pct=turn["rule"]["turnover_min_gain_pct"],
        )
        for be in (1.10, 1.15, 1.20, 1.25)
        for turn in useful_turn
    ]
    second = run_all(combo_rules, market, dates, source, weights)
    ranked = sorted(first + second, key=score, reverse=True)
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "period": {"start": str(dates[0]), "end": str(dates[-1])},
        "tested_count": len(ranked),
        "best": with_validation(ranked[0]),
        "top20": [with_validation(item) for item in ranked[:20]],
        "all_compact": [compact(item) for item in ranked],
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(payload["best"], ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
