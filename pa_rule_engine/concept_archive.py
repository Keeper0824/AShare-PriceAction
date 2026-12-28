"""Zero-invasion daily post-close archive of real A-share concept boards, industry boards, and ZT pool.

Saves one compact JSON snapshot per trading day under `data/concept_archive/YYYY-MM-DD.json`
to build a strictly zero-lookahead historical dataset for future real-theme resonance upgrades.
Best-effort only: network hiccups never throw into the trading/scan pipeline.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any
from urllib.parse import urlsplit, urlunsplit
import urllib.request


_EM_HEADERS = {"User-Agent": "Mozilla/5.0"}
_CN_TZ = timezone(timedelta(hours=8))
_EM_PRIMARY_HOST = "push2.eastmoney.com"
_EM_FALLBACK_HOST = "push2delay.eastmoney.com"
_EM_PAGE_SIZE = 100
_EM_MAX_PAGES = 50
_EM_CONCEPT_URL = (
    "https://push2.eastmoney.com/api/qt/clist/get?"
    "pn=1&pz=100&po=1&np=1&fltt=2&invt=2&fid=f3&fs=m:90+t:3"
    "&fields=f12,f14,f2,f3,f8,f104,f105,f128,f140,f136"
)
_EM_INDUSTRY_URL = (
    "https://push2.eastmoney.com/api/qt/clist/get?"
    "pn=1&pz=100&po=1&np=1&fltt=2&invt=2&fid=f3&fs=m:90+t:2"
    "&fields=f12,f14,f2,f3,f8,f104,f105,f128,f140,f136"
)


def _fetch_json(url: str, *, timeout: float = 10.0) -> dict[str, Any]:
    req = urllib.request.Request(url, headers=_EM_HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _with_page_params(url: str, *, page: int, page_size: int) -> str:
    out = url
    if re.search(r"([?&])pn=\d+", out):
        out = re.sub(r"([?&])pn=\d+", rf"\g<1>pn={page}", out, count=1)
    else:
        out = f"{out}{'&' if '?' in out else '?'}pn={page}"
    if re.search(r"([?&])pz=\d+", out):
        out = re.sub(r"([?&])pz=\d+", rf"\g<1>pz={page_size}", out, count=1)
    else:
        out = f"{out}{'&' if '?' in out else '?'}pz={page_size}"
    return out


def _candidate_em_urls(page_url: str) -> list[str]:
    urls = [page_url]
    parsed = urlsplit(page_url)
    host = (parsed.hostname or "").lower()
    if host == _EM_PRIMARY_HOST:
        alt_netloc = parsed.netloc.replace(parsed.hostname, _EM_FALLBACK_HOST, 1)
        urls.append(urlunsplit((parsed.scheme, alt_netloc, parsed.path, parsed.query, parsed.fragment)))
    elif host == _EM_FALLBACK_HOST:
        alt_netloc = parsed.netloc.replace(parsed.hostname, _EM_PRIMARY_HOST, 1)
        urls.append(urlunsplit((parsed.scheme, alt_netloc, parsed.path, parsed.query, parsed.fragment)))
    return urls


def _fetch_em_page(
    page_url: str,
    *,
    timeout: float = 10.0,
    retries: int = 2,
    retry_delay: float = 0.2,
) -> dict[str, Any]:
    candidates = _candidate_em_urls(page_url)
    last_exc: Exception | None = None
    attempts = max(1, int(retries))
    for attempt in range(attempts):
        for cand_url in candidates:
            try:
                payload = _fetch_json(cand_url, timeout=timeout)
                if isinstance(payload, dict):
                    return payload
                raise ValueError(f"Unexpected EastMoney board payload type: {type(payload).__name__}")
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
        if attempt + 1 < attempts and retry_delay > 0:
            time.sleep(retry_delay)
    assert last_exc is not None
    raise last_exc


def _sanitize_json_value(val: Any) -> Any:
    if val is None or isinstance(val, bool):
        return val
    if isinstance(val, int):
        return int(val)
    if isinstance(val, float):
        return val if math.isfinite(val) else None
    if isinstance(val, str):
        return val
    if isinstance(val, dict):
        return {str(k): _sanitize_json_value(v) for k, v in val.items()}
    if isinstance(val, (list, tuple)):
        return [_sanitize_json_value(v) for v in val]
    if type(val).__name__ in ("NaTType", "NAType"):
        return None
    item_fn = getattr(val, "item", None)
    if callable(item_fn):
        try:
            return _sanitize_json_value(item_fn())
        except Exception:  # noqa: BLE001
            pass
    iso_fn = getattr(val, "isoformat", None)
    if callable(iso_fn):
        try:
            return str(iso_fn())
        except Exception:  # noqa: BLE001
            return None
    try:
        if val != val:  # NaN check for custom numeric scalars
            return None
    except Exception:  # noqa: BLE001
        pass
    return str(val)


def _safe_str(val: Any) -> str:
    sanitized = _sanitize_json_value(val)
    return "" if sanitized is None else str(sanitized)


def _parse_em_board_rows(diff: Any) -> list[dict[str, Any]]:
    items = list(diff.values()) if isinstance(diff, dict) else (diff if isinstance(diff, list) else [])
    rows: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        rows.append(
            {
                "code": _safe_str(item.get("f12")),
                "name": _safe_str(item.get("f14")),
                "price": _sanitize_json_value(item.get("f2")),
                "pct_change": _sanitize_json_value(item.get("f3")),
                "turnover_pct": _sanitize_json_value(item.get("f8")),
                "up_count": _sanitize_json_value(item.get("f104")),
                "down_count": _sanitize_json_value(item.get("f105")),
                "leader_name": _safe_str(item.get("f128")),
                "leader_code": _safe_str(item.get("f140")),
                "leader_pct": _sanitize_json_value(item.get("f136")),
            }
        )
    return rows


def _fetch_em_boards(
    url: str,
    *,
    timeout: float = 10.0,
    page_size: int = _EM_PAGE_SIZE,
    max_pages: int = _EM_MAX_PAGES,
    retries: int = 2,
    retry_delay: float = 0.2,
) -> list[dict[str, Any]]:
    pz = max(1, min(100, int(page_size)))
    cap_pages = max(1, int(max_pages))
    rows: list[dict[str, Any]] = []
    seen_codes: set[str] = set()

    def _extend_unique(page_rows: list[dict[str, Any]]) -> None:
        for row in page_rows:
            code = row.get("code") or ""
            if code:
                if code in seen_codes:
                    continue
                seen_codes.add(code)
            rows.append(row)

    first_url = _with_page_params(url, page=1, page_size=pz)
    first_payload = _fetch_em_page(first_url, timeout=timeout, retries=retries, retry_delay=retry_delay)
    raw_first_data = first_payload.get("data")
    if not isinstance(raw_first_data, dict):
        raise RuntimeError(
            f"Unexpected EastMoney board data payload on page 1: {type(raw_first_data).__name__}"
        )
    first_data = raw_first_data

    raw_total = first_data.get("total")
    total: int | None = None
    if raw_total is not None and not isinstance(raw_total, bool):
        try:
            total_f = float(raw_total)
            if math.isfinite(total_f):
                total = max(0, int(total_f))
        except (TypeError, ValueError, OverflowError):
            total = None

    first_rows = _parse_em_board_rows(first_data.get("diff"))
    if not first_rows:
        if total is not None and total > 0:
            raise RuntimeError(
                f"Incomplete EastMoney board pagination: page 1 returned 0 rows (expected {total})"
            )
        return []
    _extend_unique(first_rows)

    if total is not None:
        if len(first_rows) >= total:
            return rows
        step = len(first_rows) if 0 < len(first_rows) < pz else pz
        target_pages = min(cap_pages, math.ceil(total / step))
    else:
        if len(first_rows) < pz:
            return rows
        target_pages = cap_pages

    for page_no in range(2, target_pages + 1):
        page_url = _with_page_params(url, page=page_no, page_size=pz)
        payload = _fetch_em_page(page_url, timeout=timeout, retries=retries, retry_delay=retry_delay)
        raw_data = payload.get("data")
        if not isinstance(raw_data, dict):
            raise RuntimeError(
                f"Unexpected EastMoney board data payload on page {page_no}: {type(raw_data).__name__}"
            )
        page_rows = _parse_em_board_rows(raw_data.get("diff"))
        if not page_rows:
            if total is not None and total > 0 and len(rows) < total:
                raise RuntimeError(
                    f"Incomplete EastMoney board pagination: page {page_no} returned empty diff ({len(rows)}/{total})"
                )
            break
        _extend_unique(page_rows)
        if total is not None and len(rows) >= total:
            break
        if total is None and len(page_rows) < pz:
            break
    return rows


def _fetch_zt_pool(day_iso: str) -> list[dict[str, Any]]:
    import akshare as ak  # lazy import

    ymd = day_iso.replace("-", "")
    df = ak.stock_zt_pool_em(date=ymd)
    if df is None or getattr(df, "empty", True):
        return []
    rows: list[dict[str, Any]] = []
    for _, r in df.iterrows():
        rows.append(
            {
                "symbol": _safe_str(r.get("代码")).zfill(6),
                "name": _safe_str(r.get("名称")),
                "pct_change": _sanitize_json_value(r.get("涨跌幅")),
                "close": _sanitize_json_value(r.get("最新价")),
                "amount": _sanitize_json_value(r.get("成交额")),
                "float_cap": _sanitize_json_value(r.get("流通市值")),
                "total_cap": _sanitize_json_value(r.get("总市值")),
                "turnover_pct": _sanitize_json_value(r.get("换手率")),
                "seal_amount": _sanitize_json_value(r.get("封板资金")),
                "first_seal_time": _safe_str(r.get("首次封板时间")),
                "last_seal_time": _safe_str(r.get("最后封板时间")),
                "break_count": _sanitize_json_value(r.get("炸板次数")),
                "streak": _sanitize_json_value(r.get("连板数")),
                "industry": _safe_str(r.get("所属行业")),
            }
        )
    return rows


def _atomic_write_json(target: Path, payload: dict[str, Any]) -> None:
    sanitized_payload = _sanitize_json_value(payload)
    text = json.dumps(sanitized_payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    tmp_fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        last_perm_err: PermissionError | None = None
        for attempt in range(5):
            try:
                os.replace(tmp_path, target)
                last_perm_err = None
                break
            except PermissionError as exc:
                last_perm_err = exc
                if attempt < 4:
                    time.sleep(0.01 * (2**attempt))
        if last_perm_err is not None:
            raise last_perm_err
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def archive_daily_concepts(
    day_iso: str,
    *,
    archive_dir: Path | str,
    overwrite: bool = False,
    today_iso: str | None = None,
) -> dict[str, Any]:
    """Capture and save daily concept boards, industry boards, and ZT pool to JSON."""
    out_dir = Path(archive_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"{day_iso}.json"
    eff_today_iso = today_iso or datetime.now(_CN_TZ).date().isoformat()
    is_today = day_iso == eff_today_iso

    existing: dict[str, Any] | None = None
    if target.exists() and not overwrite:
        try:
            parsed = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                existing = parsed
        except Exception:  # noqa: BLE001
            existing = None

    concepts: list[dict[str, Any]] = []
    industries: list[dict[str, Any]] = []
    zt_pool: list[dict[str, Any]] = []
    errors: list[str] = []

    if existing is not None:
        concepts = list(existing.get("concepts") or []) if isinstance(existing.get("concepts"), list) else []
        industries = (
            list(existing.get("industries") or []) if isinstance(existing.get("industries"), list) else []
        )
        zt_pool = list(existing.get("zt_pool") or []) if isinstance(existing.get("zt_pool"), list) else []
        raw_prev_errors = existing.get("errors")
        prev_errors = [str(e) for e in raw_prev_errors] if isinstance(raw_prev_errors, list) else []
        concepts_err = any(e.startswith("concepts:") for e in prev_errors)
        industries_err = any(e.startswith("industries:") for e in prev_errors)
        zt_err = any(e.startswith("zt_pool:") for e in prev_errors)
        # Live-only EastMoney concept/industry endpoints reflect today's board state, so only
        # retry missing/errored concept/industry sections on today's archive; for past dates,
        # never overwrite boards with today's live snapshot (only retry historical `zt_pool`).
        fetch_concepts = is_today and (not concepts or concepts_err)
        fetch_industries = is_today and (not industries or industries_err)
        fetch_zt = zt_err

        if not (fetch_concepts or fetch_industries or fetch_zt):
            return {"ok": True, "skipped": True, "path": str(target), "trading_date": day_iso}

        preserved_errors = [
            e
            for e in prev_errors
            if not (
                (fetch_concepts and e.startswith("concepts:"))
                or (fetch_industries and e.startswith("industries:"))
                or (fetch_zt and e.startswith("zt_pool:"))
            )
        ]
        errors.extend(preserved_errors)
    else:
        fetch_concepts = is_today
        fetch_industries = is_today
        fetch_zt = True

    if fetch_concepts:
        try:
            concepts = _fetch_em_boards(_EM_CONCEPT_URL)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"concepts: {exc}")

    if fetch_industries:
        try:
            industries = _fetch_em_boards(_EM_INDUSTRY_URL)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"industries: {exc}")

    if fetch_zt:
        try:
            zt_pool = _fetch_zt_pool(day_iso)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"zt_pool: {exc}")

    if not concepts and not industries and not zt_pool:
        return {
            "ok": False,
            "trading_date": day_iso,
            "path": str(target),
            "errors": errors,
        }

    payload = {
        "schema": "pa-concept-archive-v1",
        "trading_date": day_iso,
        "captured_at": datetime.now(_CN_TZ).replace(tzinfo=None).isoformat(timespec="seconds"),
        "counts": {
            "concepts": len(concepts),
            "industries": len(industries),
            "zt_pool": len(zt_pool),
        },
        "errors": errors,
        "concepts": concepts,
        "industries": industries,
        "zt_pool": zt_pool,
    }
    _atomic_write_json(target, payload)
    return {
        "ok": True,
        "skipped": False,
        "trading_date": day_iso,
        "path": str(target),
        "counts": payload["counts"],
        "errors": errors,
    }
