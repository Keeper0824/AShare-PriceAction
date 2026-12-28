"""Automatic ex-dividend, receivable-cash & bonus-share sync for live stock & ETF holdings.

Data sources (zero API key, strict Fail-Closed):
  - Stocks:
      1. Primary: Akshare Eastmoney `stock_fhps_detail_em(symbol)` (~0.8s/symbol)
      2. Fallback: Baostock `query_dividend_data(code, year, yearType='operate')` (~3s)
  - ETFs (e.g. `511010` 国债ETF, `518880` 黄金ETF):
      Eastmoney Fund F10 dividend table `https://fundf10.eastmoney.com/fhsp_{symbol}.html` (~0.2s)

Safety invariants:
  - Handles BOTH held stocks AND held ETFs (including `511010` quarterly cash distributions).
  - Applies ONLY when `opened_date < ex_date <= trading_date` (strict A-share / ETF registration rule).
  - Cash dividends with `pay_date > trading_date` are booked as PENDING receivables (counted in equity,
    NOT spendable cash) and automatically settled into spendable cash on `pay_date` even if sold in between.
  - Bonus/split shares with `bonus_tradable_date > trading_date` are locked until listing date.
  - Strictly Fail-Closed: if ALL data sources fail, raises `CorporateActionFetchError` so the caller
    does NOT mark today's check as completed and automatically retries.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
import json
import math
import numbers
import re
import sys
import threading
from typing import Any, Callable, Iterable, Mapping
import urllib.parse
import urllib.request

from .data import _CN_TZ, normalize_symbol
from .realtime import is_cn_trading_day, prev_cn_trading_day
from .universe import _BSE_PREFIXES, is_etf_symbol


class CorporateActionFetchError(RuntimeError):
    """Raised when all upstream corporate-action data sources fail for a symbol."""


class CorporateActionConflictError(CorporateActionFetchError):
    """Raised when an upstream corporate-action table contains internally conflicting rows."""


class _SymbolMismatchConflictError(CorporateActionConflictError):
    """Raised when an upstream response explicitly identifies a different security code (N31)."""


@dataclass(frozen=True)
class CorporateAction:
    symbol: str
    ex_date: date
    pay_date: date | None
    cash_per_share: float              # CNY per share/unit (gross before tax)
    split_per_share: float             # Bonus + reserve-to-stock shares per share (10送5 -> 0.5)
    record_date: date | None = None
    bonus_tradable_date: date | None = None
    description: str = ""
    source: str = ""
    pay_date_estimated: bool = False
    bonus_tradable_date_estimated: bool = False
    cross_source_conflict: str = ""

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["ex_date"] = self.ex_date.isoformat()
        d["pay_date"] = self.pay_date.isoformat() if self.pay_date else None
        d["record_date"] = self.record_date.isoformat() if self.record_date else None
        d["bonus_tradable_date"] = (
            self.bonus_tradable_date.isoformat() if self.bonus_tradable_date else None
        )
        if not self.cross_source_conflict:
            d.pop("cross_source_conflict", None)
        return d


_MISSING_TEXT_TOKENS = frozenset({"nan", "nat", "none", "-", "--", "null", "<na>"})
_DATE_PLACEHOLDER_TEXT = frozenset({"暂无", "待定", "未公布", "未实施", "不分配", "无"})
_SYMBOL_COLUMN_NAMES = frozenset(
    {
        "code",
        "symbol",
        "ts_code",
        "secucode",
        "security_code",
        "stock_code",
        "fund_code",
        "ticker",
        "代码",
        "股票代码",
        "证券代码",
        "基金代码",
    }
)
_AK_CASH_COLS = ("现金分红-现金分红比例", "每10股派息", "每10股派现", "派息")
_AK_SPLIT_TOTAL_COLS = ("送转股份-送转总比例", "每10股送转", "送转总比例")
_AK_SPLIT_BONUS_COLS = ("送转股份-送股比例", "每10股送股", "送股比例", "送股")
_AK_SPLIT_TRANSFER_COLS = (
    "送转股份-转股比例",
    "送转股份-转增比例",
    "每10股转增",
    "转股比例",
    "转增比例",
    "转增",
)


def _is_missing_cell(raw: Any) -> bool:
    if raw is None:
        return True
    if type(raw).__name__ in {"NaTType", "NAType"}:
        return True
    if isinstance(raw, float):
        return math.isnan(raw)
    if isinstance(raw, (int, bool)):
        return False
    text = str(raw).strip()
    return (not text) or (text.lower() in _MISSING_TEXT_TOKENS)


def _parse_optional_nonneg_float(raw: Any) -> tuple[str, float | None]:
    """Classify a numeric cell as ('missing', None), ('valid', float>=0), or ('invalid', None)."""
    if _is_missing_cell(raw):
        return "missing", None
    if isinstance(raw, bool):
        return "invalid", None
    try:
        val = float(raw) if isinstance(raw, (int, float)) else float(str(raw).strip())
    except (TypeError, ValueError):
        return "invalid", None
    if not math.isfinite(val) or val < 0:
        return "invalid", None
    return "valid", val


def _parse_strict_nonneg_float(raw: Any) -> tuple[bool, float]:
    """Strictly parse a required finite non-negative float on typed CorporateAction fields.

    Rejects None, bool, NaN, +/-Inf, negative values, and unparseable inputs without coercing
    NaN/missing to 0.0.
    """
    if raw is None or isinstance(raw, bool):
        return False, 0.0
    if type(raw).__name__ in {"NaTType", "NAType"}:
        return False, 0.0
    try:
        if isinstance(raw, (int, float)):
            val = float(raw)
        elif isinstance(raw, numbers.Real):
            val = float(raw)
        else:
            text = str(raw).strip()
            if not text:
                return False, 0.0
            val = float(text)
    except (TypeError, ValueError, OverflowError):
        return False, 0.0
    if not math.isfinite(val) or val < 0.0:
        return False, 0.0
    return True, 0.0 if val == 0.0 else val


def _extract_code6_strict(raw: Any) -> str | None:
    """Extract normalized 6-digit security code.

    Returns:
      - `None` if `raw` is absent/empty/NaN/placeholder.
      - 6-digit string (e.g. '600025') if valid.
      - `""` if `raw` is non-empty unrecognized text (fails strict `!= expected_c6` check).
    """
    if _is_missing_cell(raw):
        return None
    if isinstance(raw, bool):
        return ""
    if isinstance(raw, int):
        return f"{raw:06d}" if 0 <= raw <= 999999 else ""
    if isinstance(raw, float):
        if math.isfinite(raw) and raw.is_integer() and 0 <= int(raw) <= 999999:
            return f"{int(raw):06d}"
        return ""
    text = str(raw).strip()
    if not text:
        return None
    m = re.match(r"^(?:sh|sz|bj)[._-]?(\d{6})$", text, re.I)
    if m:
        return m.group(1)
    m = re.match(r"^(\d{6})[._-]?(?:sh|sz|bj|of)$", text, re.I)
    if m:
        return m.group(1)
    if re.match(r"^\d{1,6}$", text):
        return text.zfill(6)
    return ""


def _check_row_symbol_identity(
    expected_c6: str,
    row_mapping: Any,
    *,
    source_label: str,
) -> None:
    """N31: Reject any upstream row whose explicit security-code column contradicts `expected_c6`."""
    items_fn = getattr(row_mapping, "items", None)
    if not callable(items_fn):
        return
    for k, v in items_fn():
        if str(k).strip().lower() in _SYMBOL_COLUMN_NAMES:
            row_c6 = _extract_code6_strict(v)
            if row_c6 is not None and row_c6 != expected_c6:
                raise _SymbolMismatchConflictError(
                    f"{expected_c6} {source_label}返回了错票数据"
                    f"(字段 {k}={v!r} -> {row_c6 or 'invalid'} != {expected_c6})"
                )


def _read_ak_nonneg_col(
    row: Any,
    keys: tuple[str, ...],
) -> tuple[bool, str, float | None]:
    """Read an Akshare numeric column across known aliases; reject conflicting or malformed values."""
    present = False
    found_val: float | None = None
    for k in keys:
        if k in row:
            present = True
            st, val = _parse_optional_nonneg_float(row.get(k))
            if st == "invalid":
                return True, "invalid", None
            if st == "valid":
                assert val is not None
                if found_val is not None and abs(found_val - val) > 1e-4:
                    return True, "invalid", None
                found_val = val
    if found_val is not None:
        return True, "valid", found_val
    return present, "missing", None


def _extract_etf_html_explicit_codes(html: str) -> set[str]:
    """N31: Extract explicit 6-digit fund identity codes from Eastmoney Fund F10 HTML markers."""
    codes: set[str] = set()
    if not html:
        return codes
    for m in re.finditer(r"<title[^>]*>(.*?)</title>", html, re.S | re.I):
        title_txt = re.sub(r"<[^>]+>", " ", m.group(1))
        for cm in re.finditer(r"(?<!\d)(\d{6})(?!\d)", title_txt):
            codes.add(cm.group(1))
    for m in re.finditer(r"<link\b[^>]*>", html, re.S | re.I):
        tag = m.group(0)
        if re.search(r"""\brel\s*=\s*['"]?canonical['"]?""", tag, re.I):
            href_m = re.search(r"""\bhref\s*=\s*['"]([^'"]+)['"]""", tag, re.I)
            if href_m:
                url_txt = href_m.group(1)
                for cm in re.finditer(r"(?:fhsp_|/)(\d{6})\.html\b|[?&]code=(\d{6})\b", url_txt, re.I):
                    codes.add(cm.group(1) or cm.group(2))
    for m in re.finditer(r"<meta\b[^>]*>", html, re.S | re.I):
        tag = m.group(0)
        if re.search(r"""\b(?:property|name)\s*=\s*['"]og:url['"]""", tag, re.I):
            cnt_m = re.search(r"""\bcontent\s*=\s*['"]([^'"]+)['"]""", tag, re.I)
            if cnt_m:
                for cm in re.finditer(r"(?:fhsp_|/)(\d{6})\.html\b|[?&]code=(\d{6})\b", cnt_m.group(1), re.I):
                    codes.add(cm.group(1) or cm.group(2))
        elif re.search(r"""\b(?:property|name)\s*=\s*['"]og:title['"]""", tag, re.I):
            cnt_m = re.search(r"""\bcontent\s*=\s*['"]([^'"]+)['"]""", tag, re.I)
            if cnt_m:
                for cm in re.finditer(r"(?<!\d)(\d{6})(?!\d)", cnt_m.group(1)):
                    codes.add(cm.group(1))
    for m in re.finditer(r"<h1[^>]*>(.*?)</h1>", html, re.S | re.I):
        h1_txt = re.sub(r"<[^>]+>", " ", m.group(1))
        for cm in re.finditer(r"(?<!\d)(\d{6})(?!\d)", h1_txt):
            codes.add(cm.group(1))
    for m in re.finditer(r"fundf10\.eastmoney\.com/fhsp_(\d{6})\.html\b", html, re.I):
        codes.add(m.group(1))
    for m in re.finditer(
        r"""\b(?:fS_code|fundCode|fundcode|bzdm|FCODE)\s*[:=]\s*['"](\d{6})['"]""",
        html,
        re.I,
    ):
        codes.add(m.group(1))
    visible_html = re.sub(r"<(?:script|style)\b[^>]*>.*?</(?:script|style)>", " ", html, flags=re.S | re.I)
    visible_txt = re.sub(r"<[^>]+>", " ", visible_html)
    for m in re.finditer(r"(?:基金代码|证券代码|股票代码|ETF代码)\s*[:：]?\s*(\d{6})(?!\d)", visible_txt):
        codes.add(m.group(1))
    return codes


def _detect_intra_table_conflicts(
    symbol: str,
    actions: Iterable[CorporateAction],
) -> list[str]:
    """C17: Order-independent detection of intra-table cross-row conflicts across distinct ex_dates.

    Flags:
      1. Distinct `ex_date`s sharing the exact same non-None `record_date`.
      2. Distinct `ex_date`s within ±10 calendar days sharing the exact same confirmed `pay_date`
         (for cash dividends) or confirmed `bonus_tradable_date` (for bonus/split rows).
    """
    c6 = _code6(symbol)
    ordered = sorted(actions, key=lambda a: a.ex_date)
    conflicts: list[str] = []
    seen_keys: set[tuple[str, str, str]] = set()
    n = len(ordered)
    for i in range(n):
        a = ordered[i]
        a_rec = _parse_date_any(getattr(a, "record_date", None))
        a_pay_est = bool(getattr(a, "pay_date_estimated", False))
        a_pay = None if a_pay_est else _parse_date_any(getattr(a, "pay_date", None))
        if a_pay is not None and a_pay < a.ex_date:
            a_pay = None
        a_bon_est = bool(getattr(a, "bonus_tradable_date_estimated", False))
        a_bon = None if a_bon_est else _parse_date_any(getattr(a, "bonus_tradable_date", None))
        if a_bon is not None and a_bon < a.ex_date:
            a_bon = None
        a_cash = float(getattr(a, "cash_per_share", 0.0) or 0.0)
        a_split = float(getattr(a, "split_per_share", 0.0) or 0.0)
        for j in range(i + 1, n):
            b = ordered[j]
            if a.ex_date == b.ex_date:
                continue
            b_rec = _parse_date_any(getattr(b, "record_date", None))
            if a_rec is not None and b_rec is not None and a_rec == b_rec:
                ckey = ("rec", a.ex_date.isoformat(), b.ex_date.isoformat())
                if ckey not in seen_keys:
                    seen_keys.add(ckey)
                    conflicts.append(
                        f"{c6}: 同登记日({a_rec.isoformat()})对应多个冲突除息日"
                        f"({a.ex_date.isoformat()} vs {b.ex_date.isoformat()})"
                    )
            day_gap = abs((b.ex_date - a.ex_date).days)
            if day_gap <= 10:
                b_pay_est = bool(getattr(b, "pay_date_estimated", False))
                b_pay = None if b_pay_est else _parse_date_any(getattr(b, "pay_date", None))
                if b_pay is not None and b_pay < b.ex_date:
                    b_pay = None
                b_bon_est = bool(getattr(b, "bonus_tradable_date_estimated", False))
                b_bon = None if b_bon_est else _parse_date_any(getattr(b, "bonus_tradable_date", None))
                if b_bon is not None and b_bon < b.ex_date:
                    b_bon = None
                b_cash = float(getattr(b, "cash_per_share", 0.0) or 0.0)
                b_split = float(getattr(b, "split_per_share", 0.0) or 0.0)
                if a_cash > 0 and b_cash > 0 and a_pay is not None and b_pay is not None and a_pay == b_pay:
                    ckey = ("pay", a.ex_date.isoformat(), b.ex_date.isoformat())
                    if ckey not in seen_keys:
                        seen_keys.add(ckey)
                        conflicts.append(
                            f"{c6}: 相邻除息日({a.ex_date.isoformat()} vs {b.ex_date.isoformat()})"
                            f"共享同一派息日({a_pay.isoformat()})，疑似改日或重复冲突"
                        )
                if a_split > 0 and b_split > 0 and a_bon is not None and b_bon is not None and a_bon == b_bon:
                    ckey = ("bon", a.ex_date.isoformat(), b.ex_date.isoformat())
                    if ckey not in seen_keys:
                        seen_keys.add(ckey)
                        conflicts.append(
                            f"{c6}: 相邻除息日({a.ex_date.isoformat()} vs {b.ex_date.isoformat()})"
                            f"共享同一红股上市日({a_bon.isoformat()})，疑似改日或重复冲突"
                        )
    return conflicts


def _can_merge_backup_dates(
    primary: CorporateAction,
    backup: CorporateAction,
) -> tuple[bool, str]:
    """N11: Only permit copying missing dates from backup onto primary when both sources strictly agree."""
    p_sym = _extract_code6_strict(primary.symbol)
    b_sym = _extract_code6_strict(backup.symbol)
    if not p_sym or p_sym != b_sym:
        return False, f"证券代码不一致({primary.symbol!r} vs {backup.symbol!r})"
    if primary.ex_date != backup.ex_date:
        return (
            False,
            f"除权除息日不一致({primary.ex_date.isoformat()} vs {backup.ex_date.isoformat()})",
        )
    if (
        primary.record_date is not None
        and backup.record_date is not None
        and primary.record_date != backup.record_date
    ):
        return (
            False,
            f"股权登记日不一致({primary.record_date.isoformat()} vs {backup.record_date.isoformat()})",
        )
    pc_ok, p_cash = _parse_strict_nonneg_float(getattr(primary, "cash_per_share", None))
    bc_ok, b_cash = _parse_strict_nonneg_float(getattr(backup, "cash_per_share", None))
    if not (pc_ok and bc_ok):
        return (
            False,
            f"每股派息非法(主源={getattr(primary, 'cash_per_share', None)!r} vs 备源={getattr(backup, 'cash_per_share', None)!r})",
        )
    if abs(p_cash - b_cash) > 1e-4:
        return (
            False,
            f"每股派息不一致(主源={p_cash:g} vs 备源={b_cash:g})",
        )
    ps_ok, p_split = _parse_strict_nonneg_float(getattr(primary, "split_per_share", None))
    bs_ok, b_split = _parse_strict_nonneg_float(getattr(backup, "split_per_share", None))
    if not (ps_ok and bs_ok):
        return (
            False,
            f"每股送转非法(主源={getattr(primary, 'split_per_share', None)!r} vs 备源={getattr(backup, 'split_per_share', None)!r})",
        )
    if abs(p_split - b_split) > 1e-4:
        return (
            False,
            f"每股送转不一致(主源={p_split:g} vs 备源={b_split:g})",
        )
    if (
        primary.pay_date is not None
        and backup.pay_date is not None
        and primary.pay_date != backup.pay_date
    ):
        return (
            False,
            f"派息日不一致(主源={primary.pay_date.isoformat()} vs 备源={backup.pay_date.isoformat()})",
        )
    if (
        primary.bonus_tradable_date is not None
        and backup.bonus_tradable_date is not None
        and primary.bonus_tradable_date != backup.bonus_tradable_date
    ):
        return (
            False,
            f"红股上市日不一致(主源={primary.bonus_tradable_date.isoformat()} vs 备源={backup.bonus_tradable_date.isoformat()})",
        )
    return True, ""


def _cn_trading_days_strictly_between(start_d: date, end_d: date) -> list[date]:
    """N58: Return all CN A-share trading days strictly between `start_d` and `end_d`."""
    if end_d <= start_d + timedelta(days=1):
        return []
    days: list[date] = []
    cur = start_d + timedelta(days=1)
    while cur < end_d:
        if is_cn_trading_day(cur):
            days.append(cur)
        cur += timedelta(days=1)
    return days


def _inspect_holdings_change_between_record_and_ex(
    broker: Any,
    sym: str,
    rec_d: date,
    ex_d: date,
) -> tuple[bool, str]:
    """N58: Inspect local trades, position opening, and snapshots strictly between `rec_d` and `ex_d`."""
    if not (hasattr(broker, "_lock") and hasattr(broker, "_connect")):
        return False, ""
    rec_iso = rec_d.isoformat()
    ex_iso = ex_d.isoformat()
    notes: list[str] = []
    try:
        with broker._lock, broker._connect() as conn:
            try:
                trade_rows = conn.execute(
                    "SELECT side, quantity, substr(traded_at, 1, 10) AS tday FROM trades "
                    "WHERE symbol=? AND substr(traded_at, 1, 10) > ? AND substr(traded_at, 1, 10) < ? "
                    "ORDER BY id ASC",
                    (sym, rec_iso, ex_iso),
                ).fetchall()
                if trade_rows:
                    summary_t = ", ".join(
                        f"{r['tday']} {r['side']} {int(r['quantity'])}" for r in trade_rows[:4]
                    )
                    notes.append(f"期间存在成交({summary_t})")
            except Exception:
                pass
            try:
                pos_row = conn.execute(
                    "SELECT quantity, substr(opened_at, 1, 10) AS oday FROM positions WHERE symbol=?",
                    (sym,),
                ).fetchone()
                if pos_row and pos_row["oday"]:
                    oday = str(pos_row["oday"])
                    if rec_iso < oday < ex_iso:
                        notes.append(f"持仓建仓日({oday})位于登记日与除息日之间")
            except Exception:
                pass
            try:
                rec_snap = conn.execute(
                    "SELECT snap_date, quantity FROM daily_holding_snapshots "
                    "WHERE symbol=? AND snap_date <= ? ORDER BY snap_date DESC LIMIT 1",
                    (sym, rec_iso),
                ).fetchone()
                mid_snaps = conn.execute(
                    "SELECT snap_date, quantity FROM daily_holding_snapshots "
                    "WHERE symbol=? AND snap_date > ? AND snap_date < ? ORDER BY snap_date ASC",
                    (sym, rec_iso, ex_iso),
                ).fetchall()
                if mid_snaps:
                    base_qty = int(rec_snap["quantity"]) if rec_snap is not None else 0
                    for ms in mid_snaps:
                        if int(ms["quantity"]) != base_qty:
                            notes.append(
                                f"持仓快照份额变化(登记日及前={base_qty} -> {ms['snap_date']}={int(ms['quantity'])})"
                            )
                            break
            except Exception:
                pass
    except Exception:
        return False, ""
    return bool(notes), "；".join(notes)


def _enqueue_broker_ca_retry_symbol(broker: Any, day_iso: str, sym: str) -> None:
    """Enqueue `sym` into `corp_action_retry_symbols:{day_iso}` (with retry version bump) for dashboard retry."""
    c6 = _code6(sym)
    if not c6:
        return
    if hasattr(broker, "enqueue_ca_retry_symbol") and callable(broker.enqueue_ca_retry_symbol):
        try:
            broker.enqueue_ca_retry_symbol(day_iso, c6)
            return
        except Exception:
            pass
    if (
        hasattr(broker, "_lock")
        and hasattr(broker, "_connect")
        and hasattr(broker, "_enqueue_ca_retry_symbol")
    ):
        try:
            with broker._lock, broker._connect() as conn:
                broker._enqueue_ca_retry_symbol(conn, day_iso, c6)
            return
        except Exception:
            pass
    if hasattr(broker, "get_metadata") and hasattr(broker, "set_metadata"):
        try:
            key = f"corp_action_retry_symbols:{day_iso}"
            raw = broker.get_metadata(key)
            cur = set(json.loads(str(raw))) if raw else set()
            cur.add(c6)
            broker.set_metadata(key, json.dumps(sorted(cur), ensure_ascii=False))
            ver_key = f"corp_action_retry_ver:{day_iso}:{c6}"
            cur_v_raw = broker.get_metadata(ver_key)
            cur_v = int(cur_v_raw) if (cur_v_raw and str(cur_v_raw).isdigit()) else 0
            broker.set_metadata(ver_key, str(cur_v + 1))
        except Exception:
            pass


def _format_split_revision_conflict_msg(sp_conf: Any) -> str:
    if isinstance(sp_conf, Mapping):
        old_sp_v = sp_conf.get("old_split")
        new_sp_v = sp_conf.get("new_split")
        if old_sp_v is not None and new_sp_v is not None:
            try:
                return (
                    f"已落账送转比例此前存在未确认冲突({float(old_sp_v):.6f}->{float(new_sp_v):.6f})，"
                    "争议送转股仍处于冻结状态待人工确认"
                )
            except (TypeError, ValueError):
                pass
        return "已落账送转比例此前存在未确认冲突，争议送转股仍处于冻结状态待人工确认"
    if isinstance(sp_conf, str) and sp_conf.strip():
        return sp_conf.strip()
    return "已落账送转比例此前存在未确认冲突，争议送转股仍处于冻结状态待人工确认"


def _scan_applied_corp_action_metadata(
    broker: Any,
    sym: str,
) -> list[tuple[str, Mapping[str, Any]]]:
    """Return all `(ex_date_iso, meta_dict)` rows stored under `corp_action_applied:{sym}:*`."""
    c6 = _code6(sym)
    if not c6:
        return []
    prefix = f"corp_action_applied:{c6}:"
    raw_items: list[tuple[str, Any]] = []
    if hasattr(broker, "_connect") and callable(broker._connect):
        lock = getattr(broker, "_lock", None)
        try:
            if lock is not None:
                with lock, broker._connect() as conn:
                    rows = conn.execute(
                        "SELECT key, value FROM metadata WHERE key LIKE ? ORDER BY key ASC",
                        (f"{prefix}%",),
                    ).fetchall()
            else:
                with broker._connect() as conn:
                    rows = conn.execute(
                        "SELECT key, value FROM metadata WHERE key LIKE ? ORDER BY key ASC",
                        (f"{prefix}%",),
                    ).fetchall()
            raw_items = [(str(r[0]), r[1]) for r in rows]
        except Exception:
            raw_items = []
    if not raw_items:
        for attr in ("_metadata", "metadata"):
            meta_map = getattr(broker, attr, None)
            if isinstance(meta_map, Mapping):
                raw_items = [
                    (str(k), v)
                    for k, v in sorted(meta_map.items())
                    if str(k).startswith(prefix)
                ]
                if raw_items:
                    break
    out: list[tuple[str, Mapping[str, Any]]] = []
    for k, raw_v in raw_items:
        if not k.startswith(prefix) or not raw_v:
            continue
        key_suffix = k[len(prefix) :].strip()
        try:
            parsed = raw_v if isinstance(raw_v, Mapping) else json.loads(str(raw_v))
        except Exception:
            continue
        if not isinstance(parsed, Mapping):
            continue
        ex_d = _parse_date_any(parsed.get("ex_date")) or _parse_date_any(key_suffix)
        if ex_d is None:
            continue
        out.append((ex_d.isoformat(), parsed))
    out.sort(key=lambda item: item[0])
    return out


def _query_pending_due_receivables(
    broker: Any,
    sym: str,
    trading_date: date,
) -> list[dict[str, Any]]:
    """N12: Return PENDING confirmed-date receivables for `sym` with `pay_date <= trading_date`."""
    c6 = _code6(sym)
    day_iso = trading_date.isoformat()
    if hasattr(broker, "pending_due_corporate_receivables") and callable(
        broker.pending_due_corporate_receivables
    ):
        try:
            rows = list(broker.pending_due_corporate_receivables(c6, trading_date) or [])
            return [dict(r) for r in rows]
        except Exception:
            pass
    if not (hasattr(broker, "_lock") and hasattr(broker, "_connect")):
        return []
    try:
        with broker._lock, broker._connect() as conn:
            rows = conn.execute(
                "SELECT ex_date, pay_date, amount, COALESCE(pay_date_estimated, 0) AS pay_date_estimated "
                "FROM corporate_action_receivables "
                "WHERE symbol=? AND status='PENDING' AND COALESCE(pay_date_estimated, 0) = 0 AND pay_date <= ? "
                "ORDER BY ex_date ASC",
                (c6, day_iso),
            ).fetchall()
            return [
                {
                    "ex_date": str(r["ex_date"]),
                    "pay_date": str(r["pay_date"]),
                    "amount": float(r["amount"] or 0.0),
                    "pay_date_estimated": bool(int(r["pay_date_estimated"] or 0)),
                }
                for r in rows
            ]
    except Exception:
        return []


def _find_conflicting_pending_receivable(
    broker: Any,
    sym: str,
    *,
    ex_date: date,
    pay_date: date | None,
) -> str | None:
    """C17: Check if a DIFFERENT PENDING confirmed-date receivable within ±10d shares `pay_date`."""
    if pay_date is None:
        return None
    if not (hasattr(broker, "_lock") and hasattr(broker, "_connect")):
        return None
    c6 = _code6(sym)
    ex_iso = ex_date.isoformat()
    pay_iso = pay_date.isoformat()
    try:
        with broker._lock, broker._connect() as conn:
            rows = conn.execute(
                "SELECT ex_date, pay_date FROM corporate_action_receivables "
                "WHERE symbol=? AND status='PENDING' AND COALESCE(pay_date_estimated, 0) = 0",
                (c6,),
            ).fetchall()
            for r in rows:
                old_ex_iso = str(r["ex_date"] or "")
                old_pay_iso = str(r["pay_date"] or "")
                if not old_ex_iso or old_ex_iso == ex_iso:
                    continue
                old_ex = _parse_date_any(old_ex_iso)
                if old_ex is None:
                    continue
                if abs((ex_date - old_ex).days) <= 10 and old_pay_iso == pay_iso:
                    return old_ex_iso
    except Exception:
        return None
    return None


def _parse_date_any(raw: Any) -> date | None:
    return _parse_date_strict(raw)


def _safe_pos_float(raw: Any) -> float:
    if isinstance(raw, bool):
        return 0.0
    try:
        val = float(raw)
        if math.isfinite(val) and val > 0:
            return val
    except (TypeError, ValueError, OverflowError):
        pass
    return 0.0


def _code6(symbol: str) -> str:
    code = normalize_symbol(symbol)
    if len(code) == 8 and code.startswith(("sh", "sz", "bj")) and code[2:].isdigit():
        return code[2:]
    return code


def _bs_code(symbol: str) -> str:
    raw = str(symbol or "").strip().lower()
    m_pre = re.fullmatch(r"(sh|sz|bj)[._-]?(\d{6})", raw)
    if m_pre:
        return f"{m_pre.group(1)}.{m_pre.group(2)}"
    m_suf = re.fullmatch(r"(\d{6})[._-]?(sh|sz|bj)", raw)
    if m_suf:
        return f"{m_suf.group(2)}.{m_suf.group(1)}"
    c6 = _code6(symbol)
    if c6.startswith(_BSE_PREFIXES) or c6.startswith("899"):
        return f"bj.{c6}"
    prefix = "sh" if c6.startswith(("5", "6", "9")) else "sz"
    return f"{prefix}.{c6}"


def parse_eastmoney_etf_dividend_html(symbol: str, html: str) -> list[CorporateAction]:
    """Parse Eastmoney `fundf10.eastmoney.com/fhsp_{symbol}.html` dividend rows.

    Fail-closed: explicitly returns `[]` ONLY when the page states `暂无分红信息` without
    dividend rows; raises `CorporateActionFetchError` on empty table bodies or malformed
    dividend rows so missing/corrupt feeds never silently pass as zero-error checks.
    """
    c6 = _code6(symbol)
    # N31: Check explicit page identity markers BEFORE the `暂无分红信息` early return so
    # a wrong-ticker page (whether carrying rows or claiming `暂无分红信息`) is always rejected!
    explicit_codes = _extract_etf_html_explicit_codes(html or "")
    mismatch_codes = sorted(code for code in explicit_codes if code != c6)
    if mismatch_codes:
        raise _SymbolMismatchConflictError(
            f"ETF {c6} 东财分红页标识错票({','.join(mismatch_codes)} != {c6})"
        )
    has_table_marker = bool(
        html
        and (
            "cfxq" in html
            or "权益登记日" in html
            or "除息日" in html
            or "每份分红" in html
            or "暂无分红信息" in html
        )
    )
    if not has_table_marker:
        raise CorporateActionFetchError(f"ETF {c6} 分红页面结构异常")
    if "暂无分红信息" in html and "派现金" not in html:
        return []
    tables = re.findall(r"<table[^>]*>.*?</table>", html, re.S | re.I)
    div_tables = [
        tbl
        for tbl in tables
        if any(k in tbl for k in ("权益登记日", "除息日", "每份分红", "派现金", "cfxq"))
        and "拆分折算" not in tbl
    ]
    scan_html = "\n".join(div_tables) if div_tables else html
    out: list[CorporateAction] = []
    seen_by_ex: dict[date, CorporateAction] = {}
    malformed_rows: list[str] = []
    code_col_idx: int | None = None
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", scan_html, re.S | re.I):
        ths = [
            re.sub(r"<[^>]+>", "", cell).strip()
            for cell in re.findall(r"<th[^>]*>(.*?)</th>", tr, re.S | re.I)
        ]
        if ths:
            for idx, h in enumerate(ths):
                if h.strip().lower() in _SYMBOL_COLUMN_NAMES:
                    code_col_idx = idx
                    break
        tds = [
            re.sub(r"<[^>]+>", "", cell).strip()
            for cell in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S | re.I)
        ]
        if not tds or all(not c for c in tds):
            continue
        joined = "".join(tds)
        if "暂无分红" in joined:
            continue
        if any(
            h in tds
            for h in ("权益登记日", "登记日", "除息日", "除权除息日", "每份分红", "分红发放日")
        ):
            for idx, h in enumerate(tds):
                if h.strip().lower() in _SYMBOL_COLUMN_NAMES:
                    code_col_idx = idx
                    break
            continue
        if code_col_idx is not None and code_col_idx < len(tds):
            cell_c6 = _extract_code6_strict(tds[code_col_idx])
            if cell_c6 is not None and cell_c6 != c6:
                raise _SymbolMismatchConflictError(
                    f"ETF {c6} 分红表存在错票行(列{code_col_idx}={tds[code_col_idx]!r} != {c6})"
                )
        offset = 1 if (code_col_idx == 0 and len(tds) >= 6) else 0
        if len(tds) < 5 + offset:
            malformed_rows.append(f"列数不足({len(tds)}列:{tds!r})")
            continue
        # Columns: [年份, 权益登记日, 除息日, 每份分红, 分红发放日] (shifted by +1 if leading code col)
        rec_raw = tds[1 + offset]
        ex_raw = tds[2 + offset]
        pay_raw = tds[4 + offset]
        rec_d = _parse_date_strict(rec_raw)
        ex_d = _parse_date_strict(ex_raw)
        pay_d = _parse_date_strict(pay_raw)
        desc = tds[3 + offset]
        if ex_d is None:
            malformed_rows.append(f"无效除息日({ex_raw!r}|{desc!r})")
            continue
        if (
            rec_d is None
            and not _is_missing_cell(rec_raw)
            and rec_raw.strip() not in _DATE_PLACEHOLDER_TEXT
        ):
            malformed_rows.append(f"无效登记日({rec_raw!r}|{desc!r})")
            continue
        if rec_d is not None and rec_d > ex_d:
            malformed_rows.append(f"登记日晚于除息日({rec_d.isoformat()}>{ex_d.isoformat()})")
            continue
        m10 = re.search(r"每\s*10\s*份派现金\s*([0-9]+(?:\.[0-9]+)?)\s*元", desc)
        m1 = re.search(r"每\s*份派现金\s*([0-9]+(?:\.[0-9]+)?)\s*元", desc)
        if m10 and m1:
            v10 = round(float(m10.group(1)) / 10.0, 6)
            v1 = round(float(m1.group(1)), 6)
            if abs(v10 - v1) > 1e-4:
                malformed_rows.append(
                    f"同格派息口径冲突({ex_d.isoformat()}|每10份折算{v10} vs 每份{v1}|{desc!r})"
                )
                continue
            cash_ps = v1
        elif m10:
            cash_ps = round(float(m10.group(1)) / 10.0, 6)
        elif m1:
            cash_ps = round(float(m1.group(1)), 6)
        else:
            malformed_rows.append(f"无法解析金额({ex_d.isoformat()}|{desc!r})")
            continue
        if cash_ps <= 0:
            malformed_rows.append(f"非正分红金额({ex_d.isoformat()}|{desc!r})")
            continue
        if pay_d is not None and pay_d < ex_d:
            pay_d = None
        act = CorporateAction(
            symbol=c6,
            ex_date=ex_d,
            pay_date=pay_d,
            record_date=rec_d,
            cash_per_share=cash_ps,
            split_per_share=0.0,
            description=desc,
            source="eastmoney_fundf10",
            pay_date_estimated=(pay_d is None),
        )
        prev = seen_by_ex.get(ex_d)
        if prev is not None:
            if (
                abs(prev.cash_per_share - act.cash_per_share) > 1e-6
                or (prev.pay_date is not None and act.pay_date is not None and prev.pay_date != act.pay_date)
                or (prev.record_date is not None and act.record_date is not None and prev.record_date != act.record_date)
            ):
                malformed_rows.append(
                    f"重复且冲突的除息日({ex_d.isoformat()}:{prev.cash_per_share}/{prev.pay_date} vs {act.cash_per_share}/{act.pay_date})"
                )
            else:
                merged_pay = prev.pay_date or act.pay_date
                merged_rec = prev.record_date or act.record_date
                merged_act = CorporateAction(
                    symbol=prev.symbol,
                    ex_date=prev.ex_date,
                    pay_date=merged_pay,
                    record_date=merged_rec,
                    cash_per_share=prev.cash_per_share,
                    split_per_share=prev.split_per_share,
                    description=prev.description or act.description,
                    source=prev.source,
                    pay_date_estimated=(merged_pay is None),
                )
                seen_by_ex[ex_d] = merged_act
                out[:] = [merged_act if x.ex_date == ex_d else x for x in out]
            continue
        seen_by_ex[ex_d] = act
        out.append(act)
    # C17: Reject ETF table containing two distinct ex_dates sharing the exact same record_date
    # or within ±10d sharing the same confirmed pay_date so ambiguous shifted rows cannot double-pay.
    malformed_rows.extend(_detect_intra_table_conflicts(c6, out))
    if malformed_rows:
        raise CorporateActionConflictError(
            f"ETF {c6} 分红表存在冲突或无法解析的异常行: {'; '.join(malformed_rows[:3])}"
        )
    if not out:
        raise CorporateActionFetchError(f"ETF {c6} 分红表正文为空且未声明暂无分红")
    out.sort(key=lambda a: a.ex_date)
    return out


def fetch_etf_corporate_actions(symbol: str, *, timeout: float = 10.0) -> list[CorporateAction]:
    """Fetch ETF dividend distributions from Eastmoney Fund F10."""
    c6 = _code6(symbol)
    url = f"https://fundf10.eastmoney.com/fhsp_{c6}.html"
    final_url = ""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            geturl = getattr(resp, "geturl", None)
            if callable(geturl):
                final_url = str(geturl() or "")
            else:
                final_url = str(getattr(resp, "url", "") or "")
            html = resp.read().decode("utf-8", "ignore")
    except Exception as exc:  # noqa: BLE001
        raise CorporateActionFetchError(f"ETF {c6} 东财分红页拉取失败: {exc}") from exc
    if final_url:
        m_url = re.search(r"(?:fhsp_|/)(\d{6})\.html\b", final_url, re.I)
        if m_url and m_url.group(1) != c6:
            raise _SymbolMismatchConflictError(
                f"ETF {c6} 东财分红页重定向到错票地址({final_url} -> {m_url.group(1)} != {c6})"
            )
    return parse_eastmoney_etf_dividend_html(c6, html)


_AKSHARE_HTTP_HOOK_LOCK = threading.Lock()
_AK_RAW_NUMERIC_KEYS = frozenset(
    {
        "bonus_it_ratio",
        "bonus_ratio",
        "it_ratio",
        "pretax_bonus_rmb",
        *(k.lower() for k in _AK_CASH_COLS),
        *(k.lower() for k in _AK_SPLIT_TOTAL_COLS),
        *(k.lower() for k in _AK_SPLIT_BONUS_COLS),
        *(k.lower() for k in _AK_SPLIT_TRANSFER_COLS),
    }
)
_AK_RAW_DATE_KEYS = frozenset(
    {
        "ex_dividend_date",
        "equity_record_date",
        "pay_date",
        "dividend_pay_date",
        "cash_pay_date",
        "bonus_listing_date",
        "bonus_tradable_date",
        "listing_date",
        "divid_pay_date",
        "divid_stock_market_date",
        "除权除息日",
        "除息日",
        "股权登记日",
        "派息日",
        "分红发放日",
        "红利发放日",
        "红股上市日",
        "送转股上市日",
    }
)


def _parse_date_strict(raw: Any) -> date | None:
    """Strictly validate a full raw date/timestamp string without prefix slicing (N31b)."""
    if raw is None or isinstance(raw, bool) or type(raw).__name__ == "bool_":
        return None
    if type(raw).__name__ in {"NaTType", "NAType"}:
        return None
    if isinstance(raw, float):
        return None
    if isinstance(raw, datetime):
        try:
            dt = raw.astimezone(_CN_TZ) if raw.tzinfo is not None else raw
            d = dt.date()
            return d if type(d) is date else None
        except Exception:
            return None
    if type(raw) is date:
        return raw
    if isinstance(raw, numbers.Integral) and not isinstance(raw, bool):
        text = str(int(raw))
        if not re.fullmatch(r"\d{8}", text):
            return None
    elif type(raw).__name__ == "datetime64":
        text = str(raw).strip()
    elif isinstance(raw, str):
        text = raw.strip()
    else:
        return None
    if not text or text.lower() in _MISSING_TEXT_TOKENS:
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        try:
            return datetime.strptime(text, "%Y-%m-%d").date()
        except ValueError:
            return None
    if re.fullmatch(r"\d{4}/\d{2}/\d{2}", text):
        try:
            return datetime.strptime(text, "%Y/%m/%d").date()
        except ValueError:
            return None
    if re.fullmatch(r"\d{8}", text):
        try:
            return datetime.strptime(text, "%Y%m%d").date()
        except ValueError:
            return None
    m_iso = re.fullmatch(
        r"(\d{4})([-/.])(\d{2})\2(\d{2})[ T](\d{2}):(\d{2})(?::(\d{2}))?(?:\.(\d{1,9}))?(Z|z|[+-]\d{2}:\d{2})?",
        text,
    )
    if m_iso and m_iso.group(2) in ("-", "/"):
        sec_part = m_iso.group(7) if m_iso.group(7) is not None else "00"
        iso_norm = (
            f"{m_iso.group(1)}-{m_iso.group(3)}-{m_iso.group(4)}"
            f"T{m_iso.group(5)}:{m_iso.group(6)}:{sec_part}"
        )
        if m_iso.group(8):
            iso_norm += f".{m_iso.group(8)[:6]}"
        tz_part = m_iso.group(9)
        if tz_part:
            iso_norm += "+00:00" if tz_part in ("Z", "z") else tz_part
        try:
            dt = datetime.fromisoformat(iso_norm)
            if dt.tzinfo is not None:
                dt = dt.astimezone(_CN_TZ)
            return dt.date()
        except ValueError:
            return None
    return None


class _AkshareValidatedResponseProxy:
    """Thin proxy around a `requests.Response` whose `.json()` returns pre-validated payload."""

    def __init__(self, resp: Any, payload: Any) -> None:
        self._resp = resp
        self._payload = payload

    def json(self, *args: Any, **kwargs: Any) -> Any:
        return self._payload

    def __enter__(self) -> "_AkshareValidatedResponseProxy":
        enter_fn = getattr(self._resp, "__enter__", None)
        if callable(enter_fn):
            enter_fn()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> Any:
        exit_fn = getattr(self._resp, "__exit__", None)
        if callable(exit_fn):
            return exit_fn(exc_type, exc_val, exc_tb)
        return False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._resp, name)


def _validate_raw_akshare_fhps_payload(
    expected_c6: str,
    data_json: Any,
    *,
    expected_pages: int | None = None,
    page_number: int | None = None,
) -> bool:
    """N31b: Validate raw Eastmoney `RPT_SHAREBONUS_DET` JSON BEFORE AkShare drops symbol columns
    and coerces malformed numbers/dates into NaN/NaT via `pd.to_numeric(..., errors='coerce')`.

    Returns True when a structured `result.data` payload was inspected.
    """
    if not isinstance(data_json, Mapping):
        if (expected_pages is not None and expected_pages > 1) or (
            page_number is not None and page_number > 1
        ):
            raise CorporateActionConflictError(
                f"{expected_c6} Akshare原始分红分页异常：第{page_number or '?'}页响应非JSON对象(总页数={expected_pages or '?'})"
            )
        return False
    res_obj = data_json.get("result")
    if not isinstance(res_obj, Mapping):
        if (expected_pages is not None and expected_pages > 1) or (
            page_number is not None and page_number > 1
        ):
            raise CorporateActionConflictError(
                f"{expected_c6} Akshare原始分红分页异常：第{page_number or '?'}页缺少result对象(总页数={expected_pages or '?'})"
            )
        return False
    raw_pages = res_obj.get("pages")
    pages_int: int | None = None
    if raw_pages is not None:
        if isinstance(raw_pages, bool):
            raise CorporateActionConflictError(
                f"{expected_c6} Akshare原始分红响应异常：result.pages类型错误({raw_pages!r})"
            )
        try:
            pages_int = int(raw_pages)
        except (TypeError, ValueError) as exc:
            raise CorporateActionConflictError(
                f"{expected_c6} Akshare原始分红响应异常：result.pages无法解析({raw_pages!r})"
            ) from exc
        if pages_int < 0:
            raise CorporateActionConflictError(
                f"{expected_c6} Akshare原始分红响应异常：result.pages为负数({pages_int})"
            )
    eff_pages = max(pages_int or 0, int(expected_pages or 0))
    raw_rows = res_obj.get("data")
    if raw_rows is None:
        if eff_pages > 1 or (page_number is not None and page_number > 1):
            raise CorporateActionConflictError(
                f"{expected_c6} Akshare原始分红分页异常：第{page_number or '?'}页data为空(总页数={eff_pages})，拒绝静默丢页"
            )
        return True
    if not isinstance(raw_rows, list):
        raise CorporateActionConflictError(
            f"{expected_c6} Akshare原始分红响应异常：result.data非列表"
        )
    if len(raw_rows) == 0 and (eff_pages > 1 or (page_number is not None and page_number > 1)):
        raise CorporateActionConflictError(
            f"{expected_c6} Akshare原始分红分页异常：第{page_number or '?'}页data为空列表(总页数={eff_pages})，拒绝静默丢页"
        )
    for row_idx, r in enumerate(raw_rows):
        sym_pairs: list[tuple[str, Any]] = []
        num_pairs: list[tuple[str, Any]] = []
        date_pairs: list[tuple[str, Any]] = []
        if isinstance(r, Mapping):
            vals_list = list(r.values())
            for k, v in r.items():
                kl = str(k).strip().lower()
                if kl in _SYMBOL_COLUMN_NAMES:
                    sym_pairs.append((str(k), v))
                if kl in _AK_RAW_NUMERIC_KEYS:
                    num_pairs.append((str(k), v))
                if kl in _AK_RAW_DATE_KEYS:
                    date_pairs.append((str(k), v))
            # Positional fallback for 30-column anonymous dicts mirroring AkShare's column layout:
            # col[0]=SECUCODE, col[1]=SECURITY_NAME_ABBR (name, NOT code), col[4]=SECURITY_CODE.
            if not sym_pairs and len(vals_list) == 30:
                sym_pairs.extend([("col[0]", vals_list[0]), ("col[4]", vals_list[4])])
            if not num_pairs and len(vals_list) == 30:
                num_pairs.extend(
                    [
                        ("col[5]", vals_list[5]),
                        ("col[6]", vals_list[6]),
                        ("col[7]", vals_list[7]),
                        ("col[8]", vals_list[8]),
                    ]
                )
            if not date_pairs and len(vals_list) == 30:
                date_pairs.extend([("col[10]", vals_list[10]), ("col[11]", vals_list[11])])
        elif isinstance(r, (list, tuple)):
            if len(r) >= 5:
                sym_pairs.extend([("col[0]", r[0]), ("col[4]", r[4])])
            elif len(r) >= 1:
                sym_pairs.append(("col[0]", r[0]))
            if len(r) >= 9:
                num_pairs.extend(
                    [
                        ("col[5]", r[5]),
                        ("col[6]", r[6]),
                        ("col[7]", r[7]),
                        ("col[8]", r[8]),
                    ]
                )
            if len(r) >= 12:
                date_pairs.extend([("col[10]", r[10]), ("col[11]", r[11])])
        else:
            raise CorporateActionConflictError(
                f"{expected_c6} Akshare原始分红响应第{row_idx}行格式异常"
            )
        # 1. Strict security-code verification on EVERY raw row (even cash=0, split=0 rows!)
        matched_code_count = 0
        for label, raw_v in sym_pairs:
            row_c6 = _extract_code6_strict(raw_v)
            if row_c6 is None:
                continue
            if row_c6 != expected_c6:
                raise _SymbolMismatchConflictError(
                    f"{expected_c6} Akshare原始分红响应返回了错票数据"
                    f"(字段 {label}={raw_v!r} -> {row_c6 or 'invalid'} != {expected_c6})"
                )
            matched_code_count += 1
        if matched_code_count <= 0:
            raise _SymbolMismatchConflictError(
                f"{expected_c6} Akshare原始分红响应第{row_idx}行缺少有效证券代码标识"
            )
        # 2. Strict raw numeric ratio validation before AkShare `pd.to_numeric(..., errors='coerce')`
        for label, raw_v in num_pairs:
            st, _ = _parse_optional_nonneg_float(raw_v)
            if st == "invalid":
                raise CorporateActionConflictError(
                    f"{expected_c6} Akshare原始分红字段异常：{label}={raw_v!r}"
                )
        # 3. Strict raw date validation before AkShare `pd.to_datetime(..., errors='coerce')`
        for label, raw_d in date_pairs:
            if _is_missing_cell(raw_d):
                continue
            d_txt = str(raw_d).strip()
            if d_txt in _DATE_PLACEHOLDER_TEXT:
                continue
            if _parse_date_strict(raw_d) is None:
                raise CorporateActionConflictError(
                    f"{expected_c6} Akshare原始分红日期字段异常：{label}={raw_d!r}"
                )
    return True


def fetch_corporate_actions_akshare(symbol: str) -> list[CorporateAction]:
    """Fetch dividend/split history for a single 6-digit A-share via Akshare Eastmoney."""
    import akshare as ak  # lazy import so unit tests run offline

    c6 = _code6(symbol)
    fn = ak.stock_fhps_detail_em
    fn_mod_name = str(getattr(fn, "__module__", "") or "")
    fn_mod = sys.modules.get(fn_mod_name) if fn_mod_name else None
    req_mod = getattr(fn_mod, "requests", None) if fn_mod is not None else None
    orig_get = getattr(req_mod, "get", None) if req_mod is not None else None
    raw_payload_checked = False
    pagination_state: dict[str, Any] = {"expected_pages": None, "observed_pages": set()}
    if callable(orig_get):
        with _AKSHARE_HTTP_HOOK_LOCK:
            cur_orig_get = getattr(req_mod, "get", None)
            hook_tid = threading.get_ident()

            def _checked_requests_get(*args: Any, **kwargs: Any) -> Any:
                nonlocal raw_payload_checked
                # Thread isolation: NEVER intercept or wrap requests.get calls from other threads!
                if threading.get_ident() != hook_tid:
                    return cur_orig_get(*args, **kwargs)
                resp = cur_orig_get(*args, **kwargs)
                json_fn = getattr(resp, "json", None)
                if not callable(json_fn):
                    return resp
                req_url = str(args[0] if args else kwargs.get("url", "") or "")
                req_params = kwargs.get("params")
                is_em_fhps_req = (
                    "datacenter-web.eastmoney.com" in req_url.lower()
                    or (
                        isinstance(req_params, Mapping)
                        and str(req_params.get("reportName") or "").upper() == "RPT_SHAREBONUS_DET"
                    )
                )
                req_page_no: int | None = None
                if isinstance(req_params, Mapping) and req_params.get("pageNumber") is not None:
                    raw_pn = req_params.get("pageNumber")
                    if not isinstance(raw_pn, bool):
                        try:
                            req_page_no = int(raw_pn)
                        except (TypeError, ValueError):
                            req_page_no = None
                if req_page_no is None and req_url:
                    qs_map = urllib.parse.parse_qs(urllib.parse.urlsplit(req_url).query)
                    qs_pn_list = qs_map.get("pageNumber")
                    if not qs_pn_list:
                        for qk, qv in qs_map.items():
                            if str(qk).lower() == "pagenumber" and qv:
                                qs_pn_list = qv
                                break
                    if qs_pn_list:
                        try:
                            req_page_no = int(str(qs_pn_list[-1]).strip())
                        except (TypeError, ValueError):
                            req_page_no = None
                exp_pages = pagination_state["expected_pages"]
                if is_em_fhps_req:
                    payload = json_fn()
                else:
                    try:
                        payload = json_fn()
                    except Exception:
                        return resp
                    if not (isinstance(payload, Mapping) and "result" in payload):
                        if (exp_pages is not None and exp_pages > 1) or (
                            req_page_no is not None and req_page_no > 1
                        ):
                            raise CorporateActionConflictError(
                                f"{c6} Akshare原始分红分页异常：第{req_page_no or '?'}页缺少result对象(总页数={exp_pages or '?'})"
                            )
                        return _AkshareValidatedResponseProxy(resp, payload)
                if isinstance(payload, Mapping) and isinstance(payload.get("result"), Mapping):
                    raw_p = payload["result"].get("pages")
                    if raw_p is not None:
                        if isinstance(raw_p, bool):
                            raise CorporateActionConflictError(
                                f"{c6} Akshare原始分红响应异常：result.pages类型错误({raw_p!r})"
                            )
                        try:
                            p_int = int(raw_p)
                        except (TypeError, ValueError) as exc:
                            raise CorporateActionConflictError(
                                f"{c6} Akshare原始分红响应异常：result.pages无法解析({raw_p!r})"
                            ) from exc
                        if p_int < 0:
                            raise CorporateActionConflictError(
                                f"{c6} Akshare原始分红响应异常：result.pages为负数({p_int})"
                            )
                        if exp_pages is None:
                            pagination_state["expected_pages"] = p_int
                            exp_pages = p_int
                        elif p_int != exp_pages:
                            raise CorporateActionConflictError(
                                f"{c6} Akshare分红分页总页数跳变({exp_pages}->{p_int})，拒绝残缺分页"
                            )
                if _validate_raw_akshare_fhps_payload(
                    c6, payload, expected_pages=exp_pages, page_number=req_page_no
                ):
                    raw_payload_checked = True
                    if req_page_no is not None:
                        pagination_state["observed_pages"].add(req_page_no)
                return _AkshareValidatedResponseProxy(resp, payload)

            setattr(req_mod, "get", _checked_requests_get)
            try:
                df = fn(symbol=c6)
            finally:
                setattr(req_mod, "get", cur_orig_get)
    else:
        df = fn(symbol=c6)
    exp_pages_final = pagination_state["expected_pages"]
    if exp_pages_final is not None and exp_pages_final > 1:
        missing_pages = sorted(set(range(1, exp_pages_final + 1)) - pagination_state["observed_pages"])
        if missing_pages:
            raise CorporateActionConflictError(
                f"{c6} Akshare分红分页缺失第{missing_pages}页(总页数={exp_pages_final})，拒绝静默丢页"
            )
    if df is None:
        raise CorporateActionFetchError(f"{c6} Akshare返回None")
    if getattr(df, "empty", True):
        return []
    df_cols_lower = {str(col).strip().lower() for col in getattr(df, "columns", ())}
    if fn_mod_name.startswith("akshare.") and not raw_payload_checked and not (df_cols_lower & _SYMBOL_COLUMN_NAMES):
        raise CorporateActionConflictError(
            f"{c6} Akshare分红表未完成原始代码校验且结果缺少证券代码列"
        )
    out_by_ex: dict[date, CorporateAction] = {}
    for _, row in df.iterrows():
        # N31: Verify explicit security code on EVERY row before skipping rows without ex_date.
        _check_row_symbol_identity(c6, row, source_label="Akshare分红表")
        raw_ex = row.get("除权除息日")
        ex_d = _parse_date_strict(raw_ex)
        if ex_d is None:
            if not _is_missing_cell(raw_ex):
                ex_txt = str(raw_ex).strip()
                if ex_txt not in _DATE_PLACEHOLDER_TEXT:
                    raise CorporateActionConflictError(
                        f"{c6} Akshare分红表异常：除权除息日无法解析({raw_ex!r})"
                    )
            continue
        raw_rec = row.get("股权登记日")
        rec_d = _parse_date_strict(raw_rec)
        if rec_d is None and not _is_missing_cell(raw_rec):
            rec_txt = str(raw_rec).strip()
            if rec_txt not in _DATE_PLACEHOLDER_TEXT:
                raise CorporateActionConflictError(
                    f"{c6}({ex_d.isoformat()}) Akshare分红表异常：股权登记日无法解析({raw_rec!r})"
                )
        if rec_d is not None and rec_d > ex_d:
            raise CorporateActionConflictError(
                f"{c6} Akshare分红表异常：股权登记日({rec_d.isoformat()})晚于除权除息日({ex_d.isoformat()})"
            )
        # N32: Parse cash & split cells strictly; reject malformed non-empty values and verify total == bonus + transfer.
        _, cash_status, cash_val = _read_ak_nonneg_col(row, _AK_CASH_COLS)
        if cash_status == "invalid":
            raise CorporateActionConflictError(
                f"{c6}({ex_d.isoformat()}) Akshare分红表异常：现金分红字段非有效非负数"
            )
        _, tot_status, tot_val = _read_ak_nonneg_col(row, _AK_SPLIT_TOTAL_COLS)
        has_bonus_col, bonus_status, bonus_val = _read_ak_nonneg_col(row, _AK_SPLIT_BONUS_COLS)
        has_trans_col, trans_status, trans_val = _read_ak_nonneg_col(row, _AK_SPLIT_TRANSFER_COLS)
        if "invalid" in (tot_status, bonus_status, trans_status):
            raise CorporateActionConflictError(
                f"{c6}({ex_d.isoformat()}) Akshare分红表异常：送转比例字段非有效非负数"
            )
        if tot_status == "valid":
            assert tot_val is not None
            if bonus_status == "valid" and trans_status == "valid":
                assert bonus_val is not None and trans_val is not None
                if abs(tot_val - (bonus_val + trans_val)) > 1e-4:
                    raise CorporateActionConflictError(
                        f"{c6}({ex_d.isoformat()}) Akshare分红表异常：送转总比例({tot_val:g})"
                        f"与送股({bonus_val:g})+转增({trans_val:g})不一致"
                    )
            elif bonus_status == "valid" or trans_status == "valid":
                comp_sum = float(bonus_val or 0.0) + float(trans_val or 0.0)
                if (has_bonus_col and has_trans_col and abs(tot_val - comp_sum) > 1e-4) or (
                    comp_sum > tot_val + 1e-4
                ):
                    raise CorporateActionConflictError(
                        f"{c6}({ex_d.isoformat()}) Akshare分红表异常：送转总比例({tot_val:g})"
                        f"与送转明细合计({comp_sum:g})冲突"
                    )
            split_per_10 = tot_val
        else:
            split_per_10 = float(bonus_val or 0.0) + float(trans_val or 0.0)
        cash_per_10 = float(cash_val) if cash_status == "valid" and cash_val is not None else 0.0
        cash_ps = round(cash_per_10 / 10.0, 6)
        split_ps = round(split_per_10 / 10.0, 6)
        if cash_ps <= 0 and split_ps <= 0:
            continue
        desc_parts = []
        if cash_per_10 > 0:
            desc_parts.append(f"10派{cash_per_10:g}元")
        if split_per_10 > 0:
            desc_parts.append(f"10送转{split_per_10:g}股")
        pay_d = _parse_date_strict(row.get("派息日"))
        bonus_d = (
            _parse_date_strict(row.get("红股上市日"))
            or _parse_date_strict(row.get("送转股上市日"))
        )
        cand = CorporateAction(
            symbol=c6,
            ex_date=ex_d,
            pay_date=pay_d,
            record_date=rec_d,
            bonus_tradable_date=bonus_d,
            cash_per_share=cash_ps,
            split_per_share=split_ps,
            description=" ".join(desc_parts),
            source="akshare_em",
            pay_date_estimated=(cash_ps > 0 and pay_d is None),
            bonus_tradable_date_estimated=(split_ps > 0 and bonus_d is None),
        )
        prev = out_by_ex.get(ex_d)
        if prev is not None:
            if (
                abs(prev.cash_per_share - cand.cash_per_share) > 1e-6
                or abs(prev.split_per_share - cand.split_per_share) > 1e-6
                or (prev.pay_date is not None and cand.pay_date is not None and prev.pay_date != cand.pay_date)
                or (prev.record_date is not None and cand.record_date is not None and prev.record_date != cand.record_date)
                or (
                    prev.bonus_tradable_date is not None
                    and cand.bonus_tradable_date is not None
                    and prev.bonus_tradable_date != cand.bonus_tradable_date
                )
            ):
                raise CorporateActionConflictError(
                    f"{c6}({ex_d.isoformat()}) Akshare同除息日存在冲突分红记录"
                    f"({prev.cash_per_share}/{prev.split_per_share}/{prev.pay_date}/{prev.bonus_tradable_date} "
                    f"vs {cand.cash_per_share}/{cand.split_per_share}/{cand.pay_date}/{cand.bonus_tradable_date})"
                )
            # Identical duplicate row (at most complementary None fill): preserve non-None dates deterministically.
            out_by_ex[ex_d] = CorporateAction(
                symbol=c6,
                ex_date=ex_d,
                pay_date=prev.pay_date or cand.pay_date,
                record_date=prev.record_date or cand.record_date,
                bonus_tradable_date=prev.bonus_tradable_date or cand.bonus_tradable_date,
                cash_per_share=prev.cash_per_share,
                split_per_share=prev.split_per_share,
                description=prev.description or cand.description,
                source=prev.source,
                pay_date_estimated=(prev.cash_per_share > 0 and (prev.pay_date or cand.pay_date) is None),
                bonus_tradable_date_estimated=(
                    prev.split_per_share > 0 and (prev.bonus_tradable_date or cand.bonus_tradable_date) is None
                ),
            )
        else:
            out_by_ex[ex_d] = cand
    intra_conflicts = _detect_intra_table_conflicts(c6, out_by_ex.values())
    if intra_conflicts:
        raise CorporateActionConflictError(
            f"{c6} Akshare分红表存在跨行冲突: {'; '.join(intra_conflicts[:3])}"
        )
    return sorted(out_by_ex.values(), key=lambda a: a.ex_date)


def _merge_action_into_map(
    target: dict[date, CorporateAction],
    cand: CorporateAction,
    *,
    source_label: str,
) -> None:
    """Merge `cand` into `target` keyed by `ex_date`, raising on term conflicts and filling complementary Nones."""
    ex_d = cand.ex_date
    prev = target.get(ex_d)
    if prev is None:
        target[ex_d] = cand
        return
    if (
        abs(prev.cash_per_share - cand.cash_per_share) > 1e-6
        or abs(prev.split_per_share - cand.split_per_share) > 1e-6
        or (prev.pay_date is not None and cand.pay_date is not None and prev.pay_date != cand.pay_date)
        or (prev.record_date is not None and cand.record_date is not None and prev.record_date != cand.record_date)
        or (
            prev.bonus_tradable_date is not None
            and cand.bonus_tradable_date is not None
            and prev.bonus_tradable_date != cand.bonus_tradable_date
        )
    ):
        raise CorporateActionConflictError(
            f"{cand.symbol}({ex_d.isoformat()}) {source_label}同除息日存在冲突分红记录"
        )
    merged_pay = prev.pay_date or cand.pay_date
    merged_rec = prev.record_date or cand.record_date
    merged_bonus = prev.bonus_tradable_date or cand.bonus_tradable_date
    target[ex_d] = CorporateAction(
        symbol=prev.symbol,
        ex_date=ex_d,
        pay_date=merged_pay,
        record_date=merged_rec,
        bonus_tradable_date=merged_bonus,
        cash_per_share=prev.cash_per_share,
        split_per_share=prev.split_per_share,
        description=prev.description or cand.description,
        source=prev.source,
        pay_date_estimated=(prev.cash_per_share > 0 and merged_pay is None),
        bonus_tradable_date_estimated=(prev.split_per_share > 0 and merged_bonus is None),
        cross_source_conflict=prev.cross_source_conflict or cand.cross_source_conflict,
    )


def fetch_corporate_actions_baostock(symbol: str, *, year: int) -> list[CorporateAction]:
    """Fallback dividend/split lookup via Baostock for `year`."""
    import baostock as bs  # lazy import

    c6 = _code6(symbol)
    out: list[CorporateAction] = []
    lg = bs.login()
    if str(getattr(lg, "error_code", "")) != "0":
        raise CorporateActionFetchError(f"Baostock登录失败: {getattr(lg, 'error_msg', '')}")
    try:
        rs = bs.query_dividend_data(code=_bs_code(symbol), year=str(int(year)), yearType="operate")
        if str(getattr(rs, "error_code", "")) != "0":
            raise CorporateActionFetchError(f"Baostock查询失败: {getattr(rs, 'error_msg', '')}")
        fields = list(rs.fields or [])
        out_by_ex: dict[date, CorporateAction] = {}
        while rs.error_code == "0" and rs.next():
            vals = rs.get_row_data()
            rec = dict(zip(fields, vals))
            # N31: Verify explicit security code on EVERY Baostock row before any skip.
            _check_row_symbol_identity(c6, rec, source_label="Baostock分红表")
            raw_ex = rec.get("dividOperateDate")
            ex_d = _parse_date_strict(raw_ex)
            if ex_d is None:
                if not _is_missing_cell(raw_ex):
                    ex_txt = str(raw_ex).strip()
                    if ex_txt not in _DATE_PLACEHOLDER_TEXT:
                        raise CorporateActionConflictError(
                            f"{c6} Baostock分红表异常：除权除息日无法解析({raw_ex!r})"
                        )
                continue
            raw_rec = rec.get("dividRegistDate")
            rec_d = _parse_date_strict(raw_rec)
            if rec_d is None and not _is_missing_cell(raw_rec):
                rec_txt = str(raw_rec).strip()
                if rec_txt not in _DATE_PLACEHOLDER_TEXT:
                    raise CorporateActionConflictError(
                        f"{c6}({ex_d.isoformat()}) Baostock分红表异常：股权登记日无法解析({raw_rec!r})"
                    )
            if rec_d is not None and rec_d > ex_d:
                raise CorporateActionConflictError(
                    f"{c6} Baostock分红表异常：股权登记日({rec_d.isoformat()})晚于除权除息日({ex_d.isoformat()})"
                )
            c_st, c_val = _parse_optional_nonneg_float(rec.get("dividCashPsBeforeTax"))
            s1_st, s1_val = _parse_optional_nonneg_float(rec.get("dividStocksPs"))
            s2_st, s2_val = _parse_optional_nonneg_float(rec.get("dividReserveToStockPs"))
            if "invalid" in (c_st, s1_st, s2_st):
                raise CorporateActionConflictError(
                    f"{c6}({ex_d.isoformat()}) Baostock分红表异常：派息或送转数值无效"
                )
            cash_ps = float(c_val or 0.0)
            split_ps = float(s1_val or 0.0) + float(s2_val or 0.0)
            if cash_ps <= 0 and split_ps <= 0:
                continue
            pay_d = _parse_date_strict(rec.get("dividPayDate"))
            bonus_d = _parse_date_strict(rec.get("dividStockMarketDate"))
            cand = CorporateAction(
                symbol=c6,
                ex_date=ex_d,
                pay_date=pay_d,
                record_date=rec_d,
                bonus_tradable_date=bonus_d,
                cash_per_share=round(cash_ps, 6),
                split_per_share=round(split_ps, 6),
                description=str(rec.get("dividCashStock") or "").strip(),
                source="baostock",
                pay_date_estimated=(cash_ps > 0 and pay_d is None),
                bonus_tradable_date_estimated=(split_ps > 0 and bonus_d is None),
            )
            _merge_action_into_map(out_by_ex, cand, source_label="Baostock")
        # Fail-closed if Baostock paged iteration aborted mid-stream with a non-zero error_code.
        if str(getattr(rs, "error_code", "")) != "0":
            raise CorporateActionFetchError(
                f"Baostock分页读取中途失败: {getattr(rs, 'error_msg', '')}"
            )
        intra_conflicts = _detect_intra_table_conflicts(c6, out_by_ex.values())
        if intra_conflicts:
            raise CorporateActionConflictError(
                f"{c6} Baostock分红表存在跨行冲突: {'; '.join(intra_conflicts[:3])}"
            )
        out = sorted(out_by_ex.values(), key=lambda a: a.ex_date)
    finally:
        bs.logout()
    out.sort(key=lambda a: a.ex_date)
    return out


def fetch_stock_corporate_actions(
    symbol: str,
    *,
    year: int | None = None,
    trading_date: date | None = None,
    lookback_days: int = 45,
    cross_check_missing_date: bool = False,
    extra_years: Iterable[int] | None = None,
) -> list[CorporateAction]:
    """Fetch corporate actions for a stock or ETF. Raises `CorporateActionFetchError` if ALL sources fail.

    - Computes full cross-year Baostock query window `[trading_date - lookback_days, trading_date]`
      so early-January syncs never miss late-December corporate actions.
    - When Akshare raises `CorporateActionConflictError`, re-raises directly so backup data NEVER masks
      a primary-source conflict (C16).
    - When Akshare returns an empty list, cross-checks Baostock across the active lookback years
      so a silent empty response from the primary source cannot drop a real dividend.
    - When Akshare succeeds but omits `pay_date` or `bonus_tradable_date` on recent actions,
      enriches from Baostock ONLY when both sources strictly agree on symbol, ex_date, known record_date,
      cash_per_share, and split_per_share (N11).
    """
    c6 = _code6(symbol)
    if is_etf_symbol(symbol):
        return fetch_etf_corporate_actions(c6)
    norm_trading_date = (
        (trading_date.astimezone(_CN_TZ) if trading_date.tzinfo is not None else trading_date).date()
        if isinstance(trading_date, datetime)
        else trading_date
    )
    ref_date = norm_trading_date or (
        date(int(year), 12, 31) if year is not None else datetime.now(_CN_TZ).date()
    )
    target_year = int(year or ref_date.year)
    earliest_d = date.fromordinal(max(1, ref_date.toordinal() - max(1, int(lookback_days))))
    extra_yr_set = {int(y) for y in (extra_years or ()) if isinstance(y, (int, float)) and not isinstance(y, bool) and 1990 <= int(y) <= 2100}
    bs_years = sorted({*range(earliest_d.year, ref_date.year + 1), target_year, *extra_yr_set})

    def _sanitize_action(a: CorporateAction, *, source_label: str) -> CorporateAction:
        act_c6 = _extract_code6_strict(getattr(a, "symbol", None))
        if act_c6 is None or act_c6 != c6:
            raise _SymbolMismatchConflictError(
                f"{c6} {source_label}返回了错票权息对象(symbol={getattr(a, 'symbol', None)!r} != {c6})"
            )
        raw_cash = getattr(a, "cash_per_share", None)
        raw_split = getattr(a, "split_per_share", None)
        c_ok, cash_val = _parse_strict_nonneg_float(raw_cash)
        s_ok, split_val = _parse_strict_nonneg_float(raw_split)
        if not (c_ok and s_ok):
            raise CorporateActionConflictError(
                f"{c6} {source_label}返回了非法分红或送转金额"
                f"(ex_date={getattr(a, 'ex_date', None)!r}, cash={raw_cash!r}, split={raw_split!r})"
            )
        p_est_in = bool(getattr(a, "pay_date_estimated", False))
        p_d = (
            None
            if p_est_in
            else (a.pay_date if (a.pay_date is not None and a.pay_date >= a.ex_date) else None)
        )
        b_est_in = bool(getattr(a, "bonus_tradable_date_estimated", False))
        b_d = (
            None
            if b_est_in
            else (
                a.bonus_tradable_date
                if (a.bonus_tradable_date is not None and a.bonus_tradable_date >= a.ex_date)
                else None
            )
        )
        return CorporateAction(
            symbol=c6,
            ex_date=a.ex_date,
            pay_date=p_d,
            cash_per_share=cash_val,
            split_per_share=split_val,
            record_date=a.record_date,
            bonus_tradable_date=b_d,
            description=a.description,
            source=a.source,
            pay_date_estimated=(cash_val > 0 and p_d is None),
            bonus_tradable_date_estimated=(split_val > 0 and b_d is None),
            cross_source_conflict=str(getattr(a, "cross_source_conflict", "") or ""),
        )

    errors: list[str] = []
    ak_actions: list[CorporateAction] | None = None
    try:
        ak_actions = [
            _sanitize_action(a, source_label="Akshare")
            for a in fetch_corporate_actions_akshare(c6)
        ]
    except CorporateActionConflictError:
        # C16: NEVER let backup Baostock (empty, stale May event, or 3rd conflicting amount)
        # mask an explicit primary-source data/identity conflict!
        raise
    except Exception as exc:  # noqa: BLE001
        errors.append(f"akshare:{exc}")

    if ak_actions is not None:
        if not ak_actions:
            # Cross-check Baostock across the lookback window when primary returns empty.
            # Fail-closed: if Baostock raises on any lookback year, do NOT silently certify empty.
            bs_fallback: dict[date, CorporateAction] = {}
            bs_check_errors: list[str] = []
            for yr in bs_years:
                try:
                    for b_act in fetch_corporate_actions_baostock(symbol, year=yr):
                        clean_b = _sanitize_action(b_act, source_label=f"Baostock({yr})")
                        _merge_action_into_map(bs_fallback, clean_b, source_label="Baostock跨年合并")
                except CorporateActionConflictError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    bs_check_errors.append(f"baostock({yr}):{exc}")
            if bs_check_errors:
                raise CorporateActionFetchError(
                    f"{c6} Akshare返回空且Baostock交叉核验失败: {' | '.join(bs_check_errors)}"
                )
            if bs_fallback:
                intra_fallback = _detect_intra_table_conflicts(c6, bs_fallback.values())
                if intra_fallback:
                    raise CorporateActionConflictError(
                        f"{c6} Baostock跨年分红表存在跨行冲突: {'; '.join(intra_fallback[:3])}"
                    )
                return sorted(bs_fallback.values(), key=lambda a: a.ex_date)
            return []
        ak_by_ex = {a.ex_date: a for a in ak_actions}
        if (
            cross_check_missing_date
            and norm_trading_date is not None
            and norm_trading_date not in ak_by_ex
        ):
            bs_missing: dict[date, CorporateAction] = {}
            for yr in bs_years:
                try:
                    for b_act in fetch_corporate_actions_baostock(symbol, year=yr):
                        clean_b = _sanitize_action(b_act, source_label=f"Baostock({yr})")
                        _merge_action_into_map(bs_missing, clean_b, source_label="Baostock跨年合并")
                except CorporateActionConflictError:
                    raise
                except Exception:
                    continue
            if bs_missing:
                intra_bs_missing = _detect_intra_table_conflicts(c6, bs_missing.values())
                if intra_bs_missing:
                    raise CorporateActionConflictError(
                        f"{c6} Baostock跨年分红表存在跨行冲突: {'; '.join(intra_bs_missing[:3])}"
                    )
                merged_missing = dict(ak_by_ex)
                for ex_d, clean_b in bs_missing.items():
                    if ex_d not in merged_missing:
                        merged_missing[ex_d] = clean_b
                if len(merged_missing) > len(ak_by_ex):
                    intra_merged = _detect_intra_table_conflicts(c6, merged_missing.values())
                    if intra_merged:
                        raise CorporateActionConflictError(
                            f"{c6} Akshare+Baostock交叉补漏分红表存在跨行冲突: {'; '.join(intra_merged[:3])}"
                        )
                    ak_by_ex = merged_missing
                    ak_actions = sorted(ak_by_ex.values(), key=lambda a: a.ex_date)
        need_enrich_years = sorted(
            {
                a.ex_date.year
                for a in ak_actions
                if a.ex_date.year >= min(bs_years) - 1
                and (
                    (a.cash_per_share > 0 and a.pay_date is None)
                    or (a.split_per_share > 0 and a.bonus_tradable_date is None)
                )
            }
        )
        if need_enrich_years:
            bs_by_ex: dict[date, CorporateAction] = {}
            bs_year_conflicts: dict[int, str] = {}
            bs_ex_conflicts: dict[date, str] = {}
            bs_global_conflict: str | None = None
            for yr in need_enrich_years:
                try:
                    for b_act in fetch_corporate_actions_baostock(symbol, year=yr):
                        clean_b = _sanitize_action(b_act, source_label=f"Baostock({yr})")
                        if clean_b.ex_date in bs_ex_conflicts:
                            continue
                        try:
                            _merge_action_into_map(bs_by_ex, clean_b, source_label="Baostock跨年合并")
                        except CorporateActionConflictError as merge_exc:
                            msg = f"备源Baostock跨年合并冲突，保留主源未核实锁定状态: {merge_exc}"
                            bs_by_ex.pop(clean_b.ex_date, None)
                            bs_ex_conflicts[clean_b.ex_date] = msg
                            bs_year_conflicts[yr] = msg
                            bs_year_conflicts[clean_b.ex_date.year] = msg
                except _SymbolMismatchConflictError:
                    # N31: Wrong-ticker backup response MUST never be silently swallowed!
                    raise
                except CorporateActionConflictError as exc:
                    bs_year_conflicts[yr] = f"备源Baostock({yr})存在内部冲突，保留主源未核实锁定状态: {exc}"
                except Exception:
                    continue
            if bs_by_ex:
                intra_bs_enrich = _detect_intra_table_conflicts(c6, bs_by_ex.values())
                if intra_bs_enrich:
                    bs_global_conflict = (
                        "备源Baostock跨年分红表存在跨行冲突，保留主源未核实锁定状态: "
                        + "; ".join(intra_bs_enrich[:3])
                    )
                    bs_by_ex.clear()
            if bs_by_ex or bs_year_conflicts or bs_ex_conflicts or bs_global_conflict:
                enriched: list[CorporateAction] = []
                for a in ak_actions:
                    needs_date_fill = (
                        (a.cash_per_share > 0 and a.pay_date is None)
                        or (a.split_per_share > 0 and a.bonus_tradable_date is None)
                    )
                    yr_conflict = (
                        (
                            bs_ex_conflicts.get(a.ex_date)
                            or bs_year_conflicts.get(a.ex_date.year)
                            or bs_global_conflict
                        )
                        if needs_date_fill
                        else None
                    )
                    if yr_conflict:
                        enriched.append(
                            CorporateAction(
                                symbol=a.symbol,
                                ex_date=a.ex_date,
                                pay_date=a.pay_date,
                                cash_per_share=a.cash_per_share,
                                split_per_share=a.split_per_share,
                                record_date=a.record_date,
                                bonus_tradable_date=a.bonus_tradable_date,
                                description=a.description,
                                source=a.source,
                                pay_date_estimated=a.pay_date_estimated,
                                bonus_tradable_date_estimated=a.bonus_tradable_date_estimated,
                                cross_source_conflict=yr_conflict,
                            )
                        )
                        continue
                    b = bs_by_ex.get(a.ex_date)
                    if b is None:
                        if a.record_date is not None:
                            shifted_b = next(
                                (
                                    cand_b
                                    for cand_b in sorted(bs_by_ex.values(), key=lambda x: x.ex_date)
                                    if cand_b.ex_date != a.ex_date
                                    and cand_b.record_date == a.record_date
                                ),
                                None,
                            )
                            if shifted_b is not None:
                                enriched.append(
                                    CorporateAction(
                                        symbol=a.symbol,
                                        ex_date=a.ex_date,
                                        pay_date=a.pay_date,
                                        cash_per_share=a.cash_per_share,
                                        split_per_share=a.split_per_share,
                                        record_date=a.record_date,
                                        bonus_tradable_date=a.bonus_tradable_date,
                                        description=a.description,
                                        source=a.source,
                                        pay_date_estimated=(a.cash_per_share > 0 and a.pay_date is None),
                                        bonus_tradable_date_estimated=(
                                            a.split_per_share > 0 and a.bonus_tradable_date is None
                                        ),
                                        cross_source_conflict=(
                                            f"主备源同股权登记日({a.record_date.isoformat()})除权除息日冲突"
                                            f"(主源ex_date={a.ex_date.isoformat()} vs 备源ex_date={shifted_b.ex_date.isoformat()})，"
                                            "拒绝拼接备源日期并保持应收/锁定待核实"
                                        ),
                                    )
                                )
                                continue
                        enriched.append(a)
                        continue
                    if not needs_date_fill:
                        enriched.append(a)
                        continue
                    # N11: Strictly verify symbol, ex_date, known record_date, cash_per_share,
                    # split_per_share, and known dates match before splicing backup dates!
                    can_merge, conflict_reason = _can_merge_backup_dates(a, b)
                    if not can_merge:
                        enriched.append(
                            CorporateAction(
                                symbol=a.symbol,
                                ex_date=a.ex_date,
                                pay_date=a.pay_date,
                                cash_per_share=a.cash_per_share,
                                split_per_share=a.split_per_share,
                                record_date=a.record_date,
                                bonus_tradable_date=a.bonus_tradable_date,
                                description=a.description,
                                source=a.source,
                                pay_date_estimated=(a.cash_per_share > 0 and a.pay_date is None),
                                bonus_tradable_date_estimated=(a.split_per_share > 0 and a.bonus_tradable_date is None),
                                cross_source_conflict=(
                                    f"主备源同除息日({a.ex_date.isoformat()})条款冲突({conflict_reason})，"
                                    "拒绝拼接备源日期并保持应收/锁定待核实"
                                ),
                            )
                        )
                        continue
                    new_pay = a.pay_date or b.pay_date
                    new_bonus = a.bonus_tradable_date or b.bonus_tradable_date
                    new_rec = a.record_date or b.record_date
                    enriched.append(
                        CorporateAction(
                            symbol=a.symbol,
                            ex_date=a.ex_date,
                            pay_date=new_pay,
                            cash_per_share=a.cash_per_share,
                            split_per_share=a.split_per_share,
                            record_date=new_rec,
                            bonus_tradable_date=new_bonus,
                            description=a.description,
                            source=f"{a.source}+baostock" if (new_pay != a.pay_date or new_bonus != a.bonus_tradable_date) else a.source,
                            pay_date_estimated=(a.cash_per_share > 0 and new_pay is None),
                            bonus_tradable_date_estimated=(a.split_per_share > 0 and new_bonus is None),
                        )
                    )
                return enriched
        return ak_actions

    bs_out: dict[date, CorporateAction] = {}
    bs_errors: list[str] = []
    for yr in bs_years:
        try:
            for b_act in fetch_corporate_actions_baostock(symbol, year=yr):
                clean_b = _sanitize_action(b_act, source_label=f"Baostock({yr})")
                _merge_action_into_map(bs_out, clean_b, source_label="Baostock跨年合并")
        except CorporateActionConflictError:
            raise
        except Exception as exc:  # noqa: BLE001
            bs_errors.append(f"baostock({yr}):{exc}")
    if not bs_errors:
        if bs_out:
            intra_out = _detect_intra_table_conflicts(c6, bs_out.values())
            if intra_out:
                raise CorporateActionConflictError(
                    f"{c6} Baostock跨年分红表存在跨行冲突: {'; '.join(intra_out[:3])}"
                )
        return sorted(bs_out.values(), key=lambda a: a.ex_date)
    errors.extend(bs_errors)
    raise CorporateActionFetchError(f"{c6} 双源权息查询均失败: {' | '.join(errors)}")


def _symbol_has_unconfirmed_dates(broker: Any, symbol: str) -> bool:
    """Return True if `symbol` still carries any PENDING receivable or locked bonus with an estimated date (R28-A5)."""
    if not hasattr(broker, "_connect"):
        return False
    c6 = _code6(symbol)
    try:
        with broker._connect() as conn:
            r1 = conn.execute(
                "SELECT 1 FROM corporate_action_receivables "
                "WHERE symbol=? AND status='PENDING' AND COALESCE(pay_date_estimated, 0) = 1 LIMIT 1",
                (c6,),
            ).fetchone()
            if r1 is not None:
                return True
            r2 = conn.execute(
                "SELECT 1 FROM locked_bonus_shares "
                "WHERE symbol=? AND COALESCE(release_date_estimated, 0) = 1 LIMIT 1",
                (c6,),
            ).fetchone()
            return r2 is not None
    except Exception:
        return False


def _has_pre_ex_exposure(broker: Any, symbol: str, ex_d: date) -> bool:
    """Return True if broker has (or may conservatively have) exposure in `symbol` prior to `ex_d` (R28-A6)."""
    if not hasattr(broker, "_connect"):
        return True
    c6 = _code6(symbol)
    ex_iso = ex_d.isoformat()
    try:
        with broker._connect() as conn:
            if (
                conn.execute(
                    "SELECT 1 FROM positions WHERE symbol=? AND substr(COALESCE(opened_at,''),1,10) < ? LIMIT 1",
                    (c6, ex_iso),
                ).fetchone()
                is not None
            ):
                return True
            if (
                conn.execute(
                    "SELECT 1 FROM trades WHERE symbol=? AND substr(COALESCE(traded_at,''),1,10) < ? LIMIT 1",
                    (c6, ex_iso),
                ).fetchone()
                is not None
            ):
                return True
            if (
                conn.execute(
                    "SELECT 1 FROM daily_holding_snapshots WHERE symbol=? AND snap_date < ? LIMIT 1",
                    (c6, ex_iso),
                ).fetchone()
                is not None
            ):
                return True
            for o_row in conn.execute(
                "SELECT price_basis_date, signal_bar_time, created_at FROM orders "
                "WHERE symbol=? AND status IN ('NEW','PENDING') AND UPPER(COALESCE(source,'')) != 'MANUAL'",
                (c6,),
            ).fetchall():
                b_d = (
                    _parse_date_any(o_row["price_basis_date"])
                    or _parse_date_any(o_row["signal_bar_time"])
                    or _parse_date_any(o_row["created_at"])
                )
                if b_d is None or b_d < ex_d:
                    return True
        return False
    except Exception:
        return True


def _scan_prior_ca_sync_conflicts(
    broker: Any, symbol: str, trading_date: date
) -> list[tuple[str, str]]:
    """Return `(ex_date_iso, fail_reason)` pairs for prior/same-day unresolved exchange-vs-CA
    conflict markers (`corp_action_sync_failed:{sym}:{ex_iso}`) with `ex_date <= trading_date`."""
    if not hasattr(broker, "_connect"):
        return []
    c6 = _code6(symbol)
    if not c6:
        return []
    day_iso = trading_date.isoformat()
    prefix = f"corp_action_sync_failed:{c6}:"
    out: list[tuple[str, str]] = []
    try:
        with broker._connect() as conn:
            rows = conn.execute(
                "SELECT key, value FROM metadata WHERE key LIKE ? ORDER BY key ASC",
                (f"{prefix}%",),
            ).fetchall()
        for row in rows:
            k = str(row["key"] or "")
            v = str(row["value"] or "").strip()
            ex_iso = k[len(prefix):][:10]
            if not ex_iso or ex_iso > day_iso:
                continue
            if v.startswith(
                (
                    "initial_ex_ref_conflict:",
                    "applied_ca_prev_close_conflict:",
                    "applied_ca_buy_prev_close_conflict:",
                )
            ):
                out.append((ex_iso, v))
    except Exception:
        return []
    return out


def sync_broker_corporate_actions(
    broker: Any,
    trading_date: date,
    *,
    fetcher: Callable[[str], Iterable[CorporateAction]] | None = None,
    lookback_days: int = 45,
    snapshot_phase: str | None = None,
    symbols: Iterable[str] | None = None,
    prior_close_map: Mapping[str, float] | None = None,
    ex_ref_price_map: Mapping[str, float] | None = None,
    retry_versions_snapshot: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    """Apply pending ex-dividend/split events, revise estimated dates, THEN settle due receivables.

    Order of operations:
      1. Fetch latest actions across held, recently traded, snapshotted, pending-order, and receivable symbols
         (or the explicit `symbols` subset after a pre-open rescan adds new candidate tickers).
      2. For already-applied actions whose pay_date / bonus_tradable_date was previously estimated (or
         changed before payment), revise the pending due date BEFORE settlement runs, and adjust any
         newly recreated unadjusted pre-ex auto orders.
      3. For newly due actions (including positions sold & re-entered on/after ex-date), delegate exact
         record-date entitlement reconstruction and canonical `(prior_close, ex_ref_price)` scaling to
         `broker.apply_corporate_action(...)`. Record `corp_action_sync_failed:{sym}:{day}` on fetch failure
         and clear it on success so intraday matching activates provisional ex-div stop protection.
      4. Settle all PENDING receivables with `pay_date <= trading_date`.
      5. Persist a phased (`preopen` vs `close`) holding snapshot with completeness marker.
    """
    if isinstance(trading_date, datetime):
        trading_date = (
            trading_date.astimezone(_CN_TZ)
            if trading_date.tzinfo is not None and trading_date.utcoffset() is not None
            else trading_date
        ).date()
    state = broker.dashboard_state()
    positions = list(state.get("positions") or [])
    pos_by_sym = {_code6(str(p.get("symbol") or "")): p for p in positions if p.get("symbol")}
    if symbols is not None:
        candidate_syms = sorted({_code6(str(s)) for s in symbols if _code6(str(s))})
    elif hasattr(broker, "recent_corporate_action_symbols"):
        candidate_syms = broker.recent_corporate_action_symbols(
            trading_date, lookback_days=lookback_days
        )
    else:
        candidate_syms = sorted(pos_by_sym.keys())

    norm_prior_map: dict[str, float] = {}
    for k, v in (prior_close_map or {}).items():
        c = _code6(str(k))
        val = _safe_pos_float(v)
        if c and val > 0:
            norm_prior_map[c] = val
    norm_exref_map: dict[str, float] = {}
    for k, v in (ex_ref_price_map or {}).items():
        c = _code6(str(k))
        val = _safe_pos_float(v)
        if c and val > 0:
            norm_exref_map[c] = val
    day_iso = trading_date.isoformat()

    checked: list[str] = []
    verified_syms: list[str] = []
    unverified_due_symbols: list[str] = []
    unconfirmed_date_symbols: list[str] = []
    retry_version_advanced_symbols: list[str] = []
    extra_unconfirmed_due_count = 0
    applied: list[dict[str, Any]] = []
    revised: list[dict[str, Any]] = []
    settled: list[dict[str, Any]] = []
    errors: list[str] = []
    def _default_fetch(sym: str, *, cross_check: bool = False) -> list[CorporateAction]:
        extra_yrs: set[int] = set()
        if hasattr(broker, "pending_corporate_action_ex_dates"):
            try:
                extra_yrs = {d.year for d in broker.pending_corporate_action_ex_dates(sym)}
            except Exception:
                extra_yrs = set()
        return fetch_stock_corporate_actions(
            sym,
            year=trading_date.year,
            trading_date=trading_date,
            lookback_days=lookback_days,
            cross_check_missing_date=cross_check,
            extra_years=extra_yrs or None,
        )

    fetch_fn = fetcher or (lambda sym: _default_fetch(sym, cross_check=False))
    earliest_ex = date.fromordinal(max(1, trading_date.toordinal() - max(1, int(lookback_days))))

    def _record_unverified_due_for_sym(target_sym: str, sym_errs: list[str] | None = None) -> None:
        nonlocal extra_unconfirmed_due_count
        due_rows = _query_pending_due_receivables(broker, target_sym, trading_date)
        if not due_rows:
            return
        if target_sym not in unverified_due_symbols:
            unverified_due_symbols.append(target_sym)
        extra_unconfirmed_due_count += len(due_rows)
        if sym_errs is not None:
            for dr in due_rows:
                msg_due = (
                    f"{target_sym}({dr['ex_date']}): 应收红利(发放日 {dr['pay_date']} <= {day_iso}, "
                    f"金额 {dr['amount']:.2f})未在本轮权息核验中取得有效发放日确认，保持应收并等待重试"
                )
                errors.append(msg_due)
                sym_errs.append(msg_due)

    for raw_sym in candidate_syms:
        sym = _code6(str(raw_sym))
        if not sym:
            continue
        pos = pos_by_sym.get(sym)
        opened_d = _parse_date_any(pos.get("opened_at")) if pos else None
        checked.append(sym)
        sym_errors: list[str] = []
        prior_fail_raw = (
            str(broker.get_metadata(f"corp_action_sync_failed:{sym}:{day_iso}") or "")
            if hasattr(broker, "get_metadata")
            else ""
        )
        has_exchange_conflict = prior_fail_raw.startswith(
            ("exchange_prev_close_conflict:", "buy_signal_prev_close_conflict:")
        )
        has_applied_exchange_conflict = prior_fail_raw.startswith(
            ("applied_ca_prev_close_conflict:", "applied_ca_buy_prev_close_conflict:")
        )
        # R37-#1: Inherit unresolved prior-day (`ex_date <= trading_date`) exchange-vs-CA conflicts
        # across restarts and next-day syncs so disputed dividend cash is NEVER released prematurely!
        prior_day_ex_conflicts = _scan_prior_ca_sync_conflicts(broker, sym, trading_date)
        has_prior_ex_ref_conflict = bool(
            prior_day_ex_conflicts
            or any(
                bool(m_obj.get("ex_ref_conflict")) and ex_m <= day_iso
                for ex_m, m_obj in _scan_applied_corp_action_metadata(broker, sym)
            )
        )
        # R28-A4: Prefer caller-captured pre-prefetch `retry_versions_snapshot` so concurrent
        # conflicts arriving during slow HTTP fetches are NEVER wiped by post-prefetch snapshots!
        pre_sym_retry_vers = (
            dict(retry_versions_snapshot)
            if retry_versions_snapshot is not None
            else (
                broker.ca_retry_versions_snapshot(day_iso)
                if hasattr(broker, "ca_retry_versions_snapshot")
                else None
            )
        )
        try:
            if fetcher is None and (
                has_exchange_conflict
                or has_applied_exchange_conflict
                or has_prior_ex_ref_conflict
            ):
                raw_actions = list(_default_fetch(sym, cross_check=True))
            else:
                raw_actions = list(fetch_fn(sym))
            # ------------------------------------------------------------------
            # Phase A (C17 + N31 + N58): Validate the ENTIRE fetched event list
            # for `sym` (symbol identity, row integrity, intra-table conflicts,
            # cross-checks against ALL existing applied/pending broker records,
            # and N58 intermediate trading days) BEFORE executing ANY mutation!
            # ------------------------------------------------------------------
            pre_conflicts: list[str] = []
            valid_actions_map: dict[date, CorporateAction] = {}
            conflicting_ex_dates: set[date] = set()
            for act in raw_actions:
                ex_d = _parse_date_any(getattr(act, "ex_date", None))
                if ex_d is None:
                    pre_conflicts.append(
                        f"{sym}: 跳过缺少有效除权除息日的预案({getattr(act, 'description', '') or 'unknown'})"
                    )
                    continue
                # N31: Every event row MUST explicitly match the requested `sym`!
                act_sym_raw = getattr(act, "symbol", None)
                act_sym_c6 = _extract_code6_strict(act_sym_raw)
                if act_sym_c6 is None or act_sym_c6 != sym:
                    pre_conflicts.append(
                        f"{sym}({ex_d.isoformat()}): 权息记录证券代码不匹配(symbol={act_sym_raw!r} != {sym})，拒绝整表入账"
                    )
                    conflicting_ex_dates.add(ex_d)
                    valid_actions_map.pop(ex_d, None)
                    continue
                rec_d_act = _parse_date_any(getattr(act, "record_date", None))
                if rec_d_act is not None and rec_d_act > ex_d:
                    pre_conflicts.append(
                        f"{sym}({ex_d.isoformat()}): 登记日({rec_d_act.isoformat()})晚于除权除息日，拒绝入账"
                    )
                    conflicting_ex_dates.add(ex_d)
                    valid_actions_map.pop(ex_d, None)
                    continue
                raw_cash = getattr(act, "cash_per_share", None)
                raw_split = getattr(act, "split_per_share", None)
                c_ok, cash_cur = _parse_strict_nonneg_float(raw_cash)
                s_ok, split_cur = _parse_strict_nonneg_float(raw_split)
                if not (c_ok and s_ok):
                    pre_conflicts.append(
                        f"{sym}({ex_d.isoformat()}): 分红或送转金额非法(cash={raw_cash!r}, "
                        f"split={raw_split!r})"
                    )
                    conflicting_ex_dates.add(ex_d)
                    valid_actions_map.pop(ex_d, None)
                    continue
                p_est_act = bool(getattr(act, "pay_date_estimated", False))
                p_act = None if p_est_act else _parse_date_any(getattr(act, "pay_date", None))
                if p_act is not None and p_act < ex_d:
                    p_act = None
                b_est_act = bool(getattr(act, "bonus_tradable_date_estimated", False))
                b_act = None if b_est_act else _parse_date_any(getattr(act, "bonus_tradable_date", None))
                if b_act is not None and b_act < ex_d:
                    b_act = None
                cs_conflict_act = str(getattr(act, "cross_source_conflict", "") or "")
                clean_act = CorporateAction(
                    symbol=sym,
                    ex_date=ex_d,
                    pay_date=p_act,
                    record_date=rec_d_act,
                    bonus_tradable_date=b_act,
                    cash_per_share=cash_cur,
                    split_per_share=split_cur,
                    description=str(getattr(act, "description", "") or ""),
                    source=str(getattr(act, "source", "") or ""),
                    pay_date_estimated=(cash_cur > 0 and p_act is None),
                    bonus_tradable_date_estimated=(split_cur > 0 and b_act is None),
                    cross_source_conflict=cs_conflict_act,
                )
                if ex_d in conflicting_ex_dates:
                    continue
                prev_act = valid_actions_map.get(ex_d)
                if prev_act is not None:
                    c1 = prev_act.cash_per_share
                    s1 = prev_act.split_per_share
                    c2 = clean_act.cash_per_share
                    s2 = clean_act.split_per_share
                    p1 = prev_act.pay_date
                    p2 = clean_act.pay_date
                    b1 = prev_act.bonus_tradable_date
                    b2 = clean_act.bonus_tradable_date
                    r1 = prev_act.record_date
                    r2 = clean_act.record_date
                    if (
                        abs(c1 - c2) > 1e-6
                        or abs(s1 - s2) > 1e-6
                        or (p1 is not None and p2 is not None and p1 != p2)
                        or (b1 is not None and b2 is not None and b1 != b2)
                        or (r1 is not None and r2 is not None and r1 != r2)
                    ):
                        pre_conflicts.append(
                            f"{sym}({ex_d.isoformat()}): 同除息日存在冲突分红记录"
                            f"({c1}/{s1}/{p1}/{b1} vs {c2}/{s2}/{p2}/{b2})，已拦截并冻结该日核验"
                        )
                        conflicting_ex_dates.add(ex_d)
                        valid_actions_map.pop(ex_d, None)
                        continue
                    # Identical duplicate (at most complementary None fill): merge deterministically.
                    merged_p = p1 or p2
                    merged_b = b1 or b2
                    merged_r = r1 or r2
                    valid_actions_map[ex_d] = CorporateAction(
                        symbol=sym,
                        ex_date=ex_d,
                        pay_date=merged_p,
                        record_date=merged_r,
                        bonus_tradable_date=merged_b,
                        cash_per_share=c1,
                        split_per_share=s1,
                        description=prev_act.description or clean_act.description,
                        source=prev_act.source or clean_act.source,
                        pay_date_estimated=(c1 > 0 and merged_p is None),
                        bonus_tradable_date_estimated=(s1 > 0 and merged_b is None),
                        cross_source_conflict=prev_act.cross_source_conflict or clean_act.cross_source_conflict,
                    )
                    continue
                valid_actions_map[ex_d] = clean_act
            # C17: Order-independent intra-table cross-row conflict check across distinct ex_dates.
            pre_conflicts.extend(_detect_intra_table_conflicts(sym, valid_actions_map.values()))
            valid_actions = sorted(valid_actions_map.items(), key=lambda item: item[0])
            # C04: Collect ex_dates of any unresolved PENDING receivables / active locked bonus rows
            # for `sym` so events older than `lookback_days` (e.g. >45d) STILL receive date updates!
            pending_ex_dates: set[date] = set()
            if hasattr(broker, "pending_corporate_action_ex_dates"):
                try:
                    pending_ex_dates = set(broker.pending_corporate_action_ex_dates(sym))
                except Exception:
                    pending_ex_dates = set()
            all_seen_ex_in_batch = {ex_d.isoformat() for ex_d, _ in valid_actions}
            # C17 + N58: Pre-check EVERY fetched row against existing applied/pending broker CA records
            # and intermediate CN trading days BEFORE any revision/apply/settlement runs on `sym`!
            for ex_d, act in valid_actions:
                ex_iso_cur = ex_d.isoformat()
                is_outside_window = (
                    ex_d < earliest_ex
                    and ex_d not in pending_ex_dates
                    and (pos is None or opened_d is None or ex_d <= opened_d)
                )
                if is_outside_window:
                    continue
                marker = f"corp_action_applied:{sym}:{ex_iso_cur}"
                is_applied = (
                    broker.get_metadata(marker) is not None
                    if hasattr(broker, "get_metadata")
                    else False
                )
                pay_d = act.pay_date
                rec_d_cur = act.record_date
                cash_ps_cur = act.cash_per_share
                split_ps_cur = act.split_per_share
                if not is_applied:
                    if hasattr(broker, "find_shifted_applied_corporate_action"):
                        try:
                            shift_hit = broker.find_shifted_applied_corporate_action(
                                sym,
                                ex_date=ex_d,
                                cash_per_share=cash_ps_cur,
                                split_per_share=split_ps_cur,
                                pay_date=pay_d,
                                record_date=rec_d_cur,
                                seen_ex_dates=all_seen_ex_in_batch,
                            )
                        except TypeError:
                            shift_hit = broker.find_shifted_applied_corporate_action(
                                sym,
                                ex_date=ex_d,
                                cash_per_share=cash_ps_cur,
                                split_per_share=split_ps_cur,
                                pay_date=pay_d,
                                seen_ex_dates=all_seen_ex_in_batch,
                            )
                        if shift_hit:
                            pre_conflicts.append(
                                f"{sym}({ex_iso_cur}): 疑似除息日改日或重复冲突（原已登记 {shift_hit} "
                                "同额同派息日/同登记日），已整表拦截防改账并待核对"
                            )
                pending_hit = _find_conflicting_pending_receivable(
                    broker, sym, ex_date=ex_d, pay_date=pay_d
                )
                if pending_hit:
                    pre_conflicts.append(
                        f"{sym}({ex_iso_cur}): 与待结转应收({pending_hit})共享同一派息日({pay_d.isoformat() if pay_d else ''})，"
                        "已整表拦截防改账并待核对"
                    )
                # N58 + R28-A6: Check whether explicit `record_date < ex_date` has intermediate CN
                # trading days ONLY when broker has pre-`ex_d` exposure (never poison brand-new
                # positions/orders with unrelated historical pre-ownership gap events!).
                if (
                    not is_applied
                    and ex_d <= trading_date
                    and rec_d_cur is not None
                    and rec_d_cur < ex_d
                    and _has_pre_ex_exposure(broker, sym, ex_d)
                ):
                    prev_td = prev_cn_trading_day(ex_d)
                    if rec_d_cur < prev_td:
                        inter_days = _cn_trading_days_strictly_between(rec_d_cur, ex_d)
                        inter_str = ",".join(d.isoformat() for d in inter_days[:5])
                        changed, hold_detail = _inspect_holdings_change_between_record_and_ex(
                            broker, sym, rec_d_cur, ex_d
                        )
                        change_note = f"；{hold_detail}" if changed and hold_detail else ""
                        pre_conflicts.append(
                            f"{sym}({ex_iso_cur}): 登记日({rec_d_cur.isoformat()})早于除息前一交易日({prev_td.isoformat()})，"
                            f"期间夹有交易日[{inter_str}]{change_note}，暂缓自动按除息前份额入账并待复核"
                        )
            if pre_conflicts:
                errors.extend(pre_conflicts)
                sym_errors.extend(pre_conflicts)
                _record_unverified_due_for_sym(sym, sym_errs=None)
                if hasattr(broker, "delete_metadata"):
                    broker.delete_metadata(f"corp_action_checked_ok:{sym}:{day_iso}")
                if hasattr(broker, "set_metadata"):
                    fail_val = (
                        prior_fail_raw
                        if (
                            has_exchange_conflict
                            and (
                                not hasattr(broker, "get_metadata")
                                or broker.get_metadata(f"corp_action_applied:{sym}:{day_iso}") is None
                            )
                        )
                        else "; ".join(sym_errors)[:200]
                    )
                    broker.set_metadata(
                        f"corp_action_sync_failed:{sym}:{day_iso}",
                        fail_val[:200],
                    )
                _enqueue_broker_ca_retry_symbol(broker, day_iso, sym)
                continue
            # ------------------------------------------------------------------
            # Phase B: Pre-validation passed with ZERO conflicts; apply/revise/settle.
            # ------------------------------------------------------------------
            # C01: Track exact `(sym, ex_date_iso)` pairs explicitly verified with a valid non-estimated
            # `pay_date <= trading_date` in THIS fetch so empty/old-only/missing-pay_date feeds NEVER settle cash!
            sym_verified_due_events: set[tuple[str, str]] = set()
            upcoming_key = f"upcoming_corp_actions:{sym}"
            stored_upcoming: dict[str, dict[str, Any]] = {}
            if hasattr(broker, "get_metadata"):
                raw_up = broker.get_metadata(upcoming_key)
                if raw_up:
                    try:
                        parsed_up = json.loads(str(raw_up))
                        if isinstance(parsed_up, dict):
                            stored_upcoming = dict(parsed_up)
                    except Exception:
                        stored_upcoming = {}
            pre_existing_upcoming: set[str] = set(stored_upcoming.keys())
            seen_ex_dates: set[str] = set()
            upcoming_dirty = False
            had_today_ex_ref_conflict_msg = False
            reported_split_conflict_ex_dates: set[str] = set()
            for ex_d, act in valid_actions:
                ex_iso_cur = ex_d.isoformat()
                seen_ex_dates.add(ex_iso_cur)
                if ex_d > trading_date:
                    entry_up = {
                        "ex_date": ex_iso_cur,
                        "record_date": (
                            act.record_date.isoformat() if act.record_date is not None else None
                        ),
                        "cash_per_share": act.cash_per_share,
                        "split_per_share": act.split_per_share,
                        "pay_date": act.pay_date.isoformat() if act.pay_date is not None else None,
                        "bonus_tradable_date": (
                            act.bonus_tradable_date.isoformat()
                            if act.bonus_tradable_date is not None
                            else None
                        ),
                        "description": act.description,
                    }
                    if stored_upcoming.get(ex_iso_cur) != entry_up:
                        stored_upcoming[ex_iso_cur] = entry_up
                        upcoming_dirty = True
                    continue
                # Never skip within lookback_days based on `pos.opened_at`: a symbol fully sold on/after
                # ex-date and re-entered later still holds record-date dividend rights!
                # C04: Also never skip an `ex_d` that still has an unresolved PENDING receivable or lock!
                if ex_d < earliest_ex and ex_d not in pending_ex_dates:
                    if pos is None or opened_d is None or ex_d <= opened_d:
                        continue
                pay_d = act.pay_date
                bonus_d = act.bonus_tradable_date
                rec_d_cur = act.record_date
                cash_ps_cur = act.cash_per_share
                split_ps_cur = act.split_per_share
                pay_est_cur = act.pay_date_estimated or (cash_ps_cur > 0 and pay_d is None)
                cs_conflict_note = act.cross_source_conflict
                if (
                    cash_ps_cur > 0
                    and not pay_est_cur
                    and not cs_conflict_note
                    and pay_d is not None
                    and ex_d <= pay_d <= trading_date
                ):
                    sym_verified_due_events.add((sym, ex_iso_cur))
                marker = f"corp_action_applied:{sym}:{ex_iso_cur}"
                if broker.get_metadata(marker) is not None:
                    if ex_iso_cur in stored_upcoming:
                        stored_upcoming.pop(ex_iso_cur, None)
                        upcoming_dirty = True
                    # R28-A1: NEVER mutate already-applied ledger cash, cost basis, or stops when
                    # primary and backup sources actively disagree on the action's terms!
                    if cs_conflict_note:
                        msg_cs = f"{sym}({ex_iso_cur}): {cs_conflict_note}"
                        errors.append(msg_cs)
                        sym_errors.append(msg_cs)
                        continue
                    dates_done_atomically = False
                    amt_rev: dict[str, Any] | None = None
                    had_ex_ref_conflict_msg = False
                    if hasattr(broker, "reconcile_applied_corporate_action_revision"):
                        amt_rev = broker.reconcile_applied_corporate_action_revision(
                            sym,
                            ex_date=ex_d,
                            cash_per_share=cash_ps_cur,
                            split_per_share=split_ps_cur,
                            pay_date=pay_d,
                            bonus_tradable_date=bonus_d,
                            trading_date=trading_date,
                            description=act.description,
                            ex_ref_price=(norm_exref_map.get(sym) if ex_d == trading_date else None),
                        )
                        if amt_rev and amt_rev.get("dates_reconciled"):
                            dates_done_atomically = True
                        if amt_rev and amt_rev.get("updated"):
                            revised.append(amt_rev)
                        if amt_rev and isinstance(amt_rev.get("settled_receivable"), Mapping):
                            # R25-E2: Include internal conflict-release settlement in `settled_count`!
                            settled.append(dict(amt_rev["settled_receivable"]))
                        if amt_rev:
                            rev_err = amt_rev.get("error")
                            rev_ex_conf = amt_rev.get("ex_ref_conflict")
                            rev_sp_conf = amt_rev.get("split_conflict")
                            if rev_err:
                                msg = f"{sym}({ex_iso_cur}): {rev_err}"
                                errors.append(msg)
                                sym_errors.append(msg)
                                if rev_ex_conf and str(rev_ex_conf) == str(rev_err):
                                    had_ex_ref_conflict_msg = True
                                if rev_sp_conf:
                                    reported_split_conflict_ex_dates.add(ex_iso_cur)
                            if rev_ex_conf and not had_ex_ref_conflict_msg:
                                msg_erc = f"{sym}({ex_iso_cur}): {rev_ex_conf}"
                                errors.append(msg_erc)
                                sym_errors.append(msg_erc)
                                had_ex_ref_conflict_msg = True
                            if rev_sp_conf and not rev_err:
                                sp_txt = (
                                    str(rev_sp_conf)
                                    if isinstance(rev_sp_conf, str)
                                    else "已落账送转比例发生变更冲突，等待人工核对"
                                )
                                msg_sp = f"{sym}({ex_iso_cur}): {sp_txt}"
                                errors.append(msg_sp)
                                sym_errors.append(msg_sp)
                                reported_split_conflict_ex_dates.add(ex_iso_cur)
                    split_conflict_blocked = bool(amt_rev and amt_rev.get("split_conflict"))
                    if (
                        not dates_done_atomically
                        and not split_conflict_blocked
                        and hasattr(broker, "update_pending_corporate_action_dates")
                        and (pay_d is not None or bonus_d is not None)
                    ):
                        rev = broker.update_pending_corporate_action_dates(
                            sym,
                            ex_date=ex_d,
                            pay_date=pay_d,
                            bonus_tradable_date=bonus_d,
                            trading_date=trading_date,
                        )
                        if rev and rev.get("updated"):
                            revised.append(rev)
                        if rev and rev.get("error"):
                            msg = f"{sym}({ex_iso_cur}): {rev['error']}"
                            errors.append(msg)
                            sym_errors.append(msg)
                        if rev and rev.get("ex_ref_conflict") and str(rev.get("ex_ref_conflict")) != str(rev.get("error") or ""):
                            msg_erc2 = f"{sym}({ex_iso_cur}): {rev['ex_ref_conflict']}"
                            errors.append(msg_erc2)
                            sym_errors.append(msg_erc2)
                            had_ex_ref_conflict_msg = True
                    if (
                        not split_conflict_blocked
                        and hasattr(broker, "adjust_pending_orders_for_applied_corporate_actions")
                    ):
                        try:
                            broker.adjust_pending_orders_for_applied_corporate_actions(
                                trading_date,
                                symbols=[sym],
                                ex_ref_price_map=({sym: norm_exref_map[sym]} if (ex_d == trading_date and sym in norm_exref_map) else None),
                            )
                        except TypeError:
                            broker.adjust_pending_orders_for_applied_corporate_actions(
                                trading_date, symbols=[sym]
                            )
                    if ex_d == trading_date and had_ex_ref_conflict_msg:
                        had_today_ex_ref_conflict_msg = True
                    if cs_conflict_note:
                        msg_cs = f"{sym}({ex_iso_cur}): {cs_conflict_note}"
                        errors.append(msg_cs)
                        sym_errors.append(msg_cs)
                    continue
                try:
                    res = broker.apply_corporate_action(
                        sym,
                        ex_date=ex_d,
                        pay_date=pay_d,
                        record_date=rec_d_cur,
                        bonus_tradable_date=bonus_d,
                        trading_date=trading_date,
                        cash_per_share=cash_ps_cur,
                        split_per_share=split_ps_cur,
                        prior_close=(norm_prior_map.get(sym) if ex_d == trading_date else None),
                        ex_ref_price=(norm_exref_map.get(sym) if ex_d == trading_date else None),
                        description=act.description,
                        source=act.source,
                    )
                except TypeError:
                    res = broker.apply_corporate_action(
                        sym,
                        ex_date=ex_d,
                        pay_date=pay_d,
                        bonus_tradable_date=bonus_d,
                        trading_date=trading_date,
                        cash_per_share=cash_ps_cur,
                        split_per_share=split_ps_cur,
                        prior_close=(norm_prior_map.get(sym) if ex_d == trading_date else None),
                        ex_ref_price=(norm_exref_map.get(sym) if ex_d == trading_date else None),
                        description=act.description,
                        source=act.source,
                    )
                if res and res.get("applied"):
                    applied.append(res)
                if (
                    ex_iso_cur in stored_upcoming
                    and res
                    and (
                        res.get("applied")
                        or res.get("reason")
                        in {"zero_entitled_quantity", "already_applied", "already_applied_orders_updated"}
                    )
                ):
                    stored_upcoming.pop(ex_iso_cur, None)
                    upcoming_dirty = True
                if res and res.get("ex_ref_conflict"):
                    msg_er = f"{sym}({ex_iso_cur}): {res['ex_ref_conflict']}"
                    errors.append(msg_er)
                    sym_errors.append(msg_er)
                    if ex_d == trading_date:
                        had_today_ex_ref_conflict_msg = True
                if res and res.get("error") and str(res.get("error")) != str(res.get("ex_ref_conflict") or ""):
                    msg_ae = f"{sym}({ex_iso_cur}): {res['error']}"
                    errors.append(msg_ae)
                    sym_errors.append(msg_ae)
                if cs_conflict_note:
                    msg_cs = f"{sym}({ex_iso_cur}): {cs_conflict_note}"
                    errors.append(msg_cs)
                    sym_errors.append(msg_cs)

            # R4-B3 + R25-E1: Scan ALL persisted `corp_action_applied:{sym}:*` metadata rows so any
            # prior-date (`ex_date <= day_iso`) unresolved `split_revision_conflict` OR `ex_ref_conflict`
            # remains surfaced, keeps retry active, and blocks false `corp_action_checked_ok`!
            reported_ex_ref_conflict_dates: set[str] = set()
            for ex_iso_meta, meta_obj in _scan_applied_corp_action_metadata(broker, sym):
                ex_d_meta = _parse_date_any(ex_iso_meta)
                if ex_d_meta is None or ex_d_meta > trading_date:
                    continue
                sp_conf_meta = meta_obj.get("split_revision_conflict")
                if sp_conf_meta and ex_iso_meta not in reported_split_conflict_ex_dates:
                    sp_txt_meta = _format_split_revision_conflict_msg(sp_conf_meta)
                    msg_sp_meta = f"{sym}({ex_iso_meta}): {sp_txt_meta}"
                    errors.append(msg_sp_meta)
                    sym_errors.append(msg_sp_meta)
                    reported_split_conflict_ex_dates.add(ex_iso_meta)
                erc_meta = meta_obj.get("ex_ref_conflict")
                if erc_meta and ex_iso_meta != day_iso and ex_iso_meta not in reported_ex_ref_conflict_dates:
                    msg_erc_meta = f"{sym}({ex_iso_meta}): {erc_meta}"
                    if msg_erc_meta not in sym_errors:
                        errors.append(msg_erc_meta)
                        sym_errors.append(msg_erc_meta)
                    reported_ex_ref_conflict_dates.add(ex_iso_meta)
            # R37-#1: Also surface any unresolved prior-day `corp_action_sync_failed:{sym}:{ex_iso}`
            # exchange-vs-CA conflict marker (even if `ex_ref_conflict` was not yet on `meta_obj`)!
            for ex_iso_cf, cf_reason in _scan_prior_ca_sync_conflicts(broker, sym, trading_date):
                if ex_iso_cf != day_iso and ex_iso_cf not in reported_ex_ref_conflict_dates:
                    msg_cf_prev = f"{sym}({ex_iso_cf}): {cf_reason}"
                    if msg_cf_prev not in sym_errors:
                        errors.append(msg_cf_prev)
                        sym_errors.append(msg_cf_prev)
                    reported_ex_ref_conflict_dates.add(ex_iso_cf)

            # N17: Unconditionally reconcile & verify `corp_action_applied:{sym}:{day_iso}`
            # even when today's retry fetch omitted `trading_date` from `valid_actions`!
            if hasattr(broker, "get_metadata"):
                today_marker = f"corp_action_applied:{sym}:{day_iso}"
                raw_m_today = broker.get_metadata(today_marker)
                if raw_m_today:
                    try:
                        m_today_obj = json.loads(str(raw_m_today))
                    except Exception:
                        m_today_obj = None
                    if isinstance(m_today_obj, Mapping):
                        today_sp_conf = m_today_obj.get("split_revision_conflict")
                        m_after_today: Mapping[str, Any] | None = m_today_obj
                        if today_sp_conf:
                            if day_iso not in reported_split_conflict_ex_dates:
                                sp_txt_today = _format_split_revision_conflict_msg(today_sp_conf)
                                msg_sp_today = f"{sym}({day_iso}): {sp_txt_today}"
                                errors.append(msg_sp_today)
                                sym_errors.append(msg_sp_today)
                                reported_split_conflict_ex_dates.add(day_iso)
                        elif (
                            not bool(m_today_obj.get("ex_ref_from_exchange"))
                            or bool(m_today_obj.get("ex_ref_conflict"))
                            or bool(m_today_obj.get("prior_close_synthesized_from_ex_ref"))
                        ):
                            if day_iso not in seen_ex_dates and sym in norm_exref_map:
                                if hasattr(broker, "adjust_pending_orders_for_applied_corporate_actions"):
                                    try:
                                        broker.adjust_pending_orders_for_applied_corporate_actions(
                                            trading_date,
                                            symbols=[sym],
                                            ex_ref_price_map={sym: norm_exref_map[sym]},
                                        )
                                    except TypeError:
                                        broker.adjust_pending_orders_for_applied_corporate_actions(
                                            trading_date, symbols=[sym]
                                        )
                                raw_m_recheck = broker.get_metadata(today_marker)
                                try:
                                    m_recheck_obj = (
                                        json.loads(str(raw_m_recheck)) if raw_m_recheck else None
                                    )
                                except Exception:
                                    m_recheck_obj = None
                                if (
                                    isinstance(m_recheck_obj, Mapping)
                                    and not bool(m_recheck_obj.get("ex_ref_from_exchange"))
                                    and not m_recheck_obj.get("ex_ref_conflict")
                                    and not m_recheck_obj.get("split_revision_conflict")
                                    and hasattr(broker, "reconcile_applied_corporate_action_revision")
                                ):
                                    m_cash = float(m_recheck_obj.get("cash_per_share") or 0.0)
                                    m_split = float(m_recheck_obj.get("split_per_share") or 0.0)
                                    if m_cash > 0 or m_split > 0:
                                        rev_omitted = broker.reconcile_applied_corporate_action_revision(
                                            sym,
                                            ex_date=trading_date,
                                            cash_per_share=m_cash,
                                            split_per_share=m_split,
                                            pay_date=None,
                                            bonus_tradable_date=None,
                                            trading_date=trading_date,
                                            ex_ref_price=norm_exref_map[sym],
                                        )
                                        if (
                                            rev_omitted
                                            and rev_omitted.get("ex_ref_conflict")
                                            and not had_today_ex_ref_conflict_msg
                                        ):
                                            msg_erc_om = f"{sym}({day_iso}): {rev_omitted['ex_ref_conflict']}"
                                            errors.append(msg_erc_om)
                                            sym_errors.append(msg_erc_om)
                                            had_today_ex_ref_conflict_msg = True
                            raw_m_after_today = broker.get_metadata(today_marker)
                            try:
                                parsed_after_today = (
                                    json.loads(str(raw_m_after_today)) if raw_m_after_today else None
                                )
                                m_after_today = (
                                    parsed_after_today
                                    if isinstance(parsed_after_today, Mapping)
                                    else None
                                )
                            except Exception:
                                m_after_today = None
                        if (
                            not had_today_ex_ref_conflict_msg
                            and isinstance(m_after_today, Mapping)
                            and m_after_today.get("ex_ref_conflict")
                            and not bool(m_after_today.get("ex_ref_from_exchange"))
                        ):
                            msg_persisted = f"{sym}({day_iso}): {m_after_today['ex_ref_conflict']}"
                            errors.append(msg_persisted)
                            sym_errors.append(msg_persisted)
                            had_today_ex_ref_conflict_msg = True

            def _is_upcoming_postponed(
                u_ex_d: date,
                u_entry: Any,
                other_pre_existing: set[str],
                consumed_replacements: set[str],
            ) -> str | None:
                u_rec_d = (
                    _parse_date_any(u_entry.get("record_date"))
                    if isinstance(u_entry, Mapping)
                    else None
                )
                u_cash = (
                    float(u_entry.get("cash_per_share") or 0.0)
                    if isinstance(u_entry, Mapping)
                    else 0.0
                )
                u_split = (
                    float(u_entry.get("split_per_share") or 0.0)
                    if isinstance(u_entry, Mapping)
                    else 0.0
                )
                u_desc = (
                    str(u_entry.get("description") or "").strip()
                    if isinstance(u_entry, Mapping)
                    else ""
                )

                def _terms_match(
                    cand_ex: date,
                    cand_rec: date | None,
                    cand_cash: float,
                    cand_split: float,
                    cand_desc: str = "",
                ) -> bool:
                    cand_iso = cand_ex.isoformat()
                    if cand_iso in other_pre_existing or cand_iso in consumed_replacements:
                        return False
                    c_desc = str(cand_desc or "").strip()
                    if u_rec_d is not None and cand_rec is not None:
                        if cand_rec == u_rec_d:
                            return True
                        rec_delta = (cand_rec - u_rec_d).days
                        if rec_delta < 0 or rec_delta > 14:
                            return False
                        if u_desc and c_desc and u_desc != c_desc:
                            return False
                    elif u_desc and c_desc and u_desc != c_desc:
                        return False
                    if (u_cash > 0 or u_split > 0) and (
                        abs(cand_cash - u_cash) <= 1e-4 and abs(cand_split - u_split) <= 1e-4
                    ):
                        return (cand_ex - u_ex_d).days <= 14
                    return False

                for rep_ex_d, rep_act in valid_actions:
                    if u_ex_d < rep_ex_d <= u_ex_d + timedelta(days=30):
                        if _terms_match(
                            rep_ex_d,
                            rep_act.record_date,
                            rep_act.cash_per_share,
                            rep_act.split_per_share,
                            rep_act.description,
                        ):
                            return rep_ex_d.isoformat()
                if hasattr(broker, "get_metadata"):
                    for d_off in range(1, 31):
                        cand_d = u_ex_d + timedelta(days=d_off)
                        cand_iso = cand_d.isoformat()
                        if cand_iso in other_pre_existing or cand_iso in consumed_replacements:
                            continue
                        raw_m = broker.get_metadata(f"corp_action_applied:{sym}:{cand_iso}")
                        if not raw_m:
                            continue
                        try:
                            m_obj = json.loads(str(raw_m))
                        except Exception:
                            m_obj = None
                        if isinstance(m_obj, Mapping):
                            m_rec = _parse_date_any(m_obj.get("record_date"))
                            m_cash = float(m_obj.get("cash_per_share") or 0.0)
                            m_split = float(m_obj.get("split_per_share") or 0.0)
                            m_desc = str(m_obj.get("description") or "")
                            if _terms_match(cand_d, m_rec, m_cash, m_split, m_desc):
                                return cand_iso
                return None

            # Cross-check any previously announced upcoming event due <= trading_date that vanished
            # from today's feed (e.g. structurally valid ETF dividend table missing the latest row!).
            consumed_replacements: set[str] = set()
            for u_ex_iso in sorted(stored_upcoming.keys(), reverse=True):
                u_entry = stored_upcoming.get(u_ex_iso)
                u_ex_d = _parse_date_any(u_ex_iso)
                if u_ex_d is None or u_ex_d < earliest_ex:
                    stored_upcoming.pop(u_ex_iso, None)
                    upcoming_dirty = True
                    continue
                other_pre_existing = pre_existing_upcoming - {u_ex_iso}
                if u_ex_d > trading_date:
                    if u_ex_iso not in seen_ex_dates:
                        rep_ex_iso = _is_upcoming_postponed(
                            u_ex_d, u_entry, other_pre_existing, consumed_replacements
                        )
                        if rep_ex_iso:
                            consumed_replacements.add(rep_ex_iso)
                            stored_upcoming.pop(u_ex_iso, None)
                            upcoming_dirty = True
                    continue
                if broker.get_metadata(f"corp_action_applied:{sym}:{u_ex_iso}") is not None:
                    stored_upcoming.pop(u_ex_iso, None)
                    upcoming_dirty = True
                    continue
                if u_ex_iso not in seen_ex_dates:
                    rep_ex_iso = _is_upcoming_postponed(
                        u_ex_d, u_entry, other_pre_existing, consumed_replacements
                    )
                    if rep_ex_iso:
                        consumed_replacements.add(rep_ex_iso)
                        stored_upcoming.pop(u_ex_iso, None)
                        upcoming_dirty = True
                        continue
                    msg = (
                        f"{sym}({u_ex_iso}): 先前已公告的待除权除息事件在今日分红表中缺失，暂不标记已核验并等待复查"
                    )
                    errors.append(msg)
                    sym_errors.append(msg)
            if upcoming_dirty and hasattr(broker, "set_metadata"):
                if stored_upcoming:
                    broker.set_metadata(upcoming_key, json.dumps(stored_upcoming, ensure_ascii=False))
                elif hasattr(broker, "delete_metadata"):
                    broker.delete_metadata(upcoming_key)
                else:
                    broker.set_metadata(upcoming_key, "{}")
            # P0-11: NEVER let a stale-but-structurally-valid feed (e.g. delayed EastMoney ETF F10 table)
            # silently wipe an active `exchange_prev_close_conflict:` / `buy_signal_prev_close_conflict:`
            # until the actual `corp_action_applied:{sym}:{day_iso}` record has landed!
            if (
                has_exchange_conflict
                and hasattr(broker, "get_metadata")
                and broker.get_metadata(f"corp_action_applied:{sym}:{day_iso}") is None
            ):
                msg = (
                    f"{sym}({day_iso}): 交易所昨收已提示除权冲突({prior_fail_raw})，"
                    "但权息源尚未返回今日除权记录，保持重试"
                )
                errors.append(msg)
                sym_errors.append(msg)
            # R28-A3: Preserve active `applied_ca_[buy_]prev_close_conflict:` until either a terms
            # revision or a matching same-day exchange `ex_ref_price` explicitly clears it!
            if (
                has_applied_exchange_conflict
                and hasattr(broker, "get_metadata")
                and str(broker.get_metadata(f"corp_action_sync_failed:{sym}:{day_iso}") or "") == prior_fail_raw
            ):
                msg_ac = (
                    f"{sym}({day_iso}): 已落账除权与交易所昨收存在冲突({prior_fail_raw})，"
                    "尚未经条款修订或匹配昨收确认，保持重试"
                )
                errors.append(msg_ac)
                sym_errors.append(msg_ac)
            # C01 + N01: Settle ONLY receivables explicitly verified in THIS fetch (`sym_verified_due_events`)
            # when `sym` had ZERO data/conflict errors — decoupled from `unresolved_corporate_action_deficits`
            # so a verified due dividend CAN arrive and cure an existing cash deficit!
            if not sym_errors and sym_verified_due_events and hasattr(broker, "settle_due_corporate_receivables"):
                try:
                    settled_sym = broker.settle_due_corporate_receivables(
                        trading_date,
                        symbols=[sym],
                        verified_events=sym_verified_due_events,
                    )
                except TypeError:
                    settled_sym = broker.settle_due_corporate_receivables(
                        trading_date, symbols=[sym]
                    )
                if settled_sym:
                    settled.extend(settled_sym)
            # N12: If `sym` still holds any confirmed-date PENDING receivable due <= trading_date that
            # did NOT receive verified due confirmation in THIS fetch, keep it pending and schedule retry!
            _record_unverified_due_for_sym(sym, sym_errs=sym_errors)
            # P1-11 & N01: Re-check unresolved cash deficits AFTER verified dividend settlement so a
            # genuinely remaining negative balance still blocks `checked_ok` and new AUTO buys.
            if hasattr(broker, "unresolved_corporate_action_deficits"):
                deficits = broker.unresolved_corporate_action_deficits(symbol=sym)
                for def_msg in deficits:
                    errors.append(def_msg)
                    sym_errors.append(def_msg)
            if sym_errors:
                if hasattr(broker, "delete_metadata"):
                    broker.delete_metadata(f"corp_action_checked_ok:{sym}:{day_iso}")
                if hasattr(broker, "set_metadata"):
                    fail_val = (
                        prior_fail_raw
                        if (
                            (
                                has_exchange_conflict
                                and (
                                    not hasattr(broker, "get_metadata")
                                    or broker.get_metadata(f"corp_action_applied:{sym}:{day_iso}") is None
                                )
                            )
                            or (
                                has_applied_exchange_conflict
                                and hasattr(broker, "get_metadata")
                                and str(broker.get_metadata(f"corp_action_sync_failed:{sym}:{day_iso}") or "") == prior_fail_raw
                            )
                        )
                        else "; ".join(sym_errors)[:200]
                    )
                    broker.set_metadata(
                        f"corp_action_sync_failed:{sym}:{day_iso}",
                        fail_val[:200],
                    )
                _enqueue_broker_ca_retry_symbol(broker, day_iso, sym)
            else:
                # R28-A4: If a concurrent conflict advanced `corp_action_retry_ver:{day_iso}:{sym}`
                # while HTTP prefetch was in flight, DO NOT wipe `corp_action_sync_failed`, DO NOT
                # certify `corp_action_checked_ok`, and DO NOT drop `sym` from the retry queue!
                ver_advanced_sym = False
                if (
                    pre_sym_retry_vers is not None
                    and hasattr(broker, "ca_retry_versions_snapshot")
                ):
                    try:
                        cur_vers_now = broker.ca_retry_versions_snapshot(day_iso)
                        if int(cur_vers_now.get(sym, 0)) > int(pre_sym_retry_vers.get(sym, 0)):
                            ver_advanced_sym = True
                    except Exception:
                        ver_advanced_sym = False
                if ver_advanced_sym:
                    if sym not in retry_version_advanced_symbols:
                        retry_version_advanced_symbols.append(sym)
                else:
                    verified_syms.append(sym)
                    if hasattr(broker, "delete_metadata"):
                        broker.delete_metadata(f"corp_action_sync_failed:{sym}:{day_iso}")
                    if hasattr(broker, "set_metadata"):
                        from .paper_broker import replay_time as _rt_ok

                        _ok_raw = _rt_ok.get()
                        if _ok_raw is not None:
                            _ok_dt = (
                                _ok_raw.astimezone(_CN_TZ).replace(tzinfo=None)
                                if _ok_raw.tzinfo is not None
                                else _ok_raw
                            )
                        else:
                            _ok_dt = datetime.now(_CN_TZ).replace(tzinfo=None)
                        broker.set_metadata(
                            f"corp_action_checked_ok:{sym}:{day_iso}",
                            _ok_dt.isoformat(timespec="seconds"),
                        )
                        # R37-#2: Once CA check confirms cleanly with zero errors on `day_iso`,
                        # prune any unofficial-basis (`official_basis=False`) provisional ex-div
                        # entry for `day_iso` so stale intraday-close drift cannot linger!
                        if hasattr(broker, "get_metadata") and hasattr(broker, "delete_metadata"):
                            raw_pa_ok = broker.get_metadata(f"prov_ex_div_active:{sym}")
                            if raw_pa_ok:
                                try:
                                    pa_ok_obj = json.loads(str(raw_pa_ok))
                                    if (
                                        isinstance(pa_ok_obj, dict)
                                        and not bool(pa_ok_obj.get("official_basis"))
                                        and isinstance(pa_ok_obj.get("events"), dict)
                                        and day_iso in pa_ok_obj["events"]
                                    ):
                                        pa_ok_evs = dict(pa_ok_obj["events"])
                                        pa_ok_evs.pop(day_iso, None)
                                        if pa_ok_evs:
                                            comb_ok = 1.0
                                            for fv_ok in pa_ok_evs.values():
                                                comb_ok *= float(fv_ok)
                                            pa_ok_obj["events"] = pa_ok_evs
                                            pa_ok_obj["ex_date"] = max(pa_ok_evs.keys())
                                            pa_ok_obj["factor"] = round(comb_ok, 10)
                                            broker.set_metadata(
                                                f"prov_ex_div_active:{sym}",
                                                json.dumps(pa_ok_obj, ensure_ascii=False),
                                            )
                                        else:
                                            broker.delete_metadata(f"prov_ex_div_active:{sym}")
                                except Exception:
                                    pass
                    # R28-A5: Keep symbols still holding estimated `pay_date_estimated=1` or
                    # `release_date_estimated=1` in the retry queue instead of evicting them!
                    if _symbol_has_unconfirmed_dates(broker, sym):
                        if sym not in unconfirmed_date_symbols:
                            unconfirmed_date_symbols.append(sym)
                        _enqueue_broker_ca_retry_symbol(broker, day_iso, sym)
                    elif hasattr(broker, "remove_ca_retry_symbols"):
                        try:
                            broker.remove_ca_retry_symbols(
                                day_iso, [sym], snapshot_versions=pre_sym_retry_vers
                            )
                        except TypeError:
                            broker.remove_ca_retry_symbols(day_iso, [sym])
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{sym}: {exc}")
            _record_unverified_due_for_sym(sym, sym_errs=None)
            if hasattr(broker, "delete_metadata"):
                broker.delete_metadata(f"corp_action_checked_ok:{sym}:{day_iso}")
            if hasattr(broker, "set_metadata"):
                exc_fail_val = (
                    prior_fail_raw
                    if (
                        has_exchange_conflict
                        and (
                            not hasattr(broker, "get_metadata")
                            or broker.get_metadata(f"corp_action_applied:{sym}:{day_iso}") is None
                        )
                    )
                    else str(exc)
                )
                broker.set_metadata(f"corp_action_sync_failed:{sym}:{day_iso}", exc_fail_val[:200])
            _enqueue_broker_ca_retry_symbol(broker, day_iso, sym)
            continue

    unconfirmed_dates_count = (
        int(broker.unconfirmed_corporate_action_count())
        if hasattr(broker, "unconfirmed_corporate_action_count")
        else 0
    ) + extra_unconfirmed_due_count

    if hasattr(broker, "record_holding_snapshot"):
        # P0-1: NEVER seal an official `'close'` snapshot from CA sync unless explicitly requested
        # AFTER official closing marks are confirmed; default to `'preopen'` so a late post-close
        # CA retry can never freeze a stale 14:55 price as official close!
        eff_phase = "close" if str(snapshot_phase or "").strip().lower() == "close" else "preopen"
        try:
            from .paper_broker import replay_time as _rt

            cur_dt = _rt.get() or datetime.now(_CN_TZ).replace(tzinfo=None)
            broker.record_holding_snapshot(trading_date, phase=eff_phase, recorded_at=cur_dt)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"holding_snapshot({eff_phase}): {exc}")

    return {
        "trading_date": trading_date.isoformat(),
        "checked_symbols": checked,
        "revised_count": len(revised),
        "revised": revised,
        "settled_count": len(settled),
        "settled": settled,
        "applied_count": len(applied),
        "applied": applied,
        "unconfirmed_dates_count": unconfirmed_dates_count,
        "unconfirmed_date_symbols": sorted(set(unconfirmed_date_symbols)),
        "unverified_due_symbols": sorted(set(unverified_due_symbols)),
        "retry_version_advanced_symbols": sorted(set(retry_version_advanced_symbols)),
        "errors": errors,
    }
