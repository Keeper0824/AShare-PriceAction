from __future__ import annotations

import math
import json
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

try:
    from curl_cffi import requests as _http  # type: ignore[import-not-found]

    _CURL_CFFI = True
except ImportError:  # pragma: no cover - depends on local environment
    import requests as _http

    _CURL_CFFI = False

from .data import DataError

_HOSTS = (
    "push2delay.eastmoney.com",
    "push2.eastmoney.com",
    "82.push2.eastmoney.com",
    "7.push2.eastmoney.com",
)
_MAIN_BOARD_PREFIXES = ("600", "601", "603", "605", "000", "001", "002", "003")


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

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "name": self.name,
            "price": self.price,
            "pct_change": self.pct_change,
            "volume": self.volume,
            "amount": self.amount,
            "market_cap": self.market_cap,
            "float_market_cap": self.float_market_cap,
        }


class EastMoneyUniverseProvider:
    """Fetch a stable, code-sorted Shanghai/Shenzhen main-board snapshot."""

    def __init__(
        self,
        *,
        timeout: float = 15.0,
        attempts: int = 3,
        page_size: int = 100,
        page_workers: int = 6,
        cache_path: str | Path = "cache/main_board_universe.json",
        cache_hours: float = 18.0,
    ) -> None:
        self.timeout = timeout
        self.attempts = attempts
        self.page_size = min(100, max(20, int(page_size)))
        self.page_workers = max(1, min(12, int(page_workers)))
        self.cache_path = Path(cache_path)
        self.cache_hours = max(0.0, float(cache_hours))
        self.last_source = "none"
        self.last_warning: str | None = None

    def fetch_main_board(
        self,
        *,
        exclude_st: bool = True,
        exclude_new: bool = True,
        min_amount: float = 0.0,
    ) -> tuple[EquitySnapshot, ...]:
        self.last_warning = None
        cached, fresh = self._read_cache()
        if fresh:
            self.last_source = "cache"
            all_items = cached
        else:
            try:
                all_items = self._fetch_live()
                self._write_cache(all_items)
                self.last_source = "live"
            except Exception as exc:
                if not cached:
                    raise
                all_items = cached
                self.last_source = "stale_cache"
                self.last_warning = f"股票池刷新失败，暂用过期缓存：{exc}"

        found: dict[str, EquitySnapshot] = {}
        for item in all_items:
            upper_name = item.name.upper().replace(" ", "")
            if exclude_st and "ST" in upper_name:
                continue
            if exclude_new and (upper_name.startswith("N") or upper_name.startswith("C")):
                continue
            # Before the opening auction EastMoney can return a structurally
            # complete universe whose price/volume/amount fields are all zero.
            # Such a row is still a valid security.  Only discard an unquoted
            # row when it also lacks both market-cap fields (a stale/delisted
            # placeholder); daily-bar liquidity is checked by MarketWideScanner.
            no_quote = item.price <= 0 and item.volume <= 0 and item.amount <= 0
            no_market_identity = item.market_cap <= 0 and item.float_market_cap <= 0
            if "退" in item.name or (no_quote and no_market_identity):
                continue
            if item.amount < min_amount:
                continue
            found[item.symbol] = item
        if not found:
            raise DataError("未获取到符合过滤条件的沪深主板股票")
        return tuple(found[key] for key in sorted(found))

    def _fetch_live(self) -> tuple[EquitySnapshot, ...]:
        first = self._page(1)
        data = first.get("data") or {}
        total = int(data.get("total") or 0)
        rows = list(_diff_rows(data.get("diff")))
        pages = range(2, max(1, math.ceil(total / self.page_size)) + 1)
        with ThreadPoolExecutor(max_workers=self.page_workers, thread_name_prefix="pa-universe") as pool:
            futures = {pool.submit(self._page, page): page for page in pages}
            for future in as_completed(futures):
                page = futures[future]
                try:
                    payload = future.result()
                except Exception as exc:  # noqa: BLE001
                    raise DataError(f"主板股票池第 {page} 页刷新失败：{exc}") from exc
                rows.extend(_diff_rows((payload.get("data") or {}).get("diff")))
        found: dict[str, EquitySnapshot] = {}
        for row in rows:
            item = _parse_snapshot(row)
            if item is not None and is_main_board_symbol(item.symbol):
                found[item.symbol] = item
        if not found:
            raise DataError("沪深主板股票池实时响应为空")
        return tuple(found[key] for key in sorted(found))

    def _read_cache(self) -> tuple[tuple[EquitySnapshot, ...], bool]:
        if not self.cache_path.exists():
            return (), False
        try:
            raw = json.loads(self.cache_path.read_text(encoding="utf-8"))
            fetched_at = datetime.fromisoformat(str(raw["fetched_at"]))
            items = tuple(EquitySnapshot(**item) for item in raw.get("items") or ())
            fresh = datetime.now() - fetched_at <= timedelta(hours=self.cache_hours)
            return items, fresh
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
            return (), False

    def _write_cache(self, items: tuple[EquitySnapshot, ...]) -> None:
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "fetched_at": datetime.now().isoformat(timespec="seconds"),
            "items": [item.to_dict() for item in items],
        }
        self.cache_path.write_text(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8"
        )

    def _page(self, page: int) -> dict[str, Any]:
        params = {
            "pn": str(page),
            "pz": str(self.page_size),
            "po": "1",
            "np": "1",
            "fltt": "2",
            "invt": "2",
            "fid": "f12",
            "fs": "m:1+t:2,m:0+t:6",
            "fields": "f12,f14,f2,f3,f5,f6,f20,f21",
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


def is_main_board_symbol(symbol: str) -> bool:
    return len(symbol) == 6 and symbol.isdigit() and symbol.startswith(_MAIN_BOARD_PREFIXES)


def _diff_rows(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    if isinstance(value, dict):
        return [item for item in value.values() if isinstance(item, dict)]
    return []


def _number(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _parse_snapshot(row: dict[str, Any]) -> EquitySnapshot | None:
    symbol = str(row.get("f12") or "").strip()
    name = str(row.get("f14") or symbol).strip()
    if not symbol:
        return None
    return EquitySnapshot(
        symbol=symbol,
        name=name,
        price=_number(row.get("f2")),
        pct_change=_number(row.get("f3")),
        volume=_number(row.get("f5")),
        amount=_number(row.get("f6")),
        market_cap=_number(row.get("f20")),
        float_market_cap=_number(row.get("f21")),
    )
