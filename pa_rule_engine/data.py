from __future__ import annotations

import csv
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


@dataclass(frozen=True)
class FetchResult:
    symbol: str
    name: str
    timeframe: str
    bars: tuple[Bar, ...]
    source: str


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
        code = normalize_symbol(symbol)
        qualified = _qualified_symbol(symbol, code)
        if timeframe not in _KLT:
            raise DataError(f"不支持周期 {timeframe!r}")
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
        params = {
            "fields1": "f1,f2,f3,f4,f5,f6",
            "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
            "ut": _UT,
            "klt": _KLT[timeframe],
            "fqt": _FQT.get(adjust, "1"),
            "secid": secid(qualified),
            "beg": beg,
            "end": "20500000",
            "lmt": str(requested_bars),
        }
        payload = self._request(params)
        data = payload.get("data") or {}
        rows = data.get("klines") or []
        parsed = [_parse_kline(row) for row in rows]
        parsed = [bar for bar in parsed if bar is not None]
        if not parsed:
            raise DataError(f"东方财富未返回 {code} {timeframe} K线")
        parsed.sort(key=lambda bar: bar.time)
        parsed = _mark_forming_bar(parsed, timeframe)
        if closed_only:
            parsed = [bar for bar in parsed if bar.closed]
        parsed = parsed[-bars:]
        return FetchResult(
            symbol=code,
            name=str(data.get("name") or code),
            timeframe=timeframe,
            bars=tuple(parsed),
            source="eastmoney",
        )

    def _request(self, params: dict[str, str]) -> dict[str, Any]:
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
                        expected_code = params["secid"].split(".", 1)[-1]
                        if str(data.get("code") or expected_code) != expected_code:
                            raise DataError("行情返回的股票代码与请求不一致，已拒绝使用")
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

    def __enter__(self) -> "BaoStockProvider":
        self.login()
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:  # noqa: ANN001
        self.logout()

    def login(self) -> None:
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
        code = normalize_symbol(symbol)
        qualified = _qualified_symbol(symbol, code)
        if not code:
            raise DataError(f"股票代码无效：{symbol!r}")
        if start > end:
            raise DataError("历史K线开始日期不能晚于结束日期")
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
            result = self._client.query_history_k_data_plus(
                _baostock_code(qualified),
                fields,
                start_date=start.isoformat(),
                end_date=end.isoformat(),
                frequency=frequency,
                adjustflag=self._ADJUST.get(adjust, "2"),
            )
            rows: list[list[str]] = []
            while str(result.error_code) == "0" and result.next():
                rows.append(result.get_row_data())
            if str(result.error_code) != "0":
                raise DataError(
                    f"BaoStock请求失败：{result.error_code} {result.error_msg}"
                )
            parsed = [
                _bar_from_baostock(row, intraday=timeframe != "1d") for row in rows
            ]
            bars = tuple(sorted((bar for bar in parsed if bar is not None), key=lambda b: b.time))
            if not bars:
                raise DataError(
                    f"BaoStock未返回 {code} {timeframe} {start}~{end} K线"
                )
            return FetchResult(
                symbol=code,
                name=code,
                timeframe=timeframe,
                bars=bars,
                source="baostock",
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
        csv_path = Path(path)
        if not csv_path.exists():
            raise DataError(f"CSV 文件不存在：{csv_path}")
        parsed: list[Bar] = []
        with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            for row in reader:
                normalized = {str(k).strip().lower(): v for k, v in row.items()}
                parsed.append(_bar_from_csv(normalized))
        parsed.sort(key=lambda bar: bar.time)
        if bars:
            parsed = parsed[-bars:]
        return FetchResult(
            symbol=normalize_symbol(symbol) or symbol,
            name=symbol,
            timeframe=timeframe,
            bars=tuple(parsed),
            source=f"csv:{csv_path}",
        )


def normalize_symbol(symbol: str) -> str:
    raw = str(symbol or "").strip().lower()
    if re.fullmatch(r"(?:sh|sz)\d{6}", raw):
        return raw
    digits = re.sub(r"\D", "", raw)
    return digits[-6:] if len(digits) >= 6 else ""


def secid(symbol: str) -> str:
    if symbol.startswith("sh"):
        return f"1.{symbol[2:]}"
    if symbol.startswith("sz"):
        return f"0.{symbol[2:]}"
    market = "1" if symbol.startswith(("6", "9")) else "0"
    return f"{market}.{symbol}"


def _qualified_symbol(symbol: str, code: str) -> str:
    """Preserve an explicit exchange for ambiguous six-digit codes.

    ``000510`` is both a Shenzhen stock and the Shanghai CSI A500 index.
    Normalising to six digits before resolving the exchange would silently
    substitute the stock for the index.
    """

    raw = str(symbol).strip().lower().replace(".", "")
    if raw.startswith("sh"):
        return f"sh{code}"
    if raw.startswith("sz"):
        return f"sz{code}"
    return code


def _baostock_code(symbol: str) -> str:
    if symbol.startswith("sh"):
        return f"sh.{symbol[2:]}"
    if symbol.startswith("sz"):
        return f"sz.{symbol[2:]}"
    market = "sh" if symbol.startswith(("5", "6", "9")) else "sz"
    return f"{market}.{symbol}"


def _bar_from_baostock(row: list[str], *, intraday: bool) -> Bar | None:
    try:
        if intraday:
            stamp = datetime.strptime(str(row[1])[:14], "%Y%m%d%H%M%S")
            offset = 3
        else:
            stamp = datetime.strptime(str(row[0]), "%Y-%m-%d")
            offset = 2
        return Bar(
            time=stamp,
            open=float(row[offset]),
            high=float(row[offset + 1]),
            low=float(row[offset + 2]),
            close=float(row[offset + 3]),
            volume=float(row[offset + 4] or 0.0),
            amount=float(row[offset + 5] or 0.0),
        )
    except (IndexError, TypeError, ValueError):
        return None


def _parse_kline(raw: str) -> Bar | None:
    parts = str(raw).split(",")
    if len(parts) < 6:
        return None
    try:
        text = parts[0].strip()
        if len(text) == 10:
            stamp = datetime.strptime(text, "%Y-%m-%d")
        elif len(text) == 16:
            stamp = datetime.strptime(text, "%Y-%m-%d %H:%M")
        else:
            stamp = datetime.strptime(text[:19], "%Y-%m-%d %H:%M:%S")
        return Bar(
            time=stamp,
            open=float(parts[1]),
            close=float(parts[2]),
            high=float(parts[3]),
            low=float(parts[4]),
            volume=float(parts[5] or 0.0),
            amount=float(parts[6] or 0.0) if len(parts) > 6 else 0.0,
            # East Money fields2 f61: daily turnover rate in percentage
            # points (25 means 25%, not 0.25).
            turnover_rate=float(parts[10] or 0.0) if len(parts) > 10 else 0.0,
        )
    except (TypeError, ValueError):
        return None


def _mark_forming_bar(bars: list[Bar], timeframe: str) -> list[Bar]:
    if not bars:
        return bars
    now = datetime.now(tz=_CN_TZ)
    latest = bars[-1]
    latest_date = latest.time.date()
    if latest_date != now.date() or now.weekday() >= 5:
        return bars
    minute = now.hour * 60 + now.minute
    live = 9 * 60 + 30 <= minute < 11 * 60 + 30 or 13 * 60 <= minute < 15 * 60
    if timeframe == "1d":
        # Some quote endpoints expose today's daily placeholder before the
        # opening auction.  It is still a forming bar until the session has
        # actually closed, so a 09:10 forced scan must keep using yesterday as
        # signal day T instead of accidentally rolling T forward to today.
        live = minute < 15 * 60
    if not live:
        return bars
    bars[-1] = Bar(
        time=latest.time,
        open=latest.open,
        high=latest.high,
        low=latest.low,
        close=latest.close,
        volume=latest.volume,
        amount=latest.amount,
        turnover_rate=latest.turnover_rate,
        closed=False,
    )
    return bars


def _bar_from_csv(row: dict[str, Any]) -> Bar:
    time_value = row.get("time") or row.get("datetime") or row.get("date") or row.get("timestamp")
    if not time_value:
        raise DataError("CSV 缺少 time/datetime/date/timestamp 列")
    stamp = _parse_datetime(str(time_value))
    try:
        return Bar(
            time=stamp,
            open=float(row["open"]),
            high=float(row["high"]),
            low=float(row["low"]),
            close=float(row["close"]),
            volume=float(row.get("volume") or 0.0),
            amount=float(row.get("amount") or 0.0),
            turnover_rate=float(
                row.get("turnover_rate") or row.get("turnover") or 0.0
            ),
        )
    except KeyError as exc:
        raise DataError(f"CSV 缺少列：{exc.args[0]}") from exc


def _parse_datetime(text: str) -> datetime:
    value = text.strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d", "%Y/%m/%d %H:%M"):
        try:
            return datetime.strptime(value[: len(datetime.now().strftime(fmt))], fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(value)
    except ValueError as exc:
        raise DataError(f"无法解析时间：{text}") from exc
