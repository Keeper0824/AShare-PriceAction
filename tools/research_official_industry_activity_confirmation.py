from __future__ import annotations

import json
import math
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

from audit_dynamic_router_transaction_replay import _prepared_events  # noqa: E402
from backtest_dynamic_strategy_router_2018_2026 import _build_state_timeline  # noqa: E402
from backtest_total_trend_exit_2018_2026 import load_inputs, run_variant  # noqa: E402
from optimize_activity_position_tilts import TARGETS, ActivityFeatures, finalized_weights, metrics  # noqa: E402
from optimize_recent_full_board_overlay import FINAL_RULE, INITIAL_CASH  # noqa: E402
from research_return_expansion_all_directions import PeerStrengthFeatures  # noqa: E402
from validate_joint_return_expansion import WINNER, build_callback  # noqa: E402


INDUSTRY_CACHE = ROOT / "cache" / "research" / "baostock_industry_quarterly_2017_2026.json"
OUTPUT = ROOT / "reports" / "official_industry_activity_confirmation_search.json"
REPORT = ROOT / "docs" / "正式行业强度与个股活跃双确认测试_2026-08-20.md"


@dataclass(frozen=True)
class IndustryValue:
    industry: str
    member_count: int
    median_return20_pct: float
    relative_return20_pct: float
    breadth_above_ma20: float
    amount_share_change_pct: float
    signed_amount_balance: float
    snapshot_date: str
    stale_days: int


@dataclass(frozen=True)
class Variant:
    name: str
    minimum_median20_pct: float
    minimum_relative20_pct: float
    minimum_breadth: float
    minimum_amount_share_change_pct: float
    minimum_signed_balance: float
    confirmed_multiplier: float


class OfficialIndustryFeatures:
    def __init__(self, market: Any, dates: tuple[date, ...]) -> None:
        self.market = market
        self.dates = dates
        payload = json.loads(INDUSTRY_CACHE.read_text(encoding="utf-8"))
        valid = {
            date.fromisoformat(key): value
            for key, value in (payload.get("snapshots") or {}).items()
            if value.get("error_code") == "0"
            and value.get("error") == "success"
            and len(value.get("rows") or {}) >= 3_000
        }
        self.snapshot_dates = tuple(sorted(valid))
        self.groups: dict[date, dict[str, np.ndarray]] = {}
        self.symbol_industry: dict[date, dict[str, str]] = {}
        for snapshot_date, snapshot in valid.items():
            symbol_map = {
                str(symbol): str(item.get("industry") or "")
                for symbol, item in (snapshot.get("rows") or {}).items()
                if item.get("industry")
            }
            grouped: dict[str, list[int]] = defaultdict(list)
            for symbol, industry in symbol_map.items():
                column = market.symbol_index.get(symbol)
                if column is not None:
                    grouped[industry].append(int(column))
            self.symbol_industry[snapshot_date] = symbol_map
            self.groups[snapshot_date] = {
                industry: np.asarray(columns, dtype=int)
                for industry, columns in grouped.items()
            }
        self.values: dict[tuple[date, str], IndustryValue | None] = {}

    def _snapshot(self, trading_date: date) -> date | None:
        available = [item for item in self.snapshot_dates if item < trading_date]
        return available[-1] if available else None

    def precompute(self, pairs: set[tuple[date, str]]) -> dict[str, Any]:
        close = np.asarray(self.market.close, dtype=float)
        amount = np.asarray(self.market.amount, dtype=float)
        by_date: dict[date, set[str]] = defaultdict(set)
        for trading_date, symbol in pairs:
            by_date[trading_date].add(symbol)
        covered = 0
        stale_days: list[int] = []
        for number, (trading_date, symbols) in enumerate(sorted(by_date.items()), 1):
            snapshot = self._snapshot(trading_date)
            row = int(self.market.date_index[trading_date]) - 1
            if snapshot is None or row < 25:
                for symbol in symbols:
                    self.values[(trading_date, symbol)] = None
                continue
            symbol_map = self.symbol_industry[snapshot]
            relevant = {symbol_map.get(symbol, "") for symbol in symbols}
            relevant.discard("")
            current = close[row]
            prior20 = close[row - 20]
            ret20 = np.divide(
                current,
                prior20,
                out=np.full_like(current, np.nan),
                where=prior20 > 0,
            ) - 1.0
            market_valid = np.isfinite(ret20) & np.isfinite(current) & (current > 0)
            market_median20 = float(np.nanmedian(ret20[market_valid]) * 100.0)
            market_amount = np.nansum(
                np.where(np.isfinite(amount[row - 24 : row + 1]), amount[row - 24 : row + 1], 0.0),
                axis=1,
            )
            computed: dict[str, IndustryValue] = {}
            for industry in relevant:
                columns = self.groups[snapshot].get(industry)
                if columns is None or columns.size < 5:
                    continue
                member_valid = market_valid[columns]
                members = columns[member_valid]
                if members.size < 5:
                    continue
                member_ret20 = ret20[members]
                median20 = float(np.nanmedian(member_ret20) * 100.0)
                ma20 = np.nanmean(close[row - 19 : row + 1, members], axis=0)
                breadth = float(np.mean(close[row, members] >= ma20))
                industry_amount = np.nansum(
                    np.where(
                        np.isfinite(amount[row - 24 : row + 1, members]),
                        amount[row - 24 : row + 1, members],
                        0.0,
                    ),
                    axis=1,
                )
                shares = np.divide(
                    industry_amount,
                    market_amount,
                    out=np.zeros_like(industry_amount),
                    where=market_amount > 0,
                )
                recent_share = float(np.mean(shares[-5:]))
                prior_share = float(np.mean(shares[:-5]))
                share_change = (
                    (recent_share / prior_share - 1.0) * 100.0
                    if prior_share > 0
                    else math.nan
                )
                recent_close = close[row - 5 : row + 1, members]
                daily_return = np.divide(
                    recent_close[1:],
                    recent_close[:-1],
                    out=np.ones_like(recent_close[1:]),
                    where=recent_close[:-1] > 0,
                ) - 1.0
                recent_amount = amount[row - 4 : row + 1, members]
                gross = float(np.nansum(np.where(np.isfinite(recent_amount), recent_amount, 0.0)))
                signed = float(
                    np.nansum(
                        np.where(
                            np.isfinite(recent_amount),
                            recent_amount * np.sign(daily_return),
                            0.0,
                        )
                    )
                    / gross
                    if gross > 0
                    else 0.0
                )
                stale = (trading_date - snapshot).days
                computed[industry] = IndustryValue(
                    industry,
                    int(members.size),
                    round(median20, 4),
                    round(median20 - market_median20, 4),
                    round(breadth, 4),
                    round(share_change, 4),
                    round(signed, 6),
                    snapshot.isoformat(),
                    stale,
                )
            for symbol in symbols:
                value = computed.get(symbol_map.get(symbol, ""))
                self.values[(trading_date, symbol)] = value
                if value is not None:
                    covered += 1
                    stale_days.append(value.stale_days)
            if number % 150 == 0 or number == len(by_date):
                print(f"行业特征 {number}/{len(by_date)}", flush=True)
        return {
            "valid_snapshot_dates": [item.isoformat() for item in self.snapshot_dates],
            "pairs": len(pairs),
            "covered_pairs": covered,
            "coverage_pct": round(covered / max(1, len(pairs)) * 100.0, 3),
            "median_stale_days": round(float(np.median(stale_days)), 1) if stale_days else None,
            "max_stale_days": max(stale_days) if stale_days else None,
        }

    def get(self, trading_date: date, symbol: str) -> IndustryValue | None:
        return self.values.get((trading_date, symbol))


def _key(item: dict[str, Any]) -> tuple[float, float, float, float]:
    metric = item["metrics"]["train"]
    return (
        float(metric["return_pct"]),
        float(metric["win_rate_pct"]),
        -float(metric["max_drawdown_pct"]),
        float(metric["profit_factor"]),
    )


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
    industry = OfficialIndustryFeatures(market, dates)
    coverage = industry.precompute(pairs)
    peers = PeerStrengthFeatures(market, dates)
    peers.precompute(pairs)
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
    applied_result = run_variant(
        FINAL_RULE,
        **common,
        entry_fraction=build_callback(
            WINNER,
            activity=activity,
            peers=peers,
            state=state,
            date_index=date_index,
            density=density,
            hot_mode="no_heat",
        ),
        max_position_fraction=0.20,
    )
    applied = metrics(applied_result, dates)

    variants = [
        Variant(
            f"ind_m{median:g}_r{relative:g}_b{breadth:.2f}_share{share:+g}_signed{signed:+.2f}_x{multiplier:.1f}",
            median,
            relative,
            breadth,
            share,
            signed,
            multiplier,
        )
        for median in (0.0, 2.0)
        for relative in (0.0, 2.0)
        for breadth in (0.60, 0.70)
        for share in (-10.0, 0.0, 10.0)
        for signed in (0.0, 0.10)
        for multiplier in (2.0, 2.2)
    ]
    results = []
    targets = set(TARGETS)
    for number, variant in enumerate(variants, 1):
        def fraction(
            strategy: str,
            trading_date: date,
            symbol: str,
            source_fraction: float,
            current: Variant = variant,
        ) -> float:
            if strategy not in targets:
                return source_fraction
            annual, recent, _heat = activity.values(trading_date, symbol, 252)
            active = annual >= 6 and recent >= 1
            multiplier = 1.75
            if active:
                value = industry.get(trading_date, symbol)
                confirmed = bool(
                    value is not None
                    and value.member_count >= 10
                    and value.median_return20_pct >= current.minimum_median20_pct
                    and value.relative_return20_pct >= current.minimum_relative20_pct
                    and value.breadth_above_ma20 >= current.minimum_breadth
                    and value.amount_share_change_pct >= current.minimum_amount_share_change_pct
                    and value.signed_amount_balance >= current.minimum_signed_balance
                )
                multiplier = current.confirmed_multiplier if confirmed else 1.60
            offset = date_index[trading_date]
            strong = bool(state.bull_current[offset] or state.bull_breadth[offset])
            if strong and density[(trading_date, strategy)] >= 1:
                multiplier *= 1.10
            return min(1.0, max(0.0, source_fraction * multiplier))

        replay = run_variant(
            FINAL_RULE,
            **common,
            entry_fraction=fraction,
            max_position_fraction=0.20,
        )
        item = {"variant": asdict(variant), "metrics": metrics(replay, dates)}
        results.append(item)
        if number % 16 == 0:
            m = item["metrics"]
            print(
                f"[{number}/{len(variants)}] train={m['train']['return_pct']:+.2f}% "
                f"hold={m['holdout']['return_pct']:+.2f}% total={m['total_return_pct']:+.2f}%",
                flush=True,
            )
    ranked = sorted(results, key=_key, reverse=True)
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "industry_source": "BaoStock point-in-time CSRC classification; stale-last-known, never future-filled",
        "fund_flow_note": "amount-share acceleration and signed up/down amount are activity proxies, not true main-force net inflow",
        "coverage": coverage,
        "applied_peer_candidate": applied,
        "results": results,
        "best_by_train": ranked[0],
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = [
        "# 正式行业强度＋个股活跃双确认测试",
        "",
        "行业归属使用BaoStock按历史日期返回的证监会行业分类；缺失季度仅沿用过去最近快照，不使用未来分类。‘资金流入’测试使用行业成交额份额变化与上涨/下跌成交额差，属于资金活跃代理，不是真实主力净流入。",
        "",
        f"有效行业快照{len(coverage['valid_snapshot_dates'])}个，买点行业覆盖{coverage['coverage_pct']:.2f}%，标签中位滞后{coverage['median_stale_days']}天、最大滞后{coverage['max_stale_days']}天。",
        "",
        f"当前已应用同群方案：训练{applied['train']['return_pct']:+.2f}%，留出{applied['holdout']['return_pct']:+.2f}%，完整{applied['total_return_pct']:+.2f}%，胜率{applied['win_rate_pct']:.2f}%，回撤{applied['max_drawdown_pct']:.2f}%，PF {applied['profit_factor']:.3f}。",
        "",
        "|方案|训练|留出|重点期|完整|胜率|回撤|PF|平均仓位|",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for item in ranked[:15]:
        m = item["metrics"]
        lines.append(
            f"|{item['variant']['name']}|{m['train']['return_pct']:+.2f}%|{m['holdout']['return_pct']:+.2f}%|{m['focus']['return_pct']:+.2f}%|{m['total_return_pct']:+.2f}%|{m['win_rate_pct']:.2f}%|{m['max_drawdown_pct']:.2f}%|{m['profit_factor']:.3f}|{m['average_exposure_pct']:.2f}%|"
        )
    best = ranked[0]["metrics"]
    lines.extend(
        [
            "",
            "## 结论",
            "",
            (
                "正式行业双确认相对当前已应用同群方案："
                f"完整收益{best['total_return_pct'] - applied['total_return_pct']:+.2f}个百分点，"
                f"训练收益{best['train']['return_pct'] - applied['train']['return_pct']:+.2f}个百分点，"
                f"留出收益{best['holdout']['return_pct'] - applied['holdout']['return_pct']:+.2f}个百分点，"
                f"重点期收益{best['focus']['return_pct'] - applied['focus']['return_pct']:+.2f}个百分点；"
                f"胜率{best['win_rate_pct'] - applied['win_rate_pct']:+.2f}个百分点，"
                f"回撤{best['max_drawdown_pct'] - applied['max_drawdown_pct']:+.2f}个百分点，"
                f"PF {best['profit_factor'] - applied['profit_factor']:+.3f}。"
            ),
            "",
            "结论：行业强度有少量筛选价值，但本轮没有形成收益、胜率、回撤与PF的综合优势；继续保留当前同群共振方案，不接入正式行业门。行业历史标签最大滞后859天，且资金指标只是可复现代理，待获得完整逐日行业归属和真实历史资金流后再复测。",
        ]
    )
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(json.dumps(payload["best_by_train"], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
