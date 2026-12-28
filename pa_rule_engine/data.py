from __future__ import annotations

import csv
import math
import re
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

try:
    from curl_cffi import requests as _http  # type: ignore[import-not-found]

    _CURL_CFFI = True
except ImportError:  # pragma: no cover - depends on local environment
    import requests as _http

    _CURL_CFFI = False

from .models import Bar
from .background_checks import readable_error

_CN_TZ = ZoneInfo("Asia/Shanghai")
_DATETIME_TYPE = datetime


def _to_cn_naive(dt: datetime) -> datetime:
    if dt.tzinfo is not None and dt.utcoffset() is not None:
        return dt.astimezone(_CN_TZ).replace(tzinfo=None)
    return dt


def _is_valid_ohlcv(
    op: float,
    hi: float,
    lo: float,
    cl: float,
    vol: float,
    amt: float,
    turnover: float = 0.0,
    *,
    require_amount_parity: bool = True,
) -> bool:
    if not all(math.isfinite(v) for v in (op, hi, lo, cl, vol, amt, turnover)):
        return False
    if min(op, hi, lo, cl) <= 0.0:
        return False
    if lo > min(op, cl) or hi < max(op, cl):
        return False
    if vol < 0.0 or amt < 0.0 or turnover < 0.0:
        return False
    if require_amount_parity and ((vol > 0.0 and amt <= 0.0) or (vol <= 0.0 and amt > 0.0)):
        return False
    return True
_KLT = {"5m": "5", "15m": "15", "30m": "30", "60m": "60", "1d": "101"}
_FQT = {"none": "0", "": "0", "qfq": "1", "hfq": "2"}
_HOSTS = (
    "push2his.eastmoney.com",
    "33.push2his.eastmoney.com",
    "push2delay.eastmoney.com",
)
_UT = "fa5fd1943c7b386f172d6893dbfba10b"


class DataError(RuntimeError):
    pass


def _validate_bars_count(bars: Any, *, allow_none: bool = False) -> int | None:
    if bars is None and allow_none:
        return None
    if isinstance(bars, bool) or not isinstance(bars, int) or bars < 1:
        raise DataError(f"K线数量 bars 必须为正整数（>= 1），收到：{bars!r}")
    return bars


@dataclass(frozen=True)
class FetchResult:
    symbol: str
    name: str
    timeframe: str
    bars: tuple[Bar, ...]
    source: str
    qualified_symbol: str = ""


class EastMoneyProvider:
    """Small standalone East Money K-line client for A shares and common indices."""

    def __init__(self, *, timeout: float = 8.0, attempts: int = 2) -> None:
        self.timeout = timeout
        self.attempts = attempts
        self._connections = threading.local()
        self._network_lock = threading.Lock()
        self._network_failures = 0
        self._retry_after = 0.
        self._last_good_request = 0.
        self._preferred_host = _HOSTS[0]

    def _transport(self):
        # Reuse connections within each scan worker, not across threads.
        session = getattr(self._connections, "session", None)
        if session is None:
            factory = getattr(_http, "Session", None)
            session = factory() if factory else _http
            self._connections.session = session
        return session

    def _discard_connection(self) -> None:
        session = getattr(self._connections, "session", None)
        if session is not None and session is not _http:
            session.close()
        self._connections.session = None

    def fetch(
        self,
        symbol: str,
        timeframe: str,
        *,
        bars: int = 180,
        adjust: str = "qfq",
        closed_only: bool = True,
    ) -> FetchResult:
        validated_bars = _validate_bars_count(bars, allow_none=False)
        assert validated_bars is not None
        bars = validated_bars
        code = normalize_symbol(symbol)
        qualified = _qualified_symbol(symbol, code)
        if timeframe not in _KLT:
            raise DataError(f"不支持周期 {timeframe!r}")
        if not isinstance(adjust, str) or adjust not in _FQT:
            raise DataError(f"不支持的复权方式：{adjust!r}")
        if not code:
            raise DataError(f"股票代码无效：{symbol!r}")
        requested_bars = max(80, min(int(bars) + 5, 1200))
        # The public endpoint often ignores `lmt` for daily K-lines when
        # `beg=0`, returning the entire listing history (hundreds of KB per
        # symbol).  A date lower-bound keeps market-wide daily scans practical.
        beg = "0"
        if timeframe == "1d":
            lookback_days = max(400, int(requested_bars * 2.2))
            beg = (datetime.now(tz=_CN_TZ).date() - timedelta(days=lookback_days)).strftime(
                "%Y%m%d"
            )
        expected_secid = secid(qualified)
        params = {
            "fields1": "f1,f2,f3,f4,f5,f6",
            "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
            "ut": _UT,
            "klt": _KLT[timeframe],
            "fqt": _FQT[adjust],
            "secid": expected_secid,
            "beg": beg,
            "end": "20500000",
            "lmt": str(requested_bars),
        }
        payload = self._request(params, require_market=True)
        data = payload.get("data") or {}
        _validate_eastmoney_kline_identity(data, expected_secid, require_market=True)
        rows = data.get("klines") or []
        if not isinstance(rows, list) or not rows:
            raise DataError(f"东方财富未返回 {code} {timeframe} K线")
        parsed: list[Bar] = []
        for row in rows:
            bar = _parse_kline(row)
            if bar is None:
                raise DataError(f"东方财富 {code} {timeframe} K线包含无法解析的异常行，拒绝静默丢行")
            parsed.append(bar)
        parsed.sort(key=lambda bar: _to_cn_naive(bar.time))
        today_cn = _to_cn_naive(datetime.now(tz=_CN_TZ)).date()
        for bar in parsed:
            bar_day = _to_cn_naive(bar.time).date()
            if bar_day > today_cn:
                raise DataError(
                    f"东方财富 {code} {timeframe} K线包含未来日期记录：{bar_day.isoformat()}"
                )
        if timeframe == "1d":
            from .realtime import is_cn_trading_day

            prev_day: date | None = None
            for bar in parsed:
                bar_day = _to_cn_naive(bar.time).date()
                if bar_day.weekday() >= 5 or (2024 <= bar_day.year <= 2027 and not is_cn_trading_day(bar_day)):
                    raise DataError(f"东方财富 {code} 日K包含非交易日占位：{bar_day.isoformat()}")
                if prev_day is not None and bar_day == prev_day:
                    raise DataError(f"东方财富 {code} 日K包含同日重复记录：{bar_day.isoformat()}")
                prev_day = bar_day
        else:
            prev_ts: datetime | None = None
            for bar in parsed:
                bar_ts = _to_cn_naive(bar.time)
                if prev_ts is not None and bar_ts == prev_ts:
                    raise DataError(
                        f"东方财富 {code} {timeframe} K线包含重复时间戳：{bar_ts.isoformat(sep=' ', timespec='seconds')}"
                    )
                prev_ts = bar_ts
        parsed = _mark_forming_bar(parsed, timeframe)
        if closed_only:
            parsed = [bar for bar in parsed if bar.closed]
        parsed = parsed[-bars:]
        if not parsed:
            raise DataError(f"东方财富未返回 {code} {timeframe} 已收盘K线")
        if timeframe == "1d" and (
            qualified.startswith(("sh000", "sz399", "bj899"))
            or bool(re.fullmatch(r"(?:399|899)\d{3}", qualified))
        ):
            _validate_index_daily_sequence(parsed)
        return FetchResult(
            symbol=code,
            name=str(data.get("name") or code),
            timeframe=timeframe,
            bars=tuple(parsed),
            source="eastmoney",
            qualified_symbol=qualified,
        )

    def _request(self, params: dict[str, str], *, require_market: bool = False) -> dict[str, Any]:
        started = time.monotonic()
        with self._network_lock:
            remaining = self._retry_after-started
            if remaining > 0:
                raise DataError(f"日K接口正在冷却重试，约{int(remaining)+1}秒后再检查；未使用旧行情替代")
            hosts = tuple(dict.fromkeys((self._preferred_host, *_HOSTS)))
        deadline = started+min(20., max(1., self.timeout*2))
        last_error: Exception | None = None
        network_failed = False
        for attempt in range(self.attempts):
            for host in hosts:
                if time.monotonic() >= deadline:
                    break
                headers = {
                    "User-Agent": "Mozilla/5.0 PA-Rule-Engine/1.0",
                    "Referer": "https://quote.eastmoney.com/",
                    "Accept": "application/json,text/plain,*/*",
                }
                if host == "push2delay.eastmoney.com":
                    headers["Host"] = "push2his.eastmoney.com"
                try:
                    kwargs: dict[str, Any] = {
                        "params": params,
                        "headers": headers,
                        "timeout": max(.1, min(self.timeout, deadline-time.monotonic())),
                    }
                    if _CURL_CFFI:
                        kwargs["impersonate"] = "chrome"
                    response = self._transport().get(
                        f"https://{host}/api/qt/stock/kline/get",
                        **kwargs,
                    )
                    response.raise_for_status()
                    payload = response.json()
                    data = payload.get("data") or {}
                    if data.get("klines"):
                        _validate_eastmoney_kline_identity(
                            data, params["secid"], require_market=require_market
                        )
                        with self._network_lock:
                            self._network_failures = 0
                            self._retry_after = 0.
                            self._last_good_request = max(self._last_good_request, started)
                            self._preferred_host = host
                        return payload
                    last_error = DataError(str(payload.get("message") or "空响应"))
                except Exception as exc:  # noqa: BLE001
                    last_error = exc
                    network_failed = network_failed or not isinstance(exc, DataError)
                    self._discard_connection()
            if attempt + 1 < self.attempts and time.monotonic() < deadline:
                time.sleep(min(.6*(2**attempt), max(0., deadline-time.monotonic())))
        if network_failed:
            with self._network_lock:
                if started >= self._last_good_request:
                    self._network_failures += 1
                    if self._network_failures >= 3:
                        delay = min(300., 30.*2**min(self._network_failures-3, 4))
                        self._retry_after = max(self._retry_after, time.monotonic()+delay)
        raise DataError(f"东方财富日K/分钟K获取失败：{readable_error(last_error or DataError('空响应'))}") from last_error


class BaoStockProvider:
    """Date-ranged historical K-lines, primarily for intraday audits.

    East Money only exposes a short rolling window for minute bars.  BaoStock
    accepts explicit start/end dates, so old trades can be replayed without
    silently substituting recent bars.  The dependency is imported lazily to
    keep the normal scanner startup unchanged.
    """

    _FREQUENCY = {"5m": "5", "15m": "15", "30m": "30", "60m": "60", "1d": "d"}
    _ADJUST = {"none": "3", "": "3", "qfq": "2", "hfq": "1"}

    def __init__(self) -> None:
        self._client: Any | None = None
        self._logged_in = False
        self._lock = threading.RLock()

    def __enter__(self) -> "BaoStockProvider":
        self.login()
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:  # noqa: ANN001
        self.logout()

    def login(self) -> None:
        with self._lock:
            if self._logged_in:
                return
            try:
                import baostock as bs  # type: ignore[import-not-found]
            except ImportError as exc:  # pragma: no cover - environment dependent
                raise DataError("缺少 baostock，无法拉取指定日期的历史分钟K线") from exc
            result = bs.login()
            if str(result.error_code) != "0":
                raise DataError(f"BaoStock登录失败：{result.error_code} {result.error_msg}")
            self._client = bs
            self._logged_in = True

    def logout(self) -> None:
        with self._lock:
            if self._logged_in and self._client is not None:
                self._client.logout()
            self._logged_in = False
            self._client = None

    def fetch_range(
        self,
        symbol: str,
        timeframe: str,
        *,
        start: date,
        end: date,
        adjust: str = "qfq",
    ) -> FetchResult:
        if timeframe not in self._FREQUENCY:
            raise DataError(f"BaoStock不支持周期 {timeframe!r}")
        if not isinstance(adjust, str) or adjust not in self._ADJUST:
            raise DataError(f"不支持的复权方式：{adjust!r}")
        code = normalize_symbol(symbol)
        qualified = _qualified_symbol(symbol, code)
        if not code:
            raise DataError(f"股票代码无效：{symbol!r}")
        if start > end:
            raise DataError("历史K线开始日期不能晚于结束日期")
        with self._lock:
            owned_session = not self._logged_in
            if owned_session:
                self.login()
            assert self._client is not None
            try:
                frequency = self._FREQUENCY[timeframe]
                fields = (
                    "date,code,open,high,low,close,volume,amount,adjustflag"
                    if timeframe == "1d"
                    else "date,time,code,open,high,low,close,volume,amount,adjustflag"
                )
                expected_bs_code = _baostock_code(qualified).lower()
                expected_adj = self._ADJUST[adjust]
                intraday = timeframe != "1d"
                code_idx = 2 if intraday else 1
                adj_idx = 9 if intraday else 8
                result = self._client.query_history_k_data_plus(
                    expected_bs_code,
                    fields,
                    start_date=start.isoformat(),
                    end_date=end.isoformat(),
                    frequency=frequency,
                    adjustflag=expected_adj,
                )
                rows: list[list[str]] = []
                while str(result.error_code) == "0" and result.next():
                    rows.append(result.get_row_data())
                if str(result.error_code) != "0":
                    raise DataError(
                        f"BaoStock请求失败：{result.error_code} {result.error_msg}"
                    )
                today_cn = _to_cn_naive(datetime.now(tz=_CN_TZ)).date()
                max_allowed_day = min(end, today_cn)
                parsed: list[Bar] = []
                for row in rows:
                    if len(row) <= adj_idx:
                        raise DataError(
                            f"BaoStock返回的字段列数不足（期望至少 {adj_idx + 1} 列，收到 {len(row)} 列）"
                        )
                    actual_code = str(row[code_idx] or "").strip().lower()
                    if actual_code != expected_bs_code:
                        raise DataError(
                            f"BaoStock返回的证券代码与请求不一致：期望 {expected_bs_code}，收到 {actual_code!r}"
                        )
                    actual_adj = str(row[adj_idx] or "").strip()
                    if actual_adj != expected_adj:
                        raise DataError(
                            f"BaoStock返回的复权标识与请求不一致：期望 {expected_adj}，收到 {actual_adj!r}"
                        )
                    if intraday:
                        raw_d = str(row[0] or "").strip().replace("-", "")
                        raw_t = str(row[1] or "").strip()[:8]
                        if not raw_d or raw_d != raw_t:
                            raise DataError(
                                f"BaoStock分钟K线日期列与时间戳不一致：{row[0]!r} vs {row[1]!r}"
                            )
                    bar = _bar_from_baostock(row, intraday=intraday)
                    if bar is None:
                        raise DataError(
                            f"BaoStock {code} {timeframe} K线包含无法解析的异常行，拒绝静默丢行"
                        )
                    b_day = _to_cn_naive(bar.time).date()
                    if b_day < start or b_day > max_allowed_day:
                        raise DataError(
                            f"BaoStock {code} {timeframe} K线日期越界：{b_day.isoformat()} 不在 [{start.isoformat()}, {max_allowed_day.isoformat()}]"
                        )
                    parsed.append(bar)
                parsed.sort(key=lambda b: _to_cn_naive(b.time))
                if not parsed:
                    raise DataError(
                        f"BaoStock未返回 {code} {timeframe} {start}~{end} K线"
                    )
                seen_keys: set[date | datetime] = set()
                for bar in parsed:
                    key: date | datetime = (
                        _to_cn_naive(bar.time).date() if not intraday else _to_cn_naive(bar.time)
                    )
                    if key in seen_keys:
                        raise DataError(
                            f"BaoStock {code} {timeframe} K线包含重复时间戳：{key.isoformat()}"
                        )
                    seen_keys.add(key)
                if not intraday and (
                    qualified.startswith(("sh000", "sz399", "bj899"))
                    or bool(re.fullmatch(r"(?:399|899)[0-9]{3}", qualified))
                ):
                    _validate_index_daily_sequence(parsed)
                if end >= today_cn:
                    parsed = _mark_forming_bar(parsed, timeframe)
                return FetchResult(
                    symbol=code,
                    name=code,
                    timeframe=timeframe,
                    bars=tuple(parsed),
                    source="baostock",
                    qualified_symbol=qualified,
                )
            finally:
                if owned_session:
                    self.logout()


class CsvProvider:
    """Read OHLCV from CSV; useful for replay, private data and backtests."""

    def fetch(
        self,
        path: str | Path,
        *,
        symbol: str = "CSV",
        timeframe: str = "15m",
        bars: int | None = None,
    ) -> FetchResult:
        bars = _validate_bars_count(bars, allow_none=True)
        csv_path = Path(path)
        if not csv_path.exists():
            raise DataError(f"CSV 文件不存在：{csv_path}")
        parsed: list[Bar] = []
        with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            for row in reader:
                normalized = {str(k).strip().lower(): v for k, v in row.items()}
                bar = _bar_from_csv(normalized)
                if bar is not None:
                    parsed.append(bar)
        parsed.sort(key=lambda bar: bar.time)
        if bars is not None:
            parsed = parsed[-bars:]
        code = normalize_symbol(symbol)
        qualified = _qualified_symbol(symbol, code) if code else ""
        return FetchResult(
            symbol=code or symbol,
            name=symbol,
            timeframe=timeframe,
            bars=tuple(parsed),
            source=f"csv:{csv_path}",
            qualified_symbol=qualified,
        )


def _parse_strict_market_id(value: Any) -> str | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return str(value) if value in (0, 1) else None
    if isinstance(value, str):
        txt = value.strip()
        if txt in ("0", "1"):
            return txt
    return None


def _validate_eastmoney_kline_identity(
    data: dict[str, Any], expected_secid: str, *, require_market: bool
) -> None:
    """Strictly verify EastMoney kline response `code` and `market` against requested secid (N33)."""
    if not isinstance(data, dict):
        raise DataError("行情响应结构异常，缺少证券身份字段")
    parts = str(expected_secid or "").split(".", 1)
    if len(parts) != 2 or parts[0] not in ("0", "1") or not re.fullmatch(r"[0-9]{6}", parts[1]):
        raise DataError(f"请求的证券 secid 无效：{expected_secid!r}")
    expected_market, expected_code = parts
    raw_code = data.get("code")
    if not isinstance(raw_code, str) or raw_code.strip() != expected_code:
        raise DataError("行情返回的股票代码缺失或与请求不一致，已拒绝使用")
    if "market" in data or require_market:
        actual_market = _parse_strict_market_id(data.get("market"))
        if actual_market != expected_market:
            raise DataError("行情返回的市场标识缺失或与请求不一致，已拒绝使用")


def _validate_index_daily_sequence(bars: list[Bar]) -> None:
    """Reject non-trading-day placeholders and interior missing CN trading days on index daily bars (N34)."""
    if not bars:
        return
    from .realtime import is_cn_trading_day

    today = datetime.now(_CN_TZ).date()
    prev_ts: datetime | None = None
    prev_day: date | None = None
    for bar in bars:
        raw_time = getattr(bar, "time", None)
        if not isinstance(raw_time, _DATETIME_TYPE):
            raise DataError(f"指数日K时间戳无效：{raw_time!r}")
        try:
            bar_ts = _to_cn_naive(raw_time)
        except (TypeError, ValueError, OverflowError) as exc:
            raise DataError(f"指数日K时间戳转换失败：{raw_time!r}") from exc
        bar_day = bar_ts.date()
        if bar_day > today:
            raise DataError(f"指数日K包含未来日期：{bar_day.isoformat()}")
        if bar_day.weekday() >= 5:
            raise DataError(f"指数日K包含周末非交易日占位：{bar_day.isoformat()}")
        if 2024 <= bar_day.year <= 2027 and not is_cn_trading_day(bar_day):
            raise DataError(f"指数日K包含法定休市日占位：{bar_day.isoformat()}")
        if prev_ts is not None and bar_ts <= prev_ts:
            raise DataError(f"指数日K包含同日重复或乱序记录：{bar_day.isoformat()}")
        if prev_day is not None:
            if bar_day <= prev_day:
                raise DataError(f"指数日K包含同日重复或乱序记录：{bar_day.isoformat()}")
            cur = prev_day + timedelta(days=1)
            while cur < bar_day:
                if 2024 <= cur.year <= 2027 and is_cn_trading_day(cur):
                    raise DataError(f"指数日K内部缺少中国交易日：{cur.isoformat()}")
                cur += timedelta(days=1)
        prev_ts = bar_ts
        prev_day = bar_day


_BSE_PREFIXES = ("43", "83", "87", "88", "92", "899")


def normalize_symbol(symbol: str) -> str:
    raw = str(symbol or "").strip().lower()
    if re.fullmatch(r"(?:sh|sz|bj)[0-9]{6}", raw):
        return raw
    if re.fullmatch(r"[0-9]{6}", raw):
        return raw
    m = re.fullmatch(r"(?:sh|sz|bj)[._-]([0-9]{6})", raw)
    if m:
        return m.group(1)
    m = re.fullmatch(r"([0-9]{6})[._-]?(?:sh|sz|bj)", raw)
    if m:
        return m.group(1)
    return ""


def secid(symbol: str) -> str:
    raw = str(symbol or "").strip().lower()
    m_pre = re.fullmatch(r"(sh|sz|bj)[._-]?([0-9]{6})", raw)
    if m_pre:
        return f"{'1' if m_pre.group(1) == 'sh' else '0'}.{m_pre.group(2)}"
    m_suf = re.fullmatch(r"([0-9]{6})[._-]?(sh|sz|bj)", raw)
    if m_suf:
        return f"{'1' if m_suf.group(2) == 'sh' else '0'}.{m_suf.group(1)}"
    if not re.fullmatch(r"[0-9]{6}", raw):
        raise DataError(f"股票代码无效：{symbol!r}")
    if raw.startswith(_BSE_PREFIXES):
        return f"0.{raw}"
    market = "1" if raw.startswith(("5", "6", "9")) else "0"
    return f"{market}.{raw}"


def _qualified_symbol(symbol: str, code: str) -> str:
    """Preserve an explicit exchange for ambiguous six-digit codes.

    ``000510`` is both a Shenzhen stock and the Shanghai CSI A500 index.
    Normalising to six digits before resolving the exchange would silently
    substitute the stock for the index.
    """

    raw = str(symbol or "").strip().lower()
    digits = re.sub(r"[^0-9]", "", str(code or ""))
    base = digits[-6:] if len(digits) >= 6 else str(code or "").strip().lower()
    m_pre = re.fullmatch(r"(sh|sz|bj)[._-]?([0-9]{6})", raw)
    if m_pre:
        return f"{m_pre.group(1)}{base or m_pre.group(2)}"
    m_suf = re.fullmatch(r"([0-9]{6})[._-]?(sh|sz|bj)", raw)
    if m_suf:
        return f"{m_suf.group(2)}{base or m_suf.group(1)}"
    raw_flat = raw.replace(".", "").replace("_", "").replace("-", "")
    if raw_flat.startswith("sh"):
        return f"sh{base}"
    if raw_flat.startswith("sz"):
        return f"sz{base}"
    if raw_flat.startswith("bj"):
        return f"bj{base}"
    return base


def _baostock_code(symbol: str) -> str:
    raw = str(symbol or "").strip().lower()
    m_pre = re.fullmatch(r"(sh|sz|bj)[._-]?([0-9]{6})", raw)
    if m_pre:
        return f"{m_pre.group(1)}.{m_pre.group(2)}"
    m_suf = re.fullmatch(r"([0-9]{6})[._-]?(sh|sz|bj)", raw)
    if m_suf:
        return f"{m_suf.group(2)}.{m_suf.group(1)}"
    if raw.startswith("sh"):
        return f"sh.{raw[2:]}"
    if raw.startswith("sz"):
        return f"sz.{raw[2:]}"
    if raw.startswith("bj"):
        return f"bj.{raw[2:]}"
    if raw.startswith(_BSE_PREFIXES):
        return f"bj.{raw}"
    market = "sh" if raw.startswith(("5", "6", "9")) else "sz"
    return f"{market}.{raw}"


def _bar_from_baostock(row: list[str], *, intraday: bool) -> Bar | None:
    try:
        if intraday:
            stamp = datetime.strptime(str(row[1])[:14], "%Y%m%d%H%M%S")
            offset = 3
        else:
            stamp = datetime.strptime(str(row[0]), "%Y-%m-%d")
            offset = 2
        op = float(row[offset])
        hi = float(row[offset + 1])
        lo = float(row[offset + 2])
        cl = float(row[offset + 3])
        vol = float(row[offset + 4] or 0.0) / 100.0
        amt = float(row[offset + 5] or 0.0)
        if not _is_valid_ohlcv(op, hi, lo, cl, vol, amt):
            return None
        return Bar(
            time=stamp,
            open=op,
            high=hi,
            low=lo,
            close=cl,
            volume=vol,
            amount=amt,
        )
    except (IndexError, TypeError, ValueError, OverflowError):
        return None


def _parse_kline(raw: str) -> Bar | None:
    if not isinstance(raw, str):
        return None
    parts = raw.split(",")
    if len(parts) < 6:
        return None
    try:
        text = parts[0].strip()
        if len(text) == 10:
            stamp = datetime.strptime(text, "%Y-%m-%d")
        elif len(text) == 16:
            stamp = datetime.strptime(text, "%Y-%m-%d %H:%M")
        elif len(text) == 19:
            stamp = datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
        else:
            return None
        op = float(parts[1])
        cl = float(parts[2])
        hi = float(parts[3])
        lo = float(parts[4])
        vol = float(parts[5] or 0.0)
        amt = float(parts[6] or 0.0) if len(parts) > 6 else 0.0
        # East Money fields2 f61: daily turnover rate in percentage
        # points (25 means 25%, not 0.25).
        turnover = float(parts[10] or 0.0) if len(parts) > 10 else 0.0
        if not _is_valid_ohlcv(op, hi, lo, cl, vol, amt, turnover):
            return None
        return Bar(
            time=stamp,
            open=op,
            close=cl,
            high=hi,
            low=lo,
            volume=vol,
            amount=amt,
            turnover_rate=turnover,
        )
    except (TypeError, ValueError, OverflowError):
        return None


def _mark_forming_bar(bars: list[Bar], timeframe: str) -> list[Bar]:
    if not bars:
        return bars
    now_cn_naive = _to_cn_naive(datetime.now(tz=_CN_TZ))
    if timeframe != "1d":
        return [
            Bar(
                time=bar.time,
                open=bar.open,
                high=bar.high,
                low=bar.low,
                close=bar.close,
                volume=bar.volume,
                amount=bar.amount,
                turnover_rate=bar.turnover_rate,
                closed=_to_cn_naive(bar.time) <= now_cn_naive,
            )
            for bar in bars
        ]
    from .realtime import is_cn_trading_day

    minute = now_cn_naive.hour * 60 + now_cn_naive.minute
    today_cn = now_cn_naive.date()
    today_is_trading = is_cn_trading_day(today_cn)
    result = list(bars)
    for idx, bar in enumerate(result):
        bar_date = _to_cn_naive(bar.time).date()
        is_future = bar_date > today_cn
        # Some quote endpoints expose today's daily placeholder before the
        # opening auction (or on weekends/holidays). Mark it `closed=False`
        # until a real trading session has closed!
        is_today_forming = bar_date == today_cn and (
            (not today_is_trading) or minute < 15 * 60
        )
        if is_future or is_today_forming:
            result[idx] = Bar(
                time=bar.time,
                open=bar.open,
                high=bar.high,
                low=bar.low,
                close=bar.close,
                volume=bar.volume,
                amount=bar.amount,
                turnover_rate=bar.turnover_rate,
                closed=False,
            )
    return result


def _bar_from_csv(row: dict[str, Any]) -> Bar | None:
    time_value = row.get("time") or row.get("datetime") or row.get("date") or row.get("timestamp")
    if not time_value:
        raise DataError("CSV 缺少 time/datetime/date/timestamp 列")
    stamp = _parse_datetime(str(time_value))
    try:
        raw_open = row["open"]
        raw_high = row["high"]
        raw_low = row["low"]
        raw_close = row["close"]
    except KeyError as exc:
        raise DataError(f"CSV 缺少列：{exc.args[0]}") from exc
    try:
        op = float(raw_open)
        hi = float(raw_high)
        lo = float(raw_low)
        cl = float(raw_close)
        vol = float(row.get("volume") or 0.0)
        amt = float(row.get("amount") or 0.0)
        turnover = float(row.get("turnover_rate") or row.get("turnover") or 0.0)
    except (TypeError, ValueError, OverflowError):
        return None
    if not _is_valid_ohlcv(op, hi, lo, cl, vol, amt, turnover, require_amount_parity=False):
        return None
    return Bar(
        time=stamp,
        open=op,
        high=hi,
        low=lo,
        close=cl,
        volume=vol,
        amount=amt,
        turnover_rate=turnover,
    )


def _parse_datetime(text: str) -> datetime:
    raw = str(text or "").strip()
    if not raw:
        raise DataError(f"无法解析时间：{text}")
    iso_candidate = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
    # Normalize >6 fractional second digits (e.g. nanoseconds) while preserving strict validation.
    iso_candidate = re.sub(r"(\.\d{6})\d+(?=$|[+-]\d{2}:\d{2}$)", r"\1", iso_candidate)
    try:
        dt = datetime.fromisoformat(iso_candidate)
        if dt.tzinfo is not None:
            return dt.astimezone(_CN_TZ).replace(tzinfo=None)
        return dt
    except ValueError:
        pass
    m_slash = re.fullmatch(r"(\d{4})/(\d{2})/(\d{2})(?:([ T])(.+))?", iso_candidate)
    if m_slash:
        rebuilt = f"{m_slash.group(1)}-{m_slash.group(2)}-{m_slash.group(3)}"
        if m_slash.group(5) is not None:
            rebuilt += f"{m_slash.group(4)}{m_slash.group(5)}"
        try:
            dt = datetime.fromisoformat(rebuilt)
            if dt.tzinfo is not None:
                return dt.astimezone(_CN_TZ).replace(tzinfo=None)
            return dt
        except ValueError:
            pass
    normalized = raw.replace("T", " ")
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d",
        "%Y/%m/%d %H:%M:%S",
        "%Y/%m/%d %H:%M",
        "%Y/%m/%d",
    ):
        try:
            return datetime.strptime(normalized, fmt)
        except ValueError:
            continue
    raise DataError(f"无法解析时间：{text}")
