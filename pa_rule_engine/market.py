from __future__ import annotations

import math
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Any, Sequence

from .config import AppConfig
from .data import FetchResult
from .models import AnalysisResult, Bar, StrategyCandidate
from .realtime import cn_now_naive
from .price_action_priority import (
    PRICE_ACTION_PRIORITY_STRATEGIES,
    PriceActionPriority,
    price_action_priority,
)
from .regulatory_guard import evaluate_regulatory_guard
from .service import AnalysisService
from .universe import (
    EastMoneyUniverseProvider,
    EquitySnapshot,
    _to_cn_naive,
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
    suspended_filtered: int = 0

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
            "suspended_filtered": self.suspended_filtered,
            "opportunities": [item.to_dict() for item in self.opportunities],
            "errors": [{"symbol": symbol, "error": error} for symbol, error in self.errors],
        }


def _validate_positive_int(name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} 必须为正整数（>= 1），收到：{value!r}")
    return value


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
        self._cache_lock = threading.RLock()
        self.last_universe: tuple[EquitySnapshot, ...] = ()
        self.last_fetches: dict[str, FetchResult] = {}

    def latest_closed_bar_time(self, timeframe: str | None = None) -> datetime:
        """Cheap probe used by the loop to avoid rescanning an unchanged bar."""
        fetched = self.service.fetch_main(
            "600000", timeframe=timeframe or self.config.market_scan.timeframe, bars=80
        )
        latest_closed = _latest_closed_bar(fetched)
        if latest_closed is None:
            raise ValueError("基准标的没有已收盘K线")
        return _to_cn_naive(latest_closed.time)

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
        index_bars: Sequence[Bar] | None = None,
        min_raw_trade_score: int | None = None,
        progress: bool = True,
    ) -> MarketScanResult:
        started = time.monotonic()
        tf = timeframe or self.config.market_scan.timeframe
        settings = self.config.market_scan
        effective_min_raw = (
            settings.min_raw_trade_score
            if min_raw_trade_score is None
            else int(min_raw_trade_score)
        )
        top = _validate_positive_int("top_n", settings.top_n if top_n is None else top_n)
        worker_count = _validate_positive_int(
            "workers", settings.workers if workers is None else workers
        )
        if max_symbols is not None:
            max_symbols = _validate_positive_int("max_symbols", max_symbols)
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
        dedup_universe: list[EquitySnapshot] = []
        seen_universe_syms: set[str] = set()
        for item in universe_source:
            sym_key = str(getattr(item, "symbol", "") or "").strip()
            if not sym_key or sym_key in seen_universe_syms:
                continue
            seen_universe_syms.add(sym_key)
            dedup_universe.append(item)
        universe = dedup_universe
        if max_symbols is not None:
            universe = universe[:max_symbols]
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

        scan_is_daily = str(tf or "").strip().lower() == "1d"

        def first_stage(snapshot: EquitySnapshot):
            fetched = self.service.fetch_main(snapshot.symbol, timeframe=tf)
            fresh_snap = _fresh_snapshot_from_fetch(snapshot, fetched, timeframe=tf)
            if _is_name_excluded(
                fresh_snap.name,
                exclude_st=settings.exclude_st,
                exclude_new=settings.exclude_new,
            ):
                return fresh_snap, fetched, "EXCLUDED"
            fetched_tf = str(getattr(fetched, "timeframe", "") or "").strip().lower()
            if scan_is_daily and fetched_tf in ("", "1d"):
                latest_closed = _latest_closed_bar(fetched)
                latest_amount = float(latest_closed.amount) if latest_closed is not None else 0.0
                if settings.min_amount > 0 and (
                    not math.isfinite(latest_amount) or latest_amount < settings.min_amount
                ):
                    return fresh_snap, fetched, None
            result = self.service.analyze_fetch(fetched, use_confirmation=False)
            return fresh_snap, fetched, result

        with ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix="pa-market") as pool:
            futures = {pool.submit(first_stage, item): item for item in universe}
            for completed, future in enumerate(as_completed(futures), 1):
                snapshot = futures[future]
                try:
                    item, fetched, result = future.result()
                    fetched_by_symbol[item.symbol] = fetched
                    latest_closed = _latest_closed_bar(fetched)
                    if latest_closed is not None:
                        analyzed_bar_times.append(_to_cn_naive(latest_closed.time))
                    if result == "EXCLUDED":
                        continue
                    if result is None:
                        liquidity_filtered += 1
                    else:
                        score = _potential_score(result, long_only=settings.long_only)
                        if score is not None and score >= self.config.rules.min_trade_score - 10:
                            preliminary.append((item, result, score))
                except Exception as exc:  # noqa: BLE001
                    errors.append((snapshot.symbol, str(exc)))
                if progress and (completed % 100 == 0 or completed == len(universe)):
                    print(
                        f"  初筛进度 {completed}/{len(universe)}，"
                        f"潜在候选={len(preliminary)}，失败={len(errors)}"
                    )

        preliminary.sort(
            key=lambda item: (
                -int(item[2]),
                -_safe_nonneg_float(getattr(item[0], "amount", None)),
                str(item[0].symbol),
            )
        )
        # Kept in memory only.  The strict portfolio router uses these already
        # fetched, date-closed histories for breadth/crowding/small-cap signals,
        # avoiding a second market-wide network pass and any date mismatch.
        ordered_fetches = {
            item.symbol: fetched_by_symbol[item.symbol]
            for item in universe
            if item.symbol in fetched_by_symbol
        }
        for sym_k, fetch_v in fetched_by_symbol.items():
            if sym_k not in ordered_fetches:
                ordered_fetches[sym_k] = fetch_v
        with self._cache_lock:
            self.last_universe = tuple(universe)
            self.last_fetches = ordered_fetches
        target_bar_date = _dominant_closed_bar_date(fetched_by_symbol)
        suspended_filtered = 0
        if target_bar_date is not None:
            active_prelim: list[tuple[EquitySnapshot, AnalysisResult, int]] = []
            for item_snap, item_res, item_score in preliminary:
                f_item = fetched_by_symbol.get(item_snap.symbol)
                latest_d = _latest_closed_bar_date(f_item)
                if latest_d is None or latest_d != target_bar_date:
                    suspended_filtered += 1
                    continue
                active_prelim.append((item_snap, item_res, item_score))
            preliminary = active_prelim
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
                            effective_min_raw,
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
                    effective_min_raw,
                ):
                    confirmed.append(RankedOpportunity(snapshot, result))

        confirmed = _rank_confirmed(
            confirmed,
            fetched_by_symbol,
            priority_strategy=priority_strategy,
            index_bars=index_bars,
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
        dominant_times = [
            t
            for t in analyzed_bar_times
            if target_bar_date is None or t.date() == target_bar_date
        ]
        scan_bar_time = (
            max(dominant_times)
            if dominant_times
            else (max(analyzed_bar_times) if analyzed_bar_times else None)
        )
        duration = time.monotonic() - started
        return MarketScanResult(
            scanned_at=cn_now_naive(datetime),
            timeframe=tf,
            bar_time=scan_bar_time,
            universe_size=len(universe),
            analyzed=len(fetched_by_symbol),
            preliminary_candidates=len(preliminary),
            confirmed=len(confirmed),
            error_count=len(errors),
            duration_seconds=duration,
            opportunities=chosen,
            errors=tuple(errors[:100]),
            liquidity_filtered=liquidity_filtered,
            suspended_filtered=suspended_filtered,
        )

    def reanalyze_cached(
        self,
        base_result: MarketScanResult,
        *,
        top_n: int | None = None,
        workers: int | None = None,
        main_board_first: bool = False,
        priority_strategy: str | None = None,
        index_bars: Sequence[Bar] | None = None,
        min_raw_trade_score: int | None = None,
    ) -> MarketScanResult:
        """Re-score the just-fetched market after an automatic route change.

        The route decision needs the full-market cross section, so it is only
        known after the first pass.  Reusing the already aligned closed bars
        avoids a second network scan while still generating candidates from
        the newly selected strategy engine.
        """

        started = time.monotonic()
        top = _validate_positive_int(
            "top_n", self.config.market_scan.top_n if top_n is None else top_n
        )
        worker_count = _validate_positive_int(
            "workers", self.config.market_scan.workers if workers is None else workers
        )
        effective_min_raw = (
            self.config.market_scan.min_raw_trade_score
            if min_raw_trade_score is None
            else int(min_raw_trade_score)
        )
        with self._cache_lock:
            universe_snap = tuple(self.last_universe)
            fetches_snap = dict(self.last_fetches)
        snapshot_map = {item.symbol: item for item in universe_snap}
        confirmed: list[RankedOpportunity] = []
        errors: list[tuple[str, str]] = []
        liquidity_filtered = 0
        suspended_filtered = 0
        target_bar_date = _dominant_closed_bar_date(fetches_snap)

        eff_tf = base_result.timeframe or self.config.market_scan.timeframe
        reanalyze_is_daily = str(eff_tf or "").strip().lower() == "1d"

        def analyze(symbol: str):
            snapshot = snapshot_map[symbol]
            fetched = fetches_snap[symbol]
            if target_bar_date is not None:
                latest_d = _latest_closed_bar_date(fetched)
                if latest_d is None or latest_d != target_bar_date:
                    return snapshot, "SUSPENDED"
            fresh_snap = _fresh_snapshot_from_fetch(snapshot, fetched, timeframe=eff_tf)
            if _is_name_excluded(
                fresh_snap.name,
                exclude_st=self.config.market_scan.exclude_st,
                exclude_new=self.config.market_scan.exclude_new,
            ):
                return fresh_snap, "EXCLUDED"
            fetched_tf = str(getattr(fetched, "timeframe", "") or "").strip().lower()
            if reanalyze_is_daily and fetched_tf in ("", "1d"):
                latest_closed = _latest_closed_bar(fetched)
                latest_amount = float(latest_closed.amount) if latest_closed is not None else 0.0
                if self.config.market_scan.min_amount > 0 and (
                    not math.isfinite(latest_amount)
                    or latest_amount < self.config.market_scan.min_amount
                ):
                    return fresh_snap, None
            return fresh_snap, self.service.analyze_fetch(
                fetched, use_confirmation=True
            )

        symbols = [
            symbol for symbol in fetches_snap if symbol in snapshot_map
        ]
        analyzed_bar_times: list[datetime] = []
        for symbol in symbols:
            latest_closed = _latest_closed_bar(fetches_snap.get(symbol))
            if latest_closed is not None:
                analyzed_bar_times.append(_to_cn_naive(latest_closed.time))
        with ThreadPoolExecutor(
            max_workers=worker_count, thread_name_prefix="pa-route-rescore"
        ) as pool:
            futures = {pool.submit(analyze, symbol): symbol for symbol in symbols}
            for future in as_completed(futures):
                symbol = futures[future]
                try:
                    snapshot, result = future.result()
                    if result == "SUSPENDED":
                        suspended_filtered += 1
                    elif result == "EXCLUDED":
                        continue
                    elif result is None:
                        liquidity_filtered += 1
                    elif _is_executable(
                        result,
                        snapshot,
                        self.config.market_scan.long_only,
                        self.config.market_scan.exclude_price_limits,
                        effective_min_raw,
                    ):
                        confirmed.append(RankedOpportunity(snapshot, result))
                except Exception as exc:  # noqa: BLE001
                    errors.append((symbol, f"切换策略后复核失败：{exc}"))

        confirmed = _rank_confirmed(
            confirmed,
            fetches_snap,
            priority_strategy=priority_strategy,
            index_bars=index_bars,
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
        dominant_times = [
            t
            for t in analyzed_bar_times
            if target_bar_date is None or t.date() == target_bar_date
        ]
        reanalyzed_bar_time = (
            max(dominant_times)
            if dominant_times
            else (max(analyzed_bar_times) if analyzed_bar_times else base_result.bar_time)
        )
        return MarketScanResult(
            scanned_at=cn_now_naive(datetime),
            timeframe=base_result.timeframe,
            bar_time=reanalyzed_bar_time,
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
            suspended_filtered=max(
                base_result.suspended_filtered, suspended_filtered
            ),
        )


def _latest_closed_bar(fetched: FetchResult | None) -> Bar | None:
    if fetched is None or not fetched.bars:
        return None
    closed_bars = [b for b in fetched.bars if getattr(b, "closed", True)]
    return max(closed_bars, key=lambda b: _to_cn_naive(b.time)) if closed_bars else None


def _latest_closed_bar_date(fetched: FetchResult | None) -> date | None:
    if fetched is None or not fetched.bars:
        return None
    closed_dates = [
        _to_cn_naive(bar.time).date()
        for bar in fetched.bars
        if getattr(bar, "closed", True)
    ]
    return max(closed_dates) if closed_dates else None


def _dominant_closed_bar_date(fetches: dict[str, FetchResult]) -> date | None:
    """Return the majority latest closed bar date across fetched symbols (N1 suspended filter)."""
    counts: Counter[date] = Counter()
    for fetched in fetches.values():
        d = _latest_closed_bar_date(fetched)
        if d is not None:
            counts[d] += 1
    if not counts:
        return None
    return max(counts.items(), key=lambda pair: (pair[1], pair[0]))[0]


def _is_name_excluded(name: str, *, exclude_st: bool, exclude_new: bool) -> bool:
    raw_name = str(name or "")
    upper_name = "".join(raw_name.upper().split())
    if "退" in raw_name:
        return True
    if exclude_st and "ST" in upper_name:
        return True
    if exclude_new and (upper_name.startswith("N") or upper_name.startswith("C")):
        return True
    return False


def _fresh_name_from_fetch(snapshot: EquitySnapshot, fetched: FetchResult | None) -> str:
    if fetched is None:
        return snapshot.name
    raw_name = str(getattr(fetched, "name", "") or "").strip()
    if not raw_name or raw_name in ("-", "--"):
        return snapshot.name
    bare_sym = str(getattr(snapshot, "symbol", "") or "").strip().lower()
    raw_lower = raw_name.lower()
    if (
        raw_lower == bare_sym
        or raw_name.isdigit()
        or (
            len(raw_lower) == 8
            and raw_lower[:2] in ("sh", "sz", "bj")
            and raw_lower[2:] == bare_sym
        )
        or (
            len(raw_lower) == 9
            and raw_lower[:2] in ("sh", "sz", "bj")
            and raw_lower[2] in (".", "_", "-")
            and raw_lower[3:] == bare_sym
        )
    ):
        return snapshot.name
    return raw_name


def _is_daily_series(bars: Sequence[Bar]) -> bool:
    if not bars:
        return False
    distinct_dates = {_to_cn_naive(bar.time).date() for bar in bars}
    return len(distinct_dates) / len(bars) >= 0.50


def _fresh_snapshot_from_fetch(
    snapshot: EquitySnapshot,
    fetched: FetchResult | None,
    *,
    timeframe: str | None = None,
) -> EquitySnapshot:
    """Refresh name/price/amount/volume/pct_change from the latest closed bar (avoiding stale 18h cache)."""
    if fetched is None:
        return snapshot
    fresh_name = _fresh_name_from_fetch(snapshot, fetched)
    if not fetched.bars:
        return replace(snapshot, name=fresh_name) if fresh_name != snapshot.name else snapshot
    closed = sorted(
        (bar for bar in fetched.bars if getattr(bar, "closed", True)),
        key=lambda b: _to_cn_naive(b.time),
    )
    if not closed:
        return replace(snapshot, name=fresh_name) if fresh_name != snapshot.name else snapshot

    raw_f_tf = str(getattr(fetched, "timeframe", "") or "").strip().lower()
    raw_arg_tf = str(timeframe or "").strip().lower()
    is_daily = raw_f_tf in ("", "1d") and raw_arg_tf in ("", "1d")
    if is_daily and _is_daily_series(closed):
        by_day: dict[date, Bar] = {}
        for bar in closed:
            by_day[_to_cn_naive(bar.time).date()] = bar
        closed = list(by_day.values())

    def _finite_positive(value: Any) -> float | None:
        if isinstance(value, bool) or value is None:
            return None
        try:
            num = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return num if math.isfinite(num) and num > 0 else None

    latest = closed[-1]
    prev = closed[-2] if len(closed) >= 2 else None
    latest_close = _finite_positive(latest.close)
    price = latest_close if latest_close is not None else snapshot.price
    if not is_daily:
        return replace(snapshot, name=fresh_name, price=price)
    latest_amount = _finite_positive(latest.amount)
    latest_volume = _finite_positive(latest.volume)
    amount = latest_amount if latest_amount is not None else snapshot.amount
    volume = latest_volume if latest_volume is not None else snapshot.volume
    pct_change = snapshot.pct_change
    prev_close = (
        _finite_positive(prev.close)
        if prev is not None and _to_cn_naive(prev.time).date() < _to_cn_naive(latest.time).date()
        else None
    )
    if prev_close is not None and latest_close is not None:
        try:
            raw_pct = (latest_close / prev_close - 1.0) * 100.0
        except OverflowError:
            raw_pct = math.inf
        if math.isfinite(raw_pct):
            pct_change = round(raw_pct, 2)
    return replace(
        snapshot,
        name=fresh_name,
        price=price,
        pct_change=pct_change,
        volume=volume,
        amount=amount,
    )


def _potential_score(result: AnalysisResult, *, long_only: bool = False) -> int | None:
    candidates: list[StrategyCandidate] = [
        item
        for item in result.candidates
        if item.plan is not None
        and not item.blockers
        and (not long_only or item.plan.direction == "long")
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
    if exclude_price_limits:
        pct_val = _safe_finite_float(getattr(snapshot, "pct_change", None))
        if pct_val is None:
            return False
        is_st = "ST" in "".join(str(getattr(snapshot, "name", "") or "").upper().split())
        if abs(pct_val) >= price_limit_filter_pct(
            snapshot.symbol,
            trading_date=getattr(result, "bar_time", None),
            is_st=is_st,
        ):
            return False
    raw_score = result.primary.raw_score
    if min_raw_trade_score > 0:
        rs_val = _safe_finite_float(raw_score)
        if rs_val is None or int(rs_val) < min_raw_trade_score:
            return False
    return True


def _safe_finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return num if math.isfinite(num) else None


def _safe_nonneg_float(value: Any) -> float:
    num = _safe_finite_float(value)
    return num if (num is not None and num >= 0.0) else 0.0


def _finite_positive_float(value: Any) -> float | None:
    num = _safe_finite_float(value)
    return num if (num is not None and num > 0) else None


def _rank_key(item: RankedOpportunity) -> tuple[float, float, float, float]:
    plan = item.result.primary.plan
    raw_rr = _safe_finite_float(plan.reward_r1) if plan else 0.0
    rr = raw_rr if raw_rr is not None else 0.0
    raw_amt = _safe_finite_float(getattr(item.snapshot, "amount", None))
    amt = raw_amt if (raw_amt is not None and raw_amt > 1.0) else 1.0
    liquidity = math.log10(amt)
    raw_pct = _safe_finite_float(getattr(item.snapshot, "pct_change", None))
    neg_abs_pct = -abs(raw_pct) if raw_pct is not None else -1e9
    raw_score = _safe_finite_float(getattr(item.result.primary, "score", None))
    score = raw_score if raw_score is not None else -1e9
    return (score, liquidity, rr, neg_abs_pct)


TREND_MIN_MARKET_CAP_CNY = 5.0e9  # M3 v3.0: 剔除 <50亿流通市值高限售/微盘退市高危股


def _trend_v3_composite_score(
    pa_score: float,
    bars: Sequence[Bar],
    index_bars: Sequence[Bar] | None = None,
) -> float:
    """V9 verified M3 ranking (100% live-backtest parity): PA29 + 0.5*clamp(ret20%, -10, 25) - 1.5*ATR14%."""
    if not math.isfinite(pa_score) or pa_score <= -900.0:
        return pa_score
    ordered = sorted(
        (b for b in bars if getattr(b, "closed", True)),
        key=lambda b: _to_cn_naive(b.time),
    )
    if _is_daily_series(ordered):
        by_day: dict[date, Bar] = {}
        for b in ordered:
            by_day[_to_cn_naive(b.time).date()] = b
        closed = list(by_day.values())
    else:
        closed = ordered
    if len(closed) < 21:
        return pa_score
    tail21 = closed[-21:]
    closes_raw = [_safe_finite_float(getattr(b, "close", None)) for b in tail21]
    highs_raw = [_safe_finite_float(getattr(b, "high", None)) for b in tail21]
    lows_raw = [_safe_finite_float(getattr(b, "low", None)) for b in tail21]
    c_now = closes_raw[-1]
    c_20 = closes_raw[-21]
    if c_now is None or c_20 is None or c_now <= 0 or c_20 <= 0:
        return pa_score
    ret20_pct = (c_now / c_20 - 1.0) * 100.0
    if not math.isfinite(ret20_pct):
        return pa_score
    r20_clamped = max(-10.0, min(25.0, ret20_pct))

    n_atr = min(14, len(tail21) - 1)
    atr_start = len(tail21) - n_atr
    if (
        closes_raw[atr_start - 1] is None
        or closes_raw[atr_start - 1] <= 0
        or any(
            highs_raw[i] is None
            or lows_raw[i] is None
            or closes_raw[i] is None
            or highs_raw[i] <= 0
            or lows_raw[i] <= 0
            or closes_raw[i] <= 0
            for i in range(atr_start, len(tail21))
        )
    ):
        return pa_score
    trs = [
        max(
            float(highs_raw[i]) - float(lows_raw[i]),
            abs(float(highs_raw[i]) - float(closes_raw[i - 1])),
            abs(float(lows_raw[i]) - float(closes_raw[i - 1])),
        )
        for i in range(atr_start, len(tail21))
    ]
    atr14 = sum(trs) / len(trs) if trs else 0.0
    if not math.isfinite(atr14):
        return pa_score
    atr_pct = (atr14 / c_now) * 100.0 if atr14 > 0 else 4.0
    if not math.isfinite(atr_pct):
        return pa_score
    score = pa_score + 0.5 * r20_clamped - 1.5 * atr_pct
    return score if math.isfinite(score) else pa_score


def _rank_confirmed(
    confirmed: list[RankedOpportunity],
    fetched_by_symbol: dict[str, FetchResult],
    *,
    priority_strategy: str | None,
    index_bars: Sequence[Bar] | None = None,
) -> list[RankedOpportunity]:
    """Rank eligible candidates without changing the original entry gate.

    For `trend_pullback` (V9 M3 live-parity):
      - Excludes micro-float stocks (< 50 亿 流通市值) when market cap metadata is available.
      - Applies the strictly T-1 causal Five-Layer A-Share Regulatory Shield.
      - Ranks by `PA29 + 0.5 * clamp(ret20%, -10, +25) - 1.5 * ATR14%`.
    """

    if priority_strategy not in PRICE_ACTION_PRIORITY_STRATEGIES:
        return sorted(confirmed, key=_rank_key, reverse=True)
    enriched: list[tuple[float, RankedOpportunity]] = []
    for item in confirmed:
        fetched = fetched_by_symbol.get(item.snapshot.symbol)
        bars = fetched.bars if fetched is not None else ()
        if priority_strategy == "trend_pullback":
            fmc = _finite_positive_float(getattr(item.snapshot, "float_market_cap", None))
            mc = _finite_positive_float(getattr(item.snapshot, "market_cap", None))
            mcap = fmc if fmc is not None else (mc if mc is not None else 0.0)
            if mcap > 0 and mcap < TREND_MIN_MARKET_CAP_CNY:
                continue
            # Filter C2-F4 (ret20 >= 30%) and ret5 >= 24% overheat guards BEFORE Top-10
            # truncation so overheated stocks never crowd valid candidates out of Top-10.
            feats = getattr(item.result, "features", None)
            raw_r5 = getattr(feats, "return_5d_pct", 0.0)
            raw_r20 = getattr(feats, "return_20d_pct", 0.0)
            if isinstance(raw_r5, bool) or isinstance(raw_r20, bool):
                continue
            try:
                ret5_pct = float(0.0 if raw_r5 is None else raw_r5)
                ret20_pct = float(0.0 if raw_r20 is None else raw_r20)
            except (TypeError, ValueError, OverflowError):
                continue
            if (
                not (math.isfinite(ret5_pct) and math.isfinite(ret20_pct))
                or ret5_pct >= 24.0
                or ret20_pct >= 30.0
            ):
                continue
            if bars:
                raw_nom = getattr(item.snapshot, "nominal_price", None)
                nom_px = _finite_positive_float(raw_nom) or _finite_positive_float(
                    getattr(item.snapshot, "price", None)
                )
                reg = evaluate_regulatory_guard(
                    bars,
                    index_bars,
                    symbol=item.snapshot.symbol,
                    is_st="ST" in "".join(str(getattr(item.snapshot, "name", "") or "").upper().split()),
                    nominal_close=nom_px,
                )
                if reg.blocked:
                    continue
        overlay = price_action_priority(bars)
        pa_sc = float(overlay.score if overlay is not None else -999.0)
        if not math.isfinite(pa_sc):
            pa_sc = -999.0
        if priority_strategy == "trend_pullback":
            sort_sc = _trend_v3_composite_score(pa_sc, bars, index_bars)
        else:
            sort_sc = pa_sc
        if not math.isfinite(sort_sc):
            sort_sc = -999.0
        enriched.append((sort_sc, RankedOpportunity(item.snapshot, item.result, overlay)))
    enriched.sort(
        key=lambda pair: (pair[0], *_rank_key(pair[1])),
        reverse=True,
    )
    return [pair[1] for pair in enriched]
