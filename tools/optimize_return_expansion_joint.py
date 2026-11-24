from __future__ import annotations

import json
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass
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
from optimize_activity_position_tilts import (  # noqa: E402
    TARGETS,
    ActivityFeatures,
    _activity_parts,
    finalized_weights,
    metrics,
)
from optimize_recent_full_board_overlay import FINAL_RULE, INITIAL_CASH  # noqa: E402
from research_return_expansion_all_directions import (  # noqa: E402
    CURRENT,
    PeerStrengthFeatures,
)


OUTPUT = ROOT / "reports" / "return_expansion_joint_search.json"
REPORT = ROOT / "docs" / "收益扩张行业仓位状态联合优化_2026-08-20.md"


@dataclass(frozen=True)
class Variant:
    name: str
    cap: float
    ordinary: float
    isolated_hot: float
    confirmed_hot: float
    strong_boost: float
    peer_median20_pct: float = 0.0
    peer_breadth: float = 0.70
    minimum_signals: int = 1


def _key(item: dict[str, Any]) -> tuple[float, float, float, float]:
    value = item["metrics"]["train"]
    return (
        float(value["return_pct"]),
        float(value["win_rate_pct"]),
        -float(value["max_drawdown_pct"]),
        float(value["profit_factor"]),
    )


def main() -> int:
    market, dates, sources, weights = load_inputs()
    weights = finalized_weights(market, dates, sources, weights)
    activity = ActivityFeatures(market, dates)
    events = _prepared_events(sources, dates)
    entry_pairs = {
        (trading_date, str(event["symbol"]))
        for trading_date, rows in events.items()
        for event in rows
        if event["side"] == "BUY" and str(event["strategy"]) in TARGETS
    }
    peers = PeerStrengthFeatures(market, dates)
    peers.precompute(entry_pairs)
    state = _build_state_timeline(dates, sources, market=market)
    date_index = {current: index for index, current in enumerate(dates)}
    density: dict[tuple[date, str], int] = defaultdict(int)
    for trading_date, rows in events.items():
        for event in rows:
            if event["side"] == "BUY":
                density[(trading_date, str(event["strategy"]))] += 1

    common = dict(
        market=market,
        dates=dates,
        source_results=sources,
        weights=weights,
        max_positions=18,
        switch_mode="strict",
        initial_cash=INITIAL_CASH,
    )

    def callback(variant: Variant):
        targets = set(TARGETS)

        def fraction(strategy: str, trading_date: date, symbol: str, source_fraction: float) -> float:
            if strategy not in targets:
                return source_fraction
            _score, hot = _activity_parts(activity, CURRENT, trading_date, symbol)
            if not hot:
                multiplier = variant.ordinary
            else:
                peer = peers.get(trading_date, symbol)
                confirmed = (
                    peer["peer_median20_pct"] >= variant.peer_median20_pct
                    and peer["peer_breadth"] >= variant.peer_breadth
                )
                multiplier = variant.confirmed_hot if confirmed else variant.isolated_hot
            offset = date_index[trading_date]
            strong = bool(state.bull_current[offset] or state.bull_breadth[offset])
            if strong and density[(trading_date, strategy)] >= variant.minimum_signals:
                multiplier *= variant.strong_boost
            return min(1.0, max(0.0, source_fraction * multiplier))

        return fraction

    baseline_variant = Variant("current", 0.15, 1.15, 1.45, 1.45, 1.0)
    baseline_result = run_variant(
        FINAL_RULE,
        **common,
        entry_fraction=callback(baseline_variant),
        max_position_fraction=0.15,
    )
    baseline = metrics(baseline_result, dates)
    variants = []
    for cap in (0.18, 0.20):
        for ordinary in (1.35, 1.50, 1.75):
            for isolated in (1.45, 1.60):
                for confirmed in (1.75, 2.00):
                    for boost in (1.00, 1.10, 1.20):
                        variants.append(
                            Variant(
                                f"cap{int(cap*100)}_o{ordinary:.2f}_i{isolated:.2f}_p{confirmed:.2f}_b{boost:.2f}",
                                cap,
                                ordinary,
                                isolated,
                                confirmed,
                                boost,
                            )
                        )
    rows = []
    for index, variant in enumerate(variants, 1):
        result = run_variant(
            FINAL_RULE,
            **common,
            entry_fraction=callback(variant),
            max_position_fraction=variant.cap,
        )
        row = {"variant": asdict(variant), "metrics": metrics(result, dates)}
        rows.append(row)
        if index % 12 == 0:
            metric = row["metrics"]
            print(
                f"[{index:02d}/{len(variants):02d}] {variant.name} "
                f"train={metric['train']['return_pct']:+.2f}% hold={metric['holdout']['return_pct']:+.2f}% "
                f"total={metric['total_return_pct']:+.2f}% dd={metric['max_drawdown_pct']:.2f}%",
                flush=True,
            )
    ranked = sorted(rows, key=_key, reverse=True)
    robust = [
        row
        for row in ranked
        if row["metrics"]["holdout"]["return_pct"] >= baseline["holdout"]["return_pct"] * 0.98
        and row["metrics"]["max_drawdown_pct"] <= 12.5
    ]
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "baseline": baseline,
        "results": rows,
        "best_by_train": ranked[0],
        "best_robust": robust[0] if robust else None,
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = [
        "# 收益扩张：行业同向、活跃度、仓位和状态联合优化",
        "",
        "行业层使用T-1之前60日共振最接近的30只股票作为时点主题代理；没有把2026年的行业标签倒填历史。参数按训练期收益、胜率、回撤、PF排序，留出期只作验收。",
        "",
        f"基准：训练{baseline['train']['return_pct']:+.2f}%，留出{baseline['holdout']['return_pct']:+.2f}%，完整{baseline['total_return_pct']:+.2f}%，回撤{baseline['max_drawdown_pct']:.2f}%，PF {baseline['profit_factor']:.3f}。",
        "",
        "|方案|训练|留出|重点期|完整|胜率|回撤|PF|平均仓位|",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in ranked[:15]:
        metric = row["metrics"]
        lines.append(
            f"|{row['variant']['name']}|{metric['train']['return_pct']:+.2f}%|{metric['holdout']['return_pct']:+.2f}%|{metric['focus']['return_pct']:+.2f}%|{metric['total_return_pct']:+.2f}%|{metric['win_rate_pct']:.2f}%|{metric['max_drawdown_pct']:.2f}%|{metric['profit_factor']:.3f}|{metric['average_exposure_pct']:.2f}%|"
        )
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(json.dumps(payload["best_robust"], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
