from __future__ import annotations

import math
import re
import threading
import time
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timedelta
from typing import Any, Iterable, Mapping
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
_FIELDS = "f2,f3,f5,f6,f8,f12,f13,f14,f15,f16,f17,f18,f124"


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
        require_market: bool = False,
    ) -> None:
        self.timeout = timeout
        self.attempts = attempts
        self.cache_seconds = max(0.0, cache_seconds)
        self.require_market = bool(require_market)
        self._cache: dict[str, tuple[float, RealtimeQuote]] = {}
        self._lock = threading.RLock()
        self._thread_state = threading.local()
        self._last_error_global: str | None = None

    @property
    def last_error(self) -> str | None:
        ts = getattr(self, "_thread_state", None)
        if ts is not None and hasattr(ts, "last_error"):
            return ts.last_error
        return getattr(self, "_last_error_global", None)

    @last_error.setter
    def last_error(self, value: str | None) -> None:
        ts = getattr(self, "_thread_state", None)
        if ts is not None:
            ts.last_error = value
        self._last_error_global = value

    def fetch(self, symbol: str, *, force: bool = False) -> RealtimeQuote:
        code = _normalize_realtime_symbol(symbol)
        if not code:
            raise DataError(f"股票代码无效：{symbol!r}")
        quotes = self.fetch_many((code,), force=force)
        if code not in quotes:
            raise DataError(f"东方财富未返回 {code} 实时行情")
        return quotes[code]

    def _should_cache_quote(self, quote: RealtimeQuote) -> bool:
        return True

    def _allow_stale_error_cache(self) -> bool:
        return True

    @staticmethod
    def _cache_session_key(now_dt: datetime) -> tuple[str, bool, bool]:
        cn = cn_now_naive(datetime) if now_dt is None else (
            now_dt.astimezone(_CN_TZ).replace(tzinfo=None)
            if now_dt.tzinfo is not None and now_dt.utcoffset() is not None
            else now_dt
        )
        postclose = (cn.hour, cn.minute, cn.second, cn.microsecond) >= (15, 0, 0, 0)
        matching = (not postclose) and order_matching_session_open(now_dt)
        return (cn.date().isoformat(), matching, postclose)

    @staticmethod
    def _quote_ltt_naive(quote: RealtimeQuote) -> datetime | None:
        raw = getattr(quote, "last_trade_time", None)
        if not raw:
            return None
        try:
            dt = datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00"))
            return dt.astimezone(_CN_TZ).replace(tzinfo=None) if dt.tzinfo is not None else dt
        except ValueError:
            return None

    def fetch_many(
        self,
        symbols: Iterable[str],
        *,
        force: bool = False,
        min_trade_times: Mapping[str, Any] | None = None,
    ) -> dict[str, RealtimeQuote]:
        codes = tuple(
            dict.fromkeys(filter(None, (_normalize_realtime_symbol(item) for item in symbols)))
        )
        if not codes:
            self.last_error = None
            return {}
        norm_min_ts = _normalize_min_trade_times(min_trade_times)
        now_cn = datetime.now(tz=_CN_TZ)
        cur_session = self._cache_session_key(now_cn)
        now_mono = time.monotonic()
        output: dict[str, RealtimeQuote] = {}
        missing: list[str] = []
        with self._lock:
            for code in codes:
                cached = self._cache.get(code)
                min_dt = _lookup_min_trade_time(norm_min_ts, code)
                c_sess = cached[2] if (cached and len(cached) >= 3) else None
                if (
                    not force
                    and cached
                    and c_sess == cur_session
                    and now_mono - cached[0] <= self.cache_seconds
                    and _quote_satisfies_min_trade_time(cached[1], min_dt)
                ):
                    output[code] = cached[1]
                else:
                    missing.append(code)

        errors: list[str] = []
        max_stale_fallback_sec = max(self.cache_seconds * 15.0, 60.0)
        for start in range(0, len(missing), 50):
            chunk = missing[start : start + 50]
            try:
                parsed = self._request_chunk(chunk)
                accepted: dict[str, RealtimeQuote] = {}
                for code, quote in parsed.items():
                    if _quote_satisfies_min_trade_time(
                        quote, _lookup_min_trade_time(norm_min_ts, code)
                    ):
                        accepted[code] = quote
                output.update(accepted)
                stamp = time.monotonic()
                write_session = self._cache_session_key(datetime.now(tz=_CN_TZ))
                with self._lock:
                    for code, quote in accepted.items():
                        # R31-A5: Skip caching degraded quotes and refuse to regress a newer
                        # same-session cached timestamp with a slower concurrent response!
                        if not self._should_cache_quote(quote):
                            continue
                        existing = self._cache.get(code)
                        if existing is not None:
                            ex_sess = existing[2] if len(existing) >= 3 else None
                            if ex_sess == write_session:
                                ex_dt = self._quote_ltt_naive(existing[1])
                                new_dt = self._quote_ltt_naive(quote)
                                if ex_dt is not None and new_dt is not None and new_dt < ex_dt:
                                    continue
                        self._cache[code] = (stamp, quote, write_session)  # type: ignore[assignment]
            except Exception as exc:  # noqa: BLE001
                errors.append(str(exc))
                if not force and self._allow_stale_error_cache():
                    err_mono = time.monotonic()
                    err_session = self._cache_session_key(datetime.now(tz=_CN_TZ))
                    with self._lock:
                        for code in chunk:
                            cached = self._cache.get(code)
                            c_sess = cached[2] if (cached and len(cached) >= 3) else None
                            if (
                                cached
                                and c_sess == err_session
                                and err_mono - cached[0] <= max_stale_fallback_sec
                                and _quote_satisfies_min_trade_time(
                                    cached[1], _lookup_min_trade_time(norm_min_ts, code)
                                )
                            ):
                                output[code] = cached[1]

        self.last_error = "；".join(errors) if errors else None
        if not output and errors:
            raise DataError(f"实时行情请求失败：{self.last_error}")
        return output

    def _request_chunk(self, codes: list[str]) -> dict[str, RealtimeQuote]:
        params = {
            "secids": ",".join(dict.fromkeys(secid(code) for code in codes)),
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
                    rows = (response.json().get("data") or {}).get("diff")
                    if not isinstance(rows, list):
                        rows = []
                    by_secid: dict[str, list[str]] = {}
                    for code in codes:
                        sid = secid(code)
                        aliases = by_secid.setdefault(sid, [])
                        if code not in aliases:
                            aliases.append(code)
                    code_set = set(codes)
                    parsed: dict[str, RealtimeQuote] = {}
                    parsed_ts: dict[str, datetime | None] = {}
                    conflicting_same_sec: set[str] = set()
                    for row in rows:
                        try:
                            if not isinstance(row, dict):
                                continue
                            # N35 + N36: Strictly validate exact 6-digit f12 and market f13 FIRST
                            # (before touching timestamps/numerics) so corrupt or unrelated rows
                            # are isolated as per-row drops and NEVER abort valid sibling quotes!
                            raw_code = _strict_six_digit_code(row.get("f12"))
                            if not raw_code:
                                continue
                            if "f13" in row:
                                mkt_id = _parse_strict_market_id(row.get("f13"))
                                if mkt_id is None:
                                    continue
                                target_keys = by_secid.get(f"{mkt_id}.{raw_code}")
                                if not target_keys:
                                    continue
                            else:
                                if self.require_market:
                                    continue
                                # Even when base provider allows omitted f13 for unambiguous
                                # non-index stock mocks, NEVER allow omitted f13 on 000xxx/399xxx
                                # (which collide with SSE/SZSE indices) or prefixed requests.
                                if raw_code not in code_set or raw_code.startswith(("000", "399")):
                                    continue
                                target_keys = [raw_code]
                            quote = _parse_quote(row, require_market=self.require_market)
                            if quote is None:
                                continue
                            cand_dt: datetime | None = None
                            if quote.last_trade_time:
                                try:
                                    cand_dt = datetime.fromisoformat(str(quote.last_trade_time))
                                except ValueError:
                                    cand_dt = None
                            # Q01: Deduplicate multiple rows by strictly freshest timestamp, AND drop
                            # same-second conflicting rows (price, prev_close, open, high, low,
                            # name/ST/delist, volume, amount) deterministically regardless of order!
                            for key in target_keys:
                                if key in parsed or key in conflicting_same_sec:
                                    prev_dt = parsed_ts.get(key)
                                    if prev_dt is not None:
                                        if cand_dt is None or cand_dt < prev_dt:
                                            continue
                                        if cand_dt == prev_dt:
                                            if key in conflicting_same_sec:
                                                continue
                                            prev_q = parsed.get(key)
                                            if prev_q is not None and _same_second_quotes_conflict(prev_q, quote):
                                                conflicting_same_sec.add(key)
                                                parsed.pop(key, None)
                                            continue
                                        conflicting_same_sec.discard(key)
                                    else:
                                        if cand_dt is None:
                                            if key in conflicting_same_sec:
                                                continue
                                            prev_q = parsed.get(key)
                                            if prev_q is not None and _same_second_quotes_conflict(prev_q, quote):
                                                conflicting_same_sec.add(key)
                                                parsed.pop(key, None)
                                            continue
                                        conflicting_same_sec.discard(key)
                                parsed_ts[key] = cand_dt
                                parsed[key] = quote if quote.symbol == key else replace(quote, symbol=key)
                        except Exception:  # noqa: BLE001
                            continue
                    if parsed:
                        return parsed
                    last_error = DataError("空响应")
                except Exception as exc:  # noqa: BLE001
                    last_error = exc
            if attempt + 1 < self.attempts:
                time.sleep(min(1.5, 0.35 * (2**attempt)))
        raise DataError(str(last_error or "未知错误")) from last_error


def _coerce_cn_naive_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(_CN_TZ).replace(tzinfo=None) if value.tzinfo is not None else value
    text = str(value).strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt.astimezone(_CN_TZ).replace(tzinfo=None) if dt.tzinfo is not None else dt


_BSE_RT_PREFIXES = ("43", "83", "87", "88", "92", "899")


def _normalize_realtime_symbol(symbol: str) -> str:
    """Normalize a realtime symbol while preserving any explicit sh/sz/bj exchange prefix or suffix."""
    raw = str(symbol or "").strip().lower()
    m_pre = re.fullmatch(r"(sh|sz|bj)[._-]?([0-9]{6})", raw)
    if m_pre:
        return f"{m_pre.group(1)}{m_pre.group(2)}"
    m_suf = re.fullmatch(r"([0-9]{6})[._-]?(sh|sz|bj)", raw)
    if m_suf:
        return f"{m_suf.group(2)}{m_suf.group(1)}"
    if re.fullmatch(r"[0-9]{6}", raw):
        return raw
    return ""


def _min_trade_time_keys(raw_symbol: str) -> tuple[str, ...]:
    """Return canonical + safe alias keys without colliding SH indices with SZ stocks."""
    key = _normalize_realtime_symbol(raw_symbol)
    if not key:
        fallback = normalize_symbol(str(raw_symbol)) or str(raw_symbol or "").strip().lower()
        return (fallback,) if fallback else ()
    if len(key) == 6 and key.isdigit():
        default_exch = (
            "bj"
            if key.startswith(_BSE_RT_PREFIXES)
            else ("sh" if key.startswith(("5", "6", "9")) else "sz")
        )
        return (key, f"{default_exch}{key}")
    if len(key) == 8 and key[:2] in ("sh", "sz", "bj") and key[2:].isdigit():
        exch, code6 = key[:2], key[2:]
        default_exch = (
            "bj"
            if code6.startswith(_BSE_RT_PREFIXES)
            else ("sh" if code6.startswith(("5", "6", "9")) else "sz")
        )
        if exch == default_exch:
            return (key, code6)
        return (key,)
    return (key,)


def _normalize_min_trade_times(
    min_trade_times: Mapping[str, Any] | None,
) -> dict[str, datetime]:
    norm: dict[str, datetime] = {}
    if not min_trade_times:
        return norm
    for raw_k, raw_v in min_trade_times.items():
        dt_v = _coerce_cn_naive_dt(raw_v)
        if dt_v is None:
            continue
        for key in _min_trade_time_keys(str(raw_k)):
            prev_v = norm.get(key)
            if prev_v is None or dt_v > prev_v:
                norm[key] = dt_v
    return norm


def _lookup_min_trade_time(
    norm_min_ts: Mapping[str, datetime] | None,
    symbol: str,
) -> datetime | None:
    if not norm_min_ts:
        return None
    best: datetime | None = None
    for key in _min_trade_time_keys(symbol):
        dt_v = norm_min_ts.get(key)
        if dt_v is not None and (best is None or dt_v > best):
            best = dt_v
    return best


def _quote_satisfies_min_trade_time(
    quote: RealtimeQuote | None, min_dt: datetime | None
) -> bool:
    if min_dt is None:
        return True
    if quote is None:
        return False
    q_dt = _coerce_cn_naive_dt(getattr(quote, "last_trade_time", None))
    if q_dt is None:
        return False
    return q_dt >= min_dt


def _strict_six_digit_code(value: Any) -> str | None:
    """Require an exact 6-digit string code with NO truncation or prefix stripping (N35)."""
    if not isinstance(value, str):
        return None
    txt = value.strip()
    return txt if len(txt) == 6 and txt.isdigit() else None


def _parse_strict_market_id(value: Any) -> int | None:
    """Require exact EastMoney market id 0 (SZ) or 1 (SH); reject bool, float, blank, None (N35)."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value in (0, 1) else None
    if isinstance(value, str):
        txt = value.strip()
        if txt in ("0", "1"):
            return int(txt)
    return None


def _same_second_quotes_conflict(prev_q: RealtimeQuote, cand_q: RealtimeQuote) -> bool:
    """Return True when same-source same-second duplicate rows conflict on any trading-critical field (Q01)."""
    if abs(float(prev_q.price) - float(cand_q.price)) > 1e-4:
        return True
    if abs(float(prev_q.previous_close or 0.0) - float(cand_q.previous_close or 0.0)) > 1e-4:
        return True
    if abs(float(prev_q.open or 0.0) - float(cand_q.open or 0.0)) > 1e-4:
        return True
    if abs(float(prev_q.high or 0.0) - float(cand_q.high or 0.0)) > 1e-4:
        return True
    if abs(float(prev_q.low or 0.0) - float(cand_q.low or 0.0)) > 1e-4:
        return True
    prev_name = str(prev_q.name or "").strip().upper()
    cand_name = str(cand_q.name or "").strip().upper()
    if prev_name != cand_name:
        return True
    prev_vol = float(prev_q.volume or 0.0)
    cand_vol = float(cand_q.volume or 0.0)
    if abs(prev_vol - cand_vol) > max(1e-4, max(abs(prev_vol), abs(cand_vol)) * 1e-6):
        return True
    prev_amt = float(prev_q.amount or 0.0)
    cand_amt = float(cand_q.amount or 0.0)
    if abs(prev_amt - cand_amt) > max(1e-2, max(abs(prev_amt), abs(cand_amt)) * 1e-6):
        return True
    return False


def _strict_number(value: Any) -> tuple[bool, float]:
    """Parse finite numeric field; returns (False, 0.0) on overflow/non-finite/bool corruption."""
    if value in (None, "", "-", "--"):
        return True, 0.0
    if isinstance(value, bool):
        return False, 0.0
    try:
        val = float(value)
    except (TypeError, ValueError, OverflowError):
        return False, 0.0
    if not math.isfinite(val):
        return False, 0.0
    return True, val


def _parse_epoch_seconds(value: Any) -> tuple[bool, str | None]:
    """Parse EastMoney f124 Unix seconds; reject negative/future/millisecond/overflow stamps per-row (N36 + R31-A3)."""
    if value in (None, "", "-", "--"):
        return True, None
    if isinstance(value, bool):
        return False, None
    try:
        val = float(value)
    except (TypeError, ValueError, OverflowError):
        return False, None
    if not math.isfinite(val):
        return False, None
    if val < 0:
        return False, None
    if val == 0:
        return True, None
    # Valid seconds epoch bounds: 2000-01-01 up to now + 15s clock skew (rejects ms epochs and future duplicates!).
    now_epoch = datetime.now(tz=_CN_TZ).timestamp()
    if val < 946_684_800 or val > now_epoch + 15.0:
        return False, None
    try:
        return True, datetime.fromtimestamp(int(val), tz=_CN_TZ).isoformat(timespec="seconds")
    except (OSError, OverflowError, ValueError):
        return False, None


def _parse_quote(row: dict[str, Any], *, require_market: bool = False) -> RealtimeQuote | None:
    if not isinstance(row, dict):
        return None
    code = _strict_six_digit_code(row.get("f12"))
    if not code:
        return None
    if "f13" in row or require_market:
        if _parse_strict_market_id(row.get("f13")) is None:
            return None
    ok_px, price = _strict_number(row.get("f2"))
    if not ok_px or price <= 0:
        return None
    ok_ts, quote_time = _parse_epoch_seconds(row.get("f124"))
    if not ok_ts:
        return None
    parsed_core: list[float] = []
    for key in ("f5", "f6", "f15", "f16", "f18"):
        ok_n, val = _strict_number(row.get(key))
        if not ok_n or val < 0:
            return None
        parsed_core.append(val)
    volume, amount, high, low, previous_close = parsed_core
    # Q03 / P0-2b: Sanitize standalone non-finite/negative/corrupt `open` (f17) to 0.0 so protective
    # SELL exits still proceed while BUY orders defer (same contract as Tencent parser).
    open_px = _number(row.get("f17"))
    if open_px <= 0:
        open_px = 0.0
    pct_change = _number(row.get("f3"))
    turnover_rate = _number(row.get("f8"))
    raw_name = row.get("f14")
    name = str(raw_name) if raw_name is not None and str(raw_name) != "" else code
    return RealtimeQuote(
        symbol=code,
        name=name,
        price=price,
        pct_change=pct_change,
        volume=volume,
        amount=amount,
        high=high,
        low=low,
        open=open_px,
        previous_close=previous_close,
        last_trade_time=quote_time,
        received_at=datetime.now(tz=_CN_TZ).isoformat(timespec="seconds"),
        turnover_rate=turnover_rate,
    )


def _number(value: Any) -> float:
    if isinstance(value, bool):
        return 0.0
    try:
        if value in (None, "", "-", "--"):
            return 0.0
        val = float(value)
        return val if math.isfinite(val) else 0.0
    except (TypeError, ValueError, OverflowError):
        return 0.0


def _now_cn(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(tz=_CN_TZ)
    if now.tzinfo is not None and now.utcoffset() is not None:
        return now.astimezone(_CN_TZ)
    return now


_STDLIB_DATETIME = datetime


def cn_now_naive(dt_cls: Any = None) -> datetime:
    """Return current Asia/Shanghai wall-clock time as a naive `datetime` (host-TZ-independent).

    When a caller passes its module-level `datetime` binding (`cn_now_naive(datetime)`),
    any test monkeypatch on that module's `datetime` class is seamlessly respected while
    real production calls always resolve in `Asia/Shanghai` regardless of host OS timezone.
    """
    cls = _STDLIB_DATETIME if dt_cls is None else dt_cls
    if cls is _STDLIB_DATETIME:
        return _STDLIB_DATETIME.now(tz=_CN_TZ).replace(tzinfo=None)
    try:
        dt = cls.now(_CN_TZ)
    except TypeError:
        dt = cls.now()
    if getattr(dt, "tzinfo", None) is not None and dt.utcoffset() is not None:
        return dt.astimezone(_CN_TZ).replace(tzinfo=None)
    return dt


def market_status(now: datetime | None = None) -> str:
    current = _now_cn(now)
    if not is_cn_trading_day(current.date()):
        return "closed"
    minute = current.hour * 60 + current.minute
    if 9 * 60 + 15 <= minute <= 11 * 60 + 35:
        return "trading"
    if 12 * 60 + 55 <= minute <= 15 * 60 + 5:
        return "trading"
    return "closed"


def open_sentiment_window_open(now: datetime | None = None) -> bool:
    """Return whether F8 open-sentiment detection window is active.

    A-share call auction ends at 09:25:00 and finalizes official opening prices.
    Starting F8 detection at 09:26:00 (with a 60s settlement buffer) lets the
    3,000-stock breadth scan finish before the 09:30:00 continuous-trading bell,
    while order matching still strictly waits for `order_matching_session_open`.
    """

    current = _now_cn(now)
    if not is_cn_trading_day(current.date()):
        return False
    hmsu = (current.hour, current.minute, current.second, current.microsecond)
    return (
        ((9, 26, 0, 0) <= hmsu <= (11, 30, 0, 0))
        or ((13, 0, 0, 0) <= hmsu <= (15, 0, 0, 0))
    )


CN_STATUTORY_HOLIDAYS: frozenset[str] = frozenset(
    {
        # 2024 A-share statutory closed weekdays
        "2024-01-01", "2024-02-09", "2024-02-12", "2024-02-13", "2024-02-14",
        "2024-02-15", "2024-02-16", "2024-04-04", "2024-04-05", "2024-05-01",
        "2024-05-02", "2024-05-03", "2024-06-10", "2024-09-16", "2024-09-17",
        "2024-10-01", "2024-10-02", "2024-10-03", "2024-10-04", "2024-10-07",
        # 2025 A-share statutory closed weekdays
        "2025-01-01", "2025-01-28", "2025-01-29", "2025-01-30", "2025-01-31",
        "2025-02-03", "2025-02-04", "2025-04-04", "2025-05-01", "2025-05-02",
        "2025-05-05", "2025-06-02", "2025-10-01", "2025-10-02", "2025-10-03",
        "2025-10-06", "2025-10-07", "2025-10-08",
        # 2026 A-share statutory closed weekdays
        "2026-01-01", "2026-01-02", "2026-02-16", "2026-02-17", "2026-02-18",
        "2026-02-19", "2026-02-20", "2026-02-23", "2026-04-06", "2026-05-01",
        "2026-05-04", "2026-05-05", "2026-06-19", "2026-09-25", "2026-10-01",
        "2026-10-02", "2026-10-05", "2026-10-06", "2026-10-07",
        # 2027 A-share statutory closed weekdays (full calendar, incl. 2027-02-05 Spring Festival Eve)
        "2027-01-01", "2027-02-05", "2027-02-08", "2027-02-09", "2027-02-10", "2027-02-11",
        "2027-02-12", "2027-04-05", "2027-05-03", "2027-05-04", "2027-05-05",
        "2027-06-09", "2027-09-15", "2027-10-01", "2027-10-04", "2027-10-05",
        "2027-10-06", "2027-10-07",
    }
)


def _coerce_cn_date(day: date) -> date:
    return _now_cn(day).date() if isinstance(day, datetime) else day


def is_cn_trading_day(day: date) -> bool:
    """Return True when `day` is a non-weekend, non-statutory-holiday A-share trading day."""
    d = _coerce_cn_date(day)
    return d.weekday() < 5 and d.isoformat() not in CN_STATUTORY_HOLIDAYS


def prev_cn_trading_day(day: date) -> date:
    """Return the immediately preceding A-share trading day strictly before `day`."""
    cur = _coerce_cn_date(day) - timedelta(days=1)
    while not is_cn_trading_day(cur):
        cur -= timedelta(days=1)
    return cur


def next_cn_trading_day(day: date) -> date:
    """Return the immediately following A-share trading day strictly after `day`."""
    cur = _coerce_cn_date(day) + timedelta(days=1)
    while not is_cn_trading_day(cur):
        cur += timedelta(days=1)
    return cur


_SSE_ETF_CLOSING_AUCTION_START = date(2026, 7, 6)


def order_matching_session_open(now: datetime | None = None) -> bool:
    """Return whether normal continuous A-share order matching is active."""

    current = _now_cn(now)
    if not is_cn_trading_day(current.date()):
        return False
    hmsu = (current.hour, current.minute, current.second, current.microsecond)
    return (
        ((9, 30, 0, 0) <= hmsu <= (11, 30, 0, 0))
        or ((13, 0, 0, 0) <= hmsu <= (15, 0, 0, 0))
    )


def is_stock_closing_call_auction(
    now: datetime | None = None, symbol: str | None = None
) -> bool:
    """Return True during the 14:57-15:00 closing call auction for symbols that have one.

    - SSE/SZSE stocks and SZSE ETFs (15xxxx/16xxxx): closing call auction after 14:57:00
      through 15:00:00 (including sub-second timestamps like 14:57:00.750; exact 14:57:00.000
      minute bars remain allowed for 1-minute historical replay compatibility).
    - SSE ETFs (e.g. 511010/518880): effective 2026-07-06, SSE also moved funds/ETFs to
      14:57-15:00 closing call auction; dates prior to 2026-07-06 remain continuous trading
      for historical replay accuracy.
    """
    current = _now_cn(now)
    if not is_cn_trading_day(current.date()):
        return False
    hmsu = (current.hour, current.minute, current.second, current.microsecond)
    if not ((14, 57, 0, 0) < hmsu <= (15, 0, 0, 0)):
        return False
    if symbol is None or not str(symbol).strip():
        return True
    from .universe import _bare_symbol_code, is_etf_symbol

    raw_sym = str(symbol)
    if is_etf_symbol(raw_sym):
        code6 = _bare_symbol_code(raw_sym)
        if not code6.startswith(("15", "16")):
            return current.date() >= _SSE_ETF_CLOSING_AUCTION_START
    return True
