from __future__ import annotations

import json
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable

import numpy as np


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
    Variant as ActivityVariant,
    _activity_parts,
    finalized_weights,
    metrics,
)
from optimize_recent_full_board_overlay import FINAL_RULE, INITIAL_CASH  # noqa: E402
from research_stock_activity_overlays_2018_2026 import _period  # noqa: E402


OUTPUT = ROOT / "reports" / "return_expansion_all_directions_2018_2026.json"
REPORT = ROOT / "docs" / "收益扩张七方向单因素测试_2026-08-20.md"
TRAIN_END = date(2025, 9, 30)
HOLDOUT_START = date(2025, 10, 1)
FOCUS_START = date(2024, 10, 10)
LOW_EXPOSURE_START = date(2022, 1, 1)
LOW_EXPOSURE_END = date(2024, 12, 31)
CURRENT = ActivityVariant(
    "current_base115_hot145",
    "vote2",
    6,
    400,
    1.45,
    1.15,
    0.0,
    TARGETS,
)


@dataclass(frozen=True)
class TestCase:
    family: str
    name: str
    parameters: dict[str, Any]


class PeerStrengthFeatures:
    """Point-in-time co-moving peer strength used as an industry/theme proxy.

    Each entry on T clusters only that stock's 30 most correlated peers from
    the preceding 60 sessions ending T-1.  This avoids applying today's named
    industry classification to the past, while still testing whether a signal
    works better when its economic/theme neighborhood is strong.
    """

    def __init__(self, market: Any, dates: tuple[date, ...]) -> None:
        self.market = market
        self.rows = {current: max(0, int(market.date_index[current]) - 1) for current in dates}
        self.values: dict[tuple[date, str], dict[str, float]] = {}

    def precompute(self, pairs: set[tuple[date, str]]) -> None:
        grouped: dict[date, list[str]] = defaultdict(list)
        for trading_date, symbol in pairs:
            grouped[trading_date].append(symbol)
        close = np.asarray(self.market.close, dtype=float)
        for index, (trading_date, symbols) in enumerate(sorted(grouped.items()), 1):
            row = self.rows[trading_date]
            if row < 65:
                continue
            start = row - 59
            window_close = close[start - 1 : row + 1]
            returns = np.divide(
                window_close[1:],
                window_close[:-1],
                out=np.full_like(window_close[1:], np.nan),
                where=window_close[:-1] > 0,
            ) - 1.0
            finite = np.isfinite(returns)
            counts = finite.sum(axis=0)
            means = np.divide(
                np.nansum(returns, axis=0),
                counts,
                out=np.zeros(returns.shape[1], dtype=float),
                where=counts > 0,
            )
            centered = np.where(finite, returns - means, 0.0)
            norms = np.sqrt(np.sum(centered * centered, axis=0))
            standardized = np.divide(
                centered,
                norms,
                out=np.zeros_like(centered),
                where=norms > 1e-12,
            )
            prior20 = close[row - 20]
            now = close[row]
            ret20 = np.divide(
                now,
                prior20,
                out=np.full_like(now, np.nan),
                where=prior20 > 0,
            ) - 1.0
            ma20 = np.nanmean(close[row - 19 : row + 1], axis=0)
            above = np.isfinite(now) & np.isfinite(ma20) & (now > ma20)
            valid_peer = (counts >= 45) & np.isfinite(ret20) & np.isfinite(now) & (now > 0)
            for symbol in set(symbols):
                column = self.market.symbol_index.get(symbol)
                if column is None or counts[column] < 45 or norms[column] <= 1e-12:
                    continue
                correlations = standardized.T @ standardized[:, column]
                correlations[column] = -2.0
                correlations[~valid_peer] = -2.0
                candidate_indices = np.argpartition(correlations, -30)[-30:]
                candidate_indices = candidate_indices[correlations[candidate_indices] >= 0.25]
                if candidate_indices.size < 8:
                    continue
                self.values[(trading_date, symbol)] = {
                    "peer_median20_pct": float(np.nanmedian(ret20[candidate_indices]) * 100.0),
                    "peer_breadth": float(np.mean(above[candidate_indices])),
                    "peer_count": float(candidate_indices.size),
                    "median_correlation": float(np.nanmedian(correlations[candidate_indices])),
                }
            if index % 250 == 0 or index == len(grouped):
                print(f"同群强度 {index}/{len(grouped)}", flush=True)

    def get(self, trading_date: date, symbol: str) -> dict[str, float]:
        return self.values.get(
            (trading_date, symbol),
            {
                "peer_median20_pct": -999.0,
                "peer_breadth": 0.0,
                "peer_count": 0.0,
                "median_correlation": 0.0,
            },
        )


def activity_fraction(
    features: ActivityFeatures,
    *,
    cold: float = 1.15,
    hot: float = 1.45,
    extra_multiplier: Callable[[str, date, str, bool], float] | None = None,
) -> Callable[[str, date, str, float], float]:
    targets = set(TARGETS)

    def fraction(strategy: str, trading_date: date, symbol: str, source_fraction: float) -> float:
        if strategy not in targets:
            return source_fraction
        _score, is_hot = _activity_parts(features, CURRENT, trading_date, symbol)
        multiplier = hot if is_hot else cold
        if extra_multiplier is not None:
            multiplier *= float(extra_multiplier(strategy, trading_date, symbol, is_hot))
        return min(1.0, max(0.0, source_fraction * multiplier))

    return fraction


def compact(result: dict[str, Any], dates: tuple[date, ...]) -> dict[str, Any]:
    output = metrics(result, dates)
    output["low_exposure_2022_2024"] = _period(
        result, LOW_EXPOSURE_START, LOW_EXPOSURE_END
    )
    output["annualized_pct"] = result.get("annualized_pct")
    output["tail_exits"] = result.get("trend_tail_exits", 0)
    output["tail_partials"] = result.get("trend_tail_partials", 0)
    return output


def rank_key(item: dict[str, Any]) -> tuple[float, float, float, float]:
    metric = item["metrics"]["train"]
    return (
        float(metric["return_pct"]),
        float(metric["win_rate_pct"]),
        -float(metric["max_drawdown_pct"]),
        float(metric["profit_factor"]),
    )


def write_report(payload: dict[str, Any]) -> None:
    baseline = payload["baseline"]["metrics"]
    lines = [
        "# 收益扩张七方向：单因素测试",
        "",
        f"生成时间：{payload['generated_at']}",
        "",
        "## 基准",
        "",
        f"当前活跃仓位联合方案：累计收益{baseline['total_return_pct']:+.2f}%，胜率{baseline['win_rate_pct']:.2f}%，最大回撤{baseline['max_drawdown_pct']:.2f}%，PF {baseline['profit_factor']:.3f}，平均仓位{baseline['average_exposure_pct']:.2f}%。",
        "",
        "所有股票与市场特征只读取买入日T之前的T-1数据。‘同群强度’使用过去60日共同涨跌最接近的30只股票，是时点严格的行业/主题代理，不冒充正式行业分类。",
        "",
    ]
    by_family: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in payload["results"]:
        by_family[item["case"]["family"]].append(item)
    for family, rows in by_family.items():
        ranked = sorted(rows, key=rank_key, reverse=True)
        lines.extend(
            (
                f"## {family}",
                "",
                "|方案|训练期|留出期|重点期|2022-24|完整收益|胜率|回撤|PF|平均仓位|",
                "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
            )
        )
        for item in ranked[:12]:
            metric = item["metrics"]
            lines.append(
                f"|{item['case']['name']}|{metric['train']['return_pct']:+.2f}%|"
                f"{metric['holdout']['return_pct']:+.2f}%|{metric['focus']['return_pct']:+.2f}%|"
                f"{metric['low_exposure_2022_2024']['return_pct']:+.2f}%|"
                f"{metric['total_return_pct']:+.2f}%|{metric['win_rate_pct']:.2f}%|"
                f"{metric['max_drawdown_pct']:.2f}%|{metric['profit_factor']:.3f}|"
                f"{metric['average_exposure_pct']:.2f}%|"
            )
        lines.append("")
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    market, dates, sources, weights = load_inputs()
    weights = finalized_weights(market, dates, sources, weights)
    features = ActivityFeatures(market, dates)
    events = _prepared_events(sources, dates)
    entry_pairs = {
        (trading_date, str(event["symbol"]))
        for trading_date, day_events in events.items()
        for event in day_events
        if event["side"] == "BUY" and str(event["strategy"]) in TARGETS
    }
    peers = PeerStrengthFeatures(market, dates)
    peers.precompute(entry_pairs)
    state = _build_state_timeline(dates, sources, market=market)
    date_index = {current: index for index, current in enumerate(dates)}
    density: dict[tuple[date, str], int] = defaultdict(int)
    for trading_date, day_events in events.items():
        for event in day_events:
            if event["side"] == "BUY":
                density[(trading_date, str(event["strategy"]))] += 1

    common = {
        "market": market,
        "dates": dates,
        "source_results": sources,
        "weights": weights,
        "max_positions": 18,
        "switch_mode": "strict",
        "initial_cash": INITIAL_CASH,
    }
    current_fraction = activity_fraction(features)
    baseline = run_variant(
        FINAL_RULE,
        **common,
        entry_fraction=current_fraction,
        max_position_fraction=0.15,
    )
    results: list[dict[str, Any]] = []

    direct_cases: list[TestCase] = []
    for cap in (0.15, 0.18, 0.20):
        for cold in (1.15, 1.25, 1.35, 1.50, 1.75):
            for hot in (1.45, 1.60, 1.75, 2.00):
                if hot < cold:
                    continue
                direct_cases.append(
                    TestCase(
                        "直接增加仓位",
                        f"cap{int(cap*100)}_base{cold:.2f}_hot{hot:.2f}",
                        {"cap": cap, "cold": cold, "hot": hot},
                    )
                )
    for index, case in enumerate(direct_cases, 1):
        print(f"[直接仓位 {index}/{len(direct_cases)}] {case.name}", flush=True)
        replay = run_variant(
            FINAL_RULE,
            **common,
            entry_fraction=activity_fraction(
                features,
                cold=float(case.parameters["cold"]),
                hot=float(case.parameters["hot"]),
            ),
            max_position_fraction=float(case.parameters["cap"]),
        )
        results.append({"case": asdict(case), "metrics": compact(replay, dates)})

    peer_cases: list[TestCase] = []
    for median20 in (0.0, 2.0, 4.0):
        for breadth in (0.50, 0.60, 0.70):
            for confirmed_hot in (1.45, 1.60):
                for isolated_hot in (1.15, 1.30):
                    peer_cases.append(
                        TestCase(
                            "行业/主题同群强度＋个股活跃",
                            f"peer_r{median20:g}_b{breadth:.2f}_hot{confirmed_hot:.2f}_iso{isolated_hot:.2f}",
                            {
                                "median20": median20,
                                "breadth": breadth,
                                "confirmed_hot": confirmed_hot,
                                "isolated_hot": isolated_hot,
                            },
                        )
                    )
    for index, case in enumerate(peer_cases, 1):
        print(f"[同群强度 {index}/{len(peer_cases)}] {case.name}", flush=True)

        def peer_multiplier(
            _strategy: str,
            trading_date: date,
            symbol: str,
            is_hot: bool,
            params: dict[str, Any] = case.parameters,
        ) -> float:
            if not is_hot:
                return 1.0
            value = peers.get(trading_date, symbol)
            strong = (
                value["peer_median20_pct"] >= float(params["median20"])
                and value["peer_breadth"] >= float(params["breadth"])
            )
            desired = (
                float(params["confirmed_hot"])
                if strong
                else float(params["isolated_hot"])
            )
            return desired / 1.45

        replay = run_variant(
            FINAL_RULE,
            **common,
            entry_fraction=activity_fraction(features, extra_multiplier=peer_multiplier),
            max_position_fraction=0.15,
        )
        results.append({"case": asdict(case), "metrics": compact(replay, dates)})

    regime_cases: list[TestCase] = []
    for boost in (1.10, 1.20, 1.30, 1.45):
        for minimum_signals in (1, 2, 4):
            for normal in (1.00, 1.05):
                regime_cases.append(
                    TestCase(
                        "市场状态分级风险预算",
                        f"strong{boost:.2f}_density{minimum_signals}_normal{normal:.2f}",
                        {
                            "boost": boost,
                            "minimum_signals": minimum_signals,
                            "normal": normal,
                        },
                    )
                )
    for index, case in enumerate(regime_cases, 1):
        print(f"[状态仓位 {index}/{len(regime_cases)}] {case.name}", flush=True)

        def regime_multiplier(
            strategy: str,
            trading_date: date,
            _symbol: str,
            _is_hot: bool,
            params: dict[str, Any] = case.parameters,
        ) -> float:
            offset = date_index[trading_date]
            strong = bool(state.bull_current[offset] or state.bull_breadth[offset])
            enough = density[(trading_date, strategy)] >= int(params["minimum_signals"])
            return float(params["boost"] if strong and enough else params["normal"])

        replay = run_variant(
            FINAL_RULE,
            **common,
            entry_fraction=activity_fraction(features, extra_multiplier=regime_multiplier),
            max_position_fraction=0.15,
        )
        results.append({"case": asdict(case), "metrics": compact(replay, dates)})

    tail_cases = [
        TestCase(
            "趋势利润尾部",
            f"tp1_ma{period}_partial{int(partial*100)}",
            {"period": period, "partial": partial},
        )
        for period in (3, 5, 8, 10, 15)
        for partial in (0.0, 0.25, 0.50)
    ]
    for index, case in enumerate(tail_cases, 1):
        print(f"[利润尾部 {index}/{len(tail_cases)}] {case.name}", flush=True)
        replay = run_variant(
            FINAL_RULE,
            **common,
            entry_fraction=current_fraction,
            max_position_fraction=0.15,
            trend_tail_ma_period=int(case.parameters["period"]),
            trend_tail_partial_pct=float(case.parameters["partial"]),
        )
        results.append({"case": asdict(case), "metrics": compact(replay, dates)})

    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "period": {"start": dates[0].isoformat(), "end": dates[-1].isoformat()},
        "training_end": TRAIN_END.isoformat(),
        "holdout_start": HOLDOUT_START.isoformat(),
        "baseline": {
            "case": asdict(TestCase("基准", CURRENT.name, asdict(CURRENT))),
            "metrics": compact(baseline, dates),
        },
        "peer_method": {
            "point_in_time": True,
            "lookback_days": 60,
            "peer_count": 30,
            "minimum_correlation": 0.25,
            "named_industry": False,
        },
        "results": results,
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    write_report(payload)
    summary = {
        family: asdict_case
        for family, asdict_case in (
            (
                family,
                max(
                    (item for item in results if item["case"]["family"] == family),
                    key=rank_key,
                ),
            )
            for family in sorted({item["case"]["family"] for item in results})
        )
    }
    print(json.dumps({"output": str(OUTPUT), "report": str(REPORT), "best_by_family": summary}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
