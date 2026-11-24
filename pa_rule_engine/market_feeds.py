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
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime

import requests

from .background_checks import readable_error
from .data import DataError, EastMoneyProvider, FetchResult, _CN_TZ, _mark_forming_bar
from .models import Bar
from .realtime import EastMoneyRealtimeProvider, RealtimeQuote, order_matching_session_open
from .universe import EastMoneyUniverseProvider, EquitySnapshot, _SUPPORTED_PREFIXES


def qualified_symbol(symbol: str) -> str:
    raw = str(symbol).lower().replace(".", "").strip()
    if re.fullmatch(r"(?:sh|sz)\d{6}", raw):
        return raw
    if re.fullmatch(r"\d{6}", raw):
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


def validate_bars(bars: list[Bar]) -> None:
    if not bars:
        raise DataError("行情返回空K线")
    previous = None
    today = datetime.now(_CN_TZ).date()
    for bar in bars:
        if previous is not None and bar.time <= previous:
            raise DataError("K线日期重复或顺序异常")
        if bar.time.date() > today:
            raise DataError("行情包含未来日期")
        for value in (bar.open, bar.high, bar.low, bar.close, bar.volume, bar.amount, bar.turnover_rate):
            number(value)
        bar.validate()
        if min(bar.volume, bar.amount, bar.turnover_rate) < 0:
            raise DataError("行情含负成交量、成交额或换手率")
        if bar.volume > 0 and bar.amount <= 0:
            raise DataError("有成交量但缺少真实成交额，拒绝估算")
        previous = bar.time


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

    def status(self) -> dict:
        with self._lock:
            return {"daily_primary": "腾讯", "minute_primary": "新浪",
                    "backup": "东方财富", "cache_entries": len(self._cache),
                    "expected_closed_day": str(self._expected_closed_day) if self._expected_closed_day else None,
                    "requests": dict(self._counts), "last_fallback": self._last_fallback}

    def fetch(self, symbol, timeframe, *, bars=180, adjust="qfq", closed_only=True):
        qualified = qualified_symbol(symbol)
        if adjust not in ("qfq", "hfq", "none", ""):
            raise DataError("不支持的复权方式")
        now = datetime.now(_CN_TZ)
        # Never carry a prior day's adjusted series through an ex-right day,
        # nor an intraday snapshot into the post-close signal calculation.
        epoch = (now.date().isoformat(), now.hour >= 15)
        key = (qualified, adjust, epoch)
        if timeframe == "1d" and closed_only:
            with self._key_locks[hash(key) % len(self._key_locks)]:
                with self._lock:
                    cached = self._cache.get(key)
                ttl = min(self.cache_seconds, 300.) if qualified == "sh000510" else self.cache_seconds
                current_date = (cached and cached[2].bars and
                                (self._expected_closed_day is None or
                                 cached[2].bars[-1].time.date() >= self._expected_closed_day))
                if current_date and time.monotonic()-cached[0] < ttl and cached[1] >= bars:
                    with self._lock:
                        self._counts["cache_hit"] += 1
                    return replace(cached[2], bars=cached[2].bars[-bars:])
                # Fetch the annual-activity window once, not 180 now and 270
                # again for each finalist. Cache only verified closed bars.
                requested = max(300, bars)
                result = self._fetch_live(qualified, timeframe, requested, adjust, True)
                with self._lock:
                    self._cache = {k: v for k, v in self._cache.items() if k[2] == epoch}
                    self._cache[key] = (time.monotonic(), requested, result)
                return replace(result, bars=result.bars[-bars:])
        return self._fetch_live(qualified, timeframe, bars, adjust, closed_only)

    def _fetch_live(self, symbol, timeframe, bars, adjust, closed_only):
        if timeframe not in ("1d", "5m", "15m", "30m", "60m"):
            raise DataError(f"不支持周期：{timeframe}")
        errors = []
        primary = self._daily if timeframe == "1d" else self._minute
        for name, fetch in (("腾讯" if timeframe == "1d" else "新浪", primary),
                            ("东方财富", self._east)):
            try:
                result = fetch(symbol, timeframe, bars, adjust, closed_only)
                validate_bars(list(result.bars))
                if result.symbol != symbol[2:]:
                    raise DataError("返回的行情代码与请求不一致")
                with self._lock:
                    if timeframe == "1d" and closed_only:
                        last_day = result.bars[-1].time.date()
                        if self._expected_closed_day is not None and last_day < self._expected_closed_day:
                            raise DataError(f"日K仍停留在{last_day}，最新已收盘日为{self._expected_closed_day}")
                        if symbol == "sh000510":
                            self._expected_closed_day = last_day
                    self._counts[result.source] += 1
                    if errors:
                        self._last_fallback = {"at": datetime.now().isoformat(timespec="seconds"),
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
        adj = "" if adjust in ("none", "") else adjust
        payload = self.tencent.get(
            "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get",
            params={"param": f"{symbol},day,,,{min(1205, bars+5)},{adj}"}).json()
        if payload.get("code") not in (0, None):
            raise DataError(str(payload.get("msg") or "腾讯日K响应错误"))
        data = (payload.get("data") or {}).get(symbol) or {}
        index = symbol.startswith("sh000") or symbol.startswith("sz399")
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
        validate_bars(parsed)
        parsed = _mark_forming_bar(parsed, "1d")
        if closed_only:
            parsed = [bar for bar in parsed if bar.closed]
        qt = (data.get("qt") or {}).get(symbol) or []
        name = str(qt[1]) if len(qt) > 2 else symbol[2:]
        source = "tencent-daily+identity-verified" if identity_adjustment else "tencent-daily"
        return FetchResult(symbol[2:], name, timeframe, tuple(parsed[-bars:]), source)

    def _verify_identity_adjustment(self, symbol, adj, dates):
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
        validate_bars(parsed)
        source = "sina-minute"
        if adjust not in ("none", "") and not symbol.startswith(("sh000", "sz399")):
            # Derive factors from the SAME vendor's raw/adjusted daily series.
            # Never infer missing amount from close*volume or borrow a factor
            # from a different date. Fail closed if factor dates are missing.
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
        return FetchResult(symbol[2:], symbol[2:], timeframe, tuple(parsed[-bars:]), source)


def parse_tencent_quotes(text: str, wanted: set[str]) -> dict[str, RealtimeQuote]:
    result = {}
    now = datetime.now(_CN_TZ)
    for symbol, content in re.findall(r'v_((?:sh|sz)\d{6})="([^"]*)"', text):
        code = symbol[2:]
        if code not in wanted:
            continue
        fields = content.split("~")
        try:
            if len(fields) < 39 or fields[2] != code:
                continue
            traded = datetime.strptime(fields[30], "%Y%m%d%H%M%S").replace(tzinfo=_CN_TZ)
            price = number(fields[3])
            if price <= 0 or traded > now:
                continue
            divisor = 100. if symbol.startswith(("sh688", "sh689")) else 1.
            result[code] = RealtimeQuote(
                symbol=code, name=fields[1], price=price, previous_close=number(fields[4]),
                open=number(fields[5]), high=number(fields[33]), low=number(fields[34]),
                volume=number(fields[6])/divisor, amount=number(fields[37])*10_000,
                pct_change=number(fields[32]), turnover_rate=number(fields[38]),
                last_trade_time=traded.isoformat(timespec="seconds"),
                received_at=now.isoformat(timespec="seconds"), source="tencent-realtime")
        except (ValueError, TypeError, DataError):
            continue
    return result


class ResilientRealtimeProvider(EastMoneyRealtimeProvider):
    def __init__(self):
        super().__init__(timeout=3., attempts=1)
        self.tencent = FeedHTTP(rate=4., timeout=3.)
        self._partial = threading.local()

    def _request_chunk(self, codes):
        output = {}
        errors = []
        try:
            response = self.tencent.get("https://qt.gtimg.cn/q="+",".join(qualified_symbol(x) for x in codes))
            output = parse_tencent_quotes(response.content.decode("gbk"), set(codes))
            now = datetime.now(_CN_TZ)
            if order_matching_session_open(now):
                output = {code: q for code, q in output.items() if
                          0 <= (now-datetime.fromisoformat(q.last_trade_time)).total_seconds() <= 120}
        except Exception as exc:
            errors.append("腾讯："+readable_error(exc))
        missing = [code for code in codes if code not in output]
        if missing:
            try:
                output.update(super()._request_chunk(missing))
            except Exception as exc:
                errors.append("东方财富："+readable_error(exc))
        if any(code not in output for code in codes):
            message = "实时行情不完整；"+"；".join(errors)
            if not output:
                raise DataError(message)
            self._partial.errors = getattr(self._partial, "errors", []) + [message]
        return output

    def fetch_many(self, symbols, *, force=False):
        self._partial.errors = []
        quotes = super().fetch_many(symbols, force=force)
        if self._partial.errors:
            self.last_error = "；".join(self._partial.errors)
        now = datetime.now(_CN_TZ)
        if order_matching_session_open(now):
            fresh = {}
            for code, quote in quotes.items():
                try:
                    stamp = datetime.fromisoformat(str(quote.last_trade_time))
                    stamp = stamp.replace(tzinfo=_CN_TZ) if stamp.tzinfo is None else stamp
                    if stamp.date() == now.date() and 0 <= (now-stamp).total_seconds() <= 120:
                        fresh[code] = quote
                except (TypeError, ValueError):
                    pass
            if len(fresh) != len(quotes):
                self.last_error = "部分实时行情超过120秒未更新，已禁止用旧价格撮合"
            return fresh
        return quotes


class ResilientUniverseProvider(EastMoneyUniverseProvider):
    """Sina independent full security list; retain existing permission filters."""
    def __init__(self, **kwargs):
        super().__init__(timeout=3., attempts=1, page_workers=3, **kwargs)
        self.sina = FeedHTTP(rate=4.)
        self.live_source = "sina-universe"

    def _fetch_live(self, *, include_chinext, include_star_market):
        try:
            items = self._sina_universe()
            self.live_source = "sina-universe"
            return items
        except Exception as exc:
            self.last_warning = "新浪股票池失败，改用东财："+readable_error(exc)
            items = super()._fetch_live(include_chinext=include_chinext,
                                       include_star_market=include_star_market)
            self.live_source = "eastmoney-universe"
            return items

    def _sina_universe(self):
        base = "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
        total = int(self.sina.get(base+"Market_Center.getHQNodeStockCount", params={"node": "hs_a"}).json())
        if not 3000 <= total <= 15000:
            raise DataError("股票池总数异常")
        def page(n):
            rows = self.sina.get(base+"Market_Center.getHQNodeData", params={
                "node": "hs_a", "page": n, "num": 80, "sort": "symbol", "asc": 1}).json()
            if not isinstance(rows, list) or not rows:
                raise DataError(f"股票池第{n}页为空")
            return rows
        with ThreadPoolExecutor(max_workers=3) as pool:
            pages = list(pool.map(page, range(1, math.ceil(total/80)+1)))
        rows = {str(row["symbol"]): row for batch in pages for row in batch}
        if len(rows) < total*.99:
            raise DataError("股票池分页不完整，拒绝把残缺列表存入缓存")
        result = []
        for symbol, row in rows.items():
            code = str(row["code"])
            if symbol[:2] not in ("sh", "sz") or not code.startswith(_SUPPORTED_PREFIXES):
                continue
            if symbol[2:] != code:
                raise DataError("股票池代码和交易所不匹配")
            result.append(EquitySnapshot(
                symbol=code, name=str(row["name"]), price=number(row.get("trade") or 0),
                pct_change=number(row.get("changepercent") or 0),
                volume=number(row.get("volume") or 0)/100., amount=number(row.get("amount") or 0),
                market_cap=number(row.get("mktcap") or 0)*10_000,
                float_market_cap=number(row.get("nmc") or 0)*10_000))
        return tuple(result)
