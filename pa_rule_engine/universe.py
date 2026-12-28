from __future__ import annotations

import inspect
import json
import math
import os
import re
import tempfile
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date, datetime, time as dt_time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

try:
    from curl_cffi import requests as _http  # type: ignore[import-not-found]

    _CURL_CFFI = True
except ImportError:  # pragma: no cover - depends on local environment
    import requests as _http

    _CURL_CFFI = False

from .data import DataError

_CN_TZ = ZoneInfo("Asia/Shanghai")


def _to_cn_naive(dt: datetime) -> datetime:
    if dt.tzinfo is not None and dt.utcoffset() is not None:
        return dt.astimezone(_CN_TZ).replace(tzinfo=None)
    return dt

_HOSTS = (
    "push2delay.eastmoney.com",
    "push2.eastmoney.com",
    "82.push2.eastmoney.com",
    "7.push2.eastmoney.com",
)
_MAIN_BOARD_PREFIXES = ("600", "601", "603", "605", "000", "001", "002", "003")
_CHINEXT_PREFIXES = ("300", "301", "302")
_STAR_MARKET_PREFIXES = ("688", "689")
_BSE_PREFIXES = ("43", "83", "87", "88", "92")
_SUPPORTED_PREFIXES = _MAIN_BOARD_PREFIXES + _CHINEXT_PREFIXES + _STAR_MARKET_PREFIXES
_ETF_PREFIXES = ("50", "51", "520", "56", "58", "15", "16")
# SSE/SZSE legally T+0 liquid defensive ETFs (5y/10y Treasury, Gold, Money-Market).
_T0_ETF_SYMBOLS = frozenset({"511010", "518880", "511880", "511260"})


@dataclass(frozen=True)
class EquitySnapshot:
    symbol: str
    name: str
    price: float
    pct_change: float
    volume: float
    amount: float
    market_cap: float
    float_market_cap: float
    nominal_price: float | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "symbol": self.symbol,
            "name": self.name,
            "price": self.price,
            "pct_change": self.pct_change,
            "volume": self.volume,
            "amount": self.amount,
            "market_cap": self.market_cap,
            "float_market_cap": self.float_market_cap,
        }
        if self.nominal_price is not None:
            payload["nominal_price"] = self.nominal_price
        return payload


class EastMoneyUniverseProvider:
    """Fetch a stable, permission-filtered Shanghai/Shenzhen A-share snapshot."""

    def __init__(
        self,
        *,
        timeout: float = 15.0,
        attempts: int = 3,
        page_size: int = 100,
        page_workers: int = 6,
        cache_path: str | Path = "data/a_share_universe.json",
        cache_hours: float = 18.0,
        min_cache_items: int | None = None,
    ) -> None:
        self.timeout = timeout
        self.attempts = attempts
        self.page_size = min(100, max(20, int(page_size)))
        self.page_workers = max(1, min(12, int(page_workers)))
        self.cache_path = Path(cache_path)
        self.cache_hours = max(0.0, float(cache_hours))
        self.min_cache_items = min_cache_items
        self.last_source = "none"
        self.last_warning: str | None = None
        self.last_completeness: dict[str, Any] = {}
        self._lock = threading.RLock()

    def fetch_main_board(
        self,
        *,
        exclude_st: bool = True,
        exclude_new: bool = True,
        min_amount: float = 0.0,
    ) -> tuple[EquitySnapshot, ...]:
        return self.fetch_equities(
            include_chinext=False,
            include_star_market=False,
            exclude_st=exclude_st,
            exclude_new=exclude_new,
            min_amount=min_amount,
        )

    def fetch_equities(
        self,
        *,
        include_chinext: bool = False,
        include_star_market: bool = False,
        exclude_st: bool = True,
        exclude_new: bool = True,
        min_amount: float = 0.0,
    ) -> tuple[EquitySnapshot, ...]:
        """Return only boards currently authorised by the paper account.

        Board permissions affect new candidates and buys, never the ability to
        see or sell an existing position.
        """
        with self._lock:
            self.last_warning = None
            cached, fresh = self._read_cache()
            cache_covers_permissions = (
                (
                    not include_chinext
                    or sum(1 for x in cached if is_chinext_symbol(x.symbol)) >= 500
                )
                and (
                    not include_star_market
                    or sum(1 for x in cached if is_star_market_symbol(x.symbol)) >= 200
                )
            )
            if fresh and cache_covers_permissions:
                self.last_source = "cache"
                all_items = cached
                self.last_completeness = {
                    "complete": True,
                    "source": "cache",
                    "item_count": len(cached),
                    "positive_mcap": sum(1 for item in cached if item.market_cap > 0),
                    "positive_float_mcap": sum(1 for item in cached if item.float_market_cap > 0),
                }
            else:
                try:
                    all_items = self._fetch_live(
                        include_chinext=include_chinext,
                        include_star_market=include_star_market,
                    )
                    # N50: Reject sudden unexplained shrinkage against a valid prior full cache
                    # within the same board permission scope before overwriting formal cache!
                    if cached:
                        cached_allowed = sum(
                            1
                            for item in cached
                            if is_symbol_allowed(
                                item.symbol,
                                chinext_enabled=include_chinext,
                                star_market_enabled=include_star_market,
                            )
                        )
                        live_allowed = sum(
                            1
                            for item in all_items
                            if is_symbol_allowed(
                                item.symbol,
                                chinext_enabled=include_chinext,
                                star_market_enabled=include_star_market,
                            )
                        )
                        if cached_allowed >= 1000 and live_allowed < cached_allowed * 0.97:
                            raise DataError(
                                f"股票池数量较缓存异常骤降（{live_allowed}/{cached_allowed}），拒绝覆盖缓存"
                            )
                    # R31-A14: Do not overwrite a wider superset cache (e.g. containing ChiNext/STAR)
                    # with a narrower board subset, and never discard verified live items if disk write fails!
                    cached_wider_chinext = (
                        (not include_chinext)
                        and sum(1 for x in cached if is_chinext_symbol(x.symbol)) >= 500
                        and sum(1 for x in all_items if is_chinext_symbol(x.symbol)) < 500
                    )
                    cached_wider_star = (
                        (not include_star_market)
                        and sum(1 for x in cached if is_star_market_symbol(x.symbol)) >= 200
                        and sum(1 for x in all_items if is_star_market_symbol(x.symbol)) < 200
                    )
                    if not (cached_wider_chinext or cached_wider_star):
                        try:
                            self._write_cache(all_items)
                        except OSError as write_exc:
                            self.last_warning = f"股票池缓存写入失败（已使用本次实时数据）：{write_exc}"
                    self.last_source = "live"
                except Exception as exc:
                    if not cached or not cache_covers_permissions:
                        self.last_completeness = {
                            "complete": False,
                            "source": "error",
                            "reason": str(exc),
                        }
                        raise
                    all_items = cached
                    self.last_source = "stale_cache"
                    self.last_warning = f"股票池刷新失败，暂用过期缓存：{exc}"
                    self.last_completeness = {
                        "complete": False,
                        "stale_cache": True,
                        "source": "stale_cache",
                        "reason": str(exc),
                        "item_count": len(cached),
                    }

            found: dict[str, EquitySnapshot] = {}
            for item in all_items:
                if not is_symbol_allowed(
                    item.symbol,
                    chinext_enabled=include_chinext,
                    star_market_enabled=include_star_market,
                ):
                    continue
                # R31-A6: NFKC normalize security names and reject missing/placeholder/code-only
                # names whose ST/delisting status cannot be verified!
                norm_name = unicodedata.normalize("NFKC", str(item.name or "")).strip()
                upper_name = "".join(norm_name.upper().split())
                sym_up = str(item.symbol or "").strip().upper()
                if (
                    not upper_name
                    or upper_name in {"-", "--", "N/A", "NA", "NONE", "NULL"}
                    or upper_name.isdigit()
                    or upper_name in {sym_up, f"SH{sym_up}", f"SZ{sym_up}", f"BJ{sym_up}"}
                ):
                    continue
                if exclude_st and "ST" in upper_name:
                    continue
                clean_new_name = upper_name
                for pfx in ("XD", "XR", "DR"):
                    if clean_new_name.startswith(pfx):
                        clean_new_name = clean_new_name[len(pfx):]
                if exclude_new and (clean_new_name.startswith("N") or clean_new_name.startswith("C")):
                    continue
                # Before the opening auction EastMoney can return a structurally
                # complete universe whose price/volume/amount fields are all zero.
                # Such a row is still a valid security.  Only discard an unquoted
                # row when it also lacks both market-cap fields (a stale/delisted
                # placeholder); daily-bar liquidity is checked by MarketWideScanner.
                no_quote = item.price <= 0 and item.volume <= 0 and item.amount <= 0
                no_market_identity = item.market_cap <= 0 and item.float_market_cap <= 0
                if "退" in upper_name or (no_quote and no_market_identity):
                    continue
                if item.amount < min_amount:
                    continue
                found[item.symbol] = item
            if not found:
                raise DataError("未获取到符合板块权限和过滤条件的沪深A股")
            return tuple(found[key] for key in sorted(found))

    def _fetch_live(
        self, *, include_chinext: bool, include_star_market: bool
    ) -> tuple[EquitySnapshot, ...]:
        markets = ["m:1+t:2", "m:0+t:6"]
        if include_chinext:
            markets.append("m:0+t:80")
        if include_star_market:
            markets.append("m:1+t:23")
        market_filter = ",".join(markets)
        try:
            sig = inspect.signature(self._page)
            accepts_filter = (
                "market_filter" in sig.parameters
                or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD
                    for p in sig.parameters.values()
                )
            )
        except (TypeError, ValueError):
            accepts_filter = True

        def _call_page(page_no: int) -> dict[str, Any]:
            if accepts_filter:
                return self._page(page_no, market_filter=market_filter)
            return self._page(page_no)

        min_total = (
            2500
            + (900 if include_chinext else 0)
            + (400 if include_star_market else 0)
        )
        max_total = 15000
        last_consistency_error: DataError | None = None
        for consistency_attempt in range(2):
            first = _call_page(1)
            data = first.get("data") or {}
            raw_total = data.get("total")
            if isinstance(raw_total, bool) or raw_total is None:
                raise DataError("股票池上游总数缺失或无效，拒绝写入缓存")
            try:
                total = int(raw_total)
            except (TypeError, ValueError) as exc:
                raise DataError(f"股票池上游总数无效：{raw_total!r}") from exc
            if not (min_total <= total <= max_total):
                raise DataError(
                    f"股票池总数异常：{total}（预期范围 {min_total}~{max_total}），拒绝写入缓存"
                )
            expected_pages = max(1, math.ceil(total / self.page_size))
            page_payloads: dict[int, dict[str, Any]] = {1: first}
            pages = range(2, expected_pages + 1)
            if expected_pages > 1:
                with ThreadPoolExecutor(
                    max_workers=self.page_workers, thread_name_prefix="pa-universe"
                ) as pool:
                    futures = {pool.submit(_call_page, page): page for page in pages}
                    for future in as_completed(futures):
                        page = futures[future]
                        try:
                            payload = future.result()
                        except Exception as exc:  # noqa: BLE001
                            raise DataError(f"主板股票池第 {page} 页刷新失败：{exc}") from exc
                        # N51: Index strictly by page number — NEVER extend in thread-completion order!
                        page_payloads[page] = payload
            try:
                items, completeness = _validate_and_collect_eastmoney_pages(
                    page_payloads,
                    total=total,
                    page_size=self.page_size,
                    expected_pages=expected_pages,
                    min_supported=min_total,
                    include_chinext=include_chinext,
                    include_star_market=include_star_market,
                )
                self.last_completeness = completeness
                return items
            except DataError as exc:
                last_consistency_error = exc
                if consistency_attempt == 0:
                    continue
                raise
        raise last_consistency_error or DataError("沪深A股股票池实时响应不完整")

    def _read_cache(self) -> tuple[tuple[EquitySnapshot, ...], bool]:
        if not self.cache_path.exists():
            return (), False
        try:
            def _reject_non_finite_const(token: str) -> Any:
                raise ValueError(f"Non-finite JSON constant in universe cache: {token}")

            raw = json.loads(
                self.cache_path.read_text(encoding="utf-8"),
                parse_constant=_reject_non_finite_const,
            )
            if not isinstance(raw, dict):
                return (), False
            # R31-A7: Require explicit boolean `True` whenever `complete` is present!
            if "complete" in raw and raw.get("complete") is not True:
                return (), False
            raw_ts = str(raw["fetched_at"]).strip()
            fetched_at = _to_cn_naive(datetime.fromisoformat(raw_ts.replace("Z", "+00:00")))
            raw_items = raw.get("items")
            if not isinstance(raw_items, list):
                return (), False
            validated_items: list[EquitySnapshot] = []
            for entry in raw_items:
                if not isinstance(entry, dict):
                    return (), False
                e_sym = entry.get("symbol")
                e_name = entry.get("name")
                if not isinstance(e_sym, str) or not re.fullmatch(r"[0-9]{6}", e_sym.strip()):
                    return (), False
                if not isinstance(e_name, str):
                    return (), False
                ok_p, e_px = _strict_cache_float(entry.get("price"), allow_negative=False)
                ok_c, e_pct = _strict_cache_float(entry.get("pct_change"), allow_negative=True)
                ok_v, e_vol = _strict_cache_float(entry.get("volume"), allow_negative=False)
                ok_a, e_amt = _strict_cache_float(entry.get("amount"), allow_negative=False)
                ok_m, e_mc = _strict_cache_float(entry.get("market_cap"), allow_negative=False)
                ok_f, e_fmc = _strict_cache_float(entry.get("float_market_cap"), allow_negative=False)
                if not (ok_p and ok_c and ok_v and ok_a and ok_m and ok_f):
                    return (), False
                raw_nom = entry.get("nominal_price")
                e_nom: float | None = None
                if raw_nom is not None:
                    ok_n, e_nom_v = _strict_cache_float(raw_nom, allow_negative=False)
                    if not ok_n:
                        return (), False
                    e_nom = e_nom_v
                validated_items.append(
                    EquitySnapshot(
                        symbol=e_sym.strip(),
                        name=e_name,
                        price=e_px,
                        pct_change=e_pct,
                        volume=e_vol,
                        amount=e_amt,
                        market_cap=e_mc,
                        float_market_cap=e_fmc,
                        nominal_price=e_nom,
                    )
                )
            items = tuple(validated_items)
            if not items:
                return (), False
            now = _to_cn_naive(datetime.now(_CN_TZ))
            # R14-B10: Reject future-timestamped caches (clock skew / forged freshness)
            if fetched_at > now + timedelta(minutes=5):
                return (), False
            # R14-B10: Reject truncated caches when declared completeness metadata is present
            # or when caller specifies an explicit min_cache_items threshold.
            has_structured_meta = any(
                k in raw
                for k in ("item_count", "positive_mcap_count", "as_of_date", "post_close")
            )
            if "item_count" in raw:
                declared_count = raw.get("item_count")
                if (
                    isinstance(declared_count, bool)
                    or not isinstance(declared_count, int)
                    or declared_count != len(items)
                ):
                    return (), False
            if "positive_mcap_count" in raw:
                declared_pos_mc = raw.get("positive_mcap_count")
                actual_pos_mc = sum(1 for item in items if item.market_cap > 0)
                if (
                    isinstance(declared_pos_mc, bool)
                    or not isinstance(declared_pos_mc, int)
                    or declared_pos_mc != actual_pos_mc
                ):
                    return (), False
            min_required = (
                self.min_cache_items
                if self.min_cache_items is not None
                else (2500 if has_structured_meta else 1)
            )
            if len(items) < min_required:
                return (), False
            # R31-A7: `cache_hours == 0.0` must NEVER return fresh=True even under small clock skew!
            fresh = (
                self.cache_hours > 0.0
                and (now - fetched_at) <= timedelta(hours=self.cache_hours)
            )
            # D10: Enforce A-share closing boundary in Asia/Shanghai so a morning pre-open
            # snapshot (e.g. 09:11 CST holding yesterday's market caps) is NEVER reused
            # during today's >=15:00 CST post-close scan, even on UTC/non-CST hosts!
            if fresh:
                from .realtime import is_cn_trading_day, prev_cn_trading_day

                today = now.date()
                if is_cn_trading_day(today) and now.hour >= 15:
                    if fetched_at.date() != today or fetched_at.hour < 15:
                        fresh = False
                else:
                    prev_close_cutoff = datetime.combine(
                        prev_cn_trading_day(today), dt_time(15, 0)
                    )
                    if fetched_at < prev_close_cutoff:
                        fresh = False
            return items, fresh
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
            return (), False

    def _write_cache(self, items: tuple[EquitySnapshot, ...]) -> None:
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        now = datetime.now(_CN_TZ)
        payload = {
            "fetched_at": now.isoformat(timespec="seconds"),
            "as_of_date": now.date().isoformat(),
            "post_close": bool(now.hour >= 15),
            "complete": True,
            "item_count": len(items),
            "positive_mcap_count": sum(1 for item in items if item.market_cap > 0),
            "items": [item.to_dict() for item in items],
        }
        serialized = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        )
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.cache_path.parent,
                prefix=f".{self.cache_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as handle:
                tmp_path = Path(handle.name)
                handle.write(serialized)
                handle.flush()
                os.fsync(handle.fileno())
            last_perm_err: PermissionError | None = None
            for attempt in range(5):
                try:
                    tmp_path.replace(self.cache_path)
                    tmp_path = None
                    last_perm_err = None
                    break
                except PermissionError as exc:
                    last_perm_err = exc
                    if attempt < 4:
                        time.sleep(0.01 * (2**attempt))
            if last_perm_err is not None:
                raise last_perm_err
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def _page(self, page: int, *, market_filter: str | None = None) -> dict[str, Any]:
        fs_filter = (
            market_filter
            if market_filter is not None
            else getattr(self, "_active_market_filter", "m:1+t:2,m:0+t:6")
        )
        params = {
            "pn": str(page),
            "pz": str(self.page_size),
            "po": "1",
            "np": "1",
            "fltt": "2",
            "invt": "2",
            "fid": "f12",
            "fs": fs_filter,
            "fields": "f12,f13,f14,f2,f3,f5,f6,f20,f21",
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
                    response = _http.get(f"https://{host}/api/qt/clist/get", **kwargs)
                    response.raise_for_status()
                    payload = response.json()
                    if payload.get("data") is not None:
                        return payload
                    last_error = DataError(str(payload.get("message") or "空响应"))
                except Exception as exc:  # noqa: BLE001
                    last_error = exc
            if attempt + 1 < self.attempts:
                time.sleep(min(2.0, 0.4 * (2**attempt)))
        raise DataError(f"主板股票池第 {page} 页获取失败：{last_error}") from last_error


def _bare_symbol_code(symbol: str) -> str:
    """Normalize optional `sh`/`sz`/`bj` prefix or suffix and reject indices or cross-market mismatches."""
    raw = str(symbol or "").strip().lower()
    if not raw:
        return ""
    exch = ""
    code6 = ""
    m_pre = re.fullmatch(r"(sh|sz|bj)[._-]?([0-9]{6})", raw)
    if m_pre:
        exch, code6 = m_pre.group(1), m_pre.group(2)
    else:
        m_suf = re.fullmatch(r"([0-9]{6})[._-]?(sh|sz|bj)", raw)
        if m_suf:
            code6, exch = m_suf.group(1), m_suf.group(2)
        elif re.fullmatch(r"[0-9]{6}", raw):
            code6 = raw
        else:
            return ""
    # Reject index symbols (Shanghai 000xxx with explicit `sh`, Shenzhen 399xxx, BSE 899xxx)
    if code6.startswith(("399", "899")) or (exch == "sh" and code6.startswith("000")):
        return ""
    # Reject explicit cross-market mismatches so indices/wrong-exchange codes never masquerade
    if exch == "sh" and not code6.startswith(("5", "6")):
        return ""
    if exch == "sz" and not code6.startswith(("0", "1", "2", "3")):
        return ""
    if exch == "bj" and not code6.startswith(_BSE_PREFIXES):
        return ""
    return code6


def is_main_board_symbol(symbol: str) -> bool:
    code = _bare_symbol_code(symbol)
    return len(code) == 6 and code.isdigit() and code.startswith(_MAIN_BOARD_PREFIXES)


def is_chinext_symbol(symbol: str) -> bool:
    code = _bare_symbol_code(symbol)
    return len(code) == 6 and code.isdigit() and code.startswith(_CHINEXT_PREFIXES)


def is_star_market_symbol(symbol: str) -> bool:
    code = _bare_symbol_code(symbol)
    return len(code) == 6 and code.isdigit() and code.startswith(_STAR_MARKET_PREFIXES)


def is_bse_symbol(symbol: str) -> bool:
    code = _bare_symbol_code(symbol)
    return len(code) == 6 and code.isdigit() and code.startswith(_BSE_PREFIXES)


def is_etf_symbol(symbol: str) -> bool:
    code = _bare_symbol_code(symbol)
    return len(code) == 6 and code.isdigit() and code.startswith(_ETF_PREFIXES)


def is_t0_etf_symbol(symbol: str) -> bool:
    code = _bare_symbol_code(symbol)
    return len(code) == 6 and code.isdigit() and code in _T0_ETF_SYMBOLS


def symbol_board(symbol: str) -> str | None:
    if is_main_board_symbol(symbol):
        return "main"
    if is_chinext_symbol(symbol):
        return "chinext"
    if is_star_market_symbol(symbol):
        return "star"
    return None


def is_symbol_allowed(
    symbol: str, *, chinext_enabled: bool, star_market_enabled: bool
) -> bool:
    board = symbol_board(symbol)
    return bool(
        board == "main"
        or (board == "chinext" and chinext_enabled)
        or (board == "star" and star_market_enabled)
    )


def price_limit_filter_pct(
    symbol: str,
    trading_date: date | datetime | None = None,
    *,
    is_st: bool = False,
) -> float:
    """Conservative price-limit filter with historical board and ST rules."""
    observed = (
        _to_cn_naive(trading_date).date()
        if isinstance(trading_date, datetime)
        else trading_date
    )
    if is_bse_symbol(symbol):
        return 29.5
    if is_star_market_symbol(symbol):
        return 19.5
    code6 = _bare_symbol_code(symbol)
    if len(code6) == 6 and code6.isdigit() and code6.startswith(("588", "589")):
        return 19.5
    if is_chinext_symbol(symbol) and (observed is None or observed >= date(2020, 8, 24)):
        # 创业板注册制涨跌幅从 2020-08-24 起由 10% 调整为 20%。
        return 19.5
    if (
        is_st
        and not is_etf_symbol(symbol)
        and (observed is None or observed < date(2026, 7, 6))
    ):
        return 4.7
    return 9.7


def minimum_buy_quantity(symbol: str) -> int:
    """Minimum paper buy declaration size; STAR starts at 200 shares."""
    return 200 if is_star_market_symbol(symbol) else 100


def _diff_rows(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    if isinstance(value, dict):
        return [item for item in value.values() if isinstance(item, dict)]
    return []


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


def _snapshots_conflict(a: EquitySnapshot, b: EquitySnapshot) -> bool:
    """Detect conflicting duplicate universe rows for the same symbol across/within pages (N51)."""
    if a.name.strip().upper() != b.name.strip().upper():
        return True
    if abs(a.price - b.price) > max(1e-4, max(abs(a.price), abs(b.price)) * 1e-4):
        return True
    if abs(a.market_cap - b.market_cap) > max(1.0, max(abs(a.market_cap), abs(b.market_cap)) * 1e-4):
        return True
    if abs(a.float_market_cap - b.float_market_cap) > max(
        1.0, max(abs(a.float_market_cap), abs(b.float_market_cap)) * 1e-4
    ):
        return True
    if abs(a.volume - b.volume) > max(1e-4, max(abs(a.volume), abs(b.volume)) * 1e-4):
        return True
    if abs(a.amount - b.amount) > max(1.0, max(abs(a.amount), abs(b.amount)) * 1e-4):
        return True
    return False


def _expected_market_for_code(code6: str) -> int:
    if is_bse_symbol(code6) or code6.startswith("899"):
        return 0
    return 1 if code6.startswith(("5", "6", "9")) else 0


def _strict_cache_float(value: Any, *, allow_negative: bool = False) -> tuple[bool, float]:
    if isinstance(value, bool) or value is None:
        return False, 0.0
    try:
        val = float(value)
    except (TypeError, ValueError, OverflowError):
        return False, 0.0
    if not math.isfinite(val):
        return False, 0.0
    if not allow_negative and val < 0.0:
        return False, 0.0
    return True, val


def _strict_snapshot_number(value: Any, *, allow_negative: bool = False) -> tuple[bool, float]:
    """R31-A10: Strict parser for EastMoney universe rows (sentinels -> 0.0; reject bool/NaN/negative/garbage)."""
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
    if not allow_negative and val < 0.0:
        return False, 0.0
    return True, val


def _parse_snapshot(row: dict[str, Any]) -> EquitySnapshot | None:
    if not isinstance(row, dict):
        return None
    raw_f12 = row.get("f12")
    if not isinstance(raw_f12, str):
        return None
    symbol = raw_f12.strip()
    if not re.fullmatch(r"[0-9]{6}", symbol):
        return None
    # R31-A10: Require exchange market ID `f13` on ambiguous 000xxx/399xxx/899xxx codes
    # (and validate whenever present) so SH index `000510` cannot masquerade as SZ stock `000510`!
    if "f13" in row or symbol.startswith(("000", "399", "899")):
        raw_f13 = row.get("f13")
        if isinstance(raw_f13, bool) or raw_f13 is None:
            return None
        if isinstance(raw_f13, int):
            mkt_id = raw_f13 if raw_f13 in (0, 1) else None
        elif isinstance(raw_f13, str) and raw_f13.strip() in ("0", "1"):
            mkt_id = int(raw_f13.strip())
        else:
            mkt_id = None
        if mkt_id is None or mkt_id != _expected_market_for_code(symbol):
            return None
    ok_p, px = _strict_snapshot_number(row.get("f2"), allow_negative=False)
    ok_c, pct = _strict_snapshot_number(row.get("f3"), allow_negative=True)
    ok_v, vol = _strict_snapshot_number(row.get("f5"), allow_negative=False)
    ok_a, amt = _strict_snapshot_number(row.get("f6"), allow_negative=False)
    ok_m, mc = _strict_snapshot_number(row.get("f20"), allow_negative=False)
    ok_f, fmc = _strict_snapshot_number(row.get("f21"), allow_negative=False)
    if not (ok_p and ok_c and ok_v and ok_a and ok_m and ok_f):
        return None
    raw_f14 = row.get("f14")
    name = str(raw_f14).strip() if isinstance(raw_f14, str) else ""
    return EquitySnapshot(
        symbol=symbol,
        name=name,
        price=px,
        pct_change=pct,
        volume=vol,
        amount=amt,
        market_cap=mc,
        float_market_cap=fmc,
    )


def _is_dead_placeholder(item: EquitySnapshot) -> bool:
    """True for unquoted delisted/merged placeholder rows with zero quote and zero market cap."""
    return (
        item.price <= 0
        and item.volume <= 0
        and item.amount <= 0
        and item.market_cap <= 0
        and item.float_market_cap <= 0
    )


def _validate_and_collect_eastmoney_pages(
    page_payloads: dict[int, dict[str, Any]],
    *,
    total: int,
    page_size: int,
    expected_pages: int,
    min_supported: int,
    include_chinext: bool,
    include_star_market: bool,
) -> tuple[tuple[EquitySnapshot, ...], dict[str, Any]]:
    """Deterministically collect and validate paginated universe pages (N50 + N51 + R14-B1)."""
    seen_all: dict[str, EquitySnapshot] = {}
    duplicate_symbols: list[str] = []
    conflicting_symbols: list[str] = []
    malformed_rows = 0

    for page_no in range(1, expected_pages + 1):
        payload = page_payloads.get(page_no)
        if not isinstance(payload, dict):
            raise DataError(f"股票池缺失第 {page_no}/{expected_pages} 页，拒绝写入缓存")
        page_data = payload.get("data") or {}
        raw_page_total = page_data.get("total")
        if raw_page_total is not None:
            if isinstance(raw_page_total, bool):
                raise DataError(f"股票池第 {page_no}/{expected_pages} 页总数无效，拒绝写入缓存")
            try:
                page_total = int(raw_page_total)
            except (TypeError, ValueError) as exc:
                raise DataError(f"股票池第 {page_no}/{expected_pages} 页总数无效") from exc
            if page_total != total:
                raise DataError(
                    f"股票池分页总数不一致（第 {page_no} 页 {page_total} vs 首页 {total}），拒绝写入缓存"
                )
        rows_p = _diff_rows(page_data.get("diff"))
        if not rows_p:
            raise DataError(f"股票池第 {page_no}/{expected_pages} 页为空，拒绝写入缓存")
        expected_len = (
            page_size if page_no < expected_pages else (total - (expected_pages - 1) * page_size)
        )
        if len(rows_p) < expected_len:
            raise DataError(
                f"股票池第 {page_no}/{expected_pages} 页行数不足（{len(rows_p)}/{expected_len}），拒绝写入缓存"
            )
        page_supported_non_tui = 0
        page_active = 0
        page_pos_mc = 0
        page_pos_fmc = 0
        for row in rows_p:
            item = _parse_snapshot(row)
            if item is None:
                malformed_rows += 1
                continue
            if item.symbol in seen_all:
                if item.symbol not in duplicate_symbols:
                    duplicate_symbols.append(item.symbol)
                if _snapshots_conflict(seen_all[item.symbol], item):
                    if item.symbol not in conflicting_symbols:
                        conflicting_symbols.append(item.symbol)
            else:
                seen_all[item.symbol] = item
            if item.symbol.startswith(_SUPPORTED_PREFIXES) and "退" not in item.name:
                page_supported_non_tui += 1
                if not _is_dead_placeholder(item):
                    page_active += 1
                    if item.market_cap > 0:
                        page_pos_mc += 1
                    if item.float_market_cap > 0:
                        page_pos_fmc += 1
        if page_supported_non_tui >= 10 and (page_pos_mc <= 0 or page_pos_fmc <= 0):
            raise DataError(
                f"股票池第 {page_no}/{expected_pages} 页有效市值缺失"
                f"（总市值 {page_pos_mc}/{page_supported_non_tui}，"
                f"流通市值 {page_pos_fmc}/{page_supported_non_tui}），拒绝写入缓存"
            )
        if page_active >= 10:
            if page_pos_mc < page_active * 0.90 or page_pos_fmc < page_active * 0.90:
                raise DataError(
                    f"股票池第 {page_no}/{expected_pages} 页有效市值缺失"
                    f"（总市值 {page_pos_mc}/{page_active}，流通市值 {page_pos_fmc}/{page_active}），拒绝写入缓存"
                )

    if conflicting_symbols:
        sample = ",".join(sorted(conflicting_symbols)[:5])
        raise DataError(
            f"股票池存在冲突重复记录（{len(conflicting_symbols)}只，如 {sample}），拒绝写入缓存"
        )
    if duplicate_symbols or len(seen_all) < total or malformed_rows > 0:
        raise DataError(
            f"股票池分页不完整（唯一代码 {len(seen_all)}/{total}，重复 {len(duplicate_symbols)}，"
            f"异常行 {malformed_rows}），拒绝写入缓存"
        )

    found = {
        sym: item for sym, item in seen_all.items() if sym.startswith(_SUPPORTED_PREFIXES)
    }
    if len(found) < min_supported:
        raise DataError(
            f"股票池受支持代码数不足（{len(found)}/{min_supported}），拒绝写入缓存"
        )
    if include_chinext and sum(1 for sym in found if is_chinext_symbol(sym)) < 500:
        raise DataError("股票池创业板覆盖不足，拒绝写入缓存")
    if include_star_market and sum(1 for sym in found if is_star_market_symbol(sym)) < 200:
        raise DataError("股票池科创板覆盖不足，拒绝写入缓存")

    active_items = [
        item
        for item in found.values()
        if "退" not in item.name and not _is_dead_placeholder(item)
    ]
    if not active_items:
        raise DataError("沪深A股股票池实时响应为空")
    pos_mc = sum(1 for item in active_items if item.market_cap > 0)
    pos_fmc = sum(1 for item in active_items if item.float_market_cap > 0)
    if (
        pos_mc < min_supported
        or pos_fmc < min_supported
        or pos_mc < len(active_items) * 0.99
        or pos_fmc < len(active_items) * 0.99
    ):
        raise DataError(
            f"股票池有效市值覆盖不足（总市值 {pos_mc}/{len(active_items)}，"
            f"流通市值 {pos_fmc}/{len(active_items)}，最低要求 {min_supported}），拒绝写入缓存"
        )
    ordered = tuple(found[key] for key in sorted(found))
    return ordered, {
        "complete": True,
        "upstream_total": total,
        "expected_pages": expected_pages,
        "unique_raw": len(seen_all),
        "supported": len(ordered),
        "positive_mcap": pos_mc,
        "positive_float_mcap": pos_fmc,
    }
