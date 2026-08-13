from __future__ import annotations

import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Iterable
from zoneinfo import ZoneInfo

try:
    from curl_cffi import requests as _http  # type: ignore[import-not-found]

    _CURL_CFFI = True
except ImportError:  # pragma: no cover - depends on local environment
    import requests as _http

    _CURL_CFFI = False

from .data import DataError, normalize_symbol, secid

_CN_TZ = ZoneInfo("Asia/Shanghai")
_HOSTS = ("push2.eastmoney.com", "push2delay.eastmoney.com")
_FIELDS = "f2,f3,f5,f6,f8,f12,f14,f15,f16,f17,f18,f124"


@dataclass(frozen=True)
class RealtimeQuote:
    symbol: str
    name: str
    price: float
    pct_change: float
    open: float
    high: float
    low: float
    previous_close: float
    volume: float
    amount: float
    last_trade_time: str | None
    received_at: str
    source: str = "eastmoney-realtime"
    turnover_rate: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        item = asdict(self)
        item["close"] = self.price  # Compatibility with the old quote endpoint.
        item["market_status"] = market_status(datetime.now(tz=_CN_TZ))
        item["quote_available"] = True
        return item


class EastMoneyRealtimeProvider:
    """Batch Level-1 web snapshots for display and paper mark-to-market.

    This source is normally seconds behind the exchange. It must not be
    described as exchange-direct tick data and deliberately stays separate
    from the closed-bar strategy feed.
    """

    def __init__(
        self,
        *,
        timeout: float = 8.0,
        attempts: int = 2,
        cache_seconds: float = 2.0,
    ) -> None:
        self.timeout = timeout
        self.attempts = attempts
        self.cache_seconds = max(0.0, cache_seconds)
        self._cache: dict[str, tuple[float, RealtimeQuote]] = {}
        self._lock = threading.RLock()
        self.last_error: str | None = None

    def fetch(self, symbol: str, *, force: bool = False) -> RealtimeQuote:
        code = normalize_symbol(symbol)
        if not code:
            raise DataError(f"股票代码无效：{symbol!r}")
        quotes = self.fetch_many((code,), force=force)
        if code not in quotes:
            raise DataError(f"东方财富未返回 {code} 实时行情")
        return quotes[code]

    def fetch_many(
        self, symbols: Iterable[str], *, force: bool = False
    ) -> dict[str, RealtimeQuote]:
        codes = tuple(dict.fromkeys(filter(None, (normalize_symbol(item) for item in symbols))))
        if not codes:
            return {}
        now_mono = time.monotonic()
        output: dict[str, RealtimeQuote] = {}
        missing: list[str] = []
        with self._lock:
            for code in codes:
                cached = self._cache.get(code)
                if not force and cached and now_mono - cached[0] <= self.cache_seconds:
                    output[code] = cached[1]
                else:
                    missing.append(code)

        errors: list[str] = []
        for start in range(0, len(missing), 50):
            chunk = missing[start : start + 50]
            try:
                parsed = self._request_chunk(chunk)
                output.update(parsed)
                stamp = time.monotonic()
                with self._lock:
                    for code, quote in parsed.items():
                        self._cache[code] = (stamp, quote)
            except Exception as exc:  # noqa: BLE001
                errors.append(str(exc))
                with self._lock:
                    for code in chunk:
                        cached = self._cache.get(code)
                        if cached:
                            output[code] = cached[1]

        self.last_error = "；".join(errors) if errors else None
        if not output and errors:
            raise DataError(f"实时行情请求失败：{self.last_error}")
        return output

    def _request_chunk(self, codes: list[str]) -> dict[str, RealtimeQuote]:
        params = {
            "secids": ",".join(secid(code) for code in codes),
            "fields": _FIELDS,
            "fltt": "2",
            "invt": "2",
        }
        last_error: Exception | None = None
        for attempt in range(self.attempts):
            for host in _HOSTS:
                try:
                    kwargs: dict[str, Any] = {
                        "params": params,
                        "headers": {
                            "User-Agent": "Mozilla/5.0 PA-Rule-Engine/1.0",
                            "Referer": "https://quote.eastmoney.com/",
                            "Accept": "application/json,text/plain,*/*",
                        },
                        "timeout": self.timeout,
                    }
                    if _CURL_CFFI:
                        kwargs["impersonate"] = "chrome"
                    response = _http.get(
                        f"https://{host}/api/qt/ulist.np/get", **kwargs
                    )
                    response.raise_for_status()
                    rows = (response.json().get("data") or {}).get("diff") or []
                    parsed = {
                        quote.symbol: quote
                        for row in rows
                        if (quote := _parse_quote(row)) is not None
                    }
                    if parsed:
                        return parsed
                    last_error = DataError("空响应")
                except Exception as exc:  # noqa: BLE001
                    last_error = exc
            if attempt + 1 < self.attempts:
                time.sleep(min(1.5, 0.35 * (2**attempt)))
        raise DataError(str(last_error or "未知错误")) from last_error


def _parse_quote(row: dict[str, Any]) -> RealtimeQuote | None:
    code = normalize_symbol(str(row.get("f12") or ""))
    price = _number(row.get("f2"))
    if not code or price <= 0:
        return None
    epoch = int(_number(row.get("f124")))
    quote_time = (
        datetime.fromtimestamp(epoch, tz=_CN_TZ).isoformat(timespec="seconds")
        if epoch > 0
        else None
    )
    return RealtimeQuote(
        symbol=code,
        name=str(row.get("f14") or code),
        price=price,
        pct_change=_number(row.get("f3")),
        volume=_number(row.get("f5")),
        amount=_number(row.get("f6")),
        high=_number(row.get("f15")),
        low=_number(row.get("f16")),
        open=_number(row.get("f17")),
        previous_close=_number(row.get("f18")),
        last_trade_time=quote_time,
        received_at=datetime.now(tz=_CN_TZ).isoformat(timespec="seconds"),
        turnover_rate=_number(row.get("f8")),
    )


def _number(value: Any) -> float:
    try:
        if value in (None, "", "-"):
            return 0.0
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def market_status(now: datetime | None = None) -> str:
    current = now or datetime.now(tz=_CN_TZ)
    if current.weekday() >= 5:
        return "closed"
    minute = current.hour * 60 + current.minute
    if 9 * 60 + 15 <= minute <= 11 * 60 + 35:
        return "trading"
    if 12 * 60 + 55 <= minute <= 15 * 60 + 5:
        return "trading"
    return "closed"


def order_matching_session_open(now: datetime | None = None) -> bool:
    """Return whether normal continuous A-share order matching is active."""

    current = now or datetime.now(tz=_CN_TZ)
    if current.weekday() >= 5:
        return False
    minute = current.hour * 60 + current.minute
    return (9 * 60 + 30 <= minute <= 11 * 60 + 30) or (
        13 * 60 <= minute <= 15 * 60
    )
