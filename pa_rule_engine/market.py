from __future__ import annotations

import math
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .config import AppConfig
from .data import FetchResult
from .models import AnalysisResult, StrategyCandidate
from .price_action_priority import (
    PRICE_ACTION_PRIORITY_STRATEGIES,
    PriceActionPriority,
    price_action_priority,
)
from .service import AnalysisService
from .universe import (
    EastMoneyUniverseProvider,
    EquitySnapshot,
    is_main_board_symbol,
    price_limit_filter_pct,
)


@dataclass(frozen=True)
class RankedOpportunity:
    snapshot: EquitySnapshot
    result: AnalysisResult
    price_action: PriceActionPriority | None = None

    @property
    def plan(self):
        return self.result.primary.plan

    def to_dict(self) -> dict[str, Any]:
        payload = {"snapshot": self.snapshot.to_dict(), "analysis": self.result.to_dict()}
        if self.price_action is not None:
            payload["selection_priority"] = {
                "kind": "price_action",
                **self.price_action.to_dict(),
            }
        return payload


@dataclass(frozen=True)
class MarketScanResult:
    scanned_at: datetime
    timeframe: str
    bar_time: datetime | None
    universe_size: int
    analyzed: int
    preliminary_candidates: int
    confirmed: int
    error_count: int
    duration_seconds: float
    opportunities: tuple[RankedOpportunity, ...]
    errors: tuple[tuple[str, str], ...] = ()
    liquidity_filtered: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "scanned_at": self.scanned_at.isoformat(timespec="seconds"),
            "timeframe": self.timeframe,
            "bar_time": self.bar_time.isoformat(timespec="minutes") if self.bar_time else None,
            "universe_size": self.universe_size,
            "analyzed": self.analyzed,
            "preliminary_candidates": self.preliminary_candidates,
            "confirmed": self.confirmed,
            "error_count": self.error_count,
            "duration_seconds": round(self.duration_seconds, 2),
            "liquidity_filtered": self.liquidity_filtered,
            "opportunities": [item.to_dict() for item in self.opportunities],
            "errors": [{"symbol": symbol, "error": error} for symbol, error in self.errors],
        }


class MarketWideScanner:
    def __init__(
        self,
        config: AppConfig,
        service: AnalysisService | None = None,
        universe_provider: EastMoneyUniverseProvider | None = None,
    ) -> None:
        self.config = config
        self.service = service or AnalysisService(config)
        self.universe_provider = universe_provider or EastMoneyUniverseProvider(
            cache_hours=config.market_scan.universe_cache_hours
        )
        self.last_universe: tuple[EquitySnapshot, ...] = ()
        self.last_fetches: dict[str, FetchResult] = {}

    def latest_closed_bar_time(self, timeframe: str | None = None) -> datetime:
        """Cheap probe used by the loop to avoid rescanning an unchanged bar."""
        fetched = self.service.fetch_main(
            "600000", timeframe=timeframe or self.config.market_scan.timeframe, bars=80
        )
        if not fetched.bars:
            raise ValueError("基准标的没有已收盘K线")
        return fetched.bars[-1].time

    def scan(
        self,
        *,
        timeframe: str | None = None,
        top_n: int | None = None,
        workers: int | None = None,
        max_symbols: int | None = None,
        include_chinext: bool = False,
        include_star_market: bool = False,
        main_board_first: bool = False,
        priority_strategy: str | None = None,
        progress: bool = True,
    ) -> MarketScanResult:
        started = time.monotonic()
        tf = timeframe or self.config.market_scan.timeframe
        settings = self.config.market_scan
        top = top_n or settings.top_n
        worker_count = workers or settings.workers
        fetch_equities = getattr(self.universe_provider, "fetch_equities", None)
        if fetch_equities is not None:
            universe_source = fetch_equities(
                include_chinext=include_chinext,
                include_star_market=include_star_market,
                exclude_st=settings.exclude_st,
                exclude_new=settings.exclude_new,
                # Same-day amount is incomplete when the list is cached near
                # the open. Liquidity is checked against the latest closed
                # daily bar below, never against an intraday partial total.
                min_amount=0.0,
            )
        else:  # Compatibility with small test/dummy universe providers.
            universe_source = self.universe_provider.fetch_main_board(
                exclude_st=settings.exclude_st,
                exclude_new=settings.exclude_new,
                min_amount=0.0,
            )
        universe = list(universe_source)
        if max_symbols is not None:
            universe = universe[: max(1, max_symbols)]
        self.last_universe = tuple(universe)
        if progress:
            source = getattr(self.universe_provider, "last_source", "unknown")
            source_cn = {"live": "实时列表", "cache": "本地缓存", "stale_cache": "过期缓存"}.get(
                source, source
            )
            confirmation = self.service.confirmation_timeframe_for(tf)
            confirmation_text = (
                f"随后用 {confirmation} 复核潜在候选"
                if confirmation
                else "日K为最高周期，候选将直接进入可执行性复核"
            )
            print(
                f"权限内股票池：{len(universe)} 只（{source_cn}）；第一阶段扫描 {tf}，"
                f"并发={worker_count}，{confirmation_text}。"
            )
            warning = getattr(self.universe_provider, "last_warning", None)
            if warning:
                print(f"  [股票池警告] {warning}")

        fetched_by_symbol: dict[str, FetchResult] = {}
        preliminary: list[tuple[EquitySnapshot, AnalysisResult, int]] = []
        errors: list[tuple[str, str]] = []
        analyzed_bar_times: list[datetime] = []
        liquidity_filtered = 0

        def first_stage(snapshot: EquitySnapshot):
            fetched = self.service.fetch_main(snapshot.symbol, timeframe=tf)
            latest_amount = float(fetched.bars[-1].amount) if fetched.bars else 0.0
            if settings.min_amount > 0 and latest_amount < settings.min_amount:
                return snapshot, fetched, None
            result = self.service.analyze_fetch(fetched, use_confirmation=False)
            return snapshot, fetched, result

        with ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix="pa-market") as pool:
            futures = {pool.submit(first_stage, item): item for item in universe}
            for completed, future in enumerate(as_completed(futures), 1):
                snapshot = futures[future]
                try:
                    item, fetched, result = future.result()
                    fetched_by_symbol[item.symbol] = fetched
                    if fetched.bars:
                        analyzed_bar_times.append(fetched.bars[-1].time)
                    if result is None:
                        liquidity_filtered += 1
                    else:
                        score = _potential_score(result)
                        if score is not None and score >= self.config.rules.min_trade_score - 10:
                            preliminary.append((item, result, score))
                except Exception as exc:  # noqa: BLE001
                    errors.append((snapshot.symbol, str(exc)))
                if progress and (completed % 100 == 0 or completed == len(universe)):
                    print(
                        f"  初筛进度 {completed}/{len(universe)}，"
                        f"潜在候选={len(preliminary)}，失败={len(errors)}"
                    )

        preliminary.sort(key=lambda item: (item[2], item[0].amount), reverse=True)
        # Kept in memory only.  The strict portfolio router uses these already
        # fetched, date-closed histories for breadth/crowding/small-cap signals,
        # avoiding a second market-wide network pass and any date mismatch.
        self.last_fetches = dict(fetched_by_symbol)
        confirmation_limit = settings.confirmation_limit
        if confirmation_limit:
            preliminary = preliminary[: max(top, confirmation_limit)]
        confirmation = self.service.confirmation_timeframe_for(tf)
        if progress:
            if confirmation:
                print(
                    f"第二阶段：对 {len(preliminary)} 只潜在候选执行 {confirmation} 高周期确认。"
                )
            else:
                print(f"第二阶段：对 {len(preliminary)} 只日K潜在候选执行交易可行性复核。")

        confirmed: list[RankedOpportunity] = []

        def second_stage(item: tuple[EquitySnapshot, AnalysisResult, int]):
            snapshot, _result, _score = item
            fetched = fetched_by_symbol[snapshot.symbol]
            result = self.service.analyze_fetch(fetched, use_confirmation=True)
            return snapshot, result

        if confirmation:
            with ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix="pa-confirm") as pool:
                futures = {pool.submit(second_stage, item): item[0] for item in preliminary}
                for future in as_completed(futures):
                    snapshot = futures[future]
                    try:
                        item, result = future.result()
                        if _is_executable(
                            result,
                            item,
                            settings.long_only,
                            settings.exclude_price_limits,
                            settings.min_raw_trade_score,
                        ):
                            confirmed.append(RankedOpportunity(item, result))
                    except Exception as exc:  # noqa: BLE001
                        errors.append((snapshot.symbol, f"高周期确认失败：{exc}"))
        else:
            for snapshot, result, _score in preliminary:
                if _is_executable(
                    result,
                    snapshot,
                    settings.long_only,
                    settings.exclude_price_limits,
                    settings.min_raw_trade_score,
                ):
                    confirmed.append(RankedOpportunity(snapshot, result))

        confirmed = _rank_confirmed(
            confirmed,
            fetched_by_symbol,
            priority_strategy=priority_strategy,
        )
        if main_board_first:
            main_candidates = [
                item for item in confirmed if is_main_board_symbol(item.snapshot.symbol)
            ]
            extra_candidates = [
                item for item in confirmed if not is_main_board_symbol(item.snapshot.symbol)
            ]
            # Preserve the original main-board Top N and append a separate spare
            # list. New boards therefore cannot push an old candidate off-screen.
            chosen = tuple(main_candidates[:top] + extra_candidates[:top])
        else:
            chosen = tuple(confirmed[:top])
        duration = time.monotonic() - started
        return MarketScanResult(
            scanned_at=datetime.now(),
            timeframe=tf,
            bar_time=max(analyzed_bar_times) if analyzed_bar_times else None,
            universe_size=len(universe),
            analyzed=len(fetched_by_symbol),
            preliminary_candidates=len(preliminary),
            confirmed=len(confirmed),
            error_count=len(errors),
            duration_seconds=duration,
            opportunities=chosen,
            errors=tuple(errors[:100]),
            liquidity_filtered=liquidity_filtered,
        )

    def reanalyze_cached(
        self,
        base_result: MarketScanResult,
        *,
        top_n: int | None = None,
        workers: int | None = None,
        main_board_first: bool = False,
        priority_strategy: str | None = None,
    ) -> MarketScanResult:
        """Re-score the just-fetched market after an automatic route change.

        The route decision needs the full-market cross section, so it is only
        known after the first pass.  Reusing the already aligned closed bars
        avoids a second network scan while still generating candidates from
        the newly selected strategy engine.
        """

        started = time.monotonic()
        top = top_n or self.config.market_scan.top_n
        worker_count = workers or self.config.market_scan.workers
        snapshot_map = {item.symbol: item for item in self.last_universe}
        confirmed: list[RankedOpportunity] = []
        errors: list[tuple[str, str]] = []
        liquidity_filtered = 0

        def analyze(symbol: str):
            snapshot = snapshot_map[symbol]
            fetched = self.last_fetches[symbol]
            latest_amount = float(fetched.bars[-1].amount) if fetched.bars else 0.0
            if (
                self.config.market_scan.min_amount > 0
                and latest_amount < self.config.market_scan.min_amount
            ):
                return snapshot, None
            return snapshot, self.service.analyze_fetch(
                fetched, use_confirmation=True
            )

        symbols = [
            symbol for symbol in self.last_fetches if symbol in snapshot_map
        ]
        with ThreadPoolExecutor(
            max_workers=worker_count, thread_name_prefix="pa-route-rescore"
        ) as pool:
            futures = {pool.submit(analyze, symbol): symbol for symbol in symbols}
            for future in as_completed(futures):
                symbol = futures[future]
                try:
                    snapshot, result = future.result()
                    if result is None:
                        liquidity_filtered += 1
                    elif _is_executable(
                        result,
                        snapshot,
                        self.config.market_scan.long_only,
                        self.config.market_scan.exclude_price_limits,
                        self.config.market_scan.min_raw_trade_score,
                    ):
                        confirmed.append(RankedOpportunity(snapshot, result))
                except Exception as exc:  # noqa: BLE001
                    errors.append((symbol, f"切换策略后复核失败：{exc}"))

        confirmed = _rank_confirmed(
            confirmed,
            self.last_fetches,
            priority_strategy=priority_strategy,
        )
        if main_board_first:
            main_candidates = [
                item for item in confirmed if is_main_board_symbol(item.snapshot.symbol)
            ]
            extra_candidates = [
                item for item in confirmed if not is_main_board_symbol(item.snapshot.symbol)
            ]
            chosen = tuple(main_candidates[:top] + extra_candidates[:top])
        else:
            chosen = tuple(confirmed[:top])
        return MarketScanResult(
            scanned_at=datetime.now(),
            timeframe=base_result.timeframe,
            bar_time=base_result.bar_time,
            universe_size=base_result.universe_size,
            analyzed=len(symbols),
            preliminary_candidates=len(confirmed),
            confirmed=len(confirmed),
            error_count=base_result.error_count + len(errors),
            duration_seconds=base_result.duration_seconds
            + (time.monotonic() - started),
            opportunities=chosen,
            errors=tuple([*base_result.errors, *errors][:100]),
            liquidity_filtered=max(
                base_result.liquidity_filtered, liquidity_filtered
            ),
        )


def _potential_score(result: AnalysisResult) -> int | None:
    candidates: list[StrategyCandidate] = [
        item for item in result.candidates if item.plan is not None and not item.blockers
    ]
    return max((item.score for item in candidates), default=None)


def _is_executable(
    result: AnalysisResult,
    snapshot: EquitySnapshot,
    long_only: bool,
    exclude_price_limits: bool,
    min_raw_trade_score: int = 0,
) -> bool:
    if not result.opportunity or result.primary.plan is None:
        return False
    if long_only and result.primary.plan.direction != "long":
        return False
    if exclude_price_limits and abs(snapshot.pct_change) >= price_limit_filter_pct(
        snapshot.symbol
    ):
        return False
    raw_score = result.primary.raw_score
    if min_raw_trade_score > 0 and (
        raw_score is None or int(raw_score) < min_raw_trade_score
    ):
        return False
    return True


def _rank_key(item: RankedOpportunity) -> tuple[float, float, float, float]:
    plan = item.result.primary.plan
    rr = plan.reward_r1 if plan else 0.0
    liquidity = math.log10(max(1.0, item.snapshot.amount))
    return (float(item.result.primary.score), liquidity, rr, -abs(item.snapshot.pct_change))


def _rank_confirmed(
    confirmed: list[RankedOpportunity],
    fetched_by_symbol: dict[str, FetchResult],
    *,
    priority_strategy: str | None,
) -> list[RankedOpportunity]:
    """Rank eligible candidates without changing the original entry gate."""

    if priority_strategy not in PRICE_ACTION_PRIORITY_STRATEGIES:
        return sorted(confirmed, key=_rank_key, reverse=True)
    enriched: list[RankedOpportunity] = []
    for item in confirmed:
        fetched = fetched_by_symbol.get(item.snapshot.symbol)
        overlay = price_action_priority(fetched.bars if fetched is not None else ())
        enriched.append(RankedOpportunity(item.snapshot, item.result, overlay))
    return sorted(
        enriched,
        key=lambda item: (
            float(item.price_action.score if item.price_action is not None else -999.0),
            *_rank_key(item),
        ),
        reverse=True,
    )
