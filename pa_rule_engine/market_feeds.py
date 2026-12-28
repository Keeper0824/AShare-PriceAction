"""Independent web feeds, bounded request rate and closed-session caching.

Live engine units remain the original East Money convention: volume in lots
(100 shares), amount in CNY, turnover in percentage points. Never concatenate
adjusted price histories from different vendors or estimate a missing amount.
"""
from __future__ import annotations

import math
import json
import re
import threading
import time
import unicodedata
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Any

import requests

from .background_checks import readable_error
from .data import DataError, EastMoneyProvider, FetchResult, _CN_TZ, _mark_forming_bar
from .execution_guards import PRICE_BAND_EPSILON, price_band
from .models import Bar
from .realtime import (
    EastMoneyRealtimeProvider,
    RealtimeQuote,
    _lookup_min_trade_time,
    _normalize_min_trade_times,
    _normalize_realtime_symbol,
    _quote_satisfies_min_trade_time,
    _same_second_quotes_conflict,
    cn_now_naive,
    is_cn_trading_day,
    is_stock_closing_call_auction,
    order_matching_session_open,
)
from .universe import (
    EastMoneyUniverseProvider,
    EquitySnapshot,
    _BSE_PREFIXES,
    _SUPPORTED_PREFIXES,
    _expected_market_for_code,
    _snapshots_conflict,
    is_chinext_symbol,
    is_etf_symbol,
    is_main_board_symbol,
    is_star_market_symbol,
    is_symbol_allowed,
)


_BSE_FEED_PREFIXES = _BSE_PREFIXES
_DATETIME_TYPE = datetime


def qualified_symbol(symbol: str) -> str:
    raw = str(symbol or "").strip().lower()
    m_pre = re.fullmatch(r"(sh|sz|bj)[._-]?([0-9]{6})", raw)
    if m_pre:
        return f"{m_pre.group(1)}{m_pre.group(2)}"
    m_suf = re.fullmatch(r"([0-9]{6})[._-]?(sh|sz|bj)", raw)
    if m_suf:
        return f"{m_suf.group(2)}{m_suf.group(1)}"
    if re.fullmatch(r"[0-9]{6}", raw):
        if raw.startswith(_BSE_FEED_PREFIXES) or raw.startswith("899"):
            return "bj" + raw
        return ("sh" if raw.startswith(("5", "6", "9")) else "sz") + raw
    raise DataError(f"股票代码无效：{symbol!r}")


def number(value) -> float:
    result = float(value)
    if not math.isfinite(result):
        raise DataError("行情含非有限数值")
    return result


class FeedHTTP:
    """At most four sockets and eight requests/sec, shared by all scan workers."""
    def __init__(self, rate: float = 8., timeout: float = 5.) -> None:
        self.rate, self.timeout = rate, timeout
        self._lock = threading.Lock()
        self._slots = threading.BoundedSemaphore(4)
        self._local = threading.local()
        self._next = 0.
        self._failures = 0
        self._retry_at = 0.

    def get(self, url: str, *, params=None):
        with self._slots:
            with self._lock:
                now = time.monotonic()
                if now < self._retry_at:
                    raise DataError("备用行情接口暂时冷却，稍后重试")
                delay = max(0., self._next-now)
                self._next = max(now, self._next)+1/self.rate
            if delay:
                time.sleep(delay)
            session = getattr(self._local, "session", None)
            if session is None:
                session = self._local.session = requests.Session()
            try:
                response = session.get(url, params=params, timeout=self.timeout,
                                       headers={"User-Agent": "Mozilla/5.0",
                                                "Referer": "https://finance.sina.com.cn/"})
                response.raise_for_status()
            except requests.RequestException:
                session.close()
                self._local.session = None
                with self._lock:
                    self._failures += 1
                    if self._failures >= 3:
                        self._retry_at = time.monotonic()+30
                raise
            with self._lock:
                self._failures = 0
                self._retry_at = 0.
            return response


def is_index_symbol(symbol: str | None) -> bool:
    raw = str(symbol or "").strip().lower()
    if not raw:
        return False
    m_pre = re.fullmatch(r"(sh|sz|bj)[._-]?(\d{6})", raw)
    if m_pre:
        exch, code6 = m_pre.group(1), m_pre.group(2)
        return (
            (exch == "sh" and code6.startswith("000"))
            or (exch == "sz" and code6.startswith("399"))
            or (exch == "bj" and code6.startswith("899"))
        )
    m_suf = re.fullmatch(r"(\d{6})[._-]?(sh|sz|bj)", raw)
    if m_suf:
        code6, exch = m_suf.group(1), m_suf.group(2)
        return (
            (exch == "sh" and code6.startswith("000"))
            or (exch == "sz" and code6.startswith("399"))
            or (exch == "bj" and code6.startswith("899"))
        )
    return bool(re.fullmatch(r"(?:399|899)\d{3}", raw))


def validate_bars(
    bars: list[Bar],
    *,
    timeframe: str | None = None,
    symbol: str | None = None,
    source: str | None = None,
) -> None:
    if not bars:
        raise DataError("行情返回空K线")
    previous = None
    previous_day: date | None = None
    today = datetime.now(_CN_TZ).date()
    synthetic_source = str(source or "").strip().lower() in {"fixture", "test"}
    is_daily = timeframe == "1d"
    is_idx = is_index_symbol(symbol)
    for bar in bars:
        raw_time = getattr(bar, "time", None)
        if not isinstance(raw_time, _DATETIME_TYPE):
            raise DataError(f"K线时间戳无效：{raw_time!r}")
        try:
            bar_ts = _to_cn_naive(raw_time)
        except (TypeError, ValueError, OverflowError) as exc:
            raise DataError(f"K线时间戳转换失败：{raw_time!r}") from exc
        if previous is not None and bar_ts <= previous:
            raise DataError("K线日期重复或顺序异常")
        bar_day = bar_ts.date()
        if is_daily and previous_day is not None and bar_day <= previous_day:
            raise DataError("K线日期重复或顺序异常")
        if bar_day > today:
            raise DataError("行情包含未来日期")
        if not synthetic_source and (is_daily or is_idx):
            # R31-A12: Reject weekend daily bars for ALL stocks & indices and widen
            # holiday/gap checks to cover the full 2024-2027 CN_STATUTORY_HOLIDAYS calendar.
            if bar_day.weekday() >= 5:
                raise DataError(f"日K包含周末非交易日占位：{bar_day.isoformat()}")
            if 2024 <= bar_day.year <= 2027 and not is_cn_trading_day(bar_day):
                raise DataError(f"日K包含非交易日占位：{bar_day.isoformat()}")
            if is_daily and is_idx and previous_day is not None:
                cur = previous_day + timedelta(days=1)
                while cur < bar_day:
                    if 2024 <= cur.year <= 2027 and is_cn_trading_day(cur):
                        raise DataError(f"指数日K内部缺少中国交易日：{cur.isoformat()}")
                    cur += timedelta(days=1)
        for value in (bar.open, bar.high, bar.low, bar.close, bar.volume, bar.amount, bar.turnover_rate):
            number(value)
        bar.validate()
        if min(bar.volume, bar.amount, bar.turnover_rate) < 0:
            raise DataError("行情含负成交量、成交额或换手率")
        if bar.volume > 0 and bar.amount <= 0:
            raise DataError("有成交量但缺少真实成交额，拒绝估算")
        if bar.volume <= 0 and bar.amount > 0:
            raise DataError("零成交量但含正成交额，拒绝异常占位K线")
        previous = bar_ts
        previous_day = bar_day


def parse_tencent_day(row, symbol: str) -> Bar:
    if len(row) < 9:
        raise DataError("腾讯日K缺少成交额或换手率字段")
    # Tencent STAR-board volume is shares; other supported A-share boards
    # and A500 use lots. Keep the engine's existing lots convention.
    divisor = 100. if symbol.startswith(("sh688", "sh689")) else 1.
    return Bar(time=datetime.strptime(row[0], "%Y-%m-%d"),
               open=number(row[1]), close=number(row[2]), high=number(row[3]), low=number(row[4]),
               volume=number(row[5])/divisor, amount=number(row[8])*10_000,
               turnover_rate=number(row[7] or 0))


class ResilientKlineProvider:
    def __init__(self, *, cache_seconds: float = 3600.) -> None:
        self.tencent = FeedHTTP()
        self.sina = FeedHTTP(rate=4.)
        self.eastmoney = EastMoneyProvider(timeout=3., attempts=1)
        self.cache_seconds = cache_seconds
        self._cache: dict[tuple, tuple[float, int, FetchResult]] = {}
        self._lock = threading.RLock()
        self._key_locks = [threading.Lock() for _ in range(64)]
        self._counts = Counter()
        self._last_fallback = None
        self._expected_closed_day = None
        self._latest_epoch: tuple[str, bool] | None = None

    def status(self) -> dict:
        with self._lock:
            return {"daily_primary": "腾讯", "minute_primary": "新浪",
                    "backup": "东方财富", "cache_entries": len(self._cache),
                    "expected_closed_day": str(self._expected_closed_day) if self._expected_closed_day else None,
                    "requests": dict(self._counts), "last_fallback": self._last_fallback}

    @staticmethod
    def _canonical_adjust(adjust: str) -> str:
        return "none" if adjust in ("none", "") else adjust

    def invalidate(self, symbol: str | None = None, *, adjust: str | None = None) -> int:
        """Evict cached daily-bar entries (e.g. after truncated or stale 14:45 MA5 validation)."""
        target_q = qualified_symbol(symbol) if symbol else None
        target_adj = self._canonical_adjust(adjust) if adjust is not None else None
        removed = 0
        with self._lock:
            for k in list(self._cache.keys()):
                if target_q is not None and k[0] != target_q:
                    continue
                if target_adj is not None and k[1] != target_adj:
                    continue
                self._cache.pop(k, None)
                removed += 1
        return removed

    def fetch(self, symbol, timeframe, *, bars=180, adjust="qfq", closed_only=True):
        if isinstance(bars, bool) or not isinstance(bars, int) or bars < 1:
            raise DataError(f"K线数量 bars 必须为正整数（>= 1），收到：{bars!r}")
        qualified = qualified_symbol(symbol)
        if adjust not in ("qfq", "hfq", "none", ""):
            raise DataError("不支持的复权方式")
        adj_key = self._canonical_adjust(adjust)
        now = datetime.now(_CN_TZ)
        # Never carry a prior day's adjusted series through an ex-right day,
        # nor an intraday snapshot into the post-close signal calculation.
        epoch = (now.date().isoformat(), now.hour >= 15)
        key = (qualified, adj_key, epoch)
        if timeframe == "1d" and closed_only:
            with self._key_locks[hash(key) % len(self._key_locks)]:
                with self._lock:
                    cached = self._cache.get(key)
                    exp_closed = self._expected_closed_day
                ttl = min(self.cache_seconds, 300.) if qualified == "sh000510" else self.cache_seconds
                current_date = (
                    cached
                    and cached[2].bars
                    and (
                        exp_closed is None
                        or cached[2].bars[-1].time.date() >= exp_closed
                    )
                )
                if current_date and time.monotonic()-cached[0] < ttl and cached[1] >= bars:
                    with self._lock:
                        self._counts["cache_hit"] += 1
                    return replace(cached[2], bars=cached[2].bars[-bars:])
                # Fetch the annual-activity window once, not 180 now and 270
                # again for each finalist. Cache only verified closed bars.
                requested = max(300, bars)
                result = self._fetch_live(qualified, timeframe, requested, adjust, True)
                if result.bars:
                    with self._lock:
                        # R31-A2: Monotonic `_latest_epoch` prevents a straggling pre-15:00
                        # or pre-midnight worker from wiping newer `(T, True)` / `(T+1, False)` entries!
                        if self._latest_epoch is None or epoch >= self._latest_epoch:
                            self._latest_epoch = epoch
                            self._cache = {
                                k: v for k, v in self._cache.items() if k[2] >= self._latest_epoch
                            }
                            self._cache[key] = (time.monotonic(), requested, result)
                return replace(result, bars=result.bars[-bars:])
        return self._fetch_live(qualified, timeframe, bars, adjust, closed_only)

    def _fetch_live(self, symbol, timeframe, bars, adjust, closed_only):
        if isinstance(bars, bool) or not isinstance(bars, int) or bars < 1:
            raise DataError(f"K线数量 bars 必须为正整数（>= 1），收到：{bars!r}")
        if timeframe not in ("1d", "5m", "15m", "30m", "60m"):
            raise DataError(f"不支持周期：{timeframe}")
        errors = []
        primary = self._daily if timeframe == "1d" else self._minute
        for name, fetch in (("腾讯" if timeframe == "1d" else "新浪", primary),
                            ("东方财富", self._east)):
            try:
                result = fetch(symbol, timeframe, bars, adjust, closed_only)
                validate_bars(
                    list(result.bars),
                    timeframe=timeframe,
                    symbol=symbol,
                    source=result.source,
                )
                if result.symbol != symbol[2:]:
                    raise DataError("返回的行情代码与请求不一致")
                now_live = datetime.now(_CN_TZ)
                with self._lock:
                    if timeframe == "1d" and closed_only:
                        last_day = result.bars[-1].time.date()
                        # R31-A2: After 15:00 on a CN trading day, `sh000510` MUST NOT accept
                        # stale T-1 bars from Tencent without trying EastMoney backup, nor cache
                        # T-1 under post-close epoch `(T, True)`!
                        if (
                            symbol == "sh000510"
                            and is_cn_trading_day(now_live.date())
                            and now_live.hour >= 15
                            and last_day < now_live.date()
                        ):
                            raise DataError(
                                f"盘后基准指数日K仍停留在{last_day}，尚未包含今日{now_live.date()}收盘数据"
                            )
                        if self._expected_closed_day is not None and last_day < self._expected_closed_day:
                            raise DataError(f"日K仍停留在{last_day}，最新已收盘日为{self._expected_closed_day}")
                        if symbol == "sh000510":
                            self._expected_closed_day = last_day
                    self._counts[result.source] += 1
                    if errors:
                        self._last_fallback = {"at": cn_now_naive(datetime).isoformat(timespec="seconds"),
                                               "source": result.source, "reason": "；".join(errors)}
                return result
            except Exception as exc:
                errors.append(f"{name}：{readable_error(exc)}")
        raise DataError("独立行情源均不可用；"+"；".join(errors))

    def _east(self, symbol, timeframe, bars, adjust, closed_only):
        # Original provider accepts the dotted explicit exchange form. Do not
        # pass sh000510 through its legacy normalization a second time.
        return self.eastmoney.fetch(symbol[:2]+"."+symbol[2:], timeframe, bars=bars,
                                    adjust=adjust, closed_only=closed_only)

    def _daily(self, symbol, timeframe, bars, adjust, closed_only):
        if isinstance(bars, bool) or not isinstance(bars, int) or bars < 1:
            raise DataError(f"K线数量 bars 必须为正整数（>= 1），收到：{bars!r}")
        adj = "" if adjust in ("none", "") else adjust
        payload = self.tencent.get(
            "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get",
            params={"param": f"{symbol},day,,,{min(1205, bars+5)},{adj}"}).json()
        if payload.get("code") not in (0, None):
            raise DataError(str(payload.get("msg") or "腾讯日K响应错误"))
        data = (payload.get("data") or {}).get(symbol) or {}
        index = is_index_symbol(symbol)
        rows = data.get(adj+"day") if adj else data.get("day")
        identity_adjustment = False
        if not rows and index:
            rows = data.get("day")  # Indices have no share-distribution adjustment.
        elif not rows and adj and data.get("day"):
            # Tencent uses `day` for securities with no adjustment event. Do
            # not assume that from the missing qfqday key: independently prove
            # that every requested date has adjustment factor exactly one.
            candidate = data["day"]
            self._verify_identity_adjustment(symbol, adj, [r[0] for r in candidate])
            rows, identity_adjustment = candidate, True
        if not rows:
            raise DataError("缺少请求代码或对应复权日K，不使用其他代码或不复权行情冒充")
        parsed = [parse_tencent_day(row, symbol) for row in rows]
        source = "tencent-daily+identity-verified" if identity_adjustment else "tencent-daily"
        validate_bars(parsed, timeframe="1d", symbol=symbol, source=source)
        parsed = _mark_forming_bar(parsed, "1d")
        if closed_only:
            parsed = [bar for bar in parsed if bar.closed]
        qt = (data.get("qt") or {}).get(symbol) or []
        name = str(qt[1]) if len(qt) > 2 else symbol[2:]
        return FetchResult(
            symbol[2:], name, timeframe, tuple(parsed[-bars:]), source, qualified_symbol=symbol
        )

    def _verify_identity_adjustment(self, symbol, adj, dates):
        # Sina's /realstock/company/{symbol}/qfq.js is equity-only (returns 404 for ETFs
        # like 511010/518880/511880 and would trip self.sina's circuit breaker for minute bars!).
        if is_etf_symbol(symbol):
            raise DataError("ETF不使用新浪股票复权接口，交由备用复权数据源获取")
        response = self.sina.get(f"https://finance.sina.com.cn/realstock/company/{symbol}/{adj}.js")
        match = re.match(r"\s*var\s+"+re.escape(symbol+adj)+r"\s*=\s*", response.text)
        if not match:
            raise DataError("复权因子代码不匹配")
        payload, _ = json.JSONDecoder().raw_decode(response.text[match.end():])
        factors = payload.get("data") or []
        if not factors or len(factors) != int(payload.get("total") or 0):
            raise DataError("复权因子响应不完整")
        factors = sorted((str(item["d"]), number(item["f"])) for item in factors)
        for day in dates:
            applicable = [factor for stamp, factor in factors if stamp <= day]
            if not applicable or abs(applicable[-1]-1.) > 1e-10:
                raise DataError("缺失复权K线，且该历史区间存在复权事件，禁止当成原价")

    def _minute(self, symbol, timeframe, bars, adjust, closed_only):
        if isinstance(bars, bool) or not isinstance(bars, int) or bars < 1:
            raise DataError(f"K线数量 bars 必须为正整数（>= 1），收到：{bars!r}")
        rows = self.sina.get(
            "https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData",
            params={"symbol": symbol, "scale": timeframe[:-1], "ma": "no",
                    "datalen": min(1970, bars+5)}).json()
        if not isinstance(rows, list) or not rows:
            raise DataError("新浪分钟K为空")
        parsed = [Bar(time=datetime.strptime(row["day"], "%Y-%m-%d %H:%M:%S"),
                      open=number(row["open"]), high=number(row["high"]),
                      low=number(row["low"]), close=number(row["close"]),
                      volume=number(row["volume"])/100., amount=number(row.get("amount", 0)))
                  for row in rows]
        validate_bars(parsed, timeframe=timeframe, symbol=symbol, source="sina-minute")
        source = "sina-minute"
        if adjust not in ("none", "") and not is_index_symbol(symbol):
            # Derive factors from the SAME vendor's raw/adjusted daily series.
            # Never infer missing amount from close*volume or borrow a factor
            # from a different date. Under qfq (forward-adjusted), an unclosed
            # live trading day with matching open and minor intraday tick drift
            # has exact factor 1.0 (never treat a 1-cent live tick between two
            # HTTP calls as a split, while still rejecting nonuniform discrepancies).
            now_cn_date = datetime.now(_CN_TZ).date()
            days = max(80, len({bar.time.date() for bar in parsed})+5)
            raw = self._daily(symbol, "1d", days, "none", False)
            adjusted = self._daily(symbol, "1d", days, adjust, False)
            raw_by_day = {b.time.date(): b for b in raw.bars}
            adj_by_day = {b.time.date(): b for b in adjusted.bars}
            converted = []
            for bar in parsed:
                day = bar.time.date()
                if day not in raw_by_day or day not in adj_by_day:
                    raise DataError("分钟K缺少同日复权因子，拒绝混用")
                origin, target = raw_by_day[day], adj_by_day[day]
                if (
                    adjust == "qfq"
                    and (day == now_cn_date or not origin.closed or not target.closed)
                    and abs(origin.open - target.open) <= .021
                    and abs(target.close - origin.close) <= max(.05, origin.close * .01)
                ):
                    converted.append(bar)
                    continue
                # Round-off in 0.01 daily prices is allowed, but a nonuniform
                # adjustment cannot be applied as a made-up multiplicative factor.
                factor = target.close/origin.close
                if any(abs(getattr(origin, f)*factor-getattr(target, f)) > .021
                       for f in ("open", "high", "low")):
                    raise DataError("该日复权不是一致比例，分钟备用源不适用")
                converted.append(replace(bar, open=bar.open*factor, high=bar.high*factor,
                                         low=bar.low*factor, close=bar.close*factor))
            parsed = converted
            source += "+tencent-"+adjust
        # Providers label minute bars by their END time, including a future
        # endpoint for the currently forming bar. Check every row, including lunch.
        now = datetime.now(_CN_TZ).replace(tzinfo=None)
        parsed = [replace(bar, closed=bar.time <= now) for bar in parsed]
        if closed_only:
            parsed = [bar for bar in parsed if bar.closed]
        return FetchResult(
            symbol[2:], symbol[2:], timeframe, tuple(parsed[-bars:]), source, qualified_symbol=symbol
        )


def _optional_float(value, default: float = 0.0) -> float:
    if value in (None, "", "-"):
        return default
    try:
        res = float(value)
        return res if math.isfinite(res) else default
    except (TypeError, ValueError):
        return default


def _parse_tencent_nonneg_optional(
    value: Any,
    *,
    allow_nan_as_zero: bool = False,
    degrade_invalid_to_zero: bool = False,
) -> float:
    """Strictly parse optional non-negative Tencent numeric fields without silently zeroing corrupt values."""
    if value is None:
        return 0.0
    if isinstance(value, bool):
        if degrade_invalid_to_zero:
            return 0.0
        raise DataError(f"腾讯行情字段含非法数值：{value!r}")
    text = str(value).strip()
    if text in ("", "-", "--"):
        return 0.0
    if allow_nan_as_zero and text.lower() == "nan":
        return 0.0
    try:
        val = float(text)
    except (TypeError, ValueError, OverflowError):
        if degrade_invalid_to_zero:
            return 0.0
        raise
    if not math.isfinite(val) or val < 0:
        if degrade_invalid_to_zero:
            return 0.0
        raise DataError(f"腾讯行情字段含非法数值：{value!r}")
    return 0.0 if val == 0.0 else val


def _parse_quote_field(
    quote: Any, field: str, *, required_positive: bool = False
) -> tuple[bool, float]:
    """Read a quote price/quantity field strictly; reject negative, non-finite, bool, or non-numeric values."""
    raw = getattr(quote, field, None)
    if raw is None:
        return (False, 0.0) if required_positive else (True, 0.0)
    if isinstance(raw, bool):
        return False, 0.0
    try:
        val = float(raw)
    except (TypeError, ValueError, OverflowError):
        return False, 0.0
    if not math.isfinite(val):
        return False, 0.0
    if required_positive:
        return (val > 0.0, val)
    return (val >= 0.0, val)


def _is_quote_name_valid(name: Any, symbol: str) -> bool:
    """Return False when a non-ETF stock quote lacks a real security name (cannot verify ST/delist)."""
    raw_sym = str(symbol or "").strip()
    if raw_sym and is_etf_symbol(raw_sym):
        return True
    code6 = "".join(ch for ch in raw_sym if ch.isascii() and ch.isdigit())[-6:]
    txt = unicodedata.normalize("NFKC", str(name or "")).strip()
    if not txt:
        return False
    up = "".join(txt.upper().split())
    if up in {"-", "--", "N/A", "NA", "NONE", "NULL"}:
        return False
    if up == code6 or up == f"SH{code6}" or up == f"SZ{code6}" or up == f"BJ{code6}" or txt.isdigit():
        return False
    return True


def parse_tencent_quotes(text: str, wanted: set[str]) -> dict[str, RealtimeQuote]:
    result: dict[str, RealtimeQuote] = {}
    traded_by_code: dict[str, datetime] = {}
    conflicting_same_sec: set[str] = set()
    now = datetime.now(_CN_TZ)
    wanted_qualified: dict[str, list[str]] = {}
    for raw_c in wanted:
        s_raw = str(raw_c or "").strip()
        if not s_raw:
            continue
        q_sym = qualified_symbol(s_raw)
        out_key = _normalize_realtime_symbol(s_raw)
        if not out_key:
            continue
        keys = wanted_qualified.setdefault(q_sym, [])
        if out_key not in keys:
            keys.append(out_key)
    for symbol, content in re.findall(r'v_((?:sh|sz|bj)[0-9]{6})="([^"]*)"', text):
        if symbol not in wanted_qualified:
            continue
        expected_code6 = symbol[2:]
        fields = content.split("~")
        try:
            if len(fields) < 39 or fields[2] != expected_code6:
                continue
            traded = datetime.strptime(fields[30], "%Y%m%d%H%M%S").replace(tzinfo=_CN_TZ)
            price = number(fields[3])
            prev_c = number(fields[4])
            if price <= 0 or prev_c < 0 or traded > now + timedelta(seconds=15):
                continue
            open_px = _parse_tencent_nonneg_optional(
                fields[5], allow_nan_as_zero=True, degrade_invalid_to_zero=True
            )
            high_px = _parse_tencent_nonneg_optional(fields[33])
            low_px = _parse_tencent_nonneg_optional(fields[34])
            divisor = 100. if symbol.startswith(("sh688", "sh689")) else 1.
            vol = _parse_tencent_nonneg_optional(fields[6]) / divisor
            amt = _parse_tencent_nonneg_optional(fields[37]) * 10_000
            for code in wanted_qualified[symbol]:
                cand_quote = RealtimeQuote(
                    symbol=code, name=fields[1], price=price, previous_close=prev_c,
                    open=open_px, high=high_px, low=low_px,
                    volume=vol, amount=amt,
                    pct_change=_optional_float(fields[32]), turnover_rate=_optional_float(fields[38]),
                    last_trade_time=traded.isoformat(timespec="seconds"),
                    received_at=now.isoformat(timespec="seconds"), source="tencent-realtime")
                prev_traded = traded_by_code.get(code)
                if prev_traded is not None:
                    if traded < prev_traded:
                        continue
                    if traded == prev_traded:
                        # Q01: Same-second duplicate rows with conflicting price/prev_close/open/
                        # high/low/name/volume/amount MUST NOT depend on row order!
                        if code in conflicting_same_sec:
                            continue
                        prev_q = result.get(code)
                        if prev_q is not None and _same_second_quotes_conflict(prev_q, cand_quote):
                            conflicting_same_sec.add(code)
                            result.pop(code, None)
                        continue
                    # Strictly newer timestamp supersedes any earlier same-second conflict.
                    conflicting_same_sec.discard(code)
                traded_by_code[code] = traded
                result[code] = cand_quote
        except (ValueError, TypeError, DataError):
            continue
    return result


def _to_cn_naive(dt: datetime) -> datetime:
    if dt.tzinfo is not None and dt.utcoffset() is not None:
        return dt.astimezone(_CN_TZ).replace(tzinfo=None)
    return dt


def _quote_daily_price_band(
    sym: str,
    name: str,
    prev_close: float,
    trade_date: date,
) -> tuple[float, float] | None:
    """Compute accurate A-share daily price limits for quote sanity checks.

    Returns ``None`` for no-limit securities (IPO first 5 trading days ``N``/``C`` prefix,
    delisting consolidation ``退``) so valid large swings are NEVER falsely rejected;
    recognizes ±20% STAR/ChiNext ETFs (588xxx / 589xxx / 159xxx) and ±30% BSE (43xxxx / 83xxxx / 87xxxx / 88xxxx / 92xxxx).
    """
    if not sym or not math.isfinite(prev_close) or prev_close <= 0:
        return None
    # Prefixed market indices (sh000xxx / sz399xxx / bj899xxx) are exempt from single-stock ±10% limits
    # (e.g. ChiNext index sz399006 or BSE 50 index bj899050 can move >10% intraday).
    if is_index_symbol(sym):
        return None
    q_name = unicodedata.normalize("NFKC", str(name or "")).strip().upper()
    q_name_compact = "".join(q_name.split())
    # R31-A1: Never grant no-limit IPO exemption to placeholder names ("N/A", "NA", "NONE",
    # "NULL") or ETFs starting with "C"/"N" (e.g. "CS电池", "NDX"), and normalize NFKC so
    # fullwidth "＊ＳＴ" still enforces ±5% ST limits!
    clean_name = q_name
    for pfx in ("XD", "XR", "DR"):
        if clean_name.startswith(pfx):
            clean_name = clean_name[len(pfx):].strip()
    is_placeholder_name = q_name_compact in {"-", "--", "N/A", "NA", "NONE", "NULL"}
    if "退" in q_name_compact:
        return None
    if (
        not is_etf_symbol(sym)
        and not is_placeholder_name
        and _is_quote_name_valid(name, sym)
        and clean_name.startswith(("N", "C"))
    ):
        return None
    code6 = "".join(ch for ch in str(sym) if ch.isascii() and ch.isdigit())[-6:]
    if not code6:
        return None
    raw_sym = str(sym).strip().lower()
    has_exchange_qualifier = bool(
        re.fullmatch(r"(?:(?:sh|sz|bj)[._-]?[0-9]{6}|[0-9]{6}[._-]?(?:sh|sz|bj))", raw_sym)
    )
    target_sym = sym if has_exchange_qualifier else code6
    # BSE (±30%, unified with _BSE_FEED_PREFIXES & bj prefix/suffix), STAR/ChiNext ETFs
    # (588xxx / 589xxx / 159xxx), and all other A-shares/ETFs delegate to exchange-exact Decimal
    # ROUND_HALF_UP price_band using the security's actual tick size.
    is_st_q = "ST" in q_name_compact
    b_lo, b_hi = price_band(target_sym, prev_close, trade_date, is_st=is_st_q)
    if b_lo <= 0 and not math.isfinite(b_hi):
        return None
    return (b_lo, b_hi)


def _quote_fields_within_band(
    quote: RealtimeQuote, trade_date: date, *, include_open: bool = True
) -> bool:
    """Validate price, (optionally open), high, and low strictly against the security's true daily price band (N28)."""
    if quote is None:
        return False
    ok_px, px = _parse_quote_field(quote, "price", required_positive=True)
    ok_pc, prev_c = _parse_quote_field(quote, "previous_close", required_positive=False)
    ok_op, op = _parse_quote_field(quote, "open", required_positive=False)
    ok_hi, hi = _parse_quote_field(quote, "high", required_positive=False)
    ok_lo, lo = _parse_quote_field(quote, "low", required_positive=False)
    if not (ok_px and ok_pc and (not include_open or ok_op) and ok_hi and ok_lo):
        return False
    sym = getattr(quote, "symbol", None)
    if not sym:
        return True
    band = _quote_daily_price_band(str(sym), str(getattr(quote, "name", "") or ""), prev_c, trade_date)
    if band is None:
        return True
    b_lo, b_hi = band
    vals_to_check = (px, op, hi, lo) if include_open else (px, hi, lo)
    for val in vals_to_check:
        if val <= 0:
            continue
        if b_lo > 0 and val < b_lo - PRICE_BAND_EPSILON:
            return False
        if math.isfinite(b_hi) and val > b_hi + PRICE_BAND_EPSILON:
            return False
    return True


def _is_quote_offhours_sane(quote: RealtimeQuote, ref_date: date) -> bool:
    """Reject corrupt/out-of-band quotes before allowing them into post-close off-hours fallback."""
    if quote is None:
        return False
    ok_px, px = _parse_quote_field(quote, "price", required_positive=True)
    ok_pc, prev_c = _parse_quote_field(quote, "previous_close", required_positive=False)
    ok_op, op = _parse_quote_field(quote, "open", required_positive=False)
    ok_hi, hi = _parse_quote_field(quote, "high", required_positive=False)
    ok_lo, lo = _parse_quote_field(quote, "low", required_positive=False)
    if not (ok_px and ok_pc and ok_op and ok_hi and ok_lo):
        return False
    if hi > 0 and lo > 0 and hi + 1e-4 < lo:
        return False
    if hi > 0 and px > hi + 1e-4:
        return False
    if lo > 0 and px < lo - 1e-4:
        return False
    if op > 0 and ((hi > 0 and op > hi + 1e-4) or (lo > 0 and op < lo - 1e-4)):
        return False
    # B04: Treasury ETF (511010) requires valid previous_close so corrupt missing-prev_close
    # off-hours/pre-open prints trigger independent backup lookup instead of distorting equity/sizing.
    sym_chk = "".join(ch for ch in str(getattr(quote, "symbol", "") or "") if ch.isdigit())[-6:]
    if sym_chk == "511010" and prev_c <= 0:
        return False
    return _quote_fields_within_band(quote, ref_date)


def is_quote_postclose_valid(quote: RealtimeQuote, now: datetime) -> bool:
    """Validate an official post-close quote (>=15:00:00 on trading day, positive price/prev_close/volume/amount, consistent range)."""
    if quote is None:
        return False
    ref_now = _to_cn_naive(now)
    # R31-A11: Require CN trading day and valid positive amount alongside volume!
    if not is_cn_trading_day(ref_now.date()):
        return False
    ok_px, px = _parse_quote_field(quote, "price", required_positive=True)
    ok_pc, _prev_c = _parse_quote_field(quote, "previous_close", required_positive=True)
    ok_vol, _vol = _parse_quote_field(quote, "volume", required_positive=True)
    ok_amt, _amt = _parse_quote_field(quote, "amount", required_positive=True)
    ok_op, op = _parse_quote_field(quote, "open", required_positive=False)
    ok_hi, hi = _parse_quote_field(quote, "high", required_positive=False)
    ok_lo, lo = _parse_quote_field(quote, "low", required_positive=False)
    if not (ok_px and ok_pc and ok_vol and ok_amt and ok_op and ok_hi and ok_lo):
        return False
    if hi > 0 and lo > 0 and hi + 1e-4 < lo:
        return False
    if hi > 0 and px > hi + 1e-4:
        return False
    if lo > 0 and px < lo - 1e-4:
        return False
    if op > 0 and ((hi > 0 and op > hi + 1e-4) or (lo > 0 and op < lo - 1e-4)):
        return False
    raw_ltt = getattr(quote, "last_trade_time", None)
    if not raw_ltt:
        return False
    try:
        qt_naive = _to_cn_naive(datetime.fromisoformat(str(raw_ltt)))
    except (TypeError, ValueError):
        return False
    if qt_naive.date() != ref_now.date() or qt_naive > ref_now:
        return False
    if not _quote_fields_within_band(quote, ref_now.date()):
        return False
    raw_recv = getattr(quote, "received_at", None)
    if raw_recv:
        try:
            recv_dt = _to_cn_naive(datetime.fromisoformat(str(raw_recv)))
        except (TypeError, ValueError):
            recv_dt = None
        if recv_dt is not None and recv_dt.date() == ref_now.date() and qt_naive > recv_dt:
            return False
    return (qt_naive.hour, qt_naive.minute, qt_naive.second) >= (15, 0, 0)


def valid_close_mark(broker: Any, quote: RealtimeQuote, now: datetime) -> bool:
    """An official close must also agree with observations already accepted today."""
    if not is_quote_postclose_valid(quote, now):
        return False
    check = getattr(broker, "close_matches_session", None)
    return check is None or check(quote)


def normalized_quote_volume(
    code: str, volume: float, amount: float, price: float, low: float = 0.0, high: float = 0.0
) -> float:
    """Compare cumulative volumes in lots, including old stats stored in shares."""
    if not (volume > 0 and amount > 0 and price > 0):
        return volume
    if not (is_etf_symbol(code) or is_star_market_symbol(code)):
        return volume
    # A 100x drop alone is never evidence of a feed switch. The turnover
    # must support prices in yuan per share, not yuan per lot.
    unit_price = amount / volume
    lower = low if 0 < low <= price else price * 0.6
    upper = high if high >= price else price * 1.6
    # A whole-wan rounding error can exceed 0.5% on an early, small print.
    # This allowance identifies units only, never a tradable VWAP.
    tolerance = (10000.0 / volume if abs(math.remainder(amount, 10000.0)) <= 1e-3 else 0.0) + 1e-6
    if lower - tolerance <= unit_price <= upper + tolerance and 0.5 * price <= unit_price <= 2 * price:
        return volume / 100.0
    return volume


def close_amount_refined(
    prev_amt: float, amount: float, prev_vol: float, volume: float,
    prev_source: str, source: str,
) -> bool:
    """Identify a whole-wan total followed by a precise amount at the same lot count."""
    # Older intraday stats have no provider. Never infer rounding when the
    # previous amount is known to have come from the precise feed.
    return (
        prev_source in ("", "tencent-realtime")
        and source == "eastmoney-realtime"
        and volume > 0
        and (abs(volume - prev_vol) <= 1e-6 or volume == math.floor(prev_vol))
        and 0 < prev_amt - amount <= 10000.0
        and amount > 0
        and abs(math.remainder(prev_amt, 10000.0)) <= 1e-3
        and abs(math.remainder(amount, 10000.0)) > 1e-3
    )


def close_amount_rounded(
    prev_amt: float, amount: float, prev_source: str, source: str, *, upward: bool = False,
) -> bool:
    """Recognize a change to whole-wan precision in the specified direction."""
    delta = amount - prev_amt if upward else prev_amt - amount
    return (
        prev_source in ("", "eastmoney-realtime")
        and source == "tencent-realtime"
        and amount > 0
        and 0 < delta <= 10000.0
        and abs(math.remainder(prev_amt, 10000.0)) > 1e-3
        and abs(math.remainder(amount, 10000.0)) <= 1e-3
    )


def same_lot_turnover_increased(
    prev_amt: float, amount: float, high: float, *, prev_source: str = "", source: str = "",
) -> bool:
    """Bound evidence of reopening when a feed reports no additional whole lot."""
    delta = amount - prev_amt
    # A change in precision can itself account for one whole reporting unit.
    rounded = not (source == prev_source == "eastmoney-realtime") and any(
        abs(math.remainder(v, 10000.)) <= 1e-3 for v in (prev_amt, amount)
    )
    allowance = 10000. if rounded else 0.
    if source != prev_source and delta <= allowance:
        return False
    return 1e-3 < delta <= high * 100. + allowance + 1e-3


def cumulative_amount_reversed(
    prev_amt: float, amount: float, prev_vol: float, volume: float, *,
    prev_source: str = "", source: str = "",
) -> bool:
    """Allow a precision change with new volume. Legacy recordings omit sources."""
    if amount + 1e-3 >= prev_amt:
        return False
    if source == prev_source and source in ("eastmoney-realtime", "tencent-realtime"):
        return True
    if prev_vol <= 0 or volume <= prev_vol + 1e-6 or amount <= 0 or prev_amt - amount > 10000.0:
        return True
    return not any(abs(math.remainder(v, 10000.0)) <= 1e-3 for v in (prev_amt, amount))


def cumulative_vwap(price: float, volume: float, amount: float, low: float, high: float) -> float | None:
    """Normalize shares/lots. The average must lie inside today's traded range."""
    if min(price, volume, amount) <= 0:
        return None
    if (low > 0 and price < low) or (high > 0 and price > high):
        return None
    for shares in (volume * 100.0, volume):
        avg = amount / shares
        if not (low or price * 0.95) * 0.995 <= avg <= (high or price * 1.05) * 1.005:
            continue
        # One 10,000-yuan reporting unit at most. Do not expand a missing
        # high or low around a suspect opening print.
        tolerance = min(0.005 * price, 10000.0 / shares) + 1e-6
        if low > 0 and avg < low - tolerance or high > 0 and avg > high + tolerance:
            return None
        return round(avg, 4)
    return None



def _is_suspicious_treasury_etf_quote(quote: RealtimeQuote | None) -> bool:
    """Post-R24 #5: Detect >2.5% single-session move on Treasury ETF 511010 (matching broker
    2.5% abnormal-move guard). Suspicious primary quotes must NOT short-circuit independent
    backup lookup; instead corroborate with backup and prefer a healthy <=2.5% backup print.
    """
    if quote is None:
        return False
    sym = "".join(ch for ch in str(getattr(quote, "symbol", "") or "") if ch.isdigit())[-6:]
    if sym != "511010":
        return False
    ok_px, px = _parse_quote_field(quote, "price", required_positive=True)
    ok_pc, pc = _parse_quote_field(quote, "previous_close", required_positive=True)
    if not (ok_px and ok_pc):
        return False
    if abs(px / pc - 1.0) > 0.025:
        return True
    ok_op, op = _parse_quote_field(quote, "open", required_positive=False)
    if ok_op and op > 0 and abs(op / pc - 1.0) > 0.025:
        return True
    return False


def _quote_trade_dt(quote: RealtimeQuote | None) -> datetime | None:
    if quote is None:
        return None
    raw_ltt = getattr(quote, "last_trade_time", None)
    if not raw_ltt:
        return None
    try:
        return _to_cn_naive(datetime.fromisoformat(str(raw_ltt)))
    except (TypeError, ValueError):
        return None


def _offhours_window_kind(now: datetime) -> str:
    """Classify a non-matching clock instant into 'postclose', 'preopen', 'lunch', or 'other'."""
    ref_now = _to_cn_naive(now)
    if not is_cn_trading_day(ref_now.date()):
        return "other"
    hmsu = (ref_now.hour, ref_now.minute, ref_now.second, ref_now.microsecond)
    if hmsu >= (15, 0, 0, 0):
        return "postclose"
    if (9, 25, 0, 0) <= hmsu < (9, 30, 0, 0):
        return "preopen"
    if (11, 30, 0, 0) < hmsu < (13, 0, 0, 0):
        return "lunch"
    return "other"


def _is_quote_offhours_strict_valid(quote: RealtimeQuote, now: datetime, kind: str) -> bool:
    """Return True when an off-hours quote satisfies strict freshness/sanity for `kind`."""
    if kind == "postclose":
        return is_quote_postclose_valid(quote, now)
    ref_now = _to_cn_naive(now)
    if not _is_quote_offhours_sane(quote, ref_now.date()):
        return False
    q_dt = _quote_trade_dt(quote)
    if kind == "preopen":
        ok_op, _op = _parse_quote_field(quote, "open", required_positive=True)
        ok_pc, _pc = _parse_quote_field(quote, "previous_close", required_positive=True)
        if not (ok_op and ok_pc):
            return False
        if q_dt is None or q_dt.date() != ref_now.date() or q_dt > ref_now:
            return False
        return (q_dt.hour, q_dt.minute, q_dt.second, q_dt.microsecond) >= (9, 25, 0, 0)
    if kind == "lunch":
        return q_dt is not None and q_dt.date() == ref_now.date() and q_dt <= ref_now
    # Early-morning (<09:25) or non-trading day: never accept future-skewed quotes directly.
    return q_dt is None or q_dt <= ref_now


def _stash_offhours_fallback(
    fallback_offhours: dict[str, RealtimeQuote],
    code: str,
    quote: RealtimeQuote,
    now: datetime,
) -> None:
    """Keep the freshest non-future sane off-hours quote as backup when strict freshness fails.

    R25-C: For Treasury ETF 511010, a healthy (<=2.5%) quote ALWAYS beats a suspicious (>2.5%)
    quote regardless of 1-second timestamp skew or source order.
    """
    ref_now = _to_cn_naive(now)
    if not _is_quote_offhours_sane(quote, ref_now.date()):
        return
    q_dt = _quote_trade_dt(quote)
    if q_dt is not None and q_dt > ref_now:
        return
    prev_fb = fallback_offhours.get(code)
    if prev_fb is None:
        fallback_offhours[code] = quote
        return
    q_susp = _is_suspicious_treasury_etf_quote(quote)
    prev_susp = _is_suspicious_treasury_etf_quote(prev_fb)
    if prev_susp and not q_susp:
        fallback_offhours[code] = quote
        return
    if q_susp and not prev_susp:
        return
    prev_dt = _quote_trade_dt(prev_fb)
    if q_dt is not None and (prev_dt is None or prev_dt > ref_now or q_dt > prev_dt):
        fallback_offhours[code] = quote


def _is_session_open_boundary_quote(quote: RealtimeQuote, now: datetime) -> bool:
    """Return True when a live quote is strictly a pre-open/lunch rollover tick within the first 60s of session open."""
    ref_now = _to_cn_naive(now)
    if not order_matching_session_open(ref_now):
        return False
    raw_ltt = getattr(quote, "last_trade_time", None)
    if not raw_ltt:
        return False
    try:
        qt_naive = _to_cn_naive(datetime.fromisoformat(str(raw_ltt)))
    except (TypeError, ValueError):
        return False
    if qt_naive.date() != ref_now.date():
        return False
    ref_hms = (ref_now.hour, ref_now.minute, ref_now.second)
    qt_hms = (qt_naive.hour, qt_naive.minute, qt_naive.second)
    if (9, 30, 0) <= ref_hms <= (9, 31, 0):
        return (9, 24, 0) <= qt_hms < (9, 30, 0)
    if (13, 0, 0) <= ref_hms <= (13, 1, 0):
        return (11, 28, 0) <= qt_hms < (13, 0, 0)
    return False


def is_quote_matching_valid(
    quote: RealtimeQuote,
    now: datetime,
    *,
    max_age_seconds: float = 60.0,
    require_open: bool = True,
) -> bool:
    """Strict causal quote validity shared by the trading feed and order matcher.

    Rejects non-positive price or previous_close (preventing unguarded limit checks),
    self-contradictory `price > high` / `price < low` / `high < low` quotes, missing/wrong-date/
    future/stale timestamps, pre-open/lunch/closing-auction ticks, and zero-volume / zero-amount
    virtual quotes during continuous matching hours.
    """
    if quote is None:
        return False
    ok_px, px = _parse_quote_field(quote, "price", required_positive=True)
    ok_pc, prev_c = _parse_quote_field(quote, "previous_close", required_positive=True)
    ok_op, op_px = _parse_quote_field(quote, "open", required_positive=False)
    ok_hi, hi = _parse_quote_field(quote, "high", required_positive=False)
    ok_lo, lo = _parse_quote_field(quote, "low", required_positive=False)
    if not (ok_px and ok_pc and (not require_open or ok_op) and ok_hi and ok_lo):
        return False
    if hi > 0 and lo > 0 and hi + 1e-4 < lo:
        return False
    if hi > 0 and px > hi + 1e-4:
        return False
    if lo > 0 and px < lo - 1e-4:
        return False
    if require_open and op_px > 0 and (
        (hi > 0 and op_px > hi + 1e-4) or (lo > 0 and op_px < lo - 1e-4)
    ):
        return False
    raw_ltt = getattr(quote, "last_trade_time", None)
    if not raw_ltt:
        return False
    try:
        qt_naive = _to_cn_naive(datetime.fromisoformat(str(raw_ltt)))
    except (TypeError, ValueError):
        return False
    ref_now = _to_cn_naive(now)
    raw_recv = getattr(quote, "received_at", None)
    if raw_recv:
        try:
            recv_dt = _to_cn_naive(datetime.fromisoformat(str(raw_recv)))
        except (TypeError, ValueError):
            recv_dt = None
        if recv_dt is not None and recv_dt.date() == ref_now.date():
            if qt_naive > recv_dt:
                return False
            if (ref_now - recv_dt).total_seconds() > max_age_seconds:
                return False
    age = (ref_now - qt_naive).total_seconds()
    if not (qt_naive.date() == ref_now.date() and 0.0 <= age <= max_age_seconds):
        return False
    sym = getattr(quote, "symbol", None)
    # Reject corrupt quotes whose price/(open)/high/low fall outside the security's true daily
    # price limits (while exempting no-limit IPOs/delistings/indices & honoring ±20% STAR/ChiNext
    # ETFs and ±30% BSE) both during and outside continuous matching hours. Q03: When
    # `require_open=False` (protective exit fallback path), allow a standalone corrupt `open`
    # field to degrade to missing while still enforcing `price/high/low`!
    if sym and prev_c > 0 and not _quote_fields_within_band(quote, ref_now.date(), include_open=require_open):
        return False
    if order_matching_session_open(ref_now):
        # During continuous trading (09:30-11:30 / 13:00-15:00), reject leftover pre-open
        # or lunch-break timestamps, closing call auctions, and zero-volume virtual quotes
        # so strict_matching immediately triggers backup fallback.
        if not order_matching_session_open(qt_naive):
            return False
        if (ref_now.hour >= 13) != (qt_naive.hour >= 13):
            return False
        ok_vol, _vol = _parse_quote_field(quote, "volume", required_positive=True)
        ok_amt, _amt = _parse_quote_field(quote, "amount", required_positive=True)
        if not (ok_vol and ok_amt and (not require_open or op_px > 0)):
            return False
        if sym and (
            is_stock_closing_call_auction(ref_now, sym)
            or is_stock_closing_call_auction(qt_naive, sym)
        ):
            return False
    return True


def _is_quote_fresh(quote: RealtimeQuote, now: datetime) -> bool:
    """Validate intraday quote freshness with clock-skew, lunch-reopen, and board-aware limit-lock tolerances."""
    ref_now = _to_cn_naive(now)
    if not _is_quote_offhours_sane(quote, ref_now.date()):
        return False
    # R31-A8: Require positive previous_close so price-band validation is never bypassed on
    # non-511010 ETFs/stocks, and reject pre-open / zero-volume prints during continuous matching.
    ok_pc, prev_c = _parse_quote_field(quote, "previous_close", required_positive=True)
    ok_px, px = _parse_quote_field(quote, "price", required_positive=True)
    if not (ok_pc and ok_px):
        return False
    raw_ltt = getattr(quote, "last_trade_time", None)
    if not raw_ltt:
        return False
    try:
        stamp = _to_cn_naive(
            datetime.fromisoformat(str(raw_ltt).strip().replace("Z", "+00:00"))
        )
    except (TypeError, ValueError):
        return False
    if stamp.date() != ref_now.date():
        return False
    matching_now = order_matching_session_open(ref_now) and (
        (ref_now.hour, ref_now.minute, ref_now.second, ref_now.microsecond) < (15, 0, 0, 0)
    )
    if matching_now:
        ok_vol, _vol = _parse_quote_field(quote, "volume", required_positive=True)
        if not ok_vol:
            return False
        stamp_hms = (stamp.hour, stamp.minute, stamp.second)
        if stamp_hms < (9, 30, 0):
            return False
    age = (ref_now - stamp).total_seconds()
    if -15.0 <= age <= 120.0:
        return True
    now_hhmm = ref_now.hour * 100 + ref_now.minute
    stamp_hhmm = stamp.hour * 100 + stamp.minute
    # 13:00-13:03 afternoon open grace: auction/first tick may still report 11:30 stamp briefly
    if 1300 <= now_hhmm <= 1303 and 1128 <= stamp_hhmm <= 1131:
        return True
    # R31-A8: Determine true limit-lock from board-aware daily price band (supports ±5% ST,
    # ±10% mainboard, ±20% ChiNext/STAR, ±30% BSE; never trusts corrupt raw `pct_change`).
    sym_f = str(getattr(quote, "symbol", "") or "")
    band_f = _quote_daily_price_band(sym_f, str(getattr(quote, "name", "") or ""), prev_c, ref_now.date())
    tick_f = 0.001 if is_etf_symbol(sym_f) else 0.01
    is_limit_locked = bool(
        band_f is not None
        and (
            (band_f[0] > 0 and px <= band_f[0] + tick_f + PRICE_BAND_EPSILON)
            or (math.isfinite(band_f[1]) and px >= band_f[1] - tick_f - PRICE_BAND_EPSILON)
        )
    )
    if is_limit_locked and quote.received_at:
        try:
            recv = _to_cn_naive(
                datetime.fromisoformat(str(quote.received_at).strip().replace("Z", "+00:00"))
            )
            recv_age = (ref_now - recv).total_seconds()
            if -15.0 <= recv_age <= 120.0 and -15.0 <= age <= 3600.0:
                return True
        except (TypeError, ValueError):
            pass
    return False


class ResilientRealtimeProvider(EastMoneyRealtimeProvider):
    def __init__(
        self,
        *,
        strict_matching: bool = False,
        max_matching_age_seconds: float = 60.0,
    ):
        super().__init__(timeout=3., attempts=1, require_market=True)
        self.tencent = FeedHTTP(rate=4., timeout=3.)
        self.strict_matching = bool(strict_matching)
        self.max_matching_age_seconds = float(max_matching_age_seconds)
        self._partial = threading.local()
        self._trace_lock = threading.RLock()
        self._last_trace: dict[str, Any] = {}
        self._last_boundary_wait_global: bool = False

    @property
    def last_boundary_wait(self) -> bool:
        p = getattr(self, "_partial", None)
        if p is not None and hasattr(p, "last_boundary_wait"):
            return bool(p.last_boundary_wait)
        return bool(getattr(self, "_last_boundary_wait_global", False))

    @last_boundary_wait.setter
    def last_boundary_wait(self, value: bool) -> None:
        v = bool(value)
        p = getattr(self, "_partial", None)
        if p is not None:
            p.last_boundary_wait = v
        self._last_boundary_wait_global = v

    def _is_valid_quote(self, quote: RealtimeQuote, now: datetime) -> bool:
        if self.strict_matching:
            return is_quote_matching_valid(
                quote, now, max_age_seconds=self.max_matching_age_seconds
            )
        return _is_quote_fresh(quote, now)

    def consume_last_trace(self) -> dict[str, Any]:
        p = getattr(self, "_partial", None)
        tl_trace = getattr(p, "last_trace", None) if p is not None else None
        if tl_trace is not None:
            p.last_trace = None
            return dict(tl_trace)
        with self._trace_lock:
            snap = dict(self._last_trace)
            self._last_trace = {}
            return snap

    @staticmethod
    def _quote_brief(quote: RealtimeQuote) -> dict[str, Any]:
        return {
            "price": float(getattr(quote, "price", 0.0) or 0.0),
            "open": float(getattr(quote, "open", 0.0) or 0.0),
            "high": float(getattr(quote, "high", 0.0) or 0.0),
            "low": float(getattr(quote, "low", 0.0) or 0.0),
            "prev_close": float(getattr(quote, "previous_close", 0.0) or 0.0),
            "last_trade_time": getattr(quote, "last_trade_time", None),
            "received_at": getattr(quote, "received_at", None),
            "source": getattr(quote, "source", None),
        }

    def _should_cache_quote(self, quote: RealtimeQuote) -> bool:
        """R31-A5: Never cache degraded open=0, invalid-name, or suspicious 511010 quotes."""
        if _is_suspicious_treasury_etf_quote(quote):
            return False
        sym_c = str(getattr(quote, "symbol", "") or "")
        if self.strict_matching:
            ok_op, op_v = _parse_quote_field(quote, "open", required_positive=True)
            if not ok_op or op_v <= 0.0:
                return False
            if not _is_quote_name_valid(getattr(quote, "name", ""), sym_c):
                return False
        return True

    def _allow_stale_error_cache(self) -> bool:
        """R31-A5: Strict matching provider never resurrects stale cache on network outage."""
        return not self.strict_matching

    @staticmethod
    def _is_matching_now(now_dt: datetime) -> bool:
        """R31-A11: Exact >= 15:00:00.000 is post-close off-hours (aligned with `_offhours_window_kind`)."""
        cn = _to_cn_naive(now_dt)
        if (cn.hour, cn.minute, cn.second, cn.microsecond) >= (15, 0, 0, 0):
            return False
        return order_matching_session_open(now_dt)

    @staticmethod
    def _decode_tencent_lines(raw_bytes: bytes) -> str:
        """R31-A13: Decode Tencent batch line-by-line with gb18030 so one corrupt symbol byte
        cannot poison the other 49 healthy quotes in the same batch!"""
        good_lines: list[str] = []
        for raw_line in raw_bytes.splitlines():
            try:
                good_lines.append(raw_line.decode("gb18030"))
            except UnicodeDecodeError:
                continue
        return "\n".join(good_lines)

    def _request_chunk(self, codes):
        output = {}
        errors = []
        fallback_no_open: dict[str, RealtimeQuote] = {}
        primary_missing_name: dict[str, RealtimeQuote] = {}
        fallback_offhours: dict[str, RealtimeQuote] = {}
        suspicious_primary: dict[str, RealtimeQuote] = {}
        boundary_hits: set[str] = set()
        chunk_trace: dict[str, Any] = {
            "requested": list(codes),
            "tencent_raw": {},
            "tencent_rejected": {},
            "eastmoney_fallback": {},
            "errors": [],
        }
        now_start = datetime.now(_CN_TZ)
        matching_start = self._is_matching_now(now_start)
        requested_set = set(codes)
        try:
            response = self.tencent.get(
                "https://qt.gtimg.cn/q="
                + ",".join(dict.fromkeys(qualified_symbol(x) for x in codes))
            )
            raw_tencent = parse_tencent_quotes(
                self._decode_tencent_lines(response.content), requested_set
            )
            now = datetime.now(_CN_TZ)
            matching_now = self._is_matching_now(now)
            offhours_kind_now = "" if matching_now else _offhours_window_kind(now)
            min_ts_map = getattr(self._partial, "min_trade_times", None) or {}
            for code, q in raw_tencent.items():
                try:
                    if code not in requested_set:
                        continue
                    chunk_trace["tencent_raw"][code] = self._quote_brief(q)
                    min_dt = _lookup_min_trade_time(min_ts_map, code)
                    if not _quote_satisfies_min_trade_time(q, min_dt):
                        # Primary quote regressed behind an already-accepted timestamp -> reject & query backup!
                        chunk_trace["tencent_rejected"][code] = self._quote_brief(q)
                        continue
                    if matching_now:
                        if self._is_valid_quote(q, now):
                            # Q05 + R37-#7: Non-ETF stock quotes missing a valid security name
                            # (empty, "-", or bare code) cannot verify ST/delisting status -> query
                            # backup source so we can backfill `name` onto this fresher primary tick
                            # (and re-validate price limits), while preserving `fallback_no_open` for
                            # protective exits if backup fails!
                            if self.strict_matching and not _is_quote_name_valid(getattr(q, "name", ""), code):
                                chunk_trace["tencent_rejected"][code] = self._quote_brief(q)
                                primary_missing_name[code] = q
                                fallback_no_open[code] = replace(q, open=0.0)
                            elif _is_suspicious_treasury_etf_quote(q):
                                # Post-R24 #5: Abnormal >2.5% 511010 quote on primary must trigger
                                # independent Eastmoney backup lookup instead of blocking backup!
                                chunk_trace["tencent_rejected"][code] = self._quote_brief(q)
                                suspicious_primary[code] = q
                            else:
                                output[code] = q
                        else:
                            chunk_trace["tencent_rejected"][code] = self._quote_brief(q)
                            if self.strict_matching and is_quote_matching_valid(
                                q,
                                now,
                                max_age_seconds=self.max_matching_age_seconds,
                                require_open=False,
                            ):
                                # Q03 + R25-C + F07: Sanitize out-of-band `open` to 0.0; if name is
                                # also missing, stash in `primary_missing_name` so backup's verified
                                # name can backfill onto this fresher tick without copying `open`!
                                q_clean = replace(q, open=0.0)
                                if _is_suspicious_treasury_etf_quote(q_clean):
                                    suspicious_primary[code] = q_clean
                                else:
                                    if not _is_quote_name_valid(getattr(q_clean, "name", ""), code):
                                        primary_missing_name[code] = q_clean
                                    fallback_no_open[code] = q_clean
                            elif _is_session_open_boundary_quote(q, now):
                                boundary_hits.add(code)
                    else:
                        if _is_quote_offhours_strict_valid(q, now, offhours_kind_now):
                            if _is_suspicious_treasury_etf_quote(q):
                                chunk_trace["tencent_rejected"][code] = self._quote_brief(q)
                                suspicious_primary[code] = q
                            else:
                                output[code] = q
                        else:
                            chunk_trace["tencent_rejected"][code] = self._quote_brief(q)
                            _stash_offhours_fallback(fallback_offhours, code, q, now)
                except Exception as sym_exc:  # noqa: BLE001
                    errors.append(f"腾讯({code})：{readable_error(sym_exc)}")
                    continue
        except Exception as exc:
            errors.append("腾讯："+readable_error(exc))
        missing = [code for code in codes if code not in output]
        missing_set = set(missing)
        if missing:
            try:
                em_quotes = super()._request_chunk(missing)
                now_em = datetime.now(_CN_TZ)
                matching_em = self._is_matching_now(now_em)
                offhours_kind_em = "" if matching_em else _offhours_window_kind(now_em)
                min_ts_map = getattr(self._partial, "min_trade_times", None) or {}
                for code, q in em_quotes.items():
                    try:
                        # Q02: Strictly reject unsolicited symbols injected by backup provider so
                        # already-accepted primary quotes can NEVER be overwritten!
                        if code not in missing_set or code in output:
                            continue
                        chunk_trace["eastmoney_fallback"][code] = self._quote_brief(q)
                        min_dt = _lookup_min_trade_time(min_ts_map, code)
                        if not _quote_satisfies_min_trade_time(q, min_dt):
                            continue
                        if matching_em:
                            prev_fb = fallback_no_open.get(code)
                            prev_dt = _quote_trade_dt(prev_fb)
                            em_dt = _quote_trade_dt(q)
                            prev_name_valid = (
                                prev_fb is not None
                                and _is_quote_name_valid(getattr(prev_fb, "name", ""), code)
                            )
                            if self._is_valid_quote(q, now_em):
                                q_name_valid = (not self.strict_matching) or _is_quote_name_valid(
                                    getattr(q, "name", ""), code
                                )
                                if q_name_valid:
                                    # Post-R24 #5 + R25-C: For 511010, healthy (<=2.5%) ALWAYS beats
                                    # suspicious (>2.5%) across primary & backup regardless of source order!
                                    q_em_susp = _is_suspicious_treasury_etf_quote(q)
                                    susp_q = suspicious_primary.get(code)
                                    if q_em_susp:
                                        if prev_fb is not None and not _is_suspicious_treasury_etf_quote(prev_fb):
                                            # Keep healthy Tencent fallback instead of corrupt Eastmoney!
                                            continue
                                        if susp_q is not None:
                                            susp_dt = _quote_trade_dt(susp_q)
                                            if susp_dt is not None and em_dt is not None and em_dt < susp_dt:
                                                output[code] = susp_q
                                            else:
                                                output[code] = q
                                            continue
                                    # R37-#7: If primary delivered a FRESHER quote whose only defect
                                    # was a blank/placeholder security name, backfill the backup's
                                    # verified name onto the fresher primary quote and re-validate
                                    # daily price limits (catching ST ±5% violations) instead of
                                    # discarding a fresher stop-loss print for a 20s-stale backup!
                                    prim_mn = primary_missing_name.get(code)
                                    prim_mn_dt = _quote_trade_dt(prim_mn)
                                    if (
                                        prim_mn is not None
                                        and prim_mn_dt is not None
                                        and em_dt is not None
                                        and prim_mn_dt > em_dt
                                    ):
                                        merged_pq = replace(prim_mn, name=q.name)
                                        if not _is_suspicious_treasury_etf_quote(merged_pq):
                                            if self._is_valid_quote(merged_pq, now_em):
                                                output[code] = merged_pq
                                                continue
                                            if self.strict_matching and is_quote_matching_valid(
                                                merged_pq,
                                                now_em,
                                                max_age_seconds=self.max_matching_age_seconds,
                                                require_open=False,
                                            ):
                                                fallback_no_open[code] = replace(merged_pq, open=0.0)
                                                continue
                                            # Primary quote failed re-validation once real security name
                                            # (e.g. ST ±5% limit) was known -> drop its unverified fallback!
                                            fallback_no_open.pop(code, None)
                                    # Source-order-independent freshest-observation rule: never let a
                                    # STALE older backup quote overwrite a newer valid-name sell-side tick,
                                    # but NEVER let an invalid-name prev_fb suppress a valid-name backup quote!
                                    if (
                                        prev_name_valid
                                        and prev_dt is not None
                                        and em_dt is not None
                                        and em_dt < prev_dt
                                    ):
                                        continue
                                    output[code] = q
                                else:
                                    if prev_fb is None or (
                                        em_dt is not None and (prev_dt is None or em_dt > prev_dt)
                                    ):
                                        fallback_no_open[code] = replace(q, open=0.0)
                            elif (
                                self.strict_matching
                                and is_quote_matching_valid(
                                    q,
                                    now_em,
                                    max_age_seconds=self.max_matching_age_seconds,
                                    require_open=False,
                                )
                            ):
                                # F07: Even when backup itself lacks `open`, its verified `name` can
                                # still validate & backfill a fresher `primary_missing_name` tick
                                # (never copying `open` across sources!) instead of overwriting with
                                # a stale backup quote!
                                q_em_name_ok = _is_quote_name_valid(getattr(q, "name", ""), code)
                                prim_mn_fb = primary_missing_name.get(code)
                                prim_mn_fb_dt = _quote_trade_dt(prim_mn_fb)
                                if (
                                    q_em_name_ok
                                    and prim_mn_fb is not None
                                    and prim_mn_fb_dt is not None
                                    and em_dt is not None
                                    and prim_mn_fb_dt > em_dt
                                ):
                                    merged_pq_fb = replace(prim_mn_fb, name=q.name)
                                    if not _is_suspicious_treasury_etf_quote(merged_pq_fb):
                                        if self._is_valid_quote(merged_pq_fb, now_em):
                                            output[code] = merged_pq_fb
                                            continue
                                        if is_quote_matching_valid(
                                            merged_pq_fb,
                                            now_em,
                                            max_age_seconds=self.max_matching_age_seconds,
                                            require_open=False,
                                        ):
                                            fallback_no_open[code] = replace(merged_pq_fb, open=0.0)
                                            continue
                                        fallback_no_open.pop(code, None)
                                        prev_fb = None
                                        prev_dt = None
                                        prev_name_valid = False
                                q_em_clean = replace(q, open=0.0)
                                q_em_clean_susp = _is_suspicious_treasury_etf_quote(q_em_clean)
                                if q_em_clean_susp:
                                    if prev_fb is None:
                                        susp_prev_o = suspicious_primary.get(code)
                                        susp_prev_dt = _quote_trade_dt(susp_prev_o)
                                        if susp_prev_o is None or (
                                            em_dt is not None and (susp_prev_dt is None or em_dt > susp_prev_dt)
                                        ):
                                            suspicious_primary[code] = q_em_clean
                                elif prev_fb is None or (
                                    (not prev_name_valid and q_em_name_ok)
                                    or (em_dt is not None and (prev_dt is None or em_dt > prev_dt))
                                ):
                                    fallback_no_open[code] = q_em_clean
                            elif _is_session_open_boundary_quote(q, now_em):
                                boundary_hits.add(code)
                        else:
                            if _is_quote_offhours_strict_valid(q, now_em, offhours_kind_em):
                                susp_q = suspicious_primary.get(code)
                                fb_oh = fallback_offhours.get(code)
                                if _is_suspicious_treasury_etf_quote(q):
                                    # R31-A4: Preserve a healthy off-hours Tencent fallback instead of
                                    # overwriting with a corrupt >2.5% EastMoney 511010 quote!
                                    if fb_oh is not None and not _is_suspicious_treasury_etf_quote(fb_oh):
                                        continue
                                    if susp_q is not None:
                                        susp_dt = _quote_trade_dt(susp_q)
                                        em_dt_oh = _quote_trade_dt(q)
                                        if susp_dt is not None and em_dt_oh is not None and em_dt_oh < susp_dt:
                                            output[code] = susp_q
                                        else:
                                            output[code] = q
                                    else:
                                        output[code] = q
                                else:
                                    output[code] = q
                            else:
                                _stash_offhours_fallback(fallback_offhours, code, q, now_em)
                    except Exception as sym_exc:  # noqa: BLE001
                        errors.append(f"东方财富({code})：{readable_error(sym_exc)}")
                        continue
            except Exception as exc:
                errors.append("东方财富："+readable_error(exc))
        now_end = datetime.now(_CN_TZ)
        matching_end = self._is_matching_now(now_end)
        # Protective fallback: if BOTH providers lacked `open` (while price/vol/prev_close/ts are valid),
        # deliver the freshest `open=0` quote so held-position stop-loss exits still fire while AUTO BUYs defer!
        # Off-hours fallback: during pre-open, lunch, or post-close, deliver the freshest non-future sane
        # quote stashed in `fallback_offhours` if both providers failed strict freshness.
        for code in codes:
            if code not in output:
                # R25-C: Healthy backup fallbacks (`fallback_no_open` / `fallback_offhours`) MUST
                # strictly outrank a suspicious >2.5% `511010` primary quote!
                if code in fallback_no_open:
                    output[code] = fallback_no_open[code]
                elif (
                    (not matching_end)
                    and code in fallback_offhours
                    and (
                        code not in suspicious_primary
                        or not _is_suspicious_treasury_etf_quote(fallback_offhours[code])
                    )
                ):
                    output[code] = fallback_offhours[code]
                elif code in suspicious_primary:
                    # Backup unavailable/failed: pass suspicious primary quote through so broker's
                    # causal 2.5% halt guard still protects the account rather than dropping the tick.
                    output[code] = suspicious_primary[code]
                elif (not matching_end) and code in fallback_offhours:
                    output[code] = fallback_offhours[code]
        chunk_trace["errors"] = list(errors)
        missing_codes = [code for code in codes if code not in output]
        all_missing_boundary = bool(
            (matching_start or matching_end)
            and missing_codes
            and all(
                (code in boundary_hits)
                or is_stock_closing_call_auction(now_end, code)
                or is_stock_closing_call_auction(now_start, code)
                for code in missing_codes
            )
        )
        is_boundary_wait = bool(all_missing_boundary)
        chunk_trace["boundary_wait"] = is_boundary_wait
        prev_chunks = getattr(self._partial, "trace_chunks", None)
        if prev_chunks is not None:
            prev_chunks.append(chunk_trace)
        if any(code not in output for code in codes):
            if is_boundary_wait:
                self._partial.boundary_wait = True
                return output
            message = "实时行情不完整；"+"；".join(errors)
            if not output:
                raise DataError(message)
            self._partial.errors = getattr(self._partial, "errors", []) + [message]
        return output

    def fetch_many(self, symbols, *, force=False, min_trade_times=None):
        norm_min_ts = _normalize_min_trade_times(min_trade_times)
        self._partial.errors = []
        self._partial.trace_chunks = []
        self._partial.boundary_wait = False
        self._partial.min_trade_times = norm_min_ts
        self.last_boundary_wait = False
        self.last_error = None
        t_start = datetime.now(_CN_TZ).isoformat(timespec="milliseconds")
        t_end: str | None = None
        filtered_out: list[str] = []
        quotes: dict[str, RealtimeQuote] = {}
        try:
            if norm_min_ts:
                try:
                    quotes = super().fetch_many(symbols, force=force, min_trade_times=norm_min_ts)
                except TypeError:
                    quotes = super().fetch_many(symbols, force=force)
            else:
                quotes = super().fetch_many(symbols, force=force)
            t_end = datetime.now(_CN_TZ).isoformat(timespec="milliseconds")
            # R31-A13: Merge sibling chunk errors instead of clobbering `super().fetch_many`'s `last_error`!
            if self._partial.errors:
                merged_errs: list[str] = []
                if self.last_error:
                    merged_errs.append(self.last_error)
                for p_err in self._partial.errors:
                    if p_err and p_err not in merged_errs:
                        merged_errs.append(p_err)
                self.last_error = "；".join(merged_errs) if merged_errs else None
            now = datetime.now(_CN_TZ)
            if norm_min_ts and quotes:
                non_regressed = {}
                for code, quote in quotes.items():
                    if _quote_satisfies_min_trade_time(
                        quote, _lookup_min_trade_time(norm_min_ts, code)
                    ):
                        non_regressed[code] = quote
                    else:
                        filtered_out.append(code)
                quotes = non_regressed
            if self._is_matching_now(now):
                fresh = {}
                boundary_filtered: list[str] = []
                for code, quote in quotes.items():
                    try:
                        valid_q = (
                            is_quote_matching_valid(
                                quote,
                                now,
                                max_age_seconds=self.max_matching_age_seconds,
                                require_open=False,
                            )
                            if self.strict_matching
                            else self._is_valid_quote(quote, now)
                        )
                    except Exception:  # noqa: BLE001
                        valid_q = False
                    if valid_q:
                        fresh[code] = quote
                    else:
                        filtered_out.append(code)
                        try:
                            if is_stock_closing_call_auction(now, code) or _is_session_open_boundary_quote(quote, now):
                                boundary_filtered.append(code)
                        except Exception:  # noqa: BLE001
                            pass
                if len(fresh) != len(quotes):
                    if filtered_out and len(boundary_filtered) == len(filtered_out):
                        self._partial.boundary_wait = True
                    else:
                        pf_msg = (
                            f"部分实时行情不符合{int(self.max_matching_age_seconds)}秒撮合时效要求，"
                            "已禁止用无效价格撮合"
                            if self.strict_matching
                            else "部分实时行情超过120秒未更新，已禁止用旧价格撮合"
                        )
                        if self.last_error and pf_msg not in self.last_error:
                            self.last_error = f"{self.last_error}；{pf_msg}"
                        elif not self.last_error:
                            self.last_error = pf_msg
                quotes = fresh
            has_fetch_error = bool(self.last_error or self._partial.errors)
            self.last_boundary_wait = bool(
                not quotes and getattr(self._partial, "boundary_wait", False) and not has_fetch_error
            )
            if self.last_boundary_wait:
                self.last_error = None
            return quotes
        except Exception as exc:
            if not self.last_error:
                self.last_error = readable_error(exc)
            raise
        finally:
            # R31-A13: Always clear thread-local `min_trade_times` and record `trace_snap` even on failure!
            self._partial.min_trade_times = {}
            if t_end is None:
                t_end = datetime.now(_CN_TZ).isoformat(timespec="milliseconds")
            trace_snap = {
                "started_at": t_start,
                "finished_at": t_end,
                "strict_matching": self.strict_matching,
                "boundary_wait": self.last_boundary_wait,
                "chunks": list(getattr(self._partial, "trace_chunks", []) or []),
                "post_filtered": filtered_out,
                "last_error": self.last_error,
            }
            self._partial.last_trace = trace_snap
            with self._trace_lock:
                self._last_trace = trace_snap


class ResilientUniverseProvider(EastMoneyUniverseProvider):
    """Sina independent full security list; retain existing permission filters."""
    def __init__(self, **kwargs):
        super().__init__(timeout=3., attempts=1, page_workers=3, **kwargs)
        self.sina = FeedHTTP(rate=4.)
        self.live_source = "sina-universe"

    def _fetch_live(self, *, include_chinext, include_star_market):
        try:
            items = self._sina_universe(
                include_chinext=include_chinext,
                include_star_market=include_star_market,
            )
            self.live_source = "sina-universe"
            return items
        except Exception as exc:
            self.last_warning = "新浪股票池失败，改用东财："+readable_error(exc)
            items = super()._fetch_live(include_chinext=include_chinext,
                                       include_star_market=include_star_market)
            self.live_source = "eastmoney-universe"
            return items

    def _sina_universe(
        self,
        *,
        include_chinext: bool = False,
        include_star_market: bool = False,
    ):
        base = "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
        last_err: DataError | None = None
        for consistency_attempt in range(2):
            raw_total = self.sina.get(
                base + "Market_Center.getHQNodeStockCount", params={"node": "hs_a"}
            ).json()
            if isinstance(raw_total, bool) or raw_total is None:
                raise DataError("股票池总数异常")
            total = int(raw_total)
            if not 3000 <= total <= 15000:
                raise DataError("股票池总数异常")
            expected_pages = math.ceil(total / 80)

            def page(n):
                rows = self.sina.get(base + "Market_Center.getHQNodeData", params={
                    "node": "hs_a", "page": n, "num": 80, "sort": "symbol", "asc": 1}).json()
                if not isinstance(rows, list) or not rows:
                    raise DataError(f"股票池第{n}页为空，分页不完整")
                return rows

            with ThreadPoolExecutor(max_workers=3) as pool:
                pages = list(pool.map(page, range(1, expected_pages + 1)))

            try:
                seen_all: dict[str, EquitySnapshot] = {}
                seen_non_hs: set[str] = set()
                duplicate_symbols: list[str] = []
                conflicting_symbols: list[str] = []
                for page_idx, batch in enumerate(pages, start=1):
                    expected_len = (
                        80 if page_idx < expected_pages else (total - (expected_pages - 1) * 80)
                    )
                    if len(batch) < expected_len:
                        raise DataError(
                            f"股票池第{page_idx}/{expected_pages}页行数不足"
                            f"（{len(batch)}/{expected_len}），分页不完整，拒绝把残缺列表存入缓存"
                        )
                    page_active = 0
                    page_pos_mc = 0
                    page_pos_fmc = 0
                    for row in batch:
                        if not isinstance(row, dict):
                            raise DataError("股票池行结构异常，分页不完整")
                        symbol = str(row.get("symbol") or "").strip().lower()
                        code = str(row.get("code") or "").strip()
                        if len(symbol) != 8 or symbol[:2] not in ("sh", "sz") or len(code) != 6 or not code.isdigit():
                            if symbol[:2] in ("sh", "sz"):
                                raise DataError("股票池代码和交易所不匹配")
                            if len(symbol) == 8 and symbol.startswith("bj") and len(code) == 6 and code.isdigit() and symbol[2:] == code:
                                if not (code.startswith(_BSE_FEED_PREFIXES) or code.startswith("899")):
                                    raise DataError("股票池代码和交易所不匹配")
                                if symbol in seen_non_hs and symbol not in duplicate_symbols:
                                    duplicate_symbols.append(symbol)
                                seen_non_hs.add(symbol)
                            elif symbol[:2] == "bj":
                                raise DataError("股票池代码和交易所不匹配")
                            else:
                                # R31-A10: Fail closed on unrecognized non-sh/sz/bj row structures!
                                raise DataError(f"股票池存在无法识别的代码行：{symbol!r}/{code!r}")
                            continue
                        if symbol[2:] != code:
                            raise DataError("股票池代码和交易所不匹配")
                        if code.startswith(_BSE_FEED_PREFIXES) or code.startswith("899"):
                            expected_exch = "bj"
                        else:
                            expected_exch = "sh" if _expected_market_for_code(code) == 1 else "sz"
                        if symbol[:2] != expected_exch:
                            raise DataError("股票池代码和交易所不匹配")

                        def _sina_num(raw_v: Any, *, allow_negative: bool = False) -> float:
                            if raw_v in (None, "", "-", "--"):
                                return 0.0
                            if isinstance(raw_v, bool):
                                raise DataError("股票池含布尔型异常数值")
                            try:
                                val = number(raw_v)
                            except (ValueError, TypeError) as exc:
                                raise DataError(f"股票池含非法数值：{raw_v!r}") from exc
                            if not allow_negative and val < 0.0:
                                raise DataError(f"股票池含负数值：{val}")
                            return val

                        snap = EquitySnapshot(
                            symbol=code,
                            name=str(row.get("name") or "").strip(),
                            price=_sina_num(row.get("trade")),
                            pct_change=_sina_num(row.get("changepercent"), allow_negative=True),
                            volume=_sina_num(row.get("volume")) / 100.,
                            amount=_sina_num(row.get("amount")),
                            market_cap=_sina_num(row.get("mktcap")) * 10_000,
                            float_market_cap=_sina_num(row.get("nmc")) * 10_000,
                        )
                        if symbol in seen_all:
                            if symbol not in duplicate_symbols:
                                duplicate_symbols.append(symbol)
                            if _snapshots_conflict(seen_all[symbol], snap):
                                if symbol not in conflicting_symbols:
                                    conflicting_symbols.append(symbol)
                        else:
                            seen_all[symbol] = snap
                        if code.startswith(_SUPPORTED_PREFIXES) and "退" not in snap.name:
                            page_active += 1
                            if snap.market_cap > 0:
                                page_pos_mc += 1
                            if snap.float_market_cap > 0:
                                page_pos_fmc += 1
                    if page_active >= 10:
                        if page_pos_mc < page_active * 0.90 or page_pos_fmc < page_active * 0.90:
                            raise DataError(
                                f"股票池第{page_idx}/{expected_pages}页有效市值缺失，分页不完整，拒绝把残缺列表存入缓存"
                            )
                if conflicting_symbols:
                    sample = ",".join(sorted(conflicting_symbols)[:5])
                    raise DataError(
                        f"股票池存在冲突重复记录（{len(conflicting_symbols)}只，如 {sample}），分页不完整，拒绝把残缺列表存入缓存"
                    )
                unique_total = len(seen_all) + len(seen_non_hs)
                if duplicate_symbols or unique_total < total:
                    raise DataError(
                        f"股票池分页不完整（唯一代码 {unique_total}/{total}，重复 {len(duplicate_symbols)}），拒绝把残缺列表存入缓存"
                    )
                result = [
                    snap
                    for snap in (seen_all[k] for k in sorted(seen_all))
                    if snap.symbol.startswith(_SUPPORTED_PREFIXES)
                ]
                mainboard_cnt = sum(
                    1 for item in result if is_main_board_symbol(item.symbol)
                )
                chinext_cnt = sum(
                    1 for item in result if is_chinext_symbol(item.symbol)
                )
                star_cnt = sum(
                    1 for item in result if is_star_market_symbol(item.symbol)
                )
                allowed_cnt = sum(
                    1
                    for item in result
                    if is_symbol_allowed(
                        item.symbol,
                        chinext_enabled=include_chinext,
                        star_market_enabled=include_star_market,
                    )
                )
                min_supported = (
                    2500
                    + (900 if include_chinext else 0)
                    + (400 if include_star_market else 0)
                )
                if mainboard_cnt < 2500:
                    raise DataError(
                        f"股票池主板覆盖不足（{mainboard_cnt}/2500），拒绝把残缺列表存入缓存"
                    )
                if include_chinext and chinext_cnt < 500:
                    raise DataError("股票池创业板覆盖不足，拒绝把残缺列表存入缓存")
                if include_star_market and star_cnt < 200:
                    raise DataError("股票池科创板覆盖不足，拒绝把残缺列表存入缓存")
                if allowed_cnt < min_supported:
                    raise DataError(
                        f"股票池受支持代码数不足（{allowed_cnt}/{min_supported}），拒绝把残缺列表存入缓存"
                    )
                drop_chinext = (not include_chinext) and chinext_cnt < 500
                drop_star = (not include_star_market) and star_cnt < 200
                if drop_chinext or drop_star:
                    result = [
                        item
                        for item in result
                        if not (drop_chinext and is_chinext_symbol(item.symbol))
                        and not (drop_star and is_star_market_symbol(item.symbol))
                    ]
                active_items = [item for item in result if "退" not in item.name]
                if not active_items:
                    raise DataError("股票池有效标的为空，分页不完整")
                pos_mc = sum(1 for item in active_items if item.market_cap > 0)
                pos_fmc = sum(1 for item in active_items if item.float_market_cap > 0)
                if pos_mc < len(active_items) * 0.99 or pos_fmc < len(active_items) * 0.99:
                    raise DataError(
                        f"股票池有效市值覆盖不足（总市值 {pos_mc}/{len(active_items)}，"
                        f"流通市值 {pos_fmc}/{len(active_items)}），拒绝把残缺列表存入缓存"
                    )
                self.last_completeness = {
                    "complete": True,
                    "source": "sina-universe",
                    "upstream_total": total,
                    "expected_pages": expected_pages,
                    "unique_raw": len(seen_all),
                    "supported": len(result),
                    "positive_mcap": pos_mc,
                    "positive_float_mcap": pos_fmc,
                }
                return tuple(result)
            except DataError as exc:
                last_err = exc
                if consistency_attempt == 0:
                    continue
                raise
        raise last_err or DataError("股票池分页不完整，拒绝把残缺列表存入缓存")
