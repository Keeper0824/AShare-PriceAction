"""Live intraday tick audit recorder and post-close 3-way reconciliation engine.

Design principles:
1. Zero interference with live matching: all file I/O is lightweight, append-only,
   and wrapped defensively so an audit disk glitch can NEVER block or alter orders.
2. Complete forensic provenance under `data/live_audit/YYYY-MM-DD/`:
   - `pre_open_db.sqlite` + `pre_open_state.json`: atomic SQLite online backup
     captured once before the first intraday tick of each trading day.
   - `ticks.jsonl`: per-tick request timings, raw Tencent/Eastmoney feed trace,
     matching-valid quotes, symbol sort order, F8 open-sentiment state, pre/post
     cash & ETF valuation, order state transitions, new trades, deferred queue
     state, and isolated per-symbol warnings.
   - `reconciliation.json` + `reconciliation.md`: post-close 3-way replay
     (1. exact live-poll replay vs live DB, 2. 1-minute downsampled replay,
     3. stressed slippage/latency/drop replay) pinpointing first divergence.
"""
from __future__ import annotations

import bisect
from contextlib import ExitStack, closing
import gc
import inspect
import json
import math
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import urllib.request
from dataclasses import asdict, fields
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from .bear_cash_sleeve import BearCashSleeveConfig
from .config import PaperTradingSettings, load_config
from .data import FetchResult, normalize_symbol
from .dragon_ultrashort import DragonUltrashortConfig
from .execution_guards import price_band
from .market_feeds import _quote_fields_within_band, is_quote_matching_valid, cumulative_vwap, valid_close_mark
from .models import Bar
from .open_sentiment_brake import watchlist_fingerprint
from .paper_broker import PaperBroker, PaperTradingError, _broker_symbol, is_t0_etf_symbol, replay_time
from .portfolio_router import STRICT_CASH_GATE_PROFILE
from .realtime import RealtimeQuote, cn_now_naive, is_cn_trading_day, is_stock_closing_call_auction, order_matching_session_open
from .universe import is_etf_symbol


def _connect_ro(path: Path | str, *, timeout: float = 20.0) -> sqlite3.Connection:
    """Open a read-only SQLite connection using an RFC-escaped file:// URI and 20s timeout."""
    uri = f"{Path(path).resolve().as_uri()}?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=timeout)


def _replace_with_retry(src: Path | str, dst: Path | str) -> None:
    """Atomic `os.replace` with short Windows retry backoff for transient PermissionError."""
    last_perm_err: PermissionError | None = None
    for attempt in range(5):
        try:
            os.replace(src, dst)
            return
        except PermissionError as exc:
            last_perm_err = exc
            if attempt < 4:
                time.sleep(0.01 * (2**attempt))
    if last_perm_err is not None:
        raise last_perm_err


def _safe_float(val: Any, default: float = 0.0) -> float:
    if isinstance(val, bool):
        return default
    try:
        out = float(val)
        return out if math.isfinite(out) else default
    except (TypeError, ValueError, OverflowError):
        return default


def _split_cash_notice(event: Mapping[str, Any]) -> dict[str, Any]:
    """Keep reported terms separate from the booked dividend, including an explicit zero."""
    fields = ("reported_cash_per_share", "postponed_pay_date", "cash_disputed")
    return {key: event[key] for key in fields if key in event}


def _canon_sym(raw: Any) -> str:
    """Canonical 6-digit broker security code (strips sh/sz/bj prefixes/suffixes)."""
    s = str(raw or "").strip()
    if not s:
        return ""
    return _broker_symbol(s) or normalize_symbol(s) or s


def _norm_f8_for_key(raw_f8_obj: Mapping[str, Any]) -> dict[str, Any]:
    norm_o = dict(raw_f8_obj)
    if norm_o.get("top7_triggered") is None and isinstance(norm_o.get("top7"), Mapping):
        t7_s = norm_o["top7"]
        if t7_s.get("triggered") is not None:
            norm_o["top7_triggered"] = bool(t7_s["triggered"])
    if norm_o.get("open_down_triggered") is None and isinstance(
        norm_o.get("breadth"), Mapping
    ):
        br_s = norm_o["breadth"]
        if br_s.get("triggered") is not None:
            norm_o["open_down_triggered"] = bool(br_s["triggered"])
    return norm_o


def _f8_snapshot_key(raw_f8_obj: Mapping[str, Any]) -> str:
    return json.dumps(_norm_f8_for_key(raw_f8_obj), sort_keys=True, ensure_ascii=False)


def _quote_vwap(quote: Any) -> float | None:
    """Compute unit-safe intraday VWAP from a RealtimeQuote or recorded quote dict.

    Matches `dashboard._quote_intraday_vwap` (handles volume in lots OR shares).
    """
    getter = (
        (lambda k: quote.get(k))
        if isinstance(quote, Mapping)
        else (lambda k: getattr(quote, k, None))
    )
    price = _safe_float(getter("price"))
    vol = _safe_float(getter("volume"))
    amt = _safe_float(getter("amount"))
    return cumulative_vwap(price, vol, amt, _safe_float(getter("low")), _safe_float(getter("high")))


def _broker_db_path(broker: Any) -> Path | None:
    raw = getattr(broker, "database_path", None) or getattr(broker, "db_path", None)
    if not raw:
        return None
    p = Path(raw)
    return p if p.exists() else None


def _snapshot_broker_brief(broker: Any) -> dict[str, Any]:
    """Read compact read-only state from PaperBroker without mutating anything."""
    db_path = _broker_db_path(broker)
    if db_path is None:
        return {}
    conn = _connect_ro(db_path)
    conn.row_factory = sqlite3.Row
    try:
        acct = conn.execute("SELECT cash, initial_cash FROM account WHERE id=1").fetchone()
        cash = float(acct["cash"]) if acct else 0.0
        receivable = 0.0
        try:
            rec_row = conn.execute(
                "SELECT COALESCE(SUM(amount), 0) AS total FROM corporate_action_receivables WHERE status='PENDING'"
            ).fetchone()
            receivable = float(rec_row["total"] or 0.0) if rec_row else 0.0
        except sqlite3.OperationalError:
            receivable = 0.0
        pos_rows = conn.execute(
            "SELECT symbol, quantity, avg_cost, last_price, strategy FROM positions ORDER BY symbol"
        ).fetchall()
        etf_mv = 0.0
        stock_mv = 0.0
        for r in pos_rows:
            val = float(r["quantity"]) * float(r["last_price"] or r["avg_cost"] or 0.0)
            if is_etf_symbol(str(r["symbol"])):
                etf_mv += val
            else:
                stock_mv += val
        orders = [
            {
                "id": int(r["id"]),
                "symbol": str(r["symbol"]),
                "side": str(r["side"]),
                "strategy": str(r["strategy"] or ""),
                "source": str(r["source"] or ""),
                "status": str(r["status"]),
                "quantity": int(r["quantity"]),
                "requested_price": _safe_float(r["requested_price"]),
                "message": str(r["message"] or ""),
            }
            for r in conn.execute(
                "SELECT id, symbol, side, strategy, source, status, quantity, requested_price, message "
                "FROM orders ORDER BY id"
            ).fetchall()
        ]
        max_trade_row = conn.execute("SELECT COALESCE(MAX(id), 0) AS mx FROM trades").fetchone()
        max_trade_id = int(max_trade_row["mx"]) if max_trade_row else 0
        deferred_row = conn.execute(
            "SELECT value FROM metadata WHERE key='deferred_buy_orders_state'"
        ).fetchone()
        deferred_state: Any = None
        if deferred_row and deferred_row["value"]:
            try:
                deferred_state = json.loads(str(deferred_row["value"]))
            except Exception:
                deferred_state = str(deferred_row["value"])
        return {
            "cash": round(cash, 2),
            "dividend_receivable": round(receivable, 2),
            "etf_mv": round(etf_mv, 2),
            "stock_mv": round(stock_mv, 2),
            "equity": round(cash + receivable + etf_mv + stock_mv, 2),
            "position_count": len(pos_rows),
            "pending_count": sum(1 for o in orders if o["status"] in ("PENDING", "NEW")),
            "orders": orders,
            "max_trade_id": max_trade_id,
            "deferred_state": deferred_state,
        }
    finally:
        conn.close()


def _fetch_trades_after(broker: Any, after_trade_id: int) -> list[dict[str, Any]]:
    db_path = _broker_db_path(broker)
    if db_path is None:
        return []
    conn = _connect_ro(db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT id, order_id, symbol, side, quantity, price, commission, stamp_duty, "
            "traded_at, strategy, reason FROM trades WHERE id > ? ORDER BY id",
            (int(after_trade_id),),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _diff_orders(
    pre_orders: Sequence[Mapping[str, Any]],
    post_orders: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    pre_map = {int(o["id"]): o for o in pre_orders}
    transitions: list[dict[str, Any]] = []
    for o in post_orders:
        oid = int(o["id"])
        prev = pre_map.get(oid)
        if prev is None:
            transitions.append(
                {
                    "id": oid,
                    "symbol": o["symbol"],
                    "side": o["side"],
                    "strategy": o["strategy"],
                    "event": "created",
                    "old_status": None,
                    "new_status": o["status"],
                    "old_qty": None,
                    "new_qty": o["quantity"],
                    "message": o["message"],
                }
            )
        elif (
            prev["status"] != o["status"]
            or prev["quantity"] != o["quantity"]
            or prev["message"] != o["message"]
        ):
            transitions.append(
                {
                    "id": oid,
                    "symbol": o["symbol"],
                    "side": o["side"],
                    "strategy": o["strategy"],
                    "event": "updated",
                    "old_status": prev["status"],
                    "new_status": o["status"],
                    "old_qty": prev["quantity"],
                    "new_qty": o["quantity"],
                    "message": o["message"],
                }
            )
    return transitions


def _read_broker_corp_action_state(
    db_path: Path | None,
) -> tuple[
    dict[str, dict[str, Any]],
    dict[tuple[str, str], dict[str, Any]],
    dict[tuple[str, str], tuple[str, int]],
    dict[tuple[str, str], tuple[str, int]],
]:
    """Read applied CA metadata, settled receivables, pending pay_dates, and locked bonus dates (read-only)."""
    if db_path is None or not db_path.exists():
        return {}, {}, {}, {}
    conn = _connect_ro(db_path)
    conn.row_factory = sqlite3.Row
    try:
        applied: dict[str, dict[str, Any]] = {}
        for r in conn.execute("SELECT key, value FROM metadata WHERE key LIKE 'corp_action_applied:%'").fetchall():
            try:
                applied[str(r["key"])] = json.loads(str(r["value"] or "{}"))
            except Exception:
                continue
        settled: dict[tuple[str, str], dict[str, Any]] = {}
        pending_pay: dict[tuple[str, str], tuple[str, int]] = {}
        applied_ts_by_key: dict[tuple[str, str], str] = {}
        try:
            cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(corporate_action_receivables)").fetchall()
            }
            if cols:
                est_expr = "COALESCE(pay_date_estimated, 0)" if "pay_date_estimated" in cols else "0"
                sat_expr = "settled_at" if "settled_at" in cols else "NULL"
                amt_expr = "amount" if "amount" in cols else "0.0"
                cat_expr = "created_at" if "created_at" in cols else "NULL"
                for r in conn.execute(
                    f"SELECT symbol, ex_date, pay_date, status, {est_expr} AS est, "
                    f"{sat_expr} AS settled_at, {amt_expr} AS amount, {cat_expr} AS created_at "
                    f"FROM corporate_action_receivables"
                ).fetchall():
                    k = (str(r["symbol"]), str(r["ex_date"]))
                    pay_s = str(r["pay_date"] or "")
                    est_i = int(r["est"] or 0)
                    if r["created_at"] and k not in applied_ts_by_key:
                        applied_ts_by_key[k] = str(r["created_at"])
                    if str(r["status"]).upper() == "SETTLED":
                        settled[k] = {
                            "symbol": k[0],
                            "ex_date": k[1],
                            "pay_date": pay_s,
                            "settled_at": str(r["settled_at"]) if r["settled_at"] else None,
                            "amount": round(_safe_float(r["amount"]), 2),
                            "pay_date_estimated": est_i,
                        }
                    else:
                        pending_pay[k] = (pay_s, est_i)
        except sqlite3.OperationalError:
            pass
        locked_bonus: dict[tuple[str, str], tuple[str, int]] = {}
        try:
            bcols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(locked_bonus_shares)").fetchall()
            }
            if bcols:
                best_expr = "COALESCE(release_date_estimated, 0)" if "release_date_estimated" in bcols else "0"
                bcat_expr = "created_at" if "created_at" in bcols else "NULL"
                for r in conn.execute(
                    f"SELECT symbol, ex_date, release_date, {best_expr} AS est, {bcat_expr} AS created_at "
                    f"FROM locked_bonus_shares"
                ).fetchall():
                    bk = (str(r["symbol"]), str(r["ex_date"]))
                    locked_bonus[bk] = (
                        str(r["release_date"] or ""),
                        int(r["est"] or 0),
                    )
                    if r["created_at"] and bk not in applied_ts_by_key:
                        applied_ts_by_key[bk] = str(r["created_at"])
        except sqlite3.OperationalError:
            pass
        for meta_obj in applied.values():
            if not isinstance(meta_obj, dict) or meta_obj.get("applied_at"):
                continue
            sym_a = str(meta_obj.get("symbol") or "")
            ex_a = str(meta_obj.get("ex_date") or "")
            if sym_a and ex_a and (sym_a, ex_a) in applied_ts_by_key:
                meta_obj["applied_at"] = applied_ts_by_key[(sym_a, ex_a)]
        return applied, settled, pending_pay, locked_bonus
    finally:
        conn.close()


def _read_broker_ca_guard_metadata(db_path: Path | None) -> dict[str, str]:
    """Read N67/N17/R13-C8 CA guard metadata (`upcoming_corp_actions:*`, `corp_action_sync_failed:*`, `corp_action_checked_ok:*`)."""
    if db_path is None or not db_path.exists():
        return {}
    conn = _connect_ro(db_path)
    conn.row_factory = sqlite3.Row
    try:
        out: dict[str, str] = {}
        for r in conn.execute(
            "SELECT key, value FROM metadata "
            "WHERE key LIKE 'upcoming_corp_actions:%' "
            "OR key LIKE 'corp_action_sync_failed:%' "
            "OR key LIKE 'corp_action_checked_ok:%'"
        ).fetchall():
            if r["key"] is not None and r["value"] is not None:
                out[str(r["key"])] = str(r["value"])
        return out
    except sqlite3.OperationalError:
        return {}
    finally:
        conn.close()


_DATETIME_TYPE = datetime


def _sanitize_audit_json(value: Any) -> Any:
    """R32-A10/B11: Recursively convert non-finite floats (`NaN`/`Inf`/`-Inf`) to `None`
    so JSONL records and `reconciliation.json` are always strict RFC 8259 JSON."""
    # Quotes and their nested provider traces share the same ISO wire format
    # in the SQLite close outbox and JSONL. Preserve the offset and fractions.
    if isinstance(value, _DATETIME_TYPE):
        return value.isoformat()
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(k): _sanitize_audit_json(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_audit_json(v) for v in value]
    if isinstance(value, tuple):
        return [_sanitize_audit_json(v) for v in value]
    return value


def _append_jsonl_record(path: Path, record: Mapping[str, Any]) -> None:
    """Append one strict RFC 8259 JSONL record with fsync crash safety (R32-A10/B11)."""
    needs_leading_newline = False
    if path.exists():
        try:
            if path.stat().st_size > 0:
                with path.open("rb") as rfh:
                    rfh.seek(-1, os.SEEK_END)
                    needs_leading_newline = rfh.read(1) != b"\n"
        except OSError:
            needs_leading_newline = False
    safe_record = _sanitize_audit_json(dict(record))
    payload_line = json.dumps(safe_record, ensure_ascii=False, allow_nan=False) + "\n"
    with path.open("a", encoding="utf-8") as fh:
        if needs_leading_newline:
            fh.write("\n")
        fh.write(payload_line)
        fh.flush()
        try:
            os.fsync(fh.fileno())
        except OSError:
            pass


class LiveAuditRecorder:
    """Append-only intraday quote & execution audit recorder."""

    def __init__(self, base_dir: Path | str) -> None:
        self.base_dir = Path(base_dir)
        self._lock = threading.RLock()
        self._tick_seq_by_day: dict[str, int] = {}
        self._pre_open_captured_days: set[str] = set()
        self._seen_ca_applied_by_day: dict[str, dict[str, dict[str, Any]]] = {}
        self._seen_ca_settled_by_day: dict[str, set[tuple[str, str]]] = {}
        self._seen_ca_pending_pay_by_day: dict[str, dict[tuple[str, str], tuple[str, int]]] = {}
        self._seen_ca_locked_bonus_by_day: dict[str, dict[tuple[str, str], tuple[str, int]]] = {}
        self._seen_ca_guard_meta_by_day: dict[str, dict[str, str]] = {}
        self._last_f8_watchlist_key_by_day: dict[str, str] = {}
        self._last_f8_key_by_day: dict[str, str] = {}
        self._last_recorded_trade_id_by_day: dict[str, int] = {}
        self._day_mutation_seq: dict[str, int] = {}
        self._last_recorded_orders_by_day: dict[str, list[dict[str, Any]]] = {}

    def reset_day_baselines(self, day_iso: str) -> None:
        """R12-C8: Clear per-day CA/F8/order/trade baselines after an intraday `reset_account`."""
        with self._lock:
            self._seen_ca_applied_by_day[day_iso] = {}
            self._seen_ca_settled_by_day[day_iso] = set()
            self._seen_ca_pending_pay_by_day[day_iso] = {}
            self._seen_ca_locked_bonus_by_day[day_iso] = {}
            self._seen_ca_guard_meta_by_day[day_iso] = {}
            self._last_f8_watchlist_key_by_day.pop(day_iso, None)
            self._last_f8_key_by_day.pop(day_iso, None)
            self._last_recorded_trade_id_by_day[day_iso] = 0
            self._last_recorded_orders_by_day[day_iso] = []

    def _commit_audit_record_state(
        self,
        day_iso: str,
        post_state: Mapping[str, Any] | None,
        *,
        cutoff_active: bool = False,
        surviving_transitions: Sequence[Mapping[str, Any]] | None = None,
    ) -> None:
        """Advance monotonic per-day write counter & cache latest recorded orders (caller holds `self._lock`)."""
        self._day_mutation_seq[day_iso] = self._day_mutation_seq.get(day_iso, 0) + 1
        if not (isinstance(post_state, Mapping) and "orders" in post_state):
            return
        if not cutoff_active:
            self._last_recorded_orders_by_day[day_iso] = [
                dict(o) for o in (post_state.get("orders") or ()) if isinstance(o, Mapping)
            ]
            return
        # R11-C2: When a post-close cutoff filtered out >=15:00 transitions, advance
        # `_last_recorded_orders_by_day` ONLY by transitions that survived the cutoff.
        if day_iso not in self._last_recorded_orders_by_day:
            return
        merged: dict[int, dict[str, Any]] = {
            int(o["id"]): dict(o)
            for o in self._last_recorded_orders_by_day[day_iso]
            if isinstance(o, Mapping) and o.get("id") is not None
        }
        post_by_id: dict[int, dict[str, Any]] = {
            int(o["id"]): dict(o)
            for o in (post_state.get("orders") or ())
            if isinstance(o, Mapping) and o.get("id") is not None
        }
        for tr in surviving_transitions or ():
            if not isinstance(tr, Mapping) or tr.get("id") is None:
                continue
            oid = int(tr["id"])
            if oid in post_by_id:
                merged[oid] = dict(post_by_id[oid])
            else:
                cur_o = merged.get(oid)
                if cur_o is None:
                    merged[oid] = {
                        "id": oid,
                        "symbol": str(tr.get("symbol") or ""),
                        "side": str(tr.get("side") or ""),
                        "strategy": str(tr.get("strategy") or ""),
                        "source": "",
                        "status": str(tr.get("new_status") or ""),
                        "quantity": int(tr.get("new_qty") or 0),
                        "requested_price": 0.0,
                        "message": str(tr.get("message") or ""),
                    }
                else:
                    if tr.get("new_status") is not None:
                        cur_o["status"] = str(tr["new_status"])
                    if tr.get("new_qty") is not None:
                        cur_o["quantity"] = int(tr["new_qty"])
                    if "message" in tr and tr.get("message") is not None:
                        cur_o["message"] = str(tr["message"])
        self._last_recorded_orders_by_day[day_iso] = [
            merged[k] for k in sorted(merged)
        ]

    @staticmethod
    def _filter_transitions_and_trades_by_cutoff(
        broker: Any,
        day_iso: str,
        cutoff_iso: str | None,
        transitions: list[dict[str, Any]],
        new_trades: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Drop order transitions / trades timestamped strictly after `cutoff_iso` on `day_iso`."""
        if not cutoff_iso:
            return transitions, new_trades
        if transitions:
            db_p_tr = _broker_db_path(broker)
            if db_p_tr is not None and db_p_tr.exists():
                tr_ids = [
                    int(tr["id"])
                    for tr in transitions
                    if isinstance(tr, Mapping) and tr.get("id") is not None
                ]
                if tr_ids:
                    c_tr = _connect_ro(db_p_tr)
                    c_tr.row_factory = sqlite3.Row
                    try:
                        ph = ",".join("?" for _ in tr_ids)
                        ord_ts_map: dict[int, tuple[str, str, str]] = {}
                        for orow in c_tr.execute(
                            f"SELECT id, filled_at, cancelled_at, updated_at FROM orders WHERE id IN ({ph})",
                            tr_ids,
                        ).fetchall():
                            ord_ts_map[int(orow["id"])] = (
                                str(orow["filled_at"] or ""),
                                str(orow["cancelled_at"] or ""),
                                str(orow["updated_at"] or ""),
                            )
                    finally:
                        c_tr.close()
                    filtered_tr: list[dict[str, Any]] = []
                    for tr in transitions:
                        oid_t = tr.get("id")
                        if oid_t is None or int(oid_t) not in ord_ts_map:
                            filtered_tr.append(tr)
                            continue
                        f_s, c_s, u_s = ord_ts_map[int(oid_t)]
                        ns_t = str(tr.get("new_status") or "").upper()
                        raw_t = (
                            (f_s or u_s)
                            if ns_t == "FILLED"
                            else ((c_s or u_s) if ns_t == "CANCELLED" else u_s)
                        )
                        dt_o = _parse_naive_dt(raw_t)
                        if dt_o is not None:
                            dt_o_day = dt_o.date().isoformat()
                            if dt_o_day > day_iso or (
                                dt_o_day == day_iso
                                and dt_o.isoformat(timespec="seconds") > cutoff_iso
                            ):
                                continue
                        filtered_tr.append(tr)
                    transitions = filtered_tr
        if new_trades:
            filtered_nt: list[dict[str, Any]] = []
            for nt in new_trades:
                dt_nt = _parse_naive_dt(nt.get("traded_at"))
                if dt_nt is not None:
                    dt_nt_day = dt_nt.date().isoformat()
                    if dt_nt_day > day_iso or (
                        dt_nt_day == day_iso
                        and dt_nt.isoformat(timespec="seconds") > cutoff_iso
                    ):
                        continue
                filtered_nt.append(nt)
            new_trades = filtered_nt
        return transitions, new_trades

    def day_dir(self, day_iso: str) -> Path:
        return self.base_dir / day_iso

    def has_pre_open_snapshot(self, day_iso: str) -> bool:
        return (self.day_dir(day_iso) / "pre_open_db.sqlite").exists()

    def has_close_receipt(self, day_iso: str, token: str) -> bool:
        """An append may have succeeded even if the process died before its acknowledgement."""
        path = self.day_dir(day_iso) / "ticks.jsonl"
        if not path.exists():
            return False
        marker = token.encode("ascii")
        with path.open("rb") as handle:
            for line in handle:
                if marker in line:
                    try:
                        item = json.loads(line)
                    except (ValueError, UnicodeError):
                        continue
                    if isinstance(item, Mapping) and item.get("close_receipt") == token:
                        return True
        return False

    def _next_tick_seq(self, day_iso: str) -> int:
        if day_iso not in self._tick_seq_by_day:
            ticks_path = self.day_dir(day_iso) / "ticks.jsonl"
            last_seq = 0
            if ticks_path.exists():
                try:
                    with ticks_path.open("rb") as fh:
                        for raw_line in fh:
                            try:
                                line = raw_line.decode("utf-8").strip()
                            except UnicodeDecodeError:
                                continue
                            if not line:
                                continue
                            try:
                                obj = json.loads(line)
                            except Exception:
                                continue
                            if not isinstance(obj, Mapping):
                                continue
                            raw_seq = obj.get("tick_seq")
                            if raw_seq is not None and not isinstance(raw_seq, bool):
                                try:
                                    last_seq = max(last_seq, int(raw_seq))
                                except (TypeError, ValueError):
                                    continue
                except OSError:
                    pass
            self._tick_seq_by_day[day_iso] = last_seq
        seq = self._tick_seq_by_day.get(day_iso, 0) + 1
        self._tick_seq_by_day[day_iso] = seq
        return seq

    def _seed_last_trade_id(self, day_iso: str, backup_path: Path) -> int:
        if day_iso in self._last_recorded_trade_id_by_day:
            return self._last_recorded_trade_id_by_day[day_iso]
        max_tid = 0
        if backup_path.exists():
            try:
                conn = _connect_ro(backup_path)
                try:
                    row = conn.execute("SELECT COALESCE(MAX(id), 0) FROM trades").fetchone()
                    max_tid = int(row[0] or 0) if row else 0
                finally:
                    conn.close()
            except Exception:
                max_tid = 0
        ticks_path = self.day_dir(day_iso) / "ticks.jsonl"
        if ticks_path.exists():
            try:
                with ticks_path.open("rb") as fh:
                    for raw_line in fh:
                        try:
                            line = raw_line.decode("utf-8").strip()
                        except UnicodeDecodeError:
                            continue
                        if not line:
                            continue
                        try:
                            obj = json.loads(line)
                        except Exception:
                            continue
                        if not isinstance(obj, Mapping):
                            continue
                        if any(
                            isinstance(ea, Mapping) and str(ea.get("action") or "").strip() == "reset_account"
                            for ea in (obj.get("external_actions") or ())
                        ):
                            max_tid = 0
                        for tr in obj.get("new_trades") or ():
                            if isinstance(tr, Mapping):
                                raw_tid = tr.get("id")
                                if raw_tid is not None and not isinstance(raw_tid, bool):
                                    try:
                                        max_tid = max(max_tid, int(raw_tid))
                                    except (TypeError, ValueError):
                                        continue
            except OSError:
                pass
        self._last_recorded_trade_id_by_day[day_iso] = max_tid
        return max_tid

    def _seed_ca_baseline(self, day_iso: str, backup_path: Path) -> None:
        if day_iso in self._seen_ca_applied_by_day:
            return
        applied, settled, pending_pay, locked_bonus = _read_broker_corp_action_state(backup_path)
        seen_applied: dict[str, dict[str, Any]] = {k: dict(v) for k, v in applied.items()}
        seen_settled: set[tuple[str, str]] = set(settled.keys())
        seen_pending_pay: dict[tuple[str, str], tuple[str, int]] = dict(pending_pay)
        seen_locked_bonus: dict[tuple[str, str], tuple[str, int]] = dict(locked_bonus)
        seen_guard_meta: dict[str, str] = _read_broker_ca_guard_metadata(backup_path)

        orders_by_id: dict[int, dict[str, Any]] = {}
        if backup_path.exists():
            try:
                conn_o = _connect_ro(backup_path)
                conn_o.row_factory = sqlite3.Row
                try:
                    for r in conn_o.execute(
                        "SELECT id, symbol, side, strategy, source, status, quantity, requested_price, message "
                        "FROM orders ORDER BY id"
                    ).fetchall():
                        oid = int(r["id"])
                        orders_by_id[oid] = {
                            "id": oid,
                            "symbol": str(r["symbol"]),
                            "side": str(r["side"]),
                            "strategy": str(r["strategy"] or ""),
                            "source": str(r["source"] or ""),
                            "status": str(r["status"]),
                            "quantity": int(r["quantity"]),
                            "requested_price": _safe_float(r["requested_price"]),
                            "message": str(r["message"] or ""),
                        }
                finally:
                    conn_o.close()
            except Exception:
                orders_by_id = {}

        # R9-C1: On mid-day restart (`ticks.jsonl` already exists), advance ALL per-day in-memory
        # baselines from `pre_open_db.sqlite` through already-recorded ticks so fresh recorders
        # NEVER re-emit duplicate CA/guard/F8/order events!
        ticks_path = self.day_dir(day_iso) / "ticks.jsonl"
        mutation_seq = 0
        last_f8_key: str | None = None
        last_f8_wl_key: str | None = None
        if ticks_path.exists():
            def _apply_ca_phase_events(
                app_evs: Sequence[Any],
                rev_evs: Sequence[Any],
                set_evs: Sequence[Any],
                casc_evs: Sequence[Any] = (),
            ) -> None:
                for ca_a in app_evs:
                    if not isinstance(ca_a, Mapping):
                        continue
                    sym_a = str(ca_a.get("symbol") or "").strip()
                    ex_a = str(ca_a.get("ex_date") or "").strip()
                    if not sym_a or not ex_a:
                        continue
                    ak = f"corp_action_applied:{sym_a}:{ex_a}"
                    entry_a = {k: v for k, v in ca_a.items() if k != "phase"}
                    seen_applied[ak] = entry_a
                    pair_a = (sym_a, ex_a)
                    cash_ps = _safe_float(ca_a.get("cash_per_share"))
                    ent_q = int(ca_a.get("entitled_quantity") or 0)
                    cash_settled_imm = bool(ca_a.get("cash_settled"))
                    if cash_ps > 0 and ent_q > 0:
                        if cash_settled_imm:
                            seen_settled.add(pair_a)
                            seen_pending_pay.pop(pair_a, None)
                        elif pair_a not in seen_settled:
                            pay_iso_a = str(ca_a.get("pay_date") or "")
                            pay_est_a = 1 if bool(ca_a.get("pay_date_estimated")) else 0
                            seen_pending_pay[pair_a] = (pay_iso_a, pay_est_a)
                    extra_s = int(ca_a.get("extra_shares") or 0)
                    b_date_a = str(ca_a.get("bonus_tradable_date") or "")
                    b_est_a = int(bool(ca_a.get("bonus_tradable_date_estimated") or ca_a.get("split_revision_conflict")))
                    # PaperBroker always inserts a `locked_bonus_shares` row whenever
                    # `extra_shares > 0` (even when `bonus_tradable_date == ex_date`), so seed
                    # `seen_locked_bonus` whenever `extra_s > 0` and `b_date_a` is present.
                    if extra_s > 0 and b_date_a:
                        seen_locked_bonus[pair_a] = (b_date_a, b_est_a)

                for ev in rev_evs:
                    if not isinstance(ev, Mapping):
                        continue
                    sym_r = str(ev.get("symbol") or "").strip()
                    ex_r = str(ev.get("ex_date") or "").strip()
                    if not sym_r or not ex_r:
                        continue
                    ak = f"corp_action_applied:{sym_r}:{ex_r}"
                    pair_r = (sym_r, ex_r)
                    kind_r = str(ev.get("kind") or "").strip()
                    cur_entry = seen_applied.setdefault(ak, {"symbol": sym_r, "ex_date": ex_r})
                    if kind_r == "amount_or_term_revision":
                        for fk in (
                            "cash_per_share",
                            "split_per_share",
                            "record_date",
                            "pay_date",
                            "pay_date_estimated",
                            "bonus_tradable_date",
                            "bonus_tradable_date_estimated",
                            "prior_close",
                            "ex_ref_price",
                            "ex_ref_from_exchange",
                            "description",
                            "source",
                        ):
                            if fk in ev:
                                cur_entry[fk] = ev[fk]
                        if ev.get("confirm_split_revision") or ev.get("split_changed"):
                            cur_entry.pop("split_revision_conflict", None)
                        # R32-A6: Preserve recorded `ex_ref_conflict` / `conflicting_ex_ref_price`
                        # across mid-day restarts instead of wiping them on replay seed!
                        if ev.get("ex_ref_conflict"):
                            cur_entry["ex_ref_conflict"] = str(ev.get("ex_ref_conflict"))
                            if ev.get("conflicting_ex_ref_price") is not None:
                                cur_entry["conflicting_ex_ref_price"] = _safe_float(
                                    ev.get("conflicting_ex_ref_price")
                                )
                        elif bool(ev.get("ex_ref_from_exchange")):
                            cur_entry["ex_ref_conflict"] = None
                            cur_entry.pop("conflicting_ex_ref_price", None)
                        if ev.get("split_changed") or "extra_shares" in ev:
                            cur_entry["extra_shares"] = int(ev.get("extra_shares") or 0)
                            if "new_quantity" in ev and ev.get("new_quantity") is not None:
                                cur_entry["new_quantity"] = int(ev.get("new_quantity") or 0)
                        revs_list = list(cur_entry.get("revisions") or [])
                        revs_list.append(
                            {
                                "revised_at": ev.get("revised_at"),
                                "old_cash_per_share": _safe_float(ev.get("old_cash_per_share")),
                                "new_cash_per_share": _safe_float(ev.get("cash_per_share")),
                                "old_split_per_share": _safe_float(ev.get("old_split_per_share")),
                                "new_split_per_share": _safe_float(ev.get("split_per_share")),
                                "confirm_split_revision": bool(ev.get("confirm_split_revision")),
                            }
                        )
                        cur_entry["revisions"] = revs_list
                        pay_r = str(ev.get("pay_date") or "")
                        pay_est_r = 1 if bool(ev.get("pay_date_estimated")) else 0
                        if pair_r in seen_pending_pay or (
                            _safe_float(ev.get("cash_per_share")) > 0
                            and pair_r not in seen_settled
                            and pay_r
                        ):
                            seen_pending_pay[pair_r] = (pay_r, pay_est_r)
                        extra_r = int(cur_entry.get("extra_shares") or 0)
                        split_r = _safe_float(cur_entry.get("split_per_share"))
                        b_date_r = str(ev.get("bonus_tradable_date") or "").strip()
                        b_est_r = 1 if bool(ev.get("bonus_tradable_date_estimated")) else 0
                        # R10-C2: Mirror `corporate_actions_applied` when `extra_r > 0` and
                        # `b_date_r` is present (even if `b_date_r[:10] <= day_iso` and `b_est_r == 0`),
                        # and pop `seen_locked_bonus` when a downward split-to-zero revision clears
                        # `extra_shares`/`split_per_share` or sets `bonus_tradable_date = None`.
                        if (
                            (ev.get("split_changed") and (extra_r <= 0 or split_r <= 0.0))
                            or ("extra_shares" in ev and int(ev.get("extra_shares") or 0) <= 0)
                            or (
                                "split_per_share" in ev
                                and _safe_float(ev.get("split_per_share")) <= 0.0
                            )
                            or (
                                "bonus_tradable_date" in ev
                                and ev.get("bonus_tradable_date") is None
                            )
                        ):
                            seen_locked_bonus.pop(pair_r, None)
                        elif b_date_r and (
                            extra_r > 0
                            or pair_r in seen_locked_bonus
                            or b_est_r == 1
                            or b_date_r[:10] > day_iso
                        ):
                            seen_locked_bonus[pair_r] = (b_date_r[:10], b_est_r)
                    elif kind_r == "cascade_share_delta":
                        if "extra_shares" in ev and ev.get("extra_shares") is not None:
                            cur_entry["extra_shares"] = int(ev.get("extra_shares") or 0)
                        elif "delta_extra_shares" in ev:
                            cur_entry["extra_shares"] = max(
                                0,
                                int(cur_entry.get("extra_shares") or 0)
                                + int(ev.get("delta_extra_shares") or 0),
                            )
                        if int(cur_entry.get("extra_shares") or 0) <= 0:
                            seen_locked_bonus.pop(pair_r, None)
                    elif kind_r == "split_revision_conflict":
                        cur_entry["split_revision_conflict"] = {
                            **_split_cash_notice(ev),
                            "old_split": _safe_float(ev.get("old_split_per_share")),
                            "new_split": _safe_float(ev.get("split_per_share")),
                            "reported_bonus_tradable_date": ev.get("reported_bonus_tradable_date"),
                            "detected_at": ev.get("detected_at"),
                            **({"updated_at": ev["updated_at"]} if ev.get("updated_at") else {}),
                        }
                        # R10-C1: Keep `seen_locked_bonus` frozen at `release_date_estimated=1`
                        # across mid-day restarts so subsequent ticks never re-emit a duplicate
                        # `split_revision_conflict_lock`!
                        prev_lb_c = seen_locked_bonus.get(pair_r)
                        rel_iso_c = (
                            str(prev_lb_c[0]).strip()
                            if prev_lb_c is not None and str(prev_lb_c[0] or "").strip()
                            else str(
                                cur_entry.get("bonus_tradable_date")
                                or ev.get("bonus_tradable_date")
                                or ex_r
                            ).strip()
                        )
                        seen_locked_bonus[pair_r] = (rel_iso_c[:10], 1)
                    elif kind_r == "ex_ref_reconciliation":
                        # R32-A6: Distinguish R25-D3 conflict events from genuine ex-ref clears so
                        # mid-day restarts do NOT overwrite `ex_ref_price` or wipe `ex_ref_conflict`!
                        if ev.get("ex_ref_conflict"):
                            cur_entry["ex_ref_conflict"] = str(ev.get("ex_ref_conflict"))
                            conf_px_r = (
                                ev.get("conflicting_ex_ref_price")
                                if ev.get("conflicting_ex_ref_price") is not None
                                else ev.get("ex_ref_price")
                            )
                            if conf_px_r is not None:
                                cur_entry["conflicting_ex_ref_price"] = _safe_float(conf_px_r)
                            for field in ("max_disputed_bonus_ref", "position_stop_factor"):
                                if field in ev:
                                    cur_entry[field] = ev[field]
                        else:
                            if ev.get("ex_ref_price") is not None:
                                cur_entry["ex_ref_price"] = _safe_float(ev.get("ex_ref_price"))
                            ex_ver_r = bool(ev.get("ex_ref_from_exchange"))
                            cur_entry["ex_ref_from_exchange"] = ex_ver_r
                            cur_entry["ex_ref_conflict"] = None
                            cur_entry.pop("conflicting_ex_ref_price", None)
                            cur_entry.pop("max_disputed_bonus_ref", None)
                            cur_entry.pop("position_stop_factor", None)
                            if not ex_ver_r:
                                cur_entry["prior_close_synthesized_from_ex_ref"] = True
                    elif kind_r == "settled_to_pending":
                        seen_settled.discard(pair_r)
                        pay_s2p = str(ev.get("pay_date") or "")
                        est_s2p = 0 if ev.get("confirmed") else 1
                        seen_pending_pay[pair_r] = (pay_s2p, est_s2p)
                        cur_entry["pay_date"] = pay_s2p
                        cur_entry["pay_date_estimated"] = bool(est_s2p == 1)
                        dr_list = list(cur_entry.get("date_revisions") or [])
                        dr_list.append({"revised_at": ev.get("revised_at"), "new_pay_date": pay_s2p})
                        cur_entry["date_revisions"] = dr_list
                    elif kind_r == "split_revision_conflict_lock":
                        issue = cur_entry.get("split_revision_conflict")
                        if isinstance(issue, dict):
                            issue.update(_split_cash_notice(ev))
                        seen_locked_bonus[pair_r] = (str(ev.get("bonus_tradable_date") or ""), 1)
                    elif kind_r == "bonus_lock_date_revision" or "bonus_tradable_date" in ev:
                        rel_r = str(ev.get("bonus_tradable_date") or "")
                        est_b_r = 0 if ev.get("confirmed", True) else 1
                        if rel_r:
                            seen_locked_bonus[pair_r] = (rel_r, est_b_r)
                            cur_entry["bonus_tradable_date"] = rel_r
                            cur_entry["bonus_tradable_date_estimated"] = bool(est_b_r == 1)
                            dr_list = list(cur_entry.get("date_revisions") or [])
                            dr_list.append(
                                {
                                    "revised_at": ev.get("revised_at"),
                                    "old_bonus_tradable_date": ev.get("old_bonus_tradable_date"),
                                    "new_bonus_tradable_date": rel_r,
                                }
                            )
                            cur_entry["date_revisions"] = dr_list
                    elif "pay_date" in ev:
                        pay_p = str(ev.get("pay_date") or "")
                        est_p = 0 if ev.get("confirmed") else 1
                        seen_pending_pay[pair_r] = (pay_p, est_p)
                        cur_entry["pay_date"] = pay_p
                        cur_entry["pay_date_estimated"] = bool(est_p == 1)
                        dr_list = list(cur_entry.get("date_revisions") or [])
                        dr_list.append({"revised_at": ev.get("revised_at"), "new_pay_date": pay_p})
                        cur_entry["date_revisions"] = dr_list

                for cd in casc_evs:
                    if not isinstance(cd, Mapping):
                        continue
                    sym_c = str(cd.get("symbol") or "").strip()
                    ex_c = str(cd.get("ex_date") or "").strip()
                    if not sym_c or not ex_c:
                        continue
                    ak_c = f"corp_action_applied:{sym_c}:{ex_c}"
                    pair_c = (sym_c, ex_c)
                    cur_entry_c = seen_applied.setdefault(ak_c, {"symbol": sym_c, "ex_date": ex_c})
                    if "extra_shares" in cd and cd.get("extra_shares") is not None:
                        cur_entry_c["extra_shares"] = int(cd.get("extra_shares") or 0)
                    elif "delta_extra_shares" in cd:
                        cur_entry_c["extra_shares"] = max(
                            0,
                            int(cur_entry_c.get("extra_shares") or 0)
                            + int(cd.get("delta_extra_shares") or 0),
                        )
                    if int(cur_entry_c.get("extra_shares") or 0) <= 0:
                        seen_locked_bonus.pop(pair_c, None)

                for ca_s in set_evs:
                    if not isinstance(ca_s, Mapping):
                        continue
                    sym_s = str(ca_s.get("symbol") or "").strip()
                    ex_s = str(ca_s.get("ex_date") or "").strip()
                    if sym_s and ex_s:
                        pair_s = (sym_s, ex_s)
                        seen_settled.add(pair_s)
                        seen_pending_pay.pop(pair_s, None)

            try:
                with ticks_path.open("rb") as fh:
                    for raw_line in fh:
                        try:
                            line = raw_line.decode("utf-8").strip()
                        except UnicodeDecodeError:
                            continue
                        if not line:
                            continue
                        try:
                            obj = json.loads(line)
                        except Exception:
                            continue
                        if not isinstance(obj, Mapping):
                            continue
                        try:
                            mutation_seq += 1
                            if any(
                                isinstance(ea, Mapping) and str(ea.get("action") or "").strip() == "reset_account"
                                for ea in (obj.get("external_actions") or ())
                            ):
                                seen_applied.clear()
                                seen_settled.clear()
                                seen_pending_pay.clear()
                                seen_locked_bonus.clear()
                                seen_guard_meta.clear()
                                orders_by_id.clear()
                                last_f8_key = None
                                last_f8_wl_key = None
                                continue
                            # R18-C4: Mirror `sync_signals` / `apply_open_sentiment_scale` F8 clears & updates
                            # inside `external_actions` so post-restart `record_tick` never skips re-emitting
                            # an F8 snapshot that was cleared prior to restart!
                            for _ea_sb in obj.get("external_actions") or ():
                                if not isinstance(_ea_sb, Mapping):
                                    continue
                                _ea_act_sb = str(_ea_sb.get("action") or "").strip()
                                _ea_pl_sb = (
                                    _ea_sb.get("payload")
                                    if isinstance(_ea_sb.get("payload"), Mapping)
                                    else {}
                                )
                                if _ea_act_sb == "sync_signals":
                                    if (
                                        isinstance(_ea_pl_sb.get("f8_watchlist"), Mapping)
                                        and _ea_pl_sb.get("f8_watchlist")
                                    ):
                                        last_f8_wl_key = json.dumps(
                                            dict(_ea_pl_sb["f8_watchlist"]),
                                            sort_keys=True,
                                            ensure_ascii=False,
                                        )
                                    if _ea_pl_sb.get("clear_stale_f8_snapshot"):
                                        last_f8_key = None
                                    if (
                                        isinstance(_ea_pl_sb.get("f8_snapshot"), Mapping)
                                        and _ea_pl_sb.get("f8_snapshot")
                                    ):
                                        last_f8_key = json.dumps(
                                            dict(_ea_pl_sb["f8_snapshot"]),
                                            sort_keys=True,
                                            ensure_ascii=False,
                                        )
                                elif _ea_act_sb == "apply_open_sentiment_scale":
                                    if (
                                        isinstance(_ea_pl_sb.get("f8_watchlist"), Mapping)
                                        and _ea_pl_sb.get("f8_watchlist")
                                    ):
                                        last_f8_wl_key = json.dumps(
                                            dict(_ea_pl_sb["f8_watchlist"]),
                                            sort_keys=True,
                                            ensure_ascii=False,
                                        )
                                    if (
                                        isinstance(_ea_pl_sb.get("f8_snapshot"), Mapping)
                                        and _ea_pl_sb.get("f8_snapshot")
                                    ):
                                        last_f8_key = json.dumps(
                                            dict(_ea_pl_sb["f8_snapshot"]),
                                            sort_keys=True,
                                            ensure_ascii=False,
                                        )
                            wl_obj = obj.get("f8_watchlist")
                            if isinstance(wl_obj, Mapping):
                                last_f8_wl_key = json.dumps(dict(wl_obj), sort_keys=True, ensure_ascii=False)
                            f8_obj = obj.get("f8_snapshot")
                            if isinstance(f8_obj, Mapping):
                                last_f8_key = json.dumps(dict(f8_obj), sort_keys=True, ensure_ascii=False)
                            for tr in obj.get("order_transitions") or ():
                                if not isinstance(tr, Mapping) or tr.get("id") is None:
                                    continue
                                oid = int(tr["id"])
                                cur_o = orders_by_id.get(oid)
                                if cur_o is None:
                                    orders_by_id[oid] = {
                                        "id": oid,
                                        "symbol": str(tr.get("symbol") or ""),
                                        "side": str(tr.get("side") or ""),
                                        "strategy": str(tr.get("strategy") or ""),
                                        "source": "",
                                        "status": str(tr.get("new_status") or ""),
                                        "quantity": int(tr.get("new_qty") or 0),
                                        "requested_price": 0.0,
                                        "message": str(tr.get("message") or ""),
                                    }
                                else:
                                    if tr.get("new_status") is not None:
                                        cur_o["status"] = str(tr["new_status"])
                                    if tr.get("new_qty") is not None:
                                        cur_o["quantity"] = int(tr["new_qty"])
                                    if "message" in tr and tr.get("message") is not None:
                                        cur_o["message"] = str(tr["message"])
                            for mt in obj.get("ca_metadata_transitions") or ():
                                if not isinstance(mt, Mapping) or not mt.get("key"):
                                    continue
                                mk = str(mt["key"])
                                op = str(mt.get("op") or "").strip().lower()
                                if op == "delete":
                                    seen_guard_meta.pop(mk, None)
                                elif op == "set" and mt.get("value") is not None:
                                    seen_guard_meta[mk] = str(mt["value"])
                            raw_app = list(obj.get("corporate_actions_applied") or ())
                            raw_rev = list(obj.get("corporate_actions_revised") or ())
                            raw_set = list(obj.get("corporate_actions_settled") or ())
                            raw_casc = list(obj.get("cascaded_share_deltas") or ())
                            pre_app = [e for e in raw_app if isinstance(e, Mapping) and str(e.get("phase") or "").strip().lower() == "pre"]
                            post_app = [e for e in raw_app if not (isinstance(e, Mapping) and str(e.get("phase") or "").strip().lower() == "pre")]
                            pre_rev = [e for e in raw_rev if isinstance(e, Mapping) and str(e.get("phase") or "").strip().lower() == "pre"]
                            post_rev = [e for e in raw_rev if not (isinstance(e, Mapping) and str(e.get("phase") or "").strip().lower() == "pre")]
                            pre_set = [e for e in raw_set if isinstance(e, Mapping) and str(e.get("phase") or "").strip().lower() == "pre"]
                            post_set = [e for e in raw_set if not (isinstance(e, Mapping) and str(e.get("phase") or "").strip().lower() == "pre")]
                            pre_casc = [e for e in raw_casc if isinstance(e, Mapping) and str(e.get("phase") or "").strip().lower() == "pre"]
                            post_casc = [e for e in raw_casc if not (isinstance(e, Mapping) and str(e.get("phase") or "").strip().lower() == "pre")]
                            _apply_ca_phase_events(pre_app, pre_rev, pre_set, pre_casc)
                            _apply_ca_phase_events(post_app, post_rev, post_set, post_casc)
                        except Exception:
                            continue
            except OSError:
                pass

        self._seen_ca_applied_by_day[day_iso] = seen_applied
        self._seen_ca_settled_by_day[day_iso] = seen_settled
        self._seen_ca_pending_pay_by_day[day_iso] = seen_pending_pay
        self._seen_ca_locked_bonus_by_day[day_iso] = seen_locked_bonus
        self._seen_ca_guard_meta_by_day[day_iso] = seen_guard_meta
        if mutation_seq > 0:
            self._day_mutation_seq[day_iso] = max(
                self._day_mutation_seq.get(day_iso, 0), mutation_seq
            )
        if backup_path.exists() and day_iso not in self._last_recorded_orders_by_day:
            self._last_recorded_orders_by_day[day_iso] = [
                orders_by_id[k] for k in sorted(orders_by_id)
            ]
        if last_f8_key is not None and day_iso not in self._last_f8_key_by_day:
            self._last_f8_key_by_day[day_iso] = last_f8_key
        if last_f8_wl_key is not None and day_iso not in self._last_f8_watchlist_key_by_day:
            self._last_f8_watchlist_key_by_day[day_iso] = last_f8_wl_key

    def ensure_pre_open_snapshot(self, broker: Any, day_iso: str) -> Path | None:
        """Capture an atomic SQLite online backup once per trading day before matching."""
        with self._lock:
            if day_iso in self._pre_open_captured_days:
                bp = self.day_dir(day_iso) / "pre_open_db.sqlite"
                self._seed_ca_baseline(day_iso, bp)
                self._seed_last_trade_id(day_iso, bp)
                return bp
            db_path = _broker_db_path(broker)
            if db_path is None:
                return None
            ddir = self.day_dir(day_iso)
            ddir.mkdir(parents=True, exist_ok=True)
            backup_path = ddir / "pre_open_db.sqlite"
            state_path = ddir / "pre_open_state.json"
            seed_obj = getattr(broker, "settings_seed", None)
            seed_dict: dict[str, Any] | None = None
            if isinstance(seed_obj, PaperTradingSettings):
                seed_dict = {
                    k: v for k, v in asdict(seed_obj).items() if k != "database_path"
                }
            if not backup_path.exists():
                tmp_backup_name: str | None = None
                try:
                    with tempfile.NamedTemporaryFile(
                        dir=str(ddir),
                        prefix=".pre_open_db.",
                        suffix=".sqlite.tmp",
                        delete=False,
                    ) as tf:
                        tmp_backup_name = tf.name
                    # R32-A9: Try `_connect_ro(db_path)` first, falling back to `PRAGMA query_only=ON`
                    # on WAL-recovery errors; switch backup `dst` to `PRAGMA journal_mode=DELETE` +
                    # `wal_checkpoint(TRUNCATE)` BEFORE rename so `reconcile_settings_seed` is never
                    # stranded in a temp `-wal` sidecar!
                    try:
                        src = _connect_ro(db_path)
                    except sqlite3.OperationalError:
                        src = sqlite3.connect(str(db_path), timeout=20.0)
                        src.execute("PRAGMA query_only=ON")
                    src_opened = True
                    try:
                        dst = sqlite3.connect(tmp_backup_name, timeout=20.0)
                        try:
                            src.backup(dst)
                            if seed_dict is not None:
                                dst.execute(
                                    "INSERT INTO metadata(key,value) VALUES('reconcile_settings_seed',?) "
                                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                                    (json.dumps(seed_dict, ensure_ascii=False, sort_keys=True),),
                                )
                                dst.commit()
                            try:
                                dst.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                                dst.execute("PRAGMA journal_mode=DELETE")
                            except sqlite3.Error:
                                pass
                        finally:
                            dst.close()
                    finally:
                        src.close()
                    for wal_sfx in ("-wal", "-shm"):
                        try:
                            os.unlink(tmp_backup_name + wal_sfx)
                        except OSError:
                            pass
                    _replace_with_retry(tmp_backup_name, backup_path)
                    tmp_backup_name = None
                finally:
                    if tmp_backup_name is not None:
                        for wal_sfx in ("", "-wal", "-shm"):
                            try:
                                os.unlink(tmp_backup_name + wal_sfx)
                            except OSError:
                                pass
            if not state_path.exists():
                brief = _snapshot_broker_brief(broker)
                brief["captured_at"] = cn_now_naive(datetime).isoformat(timespec="seconds")
                brief["trading_date"] = day_iso
                if seed_dict is not None:
                    brief["settings_seed"] = seed_dict
                _atomic_write_text(
                    state_path,
                    json.dumps(brief, ensure_ascii=False, indent=2, allow_nan=False),
                )
            self._seed_ca_baseline(day_iso, backup_path)
            self._seed_last_trade_id(day_iso, backup_path)
            self._pre_open_captured_days.add(day_iso)
            return backup_path

    def _collect_ca_diffs(
        self,
        *,
        broker: Any,
        day_iso: str,
        pre_state: Mapping[str, Any] | None,
        pre_default_ts: str | None,
        post_default_ts: str | None,
        single_pass_phase: str | None = None,
        max_event_ts: str | None = None,
    ) -> tuple[
        list[dict[str, Any]],
        list[dict[str, Any]],
        list[dict[str, Any]],
        list[dict[str, Any]],
        list[dict[str, Any]],
    ]:
        """Diff CA state & guard metadata against per-day baselines (caller must hold `self._lock`)."""
        ca_applied_events: list[dict[str, Any]] = []
        ca_revised_events: list[dict[str, Any]] = []
        ca_settled_events: list[dict[str, Any]] = []
        ca_meta_transitions: list[dict[str, Any]] = []
        cascaded_share_deltas: list[dict[str, Any]] = []

        self._seed_ca_baseline(day_iso, self.day_dir(day_iso) / "pre_open_db.sqlite")
        cur_db_path = _broker_db_path(broker)
        cur_applied, cur_settled, cur_pending_pay, cur_locked_bonus = _read_broker_corp_action_state(
            cur_db_path
        )
        cur_guard_meta = _read_broker_ca_guard_metadata(cur_db_path)
        seen_applied = self._seen_ca_applied_by_day.setdefault(day_iso, {})
        seen_settled = self._seen_ca_settled_by_day.setdefault(day_iso, set())
        seen_pending_pay = self._seen_ca_pending_pay_by_day.setdefault(day_iso, {})
        seen_locked_bonus = self._seen_ca_locked_bonus_by_day.setdefault(day_iso, {})
        seen_guard_meta = self._seen_ca_guard_meta_by_day.setdefault(day_iso, {})

        def _stamp_ca_phase(ev: dict[str, Any], phase: str | None) -> dict[str, Any]:
            if phase is not None:
                ev["phase"] = phase
            return ev

        max_ev_dt = _parse_naive_dt(max_event_ts) if max_event_ts else None
        pre_captured_dt: datetime | None = None
        if isinstance(pre_state, Mapping) and pre_state:
            raw_cap_dt = _parse_naive_dt(pre_state.get("_captured_at"))
            raw_cap_valid = bool(
                raw_cap_dt is not None
                and raw_cap_dt.date().isoformat() == day_iso
                and (max_ev_dt is None or raw_cap_dt <= max_ev_dt)
            )
            if raw_cap_valid and not bool(pre_state.get("_captured_at_wall")):
                pre_captured_dt = raw_cap_dt
            else:
                cap_cands: list[datetime] = []
                if raw_cap_valid and raw_cap_dt is not None:
                    cap_cands.append(raw_cap_dt)
                pre_def_dt = _parse_naive_dt(pre_default_ts)
                if (
                    pre_def_dt is not None
                    and pre_def_dt.date().isoformat() == day_iso
                    and (max_ev_dt is None or pre_def_dt <= max_ev_dt)
                ):
                    cap_cands.append(pre_def_dt)
                if cap_cands:
                    pre_captured_dt = max(cap_cands)

        def _parse_strict_iso_ts(raw_val: Any) -> tuple[datetime, str] | None:
            if not isinstance(raw_val, str):
                return None
            s = raw_val.strip()
            if not s or len(s) < 10 or not s[:4].isdigit() or s[4] != "-" or s[7] != "-":
                return None
            dt_p = _parse_naive_dt(s)
            if dt_p is None:
                return None
            return dt_p, s

        def _extract_adj_iso_ts(raw_val: Any) -> tuple[datetime, str] | None:
            if raw_val is None:
                return None
            s = str(raw_val).strip()
            if not s:
                return None
            if s.startswith("{"):
                try:
                    obj = json.loads(s)
                except Exception:
                    return None
                if not isinstance(obj, Mapping):
                    return None
                best_j: tuple[datetime, str] | None = None
                for k_ts in (
                    "verified_at",
                    "restored_at",
                    "adjusted_at",
                    "revised_at",
                    "updated_at",
                    "created_at",
                ):
                    parsed_j = _parse_strict_iso_ts(obj.get(k_ts))
                    if parsed_j is not None and (best_j is None or parsed_j[0] > best_j[0]):
                        best_j = parsed_j
                return best_j
            for pfx in ("already_ex_basis_restored:", "already_ex_basis:"):
                if s.startswith(pfx):
                    return _parse_strict_iso_ts(s[len(pfx):])
            return _parse_strict_iso_ts(s)

        def _exceeds_max_ts(raw_ts: Any) -> bool:
            if not max_event_ts or not raw_ts:
                return False
            dt_v = _parse_naive_dt(raw_ts)
            if dt_v is None:
                # R10-C3: Fail CLOSED on unparseable non-ISO strings when `max_event_ts` is active.
                return True
            dt_day = dt_v.date().isoformat()
            return bool(
                dt_day > day_iso
                or (dt_day == day_iso and dt_v.isoformat(timespec="seconds") > max_event_ts)
            )

        def _allow_event_ts(native_ts: Any, phase: str | None) -> bool:
            """R7-C6 + R10-C3: On post-close rollover ticks (`max_event_ts` set to 14:59:59), reject
            any CA mutation whose native DB timestamp is unparseable, `>= 15:00:00`, or stale
            (`< pre_captured_dt` for a `phase == 'post'` diff against `pre_state`), and reject
            timestamp-less `phase == 'post'` mutations so `>= 15:00` CA actions never leak."""
            if not max_event_ts:
                return True
            if native_ts:
                if _exceeds_max_ts(native_ts):
                    return False
                if phase == "post" and pre_captured_dt is not None:
                    dt_n = _parse_naive_dt(native_ts)
                    if dt_n is None or dt_n < pre_captured_dt:
                        return False
                return True
            return phase != "post"

        def _latest_ca_event_ts(
            sym_q: str, ex_q: str, *, min_dt: datetime | None = None
        ) -> str | None:
            if cur_db_path is None or not cur_db_path.exists() or not sym_q or not ex_q:
                return None
            c_ev = _connect_ro(cur_db_path)
            c_ev.row_factory = sqlite3.Row
            try:
                best: tuple[datetime, str] | None = None
                rows_ev = c_ev.execute(
                    "SELECT created_at, message FROM events WHERE category='CORP_ACTION' ORDER BY id DESC LIMIT 100"
                ).fetchall()
                for er in rows_ev:
                    em = str(er["message"] or "")
                    if em.startswith(f"{sym_q}") and f"({ex_q})" in em:
                        parsed_ev = _parse_strict_iso_ts(er["created_at"])
                        if parsed_ev is not None and (best is None or parsed_ev[0] > best[0]):
                            best = parsed_ev
                rows_adj = c_ev.execute(
                    "SELECT m.value FROM metadata m "
                    "JOIN orders o ON m.key = 'corp_action_order_adjusted:' || o.id || ':' || ? "
                    "WHERE o.symbol = ?",
                    (ex_q, sym_q),
                ).fetchall()
                for ar in rows_adj:
                    parsed_adj = _extract_adj_iso_ts(ar["value"])
                    if parsed_adj is not None and (best is None or parsed_adj[0] > best[0]):
                        best = parsed_adj
                if best is None:
                    return None
                if min_dt is not None and best[0] < min_dt:
                    return None
                return best[1]
            except sqlite3.OperationalError:
                return None
            finally:
                c_ev.close()

        def _diff_ca_snapshot(
            snap_applied: Mapping[str, dict[str, Any]],
            snap_settled: Mapping[tuple[str, str], dict[str, Any]],
            snap_pending_pay: Mapping[tuple[str, str], tuple[str, int]],
            snap_locked_bonus: Mapping[tuple[str, str], tuple[str, int]],
            *,
            phase: str | None,
            default_ts: str | None = None,
        ) -> None:
            newly_applied_pairs: set[tuple[str, str]] = set()
            conflict_recorded_pairs: set[tuple[str, str]] = set()
            term_revised_pairs: set[tuple[str, str]] = set()
            term_revised_bonus_pairs: set[tuple[str, str]] = set()
            cascaded_pairs: set[tuple[str, str]] = set()
            allowed_ca_syms: set[str] = set()
            prev_applied_at_entry = {k: dict(v) for k, v in seen_applied.items()}

            if max_event_ts:
                # Project once for both the action and lock passes. Do not
                # mutate the captured snapshot or mark a later proposal seen.
                projected = dict(snap_applied)
                for key, entry in snap_applied.items():
                    issue = entry.get("split_revision_conflict")
                    if not isinstance(issue, Mapping) or not issue.get("updated_at"):
                        continue
                    if not _exceeds_max_ts(issue["updated_at"]):
                        continue
                    visible = dict(issue)
                    earlier = visible.pop("cash_before_close", None)
                    for field in ("updated_at", "cash_disputed", "reported_cash_per_share", "postponed_pay_date"):
                        visible.pop(field, None)
                    if isinstance(earlier, Mapping):
                        # Legacy snapshots only stored cash. New ones also
                        # retain the proposed ratio and listing date. The
                        # original discovery time belongs to the open dispute.
                        visible.update(_split_cash_notice(earlier))
                        for field in ("new_split", "reported_bonus_tradable_date", "updated_at"):
                            if field in earlier:
                                visible[field] = earlier[field]
                    else:
                        # A legacy marker has no pre-update cash snapshot.
                        # Do not replace an already recorded notice with less evidence.
                        previous = prev_applied_at_entry.get(key, {}).get("split_revision_conflict")
                        if isinstance(previous, Mapping) and previous.get("detected_at") == issue.get("detected_at"):
                            continue
                    first = visible.get("detected_at")
                    if not first or _exceeds_max_ts(first):
                        continue
                    if not _allow_event_ts(visible.get("updated_at") or first, phase):
                        continue
                    projected[key] = {**entry, "split_revision_conflict": visible}
                snap_applied = projected

            for k in sorted(snap_applied):
                cur_a = snap_applied[k]
                prev_a = seen_applied.get(k)
                sym_k = str(cur_a.get("symbol") or "")
                ex_k = str(cur_a.get("ex_date") or "")
                if prev_a is None:
                    native_app_ts = str(cur_a.get("applied_at") or "").strip() or (
                        _latest_ca_event_ts(
                            sym_k,
                            ex_k,
                            min_dt=(pre_captured_dt if phase == "post" else None),
                        )
                        if (max_event_ts and phase != "pre")
                        else None
                    )
                    if not _allow_event_ts(native_app_ts, phase):
                        continue
                    # A first application and its challenge may have occurred between
                    # the same two polls. Apply the rollover cutoff to each separately.
                    issue = cur_a.get("split_revision_conflict")
                    if isinstance(issue, Mapping) and not _allow_event_ts(
                        issue.get("updated_at") or issue.get("detected_at"), phase,
                    ):
                        cur_a = dict(cur_a)
                        cur_a.pop("split_revision_conflict")
                    app_ev = dict(cur_a)
                    # C4-4: Order-only CA applications (`entitled_quantity == 0`) have no
                    # receivable/bonus row timestamp; stamp `default_ts` so `minute_replay`
                    # never resolves them to `datetime.min` ahead of `sync_signals`!
                    if default_ts and not str(app_ev.get("applied_at") or "").strip():
                        app_ev["applied_at"] = default_ts
                    ca_applied_events.append(_stamp_ca_phase(app_ev, phase))
                    seen_applied[k] = dict(cur_a)
                    if sym_k and ex_k:
                        newly_applied_pairs.add((sym_k, ex_k))
                        allowed_ca_syms.add(sym_k)
                else:
                    # L09 + N66 + N17 + R7-C3: Capture intraday amount/split/term revisions,
                    # same-split conflict confirmations (`confirm_split_revision=True`),
                    # unconfirmed split_revision_conflict freezes, and ex_ref_from_exchange upgrades!
                    cash_changed = abs(
                        _safe_float(cur_a.get("cash_per_share"))
                        - _safe_float(prev_a.get("cash_per_share"))
                    ) > 1e-8
                    cur_split = _safe_float(cur_a.get("split_per_share"))
                    prev_split = _safe_float(prev_a.get("split_per_share"))
                    cur_extra = int(cur_a.get("extra_shares") or 0)
                    prev_extra = int(prev_a.get("extra_shares") or 0)
                    cur_revs = (
                        cur_a.get("revisions")
                        if isinstance(cur_a.get("revisions"), list)
                        else []
                    )
                    prev_revs = (
                        prev_a.get("revisions")
                        if isinstance(prev_a.get("revisions"), list)
                        else []
                    )
                    cur_conflict = cur_a.get("split_revision_conflict")
                    prev_conflict = prev_a.get("split_revision_conflict")
                    conflict_cleared = bool(
                        prev_conflict is not None and cur_conflict is None
                    )
                    split_ratio_changed = abs(cur_split - prev_split) > 1e-9
                    appended_revs = (
                        cur_revs[len(prev_revs):]
                        if len(cur_revs) > len(prev_revs)
                        else []
                    )
                    new_rev_split_changed = any(
                        isinstance(rv, Mapping)
                        and abs(
                            _safe_float(rv.get("new_split_per_share"))
                            - _safe_float(rv.get("old_split_per_share"))
                        )
                        > 1e-9
                        for rv in appended_revs
                    )
                    # R11-C3 + R12-C3: Determine `split_changed` strictly from `split_ratio_changed`
                    # or an appended revision with `old_split != new_split` — NEVER infer
                    # `split_changed=True` or `confirm_split_revision=True` from `cur_extra != prev_extra`
                    # when `split_per_share` did not change (earlier CA1 cascading onto later CA2,
                    # even on the same tick as a cash-only or bonus-date revision!).
                    split_changed = bool(split_ratio_changed or new_rev_split_changed)
                    cascade_extra_delta = (
                        cur_extra - prev_extra
                        if (not split_changed and cur_extra != prev_extra)
                        else 0
                    )
                    applied_mutated = False
                    cascade_applied = False
                    rev_blocked = False
                    paired_rev_ts: str | None = None
                    if cascade_extra_delta != 0:
                        allow_casc = bool(
                            (not max_event_ts)
                            or phase != "post"
                            or (sym_k and sym_k in allowed_ca_syms)
                        )
                        if allow_casc:
                            casc_ev: dict[str, Any] = {
                                "symbol": sym_k,
                                "ex_date": ex_k,
                                "delta_extra_shares": cascade_extra_delta,
                                "extra_shares": cur_extra,
                            }
                            cascaded_share_deltas.append(_stamp_ca_phase(casc_ev, phase))
                            applied_mutated = True
                            cascade_applied = True
                            if sym_k and ex_k:
                                cascaded_pairs.add((sym_k, ex_k))

                    if cash_changed or split_changed or conflict_cleared:
                        new_revs = appended_revs
                        confirm_split = bool(
                            split_changed
                            or conflict_cleared
                            or any(
                                isinstance(rv, Mapping)
                                and (
                                    bool(rv.get("confirm_split_revision"))
                                    or abs(
                                        _safe_float(rv.get("new_split_per_share"))
                                        - _safe_float(rv.get("old_split_per_share"))
                                    )
                                    > 1e-8
                                )
                                for rv in new_revs
                            )
                        )
                        revised_at_ts = (
                            str(new_revs[-1]["revised_at"])
                            if new_revs
                            and isinstance(new_revs[-1], Mapping)
                            and new_revs[-1].get("revised_at")
                            else None
                        )
                        if _allow_event_ts(revised_at_ts, phase):
                            pend_pair = snap_pending_pay.get((sym_k, ex_k))
                            pay_est_cur = (
                                bool(pend_pair[1] == 1)
                                if pend_pair is not None
                                else (
                                    False
                                    if (sym_k, ex_k) in snap_settled
                                    else bool(cur_a.get("pay_date_estimated", False))
                                )
                            )
                            lock_pair = snap_locked_bonus.get((sym_k, ex_k))
                            bonus_est_cur = (
                                bool(lock_pair[1] == 1)
                                if lock_pair is not None
                                else bool(cur_a.get("bonus_tradable_date_estimated", False))
                            )
                            bonus_date_cur = cur_a.get("bonus_tradable_date") or (
                                lock_pair[0]
                                if lock_pair is not None and lock_pair[0]
                                else None
                            )
                            # R7-C3: Only populate split quantity fields when the split actually changed!
                            # Never attach stale historical T-1 `extra_shares` / `new_quantity` on
                            # cash-only revisions or same-split conflict clearances.
                            rev_ev: dict[str, Any] = {
                                "kind": "amount_or_term_revision",
                                "symbol": sym_k,
                                "ex_date": ex_k,
                                "cash_per_share": _safe_float(cur_a.get("cash_per_share")),
                                "split_per_share": cur_split,
                                "old_cash_per_share": _safe_float(prev_a.get("cash_per_share")),
                                "old_split_per_share": prev_split,
                                "record_date": cur_a.get("record_date"),
                                "pay_date": cur_a.get("pay_date"),
                                "pay_date_estimated": pay_est_cur,
                                "bonus_tradable_date": bonus_date_cur,
                                "bonus_tradable_date_estimated": bonus_est_cur,
                                "prior_close": cur_a.get("prior_close"),
                                "ex_ref_price": cur_a.get("ex_ref_price"),
                                "ex_ref_from_exchange": bool(cur_a.get("ex_ref_from_exchange")),
                                **(
                                    {"ex_ref_conflict": cur_a.get("ex_ref_conflict")}
                                    if cur_a.get("ex_ref_conflict")
                                    else {}
                                ),
                                **(
                                    {"conflicting_ex_ref_price": cur_a.get("conflicting_ex_ref_price")}
                                    if cur_a.get("conflicting_ex_ref_price")
                                    else {}
                                ),
                                "confirm_split_revision": confirm_split,
                                "description": str(cur_a.get("description") or ""),
                                "source": str(cur_a.get("source") or "audit_revision"),
                                **(
                                    {
                                        "split_changed": True,
                                        "delta_extra_shares": cur_extra - prev_extra,
                                        "extra_shares": cur_extra,
                                        **(
                                            {"new_quantity": int(cur_a.get("new_quantity") or 0)}
                                            if cur_a.get("new_quantity") is not None
                                            else {}
                                        ),
                                    }
                                    if split_changed
                                    else {}
                                ),
                            }
                            eff_rev_ts = revised_at_ts or default_ts
                            if eff_rev_ts:
                                rev_ev["revised_at"] = eff_rev_ts
                                paired_rev_ts = eff_rev_ts
                            ca_revised_events.append(_stamp_ca_phase(rev_ev, phase))
                            if sym_k and ex_k:
                                term_revised_pairs.add((sym_k, ex_k))
                                allowed_ca_syms.add(sym_k)
                                if ((not bonus_est_cur) and bonus_date_cur) or (
                                    split_changed
                                    and (cur_extra <= 0 or cur_split <= 0.0 or not bonus_date_cur)
                                ):
                                    term_revised_bonus_pairs.add((sym_k, ex_k))
                            applied_mutated = True
                        else:
                            rev_blocked = True
                    elif isinstance(cur_conflict, Mapping) and cur_conflict != prev_conflict:
                        detected = cur_conflict.get("detected_at")
                        updated = cur_conflict.get("updated_at")
                        # Terms can change on an existing split dispute.
                        # Legacy retries have no clock of their own. Use the poll
                        # for those and never date them back to the first dispute.
                        same_notice = (
                            isinstance(prev_conflict, Mapping)
                            and prev_conflict.get("detected_at") == detected
                        )
                        native_conf_ts = updated or (None if same_notice else detected)
                        if _allow_event_ts(native_conf_ts, phase):
                            conflict_ev: dict[str, Any] = {
                                "kind": "split_revision_conflict",
                                **_split_cash_notice(cur_conflict),
                                "symbol": sym_k,
                                "ex_date": ex_k,
                                "cash_per_share": _safe_float(cur_a.get("cash_per_share")),
                                "old_split_per_share": _safe_float(
                                    cur_conflict.get("old_split", cur_a.get("split_per_share"))
                                ),
                                "split_per_share": _safe_float(cur_conflict.get("new_split")),
                                "reported_bonus_tradable_date": cur_conflict.get(
                                    "reported_bonus_tradable_date"
                                ),
                                "confirm_split_revision": False,
                            }
                            if detected:
                                conflict_ev["detected_at"] = detected
                            if updated:
                                conflict_ev["updated_at"] = updated
                            paired_rev_ts = native_conf_ts or default_ts
                            if paired_rev_ts and (updated or same_notice or not detected):
                                conflict_ev["revised_at"] = paired_rev_ts
                            ca_revised_events.append(_stamp_ca_phase(conflict_ev, phase))
                            if sym_k and ex_k:
                                conflict_recorded_pairs.add((sym_k, ex_k))
                            applied_mutated = True
                        else:
                            rev_blocked = True

                    # Check ex_ref_reconciliation independently so same-tick
                    # split_revision_conflict / term revisions never swallow it.
                    prev_ex_ver = bool(prev_a.get("ex_ref_from_exchange"))
                    cur_ex_ver = bool(cur_a.get("ex_ref_from_exchange"))
                    prev_ex_px = _safe_float(prev_a.get("ex_ref_price"))
                    cur_ex_px = _safe_float(cur_a.get("ex_ref_price"))
                    prev_erc = str(prev_a.get("ex_ref_conflict") or "")
                    cur_erc = str(cur_a.get("ex_ref_conflict") or "")
                    cur_conf_ex_px = _safe_float(cur_a.get("conflicting_ex_ref_price"))
                    cap = _safe_float(cur_a.get("max_disputed_bonus_ref"))
                    cap_increased = cap > _safe_float(prev_a.get("max_disputed_bonus_ref"))
                    stop_factor = _safe_float(cur_a.get("position_stop_factor"))
                    prev_stop = _safe_float(prev_a.get("position_stop_factor") or prev_a.get("factor"))
                    # A same-terms retry between observations can be followed by
                    # the same rejected quote. Only the retry changes the stop.
                    retry_ref = 0.
                    if (
                        _quote_ref_conflict(cur_a) and not cur_ex_ver
                        and stop_factor > 0 and prev_stop > 0 and abs(stop_factor - prev_stop) > 1e-10
                    ):
                        retry_ref = round(stop_factor * _safe_float(cur_a.get("prior_close")), 6)
                    c18_synth_upgrade = bool(
                        (not bool(prev_a.get("prior_close_synthesized_from_ex_ref")))
                        and bool(cur_a.get("prior_close_synthesized_from_ex_ref"))
                        and cur_ex_px > 0
                    )
                    # R25-D3 + R32-A6/B12: Also capture newly detected same-amount `ex_ref_conflict`
                    # gated by `_allow_event_ts(..., phase)` so post-close >=15:00 conflicts never
                    # leak into Day D's intraday rollover record!
                    new_same_amt_conflict = bool(
                        cur_erc
                        and (cur_erc != prev_erc or cap_increased or retry_ref > 0)
                        and cur_conf_ex_px > 0
                        and (sym_k, ex_k) not in term_revised_pairs
                    )
                    if new_same_amt_conflict:
                        conf_min_dt: datetime | None = None
                        if phase == "post":
                            conf_min_dt = pre_captured_dt
                            if conf_min_dt is None:
                                prev_app_c = _parse_naive_dt(prev_a.get("applied_at"))
                                if prev_app_c is not None and prev_app_c.date().isoformat() == day_iso:
                                    conf_min_dt = prev_app_c + timedelta(microseconds=1)
                        native_conf_ts = paired_rev_ts or (
                            _latest_ca_event_ts(sym_k, ex_k, min_dt=conf_min_dt)
                            if (max_event_ts and phase != "pre")
                            else None
                        )
                        if _allow_event_ts(native_conf_ts, phase):
                            ex_conf_ev: dict[str, Any] = {
                                "kind": "ex_ref_reconciliation",
                                "symbol": sym_k,
                                "ex_date": ex_k,
                                "ex_ref_price": cur_conf_ex_px,
                                "ex_ref_from_exchange": False,
                                "ex_ref_conflict": cur_erc,
                                "conflicting_ex_ref_price": cur_conf_ex_px,
                                **({"max_disputed_bonus_ref": cap} if cap > 0 else {}),
                                **({"position_stop_factor": stop_factor} if stop_factor > 0 else {}),
                                **({"retry_ex_ref_price": retry_ref} if retry_ref > 0 else {}),
                                "cash_per_share": _safe_float(cur_a.get("cash_per_share")),
                                "split_per_share": _safe_float(cur_a.get("split_per_share")),
                                "pay_date": cur_a.get("pay_date"),
                                "pay_date_estimated": bool(cur_a.get("pay_date_estimated")),
                            }
                            if native_conf_ts or default_ts:
                                ex_conf_ev["revised_at"] = native_conf_ts or default_ts
                            ca_revised_events.append(_stamp_ca_phase(ex_conf_ev, phase))
                            applied_mutated = True
                    elif (
                        cur_ex_px > 0
                        and (
                            c18_synth_upgrade
                            or (
                                cur_ex_ver
                                and (
                                    (not prev_ex_ver)
                                    or abs(cur_ex_px - prev_ex_px) > 1e-6
                                    or (bool(prev_erc) and not bool(cur_erc))
                                )
                            )
                        )
                    ):
                        ex_min_dt: datetime | None = None
                        if phase == "post":
                            ex_min_dt = pre_captured_dt
                            if ex_min_dt is None:
                                prev_app_dt = _parse_naive_dt(prev_a.get("applied_at"))
                                if prev_app_dt is not None and prev_app_dt.date().isoformat() == day_iso:
                                    ex_min_dt = prev_app_dt + timedelta(microseconds=1)
                        native_ex_ts = paired_rev_ts or (
                            _latest_ca_event_ts(sym_k, ex_k, min_dt=ex_min_dt)
                            if (max_event_ts and phase != "pre")
                            else None
                        )
                        # R25-D3: When clearing a prior `ex_ref_conflict`, align timestamp `<=` any
                        # paired receivable `settled_at` so replay ALWAYS clears the conflict BEFORE
                        # `settle_due_corporate_receivables` runs!
                        if bool(prev_erc) and not bool(cur_erc):
                            s_row_match = cur_settled.get((sym_k, ex_k))
                            s_at_match = (
                                str(s_row_match.get("settled_at") or "")
                                if isinstance(s_row_match, Mapping)
                                else ""
                            )
                            s_dt_match = _parse_naive_dt(s_at_match) if s_at_match else None
                            if s_dt_match is not None:
                                earlier_dt = s_dt_match - timedelta(microseconds=1)
                                cur_nat_dt = _parse_naive_dt(native_ex_ts) if native_ex_ts else None
                                if cur_nat_dt is None or earlier_dt < cur_nat_dt:
                                    native_ex_ts = earlier_dt.isoformat()
                        if _allow_event_ts(native_ex_ts, phase):
                            ex_ev: dict[str, Any] = {
                                "kind": "ex_ref_reconciliation",
                                "symbol": sym_k,
                                "ex_date": ex_k,
                                "ex_ref_price": cur_ex_px,
                                "ex_ref_from_exchange": cur_ex_ver,
                                "cleared_ex_ref_conflict": bool(prev_erc and not cur_erc),
                                "cash_per_share": _safe_float(cur_a.get("cash_per_share")),
                                "split_per_share": _safe_float(cur_a.get("split_per_share")),
                                "pay_date": cur_a.get("pay_date"),
                                "pay_date_estimated": bool(cur_a.get("pay_date_estimated")),
                            }
                            eff_ex_ts = native_ex_ts or default_ts
                            if eff_ex_ts:
                                ex_ev["revised_at"] = eff_ex_ts
                            ca_revised_events.append(_stamp_ca_phase(ex_ev, phase))
                            applied_mutated = True

                    if applied_mutated and not rev_blocked:
                        seen_applied[k] = dict(cur_a)
                    elif cascade_applied:
                        upd_casc = dict(prev_a)
                        upd_casc["extra_shares"] = cur_extra
                        seen_applied[k] = upd_casc
            # L09: Capture SETTLED -> PENDING reversals (e.g., pay_date pushed into the future)!
            for sk in sorted(list(seen_settled)):
                if sk not in snap_settled and sk in snap_pending_pay:
                    pay_iso_rev, est_rev = snap_pending_pay[sk]
                    app_s2p = snap_applied.get(f"corp_action_applied:{sk[0]}:{sk[1]}") or {}
                    dr_s2p = (
                        app_s2p.get("date_revisions")
                        if isinstance(app_s2p.get("date_revisions"), list)
                        else []
                    )
                    native_s2p_ts = (
                        str(dr_s2p[-1]["revised_at"])
                        if dr_s2p
                        and isinstance(dr_s2p[-1], Mapping)
                        and dr_s2p[-1].get("revised_at")
                        else None
                    )
                    if not _allow_event_ts(native_s2p_ts, phase):
                        continue
                    seen_settled.discard(sk)
                    seen_pending_pay[sk] = (pay_iso_rev, est_rev)
                    s2p_ev: dict[str, Any] = {
                        "kind": "settled_to_pending",
                        "symbol": sk[0],
                        "ex_date": sk[1],
                        "pay_date": pay_iso_rev,
                        "confirmed": bool(est_rev == 0),
                    }
                    eff_s2p_ts = native_s2p_ts or default_ts
                    if eff_s2p_ts:
                        s2p_ev["revised_at"] = eff_s2p_ts
                    ca_revised_events.append(_stamp_ca_phase(s2p_ev, phase))
            for pk, (pay_iso, est_flag) in sorted(snap_pending_pay.items()):
                prev_entry = seen_pending_pay.get(pk)
                if prev_entry is not None:
                    prev_pay, prev_est = prev_entry
                    if prev_pay != pay_iso or (prev_est == 1 and est_flag == 0):
                        app_pk = snap_applied.get(f"corp_action_applied:{pk[0]}:{pk[1]}") or {}
                        dr_pk = (
                            app_pk.get("date_revisions")
                            if isinstance(app_pk.get("date_revisions"), list)
                            else []
                        )
                        native_pk_ts = (
                            str(dr_pk[-1]["revised_at"])
                            if dr_pk
                            and isinstance(dr_pk[-1], Mapping)
                            and dr_pk[-1].get("revised_at")
                            else None
                        )
                        if not _allow_event_ts(native_pk_ts, phase):
                            continue
                        pay_ev: dict[str, Any] = {
                            "symbol": pk[0],
                            "ex_date": pk[1],
                            "old_pay_date": prev_pay,
                            "pay_date": pay_iso,
                            "confirmed": bool(est_flag == 0),
                        }
                        eff_pk_ts = native_pk_ts or default_ts
                        if eff_pk_ts:
                            pay_ev["revised_at"] = eff_pk_ts
                        ca_revised_events.append(_stamp_ca_phase(pay_ev, phase))
                seen_pending_pay[pk] = (pay_iso, est_flag)
            # R7-C4: When a previously tracked `locked_bonus_shares` row disappears, check whether a
            # bonus-date revision / confirmation occurred (e.g. `update_pending_corporate_action_dates`
            # deleting an obsolete lock when `lock_cap_qty <= 0`) and emit `bonus_lock_date_revision`!
            # Only skip silently when naturally expired (`prev_b[0] <= day_iso and prev_b[1] == 0`)
            # with no date revision (or unrelated removal with no date revision).
            for bk in sorted(list(seen_locked_bonus)):
                if bk not in snap_locked_bonus:
                    prev_b = seen_locked_bonus.get(bk)
                    if (
                        prev_b is not None
                        and bk not in term_revised_bonus_pairs
                        and bk not in conflict_recorded_pairs
                    ):
                        prev_rel, prev_best = prev_b
                        app_key_d = f"corp_action_applied:{bk[0]}:{bk[1]}"
                        cur_app_d = snap_applied.get(app_key_d) or {}
                        prev_app_d = prev_applied_at_entry.get(app_key_d) or {}
                        cur_dr_d = (
                            cur_app_d.get("date_revisions")
                            if isinstance(cur_app_d.get("date_revisions"), list)
                            else []
                        )
                        prev_dr_d = (
                            prev_app_d.get("date_revisions")
                            if isinstance(prev_app_d.get("date_revisions"), list)
                            else []
                        )
                        prev_dr_ts_set = {
                            str(dr_p.get("revised_at") or "").strip()
                            for dr_p in prev_dr_d
                            if isinstance(dr_p, Mapping) and str(dr_p.get("revised_at") or "").strip()
                        }
                        new_dr_d = (
                            cur_dr_d[len(prev_dr_d):]
                            if len(cur_dr_d) > len(prev_dr_d)
                            else []
                        )
                        matched_dr_d = None
                        for dr_item in reversed(new_dr_d):
                            if isinstance(dr_item, Mapping) and dr_item.get("new_bonus_tradable_date"):
                                dr_item_ts = str(dr_item.get("revised_at") or "").strip()
                                if dr_item_ts and dr_item_ts in prev_dr_ts_set:
                                    continue
                                matched_dr_d = dr_item
                                break
                        has_new_bonus_dr = matched_dr_d is not None
                        if bk in cascaded_pairs and not has_new_bonus_dr:
                            seen_locked_bonus.pop(bk, None)
                            continue
                        cur_bdate_d = str(cur_app_d.get("bonus_tradable_date") or "").strip()
                        prev_bdate_d = str(
                            prev_app_d.get("bonus_tradable_date") or prev_rel or ""
                        ).strip()
                        cur_best_d = bool(cur_app_d.get("bonus_tradable_date_estimated", False))
                        prev_best_d = bool(
                            prev_app_d.get("bonus_tradable_date_estimated", prev_best == 1)
                        )
                        bdate_changed_d = bool(
                            cur_bdate_d and prev_bdate_d and cur_bdate_d[:10] != prev_bdate_d[:10]
                        )
                        best_confirmed_d = bool(
                            (prev_best_d or prev_best == 1) and not cur_best_d
                        )
                        bonus_eliminated_d = bool(
                            cur_app_d
                            and (
                                bool(cur_app_d.get("split_revision_conflict"))
                                or (
                                    "extra_shares" in cur_app_d
                                    and int(cur_app_d.get("extra_shares") or 0) <= 0
                                )
                                or (
                                    "split_per_share" in cur_app_d
                                    and _safe_float(cur_app_d.get("split_per_share")) <= 0.0
                                )
                                or (
                                    "bonus_tradable_date" in cur_app_d
                                    and cur_app_d.get("bonus_tradable_date") is None
                                    and not has_new_bonus_dr
                                )
                            )
                        )
                        naturally_expired = bool(
                            prev_rel
                            and prev_rel[:10] <= day_iso
                            and prev_best == 0
                            and not has_new_bonus_dr
                            and not bdate_changed_d
                            and not best_confirmed_d
                        )
                        if (not bonus_eliminated_d) and (not naturally_expired) and (
                            has_new_bonus_dr or bdate_changed_d or best_confirmed_d
                        ):
                            native_del_ts = (
                                str(matched_dr_d["revised_at"])
                                if matched_dr_d is not None and matched_dr_d.get("revised_at")
                                else None
                            )
                            if not _allow_event_ts(native_del_ts, phase):
                                continue
                            new_b_iso_d = (
                                str(matched_dr_d.get("new_bonus_tradable_date") or "").strip()
                                if matched_dr_d is not None
                                else ""
                            ) or cur_bdate_d or prev_rel
                            old_b_iso_d = (
                                str(matched_dr_d.get("old_bonus_tradable_date") or "").strip()
                                if matched_dr_d is not None
                                else ""
                            ) or prev_rel or prev_bdate_d
                            eff_ts_d = native_del_ts or default_ts
                            if new_b_iso_d:
                                bonus_del_ev: dict[str, Any] = {
                                    "kind": "bonus_lock_date_revision",
                                    "symbol": bk[0],
                                    "ex_date": bk[1],
                                    "old_bonus_tradable_date": old_b_iso_d,
                                    "bonus_tradable_date": new_b_iso_d,
                                    "confirmed": True,
                                }
                                if eff_ts_d:
                                    bonus_del_ev["revised_at"] = eff_ts_d
                                ca_revised_events.append(_stamp_ca_phase(bonus_del_ev, phase))
                            if app_key_d in snap_applied:
                                seen_applied[app_key_d] = dict(snap_applied[app_key_d])
                    seen_locked_bonus.pop(bk, None)
            for bk, (rel_iso, best_flag) in sorted(snap_locked_bonus.items()):
                prev_b = seen_locked_bonus.get(bk)
                if prev_b is not None:
                    prev_rel, prev_best = prev_b
                    if prev_best == 0 and best_flag == 1:
                        if bk not in conflict_recorded_pairs:
                            app_b = snap_applied.get(f"corp_action_applied:{bk[0]}:{bk[1]}") or {}
                            sc_b = (
                                app_b.get("split_revision_conflict")
                                if isinstance(app_b.get("split_revision_conflict"), Mapping)
                                else {}
                            )
                            native_lock_ts = sc_b.get("updated_at") or sc_b.get("detected_at")
                            if not _allow_event_ts(native_lock_ts, phase):
                                continue
                            lock_ev: dict[str, Any] = {
                                "kind": "split_revision_conflict_lock",
                                **_split_cash_notice(sc_b),
                                "symbol": bk[0],
                                "ex_date": bk[1],
                                "bonus_tradable_date": rel_iso,
                                "release_date_estimated": 1,
                                "cash_per_share": _safe_float(app_b.get("cash_per_share")),
                                "split_per_share": (
                                    _safe_float(sc_b.get("new_split"))
                                    if sc_b.get("new_split") is not None
                                    else None
                                ),
                                "reported_bonus_tradable_date": sc_b.get(
                                    "reported_bonus_tradable_date"
                                ),
                            }
                            eff_lock_ts = native_lock_ts or default_ts
                            if eff_lock_ts:
                                lock_ev["revised_at"] = eff_lock_ts
                            ca_revised_events.append(_stamp_ca_phase(lock_ev, phase))
                    elif best_flag == 0 and (prev_rel != rel_iso or prev_best == 1):
                        if bk not in term_revised_bonus_pairs:
                            app_key_u = f"corp_action_applied:{bk[0]}:{bk[1]}"
                            app_u = snap_applied.get(app_key_u) or seen_applied.get(app_key_u) or {}
                            date_revs_u = (
                                app_u.get("date_revisions")
                                if isinstance(app_u.get("date_revisions"), list)
                                else []
                            )
                            matched_dr_u = None
                            for dr_item in reversed(date_revs_u):
                                if (
                                    isinstance(dr_item, Mapping)
                                    and str(dr_item.get("new_bonus_tradable_date") or "")[:10] == rel_iso[:10]
                                ):
                                    matched_dr_u = dr_item
                                    break
                            native_u_ts = (
                                str(matched_dr_u["revised_at"])
                                if matched_dr_u and matched_dr_u.get("revised_at")
                                else None
                            )
                            if not _allow_event_ts(native_u_ts, phase):
                                continue
                            eff_u_ts = native_u_ts or default_ts
                            bonus_ev: dict[str, Any] = {
                                "symbol": bk[0],
                                "ex_date": bk[1],
                                "old_bonus_tradable_date": prev_rel,
                                "bonus_tradable_date": rel_iso,
                                "confirmed": True,
                            }
                            if eff_u_ts:
                                bonus_ev["revised_at"] = eff_u_ts
                            ca_revised_events.append(_stamp_ca_phase(bonus_ev, phase))
                            if app_key_u in snap_applied:
                                seen_applied[app_key_u] = dict(snap_applied[app_key_u])
                elif (
                    best_flag == 1
                    and bk not in newly_applied_pairs
                    and bk not in conflict_recorded_pairs
                    and bk not in term_revised_pairs
                    and bk not in cascaded_pairs
                ):
                    app_b = snap_applied.get(f"corp_action_applied:{bk[0]}:{bk[1]}") or {}
                    sc_b = (
                        app_b.get("split_revision_conflict")
                        if isinstance(app_b.get("split_revision_conflict"), Mapping)
                        else {}
                    )
                    native_lock_ts2 = sc_b.get("updated_at") or sc_b.get("detected_at")
                    if not _allow_event_ts(native_lock_ts2, phase):
                        continue
                    lock_ev2: dict[str, Any] = {
                        "kind": "split_revision_conflict_lock",
                        **_split_cash_notice(sc_b),
                        "symbol": bk[0],
                        "ex_date": bk[1],
                        "bonus_tradable_date": rel_iso,
                        "release_date_estimated": 1,
                        "cash_per_share": _safe_float(app_b.get("cash_per_share")),
                        "split_per_share": (
                            _safe_float(sc_b.get("new_split"))
                            if sc_b.get("new_split") is not None
                            else None
                        ),
                        "reported_bonus_tradable_date": sc_b.get(
                            "reported_bonus_tradable_date"
                        ),
                    }
                    eff_lock_ts2 = native_lock_ts2 or default_ts
                    if eff_lock_ts2:
                        lock_ev2["revised_at"] = eff_lock_ts2
                    ca_revised_events.append(_stamp_ca_phase(lock_ev2, phase))
                elif (
                    best_flag == 0
                    and bk not in newly_applied_pairs
                    and bk not in term_revised_bonus_pairs
                    and rel_iso
                    and (
                        f"corp_action_applied:{bk[0]}:{bk[1]}" in snap_applied
                        or f"corp_action_applied:{bk[0]}:{bk[1]}" in seen_applied
                    )
                ):
                    # R6-C5 + R12-C3: Capture newly inserted confirmed `locked_bonus_shares` rows on
                    # previously applied CAs (e.g. `update_pending_corporate_action_dates`
                    # revising `bonus_tradable_date == ex_date` into the future), allowing
                    # `bk in cascaded_pairs` whenever `date_revisions` gained a new bonus-date entry.
                    app_key_n = f"corp_action_applied:{bk[0]}:{bk[1]}"
                    app_n = snap_applied.get(app_key_n) or seen_applied.get(app_key_n) or {}
                    prev_app_n = prev_applied_at_entry.get(app_key_n) or {}
                    date_revs_n = (
                        app_n.get("date_revisions")
                        if isinstance(app_n.get("date_revisions"), list)
                        else []
                    )
                    prev_dr_n = (
                        prev_app_n.get("date_revisions")
                        if isinstance(prev_app_n.get("date_revisions"), list)
                        else []
                    )
                    prev_dr_n_ts = {
                        str(dr_p.get("revised_at") or "").strip()
                        for dr_p in prev_dr_n
                        if isinstance(dr_p, Mapping) and str(dr_p.get("revised_at") or "").strip()
                    }
                    new_dr_n = (
                        date_revs_n[len(prev_dr_n):]
                        if len(date_revs_n) > len(prev_dr_n)
                        else []
                    )
                    matched_new_dr_n = None
                    for dr_item in reversed(new_dr_n):
                        if isinstance(dr_item, Mapping) and dr_item.get("new_bonus_tradable_date"):
                            dr_ts_n = str(dr_item.get("revised_at") or "").strip()
                            if dr_ts_n and dr_ts_n in prev_dr_n_ts:
                                continue
                            matched_new_dr_n = dr_item
                            break
                    has_new_bonus_dr_n = matched_new_dr_n is not None
                    if bk in cascaded_pairs and not has_new_bonus_dr_n:
                        seen_locked_bonus[bk] = (rel_iso, best_flag)
                        continue
                    matched_dr_n = None
                    for dr_item in reversed(date_revs_n):
                        if (
                            isinstance(dr_item, Mapping)
                            and str(dr_item.get("new_bonus_tradable_date") or "")[:10] == rel_iso[:10]
                        ):
                            matched_dr_n = dr_item
                            break
                    if matched_dr_n is None and matched_new_dr_n is not None:
                        matched_dr_n = matched_new_dr_n
                    if matched_dr_n is None and date_revs_n and isinstance(date_revs_n[-1], Mapping):
                        matched_dr_n = date_revs_n[-1]
                    native_b_ts_n = (
                        str(matched_dr_n["revised_at"])
                        if matched_dr_n and matched_dr_n.get("revised_at")
                        else None
                    )
                    if not _allow_event_ts(native_b_ts_n, phase):
                        continue
                    old_b_iso_n = (
                        str(matched_dr_n.get("old_bonus_tradable_date"))
                        if matched_dr_n and matched_dr_n.get("old_bonus_tradable_date")
                        else str(prev_app_n.get("bonus_tradable_date") or bk[1])
                    )
                    eff_b_ts_n = native_b_ts_n or default_ts
                    bonus_ev_new: dict[str, Any] = {
                        "kind": "bonus_lock_date_revision",
                        "symbol": bk[0],
                        "ex_date": bk[1],
                        "old_bonus_tradable_date": old_b_iso_n,
                        "bonus_tradable_date": rel_iso,
                        "confirmed": True,
                    }
                    if eff_b_ts_n:
                        bonus_ev_new["revised_at"] = eff_b_ts_n
                    ca_revised_events.append(_stamp_ca_phase(bonus_ev_new, phase))
                    if app_key_n in snap_applied:
                        seen_applied[app_key_n] = dict(snap_applied[app_key_n])
                seen_locked_bonus[bk] = (rel_iso, best_flag)
            for sk in sorted(snap_settled):
                if sk not in seen_settled:
                    srec = snap_settled[sk]
                    native_set_ts = str(srec["settled_at"]) if srec.get("settled_at") else None
                    if not _allow_event_ts(native_set_ts, phase):
                        continue
                    # Same-tick confirmation + settlement: if this receivable was previously PENDING
                    # with `pay_date_estimated=1` (even if `pay_date` string stayed identical!), emit
                    # a confirmation event BEFORE settlement so replay clears `pay_date_estimated=0`.
                    prev_entry = seen_pending_pay.pop(sk, None)
                    if prev_entry is not None:
                        prev_pay, prev_est = prev_entry
                        if prev_est == 1 or (srec.get("pay_date") and prev_pay != srec["pay_date"]):
                            confirm_ev: dict[str, Any] = {
                                "symbol": sk[0],
                                "ex_date": sk[1],
                                "old_pay_date": prev_pay,
                                "pay_date": str(srec.get("pay_date") or prev_pay),
                                "confirmed": True,
                            }
                            eff_conf_ts = native_set_ts or default_ts
                            if eff_conf_ts:
                                confirm_ev["revised_at"] = eff_conf_ts
                            ca_revised_events.append(_stamp_ca_phase(confirm_ev, phase))
                    ca_settled_events.append(
                        _stamp_ca_phase(
                            {
                                "symbol": sk[0],
                                "ex_date": sk[1],
                                "pay_date": srec.get("pay_date"),
                                "settled_at": native_set_ts or default_ts,
                                "amount": srec.get("amount"),
                            },
                            phase,
                        )
                    )
                    seen_settled.add(sk)

        pre_ca_snap = (
            pre_state.get("_ca_state_snap")
            if isinstance(pre_state, Mapping)
            and isinstance(pre_state.get("_ca_state_snap"), tuple)
            and len(pre_state.get("_ca_state_snap")) == 4
            else None
        )
        if pre_ca_snap is not None:
            _diff_ca_snapshot(
                pre_ca_snap[0],
                pre_ca_snap[1],
                pre_ca_snap[2],
                pre_ca_snap[3],
                phase="pre",
                default_ts=pre_default_ts,
            )
            _diff_ca_snapshot(
                cur_applied,
                cur_settled,
                cur_pending_pay,
                cur_locked_bonus,
                phase="post",
                default_ts=post_default_ts,
            )
        else:
            _diff_ca_snapshot(
                cur_applied,
                cur_settled,
                cur_pending_pay,
                cur_locked_bonus,
                phase=single_pass_phase,
                default_ts=pre_default_ts,
            )
        pre_guard_meta = (
            pre_state.get("_ca_guard_meta")
            if isinstance(pre_state, Mapping)
            and isinstance(pre_state.get("_ca_guard_meta"), Mapping)
            else None
        )
        all_guard_keys = set(cur_guard_meta) | set(seen_guard_meta)
        if pre_guard_meta is not None:
            all_guard_keys |= set(pre_guard_meta)
        for mk in sorted(all_guard_keys):
            prev_mv = seen_guard_meta.get(mk)
            cur_mv = cur_guard_meta.get(mk)
            if pre_guard_meta is not None:
                pre_mv = pre_guard_meta.get(mk)
                if prev_mv != pre_mv:
                    if pre_mv is None:
                        ca_meta_transitions.append({"key": mk, "op": "delete", "phase": "pre"})
                    else:
                        ca_meta_transitions.append({"key": mk, "op": "set", "value": pre_mv, "phase": "pre"})
                if pre_mv != cur_mv and not max_event_ts:
                    if cur_mv is None:
                        ca_meta_transitions.append({"key": mk, "op": "delete", "phase": "post"})
                    else:
                        ca_meta_transitions.append({"key": mk, "op": "set", "value": cur_mv, "phase": "post"})
            elif prev_mv != cur_mv and not max_event_ts:
                meta_ev: dict[str, Any] = (
                    {"key": mk, "op": "delete"}
                    if cur_mv is None
                    else {"key": mk, "op": "set", "value": cur_mv}
                )
                if single_pass_phase is not None:
                    meta_ev["phase"] = single_pass_phase
                ca_meta_transitions.append(meta_ev)
        if not max_event_ts:
            self._seen_ca_guard_meta_by_day[day_iso] = dict(cur_guard_meta)
        elif pre_guard_meta is not None:
            self._seen_ca_guard_meta_by_day[day_iso] = dict(pre_guard_meta)
        return (
            ca_applied_events,
            ca_revised_events,
            ca_settled_events,
            ca_meta_transitions,
            cascaded_share_deltas,
        )

    def record_external_action(
        self,
        *,
        broker: Any,
        day_iso: str,
        action: str,
        payload: Mapping[str, Any],
        occurred_at: datetime | str | None = None,
        pre_state: Mapping[str, Any] | None = None,
        ensure_pre_open: bool = False,
    ) -> dict[str, Any] | None:
        """N26: Append a non-matching audit tick recording a post-snapshot external operator/control action.

        By default, only writes once `pre_open_db.sqlite` exists for `day_iso` so mutations that occurred
        BEFORE the pre-open snapshot was captured remain baked into `pre_open_db.sqlite` without being
        double-applied on replay. Pass `ensure_pre_open=True` only when the caller has NOT yet mutated
        `broker` or explicitly wants snapshot creation first.
        """
        try:
            with self._lock:
                backup_path = self.day_dir(day_iso) / "pre_open_db.sqlite"
                if not backup_path.exists():
                    if ensure_pre_open:
                        bp = self.ensure_pre_open_snapshot(broker, day_iso)
                        if bp is None or not bp.exists():
                            return None
                    else:
                        return None
                self._seed_ca_baseline(day_iso, backup_path)
                self._seed_last_trade_id(day_iso, backup_path)
                if isinstance(occurred_at, datetime):
                    occ_dt = (
                        occurred_at.astimezone(timezone(timedelta(hours=8))).replace(tzinfo=None)
                        if occurred_at.tzinfo is not None
                        else occurred_at
                    )
                elif isinstance(occurred_at, str) and occurred_at.strip():
                    occ_dt = _parse_naive_dt(occurred_at) or cn_now_naive(datetime)
                else:
                    occ_dt = cn_now_naive(datetime)
                occ_iso = occ_dt.isoformat()
                occ_ts = occ_dt.isoformat(timespec="seconds")

                is_reset_action = str(action).strip() == "reset_account"
                post_state = _snapshot_broker_brief(broker)
                cur_seq = self._day_mutation_seq.get(day_iso, 0)
                raw_pre_seq = pre_state.get("_audit_seq") if isinstance(pre_state, Mapping) else None
                pre_state_stale = bool(raw_pre_seq is not None and int(raw_pre_seq) < cur_seq)
                post_orders = post_state.get("orders") or []
                if is_reset_action:
                    transitions = []
                    new_trades = []
                    ca_applied_events = []
                    ca_revised_events = []
                    ca_settled_events = []
                    ca_meta_transitions = []
                    cascaded_share_deltas = []
                else:
                    use_recorded_orders_base = bool(
                        day_iso in self._last_recorded_orders_by_day
                        and (
                            raw_pre_seq is not None
                            or pre_state is None
                            or not (isinstance(pre_state, Mapping) and pre_state)
                        )
                    )
                    if use_recorded_orders_base:
                        transitions = _diff_orders(
                            self._last_recorded_orders_by_day[day_iso], post_orders
                        )
                    elif isinstance(pre_state, Mapping) and pre_state:
                        if pre_state_stale:
                            transitions = []
                        else:
                            pre_orders = pre_state.get("orders") or []
                            transitions = _diff_orders(pre_orders, post_orders)
                    else:
                        transitions = []
                    if isinstance(pre_state, Mapping) and pre_state:
                        pre_max_trade = (
                            int(pre_state["max_trade_id"])
                            if pre_state.get("max_trade_id") is not None
                            else self._seed_last_trade_id(day_iso, backup_path)
                        )
                        if pre_state_stale:
                            pre_max_trade = max(
                                pre_max_trade,
                                self._last_recorded_trade_id_by_day.get(day_iso, 0),
                            )
                    else:
                        pre_max_trade = self._seed_last_trade_id(day_iso, backup_path)
                    new_trades = _fetch_trades_after(broker, pre_max_trade) if post_state else []
                    if post_state:
                        self._last_recorded_trade_id_by_day[day_iso] = max(
                            self._last_recorded_trade_id_by_day.get(day_iso, 0),
                            int(post_state.get("max_trade_id") or 0),
                        )
                    elif new_trades:
                        self._last_recorded_trade_id_by_day[day_iso] = max(
                            self._last_recorded_trade_id_by_day.get(day_iso, 0),
                            max(int(tr["id"]) for tr in new_trades if tr.get("id") is not None),
                        )

                    (
                        ca_applied_events,
                        ca_revised_events,
                        ca_settled_events,
                        ca_meta_transitions,
                        cascaded_share_deltas,
                    ) = self._collect_ca_diffs(
                        broker=broker,
                        day_iso=day_iso,
                        pre_state=(None if pre_state_stale else pre_state),
                        pre_default_ts=occ_ts,
                        post_default_ts=occ_ts,
                        single_pass_phase=("post" if pre_state_stale else "pre"),
                    )

                _brief_keys = (
                    "cash",
                    "dividend_receivable",
                    "etf_mv",
                    "stock_mv",
                    "equity",
                    "position_count",
                    "pending_count",
                )
                seq = self._next_tick_seq(day_iso)
                ddir = self.day_dir(day_iso)
                ddir.mkdir(parents=True, exist_ok=True)
                record = {
                    "tick_seq": seq,
                    "trading_date": day_iso,
                    "start_now": occ_iso,
                    "post_now": occ_iso,
                    "fetch_ms": 0.0,
                    "matching_open": False,
                    "f8_snapshot": None,
                    "provider_trace": None,
                    "ordered_symbols": [],
                    "quotes": {},
                    "pre_state": (
                        {k: pre_state.get(k) for k in _brief_keys}
                        if isinstance(pre_state, Mapping) and pre_state
                        else None
                    ),
                    "post_state": (
                        {k: post_state.get(k) for k in _brief_keys}
                        if post_state
                        else None
                    ),
                    "order_transitions": transitions,
                    "new_trades": new_trades,
                    "corporate_actions_applied": ca_applied_events,
                    "corporate_actions_revised": ca_revised_events,
                    "corporate_actions_settled": ca_settled_events,
                    **(
                        {"cascaded_share_deltas": cascaded_share_deltas}
                        if cascaded_share_deltas
                        else {}
                    ),
                    **(
                        {"ca_metadata_transitions": ca_meta_transitions}
                        if ca_meta_transitions
                        else {}
                    ),
                    "ma_checkpoints": [],
                    "external_actions": [
                        {
                            "action": str(action),
                            "occurred_at": occ_iso,
                            "payload": dict(payload) if isinstance(payload, Mapping) else {},
                        }
                    ],
                    "deferred_state": post_state.get("deferred_state") if post_state else None,
                    "isolated_errors": [],
                }
                _append_jsonl_record(ddir / "ticks.jsonl", record)
                if is_reset_action:
                    self.reset_day_baselines(day_iso)
                else:
                    # R18-C4: Keep in-memory F8 dedup caches synchronized with `sync_signals` and
                    # `apply_open_sentiment_scale` external actions (especially `clear_stale_f8_snapshot`).
                    act_n_ea = str(action or "").strip()
                    pl_ea = payload if isinstance(payload, Mapping) else {}
                    if act_n_ea == "sync_signals":
                        if isinstance(pl_ea.get("f8_watchlist"), Mapping) and pl_ea.get("f8_watchlist"):
                            self._last_f8_watchlist_key_by_day[day_iso] = json.dumps(
                                dict(pl_ea["f8_watchlist"]),
                                sort_keys=True,
                                ensure_ascii=False,
                            )
                        if pl_ea.get("clear_stale_f8_snapshot"):
                            self._last_f8_key_by_day.pop(day_iso, None)
                        if isinstance(pl_ea.get("f8_snapshot"), Mapping) and pl_ea.get("f8_snapshot"):
                            self._last_f8_key_by_day[day_iso] = json.dumps(
                                dict(pl_ea["f8_snapshot"]),
                                sort_keys=True,
                                ensure_ascii=False,
                            )
                    elif act_n_ea == "apply_open_sentiment_scale":
                        if isinstance(pl_ea.get("f8_watchlist"), Mapping) and pl_ea.get("f8_watchlist"):
                            self._last_f8_watchlist_key_by_day[day_iso] = json.dumps(
                                dict(pl_ea["f8_watchlist"]),
                                sort_keys=True,
                                ensure_ascii=False,
                            )
                        if isinstance(pl_ea.get("f8_snapshot"), Mapping) and pl_ea.get("f8_snapshot"):
                            self._last_f8_key_by_day[day_iso] = json.dumps(
                                dict(pl_ea["f8_snapshot"]),
                                sort_keys=True,
                                ensure_ascii=False,
                            )
                self._commit_audit_record_state(day_iso, post_state)
                return record
        except Exception:
            return None

    def record_ma_checkpoint(
        self,
        *,
        broker: Any,
        day_iso: str,
        symbol: str,
        period: int,
        observed_at: datetime,
        checkpoint_bar: Bar,
        day_bars: Sequence[Bar],
        prior_closes: Sequence[float],
        result: Mapping[str, Any] | None = None,
        pre_state: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Append one 14:45 projected-MA checkpoint evaluation chronologically into `ticks.jsonl`."""
        try:
            def _bar_dict(b: Bar) -> dict[str, Any]:
                return {
                    "time": b.time.isoformat(timespec="seconds"),
                    "open": float(b.open),
                    "high": float(b.high),
                    "low": float(b.low),
                    "close": float(b.close),
                    "volume": float(b.volume),
                    "amount": float(b.amount),
                    "closed": bool(b.closed),
                }

            obs_dt = (
                observed_at.astimezone(timezone(timedelta(hours=8))).replace(tzinfo=None)
                if observed_at.tzinfo is not None
                else observed_at
            )
            obs_iso = obs_dt.isoformat()
            obs_ts = obs_dt.isoformat(timespec="seconds")
            payload = {
                "symbol": str(symbol),
                "trading_date": str(day_iso),
                "period": int(period),
                "observed_at": obs_iso,
                "checkpoint_bar": _bar_dict(checkpoint_bar),
                "day_bars": [_bar_dict(b) for b in day_bars],
                "prior_closes": [float(c) for c in prior_closes[-(max(1, int(period)) + 2):]],
                "result_status": str((result or {}).get("status") or ""),
            }
            with self._lock:
                self.ensure_pre_open_snapshot(broker, day_iso)
                post_state_ma = _snapshot_broker_brief(broker)
                cur_seq_ma = self._day_mutation_seq.get(day_iso, 0)
                raw_pre_seq_ma = (
                    pre_state.get("_audit_seq") if isinstance(pre_state, Mapping) else None
                )
                pre_state_stale_ma = bool(
                    raw_pre_seq_ma is not None and int(raw_pre_seq_ma) < cur_seq_ma
                )
                post_orders_ma = post_state_ma.get("orders") or []
                if day_iso in self._last_recorded_orders_by_day and (
                    raw_pre_seq_ma is not None
                    or pre_state is None
                    or not (isinstance(pre_state, Mapping) and pre_state)
                ):
                    transitions_ma = _diff_orders(
                        self._last_recorded_orders_by_day[day_iso], post_orders_ma
                    )
                elif (
                    isinstance(pre_state, Mapping)
                    and pre_state
                    and not pre_state_stale_ma
                    and "orders" in pre_state
                ):
                    transitions_ma = _diff_orders(
                        pre_state.get("orders") or [], post_orders_ma
                    )
                else:
                    transitions_ma = []
                # C4-6: Collect any pre-14:45 CA diffs before recording the MA checkpoint so
                # bonus unlocks / CA applications replay strictly BEFORE `process_projected_ma_checkpoint`!
                (
                    ca_applied_events,
                    ca_revised_events,
                    ca_settled_events,
                    ca_meta_transitions,
                    cascaded_share_deltas,
                ) = self._collect_ca_diffs(
                    broker=broker,
                    day_iso=day_iso,
                    pre_state=None,
                    pre_default_ts=obs_ts,
                    post_default_ts=obs_ts,
                    single_pass_phase="pre",
                )
                _brief_keys_ma = (
                    "cash",
                    "dividend_receivable",
                    "etf_mv",
                    "stock_mv",
                    "equity",
                    "position_count",
                    "pending_count",
                )
                seq = self._next_tick_seq(day_iso)
                ddir = self.day_dir(day_iso)
                ddir.mkdir(parents=True, exist_ok=True)
                record = {
                    "tick_seq": seq,
                    "trading_date": day_iso,
                    "start_now": obs_iso,
                    "post_now": obs_iso,
                    "fetch_ms": 0.0,
                    "matching_open": False,
                    "f8_snapshot": None,
                    "provider_trace": None,
                    "ordered_symbols": [],
                    "quotes": {},
                    "pre_state": (
                        {k: pre_state.get(k) for k in _brief_keys_ma}
                        if isinstance(pre_state, Mapping) and pre_state
                        else None
                    ),
                    "post_state": (
                        {k: post_state_ma.get(k) for k in _brief_keys_ma}
                        if post_state_ma
                        else None
                    ),
                    "order_transitions": transitions_ma,
                    "new_trades": [],
                    "corporate_actions_applied": ca_applied_events,
                    "corporate_actions_revised": ca_revised_events,
                    "corporate_actions_settled": ca_settled_events,
                    **(
                        {"cascaded_share_deltas": cascaded_share_deltas}
                        if cascaded_share_deltas
                        else {}
                    ),
                    **(
                        {"ca_metadata_transitions": ca_meta_transitions}
                        if ca_meta_transitions
                        else {}
                    ),
                    "ma_checkpoints": [payload],
                    "deferred_state": (
                        post_state_ma.get("deferred_state") if post_state_ma else None
                    ),
                    "isolated_errors": [],
                }
                _append_jsonl_record(ddir / "ticks.jsonl", record)
                self._commit_audit_record_state(day_iso, post_state_ma)
                return record
        except Exception:
            return None

    def capture_pre_tick(self, broker: Any, day_iso: str) -> dict[str, Any]:
        """Capture lightweight pre-tick state + ensure pre-open snapshot exists."""
        try:
            with self._lock:
                self.ensure_pre_open_snapshot(broker, day_iso)
                snap = _snapshot_broker_brief(broker)
                if isinstance(snap, dict):
                    db_path = _broker_db_path(broker)
                    snap["_ca_guard_meta"] = _read_broker_ca_guard_metadata(db_path)
                    snap["_ca_state_snap"] = _read_broker_corp_action_state(db_path)
                    snap["_audit_seq"] = self._day_mutation_seq.get(day_iso, 0)
                    rt_cap = replay_time.get()
                    cap_dt = rt_cap if rt_cap is not None else cn_now_naive(datetime)
                    cap_dt_cn = (
                        cap_dt.astimezone(timezone(timedelta(hours=8))).replace(tzinfo=None)
                        if cap_dt.tzinfo is not None
                        else cap_dt
                    )
                    snap["_captured_at"] = cap_dt_cn.isoformat(timespec="seconds")
                    snap["_captured_at_wall"] = rt_cap is None
                    raw_wl_cap = (
                        broker.get_metadata("open_sentiment_top7_watchlist")
                        if hasattr(broker, "get_metadata")
                        else None
                    )
                    if raw_wl_cap:
                        try:
                            wl_cap_parsed = json.loads(str(raw_wl_cap))
                            if isinstance(wl_cap_parsed, dict):
                                snap["_f8_watchlist"] = wl_cap_parsed
                        except Exception:
                            pass
                return snap
        except Exception:
            return {}

    def record_corporate_action_sync(
        self,
        *,
        broker: Any,
        day_iso: str,
        occurred_at: datetime | str | None = None,
        pre_state: Mapping[str, Any] | None = None,
        max_event_ts: str | None = None,
    ) -> dict[str, Any] | None:
        """R7-C6 + R8-C2: Atomically flush intraday (<15:00) CA sync/adjustment diffs into `ticks.jsonl`.

        Emits a non-matching audit record carrying CA events and order transitions (with empty
        `external_actions` so replay executes only the native CA events without unknown-action
        warnings). Returns `None` without writing when `pre_open_db.sqlite` does not exist yet,
        when `occurred_at >= 15:00`, or when no CA/order mutation occurred.
        """
        try:
            with self._lock:
                backup_path = self.day_dir(day_iso) / "pre_open_db.sqlite"
                if not backup_path.exists():
                    return None
                self._seed_ca_baseline(day_iso, backup_path)
                self._seed_last_trade_id(day_iso, backup_path)
                if isinstance(occurred_at, datetime):
                    occ_dt = (
                        occurred_at.astimezone(timezone(timedelta(hours=8))).replace(tzinfo=None)
                        if occurred_at.tzinfo is not None
                        else occurred_at
                    )
                elif isinstance(occurred_at, str) and occurred_at.strip():
                    occ_dt = _parse_naive_dt(occurred_at) or cn_now_naive(datetime)
                else:
                    occ_dt = cn_now_naive(datetime)
                occ_day_iso = occ_dt.date().isoformat()
                if occ_day_iso > day_iso or (occ_day_iso == day_iso and occ_dt.hour >= 15):
                    return None
                occ_iso = occ_dt.isoformat(timespec="milliseconds")
                occ_ts = occ_dt.isoformat(timespec="seconds")

                post_state = _snapshot_broker_brief(broker)
                cur_seq = self._day_mutation_seq.get(day_iso, 0)
                raw_pre_seq = pre_state.get("_audit_seq") if isinstance(pre_state, Mapping) else None
                pre_state_stale = bool(raw_pre_seq is not None and int(raw_pre_seq) < cur_seq)
                post_orders = post_state.get("orders") or []
                use_recorded_orders_base = bool(
                    day_iso in self._last_recorded_orders_by_day
                    and (
                        raw_pre_seq is not None
                        or pre_state is None
                        or not (isinstance(pre_state, Mapping) and pre_state)
                    )
                )
                if use_recorded_orders_base:
                    transitions = _diff_orders(
                        self._last_recorded_orders_by_day[day_iso], post_orders
                    )
                elif isinstance(pre_state, Mapping) and pre_state:
                    if pre_state_stale:
                        transitions = []
                    else:
                        pre_orders = pre_state.get("orders") or []
                        transitions = _diff_orders(pre_orders, post_orders)
                else:
                    transitions = []
                if isinstance(pre_state, Mapping) and pre_state:
                    pre_max_trade = (
                        int(pre_state["max_trade_id"])
                        if pre_state.get("max_trade_id") is not None
                        else self._seed_last_trade_id(day_iso, backup_path)
                    )
                else:
                    pre_max_trade = self._seed_last_trade_id(day_iso, backup_path)
                pre_max_trade = max(pre_max_trade, self._last_recorded_trade_id_by_day.get(day_iso, 0))
                new_trades = _fetch_trades_after(broker, pre_max_trade) if post_state else []
                transitions, new_trades = self._filter_transitions_and_trades_by_cutoff(
                    broker, day_iso, max_event_ts, transitions, new_trades
                )
                if post_state and not max_event_ts:
                    self._last_recorded_trade_id_by_day[day_iso] = max(
                        self._last_recorded_trade_id_by_day.get(day_iso, 0),
                        int(post_state.get("max_trade_id") or 0),
                    )
                elif new_trades:
                    self._last_recorded_trade_id_by_day[day_iso] = max(
                        self._last_recorded_trade_id_by_day.get(day_iso, 0),
                        max(int(tr["id"]) for tr in new_trades if tr.get("id") is not None),
                    )

                (
                    ca_applied_events,
                    ca_revised_events,
                    ca_settled_events,
                    ca_meta_transitions,
                    cascaded_share_deltas,
                ) = self._collect_ca_diffs(
                    broker=broker,
                    day_iso=day_iso,
                    pre_state=(None if pre_state_stale else pre_state),
                    pre_default_ts=occ_ts,
                    post_default_ts=occ_ts,
                    single_pass_phase=("post" if pre_state_stale else "pre"),
                    max_event_ts=max_event_ts,
                )
                if (
                    not ca_applied_events
                    and not ca_revised_events
                    and not ca_settled_events
                    and not ca_meta_transitions
                    and not cascaded_share_deltas
                    and not transitions
                    and not new_trades
                ):
                    return None

                _brief_keys = (
                    "cash",
                    "dividend_receivable",
                    "etf_mv",
                    "stock_mv",
                    "equity",
                    "position_count",
                    "pending_count",
                )
                seq = self._next_tick_seq(day_iso)
                ddir = self.day_dir(day_iso)
                ddir.mkdir(parents=True, exist_ok=True)
                record = {
                    "tick_seq": seq,
                    "trading_date": day_iso,
                    "start_now": occ_iso,
                    "post_now": occ_iso,
                    "fetch_ms": 0.0,
                    "matching_open": False,
                    "f8_snapshot": None,
                    "provider_trace": None,
                    "ordered_symbols": [],
                    "quotes": {},
                    "pre_state": (
                        {k: pre_state.get(k) for k in _brief_keys}
                        if isinstance(pre_state, Mapping) and pre_state
                        else None
                    ),
                    "post_state": (
                        {k: post_state.get(k) for k in _brief_keys}
                        if post_state
                        else None
                    ),
                    "order_transitions": transitions,
                    "new_trades": new_trades,
                    "corporate_actions_applied": ca_applied_events,
                    "corporate_actions_revised": ca_revised_events,
                    "corporate_actions_settled": ca_settled_events,
                    **(
                        {"cascaded_share_deltas": cascaded_share_deltas}
                        if cascaded_share_deltas
                        else {}
                    ),
                    **(
                        {"ca_metadata_transitions": ca_meta_transitions}
                        if ca_meta_transitions
                        else {}
                    ),
                    "ma_checkpoints": [],
                    "external_actions": [],
                    "deferred_state": post_state.get("deferred_state") if post_state else None,
                    "isolated_errors": [],
                }
                _append_jsonl_record(ddir / "ticks.jsonl", record)
                self._commit_audit_record_state(
                    day_iso,
                    post_state,
                    cutoff_active=bool(max_event_ts),
                    surviving_transitions=transitions,
                )
                return record
        except Exception:
            return None

    def record_tick(
        self,
        *,
        broker: Any,
        day_iso: str,
        start_now: datetime,
        post_now: datetime,
        matching_open: bool,
        quotes: Mapping[str, Any],
        ordered_symbols: Sequence[str],
        f8_snapshot: Mapping[str, Any] | None,
        provider_trace: Mapping[str, Any] | None,
        pre_state: Mapping[str, Any],
        isolated_errors: Sequence[str],
        close_mark_only: bool = False,
        boundary_skipped_symbols: set[str] | frozenset[str] | Sequence[str] | None = None,
        etf_preregistered_symbols: set[str] | frozenset[str] | Sequence[str] | None = None,
        symbol_decision_at: Mapping[str, str] | None = None,
        close_receipt: str | None = None,
    ) -> dict[str, Any] | None:
        """Append one complete forensic record to `ticks.jsonl`."""
        try:
            eff_close_mark_only = bool(close_mark_only and not matching_open)
            post_naive_rt = (
                post_now.astimezone(timezone(timedelta(hours=8))).replace(tzinfo=None)
                if post_now.tzinfo is not None
                else post_now
            )
            post_day_rt = post_naive_rt.date().isoformat()
            close_cutoff_iso: str | None = (
                f"{day_iso}T14:59:59"
                if (
                    eff_close_mark_only
                    and (
                        post_day_rt > day_iso
                        or (post_day_rt == day_iso and post_naive_rt.hour >= 15)
                    )
                )
                else None
            )
            has_pre_state = isinstance(pre_state, Mapping) and bool(pre_state)
            has_pre_orders = isinstance(pre_state, Mapping) and "orders" in pre_state

            skipped_syms: set[str] = set()
            if boundary_skipped_symbols:
                for _bs in boundary_skipped_symbols:
                    if _bs is not None and str(_bs).strip():
                        _bs_s = str(_bs).strip()
                        skipped_syms.add(_bs_s)
                        skipped_syms.add(normalize_symbol(_bs_s))

            etf_prereg_syms: set[str] = set()
            if etf_preregistered_symbols:
                for _es in etf_preregistered_symbols:
                    if _es is not None and str(_es).strip():
                        _es_s = str(_es).strip()
                        etf_prereg_syms.add(_es_s)
                        etf_prereg_syms.add(normalize_symbol(_es_s))

            dec_at_map: dict[str, str] = {}
            if symbol_decision_at:
                for _ds, _dv in symbol_decision_at.items():
                    if _ds is not None and _dv is not None and str(_ds).strip() and str(_dv).strip():
                        _ds_s = str(_ds).strip()
                        _dv_s = str(_dv).strip()
                        dec_at_map[_ds_s] = _dv_s
                        dec_at_map[normalize_symbol(_ds_s)] = _dv_s

            quote_records: dict[str, dict[str, Any]] = {}
            for sym, q in quotes.items():
                sym_str = str(sym)
                sym_norm = normalize_symbol(sym_str)
                is_boundary_skipped = bool(
                    skipped_syms
                    and (sym_str in skipped_syms or sym_norm in skipped_syms)
                )
                is_etf_prereg = bool(
                    etf_prereg_syms
                    and (sym_str in etf_prereg_syms or sym_norm in etf_prereg_syms)
                )
                dec_iso = (
                    None
                    if is_boundary_skipped
                    else (dec_at_map.get(sym_str) or dec_at_map.get(sym_norm))
                )
                dec_dt = _parse_naive_dt(dec_iso) if dec_iso else None
                val_now = dec_dt if dec_dt is not None else post_now
                # R32-B4/B5/B12: Preserve `open=None` and `name=None` faithfully (never coerce
                # `None` to `0.0` or `""` which breaks R26-B5 verified_daily_open & Q05 name checks),
                # and emit explicit `etf_preregistered` boolean for every T+0 ETF on matching ticks!
                raw_open_q = getattr(q, "open", None)
                raw_name_q = getattr(q, "name", None)
                quote_records[sym_str] = {
                    "price": _safe_float(getattr(q, "price", 0.0)),
                    "open": (None if raw_open_q is None else _safe_float(raw_open_q)),
                    "high": _safe_float(getattr(q, "high", 0.0)),
                    "low": _safe_float(getattr(q, "low", 0.0)),
                    "prev_close": _safe_float(getattr(q, "previous_close", 0.0)),
                    "volume": _safe_float(getattr(q, "volume", 0.0)),
                    "amount": _safe_float(getattr(q, "amount", 0.0)),
                    "vwap": _quote_vwap(q),
                    "name": (None if raw_name_q is None else str(raw_name_q)),
                    "is_delisting": "退" in str(raw_name_q or ""),
                    "last_trade_time": getattr(q, "last_trade_time", None),
                    "received_at": getattr(q, "received_at", None),
                    "source": getattr(q, "source", None),
                    "matching_valid": (
                        False
                        if is_boundary_skipped
                        else bool(
                            is_quote_matching_valid(
                                q, val_now, max_age_seconds=60.0, require_open=False
                            )
                        )
                    ),
                    "buy_matching_valid": (
                        False
                        if is_boundary_skipped
                        else bool(
                            is_quote_matching_valid(
                                q, val_now, max_age_seconds=60.0, require_open=True
                            )
                        )
                    ),
                    **(
                        {"etf_preregistered": bool(is_etf_prereg)}
                        if (is_etf_prereg or (matching_open and is_t0_etf_symbol(sym_norm or sym_str)))
                        else {}
                    ),
                    **({"decision_at": dec_iso} if dec_iso else {}),
                }

            f8_compact = None
            if isinstance(f8_snapshot, Mapping):
                top7_obj = f8_snapshot.get("top7")
                breadth_obj = f8_snapshot.get("breadth")
                f8_compact = {
                    "trading_date": f8_snapshot.get("trading_date"),
                    "complete": bool(f8_snapshot.get("complete")),
                    "evaluated_at": f8_snapshot.get("evaluated_at"),
                    **(
                        {"top7_first_ready_at": f8_snapshot.get("top7_first_ready_at")}
                        if f8_snapshot.get("top7_first_ready_at")
                        else {}
                    ),
                    "watchlist_as_of": f8_snapshot.get("watchlist_as_of"),
                    "watchlist_fingerprint": f8_snapshot.get("watchlist_fingerprint") or "",
                    "top7": top7_obj,
                    "breadth": breadth_obj,
                    "top7_triggered": (
                        bool(f8_snapshot.get("top7_triggered"))
                        if f8_snapshot.get("top7_triggered") is not None
                        else (
                            bool(top7_obj.get("triggered"))
                            if isinstance(top7_obj, Mapping) and top7_obj.get("triggered") is not None
                            else None
                        )
                    ),
                    "open_down_triggered": (
                        bool(f8_snapshot.get("open_down_triggered"))
                        if f8_snapshot.get("open_down_triggered") is not None
                        else (
                            bool(breadth_obj.get("triggered"))
                            if isinstance(breadth_obj, Mapping) and breadth_obj.get("triggered") is not None
                            else None
                        )
                    ),
                    "scale": f8_snapshot.get("scale"),
                    "scales": f8_snapshot.get("scales"),
                }

            with self._lock:
                backup_path_rt = self.day_dir(day_iso) / "pre_open_db.sqlite"
                self._seed_ca_baseline(day_iso, backup_path_rt)
                self._seed_last_trade_id(day_iso, backup_path_rt)
                # R11-C1 + R11-C6: Compute `start_after_close` and `pre_captured_after_close`
                # upfront so both F8 watchlist filtering (R11-C5) and forward-only CA guards
                # (R11-C6) share identical post-close boundaries.
                start_naive_rt = (
                    start_now.astimezone(timezone(timedelta(hours=8))).replace(tzinfo=None)
                    if start_now.tzinfo is not None
                    else start_now
                )
                start_day_rt = start_naive_rt.date().isoformat()
                start_after_close_rt = bool(
                    close_cutoff_iso
                    and (
                        start_day_rt > day_iso
                        or (start_day_rt == day_iso and start_naive_rt.hour >= 15)
                    )
                )
                cap_dt_rt = (
                    _parse_naive_dt(pre_state.get("_captured_at"))
                    if isinstance(pre_state, Mapping)
                    else None
                )
                pre_captured_after_close = False
                if close_cutoff_iso and cap_dt_rt is not None:
                    cap_day_rt = cap_dt_rt.date().isoformat()
                    if (cap_day_rt == day_iso and cap_dt_rt.hour >= 15) or (
                        cap_day_rt > day_iso
                        and (
                            not bool(pre_state.get("_captured_at_wall"))
                            or (
                                post_naive_rt is not None
                                and abs((cap_dt_rt - post_naive_rt).total_seconds()) <= 86400
                            )
                        )
                    ):
                        pre_captured_after_close = True

                # R11-C5: Read `open_sentiment_top7_watchlist` inside `self._lock`, and when
                # `close_cutoff_iso` is active NEVER leak a post-close next-day watchlist
                # (`as_of >= day_iso` or empty/invalid) into Day `D` `ticks.jsonl`.
                wl_parsed_cur: dict[str, Any] | None = None
                wl_key_cur: str | None = None
                if close_cutoff_iso:
                    cand_wl: Any = (
                        pre_state.get("_f8_watchlist")
                        if (isinstance(pre_state, Mapping) and not pre_captured_after_close)
                        else None
                    )
                    if (
                        not isinstance(cand_wl, Mapping)
                        and not start_after_close_rt
                        and not pre_captured_after_close
                    ):
                        raw_wl_ro = (
                            broker.get_metadata("open_sentiment_top7_watchlist")
                            if hasattr(broker, "get_metadata")
                            else None
                        )
                        if raw_wl_ro:
                            try:
                                parsed_wl_ro = json.loads(str(raw_wl_ro))
                                if isinstance(parsed_wl_ro, dict):
                                    cand_wl = parsed_wl_ro
                            except Exception:
                                cand_wl = None
                    if isinstance(cand_wl, Mapping):
                        cand_as_of = str(cand_wl.get("as_of") or "").strip()[:10]
                        cand_as_of_valid = False
                        if len(cand_as_of) == 10:
                            try:
                                date.fromisoformat(cand_as_of)
                                cand_as_of_valid = cand_as_of < day_iso
                            except ValueError:
                                cand_as_of_valid = False
                        if cand_as_of_valid:
                            wl_fp_ok = True
                            if isinstance(f8_compact, Mapping):
                                top7_fc = f8_compact.get("top7")
                                f8_fp_req = str(
                                    f8_compact.get("watchlist_fingerprint")
                                    or (
                                        top7_fc.get("watchlist_fingerprint")
                                        if isinstance(top7_fc, Mapping)
                                        else ""
                                    )
                                    or ""
                                ).strip()
                                if f8_fp_req:
                                    try:
                                        cand_fp = str(
                                            watchlist_fingerprint(dict(cand_wl)) or ""
                                        ).strip()
                                    except Exception:
                                        cand_fp = ""
                                    wl_fp_ok = bool(cand_fp and cand_fp == f8_fp_req)
                            if wl_fp_ok:
                                wl_parsed_cur = dict(cand_wl)
                                wl_key_cur = json.dumps(
                                    wl_parsed_cur, sort_keys=True, ensure_ascii=False
                                )
                else:
                    pre_wl_obj = (
                        pre_state.get("_f8_watchlist")
                        if isinstance(pre_state, Mapping)
                        else None
                    )
                    if isinstance(pre_wl_obj, Mapping):
                        wl_parsed_cur = dict(pre_wl_obj)
                        wl_key_cur = json.dumps(
                            wl_parsed_cur, sort_keys=True, ensure_ascii=False
                        )
                    else:
                        raw_wl_meta = (
                            broker.get_metadata("open_sentiment_top7_watchlist")
                            if hasattr(broker, "get_metadata")
                            else None
                        )
                        if raw_wl_meta:
                            try:
                                wl_parsed = json.loads(str(raw_wl_meta))
                                if isinstance(wl_parsed, dict):
                                    wl_parsed_cur = wl_parsed
                                    wl_key_cur = json.dumps(
                                        wl_parsed, sort_keys=True, ensure_ascii=False
                                    )
                            except Exception:
                                wl_parsed_cur = None
                                wl_key_cur = None

                f8_watchlist_emit: dict[str, Any] | None = None
                if (
                    wl_parsed_cur is not None
                    and wl_key_cur is not None
                    and self._last_f8_watchlist_key_by_day.get(day_iso) != wl_key_cur
                ):
                    f8_watchlist_emit = wl_parsed_cur
                post_state = _snapshot_broker_brief(broker)
                cur_seq = self._day_mutation_seq.get(day_iso, 0)
                raw_pre_seq = (
                    pre_state.get("_audit_seq") if isinstance(pre_state, Mapping) else None
                )
                pre_state_stale = bool(raw_pre_seq is not None and int(raw_pre_seq) < cur_seq)
                if eff_close_mark_only and not has_pre_state:
                    transitions = []
                    new_trades = []
                else:
                    post_orders = post_state.get("orders") or []
                    if day_iso in self._last_recorded_orders_by_day and (
                        raw_pre_seq is not None
                        or pre_state is None
                        or not has_pre_state
                    ):
                        base_orders = self._last_recorded_orders_by_day[day_iso]
                        transitions = _diff_orders(base_orders, post_orders)
                    elif pre_state_stale:
                        if isinstance(pre_state, Mapping) and isinstance(
                            pre_state.get("_fresh_orders"), list
                        ):
                            base_orders = pre_state["_fresh_orders"]
                        else:
                            base_orders = post_orders
                        transitions = _diff_orders(base_orders, post_orders)
                    elif has_pre_orders:
                        transitions = _diff_orders(pre_state.get("orders") or [], post_orders)
                    elif eff_close_mark_only:
                        transitions = []
                    else:
                        transitions = _diff_orders([], post_orders)
                    if isinstance(pre_state, Mapping) and pre_state.get("max_trade_id") is not None:
                        pre_max_trade = int(pre_state["max_trade_id"])
                        if eff_close_mark_only or pre_state_stale:
                            pre_max_trade = max(
                                pre_max_trade,
                                self._last_recorded_trade_id_by_day.get(day_iso, 0),
                            )
                        new_trades = _fetch_trades_after(broker, pre_max_trade) if post_state else []
                    elif eff_close_mark_only:
                        new_trades = []
                    else:
                        pre_max_trade = self._seed_last_trade_id(
                            day_iso, self.day_dir(day_iso) / "pre_open_db.sqlite"
                        )
                        new_trades = _fetch_trades_after(broker, pre_max_trade) if post_state else []
                    # R7-C6: On post-close rollover ticks (`>= 15:00`), never sweep `>= 15:00:00`
                    # order cancellations/fills or trades into intraday `ticks.jsonl`!
                    transitions, new_trades = self._filter_transitions_and_trades_by_cutoff(
                        broker, day_iso, close_cutoff_iso, transitions, new_trades
                    )
                f8_key_cur = (
                    json.dumps(f8_compact, sort_keys=True, ensure_ascii=False)
                    if f8_compact is not None
                    else None
                )
                f8_changed = bool(
                    f8_key_cur is not None
                    and self._last_f8_key_by_day.get(day_iso) != f8_key_cur
                )
                ca_applied_events: list[dict[str, Any]] = []
                ca_revised_events: list[dict[str, Any]] = []
                ca_settled_events: list[dict[str, Any]] = []
                ca_meta_transitions: list[dict[str, Any]] = []
                cascaded_share_deltas: list[dict[str, Any]] = []
                if (not eff_close_mark_only) or has_pre_state:
                    start_after_close = False
                    if eff_close_mark_only:
                        close_cap_dt = datetime.fromisoformat(f"{day_iso}T14:59:59")
                        start_naive = (
                            start_now.astimezone(timezone(timedelta(hours=8))).replace(tzinfo=None)
                            if start_now.tzinfo is not None
                            else start_now
                        )
                        start_day_rt = start_naive.date().isoformat()
                        start_after_close = bool(
                            close_cutoff_iso
                            and (
                                start_day_rt > day_iso
                                or (start_day_rt == day_iso and start_naive.hour >= 15)
                            )
                        )
                        if start_day_rt == day_iso and start_naive < close_cap_dt:
                            tick_ca_ts = start_naive.isoformat(timespec="seconds")
                        else:
                            tick_ca_ts = close_cap_dt.isoformat(timespec="seconds")
                    else:
                        tick_ca_ts = post_now.isoformat(timespec="seconds")
                    # R8-C1 + R9-C2 + R11-C6: Diff forward-only (`pre_state=None, single_pass_phase="post"`)
                    # when `pre_state` is stale (`_audit_seq < _day_mutation_seq`), `start_after_close`,
                    # or `pre_captured_after_close`. When rollover `pre_state` is FRESH (<15:00),
                    # pass `pre_state` cleanly so pre-15:00 `ca_metadata_transitions` and pre-15:00
                    # timestamp-less CA events are preserved while `max_event_ts` rejects >=15:00!
                    use_forward_only_ca = bool(
                        pre_state_stale or start_after_close or pre_captured_after_close
                    )
                    (
                        ca_applied_events,
                        ca_revised_events,
                        ca_settled_events,
                        ca_meta_transitions,
                        cascaded_share_deltas,
                    ) = self._collect_ca_diffs(
                        broker=broker,
                        day_iso=day_iso,
                        pre_state=(None if use_forward_only_ca else pre_state),
                        pre_default_ts=tick_ca_ts,
                        post_default_ts=tick_ca_ts,
                        single_pass_phase=("post" if use_forward_only_ca else None),
                        max_event_ts=close_cutoff_iso,
                    )
                if (
                    eff_close_mark_only
                    and not close_receipt
                    and not quote_records
                    and not transitions
                    and not new_trades
                    and not ca_applied_events
                    and not ca_revised_events
                    and not ca_settled_events
                    and not ca_meta_transitions
                    and not cascaded_share_deltas
                    and not f8_changed
                    and f8_watchlist_emit is None
                ):
                    return None
                if f8_key_cur is not None:
                    self._last_f8_key_by_day[day_iso] = f8_key_cur
                if f8_watchlist_emit is not None and wl_key_cur is not None:
                    self._last_f8_watchlist_key_by_day[day_iso] = wl_key_cur

                seq = self._next_tick_seq(day_iso)
                if post_state and not close_cutoff_iso:
                    self._last_recorded_trade_id_by_day[day_iso] = max(
                        self._last_recorded_trade_id_by_day.get(day_iso, 0),
                        int(post_state.get("max_trade_id") or 0),
                    )
                elif new_trades:
                    self._last_recorded_trade_id_by_day[day_iso] = max(
                        self._last_recorded_trade_id_by_day.get(day_iso, 0),
                        max(int(tr["id"]) for tr in new_trades if tr.get("id") is not None),
                    )
                ddir = self.day_dir(day_iso)
                ddir.mkdir(parents=True, exist_ok=True)
                record = {
                    "tick_seq": seq,
                    "trading_date": day_iso,
                    "start_now": start_now.isoformat(timespec="milliseconds"),
                    "post_now": post_now.isoformat(timespec="milliseconds"),
                    "fetch_ms": round(
                        max(0.0, (post_now - start_now).total_seconds() * 1000.0), 1
                    ),
                    "matching_open": bool(matching_open),
                    **({"close_mark_only": True} if eff_close_mark_only else {}),
                    **({"f8_watchlist": f8_watchlist_emit} if f8_watchlist_emit is not None else {}),
                    "f8_snapshot": f8_compact,
                    "provider_trace": dict(provider_trace) if provider_trace else None,
                    "ordered_symbols": list(ordered_symbols),
                    "lunch_marks": "skip",
                    **({"close_receipt": close_receipt} if close_receipt and eff_close_mark_only else {}),
                    "quotes": quote_records,
                    "pre_state": {
                        k: pre_state.get(k)
                        for k in (
                            "cash",
                            "dividend_receivable",
                            "etf_mv",
                            "stock_mv",
                            "equity",
                            "position_count",
                            "pending_count",
                        )
                    }
                    if pre_state
                    else None,
                    "post_state": {
                        k: post_state.get(k)
                        for k in (
                            "cash",
                            "dividend_receivable",
                            "etf_mv",
                            "stock_mv",
                            "equity",
                            "position_count",
                            "pending_count",
                        )
                    }
                    if post_state
                    else None,
                    "order_transitions": transitions,
                    "new_trades": new_trades,
                    "corporate_actions_applied": ca_applied_events,
                    "corporate_actions_revised": ca_revised_events,
                    "corporate_actions_settled": ca_settled_events,
                    **(
                        {"cascaded_share_deltas": cascaded_share_deltas}
                        if cascaded_share_deltas
                        else {}
                    ),
                    **(
                        {"ca_metadata_transitions": ca_meta_transitions}
                        if ca_meta_transitions
                        else {}
                    ),
                    "deferred_state": post_state.get("deferred_state") if post_state else None,
                    "isolated_errors": list(isolated_errors),
                }
                _append_jsonl_record(ddir / "ticks.jsonl", record)
                self._commit_audit_record_state(
                    day_iso,
                    post_state,
                    cutoff_active=bool(close_cutoff_iso),
                    surviving_transitions=transitions,
                )
                return record
        except Exception:
            return None


# ============================================================
# Post-Close 3-Way Replay & Reconciliation Engine
# ============================================================
def _load_ticks_with_stats(ticks_path: Path) -> tuple[list[dict[str, Any]], int]:
    ticks: list[dict[str, Any]] = []
    corrupt_count = 0
    if not ticks_path.exists():
        return ticks, 0
    try:
        raw_bytes = ticks_path.read_bytes()
    except OSError:
        return ticks, 0
    for raw_line in raw_bytes.splitlines():
        if not raw_line.strip():
            continue
        try:
            line = raw_line.decode("utf-8").strip()
        except UnicodeDecodeError:
            corrupt_count += 1
            continue
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            corrupt_count += 1
            continue
        if not isinstance(obj, dict):
            corrupt_count += 1
            continue
        ticks.append(obj)
    return ticks, corrupt_count


def _load_ticks(ticks_path: Path) -> list[dict[str, Any]]:
    ticks, _corrupt = _load_ticks_with_stats(ticks_path)
    return ticks


def _atomic_write_text(path: Path, text: str) -> None:
    """Write text via a unique per-call temp file in `path.parent` and atomic `os.replace`."""
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = fh.name
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        _replace_with_retry(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _demote_post_phase_events(events: Sequence[Any]) -> list[Any]:
    out: list[Any] = []
    for ev in events:
        if isinstance(ev, Mapping) and str(ev.get("phase") or "").strip().lower() == "post":
            ev_copy = dict(ev)
            ev_copy["phase"] = "pre"
            out.append(ev_copy)
        else:
            out.append(ev)
    return out


def _downsample_ticks_to_minutes(
    ticks: Sequence[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Collapse 10s recorded ticks into 1-minute snapshots and preserve post-snapshot CA/close-mark events."""
    buckets: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    emitted_items: list[tuple[str, Any]] = []
    pending_ca_applied: list[dict[str, Any]] = []
    pending_ca_revised: list[dict[str, Any]] = []
    pending_ca_settled: list[dict[str, Any]] = []
    pending_ca_meta: list[dict[str, Any]] = []
    pending_ma_checkpoints: list[dict[str, Any]] = []
    pending_external_actions: list[dict[str, Any]] = []
    pending_f8_watchlist: tuple[dict[str, Any], str] | None = None
    pending_f8_snapshot: tuple[dict[str, Any], str] | None = None
    pending_f8_snapshot_post_now = ""
    pending_ea_clears_wl = False
    pending_ea_clears_f8 = False
    pending_ea_f8_unbounded = False
    active_f8_clear_cutoff: datetime | None = None
    seen_f8_keys: set[str] = set()
    superseded_f8_keys: set[str] = set()
    post_close_bucket: dict[str, Any] | None = None
    last_non_matching_post_now = ""

    def _flush_pending_f8_snapshot_tick() -> None:
        nonlocal pending_f8_watchlist, pending_f8_snapshot, pending_f8_snapshot_post_now
        nonlocal pending_ea_clears_wl, pending_ea_clears_f8, pending_ea_f8_unbounded
        if pending_f8_snapshot is None:
            return
        emitted_items.append(
            (
                "non_matching",
                {
                    "post_now": pending_f8_snapshot_post_now or last_non_matching_post_now or "",
                    "matching_open": False,
                    **(
                        {
                            "f8_watchlist": pending_f8_watchlist[0],
                            **(
                                {"f8_watchlist_at": pending_f8_watchlist[1]}
                                if pending_f8_watchlist[1]
                                else {}
                            ),
                        }
                        if pending_f8_watchlist is not None
                        else {}
                    ),
                    "f8_snapshot": pending_f8_snapshot[0],
                    **(
                        {"f8_snapshot_at": pending_f8_snapshot[1]}
                        if pending_f8_snapshot[1]
                        else {}
                    ),
                    "ordered_symbols": [],
                    "quotes": {},
                    "corporate_actions_applied": list(pending_ca_applied),
                    "corporate_actions_revised": list(pending_ca_revised),
                    "corporate_actions_settled": list(pending_ca_settled),
                    **(
                        {"ca_metadata_transitions": list(pending_ca_meta)}
                        if pending_ca_meta
                        else {}
                    ),
                    "ma_checkpoints": list(pending_ma_checkpoints),
                    "external_actions": list(pending_external_actions),
                },
            )
        )
        pending_f8_watchlist = None
        pending_f8_snapshot = None
        pending_f8_snapshot_post_now = ""
        pending_ca_applied.clear()
        pending_ca_revised.clear()
        pending_ca_settled.clear()
        pending_ca_meta.clear()
        pending_ma_checkpoints.clear()
        pending_external_actions.clear()
        pending_ea_clears_wl = False
        pending_ea_clears_f8 = False
        pending_ea_f8_unbounded = False

    for tick in ticks:
        tick_vis_dt = _parse_naive_dt(tick.get("post_now")) or _parse_naive_dt(tick.get("start_now"))
        tick_vis_iso = tick_vis_dt.isoformat(timespec="seconds") if tick_vis_dt is not None else ""
        tick_wl_precise_iso = (
            str(tick.get("f8_watchlist_at") or "").strip()
            or (tick_vis_dt.isoformat() if tick_vis_dt is not None else "")
        )
        tick_f8_precise_iso = (
            str(tick.get("f8_snapshot_at") or "").strip()
            or (tick_vis_dt.isoformat() if tick_vis_dt is not None else "")
        )
        tick_f8_vis_dt = _parse_naive_dt(tick.get("f8_snapshot_at")) or tick_vis_dt
        # R15-C4 + R16-C2 + R17-C1: Inspect `external_actions` in chronological order alongside
        # top-level `f8_watchlist` / `f8_snapshot` so `reset_account`, `sync_signals`, and
        # `apply_open_sentiment_scale` never allow stale pre-action watchlists or F8 snapshots
        # to resurrect, while preserving same-second post-clear `SNAP_NEW` (microsecond cutoff).
        ea_clears_wl = False
        ea_clears_f8 = False
        ea_f8_cutoff: datetime | None = None
        ea_f8_keys: set[str] = set()
        for _ea in tick.get("external_actions") or ():
            if not isinstance(_ea, Mapping):
                continue
            _ea_name = str(_ea.get("action") or "").strip()
            _ea_pl = _ea.get("payload") if isinstance(_ea.get("payload"), Mapping) else {}
            _ea_dt = _parse_naive_dt(_ea.get("occurred_at")) or tick_vis_dt
            if _ea_name == "reset_account":
                ea_clears_wl = True
                ea_clears_f8 = True
                if _ea_dt is not None and (ea_f8_cutoff is None or _ea_dt > ea_f8_cutoff):
                    ea_f8_cutoff = _ea_dt
            elif _ea_name == "sync_signals":
                if isinstance(_ea_pl.get("f8_watchlist"), Mapping) and _ea_pl.get("f8_watchlist"):
                    ea_clears_wl = True
                if _ea_pl.get("clear_stale_f8_snapshot"):
                    ea_clears_f8 = True
                    if _ea_dt is not None and (ea_f8_cutoff is None or _ea_dt > ea_f8_cutoff):
                        ea_f8_cutoff = _ea_dt
                _ea_f8 = _ea_pl.get("f8_snapshot")
                if isinstance(_ea_f8, Mapping) and _ea_f8:
                    ea_clears_f8 = True
                    ea_f8_keys.add(_f8_snapshot_key(_ea_f8))
                    _ea_dts = [
                        d
                        for d in (_ea_dt, _parse_naive_dt(_ea_f8.get("evaluated_at")))
                        if d is not None
                    ]
                    _eff_dt = max(_ea_dts) if _ea_dts else tick_vis_dt
                    if _eff_dt is not None and (ea_f8_cutoff is None or _eff_dt > ea_f8_cutoff):
                        ea_f8_cutoff = _eff_dt
            elif _ea_name == "apply_open_sentiment_scale":
                if isinstance(_ea_pl.get("f8_watchlist"), Mapping) and _ea_pl.get("f8_watchlist"):
                    ea_clears_wl = True
                _ea_f8 = _ea_pl.get("f8_snapshot")
                if isinstance(_ea_f8, Mapping) and _ea_f8:
                    ea_clears_f8 = True
                    ea_f8_keys.add(_f8_snapshot_key(_ea_f8))
                    _ea_dts = [
                        d
                        for d in (
                            _ea_dt,
                            _parse_naive_dt(_ea_pl.get("now_time")),
                            _parse_naive_dt(_ea_f8.get("evaluated_at")),
                        )
                        if d is not None
                    ]
                    _eff_dt = max(_ea_dts) if _ea_dts else tick_vis_dt
                    if _eff_dt is not None and (ea_f8_cutoff is None or _eff_dt > ea_f8_cutoff):
                        ea_f8_cutoff = _eff_dt

        next_active_cutoff = active_f8_clear_cutoff
        next_unbounded = pending_ea_f8_unbounded
        if ea_clears_f8:
            if ea_f8_cutoff is not None:
                if next_active_cutoff is None or ea_f8_cutoff > next_active_cutoff:
                    next_active_cutoff = ea_f8_cutoff
            else:
                next_unbounded = True
        next_superseded = (superseded_f8_keys | seen_f8_keys) if ea_clears_f8 else superseded_f8_keys

        raw_tick_f8 = tick.get("f8_snapshot")
        tick_f8_snap: dict[str, Any] | None = None
        dropped_snap_key: str | None = None
        if isinstance(raw_tick_f8, Mapping) and raw_tick_f8:
            snap_key = _f8_snapshot_key(raw_tick_f8)
            snap_eval_dt = _parse_naive_dt(raw_tick_f8.get("evaluated_at"))
            if next_unbounded:
                dropped_snap_key = snap_key
            elif next_active_cutoff is not None:
                cutoff_sec = next_active_cutoff.replace(microsecond=0)
                if (
                    snap_eval_dt is None
                    or snap_eval_dt < cutoff_sec
                    or (
                        snap_eval_dt == cutoff_sec
                        and (
                            tick_f8_vis_dt is None
                            or tick_f8_vis_dt <= next_active_cutoff
                            or snap_key in next_superseded
                        )
                    )
                ):
                    dropped_snap_key = snap_key
                else:
                    tick_f8_snap = dict(raw_tick_f8)
            else:
                tick_f8_snap = dict(raw_tick_f8)

        # R17-C2: Flush any buffered pre-open/non-matching `< 15:00` `f8_snapshot` BEFORE this
        # tick overwrites/supersedes it (via distinct `f8_snapshot`, distinct `f8_watchlist`,
        # `ea_clears_f8`/`ea_clears_wl`, or an intervening `external_action`).
        if pending_f8_snapshot is not None:
            pending_snap_key = _f8_snapshot_key(pending_f8_snapshot[0])
            pending_wl_key = (
                json.dumps(pending_f8_watchlist[0], sort_keys=True, ensure_ascii=False)
                if pending_f8_watchlist is not None
                else None
            )
            tick_wl_raw = tick.get("f8_watchlist")
            tick_wl_distinct = isinstance(tick_wl_raw, Mapping) and (
                json.dumps(dict(tick_wl_raw), sort_keys=True, ensure_ascii=False) != pending_wl_key
            )
            tick_snap_distinct = (
                tick_f8_snap is not None and _f8_snapshot_key(tick_f8_snap) != pending_snap_key
            )
            if (
                ea_clears_f8
                or ea_clears_wl
                or bool(tick.get("external_actions"))
                or tick_wl_distinct
                or tick_snap_distinct
            ):
                _flush_pending_f8_snapshot_tick()

        if ea_clears_wl:
            pending_f8_watchlist = None
            pending_ea_clears_wl = True
        elif isinstance(tick.get("f8_watchlist"), Mapping):
            pending_f8_watchlist = (dict(tick["f8_watchlist"]), tick_wl_precise_iso)
        if ea_clears_f8:
            superseded_f8_keys.update(seen_f8_keys)
            seen_f8_keys.update(ea_f8_keys)
            pending_ea_clears_f8 = True
            if ea_f8_cutoff is not None:
                if active_f8_clear_cutoff is None or ea_f8_cutoff > active_f8_clear_cutoff:
                    active_f8_clear_cutoff = ea_f8_cutoff
            else:
                pending_ea_f8_unbounded = True
        if dropped_snap_key is not None:
            superseded_f8_keys.add(dropped_snap_key)
            seen_f8_keys.add(dropped_snap_key)
        if tick_f8_snap is not None:
            seen_f8_keys.add(_f8_snapshot_key(tick_f8_snap))

        tick_ca_applied = []
        for _ev_a in tick.get("corporate_actions_applied") or ():
            if (
                isinstance(_ev_a, Mapping)
                and not str(_ev_a.get("applied_at") or "").strip()
                and tick_vis_iso
            ):
                _ev_a_copy = dict(_ev_a)
                _ev_a_copy["applied_at"] = tick_vis_iso
                tick_ca_applied.append(_ev_a_copy)
            else:
                tick_ca_applied.append(_ev_a)
        tick_ca_revised = []
        for _ev_r in tick.get("corporate_actions_revised") or ():
            if (
                isinstance(_ev_r, Mapping)
                and not str(_ev_r.get("revised_at") or _ev_r.get("detected_at") or "").strip()
                and tick_vis_iso
            ):
                _ev_r_copy = dict(_ev_r)
                _ev_r_copy["revised_at"] = tick_vis_iso
                tick_ca_revised.append(_ev_r_copy)
            else:
                tick_ca_revised.append(_ev_r)
        tick_ca_settled = []
        for _ev_s in tick.get("corporate_actions_settled") or ():
            if (
                isinstance(_ev_s, Mapping)
                and not str(_ev_s.get("settled_at") or "").strip()
                and tick_vis_iso
            ):
                _ev_s_copy = dict(_ev_s)
                _ev_s_copy["settled_at"] = tick_vis_iso
                tick_ca_settled.append(_ev_s_copy)
            else:
                tick_ca_settled.append(_ev_s)
        tick_ca_meta = list(tick.get("ca_metadata_transitions") or ())
        if tick.get("ma_checkpoints"):
            pending_ma_checkpoints.extend(list(tick["ma_checkpoints"]))
        if tick.get("external_actions"):
            pending_external_actions.extend(list(tick["external_actions"]))
        post_raw = str(tick.get("post_now") or "")
        if not tick.get("matching_open"):
            if post_raw:
                last_non_matching_post_now = post_raw
            # Preserve official >=15:00:00 post-close closing-mark ticks (including midnight-crossing
            # rollovers on Day `D+1` for Day `D`) so downsampled minute replay aligns closing marks.
            tick_day = str(tick.get("trading_date") or "")
            if bool(tick.get("close_mark_only")) or (
                len(post_raw) >= 19
                and (
                    (tick_day and post_raw[:10] > tick_day)
                    or post_raw[11:19] >= "15:00:00"
                )
            ):
                merged_app = _demote_post_phase_events(pending_ca_applied) + tick_ca_applied
                merged_rev = _demote_post_phase_events(pending_ca_revised) + tick_ca_revised
                merged_set = _demote_post_phase_events(pending_ca_settled) + tick_ca_settled
                merged_meta = _demote_post_phase_events(pending_ca_meta) + tick_ca_meta
                pending_ca_applied.clear()
                pending_ca_revised.clear()
                pending_ca_settled.clear()
                pending_ca_meta.clear()
                eff_pc_f8 = (
                    tick_f8_snap
                    if tick_f8_snap is not None
                    else (pending_f8_snapshot[0] if pending_f8_snapshot is not None else None)
                )
                eff_pc_f8_at = (
                    tick_f8_precise_iso
                    if tick_f8_snap is not None
                    else (pending_f8_snapshot[1] if pending_f8_snapshot is not None else "")
                )
                pending_f8_snapshot = None
                pending_f8_snapshot_post_now = ""
                if post_close_bucket is None:
                    post_close_bucket = {
                        "post_now": post_raw,
                        "matching_open": False,
                        **(
                            {
                                "f8_watchlist": pending_f8_watchlist[0],
                                **(
                                    {"f8_watchlist_at": pending_f8_watchlist[1]}
                                    if pending_f8_watchlist[1]
                                    else {}
                                ),
                            }
                            if pending_f8_watchlist is not None
                            else {}
                        ),
                        "f8_snapshot": eff_pc_f8,
                        **(
                            {"f8_snapshot_at": eff_pc_f8_at}
                            if eff_pc_f8 is not None and eff_pc_f8_at
                            else {}
                        ),
                        "ordered_symbols": list(tick.get("ordered_symbols") or []),
                        "quotes": dict(tick.get("quotes") or {}),
                        "corporate_actions_applied": merged_app,
                        "corporate_actions_revised": merged_rev,
                        "corporate_actions_settled": merged_set,
                        **(
                            {"ca_metadata_transitions": merged_meta}
                            if merged_meta
                            else {}
                        ),
                        "ma_checkpoints": list(pending_ma_checkpoints),
                        "external_actions": list(pending_external_actions),
                        **({"close_mark_only": True} if tick.get("close_mark_only") else {}),
                    }
                    pending_f8_watchlist = None
                    pending_ma_checkpoints.clear()
                    pending_external_actions.clear()
                    pending_ea_clears_wl = False
                    pending_ea_clears_f8 = False
                    pending_ea_f8_unbounded = False
                else:
                    post_close_bucket["post_now"] = post_raw
                    if pending_ea_clears_wl:
                        post_close_bucket.pop("f8_watchlist", None)
                        post_close_bucket.pop("f8_watchlist_at", None)
                    if pending_ea_clears_f8:
                        post_close_bucket["f8_snapshot"] = None
                        post_close_bucket.pop("f8_snapshot_at", None)
                    if pending_f8_watchlist is not None:
                        post_close_bucket["f8_watchlist"] = pending_f8_watchlist[0]
                        if pending_f8_watchlist[1]:
                            post_close_bucket["f8_watchlist_at"] = pending_f8_watchlist[1]
                        else:
                            post_close_bucket.pop("f8_watchlist_at", None)
                        pending_f8_watchlist = None
                    if eff_pc_f8:
                        post_close_bucket["f8_snapshot"] = eff_pc_f8
                        if eff_pc_f8_at:
                            post_close_bucket["f8_snapshot_at"] = eff_pc_f8_at
                        else:
                            post_close_bucket.pop("f8_snapshot_at", None)
                    if tick.get("close_mark_only"):
                        post_close_bucket["close_mark_only"] = True
                    if post_close_bucket.get("corporate_actions_applied"):
                        post_close_bucket["corporate_actions_applied"] = _demote_post_phase_events(
                            post_close_bucket["corporate_actions_applied"]
                        )
                    if post_close_bucket.get("corporate_actions_revised"):
                        post_close_bucket["corporate_actions_revised"] = _demote_post_phase_events(
                            post_close_bucket["corporate_actions_revised"]
                        )
                    if post_close_bucket.get("corporate_actions_settled"):
                        post_close_bucket["corporate_actions_settled"] = _demote_post_phase_events(
                            post_close_bucket["corporate_actions_settled"]
                        )
                    if post_close_bucket.get("ca_metadata_transitions"):
                        post_close_bucket["ca_metadata_transitions"] = _demote_post_phase_events(
                            post_close_bucket["ca_metadata_transitions"]
                        )
                    if merged_app:
                        post_close_bucket.setdefault("corporate_actions_applied", []).extend(merged_app)
                    if merged_rev:
                        post_close_bucket.setdefault("corporate_actions_revised", []).extend(merged_rev)
                    if merged_set:
                        post_close_bucket.setdefault("corporate_actions_settled", []).extend(merged_set)
                    if merged_meta:
                        post_close_bucket.setdefault("ca_metadata_transitions", []).extend(merged_meta)
                    if pending_ma_checkpoints:
                        post_close_bucket.setdefault("ma_checkpoints", []).extend(pending_ma_checkpoints)
                        pending_ma_checkpoints.clear()
                    if pending_external_actions:
                        post_close_bucket.setdefault("external_actions", []).extend(pending_external_actions)
                        pending_external_actions.clear()
                    pending_ea_clears_wl = False
                    pending_ea_clears_f8 = False
                    pending_ea_f8_unbounded = False
                    seen_pc = set(post_close_bucket["ordered_symbols"])
                    for sym in tick.get("ordered_symbols") or ():
                        if sym not in seen_pc:
                            post_close_bucket["ordered_symbols"].append(sym)
                            seen_pc.add(sym)
                    for sym, q in (tick.get("quotes") or {}).items():
                        if isinstance(q, Mapping) and _safe_float(q.get("price")) > 0:
                            prev_q = post_close_bucket["quotes"].get(sym)
                            prev_ltt = str((prev_q or {}).get("last_trade_time") or "")
                            new_ltt = str(q.get("last_trade_time") or "")
                            if prev_q is None or not prev_ltt or (new_ltt and new_ltt >= prev_ltt):
                                post_close_bucket["quotes"][sym] = q
            else:
                if tick_f8_snap is not None and pending_f8_snapshot is None:
                    pending_f8_snapshot = (tick_f8_snap, tick_f8_precise_iso)
                    pending_f8_snapshot_post_now = post_raw
                if tick_ca_applied:
                    pending_ca_applied.extend(_demote_post_phase_events(tick_ca_applied))
                if tick_ca_revised:
                    pending_ca_revised.extend(_demote_post_phase_events(tick_ca_revised))
                if tick_ca_settled:
                    pending_ca_settled.extend(_demote_post_phase_events(tick_ca_settled))
                if tick_ca_meta:
                    pending_ca_meta.extend(_demote_post_phase_events(tick_ca_meta))
            continue
        if len(post_raw) < 16:
            if tick_f8_snap is not None and pending_f8_snapshot is None:
                pending_f8_snapshot = (tick_f8_snap, tick_f8_precise_iso)
                pending_f8_snapshot_post_now = post_raw
            if tick_ca_applied:
                pending_ca_applied.extend(_demote_post_phase_events(tick_ca_applied))
            if tick_ca_revised:
                pending_ca_revised.extend(_demote_post_phase_events(tick_ca_revised))
            if tick_ca_settled:
                pending_ca_settled.extend(_demote_post_phase_events(tick_ca_settled))
            if tick_ca_meta:
                pending_ca_meta.extend(_demote_post_phase_events(tick_ca_meta))
            continue
        merged_m_app = _demote_post_phase_events(pending_ca_applied) + tick_ca_applied
        merged_m_rev = _demote_post_phase_events(pending_ca_revised) + tick_ca_revised
        merged_m_set = _demote_post_phase_events(pending_ca_settled) + tick_ca_settled
        merged_m_meta = _demote_post_phase_events(pending_ca_meta) + tick_ca_meta
        pending_ca_applied.clear()
        pending_ca_revised.clear()
        pending_ca_settled.clear()
        pending_ca_meta.clear()
        eff_m_f8 = (
            tick_f8_snap
            if tick_f8_snap is not None
            else (pending_f8_snapshot[0] if pending_f8_snapshot is not None else None)
        )
        eff_m_f8_at = (
            tick_f8_precise_iso
            if tick_f8_snap is not None
            else (pending_f8_snapshot[1] if pending_f8_snapshot is not None else "")
        )
        pending_f8_snapshot = None
        pending_f8_snapshot_post_now = ""
        minute_key = post_raw[:16]  # YYYY-MM-DDTHH:MM
        if minute_key not in buckets:
            order.append(minute_key)
            emitted_items.append(("bucket", minute_key))
            buckets[minute_key] = {
                "post_now": post_raw,
                "matching_open": True,
                **(
                    {
                        "f8_watchlist": pending_f8_watchlist[0],
                        **(
                            {"f8_watchlist_at": pending_f8_watchlist[1]}
                            if pending_f8_watchlist[1]
                            else {}
                        ),
                    }
                    if pending_f8_watchlist is not None
                    else {}
                ),
                "f8_snapshot": eff_m_f8,
                **(
                    {"f8_snapshot_at": eff_m_f8_at}
                    if eff_m_f8 is not None and eff_m_f8_at
                    else {}
                ),
                "ordered_symbols": list(tick.get("ordered_symbols") or []),
                "quotes": dict(tick.get("quotes") or {}),
                "corporate_actions_applied": merged_m_app,
                "corporate_actions_revised": merged_m_rev,
                "corporate_actions_settled": merged_m_set,
                **(
                    {"ca_metadata_transitions": merged_m_meta}
                    if merged_m_meta
                    else {}
                ),
                "ma_checkpoints": list(pending_ma_checkpoints),
                "external_actions": list(pending_external_actions),
            }
            pending_f8_watchlist = None
            pending_ma_checkpoints.clear()
            pending_external_actions.clear()
            pending_ea_clears_wl = False
            pending_ea_clears_f8 = False
            pending_ea_f8_unbounded = False
        else:
            b = buckets[minute_key]
            b["post_now"] = post_raw
            if pending_ea_clears_wl:
                b.pop("f8_watchlist", None)
                b.pop("f8_watchlist_at", None)
            if pending_ea_clears_f8:
                b["f8_snapshot"] = None
                b.pop("f8_snapshot_at", None)
            if pending_f8_watchlist is not None:
                b["f8_watchlist"] = pending_f8_watchlist[0]
                if pending_f8_watchlist[1]:
                    b["f8_watchlist_at"] = pending_f8_watchlist[1]
                else:
                    b.pop("f8_watchlist_at", None)
                pending_f8_watchlist = None
            if eff_m_f8:
                b["f8_snapshot"] = eff_m_f8
                if eff_m_f8_at:
                    b["f8_snapshot_at"] = eff_m_f8_at
                else:
                    b.pop("f8_snapshot_at", None)
            if b.get("corporate_actions_applied"):
                b["corporate_actions_applied"] = _demote_post_phase_events(b["corporate_actions_applied"])
            if b.get("corporate_actions_revised"):
                b["corporate_actions_revised"] = _demote_post_phase_events(b["corporate_actions_revised"])
            if b.get("corporate_actions_settled"):
                b["corporate_actions_settled"] = _demote_post_phase_events(b["corporate_actions_settled"])
            if b.get("ca_metadata_transitions"):
                b["ca_metadata_transitions"] = _demote_post_phase_events(b["ca_metadata_transitions"])
            if merged_m_app:
                b.setdefault("corporate_actions_applied", []).extend(merged_m_app)
            if merged_m_rev:
                b.setdefault("corporate_actions_revised", []).extend(merged_m_rev)
            if merged_m_set:
                b.setdefault("corporate_actions_settled", []).extend(merged_m_set)
            if merged_m_meta:
                b.setdefault("ca_metadata_transitions", []).extend(merged_m_meta)
            if pending_ma_checkpoints:
                b.setdefault("ma_checkpoints", []).extend(pending_ma_checkpoints)
                pending_ma_checkpoints.clear()
            if pending_external_actions:
                b.setdefault("external_actions", []).extend(pending_external_actions)
                pending_external_actions.clear()
            pending_ea_clears_wl = False
            pending_ea_clears_f8 = False
            pending_ea_f8_unbounded = False
            seen = set(b["ordered_symbols"])
            for sym in tick.get("ordered_symbols") or ():
                if sym not in seen:
                    b["ordered_symbols"].append(sym)
                    seen.add(sym)
            for sym, q in (tick.get("quotes") or {}).items():
                if q.get("matching_valid", True):
                    b["quotes"][sym] = q
    result: list[dict[str, Any]] = []
    incomplete_symbols: set[str] = set()
    for idx, k in enumerate(order):
        b = buckets[k]
        quotes_map = b["quotes"]
        indexed = list(enumerate(b["ordered_symbols"]))
        indexed.sort(
            key=lambda pair: (
                str((quotes_map.get(pair[1]) or {}).get("last_trade_time") or "9999"),
                pair[0],
            )
        )
        b["ordered_symbols"] = [sym for _, sym in indexed]
        next_quotes = buckets[order[idx + 1]]["quotes"] if idx + 1 < len(order) else None
        if next_quotes is not None:
            for sym, q in quotes_map.items():
                if sym not in next_quotes:
                    ltt = str(q.get("last_trade_time") or "")
                    sec = int(ltt[17:19]) if len(ltt) >= 19 and ltt[17:19].isdigit() else 0
                    if sec < 45:
                        incomplete_symbols.add(str(sym))
    for kind_e, payload_e in emitted_items:
        if kind_e == "bucket":
            result.append(buckets[payload_e])
        else:
            result.append(payload_e)
    if post_close_bucket is not None:
        if (
            pending_ca_applied
            or pending_ca_revised
            or pending_ca_settled
            or pending_ca_meta
            or pending_ma_checkpoints
            or pending_external_actions
        ):
            if post_close_bucket.get("corporate_actions_applied"):
                post_close_bucket["corporate_actions_applied"] = _demote_post_phase_events(
                    post_close_bucket["corporate_actions_applied"]
                )
            if post_close_bucket.get("corporate_actions_revised"):
                post_close_bucket["corporate_actions_revised"] = _demote_post_phase_events(
                    post_close_bucket["corporate_actions_revised"]
                )
            if post_close_bucket.get("corporate_actions_settled"):
                post_close_bucket["corporate_actions_settled"] = _demote_post_phase_events(
                    post_close_bucket["corporate_actions_settled"]
                )
            if post_close_bucket.get("ca_metadata_transitions"):
                post_close_bucket["ca_metadata_transitions"] = _demote_post_phase_events(
                    post_close_bucket["ca_metadata_transitions"]
                )
        if pending_ca_applied:
            post_close_bucket.setdefault("corporate_actions_applied", []).extend(pending_ca_applied)
            pending_ca_applied.clear()
        if pending_ca_revised:
            post_close_bucket.setdefault("corporate_actions_revised", []).extend(pending_ca_revised)
            pending_ca_revised.clear()
        if pending_ca_settled:
            post_close_bucket.setdefault("corporate_actions_settled", []).extend(pending_ca_settled)
            pending_ca_settled.clear()
        if pending_ca_meta:
            post_close_bucket.setdefault("ca_metadata_transitions", []).extend(pending_ca_meta)
            pending_ca_meta.clear()
        if pending_ma_checkpoints:
            post_close_bucket.setdefault("ma_checkpoints", []).extend(pending_ma_checkpoints)
            pending_ma_checkpoints.clear()
        if pending_external_actions:
            post_close_bucket.setdefault("external_actions", []).extend(pending_external_actions)
            pending_external_actions.clear()
        if pending_ea_clears_wl:
            post_close_bucket.pop("f8_watchlist", None)
            post_close_bucket.pop("f8_watchlist_at", None)
        if pending_ea_clears_f8:
            post_close_bucket["f8_snapshot"] = None
            post_close_bucket.pop("f8_snapshot_at", None)
        if pending_f8_watchlist is not None:
            post_close_bucket["f8_watchlist"] = pending_f8_watchlist[0]
            if pending_f8_watchlist[1]:
                post_close_bucket["f8_watchlist_at"] = pending_f8_watchlist[1]
            else:
                post_close_bucket.pop("f8_watchlist_at", None)
            pending_f8_watchlist = None
        if pending_f8_snapshot is not None:
            post_close_bucket["f8_snapshot"] = pending_f8_snapshot[0]
            if pending_f8_snapshot[1]:
                post_close_bucket["f8_snapshot_at"] = pending_f8_snapshot[1]
            else:
                post_close_bucket.pop("f8_snapshot_at", None)
            pending_f8_snapshot = None
            pending_f8_snapshot_post_now = ""
        pending_ea_clears_wl = False
        pending_ea_clears_f8 = False
        pending_ea_f8_unbounded = False
        result.append(post_close_bucket)
    elif (
        pending_ca_applied
        or pending_ca_revised
        or pending_ca_settled
        or pending_ca_meta
        or pending_ma_checkpoints
        or pending_external_actions
        or pending_f8_watchlist is not None
        or pending_f8_snapshot is not None
    ):
        result.append(
            {
                "post_now": (
                    last_non_matching_post_now
                    or pending_f8_snapshot_post_now
                    or (result[-1]["post_now"] if result else "")
                ),
                "matching_open": False,
                **(
                    {
                        "f8_watchlist": pending_f8_watchlist[0],
                        **(
                            {"f8_watchlist_at": pending_f8_watchlist[1]}
                            if pending_f8_watchlist[1]
                            else {}
                        ),
                    }
                    if pending_f8_watchlist is not None
                    else {}
                ),
                "f8_snapshot": pending_f8_snapshot[0] if pending_f8_snapshot is not None else None,
                **(
                    {"f8_snapshot_at": pending_f8_snapshot[1]}
                    if pending_f8_snapshot is not None and pending_f8_snapshot[1]
                    else {}
                ),
                "ordered_symbols": [],
                "quotes": {},
                "corporate_actions_applied": list(pending_ca_applied),
                "corporate_actions_revised": list(pending_ca_revised),
                "corporate_actions_settled": list(pending_ca_settled),
                **(
                    {"ca_metadata_transitions": list(pending_ca_meta)}
                    if pending_ca_meta
                    else {}
                ),
                "ma_checkpoints": list(pending_ma_checkpoints),
                "external_actions": list(pending_external_actions),
            }
        )
    return result, sorted(incomplete_symbols)


def _fetch_sina_external_1m_bars(
    symbols: Sequence[str],
    day_iso: str,
    *,
    timeout: float = 8.0,
) -> dict[str, list[dict[str, Any]]]:
    """Fetch independent 1-minute K-lines from Sina for `day_iso` (best-effort)."""
    out: dict[str, list[dict[str, Any]]] = {}
    for sym in sorted({str(s) for s in symbols if s}):
        raw_sym = str(sym).strip().lower()
        # R4-B1: Preserve explicit `sh`/`sz`/`bj` exchange prefix or suffix (with optional `.`/`_`/`-`)
        # BEFORE bare 6-digit prefix inference so `"000510.SH"` / `"sh.000510"` / `"000510SH"` map to `"sh000510"`.
        m_pre = re.fullmatch(r"(sh|sz|bj)[._-]?(\d{6})", raw_sym)
        m_suf = re.fullmatch(r"(\d{6})[._-]?(sh|sz|bj)", raw_sym)
        if m_pre:
            qsym = f"{m_pre.group(1)}{m_pre.group(2)}"
            out_key = m_pre.group(2)
        elif m_suf:
            qsym = f"{m_suf.group(2)}{m_suf.group(1)}"
            out_key = m_suf.group(1)
        else:
            code = normalize_symbol(sym)
            if len(code) == 6 and code.isdigit():
                if code.startswith(("43", "83", "87", "88", "92", "899")):
                    qsym = "bj" + code
                else:
                    qsym = ("sh" if code.startswith(("5", "6", "9")) else "sz") + code
                out_key = code
            elif len(code) == 8 and code.startswith(("sh", "sz", "bj")):
                qsym = code
                out_key = code[-6:]
            else:
                continue
        url = (
            "https://quotes.sina.cn/cn/api/json_v2.php/"
            f"CN_MarketDataService.getKLineData?symbol={qsym}&scale=1&ma=no&datalen=1100"
        )
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn/"}
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                rows = json.loads(resp.read().decode("utf-8", "ignore"))
            if not isinstance(rows, list):
                continue
            day_rows: list[dict[str, Any]] = []
            for r in rows:
                if not isinstance(r, Mapping):
                    continue
                day_str = str(r.get("day") or "")
                if day_str.startswith(day_iso):
                    day_rows.append(
                        {
                            "day": day_str,
                            "open": _safe_float(r.get("open")),
                            "high": _safe_float(r.get("high")),
                            "low": _safe_float(r.get("low")),
                            "close": _safe_float(r.get("close")),
                            "volume": _safe_float(r.get("volume")),
                            "amount": _safe_float(r.get("amount")),
                        }
                    )
            if day_rows:
                out[out_key] = day_rows
        except Exception:
            continue
    return out


def _continuous_trading_minutes(a: datetime, b: datetime) -> float:
    """Continuous A-share trading minutes between `a` and `b` on the same day (excludes 11:30-13:00 lunch)."""
    if b <= a:
        return 0.0
    lunch_start = datetime(a.year, a.month, a.day, 11, 30)
    lunch_end = datetime(a.year, a.month, a.day, 13, 0)
    total = (b - a).total_seconds() / 60.0
    ov_start = max(a, lunch_start)
    ov_end = min(b, lunch_end)
    if ov_end > ov_start:
        total -= (ov_end - ov_start).total_seconds() / 60.0
    return max(0.0, total)


def _audit_recording_completeness(
    ticks: Sequence[dict[str, Any]],
    day_iso: str,
    *,
    active_syms: Sequence[str] | None = None,
    pre_open_db: Path | None = None,
) -> dict[str, Any]:
    """Check whether recorded intraday ticks AND per-symbol valid quotes cover a full A-share session (09:30-15:00)."""
    matching_dts: list[datetime] = []
    matching_minutes: set[str] = set()
    valid_quote_session_minutes: set[str] = set()

    # Track per-symbol active span (from 09:30 until intraday full exit/cancel, or 15:00 if still active).
    held_qty: dict[str, int] = {}
    pending_orders: dict[str, set[int]] = {}
    tracked_syms: set[str] = {_canon_sym(s) for s in (active_syms or ()) if _canon_sym(s)}
    has_pre_open_state = False
    if pre_open_db is not None and Path(pre_open_db).exists():
        conn_p = _connect_ro(pre_open_db)
        try:
            for sym, qty in conn_p.execute("SELECT symbol, quantity FROM positions WHERE quantity > 0").fetchall():
                s = _canon_sym(sym)
                if s:
                    held_qty[s] = int(qty or 0)
                    tracked_syms.add(s)
            for oid, sym in conn_p.execute(
                "SELECT id, symbol FROM orders WHERE status IN ('NEW','PENDING')"
            ).fetchall():
                s = _canon_sym(sym)
                if s:
                    pending_orders.setdefault(s, set()).add(int(oid))
                    tracked_syms.add(s)
            has_pre_open_state = True
        finally:
            conn_p.close()

    expected_start: dict[str, datetime] = {}
    expected_end: dict[str, datetime] = {}
    valid_quote_dts_by_sym: dict[str, list[datetime]] = {}
    valid_quote_mins_by_sym: dict[str, set[str]] = {}
    active_symbol_minutes: set[str] = set()

    def _apply_tick_state_transitions(t_row: Mapping[str, Any]) -> None:
        if not has_pre_open_state:
            return

        def _is_pre_ca(ev_item: Any) -> bool:
            return (
                isinstance(ev_item, Mapping)
                and str(ev_item.get("phase") or "").strip().lower() == "pre"
            )

        def _apply_ca_applied_list(ca_list: Sequence[Any]) -> None:
            # R6-C4 + R9-C9: Track CA-reopened/expanded positions (bonus/split shares).
            # For cash-only dividends (`extra_shares == 0`), NEVER resurrect `held_qty` from
            # `new_quantity` (a cash dividend adds 0 shares!).
            for ca_a in ca_list:
                if not isinstance(ca_a, Mapping) or not ca_a.get("symbol"):
                    continue
                s_ca = _broker_symbol(str(ca_a["symbol"]))
                if not s_ca:
                    continue
                has_extra = "extra_shares" in ca_a and ca_a.get("extra_shares") is not None
                ca_extra = int(ca_a.get("extra_shares") or 0)
                if ca_extra > 0:
                    held_qty[s_ca] = held_qty.get(s_ca, 0) + ca_extra
                    tracked_syms.add(s_ca)
                elif not has_extra and _safe_float(ca_a.get("split_per_share")) > 1e-9:
                    ca_new_q = int(ca_a.get("new_quantity") or 0)
                    if ca_new_q > 0:
                        held_qty[s_ca] = max(held_qty.get(s_ca, 0), ca_new_q)
                        tracked_syms.add(s_ca)

        def _apply_ca_revised_list(rev_list: Sequence[Any]) -> None:
            for ca_r in rev_list:
                if not isinstance(ca_r, Mapping) or not ca_r.get("symbol"):
                    continue
                s_cr = _broker_symbol(str(ca_r["symbol"]))
                if not s_cr:
                    continue
                # R7-C3: Only update `held_qty` when the split actually changed (`split_changed=True`
                # or legacy split-ratio / `delta_extra_shares` revision). NEVER overwrite active
                # `held_qty` with stale historical T-1 `new_quantity` on cash-only revisions!
                has_delta_cr = (
                    "delta_extra_shares" in ca_r and ca_r.get("delta_extra_shares") is not None
                )
                delta_extra_cr = int(ca_r.get("delta_extra_shares") or 0) if has_delta_cr else 0
                sp_new_cr = _safe_float(ca_r.get("split_per_share"))
                sp_old_cr = _safe_float(ca_r.get("old_split_per_share"))
                is_amt_rev_cr = str(ca_r.get("kind") or "") == "amount_or_term_revision"
                has_split_pair_cr = (
                    "split_per_share" in ca_r and "old_split_per_share" in ca_r
                )
                split_ratio_changed_cr = bool(
                    is_amt_rev_cr and has_split_pair_cr and abs(sp_new_cr - sp_old_cr) > 1e-9
                )
                if "split_changed" in ca_r:
                    is_split_rev_cr = bool(ca_r.get("split_changed"))
                elif str(ca_r.get("kind") or "") == "cascade_share_delta":
                    is_split_rev_cr = bool(has_delta_cr and delta_extra_cr != 0)
                else:
                    is_split_rev_cr = bool(
                        (has_delta_cr and delta_extra_cr != 0) or split_ratio_changed_cr
                    )
                if not is_split_rev_cr:
                    continue
                cr_new_q = (
                    int(ca_r.get("new_quantity") or 0)
                    if ("new_quantity" in ca_r and ca_r.get("new_quantity") is not None)
                    else None
                )
                cr_extra = int(ca_r.get("extra_shares") or 0)
                cur_h = held_qty.get(s_cr, 0)
                if has_delta_cr:
                    # R8-C5: Apply `delta_extra_shares` directly without taking `max(..., cr_new_q)`,
                    # which double-counts cascaded multi-CA shares or re-inflates already-sold holdings!
                    if delta_extra_cr != 0:
                        held_qty[s_cr] = max(0, cur_h + delta_extra_cr)
                        if held_qty[s_cr] > 0:
                            tracked_syms.add(s_cr)
                elif sp_new_cr > sp_old_cr + 1e-9:
                    if cur_h <= 0 and cr_new_q is not None and cr_new_q > 0:
                        held_qty[s_cr] = cr_new_q
                    elif cr_extra > 0:
                        held_qty[s_cr] = cur_h + cr_extra
                    elif cur_h <= 0:
                        held_qty[s_cr] = 1
                    if held_qty.get(s_cr, 0) > 0:
                        tracked_syms.add(s_cr)
                elif sp_new_cr < sp_old_cr - 1e-9:
                    if cr_new_q is not None:
                        held_qty[s_cr] = max(0, min(cur_h, cr_new_q)) if cur_h > 0 else 0
                elif cr_new_q is not None and cr_new_q > 0 and cur_h <= 0:
                    held_qty[s_cr] = cr_new_q
                    tracked_syms.add(s_cr)

        def _apply_cascaded_share_deltas(delta_list: Sequence[Any]) -> None:
            for cd in delta_list:
                if not isinstance(cd, Mapping) or not cd.get("symbol"):
                    continue
                s_cd = _broker_symbol(str(cd["symbol"]))
                if not s_cd:
                    continue
                d_ex = int(cd.get("delta_extra_shares") or 0)
                if d_ex != 0:
                    held_qty[s_cd] = max(0, held_qty.get(s_cd, 0) + d_ex)
                    if held_qty[s_cd] > 0:
                        tracked_syms.add(s_cd)

        raw_ca_app = list(t_row.get("corporate_actions_applied") or ())
        raw_ca_rev = list(t_row.get("corporate_actions_revised") or ())
        raw_casc = list(t_row.get("cascaded_share_deltas") or ())
        pre_ca_app = [ev for ev in raw_ca_app if _is_pre_ca(ev)]
        post_ca_app = [ev for ev in raw_ca_app if not _is_pre_ca(ev)]
        pre_ca_rev = [ev for ev in raw_ca_rev if _is_pre_ca(ev)]
        post_ca_rev = [ev for ev in raw_ca_rev if not _is_pre_ca(ev)]
        pre_casc = [ev for ev in raw_casc if _is_pre_ca(ev)]
        post_casc = [ev for ev in raw_casc if not _is_pre_ca(ev)]

        # R9-C9 + R12-C3 + R12-C8: Apply pre-matching (`phase="pre"`) CA events BEFORE `new_trades`,
        # clear held/pending state on `reset_account`, then trades & order transitions, then post-matching CA!
        _apply_ca_applied_list(pre_ca_app)
        _apply_ca_revised_list(pre_ca_rev)
        _apply_cascaded_share_deltas(pre_casc)
        if any(
            isinstance(ea, Mapping) and str(ea.get("action") or "").strip() == "reset_account"
            for ea in (t_row.get("external_actions") or ())
        ):
            held_qty.clear()
            pending_orders.clear()
        for tr in t_row.get("new_trades") or ():
            if not isinstance(tr, Mapping) or not tr.get("symbol"):
                continue
            s_tr = _canon_sym(tr["symbol"])
            if not s_tr:
                continue
            q_n = int(tr.get("quantity") or 0)
            if str(tr.get("side") or "").upper() == "BUY":
                held_qty[s_tr] = held_qty.get(s_tr, 0) + q_n
                tracked_syms.add(s_tr)
            else:
                held_qty[s_tr] = max(0, held_qty.get(s_tr, 0) - q_n)
        for ot in t_row.get("order_transitions") or ():
            if not isinstance(ot, Mapping) or not ot.get("symbol") or ot.get("id") is None:
                continue
            s_ot = _canon_sym(ot["symbol"])
            if not s_ot:
                continue
            oid_ot = int(ot["id"])
            ns_ot = str(ot.get("new_status") or "").upper()
            if ns_ot in {"NEW", "PENDING"}:
                pending_orders.setdefault(s_ot, set()).add(oid_ot)
                tracked_syms.add(s_ot)
            else:
                if s_ot in pending_orders:
                    pending_orders[s_ot].discard(oid_ot)
        _apply_ca_applied_list(post_ca_app)
        _apply_ca_revised_list(post_ca_rev)
        _apply_cascaded_share_deltas(post_casc)

    out_of_order_ticks = 0
    prev_matching_dt: datetime | None = None
    for tick in ticks:
        if not tick.get("matching_open"):
            # Pre-open ticks (09:26-09:29 F8 veto/cancellation or manual cancellation) still
            # mutate pending_orders before 09:30 so cancelled symbols are not expected all day.
            _apply_tick_state_transitions(tick)
            continue
        dt = _parse_naive_dt(tick.get("post_now"))
        if dt is None:
            for q in (tick.get("quotes") or {}).values():
                if isinstance(q, Mapping) and q.get("matching_valid", True):
                    dt = _parse_naive_dt(q.get("last_trade_time"))
                    if dt is not None:
                        break
        if dt is None or dt.date().isoformat() != day_iso or not order_matching_session_open(dt):
            continue
        # L01: Detect swapped / non-monotonic tick timestamps before sorting!
        if prev_matching_dt is not None and dt < prev_matching_dt:
            out_of_order_ticks += 1
        prev_matching_dt = dt
        matching_dts.append(dt)
        dt_mk = dt.strftime("%Y-%m-%dT%H:%M")
        matching_minutes.add(dt_mk)

        # R11-C2 + R12-C2: `_run_open_sentiment_guard` runs BEFORE `_refresh_realtime_open_marks`
        # (and again on 09:30-straddling ticks where pre-open quotes have `matching_valid=False`),
        # so F8-cancelled orders have no valid continuous-session quote on that tick; apply such
        # pre-fetch/pre-match F8 cancellations before computing `cur_active`.
        if has_pre_open_state and tick.get("f8_snapshot") and tick.get("order_transitions"):
            tick_valid_q_syms: set[str] = set()
            for sym_raw_pre, q_pre in (tick.get("quotes") or {}).items():
                if not isinstance(q_pre, Mapping) or not q_pre.get("matching_valid", True):
                    continue
                if _safe_float(q_pre.get("price")) <= 0:
                    continue
                q_dt_pre = _parse_naive_dt(q_pre.get("last_trade_time")) or dt
                if (
                    q_dt_pre is None
                    or q_dt_pre.date().isoformat() != day_iso
                    or not order_matching_session_open(q_dt_pre)
                ):
                    continue
                s_pre_q = _canon_sym(sym_raw_pre)
                if s_pre_q:
                    tick_valid_q_syms.add(s_pre_q)
            tick_tr_syms = {
                _canon_sym(tr.get("symbol"))
                for tr in (tick.get("new_trades") or ())
                if isinstance(tr, Mapping) and _canon_sym(tr.get("symbol"))
            }
            for ot_pre in tick.get("order_transitions") or ():
                if (
                    isinstance(ot_pre, Mapping)
                    and ot_pre.get("id") is not None
                    and ot_pre.get("symbol")
                    and str(ot_pre.get("new_status") or "").upper() == "CANCELLED"
                ):
                    s_pre = _canon_sym(ot_pre["symbol"])
                    if s_pre and s_pre not in tick_valid_q_syms and s_pre not in tick_tr_syms:
                        if s_pre in pending_orders:
                            pending_orders[s_pre].discard(int(ot_pre["id"]))

        # R6-C7: Exclude symbols in 14:57:01-15:00:00 closing call auction from expected
        # continuous-auction quote coverage (no `matching_valid=True` quote can legally match there).
        if has_pre_open_state:
            cur_active = {
                s for s in tracked_syms
                if (held_qty.get(s, 0) > 0 or bool(pending_orders.get(s)))
                and not is_stock_closing_call_auction(dt, s)
            }
        else:
            cur_active = {
                s for s in tracked_syms
                if not is_stock_closing_call_auction(dt, s)
            }
        if cur_active:
            active_symbol_minutes.add(dt_mk)
        for s in cur_active:
            if s not in expected_start or dt < expected_start[s]:
                expected_start[s] = dt
            if s not in expected_end or dt > expected_end[s]:
                expected_end[s] = dt

        for sym_raw, q in (tick.get("quotes") or {}).items():
            if not isinstance(q, Mapping) or not q.get("matching_valid", True):
                continue
            if _safe_float(q.get("price")) <= 0:
                continue
            q_dt = _parse_naive_dt(q.get("last_trade_time")) or dt
            if q_dt is None or q_dt.date().isoformat() != day_iso or not order_matching_session_open(q_dt):
                continue
            s = _canon_sym(sym_raw)
            if not s:
                continue
            valid_quote_dts_by_sym.setdefault(s, []).append(q_dt)
            q_mk = q_dt.strftime("%Y-%m-%dT%H:%M")
            valid_quote_mins_by_sym.setdefault(s, set()).add(q_mk)
            if not tracked_syms or s in tracked_syms:
                valid_quote_session_minutes.add(q_mk)

        _apply_tick_state_transitions(tick)

    matching_dts.sort()
    first_dt = matching_dts[0] if matching_dts else None
    last_dt = matching_dts[-1] if matching_dts else None
    covers_open = bool(first_dt is not None and (first_dt.hour, first_dt.minute) <= (9, 31))
    covers_close = bool(last_dt is not None and (last_dt.hour, last_dt.minute) >= (14, 55))
    max_gap = 0.0
    for prev_t, cur_t in zip(matching_dts, matching_dts[1:]):
        gap = _continuous_trading_minutes(prev_t, cur_t)
        if gap > max_gap:
            max_gap = gap
    span_mins = _continuous_trading_minutes(first_dt, last_dt) if (first_dt and last_dt) else 0.0

    per_symbol_quotes: dict[str, dict[str, Any]] = {}
    incomplete_quote_symbols: list[str] = []
    for s in sorted(tracked_syms):
        if s not in expected_start or s not in expected_end:
            continue
        exp_s = expected_start[s]
        exp_e = expected_end[s]
        exp_span = _continuous_trading_minutes(exp_s, exp_e)
        q_dts = sorted(valid_quote_dts_by_sym.get(s) or [])
        q_mins = valid_quote_mins_by_sym.get(s) or set()
        q_first = q_dts[0] if q_dts else None
        q_last = q_dts[-1] if q_dts else None
        if exp_span < 10.0:
            sym_covers_start = bool(
                q_first is not None and _continuous_trading_minutes(exp_s, q_first) <= 2.0
            )
            sym_covers_end = bool(
                q_last is not None and _continuous_trading_minutes(q_last, exp_e) <= 5.0
            )
            sym_max_gap = 0.0
            sym_density_ok = len(q_dts) >= 1
            sym_ok = bool(sym_covers_start and sym_covers_end and sym_density_ok)
        else:
            sym_covers_start = bool(
                q_first is not None and _continuous_trading_minutes(exp_s, q_first) <= 2.0
            )
            sym_covers_end = bool(
                q_last is not None and _continuous_trading_minutes(q_last, exp_e) <= 5.0
            )
            in_span = [t for t in q_dts if exp_s <= t <= exp_e]
            anchors = [exp_s, *in_span, exp_e]
            sym_max_gap = 0.0
            for a, b in zip(anchors, anchors[1:]):
                g = _continuous_trading_minutes(a, b)
                if g > sym_max_gap:
                    sym_max_gap = g
            min_req = min(180, max(1, int(exp_span * 0.75)))
            sym_density_ok = len(q_mins) >= min_req
            sym_ok = bool(
                sym_covers_start and sym_covers_end and sym_max_gap <= 5.0 and sym_density_ok
            )
        if not sym_ok:
            incomplete_quote_symbols.append(s)
        per_symbol_quotes[s] = {
            "expected_span_minutes": round(exp_span, 1),
            "valid_quote_ticks": len(q_dts),
            "distinct_valid_minutes": len(q_mins),
            "first_valid_quote": q_first.isoformat(timespec="seconds") if q_first else None,
            "last_valid_quote": q_last.isoformat(timespec="seconds") if q_last else None,
            "covers_start": sym_covers_start,
            "covers_end": sym_covers_end,
            "max_gap_minutes": round(sym_max_gap, 1),
            "complete": sym_ok,
        }

    if has_pre_open_state:
        req_valid_quote_mins = (
            min(180, max(1, int(len(active_symbol_minutes) * 0.75)))
            if active_symbol_minutes
            else 0
        )
    else:
        req_valid_quote_mins = 180 if tracked_syms else 0

    is_full_day = bool(
        covers_open
        and covers_close
        and len(matching_minutes) >= 180
        and max_gap <= 5.0
        and out_of_order_ticks == 0
        and not incomplete_quote_symbols
        and len(valid_quote_session_minutes) >= req_valid_quote_mins
    )
    return {
        "matching_ticks": len(matching_dts),
        "distinct_matching_minutes": len(matching_minutes),
        "distinct_valid_quote_minutes": len(valid_quote_session_minutes),
        "first_matching_tick": first_dt.isoformat(timespec="seconds") if first_dt else None,
        "last_matching_tick": last_dt.isoformat(timespec="seconds") if last_dt else None,
        "span_minutes": round(span_mins, 1),
        "covers_open": covers_open,
        "covers_close": covers_close,
        "max_gap_minutes": round(max_gap, 1),
        "out_of_order_ticks": out_of_order_ticks,
        "incomplete_quote_symbols": incomplete_quote_symbols,
        "per_symbol_quotes": per_symbol_quotes,
        "is_full_day": is_full_day,
    }


def _validate_and_dedup_ext_1m_bars(
    bars: Sequence[Mapping[str, Any]],
    *,
    day_iso: str | None = None,
) -> tuple[dict[datetime, Mapping[str, Any]], int, int, int]:
    """Shared L03 validation & deterministic deduplication for external 1m bars.

    Rejects wrong-day, non-session, zero-volume, and OHLC-contradictory bars (`low > high`,
    `close > high`, `close < low`, `open > high`, `open < low`), and excludes conflicting
    duplicate-timestamp bars (different `close`) so row ordering can never alter replay fills!
    Returns `(dedup_by_dt, zero_vol_count, invalid_ohlc_count, conflict_count)`.
    """
    dedup_by_dt: dict[datetime, Mapping[str, Any]] = {}
    conflicting_dts: set[datetime] = set()
    zero_vol_bars = 0
    invalid_ohlc_bars = 0
    target_day: date | None = None
    if day_iso:
        try:
            target_day = date.fromisoformat(str(day_iso)[:10])
        except ValueError:
            target_day = None
    for b in bars:
        ts = str(b.get("day") or "").strip()
        if len(ts) < 16:
            continue
        b_dt = _parse_naive_dt(ts.replace(" ", "T"))
        if b_dt is None or not order_matching_session_open(b_dt):
            continue
        if target_day is not None and b_dt.date() != target_day:
            continue
        c_px = _safe_float(b.get("close"))
        v_chk = _safe_float(b.get("volume"))
        if c_px <= 0:
            invalid_ohlc_bars += 1
            continue
        if v_chk <= 0:
            zero_vol_bars += 1
            continue
        h_raw = _safe_float(b.get("high"))
        l_raw = _safe_float(b.get("low"))
        o_raw = _safe_float(b.get("open"))
        h_px = h_raw if h_raw > 0 else c_px
        l_px = l_raw if l_raw > 0 else c_px
        o_px = o_raw if o_raw > 0 else c_px
        if (
            h_px + 1e-4 < l_px
            or c_px > h_px + 1e-4
            or c_px < l_px - 1e-4
            or o_px > h_px + 1e-4
            or o_px < l_px - 1e-4
        ):
            invalid_ohlc_bars += 1
            continue
        if b_dt in conflicting_dts:
            continue
        prev_b = dedup_by_dt.get(b_dt)
        if prev_b is not None:
            prev_c = _safe_float(prev_b.get("close"))
            if abs(prev_c - c_px) > 1e-4:
                conflicting_dts.add(b_dt)
                dedup_by_dt.pop(b_dt, None)
                continue
            if _safe_float(prev_b.get("amount")) > 0 and _safe_float(b.get("amount")) <= 0:
                continue
        dedup_by_dt[b_dt] = b
    return dedup_by_dt, zero_vol_bars, invalid_ohlc_bars, len(conflicting_dts)


def _audit_external_minute_coverage(
    active_syms: Sequence[str],
    ext_bars: Mapping[str, Sequence[Mapping[str, Any]]],
    ticks: Sequence[dict[str, Any]],
    *,
    require_full_day: bool = True,
) -> dict[str, Any]:
    """Audit per-symbol external 1m bar coverage across open, close, density, and interior gaps.

    When `require_full_day=True` (default), benchmarks against the full A-share session (09:30-15:00, 240m)
    regardless of whether the recorded `ticks` were truncated to a short fragment!
    """
    first_tick_by_sym: dict[str, datetime] = {}
    day_first_tick: datetime | None = None
    day_last_tick: datetime | None = None
    for tick in ticks:
        if not tick.get("matching_open"):
            continue
        t_post = _parse_naive_dt(tick.get("post_now"))
        if t_post is not None and order_matching_session_open(t_post):
            if day_first_tick is None or t_post < day_first_tick:
                day_first_tick = t_post
            if day_last_tick is None or t_post > day_last_tick:
                day_last_tick = t_post
        for sym, q in (tick.get("quotes") or {}).items():
            if not isinstance(q, Mapping) or not q.get("matching_valid", True):
                continue
            dt = _parse_naive_dt(q.get("last_trade_time")) or t_post
            if dt is not None and order_matching_session_open(dt):
                c_sym = _canon_sym(sym)
                if c_sym and (c_sym not in first_tick_by_sym or dt < first_tick_by_sym[c_sym]):
                    first_tick_by_sym[c_sym] = dt
                if day_first_tick is None or dt < day_first_tick:
                    day_first_tick = dt
                if day_last_tick is None or dt > day_last_tick:
                    day_last_tick = dt

    recorded_span_mins = (
        _continuous_trading_minutes(day_first_tick, day_last_tick)
        if (day_first_tick is not None and day_last_tick is not None)
        else 0.0
    )
    expected_span_mins = 240.0 if require_full_day else recorded_span_mins

    per_symbol: dict[str, dict[str, Any]] = {}
    incomplete_syms: list[str] = []
    amount_missing_syms: list[str] = []
    infer_day_iso = (
        day_first_tick.date().isoformat()
        if day_first_tick is not None
        else None
    )
    ext_bars_canon: dict[str, list[Mapping[str, Any]]] = {}
    for raw_ek, raw_ev in (ext_bars or {}).items():
        ck = _canon_sym(raw_ek)
        if ck and raw_ev:
            ext_bars_canon.setdefault(ck, []).extend(raw_ev)
    for sym in sorted({_canon_sym(s) for s in active_syms if _canon_sym(s)}):
        bars = list(ext_bars_canon.get(sym) or [])
        dedup_map, zero_vol_bars, invalid_ohlc_bars, conflict_bars = _validate_and_dedup_ext_1m_bars(
            bars, day_iso=infer_day_iso
        )
        valid_times = sorted(dedup_map.keys())
        distinct_mins = {dt.strftime("%Y-%m-%dT%H:%M") for dt in valid_times}
        has_real_amount = any(_safe_float(b.get("amount")) > 0 for b in dedup_map.values())
        first_valid = valid_times[0] if valid_times else None
        last_valid = valid_times[-1] if valid_times else None
        if require_full_day:
            covers_start = bool(first_valid is not None and (first_valid.hour, first_valid.minute) <= (9, 35))
            covers_close = bool(last_valid is not None and (last_valid.hour, last_valid.minute) >= (14, 55))
            min_required_bars = 180
            max_gap = 0.0
            for prev_t, cur_t in zip(valid_times, valid_times[1:]):
                gap = _continuous_trading_minutes(prev_t, cur_t)
                if gap > max_gap:
                    max_gap = gap
            gap_ok = max_gap <= 15.0
            density_ok = len(distinct_mins) >= min_required_bars
            amount_ok = bool(has_real_amount)
            if not amount_ok:
                amount_missing_syms.append(sym)
        else:
            ref_start = first_tick_by_sym.get(sym) or day_first_tick
            covers_start = bool(
                first_valid is not None
                and (
                    (ref_start is not None and (first_valid - ref_start).total_seconds() <= 120.0)
                    or (ref_start is None and (first_valid.hour, first_valid.minute) <= (9, 35))
                )
            )
            if recorded_span_mins >= 30.0 and day_last_tick is not None:
                covers_close = bool(
                    last_valid is not None
                    and _continuous_trading_minutes(last_valid, day_last_tick) <= 5.0
                )
                min_required_bars = max(10, int(recorded_span_mins * 0.80))
                max_gap = 0.0
                for prev_t, cur_t in zip(valid_times, valid_times[1:]):
                    gap = _continuous_trading_minutes(prev_t, cur_t)
                    if gap > max_gap:
                        max_gap = gap
                gap_ok = max_gap <= 15.0
                density_ok = len(distinct_mins) >= min_required_bars
            else:
                covers_close = bool(last_valid is not None)
                max_gap = 0.0
                gap_ok = True
                density_ok = len(distinct_mins) >= 1
            amount_ok = True
        ok = bool(
            len(distinct_mins) >= 1
            and covers_start
            and covers_close
            and gap_ok
            and density_ok
            and amount_ok
            and conflict_bars == 0
        )
        if not ok:
            incomplete_syms.append(sym)
        per_symbol[sym] = {
            "total_bars": len(bars),
            "nonzero_volume_bars": len(valid_times),
            "distinct_valid_minutes": len(distinct_mins),
            "zero_volume_bars": zero_vol_bars,
            "invalid_ohlc_bars": invalid_ohlc_bars,
            "conflicting_duplicate_bars": conflict_bars,
            "has_real_amount": has_real_amount,
            "first_bar": first_valid.isoformat(timespec="seconds") if first_valid else None,
            "last_bar": last_valid.isoformat(timespec="seconds") if last_valid else None,
            "covers_open_window": covers_start,
            "covers_close_window": covers_close,
            "max_interior_gap_minutes": round(max_gap, 1),
            "expected_span_minutes": round(expected_span_mins, 1),
            "complete": ok,
        }
    return {
        "complete": bool(active_syms) and not incomplete_syms,
        "require_full_day": bool(require_full_day),
        "incomplete_symbols": incomplete_syms,
        "amount_missing_symbols": amount_missing_syms,
        "per_symbol": per_symbol,
    }


def _build_external_minute_ticks(
    pre_open_db: Path,
    ticks: Sequence[dict[str, Any]],
    day_iso: str,
    ext_bars: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    fallback_minute_ticks: Sequence[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Construct an independent 1-minute tick stream from external 1m bars + recorded F8/prev_close.

    - Strictly rejects zero-volume external bars (`volume <= 0`) so halted/empty minutes cannot fill.
    - Uses real exchange `amount` (when present & price-consistent) for intraday VWAP instead of OHLC/4.
    - If a symbol has zero valid external bars and `fallback_minute_ticks` is supplied, retains that
      symbol's recorded downsampled ticks so partial external coverage never silently drops other symbols.
    """
    meta_by_sym: dict[str, dict[str, Any]] = {}
    # Strictly causal timestamped F8 snapshots: an F8 snapshot evaluated/received at 09:35:34
    # MUST NEVER leak backward into the 09:35:00 external 1-minute bar!
    # R14-C1: Use an explicit clear sentinel + encounter sequence so `external_actions` F8 transitions
    # (`reset_account`, `sync_signals`, `apply_open_sentiment_scale`) stay strictly causal & ordered.
    _F8_CLEAR = object()
    f8_seq = 0
    timed_f8: list[tuple[datetime, int, Any, datetime | None]] = []
    timed_f8_wl: list[tuple[datetime, int, Any, datetime | None, datetime | None]] = []
    # R17-C1: Track latest external F8/watchlist clear + superseded snapshot keys in encounter order
    # so same-second post-clear `SNAP_NEW` / `WL_NEW` never sort before `_F8_CLEAR` or get dropped.
    seen_f8_keys: set[str] = set()
    superseded_f8_keys: set[str] = set()
    last_f8_ea_dt: datetime | None = None
    last_wl_clear_dt: datetime | None = None
    # Preserve exact visibility timestamp of every post-snapshot corporate action & 14:45 MA checkpoint!
    timed_ca_applied: list[tuple[datetime, dict[str, Any]]] = []
    timed_ca_revised: list[tuple[datetime, dict[str, Any]]] = []
    timed_ca_settled: list[tuple[datetime, dict[str, Any]]] = []
    timed_ca_meta: list[tuple[datetime, dict[str, Any]]] = []
    timed_ma_checkpoints: list[tuple[datetime, dict[str, Any]]] = []
    timed_external_actions: list[tuple[datetime, int, Any]] = []
    for tick in ticks:
        vis_dt = (
            _parse_naive_dt(tick.get("post_now"))
            or _parse_naive_dt(tick.get("start_now"))
            or datetime.fromisoformat(f"{day_iso}T09:30:00")
        )
        for ev in tick.get("corporate_actions_applied") or ():
            if isinstance(ev, Mapping):
                ev_dt = _parse_naive_dt(ev.get("applied_at"))
                if ev_dt is None:
                    ev_stamped = dict(ev)
                    ev_stamped["applied_at"] = vis_dt.isoformat(timespec="seconds")
                    timed_ca_applied.append((vis_dt, ev_stamped))
                else:
                    timed_ca_applied.append((ev_dt, ev))
            else:
                timed_ca_applied.append((vis_dt, ev))
        for ev in tick.get("corporate_actions_revised") or ():
            if isinstance(ev, Mapping):
                ev_dt = _parse_naive_dt(ev.get("revised_at") or ev.get("detected_at"))
                if ev_dt is None:
                    ev_stamped = dict(ev)
                    ev_stamped["revised_at"] = vis_dt.isoformat(timespec="seconds")
                    timed_ca_revised.append((vis_dt, ev_stamped))
                else:
                    timed_ca_revised.append((ev_dt, ev))
            else:
                timed_ca_revised.append((vis_dt, ev))
        for ev in tick.get("corporate_actions_settled") or ():
            if isinstance(ev, Mapping):
                ev_dt = _parse_naive_dt(ev.get("settled_at"))
                if ev_dt is None:
                    ev_stamped = dict(ev)
                    ev_stamped["settled_at"] = vis_dt.isoformat(timespec="seconds")
                    timed_ca_settled.append((vis_dt, ev_stamped))
                else:
                    timed_ca_settled.append((ev_dt, ev))
            else:
                timed_ca_settled.append((vis_dt, ev))
        for ev in tick.get("ca_metadata_transitions") or ():
            timed_ca_meta.append((vis_dt, ev))
        for ev in tick.get("ma_checkpoints") or ():
            ev_dt = _parse_naive_dt((ev or {}).get("observed_at")) if isinstance(ev, Mapping) else None
            timed_ma_checkpoints.append((ev_dt or vis_dt, ev))
        for ev in tick.get("external_actions") or ():
            ev_dt = _parse_naive_dt((ev or {}).get("occurred_at")) if isinstance(ev, Mapping) else None
            ev_eff_dt = ev_dt or vis_dt
            f8_seq += 1
            ev_seq = f8_seq
            timed_external_actions.append(
                (ev_eff_dt, ev_seq, dict(ev) if isinstance(ev, Mapping) else ev)
            )
            if isinstance(ev, Mapping):
                ev_act = str(ev.get("action") or "").strip()
                ev_pl = ev.get("payload") if isinstance(ev.get("payload"), Mapping) else {}
                if ev_act == "reset_account":
                    timed_f8.append((ev_eff_dt, ev_seq, _F8_CLEAR, None))
                    timed_f8_wl.append((ev_eff_dt, ev_seq, _F8_CLEAR, None, None))
                    superseded_f8_keys.update(seen_f8_keys)
                    if last_f8_ea_dt is None or ev_eff_dt > last_f8_ea_dt:
                        last_f8_ea_dt = ev_eff_dt
                    if last_wl_clear_dt is None or ev_eff_dt > last_wl_clear_dt:
                        last_wl_clear_dt = ev_eff_dt
                elif ev_act == "sync_signals":
                    raw_wl_ea = ev_pl.get("f8_watchlist")
                    if isinstance(raw_wl_ea, Mapping) and raw_wl_ea:
                        timed_f8_wl.append((ev_eff_dt, ev_seq, dict(raw_wl_ea), ev_eff_dt, last_wl_clear_dt))
                        if last_wl_clear_dt is None or ev_eff_dt > last_wl_clear_dt:
                            last_wl_clear_dt = ev_eff_dt
                    if ev_pl.get("clear_stale_f8_snapshot"):
                        timed_f8.append((ev_eff_dt, ev_seq, _F8_CLEAR, None))
                        superseded_f8_keys.update(seen_f8_keys)
                        if last_f8_ea_dt is None or ev_eff_dt > last_f8_ea_dt:
                            last_f8_ea_dt = ev_eff_dt
                    raw_f8_ea = ev_pl.get("f8_snapshot")
                    if isinstance(raw_f8_ea, Mapping) and raw_f8_ea:
                        timed_f8.append((ev_eff_dt, ev_seq, dict(raw_f8_ea), ev_eff_dt))
                        superseded_f8_keys.update(seen_f8_keys)
                        seen_f8_keys.add(_f8_snapshot_key(raw_f8_ea))
                        ea_f8_dts = [
                            d
                            for d in (ev_eff_dt, _parse_naive_dt(raw_f8_ea.get("evaluated_at")))
                            if d is not None
                        ]
                        ea_f8_eff = max(ea_f8_dts) if ea_f8_dts else ev_eff_dt
                        if last_f8_ea_dt is None or ea_f8_eff > last_f8_ea_dt:
                            last_f8_ea_dt = ea_f8_eff
                elif ev_act == "apply_open_sentiment_scale":
                    raw_wl_ea = ev_pl.get("f8_watchlist")
                    if isinstance(raw_wl_ea, Mapping) and raw_wl_ea:
                        timed_f8_wl.append((ev_eff_dt, ev_seq, dict(raw_wl_ea), ev_eff_dt, last_wl_clear_dt))
                        if last_wl_clear_dt is None or ev_eff_dt > last_wl_clear_dt:
                            last_wl_clear_dt = ev_eff_dt
                    raw_f8_ea = ev_pl.get("f8_snapshot")
                    if isinstance(raw_f8_ea, Mapping) and raw_f8_ea:
                        timed_f8.append((ev_eff_dt, ev_seq, dict(raw_f8_ea), ev_eff_dt))
                        superseded_f8_keys.update(seen_f8_keys)
                        seen_f8_keys.add(_f8_snapshot_key(raw_f8_ea))
                        ea_f8_dts = [
                            d
                            for d in (
                                ev_eff_dt,
                                _parse_naive_dt(ev_pl.get("now_time")),
                                _parse_naive_dt(raw_f8_ea.get("evaluated_at")),
                            )
                            if d is not None
                        ]
                        ea_f8_eff = max(ea_f8_dts) if ea_f8_dts else ev_eff_dt
                        if last_f8_ea_dt is None or ea_f8_eff > last_f8_ea_dt:
                            last_f8_ea_dt = ea_f8_eff
        f8_snap = tick.get("f8_snapshot")
        f8_vis_this_tick: datetime | None = None
        f8_at_this_tick: datetime | None = None
        f8_fp_this_tick = ""
        f8_snap_to_emit: dict[str, Any] | None = None
        if isinstance(f8_snap, Mapping) and f8_snap:
            snap_key_t = _f8_snapshot_key(f8_snap)
            snap_obs_dt = _parse_naive_dt(tick.get("f8_snapshot_at")) or vis_dt
            eval_dt = _parse_naive_dt(f8_snap.get("evaluated_at"))
            is_stale_after_ea = False
            if last_f8_ea_dt is not None:
                ea_sec = last_f8_ea_dt.replace(microsecond=0)
                if (
                    eval_dt is None
                    or eval_dt < ea_sec
                    or (
                        eval_dt == ea_sec
                        and (snap_obs_dt <= last_f8_ea_dt or snap_key_t in superseded_f8_keys)
                    )
                ):
                    is_stale_after_ea = True
            if is_stale_after_ea:
                superseded_f8_keys.add(snap_key_t)
                seen_f8_keys.add(snap_key_t)
            else:
                f8_vis_this_tick = eval_dt if eval_dt is not None else vis_dt
                if last_f8_ea_dt is not None and snap_obs_dt > last_f8_ea_dt:
                    f8_vis_this_tick = max(f8_vis_this_tick, last_f8_ea_dt)
                    f8_at_this_tick = max(f8_vis_this_tick, snap_obs_dt)
                else:
                    f8_at_this_tick = snap_obs_dt
                t7_sub_t = f8_snap.get("top7")
                f8_fp_this_tick = str(
                    f8_snap.get("watchlist_fingerprint")
                    or (t7_sub_t.get("watchlist_fingerprint") if isinstance(t7_sub_t, Mapping) else "")
                    or ""
                ).strip()
                seen_f8_keys.add(snap_key_t)
                f8_snap_to_emit = dict(f8_snap)
        if isinstance(tick.get("f8_watchlist"), Mapping):
            wl_obs_dt = _parse_naive_dt(tick.get("f8_watchlist_at")) or vis_dt
            if not (last_wl_clear_dt is not None and wl_obs_dt <= last_wl_clear_dt):
                # R9-C10 + R10-C4 + R17-C1: Clamp `f8_watchlist` to `min(vis_dt, f8_vis_this_tick)`
                # ONLY when its fingerprint matches this tick's `f8_snapshot` (or the snapshot has
                # no fingerprint), and NEVER drag a post-clear watchlist ahead of `last_wl_clear_dt`.
                wl_dict_t = dict(tick["f8_watchlist"])
                if f8_vis_this_tick is not None:
                    if not f8_fp_this_tick:
                        wl_dt_emit = min(wl_obs_dt, f8_vis_this_tick)
                    else:
                        try:
                            wl_fp_t = str(watchlist_fingerprint(wl_dict_t) or "").strip()
                        except Exception:
                            wl_fp_t = ""
                        wl_dt_emit = (
                            min(wl_obs_dt, f8_vis_this_tick)
                            if (wl_fp_t and wl_fp_t == f8_fp_this_tick)
                            else wl_obs_dt
                        )
                else:
                    wl_dt_emit = wl_obs_dt
                wl_floor_dt: datetime | None = None
                if last_wl_clear_dt is not None and wl_obs_dt > last_wl_clear_dt:
                    wl_dt_emit = max(wl_dt_emit, last_wl_clear_dt)
                    wl_floor_dt = last_wl_clear_dt
                wl_at_emit = wl_obs_dt if wl_floor_dt is not None else wl_dt_emit
                f8_seq += 1
                timed_f8_wl.append((wl_dt_emit, f8_seq, wl_dict_t, wl_at_emit, wl_floor_dt))
        if f8_snap_to_emit is not None and f8_vis_this_tick is not None:
            f8_seq += 1
            timed_f8.append((f8_vis_this_tick, f8_seq, f8_snap_to_emit, f8_at_this_tick))
        for raw_sym, q in (tick.get("quotes") or {}).items():
            sym = _canon_sym(raw_sym)
            if not sym or not isinstance(q, Mapping):
                continue
            q_op = _safe_float(q.get("open"))
            q_pc = _safe_float(q.get("prev_close"))
            q_nm = str(q.get("name") or "")
            if sym not in meta_by_sym:
                meta_by_sym[sym] = {
                    "prev_close": q_pc,
                    "open": q_op,
                    "open_observed_at": vis_dt if q_op > 0 else None,
                    "name": q_nm,
                }
            else:
                if meta_by_sym[sym]["prev_close"] <= 0 and q_pc > 0:
                    meta_by_sym[sym]["prev_close"] = q_pc
                if meta_by_sym[sym]["open"] <= 0 and q_op > 0:
                    meta_by_sym[sym]["open"] = q_op
                    meta_by_sym[sym]["open_observed_at"] = vis_dt
                if not meta_by_sym[sym]["name"] and q_nm:
                    meta_by_sym[sym]["name"] = q_nm

    # R32-B5: Backfill symbol names from pre_open_db positions/orders so external 1m replay
    # never stamps `"name": ""` on unquoted stocks and falsely blocks all non-ETF AUTO BUYs!
    conn_nm = _connect_ro(pre_open_db)
    try:
        for tbl_nm in ("positions", "orders"):
            try:
                for r_nm in conn_nm.execute(f"SELECT symbol, name FROM {tbl_nm}").fetchall():
                    cs_nm = _canon_sym(r_nm[0])
                    nm_val = str(r_nm[1] or "").strip()
                    if cs_nm and nm_val:
                        if cs_nm not in meta_by_sym:
                            meta_by_sym[cs_nm] = {
                                "prev_close": 0.0,
                                "open": 0.0,
                                "open_observed_at": None,
                                "name": nm_val,
                            }
                        elif not meta_by_sym[cs_nm].get("name"):
                            meta_by_sym[cs_nm]["name"] = nm_val
            except sqlite3.OperationalError:
                pass
    finally:
        conn_nm.close()

    by_ts: dict[str, dict[str, dict[str, Any]]] = {}
    running_high: dict[str, float] = {}
    running_low: dict[str, float] = {}
    running_open: dict[str, float] = {}
    running_pv: dict[str, float] = {}
    running_v: dict[str, float] = {}
    covered_syms: set[str] = set()

    try:
        target_ext_day = date.fromisoformat(day_iso)
    except ValueError:
        target_ext_day = None

    ext_bars_canon: dict[str, list[Mapping[str, Any]]] = {}
    for raw_sym_eb, raw_bars_eb in (ext_bars or {}).items():
        c_sym_eb = _canon_sym(raw_sym_eb)
        if c_sym_eb and raw_bars_eb:
            ext_bars_canon.setdefault(c_sym_eb, []).extend(raw_bars_eb)

    for sym, bars in ext_bars_canon.items():
        # L03: Share exact OHLC / volume / date / duplicate-conflict filtering with coverage audit!
        ordered_bars_by_dt, _zv, _io, _cf = _validate_and_dedup_ext_1m_bars(
            bars, day_iso=day_iso
        )
        for b_dt in sorted(ordered_bars_by_dt.keys()):
            b = ordered_bars_by_dt[b_dt]
            iso_ts = b_dt.isoformat(timespec="seconds") + "+08:00"
            c_px = _safe_float(b.get("close"))
            h_px = _safe_float(b.get("high")) or c_px
            l_px = _safe_float(b.get("low")) or c_px
            o_px = _safe_float(b.get("open")) or c_px
            vol = _safe_float(b.get("volume"))
            if c_px <= 0 or vol <= 0:
                continue
            covered_syms.add(sym)
            # L02: Strictly causal open price — ONLY borrow recorded live `open` if it was
            # already observed at or before `b_dt` (never leak a 10:22 open back into 09:31!).
            if sym not in running_open:
                meta_s = meta_by_sym.get(sym) or {}
                rec_op = _safe_float(meta_s.get("open"))
                rec_op_dt = meta_s.get("open_observed_at")
                if rec_op > 0 and rec_op_dt is not None and rec_op_dt <= b_dt:
                    running_open[sym] = rec_op
                else:
                    running_open[sym] = o_px
            # R32-B8: Incorporate `running_open[sym]` into `running_high`/`running_low` so
            # causal live 09:25 open prices outside the first 1m bar's [low, high] never fail OHLC!
            running_high[sym] = max(running_high.get(sym, 0.0), h_px, running_open[sym])
            running_low[sym] = min(running_low.get(sym, l_px), l_px, running_open[sym])

            raw_amt = _safe_float(b.get("amount"))
            lo_ref = min(v for v in (o_px, h_px, l_px, c_px) if v > 0) * 0.95
            hi_ref = max(v for v in (o_px, h_px, l_px, c_px) if v > 0) * 1.05
            if raw_amt > 0 and lo_ref <= (raw_amt / vol) <= hi_ref:
                bar_amt = raw_amt
            elif raw_amt > 0 and lo_ref <= (raw_amt / (vol * 100.0)) <= hi_ref:
                bar_amt = raw_amt
                vol = vol * 100.0
            else:
                bar_amt = ((o_px + h_px + l_px + c_px) / 4.0) * vol

            running_pv[sym] = running_pv.get(sym, 0.0) + bar_amt
            running_v[sym] = running_v.get(sym, 0.0) + vol
            vwap_est = (
                round(running_pv[sym] / running_v[sym], 4)
                if running_v.get(sym, 0.0) > 0
                else None
            )
            meta = meta_by_sym.get(sym) or {}
            sym_name_ext = str(meta.get("name") or "").strip()
            q_ext_rec: dict[str, Any] = {
                "price": c_px,
                "open": running_open[sym],
                "high": running_high[sym],
                "low": running_low[sym],
                "prev_close": meta.get("prev_close") or 0.0,
                # running_v is in shares for VWAP. The matching clock and
                # recorded closing quotes compare cumulative lots.
                "volume": round(running_v[sym] / 100., 4),
                "amount": running_pv.get(sym, 0.0),
                "vwap": vwap_est,
                "last_trade_time": iso_ts,
                "matching_valid": True,
            }
            if sym_name_ext:
                q_ext_rec["name"] = sym_name_ext
            by_ts.setdefault(iso_ts, {})[sym] = q_ext_rec

    if fallback_minute_ticks:
        for ft in fallback_minute_ticks:
            # R32-B8: Skip non-matching post-close buckets and preserve exact `post_raw` timestamp
            # so `last_trade_time` is never placed in the future of the bucket timestamp!
            if not ft.get("matching_open"):
                continue
            post_raw = str(ft.get("post_now") or "").strip()
            if len(post_raw) < 16:
                continue
            ft_dt = _parse_naive_dt(post_raw)
            iso_ts = (
                (ft_dt.isoformat(timespec="seconds") + "+08:00")
                if ft_dt is not None
                else (post_raw[:16] + ":00+08:00")
            )
            for sym, q in (ft.get("quotes") or {}).items():
                c_sym_fb = _canon_sym(sym)
                if not c_sym_fb or c_sym_fb in covered_syms:
                    continue
                if isinstance(q, Mapping) and q.get("matching_valid", True):
                    by_ts.setdefault(iso_ts, {})[c_sym_fb] = dict(q)

    # Preserve pre-open sell priority ordering (positions first, then pending orders).
    conn = _connect_ro(pre_open_db)
    try:
        pos_syms = [
            _canon_sym(r[0])
            for r in conn.execute("SELECT symbol FROM positions ORDER BY symbol")
            if _canon_sym(r[0])
        ]
        ord_syms = [
            _canon_sym(r[0])
            for r in conn.execute(
                "SELECT symbol FROM orders WHERE status IN ('NEW','PENDING') ORDER BY id"
            )
            if _canon_sym(r[0])
        ]
    finally:
        conn.close()
    priority = list(dict.fromkeys([*pos_syms, *ord_syms]))

    # R9-C10 + R14-C1 + R17-C1: Align any cross-tick `f8_watchlist` timestamp to be <= the earliest
    # matching `f8_snapshot` with the same `watchlist_fingerprint` within the same post-reset epoch
    # while never crossing `wl_floor_dt` (post-clear watchlist barrier).
    if timed_f8_wl and timed_f8:
        wl_clear_points = sorted(
            (wl_dt_c, wl_seq_c)
            for wl_dt_c, wl_seq_c, wl_obj_c, _wl_at_c, _wl_fl_c in timed_f8_wl
            if wl_obj_c is _F8_CLEAR
        )

        def _f8_epoch(dt_e: datetime, seq_e: int) -> int:
            return sum(1 for cp in wl_clear_points if cp <= (dt_e, seq_e))

        min_f8_pos_by_epoch_fp: dict[tuple[int, str], tuple[datetime, int]] = {}
        for f8_dt_item, f8_seq_item, f8_obj_item, _f8_at_item in timed_f8:
            if f8_obj_item is _F8_CLEAR or not isinstance(f8_obj_item, Mapping):
                continue
            t7_sub_i = f8_obj_item.get("top7")
            fp_i = str(
                f8_obj_item.get("watchlist_fingerprint")
                or (t7_sub_i.get("watchlist_fingerprint") if isinstance(t7_sub_i, Mapping) else "")
                or ""
            ).strip()
            if fp_i:
                ep_key = (_f8_epoch(f8_dt_item, f8_seq_item), fp_i)
                pos_item = (f8_dt_item, f8_seq_item)
                if ep_key not in min_f8_pos_by_epoch_fp or pos_item < min_f8_pos_by_epoch_fp[ep_key]:
                    min_f8_pos_by_epoch_fp[ep_key] = pos_item
        if min_f8_pos_by_epoch_fp:
            aligned_wl: list[tuple[datetime, int, Any, datetime | None, datetime | None]] = []
            for wl_dt_i, wl_seq_i, wl_obj_i, wl_at_i, wl_fl_i in timed_f8_wl:
                if wl_obj_i is _F8_CLEAR or not isinstance(wl_obj_i, Mapping):
                    aligned_wl.append((wl_dt_i, wl_seq_i, wl_obj_i, wl_at_i, wl_fl_i))
                    continue
                try:
                    wl_fp_i = watchlist_fingerprint(wl_obj_i)
                except Exception:
                    wl_fp_i = ""
                ep_key_w = (_f8_epoch(wl_dt_i, wl_seq_i), wl_fp_i)
                if wl_fp_i and ep_key_w in min_f8_pos_by_epoch_fp:
                    min_dt_w, min_seq_w = min_f8_pos_by_epoch_fp[ep_key_w]
                    eff_min_dt = max(min_dt_w, wl_fl_i) if wl_fl_i is not None else min_dt_w
                    if eff_min_dt < wl_dt_i:
                        wl_dt_i = eff_min_dt
                        if wl_fl_i is None:
                            wl_at_i = wl_dt_i
                        if eff_min_dt == min_dt_w and min_seq_w < wl_seq_i:
                            wl_seq_i = min_seq_w
                aligned_wl.append((wl_dt_i, wl_seq_i, wl_obj_i, wl_at_i, wl_fl_i))
            timed_f8_wl = aligned_wl

    def _due_ext_clears_or_supersedes_f8(
        due_ext_items: Sequence[tuple[datetime, int, Any]],
        cur_f8_dt: datetime | None,
        cur_f8_seq: int,
    ) -> bool:
        if cur_f8_dt is None:
            return False
        for ea_dt, ea_seq, ea_obj in due_ext_items:
            if not isinstance(ea_obj, Mapping):
                continue
            ea_act = str(ea_obj.get("action") or "").strip()
            ea_pl = ea_obj.get("payload") if isinstance(ea_obj.get("payload"), Mapping) else {}
            touches_f8 = False
            if ea_act == "reset_account":
                touches_f8 = True
            elif ea_act == "sync_signals":
                if ea_pl.get("clear_stale_f8_snapshot") or (
                    isinstance(ea_pl.get("f8_snapshot"), Mapping) and bool(ea_pl.get("f8_snapshot"))
                ):
                    touches_f8 = True
            elif ea_act == "apply_open_sentiment_scale":
                if isinstance(ea_pl.get("f8_snapshot"), Mapping) and bool(ea_pl.get("f8_snapshot")):
                    touches_f8 = True
            if touches_f8 and (ea_dt, ea_seq) >= (cur_f8_dt, cur_f8_seq):
                return True
        return False

    def _advance_emitted_f8_key(
        cur_key: str | None,
        due_ext_list: Sequence[Mapping[str, Any]],
        wl_changed_now: bool,
        emitted_snap: Mapping[str, Any] | None,
    ) -> str | None:
        key_out = cur_key
        for ea_o in due_ext_list:
            if not isinstance(ea_o, Mapping):
                continue
            act_n = str(ea_o.get("action") or "").strip()
            pl_n = ea_o.get("payload") if isinstance(ea_o.get("payload"), Mapping) else {}
            if act_n == "reset_account":
                key_out = None
            elif act_n == "sync_signals":
                raw_sf8 = pl_n.get("f8_snapshot")
                if isinstance(raw_sf8, Mapping) and raw_sf8:
                    key_out = _f8_snapshot_key(raw_sf8)
                else:
                    key_out = None
            elif act_n == "apply_open_sentiment_scale":
                raw_af8 = pl_n.get("f8_snapshot")
                if isinstance(raw_af8, Mapping) and raw_af8:
                    key_out = _f8_snapshot_key(raw_af8)
                else:
                    key_out = None
        if wl_changed_now:
            key_out = None
        if emitted_snap is not None:
            key_out = _f8_snapshot_key(emitted_snap)
        return key_out

    last_f8: dict[str, Any] | None = None
    last_f8_dt: datetime | None = None
    last_f8_seq: int = -1
    last_f8_at_dt: datetime | None = None
    last_f8_wl: dict[str, Any] | None = None
    last_f8_wl_at_dt: datetime | None = None
    last_f8_wl_key: str | None = None
    last_f8_wl_change_pos: tuple[datetime, int] | None = None
    emitted_f8_key: str | None = None
    out_ticks: list[dict[str, Any]] = []
    timed_f8.sort(key=lambda item: (item[0], item[1]))
    timed_f8_wl.sort(key=lambda item: (item[0], item[1]))
    timed_ca_applied.sort(key=lambda item: item[0])
    timed_ca_revised.sort(key=lambda item: item[0])
    timed_ca_settled.sort(key=lambda item: item[0])
    timed_ca_meta.sort(key=lambda item: item[0])
    timed_ma_checkpoints.sort(key=lambda item: item[0])
    timed_external_actions.sort(key=lambda item: (item[0], item[1]))
    idx_f8 = idx_wl = idx_app = idx_rev = idx_set = idx_meta = idx_ma = idx_ext = 0

    for iso_ts in sorted(by_ts):
        bar_dt = _parse_naive_dt(iso_ts) or datetime.fromisoformat(f"{day_iso}T09:31:00")

        # R17-C2: Before collapsing events <= `bar_dt` into the `bar_dt` matching tick, detect any
        # intermediate non-`_F8_CLEAR` `timed_f8` state that would be overwritten or reordered
        # against a subsequent distinct `timed_f8`, `external_action`, watchlist change, or `_F8_CLEAR`,
        # and emit lightweight `matching_open=False` ticks in exact chronological order!
        due_groups: dict[tuple[datetime, int], dict[str, list[Any]]] = {}
        j_ext = idx_ext
        while j_ext < len(timed_external_actions) and timed_external_actions[j_ext][0] <= bar_dt:
            g_dt, g_seq, g_val = timed_external_actions[j_ext]
            due_groups.setdefault((g_dt, g_seq), {"ext": [], "wl": [], "f8": []})["ext"].append(g_val)
            j_ext += 1
        j_wl = idx_wl
        while j_wl < len(timed_f8_wl) and timed_f8_wl[j_wl][0] <= bar_dt:
            g_dt, g_seq, g_val, _g_at, _g_fl = timed_f8_wl[j_wl]
            due_groups.setdefault((g_dt, g_seq), {"ext": [], "wl": [], "f8": []})["wl"].append(g_val)
            j_wl += 1
        j_f8 = idx_f8
        while j_f8 < len(timed_f8) and timed_f8[j_f8][0] <= bar_dt:
            g_dt, g_seq, g_val, _g_at = timed_f8[j_f8]
            due_groups.setdefault((g_dt, g_seq), {"ext": [], "wl": [], "f8": []})["f8"].append(g_val)
            j_f8 += 1

        flush_points: list[tuple[datetime, int]] = []
        if len(due_groups) > 1:
            sim_wl_key = last_f8_wl_key
            sim_emitted_f8_key = emitted_f8_key
            cur_snap_key: str | None = None
            cur_snap_pos: tuple[datetime, int] | None = None
            for g_pos in sorted(due_groups.keys()):
                grp = due_groups[g_pos]
                g_has_ext = bool(grp["ext"])
                g_wl_clears = any(v is _F8_CLEAR for v in grp["wl"])
                g_wl_keys = [
                    json.dumps(v, sort_keys=True, ensure_ascii=False)
                    for v in grp["wl"]
                    if v is not _F8_CLEAR and isinstance(v, Mapping)
                ]
                g_wl_changes = g_wl_clears or any(k != sim_wl_key for k in g_wl_keys)
                g_f8_clears = any(v is _F8_CLEAR for v in grp["f8"])
                g_f8_keys = [
                    _f8_snapshot_key(v)
                    for v in grp["f8"]
                    if v is not _F8_CLEAR and isinstance(v, Mapping)
                ]
                g_has_distinct_f8 = any(k != cur_snap_key for k in g_f8_keys)
                if cur_snap_pos is not None and (
                    g_has_ext or g_wl_changes or g_f8_clears or g_has_distinct_f8
                ):
                    flush_points.append(cur_snap_pos)
                    cur_snap_key = None
                    cur_snap_pos = None
                if g_has_ext:
                    for ea_g in grp["ext"]:
                        if not isinstance(ea_g, Mapping):
                            continue
                        act_g = str(ea_g.get("action") or "").strip()
                        if act_g in {"reset_account", "sync_signals", "apply_open_sentiment_scale"}:
                            sim_emitted_f8_key = None
                if g_wl_clears:
                    sim_wl_key = None
                    sim_emitted_f8_key = None
                for wk in g_wl_keys:
                    if wk != sim_wl_key:
                        sim_wl_key = wk
                        sim_emitted_f8_key = None
                if g_f8_clears and not g_f8_keys:
                    cur_snap_key = None
                    cur_snap_pos = None
                    sim_emitted_f8_key = None
                elif g_f8_keys:
                    latest_gk = g_f8_keys[-1]
                    if latest_gk != sim_emitted_f8_key:
                        cur_snap_key = latest_gk
                        cur_snap_pos = g_pos
                        sim_emitted_f8_key = latest_gk

        for fl_dt, fl_seq in flush_points:
            fl_pos = (fl_dt, fl_seq)
            wl_upd_m = False
            wl_chg_m = False
            while idx_wl < len(timed_f8_wl) and (timed_f8_wl[idx_wl][0], timed_f8_wl[idx_wl][1]) <= fl_pos:
                wl_dt_m, wl_seq_m, wl_val_m, wl_at_m, _wl_fl_m = timed_f8_wl[idx_wl]
                if wl_val_m is _F8_CLEAR:
                    last_f8_wl = None
                    last_f8_wl_at_dt = None
                    last_f8_wl_key = None
                    last_f8_wl_change_pos = (wl_dt_m, wl_seq_m)
                    wl_upd_m = False
                    wl_chg_m = True
                else:
                    new_wlk_m = json.dumps(wl_val_m, sort_keys=True, ensure_ascii=False)
                    if new_wlk_m != last_f8_wl_key:
                        last_f8_wl_key = new_wlk_m
                        last_f8_wl_change_pos = (wl_dt_m, wl_seq_m)
                        wl_chg_m = True
                    last_f8_wl = wl_val_m
                    last_f8_wl_at_dt = wl_at_m or wl_dt_m
                    wl_upd_m = True
                idx_wl += 1
            while idx_f8 < len(timed_f8) and (timed_f8[idx_f8][0], timed_f8[idx_f8][1]) <= fl_pos:
                f8_dt_m, f8_seq_m, f8_val_m, f8_at_m = timed_f8[idx_f8]
                if f8_val_m is _F8_CLEAR:
                    last_f8 = None
                    last_f8_dt = f8_dt_m
                    last_f8_seq = f8_seq_m
                    last_f8_at_dt = None
                else:
                    last_f8 = f8_val_m
                    last_f8_dt = f8_dt_m
                    last_f8_seq = f8_seq_m
                    last_f8_at_dt = f8_at_m or f8_dt_m
                idx_f8 += 1
            due_app_m: list[dict[str, Any]] = []
            while idx_app < len(timed_ca_applied) and timed_ca_applied[idx_app][0] <= fl_dt:
                due_app_m.append(_demote_post_phase_events([timed_ca_applied[idx_app][1]])[0])
                idx_app += 1
            due_rev_m: list[dict[str, Any]] = []
            while idx_rev < len(timed_ca_revised) and timed_ca_revised[idx_rev][0] <= fl_dt:
                due_rev_m.append(_demote_post_phase_events([timed_ca_revised[idx_rev][1]])[0])
                idx_rev += 1
            due_set_m: list[dict[str, Any]] = []
            while idx_set < len(timed_ca_settled) and timed_ca_settled[idx_set][0] <= fl_dt:
                due_set_m.append(_demote_post_phase_events([timed_ca_settled[idx_set][1]])[0])
                idx_set += 1
            due_meta_m: list[dict[str, Any]] = []
            while idx_meta < len(timed_ca_meta) and timed_ca_meta[idx_meta][0] <= fl_dt:
                due_meta_m.append(_demote_post_phase_events([timed_ca_meta[idx_meta][1]])[0])
                idx_meta += 1
            due_ma_m: list[dict[str, Any]] = []
            while idx_ma < len(timed_ma_checkpoints) and timed_ma_checkpoints[idx_ma][0] <= fl_dt:
                due_ma_m.append(timed_ma_checkpoints[idx_ma][1])
                idx_ma += 1
            due_ext_m_timed: list[tuple[datetime, int, Any]] = []
            due_ext_m: list[dict[str, Any]] = []
            while idx_ext < len(timed_external_actions) and (
                timed_external_actions[idx_ext][0],
                timed_external_actions[idx_ext][1],
            ) <= fl_pos:
                due_ext_m_timed.append(timed_external_actions[idx_ext])
                due_ext_m.append(timed_external_actions[idx_ext][2])
                idx_ext += 1
            wl_sup_m = bool(
                last_f8_wl_change_pos is not None
                and last_f8_dt is not None
                and last_f8_wl_change_pos > (last_f8_dt, last_f8_seq)
            )
            emit_f8_m = bool(
                last_f8 is not None
                and not wl_sup_m
                and not _due_ext_clears_or_supersedes_f8(due_ext_m_timed, last_f8_dt, last_f8_seq)
            )
            fl_post_iso = (
                (fl_dt.isoformat() if fl_dt.microsecond > 0 else fl_dt.isoformat(timespec="seconds"))
                + "+08:00"
            )
            mid_tick: dict[str, Any] = {
                "post_now": fl_post_iso,
                "matching_open": False,
                **(
                    {
                        "f8_watchlist": last_f8_wl,
                        **(
                            {"f8_watchlist_at": last_f8_wl_at_dt.isoformat()}
                            if last_f8_wl_at_dt is not None
                            else {}
                        ),
                    }
                    if wl_upd_m and last_f8_wl is not None
                    else {}
                ),
                **(
                    {
                        "f8_snapshot": last_f8,
                        **(
                            {"f8_snapshot_at": last_f8_at_dt.isoformat()}
                            if last_f8_at_dt is not None
                            else {}
                        ),
                    }
                    if emit_f8_m
                    else {}
                ),
                "ordered_symbols": [],
                "quotes": {},
            }
            if due_app_m:
                mid_tick["corporate_actions_applied"] = due_app_m
            if due_rev_m:
                mid_tick["corporate_actions_revised"] = due_rev_m
            if due_set_m:
                mid_tick["corporate_actions_settled"] = due_set_m
            if due_meta_m:
                mid_tick["ca_metadata_transitions"] = due_meta_m
            if due_ma_m:
                mid_tick["ma_checkpoints"] = due_ma_m
            if due_ext_m:
                mid_tick["external_actions"] = due_ext_m
            out_ticks.append(mid_tick)
            emitted_f8_key = _advance_emitted_f8_key(
                emitted_f8_key,
                due_ext_m,
                wl_chg_m,
                last_f8 if emit_f8_m else None,
            )

        wl_updated = False
        wl_changed_bar = False
        while idx_wl < len(timed_f8_wl) and timed_f8_wl[idx_wl][0] <= bar_dt:
            wl_dt_c, wl_seq_c, wl_val_c, wl_at_c, _wl_fl_c = timed_f8_wl[idx_wl]
            if wl_val_c is _F8_CLEAR:
                last_f8_wl = None
                last_f8_wl_at_dt = None
                last_f8_wl_key = None
                last_f8_wl_change_pos = (wl_dt_c, wl_seq_c)
                wl_updated = False
                wl_changed_bar = True
            else:
                new_wlk = json.dumps(wl_val_c, sort_keys=True, ensure_ascii=False)
                if new_wlk != last_f8_wl_key:
                    last_f8_wl_key = new_wlk
                    last_f8_wl_change_pos = (wl_dt_c, wl_seq_c)
                    wl_changed_bar = True
                last_f8_wl = wl_val_c
                last_f8_wl_at_dt = wl_at_c or wl_dt_c
                wl_updated = True
            idx_wl += 1
        while idx_f8 < len(timed_f8) and timed_f8[idx_f8][0] <= bar_dt:
            f8_dt_c, f8_seq_c, f8_val_c, f8_at_c = timed_f8[idx_f8]
            if f8_val_c is _F8_CLEAR:
                last_f8 = None
                last_f8_dt = f8_dt_c
                last_f8_seq = f8_seq_c
                last_f8_at_dt = None
            else:
                last_f8 = f8_val_c
                last_f8_dt = f8_dt_c
                last_f8_seq = f8_seq_c
                last_f8_at_dt = f8_at_c or f8_dt_c
            idx_f8 += 1
        due_app: list[dict[str, Any]] = []
        while idx_app < len(timed_ca_applied) and timed_ca_applied[idx_app][0] <= bar_dt:
            ev_dt_a, ev_a = timed_ca_applied[idx_app]
            due_app.append(_demote_post_phase_events([ev_a])[0] if ev_dt_a < bar_dt else ev_a)
            idx_app += 1
        due_rev: list[dict[str, Any]] = []
        while idx_rev < len(timed_ca_revised) and timed_ca_revised[idx_rev][0] <= bar_dt:
            ev_dt_r, ev_r = timed_ca_revised[idx_rev]
            due_rev.append(_demote_post_phase_events([ev_r])[0] if ev_dt_r < bar_dt else ev_r)
            idx_rev += 1
        due_set: list[dict[str, Any]] = []
        while idx_set < len(timed_ca_settled) and timed_ca_settled[idx_set][0] <= bar_dt:
            ev_dt_s, ev_s = timed_ca_settled[idx_set]
            due_set.append(_demote_post_phase_events([ev_s])[0] if ev_dt_s < bar_dt else ev_s)
            idx_set += 1
        due_meta: list[dict[str, Any]] = []
        while idx_meta < len(timed_ca_meta) and timed_ca_meta[idx_meta][0] <= bar_dt:
            ev_dt_m, ev_m = timed_ca_meta[idx_meta]
            due_meta.append(_demote_post_phase_events([ev_m])[0] if ev_dt_m < bar_dt else ev_m)
            idx_meta += 1
        due_ma: list[dict[str, Any]] = []
        while idx_ma < len(timed_ma_checkpoints) and timed_ma_checkpoints[idx_ma][0] <= bar_dt:
            due_ma.append(timed_ma_checkpoints[idx_ma][1])
            idx_ma += 1
        due_ext_timed: list[tuple[datetime, int, Any]] = []
        due_ext: list[dict[str, Any]] = []
        while idx_ext < len(timed_external_actions) and timed_external_actions[idx_ext][0] <= bar_dt:
            due_ext_timed.append(timed_external_actions[idx_ext])
            due_ext.append(timed_external_actions[idx_ext][2])
            idx_ext += 1
        wl_sup_bar = bool(
            last_f8_wl_change_pos is not None
            and last_f8_dt is not None
            and last_f8_wl_change_pos > (last_f8_dt, last_f8_seq)
        )
        emit_f8_bar = bool(
            last_f8 is not None
            and not wl_sup_bar
            and not _due_ext_clears_or_supersedes_f8(due_ext_timed, last_f8_dt, last_f8_seq)
        )
        qmap = by_ts[iso_ts]
        ordered = [s for s in priority if s in qmap] + [s for s in sorted(qmap) if s not in priority]
        # R32-B8: Exact 15:00:00 bars are post-close settlement marks (`matching_open=False`,
        # `close_mark_only=True`), matching live `at_exact_1500` so SSE ETFs cannot match at 15:00!
        is_exact_1500_bar = bool(
            (bar_dt.hour, bar_dt.minute, bar_dt.second) >= (15, 0, 0)
        )
        rec_tick: dict[str, Any] = {
            "post_now": iso_ts,
            "matching_open": not is_exact_1500_bar,
            **({"close_mark_only": True} if is_exact_1500_bar else {}),
            **(
                {
                    "f8_watchlist": last_f8_wl,
                    **(
                        {"f8_watchlist_at": last_f8_wl_at_dt.isoformat()}
                        if last_f8_wl_at_dt is not None
                        else {}
                    ),
                }
                if wl_updated and last_f8_wl is not None
                else {}
            ),
            **(
                {
                    "f8_snapshot": last_f8,
                    **(
                        {"f8_snapshot_at": last_f8_at_dt.isoformat()}
                        if last_f8_at_dt is not None
                        else {}
                    ),
                }
                if emit_f8_bar
                else {}
            ),
            "ordered_symbols": ordered,
            "dynamic_symbol_order": True,
            "quotes": qmap,
        }
        if due_app:
            rec_tick["corporate_actions_applied"] = due_app
        if due_rev:
            rec_tick["corporate_actions_revised"] = due_rev
        if due_set:
            rec_tick["corporate_actions_settled"] = due_set
        if due_meta:
            rec_tick["ca_metadata_transitions"] = due_meta
        if due_ma:
            rec_tick["ma_checkpoints"] = due_ma
        if due_ext:
            rec_tick["external_actions"] = due_ext
        out_ticks.append(rec_tick)
        emitted_f8_key = _advance_emitted_f8_key(
            emitted_f8_key,
            due_ext,
            wl_changed_bar,
            last_f8 if emit_f8_bar else None,
        )

    # R8-C6: Preserve any late/rollover F8 snapshots, F8 watchlists, CA, MA, or external actions
    # arriving after the last external 1m bar in chronological order AFTER matching ends.
    tail_f8_dts = sorted(
        {dt for dt, _, _, _, _ in timed_f8_wl[idx_wl:]} | {dt for dt, _, _, _ in timed_f8[idx_f8:]}
    )
    other_tail_dts = (
        [dt for dt, _ in timed_ca_applied[idx_app:]]
        + [dt for dt, _ in timed_ca_revised[idx_rev:]]
        + [dt for dt, _ in timed_ca_settled[idx_set:]]
        + [dt for dt, _ in timed_ca_meta[idx_meta:]]
        + [dt for dt, _ in timed_ma_checkpoints[idx_ma:]]
        + [dt for dt, _, _ in timed_external_actions[idx_ext:]]
    )
    tail_emit_dts = list(tail_f8_dts)
    if other_tail_dts:
        max_other_dt = max(other_tail_dts)
        if not tail_emit_dts or max_other_dt > tail_emit_dts[-1]:
            tail_emit_dts.append(max_other_dt)
    for tail_dt in tail_emit_dts:
        wl_upd_t = False
        while idx_wl < len(timed_f8_wl) and timed_f8_wl[idx_wl][0] <= tail_dt:
            wl_dt_t, wl_seq_t, wl_val_t, wl_at_t, _wl_fl_t = timed_f8_wl[idx_wl]
            if wl_val_t is _F8_CLEAR:
                last_f8_wl = None
                last_f8_wl_at_dt = None
                last_f8_wl_key = None
                last_f8_wl_change_pos = (wl_dt_t, wl_seq_t)
                wl_upd_t = False
            else:
                new_wlk_t = json.dumps(wl_val_t, sort_keys=True, ensure_ascii=False)
                if new_wlk_t != last_f8_wl_key:
                    last_f8_wl_key = new_wlk_t
                    last_f8_wl_change_pos = (wl_dt_t, wl_seq_t)
                last_f8_wl = wl_val_t
                last_f8_wl_at_dt = wl_at_t or wl_dt_t
                wl_upd_t = True
            idx_wl += 1
        f8_upd_t = False
        while idx_f8 < len(timed_f8) and timed_f8[idx_f8][0] <= tail_dt:
            f8_dt_t, f8_seq_t, f8_val_t, f8_at_t = timed_f8[idx_f8]
            if f8_val_t is _F8_CLEAR:
                last_f8 = None
                last_f8_dt = f8_dt_t
                last_f8_seq = f8_seq_t
                last_f8_at_dt = None
                f8_upd_t = False
            else:
                last_f8 = f8_val_t
                last_f8_dt = f8_dt_t
                last_f8_seq = f8_seq_t
                last_f8_at_dt = f8_at_t or f8_dt_t
                f8_upd_t = True
            idx_f8 += 1
        due_app_t: list[dict[str, Any]] = []
        while idx_app < len(timed_ca_applied) and timed_ca_applied[idx_app][0] <= tail_dt:
            due_app_t.append(timed_ca_applied[idx_app][1])
            idx_app += 1
        due_rev_t: list[dict[str, Any]] = []
        while idx_rev < len(timed_ca_revised) and timed_ca_revised[idx_rev][0] <= tail_dt:
            due_rev_t.append(timed_ca_revised[idx_rev][1])
            idx_rev += 1
        due_set_t: list[dict[str, Any]] = []
        while idx_set < len(timed_ca_settled) and timed_ca_settled[idx_set][0] <= tail_dt:
            due_set_t.append(timed_ca_settled[idx_set][1])
            idx_set += 1
        due_meta_t: list[dict[str, Any]] = []
        while idx_meta < len(timed_ca_meta) and timed_ca_meta[idx_meta][0] <= tail_dt:
            due_meta_t.append(timed_ca_meta[idx_meta][1])
            idx_meta += 1
        due_ma_t: list[dict[str, Any]] = []
        while idx_ma < len(timed_ma_checkpoints) and timed_ma_checkpoints[idx_ma][0] <= tail_dt:
            due_ma_t.append(timed_ma_checkpoints[idx_ma][1])
            idx_ma += 1
        due_ext_t_timed: list[tuple[datetime, int, Any]] = []
        due_ext_t: list[dict[str, Any]] = []
        while idx_ext < len(timed_external_actions) and timed_external_actions[idx_ext][0] <= tail_dt:
            due_ext_t_timed.append(timed_external_actions[idx_ext])
            due_ext_t.append(timed_external_actions[idx_ext][2])
            idx_ext += 1
        rem_app_t = _demote_post_phase_events(due_app_t)
        rem_rev_t = _demote_post_phase_events(due_rev_t)
        rem_set_t = _demote_post_phase_events(due_set_t)
        rem_meta_t = _demote_post_phase_events(due_meta_t)
        has_sync_ext_t = any(
            isinstance(ea, Mapping)
            and str(ea.get("action") or "").strip() == "sync_signals"
            and not (
                isinstance(ea.get("payload"), Mapping)
                and (
                    ea["payload"].get("clear_stale_f8_snapshot")
                    or (
                        isinstance(ea["payload"].get("f8_snapshot"), Mapping)
                        and bool(ea["payload"].get("f8_snapshot"))
                    )
                )
            )
            for ea in due_ext_t
        )
        wl_sup_t = bool(
            last_f8_wl_change_pos is not None
            and last_f8_dt is not None
            and last_f8_wl_change_pos > (last_f8_dt, last_f8_seq)
        )
        emit_f8_t = bool(
            (f8_upd_t or has_sync_ext_t)
            and last_f8 is not None
            and not wl_sup_t
            and not _due_ext_clears_or_supersedes_f8(due_ext_t_timed, last_f8_dt, last_f8_seq)
        )
        out_ticks.append(
            {
                "post_now": tail_dt.isoformat(timespec="seconds") + "+08:00",
                "matching_open": False,
                **(
                    {
                        "f8_watchlist": last_f8_wl,
                        **(
                            {"f8_watchlist_at": last_f8_wl_at_dt.isoformat()}
                            if last_f8_wl_at_dt is not None
                            else {}
                        ),
                    }
                    if wl_upd_t and last_f8_wl is not None
                    else {}
                ),
                **(
                    {
                        "f8_snapshot": last_f8,
                        **(
                            {"f8_snapshot_at": last_f8_at_dt.isoformat()}
                            if last_f8_at_dt is not None
                            else {}
                        ),
                    }
                    if emit_f8_t
                    else {}
                ),
                "ordered_symbols": [],
                "quotes": {},
                "corporate_actions_applied": rem_app_t,
                "corporate_actions_revised": rem_rev_t,
                "corporate_actions_settled": rem_set_t,
                **({"ca_metadata_transitions": rem_meta_t} if rem_meta_t else {}),
                "ma_checkpoints": due_ma_t,
                "external_actions": due_ext_t,
            }
        )
    # R25-D2: Preserve post-close official `close_mark_only=True` settlement ticks (e.g. 15:05:01
    # exchange settlement correction 140.701 -> 140.700) in external minute replay so `minute_replay`
    # lands on the exact same finalized settlement price as `poll_replay`!
    for cm_tk in ticks:
        if not isinstance(cm_tk, Mapping) or not bool(cm_tk.get("close_mark_only")):
            continue
        cm_qs = cm_tk.get("quotes")
        if not isinstance(cm_qs, Mapping) or not cm_qs:
            continue
        cm_post = str(cm_tk.get("post_now") or "")
        if not cm_post:
            continue
        out_ticks.append(
            {
                "post_now": cm_post,
                "matching_open": False,
                "close_mark_only": True,
                "ordered_symbols": list(cm_tk.get("ordered_symbols") or cm_qs.keys()),
                "quotes": dict(cm_qs),
                "corporate_actions_applied": [],
                "corporate_actions_revised": [],
                "corporate_actions_settled": [],
                "ma_checkpoints": [],
                "external_actions": [],
            }
        )
    return out_ticks


def _norm_ts(raw: Any) -> str:
    dt = _parse_naive_dt(raw)
    if dt is None:
        return str(raw or "")
    return dt.isoformat() if dt.microsecond > 0 else dt.isoformat(timespec="seconds")


def _extract_causal_close_marks_from_ticks(
    ticks: Sequence[dict[str, Any]],
    symbols: set[str],
) -> dict[str, float]:
    """Derive per-symbol closing display marks from `ticks` using the exact causal guards of `_apply_replay_causal_display_marks`."""
    marks: dict[str, float] = {}
    last_ts_by_sym: dict[str, datetime] = {}
    if not ticks or not symbols:
        return marks
    for tick in ticks:
        quotes_map = tick.get("quotes") or {}
        if not isinstance(quotes_map, Mapping) or not quotes_map:
            continue
        matching_open = bool(tick.get("matching_open"))
        ref_now = _parse_naive_dt(tick.get("post_now")) or _parse_naive_dt(tick.get("start_now"))
        if ref_now is None:
            continue
        trading_ref = is_cn_trading_day(ref_now.date())
        if trading_ref and (11, 30, 0, 0) < (
            ref_now.hour,
            ref_now.minute,
            ref_now.second,
            ref_now.microsecond,
        ) < (13, 0, 0, 0):
            continue
        for raw_sym, q in quotes_map.items():
            c_sym = _canon_sym(raw_sym)
            if not c_sym or c_sym not in symbols or not isinstance(q, Mapping):
                continue
            px = _safe_float(q.get("price"))
            if px <= 0:
                continue
            q_hi = _safe_float(q.get("high"))
            q_lo = _safe_float(q.get("low"))
            q_prev = _safe_float(
                q.get("prev_close") if q.get("prev_close") is not None else q.get("previous_close")
            )
            q_open = _safe_float(q.get("open"))
            has_vol_field = "volume" in q and q.get("volume") is not None
            q_vol = _safe_float(q.get("volume"))
            has_prev_field = (
                ("prev_close" in q and q.get("prev_close") is not None)
                or ("previous_close" in q and q.get("previous_close") is not None)
            )
            if q_hi > 0 and q_lo > 0 and q_hi + 1e-4 < q_lo:
                continue
            if (q_hi > 0 and px > q_hi + 1e-4) or (q_lo > 0 and px < q_lo - 1e-4):
                continue
            if q_prev > 0:
                probe_q = RealtimeQuote(
                    symbol=c_sym,
                    name=str(q.get("name") or c_sym),
                    price=px,
                    pct_change=_safe_float(q.get("pct_change")),
                    open=q_open,
                    high=q_hi,
                    low=q_lo,
                    previous_close=q_prev,
                    volume=q_vol,
                    amount=_safe_float(q.get("amount")),
                    last_trade_time=str(q.get("last_trade_time") or ""),
                    received_at=str(q.get("received_at") or ""),
                )
                if not _quote_fields_within_band(probe_q, ref_now.date()):
                    continue
            if c_sym == "511010":
                if q_prev <= 0:
                    continue
                if abs(px / q_prev - 1.0) > 0.025 or (
                    matching_open and q_open > 0 and abs(q_open / q_prev - 1.0) > 0.025
                ):
                    continue
            if (
                not matching_open
                and trading_ref
                and (ref_now.hour, ref_now.minute) >= (15, 0)
                and has_prev_field
                and q_prev <= 0
            ):
                continue
            recv_dt = _parse_naive_dt(q.get("received_at"))
            raw_ltt = q.get("last_trade_time")
            mark_dt: datetime | None = None
            if raw_ltt:
                q_dt = _parse_naive_dt(raw_ltt)
                if q_dt is None or q_dt > ref_now:
                    continue
                if recv_dt is not None and recv_dt.date() == ref_now.date() and q_dt > recv_dt:
                    continue
                q_hmsu = (q_dt.hour, q_dt.minute, q_dt.second, q_dt.microsecond)
                if trading_ref:
                    if q_dt.date() < ref_now.date() or (has_vol_field and q_vol <= 0.0):
                        continue
                    if (
                        (14, 57, 0, 0) < q_hmsu < (15, 0, 0, 0)
                        and is_stock_closing_call_auction(q_dt, c_sym)
                    ):
                        continue
                if not matching_open:
                    if q_dt.date() < ref_now.date() or (has_vol_field and q_vol <= 0.0):
                        continue
                    if (
                        trading_ref
                        and (ref_now.hour, ref_now.minute) >= (15, 0)
                        and q_hmsu < (15, 0, 0, 0)
                    ):
                        continue
                    if (
                        (14, 57, 0, 0) < q_hmsu < (15, 0, 0, 0)
                        and is_stock_closing_call_auction(q_dt, c_sym)
                    ):
                        continue
                mark_dt = q_dt
            elif bool(q.get("matching_valid")) and not (has_vol_field and q_vol <= 0.0):
                ref_hmsu = (ref_now.hour, ref_now.minute, ref_now.second, ref_now.microsecond)
                if (
                    trading_ref
                    and (14, 57, 0, 0) < ref_hmsu < (15, 0, 0, 0)
                    and is_stock_closing_call_auction(ref_now, c_sym)
                ):
                    continue
                mark_dt = min(recv_dt, ref_now) if recv_dt is not None else ref_now
            elif trading_ref or not matching_open:
                continue
            elif recv_dt is not None:
                mark_dt = min(recv_dt, ref_now)
            else:
                mark_dt = ref_now
            prev_m_dt = last_ts_by_sym.get(c_sym)
            if prev_m_dt is not None and mark_dt < prev_m_dt:
                continue
            last_ts_by_sym[c_sym] = mark_dt
            marks[c_sym] = px
    return marks


def _reconstruct_positions_from_pre_open(
    pre_open_db: Path,
    day_trades: Sequence[Mapping[str, Any]],
    ticks: Sequence[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    conn = _connect_ro(pre_open_db)
    conn.row_factory = sqlite3.Row
    try:
        pos_map: dict[str, dict[str, Any]] = {}
        for r in conn.execute(
            "SELECT symbol, quantity, avg_cost, last_price, strategy FROM positions ORDER BY symbol"
        ).fetchall():
            c_sym = _canon_sym(r["symbol"])
            if not c_sym:
                continue
            pos_map[c_sym] = {
                "symbol": c_sym,
                "quantity": int(r["quantity"]),
                "avg_cost": float(r["avg_cost"] or 0.0),
                "last_price": float(r["last_price"] or r["avg_cost"] or 0.0),
                "strategy": str(r["strategy"] or ""),
            }
    finally:
        conn.close()

    # R14-C3: If an intraday `reset_account` external action occurred, wipe pre-open holdings before
    # replaying post-reset trades and only apply display marks from ticks after the last reset.
    last_reset_tick_idx: int | None = None
    last_reset_dt: datetime | None = None
    if ticks:
        for t_idx, tick in enumerate(ticks):
            for ea in tick.get("external_actions") or ():
                if (
                    isinstance(ea, Mapping)
                    and str(ea.get("action") or "").strip() == "reset_account"
                ):
                    last_reset_tick_idx = t_idx
                    ea_dt = (
                        _parse_naive_dt(ea.get("occurred_at"))
                        or _parse_naive_dt(tick.get("post_now"))
                        or _parse_naive_dt(tick.get("start_now"))
                    )
                    if ea_dt is not None and (last_reset_dt is None or ea_dt > last_reset_dt):
                        last_reset_dt = ea_dt
    if last_reset_tick_idx is not None:
        pos_map.clear()

    # R35-B4: Merge `day_trades` and tick CA events chronologically so pre-sell bonus/split
    # shares are credited BEFORE intraday sells (never lost to `pos_map.pop`), and compute
    # combined cash+split cost adjustment accurately `(avg_cost - cash_ps) * old_q / new_q`!
    mark_ticks = (
        ticks[last_reset_tick_idx + 1 :]
        if (ticks and last_reset_tick_idx is not None)
        else (ticks or ())
    )
    timeline_events: list[tuple[datetime, int, int, str, Any]] = []
    ev_ord = 0
    for tick in mark_ticks:
        t_dt = (
            _parse_naive_dt(tick.get("post_now"))
            or _parse_naive_dt(tick.get("start_now"))
            or datetime.min
        )
        for ev_a in tick.get("corporate_actions_applied") or ():
            if isinstance(ev_a, Mapping):
                ev_dt = _parse_naive_dt(ev_a.get("applied_at")) or t_dt
                if last_reset_dt is not None and ev_dt < last_reset_dt:
                    continue
                ev_ord += 1
                timeline_events.append((ev_dt, 0, ev_ord, "ca_applied", ev_a))
        for ev_r in tick.get("corporate_actions_revised") or ():
            if isinstance(ev_r, Mapping) and ev_r.get("split_changed"):
                ev_dt = _parse_naive_dt(ev_r.get("revised_at") or ev_r.get("detected_at")) or t_dt
                if last_reset_dt is not None and ev_dt < last_reset_dt:
                    continue
                ev_ord += 1
                timeline_events.append((ev_dt, 0, ev_ord, "ca_revised", ev_r))
        for ev_c in tick.get("cascaded_share_deltas") or ():
            if isinstance(ev_c, Mapping):
                ev_dt = t_dt
                if last_reset_dt is not None and ev_dt < last_reset_dt:
                    continue
                ev_ord += 1
                timeline_events.append((ev_dt, 0, ev_ord, "ca_cascade", ev_c))
    for tr in day_trades:
        tr_dt = _parse_naive_dt(tr.get("traded_at"))
        if last_reset_dt is not None and tr_dt is not None and tr_dt < last_reset_dt:
            continue
        ev_ord += 1
        timeline_events.append((tr_dt or datetime.max, 1, ev_ord, "trade", tr))
    timeline_events.sort(key=lambda item: (item[0], item[1], item[2]))

    for _ev_dt, _ev_pri, _ev_seq, ev_kind, ev_obj in timeline_events:
        if ev_kind == "ca_applied":
            cs_ca = _canon_sym(ev_obj.get("symbol"))
            if cs_ca and cs_ca in pos_map:
                extra_sh = int(ev_obj.get("extra_shares") or 0)
                cash_ps = _safe_float(ev_obj.get("cash_per_share"))
                old_q = pos_map[cs_ca]["quantity"]
                new_q = old_q + max(0, extra_sh)
                adj_cost = max(0.001, pos_map[cs_ca]["avg_cost"] - max(0.0, cash_ps))
                if new_q > 0:
                    pos_map[cs_ca]["avg_cost"] = max(0.001, (adj_cost * old_q) / new_q)
                    pos_map[cs_ca]["quantity"] = new_q
        elif ev_kind in ("ca_revised", "ca_cascade"):
            cs_cd = _canon_sym(ev_obj.get("symbol"))
            delta_sh = int(ev_obj.get("delta_extra_shares") or 0)
            if cs_cd and cs_cd in pos_map and delta_sh != 0:
                old_q = pos_map[cs_cd]["quantity"]
                new_q = max(0, old_q + delta_sh)
                if new_q > 0:
                    pos_map[cs_cd]["avg_cost"] = max(
                        0.001, (pos_map[cs_cd]["avg_cost"] * old_q) / new_q
                    )
                    pos_map[cs_cd]["quantity"] = new_q
                else:
                    pos_map.pop(cs_cd, None)
        elif ev_kind == "trade":
            tr = ev_obj
            sym = _canon_sym(tr.get("symbol"))
            if not sym:
                continue
            side = str(tr["side"]).upper()
            qty = int(tr["quantity"])
            px = float(tr["price"])
            comm = float(tr.get("commission") or 0.0)
            if side == "BUY":
                buy_cost_total = px * qty + comm
                cur = pos_map.get(sym)
                if cur is None:
                    pos_map[sym] = {
                        "symbol": sym,
                        "quantity": qty,
                        "avg_cost": buy_cost_total / max(1, qty),
                        "last_price": px,
                        "strategy": str(tr.get("strategy") or ""),
                    }
                else:
                    tot = cur["quantity"] + qty
                    cur["avg_cost"] = (cur["avg_cost"] * cur["quantity"] + buy_cost_total) / max(1, tot)
                    cur["quantity"] = tot
                    cur["last_price"] = px
            elif side == "SELL":
                cur = pos_map.get(sym)
                if cur is not None:
                    rem = cur["quantity"] - qty
                    if rem <= 0:
                        pos_map.pop(sym, None)
                    else:
                        cur["quantity"] = rem
                        cur["last_price"] = px

    if mark_ticks:
        causal_marks = _extract_causal_close_marks_from_ticks(mark_ticks, set(pos_map.keys()))
        for c_sym, c_px in causal_marks.items():
            if c_sym in pos_map and c_px > 0:
                pos_map[c_sym]["last_price"] = c_px

    return [pos_map[k] for k in sorted(pos_map)]


def _audit_protections(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """Independent broker state that can change an exit without changing any order."""
    out: dict[str, dict[str, Any]] = {}
    for prefix in ("locked_stop_triggered", "manual_protection_basis", "manual_cost_basis"):
        by_symbol: dict[str, Any] = {}
        for row in conn.execute("SELECT key, value FROM metadata WHERE key GLOB ?", (prefix + ":*",)):
            symbol = row["key"].split(":", 1)[1]
            try:
                payload = json.loads(row["value"])
            except (ValueError, TypeError):
                payload = {"invalid_payload": True}
            if prefix == "locked_stop_triggered" and isinstance(payload, dict):
                payload.pop("reason", None)  # Human-readable label, not an exit condition.
            by_symbol[symbol] = payload
        out[prefix] = by_symbol
    return out


def _audit_intent(payload: Mapping[str, Any]) -> dict[str, Any]:
    prior = payload.get("prior_protected_intent")
    return {
        "source": str(payload.get("source") or ""),
        "opened_at": payload.get("opened_at") or None,
        "bear_sub_sleeve": payload.get("bear_sub_sleeve") or None,
        "partial_trigger_only": bool(payload.get("partial_trigger_only")),
        "max_exit_qty": int(payload.get("max_exit_qty") or 0),
        "prior_protected_intent": _audit_intent(prior) if isinstance(prior, Mapping) else None,
        "strategy": str(payload.get("strategy") or ""),
        "lot_scoped": bool(payload.get("lot_scoped")),
        "hard_stop": bool(payload.get("hard_stop")),
        "remaining_exit_qty": (
            int(payload.get("remaining_exit_qty", payload.get("max_exit_qty") or 0))
            if payload.get("lot_scoped") else None
        ),
    }


def seal_close_inputs(broker: PaperBroker, day_iso: str, captured_at: datetime) -> None:
    """Seal live trading state before any EOD sweep, next-session scan or CA revision.

    No replay output is used here. An official quote can subsequently revise the
    mark, never the quantity, entry basis, protection or dividend of the closed day.
    """
    if captured_at.date().isoformat() != day_iso or captured_at.hour < 15:
        return
    key = f"audit_close_inputs:{day_iso}"
    with broker.atomic_transaction() as conn:
        if conn.execute("SELECT 1 FROM metadata WHERE key=?", (key,)).fetchone():
            return
        if conn.execute(
            "SELECT 1 FROM metadata WHERE key IN (?, ?) LIMIT 1",
            (f"postclose_housekeeping:{day_iso}", f"postclose_eod_ledger_done:{day_iso}"),
        ).fetchone():
            return  # Never back-fill an older version's cutoff from today's live state.

        def state(prefix: str) -> dict[str, Any]:
            return {
                row["key"].split(":", 1)[1]: json.loads(row["value"])
                for row in conn.execute("SELECT key, value FROM metadata WHERE key GLOB ?", (prefix + ":*",))
            }

        positions = [dict(r) for r in conn.execute(
            "SELECT symbol, quantity, avg_cost, last_price, strategy, stop_loss, hard_stop, "
            "trend_trail_stop, target1, target2, breakeven_armed, breakeven_pending_on, "
            "target1_hit, opened_at, bear_sub_sleeve, dragon_sub_engine, dragon_touched_lu_day, "
            "dragon_unreseal_since FROM positions ORDER BY symbol"
        )]
        receipts = [dict(r) for r in conn.execute(
            "SELECT symbol, ex_date, pay_date, amount, status, pay_date_estimated "
            "FROM corporate_action_receivables ORDER BY symbol, ex_date"
        )]
        locks = [dict(r) for r in conn.execute(
            "SELECT symbol, ex_date, release_date, quantity, release_date_estimated "
            "FROM locked_bonus_shares ORDER BY symbol, ex_date, release_date"
        )]
        payload = {
            "captured_at": captured_at.isoformat(),
            "has_sample_settlements": True,
            "cash": float(conn.execute("SELECT cash FROM account WHERE id=1").fetchone()[0]),
            "positions": positions, "receipts": receipts, "locks": locks,
            "intents": state("pending_auto_exit_intent"),
            "lots": state("manual_reentry_lot"), "protections": _audit_protections(conn),
            # A trailing-stop order may be repriced in place by the evening scan.
            "open_orders": {str(r["id"]): dict(r) for r in conn.execute(
                "SELECT id, quantity, requested_price, trigger_price, max_chase_pct, "
                "open_sentiment_scale, stop_loss, target1, target2 FROM orders "
                "WHERE status IN ('NEW','PENDING')"
            )},
        }
        conn.execute("INSERT INTO metadata(key,value) VALUES(?,?)", (
            key, json.dumps(payload, ensure_ascii=False, allow_nan=False),
        ))


def _compare_close_samples(
    conn: sqlite3.Connection,
    *,
    day_iso: str,
    historical: bool,
    cutoff: Mapping[str, Any],
    sample: Mapping[str, Any] | None,
    eod_snap: sqlite3.Row | None,
    close_snap: sqlite3.Row | None,
    sweep: float,
    contradictions: list[dict[str, Any]],
) -> None:
    """Check cutoff cash, sampled EOD and today's account on their respective time bases."""
    def compare(field: str, observed: float, expected: float) -> None:
        if not math.isfinite(observed) or not math.isfinite(expected) or abs(observed - expected) > 0.05:
            contradictions.append({
                "kind": field, "observed": round(observed, 4), "expected": round(expected, 4),
            })

    cutoff_cash = float(cutoff["cash"])
    cutoff_settled = sum(
        float(item["amount"]) for item in cutoff["receipts"] if item["status"] == "SETTLED"
    )
    # The change in total settled credits is signed. A deletion/reissue under the
    # same ex-date therefore reverses exactly the original credit, once.
    if not historical:
        current = conn.execute(
            "SELECT cash, (SELECT COALESCE(SUM(amount),0) FROM corporate_action_receivables "
            "WHERE status='SETTLED') AS settled FROM account WHERE id=1"
        ).fetchone()
        compare("account_cash", float(current["cash"]),
                cutoff_cash + sweep + float(current["settled"]) - cutoff_settled)
    if sweep and close_snap is not None:
        # A receipt can settle, be revoked or be rescheduled between the trading
        # cutoff and this sample. Neither the latest ledger nor EOD is its basis.
        settled_row = conn.execute(
            "SELECT value FROM metadata WHERE key=?", (f"snap_ca_settled:{int(close_snap['id'])}",)
        ).fetchone()
        if settled_row is None and cutoff.get("has_sample_settlements"):
            contradictions.append({"kind": "missing_pre_sweep_sample_basis", "day": day_iso})
        else:
            # Older cutoffs had no per-sample receipt history. Keep the original check.
            settled = float(settled_row[0]) if settled_row is not None else cutoff_settled
            compare("pre_sweep_cash", float(close_snap["cash"]), cutoff_cash + settled - cutoff_settled)
    elif sweep and cutoff.get("has_sample_settlements"):
        contradictions.append({"kind": "missing_pre_sweep_sample_basis", "day": day_iso})
    if not sample or eod_snap is None or int(eod_snap["id"]) != int(sample["id"]):
        contradictions.append({"kind": "missing_eod_sample_basis", "day": day_iso})
        return
    snapshot_mv = float(eod_snap["market_value"])
    snapshot_cash = float(eod_snap["cash"])
    compare("eod_cash", snapshot_cash, cutoff_cash + sweep + float(sample["settled"]) - cutoff_settled)
    compare("eod_market_value", snapshot_mv,
            sum(int(qty) * float(px) for qty, px in sample["marks"].values()))
    compare("eod_equity", float(eod_snap["equity"]), snapshot_cash + snapshot_mv + float(sample["pending"]))


def _load_day_trades_and_summary(
    db_path: Path,
    day_iso: str,
    *,
    ticks: Sequence[dict[str, Any]] | None = None,
    pre_open_db: Path | None = None,
    is_replay_db: bool = False,
) -> dict[str, Any]:
    conn = _connect_ro(db_path)
    conn.row_factory = sqlite3.Row
    try:
        if is_replay_db:
            is_historical_day = False
            latest_db_day = day_iso
        else:
            max_snap_row = conn.execute(
                "SELECT MAX(substr(recorded_at, 1, 10)) AS max_day FROM equity_snapshots"
            ).fetchone()
            max_trade_row = conn.execute(
                "SELECT MAX(substr(traded_at, 1, 10)) AS max_day FROM trades"
            ).fetchone()
            pos_max_day = ""
            try:
                p_cols_h = {str(r["name"]) for r in conn.execute("PRAGMA table_info(positions)").fetchall()}
                p_expr = "COALESCE(price_marked_at, updated_at)" if "price_marked_at" in p_cols_h else "updated_at"
                max_pos_row = conn.execute(
                    f"SELECT MAX(substr({p_expr}, 1, 10)) AS max_day FROM positions"
                ).fetchone()
                pos_max_day = str((max_pos_row["max_day"] if max_pos_row else "") or "")
            except sqlite3.OperationalError:
                pos_max_day = ""
            ca_max_day = ""
            try:
                max_ca_row = conn.execute(
                    "SELECT MAX(d) AS max_day FROM ("
                    "SELECT substr(ex_date, 1, 10) AS d FROM corporate_action_receivables "
                    "UNION ALL "
                    "SELECT substr(settled_at, 1, 10) AS d FROM corporate_action_receivables "
                    "WHERE settled_at IS NOT NULL"
                    ")"
                ).fetchone()
                ca_max_day = str((max_ca_row["max_day"] if max_ca_row else "") or "")
            except sqlite3.OperationalError:
                ca_max_day = ""
            bonus_max_day = ""
            try:
                max_bonus_row = conn.execute(
                    "SELECT MAX(substr(ex_date, 1, 10)) AS max_day FROM locked_bonus_shares"
                ).fetchone()
                bonus_max_day = str((max_bonus_row["max_day"] if max_bonus_row else "") or "")
            except sqlite3.OperationalError:
                bonus_max_day = ""
            hold_snap_max_day = ""
            try:
                max_hsnap_row = conn.execute(
                    "SELECT MAX(substr(snap_date, 1, 10)) AS max_day FROM daily_holding_snapshots"
                ).fetchone()
                hold_snap_max_day = str((max_hsnap_row["max_day"] if max_hsnap_row else "") or "")
            except sqlite3.OperationalError:
                hold_snap_max_day = ""
            latest_db_day = max(
                str((max_snap_row["max_day"] if max_snap_row else "") or ""),
                str((max_trade_row["max_day"] if max_trade_row else "") or ""),
                pos_max_day,
                ca_max_day,
                bonus_max_day,
                hold_snap_max_day,
            )
            is_historical_day = bool(latest_db_day and day_iso < latest_db_day)

        last_tick_dt: datetime | None = None
        close_cap_dt = datetime.fromisoformat(f"{day_iso}T14:59:59")
        if ticks:
            for t in reversed(ticks):
                if t.get("close_mark_only") and not t.get("matching_open"):
                    # R6-C2: A post-close rollover tick (`close_mark_only=True`) that flushed
                    # pre-close CA diffs or order transitions advances `last_tick_dt` up to at most
                    # `14:59:59` so pre-close CA order cancellations are included without stretching
                    # past C4-2's `>= 15:00:00` external-action drop cutoff.
                    has_rollover_mutations = bool(
                        t.get("corporate_actions_applied")
                        or t.get("corporate_actions_revised")
                        or t.get("corporate_actions_settled")
                        or t.get("ca_metadata_transitions")
                        or t.get("cascaded_share_deltas")
                        or t.get("order_transitions")
                        or t.get("new_trades")
                        or isinstance(t.get("f8_snapshot"), Mapping)
                    )
                    if has_rollover_mutations:
                        ro_candidates: list[datetime] = []
                        st_dt = _parse_naive_dt(t.get("start_now"))
                        if st_dt is not None and st_dt.date().isoformat() == day_iso and st_dt.hour < 15:
                            ro_candidates.append(st_dt)
                        f8_ro_t = t.get("f8_snapshot")
                        if isinstance(f8_ro_t, Mapping):
                            d_f8 = _parse_naive_dt(f8_ro_t.get("evaluated_at"))
                            if d_f8 is not None and d_f8.date().isoformat() == day_iso and d_f8.hour < 15:
                                ro_candidates.append(d_f8)
                        for ev_a in t.get("corporate_actions_applied") or ():
                            if isinstance(ev_a, Mapping):
                                d_a = _parse_naive_dt(ev_a.get("applied_at"))
                                if d_a is not None and d_a.date().isoformat() == day_iso and d_a.hour < 15:
                                    ro_candidates.append(d_a)
                        for ev_r in t.get("corporate_actions_revised") or ():
                            if isinstance(ev_r, Mapping):
                                d_r = _parse_naive_dt(ev_r.get("revised_at") or ev_r.get("detected_at"))
                                if d_r is not None and d_r.date().isoformat() == day_iso and d_r.hour < 15:
                                    ro_candidates.append(d_r)
                        for ev_s in t.get("corporate_actions_settled") or ():
                            if isinstance(ev_s, Mapping):
                                d_s = _parse_naive_dt(ev_s.get("settled_at"))
                                if d_s is not None and d_s.date().isoformat() == day_iso and d_s.hour < 15:
                                    ro_candidates.append(d_s)
                        for tr_ro in t.get("new_trades") or ():
                            if isinstance(tr_ro, Mapping):
                                d_tr = _parse_naive_dt(tr_ro.get("traded_at"))
                                if d_tr is not None and d_tr.date().isoformat() == day_iso and d_tr.hour < 15:
                                    ro_candidates.append(d_tr)
                        if ro_candidates:
                            ro_max = min(max(ro_candidates), close_cap_dt)
                            if last_tick_dt is None or ro_max > last_tick_dt:
                                last_tick_dt = ro_max
                    continue
                dt = _parse_naive_dt(t.get("post_now"))
                if dt is not None and dt.date().isoformat() >= day_iso:
                    # R32-A7 + R10-C6: Take MAX across all non-close-mark ticks >= day_iso
                    # (clamped to <= day_iso 14:59:59) so out-of-order flushes cannot shrink cutoff
                    # AND cross-midnight D+1 ticks still clamp cleanly to 14:59:59!
                    clamped_dt = min(dt, close_cap_dt)
                    if last_tick_dt is None or clamped_dt > last_tick_dt:
                        last_tick_dt = clamped_dt
        # Point-in-time cutoff aligning live DB against intraday tick replay (avoids post-close scan orders/cash-sweep drift).
        # R6-C3 + R8-C3 + R10-C6: Always clamp intraday cutoffs to `<= day_iso 14:59:59` (even if a legacy
        # or cross-midnight tick carried `>= 15:00` or `D+1`) so `order_cutoff_iso` NEVER exceeds `14:59:59`!
        if last_tick_dt is not None:
            order_cutoff_dt = min(last_tick_dt + timedelta(seconds=2), close_cap_dt)
            order_cutoff_iso = order_cutoff_dt.isoformat(timespec="seconds")
        else:
            order_cutoff_iso = f"{day_iso}T23:59:59"

        sweep_row = conn.execute(
            "SELECT created_at FROM events WHERE category='CASH_SWEEP' "
            "AND substr(created_at, 1, 10) = ? "
            "AND REPLACE(substr(created_at, 1, 19), ' ', 'T') >= ? "
            "ORDER BY id ASC LIMIT 1",
            (day_iso, f"{day_iso}T15:00:00"),
        ).fetchone()
        sweep_cutoff_iso = _norm_ts(sweep_row["created_at"]) if sweep_row and sweep_row["created_at"] else None

        eod_snap = conn.execute(
            "SELECT id, cash, market_value, equity, recorded_at FROM equity_snapshots "
            "WHERE substr(recorded_at, 1, 10) = ? ORDER BY id DESC LIMIT 1",
            (day_iso,),
        ).fetchone()
        close_snap = None
        if sweep_cutoff_iso is not None:
            sweep_snap_row = conn.execute(
                "SELECT id FROM equity_snapshots "
                "WHERE substr(recorded_at, 1, 10) = ? "
                "AND REPLACE(substr(recorded_at, 1, 19), ' ', 'T') >= ? "
                "ORDER BY id ASC LIMIT 1",
                (day_iso, sweep_cutoff_iso),
            ).fetchone()
            sweep_snap_id = int(sweep_snap_row["id"]) if sweep_snap_row else None
            if sweep_snap_id is not None:
                close_snap = conn.execute(
                    "SELECT id, cash, market_value, equity, recorded_at FROM equity_snapshots "
                    "WHERE substr(recorded_at, 1, 10) = ? AND id < ? "
                    "AND REPLACE(substr(recorded_at, 1, 19), ' ', 'T') < ? "
                    "ORDER BY id DESC LIMIT 1",
                    (day_iso, sweep_snap_id, sweep_cutoff_iso),
                ).fetchone()
            else:
                close_snap = conn.execute(
                    "SELECT id, cash, market_value, equity, recorded_at FROM equity_snapshots "
                    "WHERE substr(recorded_at, 1, 10) = ? "
                    "AND REPLACE(substr(recorded_at, 1, 19), ' ', 'T') < ? "
                    "ORDER BY id DESC LIMIT 1",
                    (day_iso, sweep_cutoff_iso),
                ).fetchone()
        if close_snap is None and last_tick_dt is not None:
            close_snap = conn.execute(
                "SELECT id, cash, market_value, equity, recorded_at FROM equity_snapshots "
                "WHERE substr(recorded_at, 1, 10) = ? "
                "AND REPLACE(substr(recorded_at, 1, 19), ' ', 'T') <= ? "
                "ORDER BY id DESC LIMIT 1",
                (day_iso, order_cutoff_iso),
            ).fetchone()

        trade_cols = {
            str(r["name"])
            for r in conn.execute("PRAGMA table_info(trades)").fetchall()
        }
        has_order_id = "order_id" in trade_cols
        has_realized_pnl = "realized_pnl" in trade_cols
        tr_sel = (
            "id, symbol, side, quantity, price, commission, stamp_duty, traded_at, strategy, reason"
            + (", order_id" if has_order_id else "")
            + (", realized_pnl" if has_realized_pnl else "")
        )
        trades = [
            {
                "id": int(r["id"]),
                "symbol": str(r["symbol"]),
                "side": str(r["side"]),
                "quantity": int(r["quantity"]),
                "price": round(float(r["price"]), 4),
                "commission": round(float(r["commission"]), 4),
                "stamp_duty": round(float(r["stamp_duty"]), 4),
                "traded_at": str(r["traded_at"] or ""),
                "strategy": str(r["strategy"] or ""),
                "reason": str(r["reason"] or ""),
                **(
                    {"order_id": (int(r["order_id"]) if r["order_id"] is not None else None)}
                    if has_order_id
                    else {}
                ),
                **(
                    {"realized_pnl": round(float(r["realized_pnl"] or 0.0), 4)}
                    if has_realized_pnl
                    else {}
                ),
            }
            for r in conn.execute(
                f"SELECT {tr_sel} FROM trades WHERE substr(traded_at, 1, 10) = ? ORDER BY id",
                (day_iso,),
            ).fetchall()
        ]

        sealed = sample = None
        if not is_replay_db:
            saved = dict(conn.execute(
                "SELECT key, value FROM metadata WHERE key IN (?, ?)",
                (f"audit_close_inputs:{day_iso}", f"audit_eod_inputs:{day_iso}"),
            ))
            saved_close = saved.get(f"audit_close_inputs:{day_iso}")
            if saved_close:
                sealed = json.loads(saved_close)
                sample = json.loads(saved.get(f"audit_eod_inputs:{day_iso}", "null"))
        post_close_cash_sweep = 0.0
        unexplained_post_close_cash_delta = 0.0
        eod_cash: float | None = None
        eod_equity: float | None = None
        receivable = 0.0
        if not is_historical_day:
            try:
                receivable = float(
                    conn.execute(
                        "SELECT COALESCE(SUM(amount), 0) FROM corporate_action_receivables WHERE status='PENDING'"
                    ).fetchone()[0]
                    or 0.0
                )
            except sqlite3.OperationalError:
                receivable = 0.0

        if close_snap is not None and (is_historical_day or sweep_cutoff_iso is not None):
            cash = float(close_snap["cash"])
            mv = float(close_snap["market_value"])
            equity = float(close_snap["equity"])
            balance_source = f"equity_snapshots_close:{close_snap['recorded_at']}"
            if eod_snap is not None:
                eod_cash = float(eod_snap["cash"])
                eod_equity = float(eod_snap["equity"])
                observed_post_delta = round(eod_cash - cash, 2)
                # Attribute post-close cash changes strictly to verified CASH_SWEEP events and
                # settled post-close dividends rather than silently naming arbitrary cash deltas "sweep"!
                import re as _re_audit
                cs_rec = _norm_ts(close_snap["recorded_at"])
                es_rec = _norm_ts(eod_snap["recorded_at"])
                es_dt = _parse_naive_dt(es_rec)
                es_upper = (
                    (es_dt + timedelta(seconds=2)).isoformat(timespec="seconds")
                    if es_dt is not None
                    else es_rec
                )
                accounted_sweep = 0.0
                for sw_ev in conn.execute(
                    "SELECT created_at, message FROM events WHERE category='CASH_SWEEP' "
                    "AND substr(created_at,1,10)=?",
                    (day_iso,),
                ).fetchall():
                    ev_ts = _norm_ts(sw_ev["created_at"])
                    if not (cs_rec < ev_ts <= es_upper):
                        continue
                    # N06: Account for BOTH initial "计提" accruals AND same-day "补正 ... 差额" true-ups!
                    m_sw = _re_audit.search(
                        r"(?:计提|差额)\s*([+-]?)[¥￥]?([+-]?[\d,]+(?:\.\d+)?)",
                        str(sw_ev["message"] or ""),
                    )
                    if m_sw:
                        s_sgn = -1.0 if (m_sw.group(1) == "-" or m_sw.group(2).startswith("-")) else 1.0
                        num_str = m_sw.group(2).replace(",", "")
                        accounted_sweep += s_sgn * abs(float(num_str))
                accounted_ca_cash = 0.0
                try:
                    for ca_r in conn.execute(
                        "SELECT amount, settled_at FROM corporate_action_receivables "
                        "WHERE status='SETTLED' AND substr(settled_at,1,10)=?",
                        (day_iso,),
                    ).fetchall():
                        st_ts = _norm_ts(ca_r["settled_at"])
                        if cs_rec < st_ts <= es_upper:
                            accounted_ca_cash += float(ca_r["amount"] or 0.0)
                except sqlite3.OperationalError:
                    pass
                post_close_cash_sweep = round(accounted_sweep, 2)
                unexplained_post_close_cash_delta = round(
                    observed_post_delta - accounted_sweep - accounted_ca_cash, 2
                )
                # R25-D1: Align pre-sweep `close_snap` MV/equity to `eod_snap` whenever `eod_snap`
                # reflects official >=15:00 closing marks AND either `close_snap` was pre-15:00 OR
                # a post-sweep secondary close-price update (e.g. 15:06 settlement or 15:30 close
                # recovery) changed `eod_snap.market_value` relative to `close_snap.market_value`
                # (`CASH_SWEEP` mutates cash only, never market_value!).
                cs_hms = cs_rec[11:19]
                es_hms = es_rec[11:19]
                eod_mv_val = float(eod_snap["market_value"])
                if es_hms >= "15:00:00" and (
                    cs_hms < "15:00:00" or abs(eod_mv_val - mv) > 1e-4
                ):
                    mv = eod_mv_val
                    # Settling a pending dividend receivable is equity-neutral (cash += D, receivable -= D),
                    # so subtract only non-settlement post-close cash changes from `eod_equity`.
                    equity = round(eod_equity - (observed_post_delta - accounted_ca_cash), 2)
                    balance_source = f"equity_snapshots_close_postmark:{eod_snap['recorded_at']}"
        elif is_historical_day and eod_snap is not None:
            cash = float(eod_snap["cash"])
            mv = float(eod_snap["market_value"])
            equity = float(eod_snap["equity"])
            eod_cash = cash
            eod_equity = equity
            balance_source = f"equity_snapshots:{eod_snap['recorded_at']}"
        elif is_historical_day and ticks:
            last_post = next(
                (t.get("post_state") for t in reversed(ticks) if isinstance(t.get("post_state"), dict)),
                None,
            )
            if last_post is not None:
                cash = _safe_float(last_post.get("cash"))
                mv = _safe_float(last_post.get("etf_mv")) + _safe_float(last_post.get("stock_mv"))
                equity = _safe_float(last_post.get("equity"), cash + mv)
                balance_source = "ticks_post_state"
            else:
                acct = conn.execute("SELECT cash, initial_cash FROM account WHERE id=1").fetchone()
                cash = float(acct["cash"]) if acct else 0.0
                mv = sum(
                    float(r["quantity"]) * float(r["last_price"] or r["avg_cost"] or 0.0)
                    for r in conn.execute("SELECT quantity, avg_cost, last_price FROM positions").fetchall()
                )
                equity = cash + mv
                balance_source = "current_account_fallback"
        else:
            acct = conn.execute("SELECT cash, initial_cash FROM account WHERE id=1").fetchone()
            cash = float(acct["cash"]) if acct else 0.0
            live_pos = [
                dict(r)
                for r in conn.execute(
                    "SELECT symbol, quantity, avg_cost, last_price, strategy FROM positions ORDER BY symbol"
                ).fetchall()
            ]
            mv = sum(float(r["quantity"]) * float(r["last_price"] or r["avg_cost"] or 0.0) for r in live_pos)
            equity = cash + receivable + mv
            eod_cash = cash
            eod_equity = equity
            balance_source = "live_account"

        # Point-in-time positions: direct table on current day, else daily_holding_snapshots or pre_open+trades.
        if not is_historical_day:
            pos_cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(positions)").fetchall()
            }
            sel_cols = ["symbol", "quantity", "avg_cost", "last_price", "strategy"]
            for extra_c in (
                "stop_loss",
                "hard_stop",
                "trend_trail_stop",
                "target1",
                "target2",
                "breakeven_armed",
                "breakeven_pending_on",
                "target1_hit",
                "opened_at",
                "bear_sub_sleeve",
                "dragon_sub_engine",
                "dragon_touched_lu_day",
                "dragon_unreseal_since",
            ):
                if extra_c in pos_cols:
                    sel_cols.append(extra_c)
            pos_rows = [
                dict(r)
                for r in conn.execute(
                    f"SELECT {', '.join(sel_cols)} FROM positions ORDER BY symbol"
                ).fetchall()
            ]
        else:
            # Only trust a historical holding snapshot when an official CLOSE snapshot exists for `day_iso`
            # (never load a stale `preopen` snapshot that misses intraday buys/sells!).
            # R14-C3: Track `close_snap_loaded` explicitly so a legitimately flat close (`pos_rows == []`)
            # does NOT fall through into `_reconstruct_positions_from_pre_open`!
            pos_rows = []
            close_snap_loaded = False
            has_close_snap = (
                conn.execute(
                    "SELECT 1 FROM metadata WHERE key = ?",
                    (f"holding_snapshot_meta:{day_iso}:close",),
                ).fetchone()
                is not None
            )
            if has_close_snap:
                try:
                    snap_cols = {
                        str(r["name"])
                        for r in conn.execute("PRAGMA table_info(daily_holding_snapshots)").fetchall()
                    }
                    sel_s = ["symbol", "quantity", "avg_cost", "strategy"]
                    for opt_c in ("last_price", "stop_loss", "hard_stop", "trend_trail_stop", "target1", "target2"):
                        if opt_c in snap_cols:
                            sel_s.append(opt_c)
                    snap_pos = conn.execute(
                        f"SELECT {', '.join(sel_s)} "
                        "FROM daily_holding_snapshots "
                        "WHERE snap_date = ? AND COALESCE(snapshot_phase, 'close') = 'close' "
                        "ORDER BY symbol",
                        (day_iso,),
                    ).fetchall()
                    missing_lp_syms = {
                        _canon_sym(r["symbol"])
                        for r in snap_pos
                        if ("last_price" not in snap_cols or r["last_price"] is None) and _canon_sym(r["symbol"])
                    }
                    fallback_tick_marks = (
                        _extract_causal_close_marks_from_ticks(ticks or (), missing_lp_syms)
                        if missing_lp_syms and ticks
                        else {}
                    )
                    for r in snap_pos:
                        r_sym = str(r["symbol"])
                        r_lp = (
                            float(r["last_price"])
                            if ("last_price" in snap_cols and r["last_price"] is not None)
                            else float(fallback_tick_marks.get(_canon_sym(r_sym)) or r["avg_cost"] or 0.0)
                        )
                        item_p: dict[str, Any] = {
                            "symbol": r_sym,
                            "quantity": int(r["quantity"]),
                            "avg_cost": float(r["avg_cost"] or 0.0),
                            "last_price": r_lp,
                            "strategy": str(r["strategy"] or ""),
                        }
                        # Include protection stops and targets when recorded in post-migration snapshots.
                        for opt_k in ("stop_loss", "hard_stop", "trend_trail_stop", "target1", "target2"):
                            if opt_k in snap_cols and r[opt_k] is not None:
                                item_p[opt_k] = float(r[opt_k])
                        pos_rows.append(item_p)
                    close_snap_loaded = True
                except sqlite3.OperationalError:
                    pos_rows = []
            if not close_snap_loaded and pre_open_db is not None and Path(pre_open_db).exists():
                pos_rows = _reconstruct_positions_from_pre_open(Path(pre_open_db), trades, ticks)

        # Point-in-time orders: strictly exclude orders created after `order_cutoff_iso`,
        # retain orders already present in `pre_open_db`, and use `ticks` transitions / timestamps
        # to reconstruct exact status as of `order_cutoff_iso`.
        pre_open_order_ids: set[int] = set()
        if not is_replay_db and pre_open_db is not None and Path(pre_open_db).exists():
            pc = _connect_ro(pre_open_db)
            try:
                pre_open_order_ids = {int(r[0]) for r in pc.execute("SELECT id FROM orders").fetchall()}
            finally:
                pc.close()
        tick_order_status: dict[int, str] = {}
        if ticks:
            for tk in ticks:
                if any(
                    isinstance(ea, Mapping) and str(ea.get("action") or "").strip() == "reset_account"
                    for ea in (tk.get("external_actions") or ())
                ):
                    pre_open_order_ids.clear()
                    tick_order_status.clear()
                for tr in tk.get("order_transitions") or ():
                    if isinstance(tr, Mapping) and tr.get("id") is not None and tr.get("new_status"):
                        tick_order_status[int(tr["id"])] = str(tr["new_status"])

        ord_cols = {
            str(r["name"])
            for r in conn.execute("PRAGMA table_info(orders)").fetchall()
        }
        opt_ord_cols = [
            c
            for c in ("max_chase_pct", "open_sentiment_scale", "stop_loss", "target1", "target2")
            if c in ord_cols
        ]
        ord_sel = (
            "id, symbol, side, order_type, status, quantity, filled_quantity, "
            "requested_price, trigger_price, strategy, source, message, "
            "created_at, filled_at, cancelled_at, updated_at"
            + (f", {', '.join(opt_ord_cols)}" if opt_ord_cols else "")
        )
        raw_orders = conn.execute(f"SELECT {ord_sel} FROM orders ORDER BY id").fetchall()
        orders: list[dict[str, Any]] = []
        ledger_contradictions: list[dict[str, Any]] = []
        if not is_replay_db and sealed is None and abs(unexplained_post_close_cash_delta) > 0.05:
            ledger_contradictions.append(
                {
                    "kind": "unexplained_post_close_cash_delta",
                    "unexplained_delta": unexplained_post_close_cash_delta,
                    "accounted_cash_sweep": post_close_cash_sweep,
                    "eod_cash": eod_cash,
                    "pre_sweep_cash": cash,
                }
            )
        for r in raw_orders:
            oid = int(r["id"])
            if not is_replay_db:
                c_ts = _norm_ts(r["created_at"])
                if oid not in pre_open_order_ids and oid not in tick_order_status and c_ts and c_ts > order_cutoff_iso:
                    continue
            db_status = str(r["status"])
            status = db_status
            filled_qty = int(r["filled_quantity"] or 0)
            if not is_replay_db:
                if oid in tick_order_status:
                    tick_st = tick_order_status[oid]
                    if db_status != tick_st:
                        db_term_ts = (
                            _norm_ts(r["filled_at"])
                            if db_status == "FILLED"
                            else (
                                _norm_ts(r["cancelled_at"])
                                if db_status == "CANCELLED"
                                else _norm_ts(r["updated_at"])
                            )
                        )
                        is_post_cutoff_transition = bool(
                            db_term_ts
                            and db_term_ts > order_cutoff_iso
                            and tick_st in {"NEW", "PENDING"}
                        )
                        if not is_post_cutoff_transition:
                            ledger_contradictions.append(
                                {
                                    "kind": "order_status_contradiction",
                                    "order_id": oid,
                                    "symbol": str(r["symbol"]),
                                    "db_status": db_status,
                                    "tick_status": tick_st,
                                    "db_terminal_ts": db_term_ts,
                                    "order_cutoff_iso": order_cutoff_iso,
                                }
                            )
                    status = tick_st
                    if status != "FILLED":
                        filled_qty = 0
                elif status == "FILLED":
                    f_ts = _norm_ts(r["filled_at"])
                    if f_ts and f_ts > order_cutoff_iso:
                        status = "PENDING"
                        filled_qty = 0
                elif status == "CANCELLED":
                    x_ts = _norm_ts(r["cancelled_at"])
                    if x_ts and x_ts > order_cutoff_iso:
                        status = "PENDING"
                elif status == "EXPIRED":
                    u_ts = _norm_ts(r["updated_at"])
                    if u_ts and u_ts > order_cutoff_iso:
                        status = "PENDING"
            if sealed and _norm_ts(r["updated_at"]) > order_cutoff_iso:
                before = sealed.get("open_orders", {}).get(str(oid))
                if before:
                    r = {**dict(r), **before}
            ord_item: dict[str, Any] = {
                "id": oid,
                "symbol": str(r["symbol"]),
                "side": str(r["side"]),
                "order_type": str(r["order_type"] or ""),
                "status": status,
                "quantity": int(r["quantity"]),
                "filled_quantity": filled_qty,
                "requested_price": round(_safe_float(r["requested_price"]), 4),
                "trigger_price": round(_safe_float(r["trigger_price"]), 4),
                "strategy": str(r["strategy"] or ""),
                "source": str(r["source"] or ""),
                "message": str(r["message"] or ""),
                "created_at": _norm_ts(r["created_at"]),
            }
            for opt_c in opt_ord_cols:
                ord_item[opt_c] = (
                    round(float(r[opt_c]), 6) if r[opt_c] is not None else None
                )
            orders.append(ord_item)

        # R32-B3 + R37-A1 + R37-A4: Export point-in-time `locked_bonus_shares`,
        # `corporate_action_receivables`, full `manual_reentry_lots` (including stops/targets),
        # and `pending_auto_exit_intents` on non-historical days, AND rewind any post-cutoff
        # (`revised_at > order_cutoff_iso`) CA date/amount/position revisions on live DB so
        # silent drift never falsely passes AND post-close revisions never falsely diverge!
        locked_bonus_rows: list[dict[str, Any]] | None = None
        receivable_rows: list[dict[str, Any]] | None = None
        manual_lots_map: dict[str, Any] | None = None
        pending_intents_map: dict[str, Any] | None = None
        post_cutoff_settled_cash = 0.0
        post_cutoff_reversed_cash = 0.0
        live_unverifiable_reasons: list[str] = []
        rec_settled_post_cutoff_keys: set[tuple[str, str]] = set()

        def _norm_mlot_audit(raw_ml: Mapping[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
            qty_ml = int(raw_ml.get("quantity") or 0)
            if qty_ml <= 0:
                return None, []
            missing_ev: list[str] = []
            if "avg_cost" not in raw_ml:
                missing_ev.append("avg_cost")
            if "tranches" not in raw_ml:
                missing_ev.append("tranches")
            norm_tr: list[dict[str, Any]] = []
            for t_ml in (raw_ml.get("tranches") or ()):
                if not isinstance(t_ml, Mapping):
                    continue
                tq_ml = int(t_ml.get("qty") or 0)
                if tq_ml <= 0:
                    continue
                t_item: dict[str, Any] = {
                    "day": str(t_ml.get("day") or "")[:10],
                    "qty": tq_ml,
                }
                if t_ml.get("bonus_ex_date"):
                    t_item["bonus_ex_date"] = str(t_ml["bonus_ex_date"])[:10]
                norm_tr.append(t_item)
            out_ml: dict[str, Any] = {
                "quantity": qty_ml,
                "avg_cost": round(float(raw_ml.get("avg_cost") or 0.0), 6),
                "acquired_on": (str(raw_ml.get("acquired_on") or "")[:10] or None),
                "tranches": norm_tr,
                "tranche_count": len(norm_tr) if "tranches" in raw_ml else int(raw_ml.get("tranche_count") or 0),
                "stop_loss": (
                    round(float(raw_ml["stop_loss"]), 6)
                    if raw_ml.get("stop_loss") is not None
                    else None
                ),
                "initial_stop": (
                    round(float(raw_ml["initial_stop"]), 6)
                    if raw_ml.get("initial_stop") is not None
                    else None
                ),
                "target1": (
                    round(float(raw_ml["target1"]), 6)
                    if raw_ml.get("target1") is not None
                    else None
                ),
                "target2": (
                    round(float(raw_ml["target2"]), 6)
                    if raw_ml.get("target2") is not None
                    else None
                ),
                "target1_hit": int(raw_ml.get("target1_hit") or 0),
                "breakeven_armed": int(raw_ml.get("breakeven_armed") or 0),
                "stop_triggered_qty": int(raw_ml.get("stop_triggered_qty") or 0),
                "stop_triggered_at": raw_ml.get("stop_triggered_at") or None,
                "stop_triggered_price": raw_ml.get("stop_triggered_price"),
                "stop_triggered_threshold": raw_ml.get("stop_triggered_threshold"),
                "stop_triggered_ratio": raw_ml.get("stop_triggered_ratio"),
                "stopped_bonus_dates": sorted(raw_ml.get("stopped_bonus_dates") or ()),
                "protection_basis": raw_ml.get("protection_basis") or {},
            }
            return out_ml, missing_ev

        protections = {}
        if not is_historical_day and sealed is None:
            protections = _audit_protections(conn)
            locked_bonus_rows = []
            try:
                lb_cols = {
                    str(r["name"])
                    for r in conn.execute("PRAGMA table_info(locked_bonus_shares)").fetchall()
                }
                lb_sel = "symbol, ex_date, release_date, quantity" + (
                    ", release_date_estimated" if "release_date_estimated" in lb_cols else ""
                ) + (", created_at" if "created_at" in lb_cols else "")
                for r_lb in conn.execute(
                    f"SELECT {lb_sel} FROM locked_bonus_shares ORDER BY symbol, ex_date, release_date"
                ).fetchall():
                    if not is_replay_db and "created_at" in lb_cols and r_lb["created_at"]:
                        if _norm_ts(r_lb["created_at"]) > order_cutoff_iso:
                            continue
                    locked_bonus_rows.append(
                        {
                            "symbol": str(r_lb["symbol"]),
                            "ex_date": str(r_lb["ex_date"] or "")[:10],
                            "release_date": str(r_lb["release_date"] or "")[:10],
                            "quantity": int(r_lb["quantity"] or 0),
                            "release_date_estimated": (
                                int(r_lb["release_date_estimated"] or 0)
                                if "release_date_estimated" in lb_cols
                                else 0
                            ),
                        }
                    )
            except sqlite3.OperationalError:
                locked_bonus_rows = []
            receivable_rows = []
            try:
                rec_cols = {
                    str(r["name"])
                    for r in conn.execute("PRAGMA table_info(corporate_action_receivables)").fetchall()
                }
                rec_sel = "symbol, ex_date, pay_date, amount, status" + (
                    ", pay_date_estimated" if "pay_date_estimated" in rec_cols else ""
                ) + (", created_at" if "created_at" in rec_cols else "") + (
                    ", settled_at" if "settled_at" in rec_cols else ""
                )
                for r_rec in conn.execute(
                    f"SELECT {rec_sel} FROM corporate_action_receivables ORDER BY symbol, ex_date"
                ).fetchall():
                    sym_rec_s = str(r_rec["symbol"])
                    ex_rec_s = str(r_rec["ex_date"] or "")[:10]
                    st_rec = str(r_rec["status"] or "")
                    settled_post_cutoff = bool(
                        not is_replay_db
                        and st_rec == "SETTLED"
                        and "settled_at" in rec_cols
                        and r_rec["settled_at"]
                        and _norm_ts(r_rec["settled_at"]) > order_cutoff_iso
                    )
                    if settled_post_cutoff:
                        post_cutoff_settled_cash += float(r_rec["amount"] or 0.0)
                        rec_settled_post_cutoff_keys.add((sym_rec_s, ex_rec_s))
                    if not is_replay_db and "created_at" in rec_cols and r_rec["created_at"]:
                        if _norm_ts(r_rec["created_at"]) > order_cutoff_iso:
                            continue
                    if settled_post_cutoff:
                        st_rec = "PENDING"
                    receivable_rows.append(
                        {
                            "symbol": sym_rec_s,
                            "ex_date": ex_rec_s,
                            "pay_date": str(r_rec["pay_date"] or "")[:10],
                            "amount": round(float(r_rec["amount"] or 0.0), 4),
                            "status": st_rec,
                            "pay_date_estimated": (
                                int(r_rec["pay_date_estimated"] or 0)
                                if "pay_date_estimated" in rec_cols
                                else 0
                            ),
                        }
                    )
            except sqlite3.OperationalError:
                receivable_rows = []
                post_cutoff_settled_cash = 0.0
            manual_lots_map = {}
            try:
                for r_ml in conn.execute(
                    "SELECT key, value FROM metadata WHERE key LIKE 'manual_reentry_lot:%' ORDER BY key"
                ).fetchall():
                    sym_ml = str(r_ml["key"]).split(":", 1)[1]
                    try:
                        val_ml = json.loads(str(r_ml["value"] or "{}"))
                    except json.JSONDecodeError:
                        val_ml = str(r_ml["value"] or "")
                    if isinstance(val_ml, Mapping) and int(val_ml.get("quantity") or 0) > 0:
                        norm_ml, miss_ml = _norm_mlot_audit(val_ml)
                        if norm_ml is not None:
                            manual_lots_map[sym_ml] = norm_ml
                            if (not is_replay_db) and miss_ml:
                                live_unverifiable_reasons.append(
                                    f"incomplete_manual_lot_evidence:{sym_ml}({'+'.join(miss_ml)})"
                                )
            except sqlite3.OperationalError:
                manual_lots_map = {}
            pending_intents_map = {}
            try:
                for r_pi in conn.execute(
                    "SELECT key, value FROM metadata WHERE key LIKE 'pending_auto_exit_intent:%' ORDER BY key"
                ).fetchall():
                    sym_pi = str(r_pi["key"]).split(":", 1)[1]
                    try:
                        val_pi = json.loads(str(r_pi["value"] or "{}"))
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(val_pi, Mapping):
                        continue
                    if not is_replay_db:
                        pi_crt = _norm_ts(val_pi.get("created_at"))
                        if pi_crt and pi_crt > order_cutoff_iso:
                            continue
                    pending_intents_map[sym_pi] = _audit_intent(val_pi)
            except sqlite3.OperationalError:
                pending_intents_map = {}
            # R37-A4 + F19 + F20: On live DB (non-replay), collect ALL post-cutoff CA timeline
            # events (`first_apply`, `revision`, `date_revision`) and rewind them in strict
            # reverse chronological order so post-close first-time CA applies, zeroed PENDING
            # receivable deletions, and ping-pong `pay_date` settle+reversal cycles NEVER distort
            # an already-sealed cutoff snapshot!
            if not is_replay_db:
                try:
                    rec_by_key = {
                        (str(r["symbol"]), str(r["ex_date"])): r
                        for r in receivable_rows
                    }
                    lb_by_key = {
                        (str(r["symbol"]), str(r["ex_date"])): r
                        for r in locked_bonus_rows
                    }
                    pos_by_sym_rw = {str(p["symbol"]): p for p in pos_rows}
                    ca_timeline: list[tuple[datetime, int, int, str, str, str, Mapping[str, Any]]] = []
                    ev_seq = 0
                    for r_ca_rw in conn.execute(
                        "SELECT key, value FROM metadata WHERE key LIKE 'corp_action_applied:%' ORDER BY key"
                    ).fetchall():
                        try:
                            ca_obj_rw = json.loads(str(r_ca_rw["value"] or "{}"))
                        except Exception:
                            continue
                        if not isinstance(ca_obj_rw, Mapping):
                            continue
                        parts_ca_rw = str(r_ca_rw["key"]).split(":", 2)
                        sym_rw = str(ca_obj_rw.get("symbol") or (parts_ca_rw[1] if len(parts_ca_rw) >= 2 else ""))
                        ex_rw = str(ca_obj_rw.get("ex_date") or (parts_ca_rw[2] if len(parts_ca_rw) >= 3 else ""))[:10]
                        if not sym_rw or not ex_rw:
                            continue
                        app_ts_rw = _norm_ts(
                            ca_obj_rw.get("applied_recorded_at") or ca_obj_rw.get("applied_at")
                        )
                        if app_ts_rw and app_ts_rw > order_cutoff_iso:
                            ev_seq += 1
                            ca_timeline.append(
                                (
                                    _parse_naive_dt(app_ts_rw) or datetime.min,
                                    0,
                                    ev_seq,
                                    "first_apply",
                                    sym_rw,
                                    ex_rw,
                                    ca_obj_rw,
                                )
                            )
                        raw_revs = ca_obj_rw.get("revisions")
                        if isinstance(raw_revs, list):
                            for rv in raw_revs:
                                if not isinstance(rv, Mapping):
                                    continue
                                r_ts = _norm_ts(rv.get("revised_at"))
                                if r_ts and r_ts > order_cutoff_iso:
                                    ev_seq += 1
                                    ca_timeline.append(
                                        (
                                            _parse_naive_dt(r_ts) or datetime.min,
                                            1,
                                            ev_seq,
                                            "revision",
                                            sym_rw,
                                            ex_rw,
                                            rv,
                                        )
                                    )
                        raw_drevs = ca_obj_rw.get("date_revisions")
                        if isinstance(raw_drevs, list):
                            for dr in raw_drevs:
                                if not isinstance(dr, Mapping):
                                    continue
                                d_ts = _norm_ts(dr.get("revised_at"))
                                if d_ts and d_ts > order_cutoff_iso:
                                    ev_seq += 1
                                    ca_timeline.append(
                                        (
                                            _parse_naive_dt(d_ts) or datetime.min,
                                            2,
                                            ev_seq,
                                            "date_revision",
                                            sym_rw,
                                            ex_rw,
                                            dr,
                                        )
                                    )
                    ca_timeline.sort(key=lambda item: (item[0], item[1], item[2]))
                    rewound_positions = False
                    for _, _, _, ev_kind, sym_rw, ex_rw, payload in reversed(ca_timeline):
                        if ev_kind == "date_revision":
                            rec_item = rec_by_key.get((sym_rw, ex_rw))
                            if rec_item is not None and payload.get("old_pay_date"):
                                rec_item["pay_date"] = str(payload["old_pay_date"])[:10]
                                if "old_pay_date_estimated" in payload and payload["old_pay_date_estimated"] is not None:
                                    rec_item["pay_date_estimated"] = int(payload["old_pay_date_estimated"])
                                if payload.get("reversed_settlement"):
                                    s_before_dr = str(payload.get("settled_at_before_reversal") or "")
                                    settled_was_post_dr = bool(
                                        s_before_dr and _norm_ts(s_before_dr) > order_cutoff_iso
                                    )
                                    if not settled_was_post_dr:
                                        rec_item["status"] = "SETTLED"
                                        rev_a = float(payload.get("reversed_amount") or rec_item.get("amount") or 0.0)
                                        post_cutoff_reversed_cash += rev_a
                            lb_item = lb_by_key.get((sym_rw, ex_rw))
                            if lb_item is not None and payload.get("old_bonus_tradable_date"):
                                lb_item["release_date"] = str(payload["old_bonus_tradable_date"])[:10]
                                if "old_bonus_tradable_date_estimated" in payload and payload["old_bonus_tradable_date_estimated"] is not None:
                                    lb_item["release_date_estimated"] = int(payload["old_bonus_tradable_date_estimated"])
                        elif ev_kind == "revision":
                            rec_item = rec_by_key.get((sym_rw, ex_rw))
                            if rec_item is None:
                                del_rec = payload.get("deleted_receivable_snapshot")
                                if isinstance(del_rec, Mapping):
                                    del_crt = _norm_ts(del_rec.get("created_at"))
                                    if (not del_crt) or del_crt <= order_cutoff_iso:
                                        del_st_raw = str(del_rec.get("status") or "PENDING")
                                        del_set_ts = _norm_ts(del_rec.get("settled_at"))
                                        if del_st_raw == "SETTLED" and del_set_ts and del_set_ts > order_cutoff_iso:
                                            del_st_raw = "PENDING"
                                        rec_item = {
                                            "symbol": sym_rw,
                                            "ex_date": ex_rw,
                                            "pay_date": str(del_rec.get("pay_date") or "")[:10],
                                            "amount": round(float(del_rec.get("amount") or 0.0), 4),
                                            "status": del_st_raw,
                                            "pay_date_estimated": int(del_rec.get("pay_date_estimated") or 0),
                                        }
                                        rec_by_key[(sym_rw, ex_rw)] = rec_item
                            if rec_item is not None and payload.get("old_cash_credit") is not None:
                                rec_item["amount"] = round(float(payload["old_cash_credit"]), 4)
                            if payload.get("cash_was_settled_before_rev"):
                                s_before_rv = str(payload.get("settled_at_before_rev") or "")
                                rev_settled_post = bool(
                                    (sym_rw, ex_rw) in rec_settled_post_cutoff_keys
                                    or (s_before_rv and _norm_ts(s_before_rv) > order_cutoff_iso)
                                )
                                if not rev_settled_post:
                                    post_cutoff_settled_cash += float(payload.get("delta_credit") or 0.0)
                            pre_p = payload.get("pre_position_snapshot")
                            if isinstance(pre_p, Mapping):
                                if sym_rw in pos_by_sym_rw:
                                    p_dst = pos_by_sym_rw[sym_rw]
                                    for pk_rw, pv_rw in pre_p.items():
                                        if pk_rw in p_dst:
                                            p_dst[pk_rw] = pv_rw
                                    rewound_positions = True
                                elif int(pre_p.get("quantity") or 0) > 0:
                                    pos_by_sym_rw[sym_rw] = dict(pre_p, symbol=sym_rw)
                                    rewound_positions = True
                            if "pre_manual_lot_snapshot" in payload:
                                pre_ml = payload.get("pre_manual_lot_snapshot")
                                if isinstance(pre_ml, Mapping) and int(pre_ml.get("quantity") or 0) > 0:
                                    norm_pml, miss_pml = _norm_mlot_audit(pre_ml)
                                    if norm_pml is not None:
                                        manual_lots_map[sym_rw] = norm_pml
                                    if miss_pml:
                                        live_unverifiable_reasons.append(
                                            f"legacy_manual_lot_rewind_incomplete:{sym_rw}:{ex_rw}({'+'.join(miss_pml)})"
                                        )
                                elif pre_ml is None:
                                    manual_lots_map.pop(sym_rw, None)
                            if "pre_locked_bonus_snapshot" in payload:
                                pre_lb = payload.get("pre_locked_bonus_snapshot")
                                if isinstance(pre_lb, Mapping) and int(pre_lb.get("quantity") or 0) > 0:
                                    lb_by_key[(sym_rw, ex_rw)] = {
                                        "symbol": sym_rw,
                                        "ex_date": ex_rw,
                                        "release_date": str(pre_lb.get("release_date") or "")[:10],
                                        "quantity": int(pre_lb.get("quantity") or 0),
                                        "release_date_estimated": int(pre_lb.get("release_date_estimated") or 0),
                                    }
                                elif pre_lb is None:
                                    lb_by_key.pop((sym_rw, ex_rw), None)
                        elif ev_kind == "first_apply":
                            existed_pre = payload.get("existed_before_apply")
                            pre_p_fa = payload.get("pre_position_snapshot")
                            if existed_pre is False:
                                if sym_rw in pos_by_sym_rw:
                                    pos_by_sym_rw.pop(sym_rw, None)
                                    rewound_positions = True
                            elif isinstance(pre_p_fa, Mapping):
                                if sym_rw in pos_by_sym_rw:
                                    p_dst = pos_by_sym_rw[sym_rw]
                                    for pk_rw, pv_rw in pre_p_fa.items():
                                        if pk_rw in p_dst:
                                            p_dst[pk_rw] = pv_rw
                                    rewound_positions = True
                                elif int(pre_p_fa.get("quantity") or 0) > 0:
                                    pos_by_sym_rw[sym_rw] = dict(pre_p_fa, symbol=sym_rw)
                                    rewound_positions = True
                            else:
                                live_unverifiable_reasons.append(
                                    f"legacy_ca_apply_rewind_incomplete:{sym_rw}:{ex_rw}"
                                )
                            if "pre_manual_lot_snapshot" in payload:
                                pre_ml_fa = payload.get("pre_manual_lot_snapshot")
                                if isinstance(pre_ml_fa, Mapping) and int(pre_ml_fa.get("quantity") or 0) > 0:
                                    norm_pml_fa, miss_pml_fa = _norm_mlot_audit(pre_ml_fa)
                                    if norm_pml_fa is not None:
                                        manual_lots_map[sym_rw] = norm_pml_fa
                                    if miss_pml_fa:
                                        live_unverifiable_reasons.append(
                                            f"legacy_manual_lot_rewind_incomplete:{sym_rw}:{ex_rw}({'+'.join(miss_pml_fa)})"
                                        )
                                elif pre_ml_fa is None:
                                    manual_lots_map.pop(sym_rw, None)
                            rec_by_key.pop((sym_rw, ex_rw), None)
                            lb_by_key.pop((sym_rw, ex_rw), None)
                    receivable_rows = [rec_by_key[k] for k in sorted(rec_by_key)]
                    locked_bonus_rows = [lb_by_key[k] for k in sorted(lb_by_key)]
                    if rewound_positions:
                        pos_rows = [pos_by_sym_rw[s] for s in sorted(pos_by_sym_rw)]
                except sqlite3.OperationalError:
                    pass

        # R35-B3 + R36-B1 + R37-A4 + F19: Export point-in-time-filtered `dividend_receivable`
        # AND recompute `mv`, `cash`, and `equity` from rewound positions/receivables!
        exported_receivable = (
            sum(
                float(r["amount"])
                for r in receivable_rows
                if str(r.get("status") or "") == "PENDING"
            )
            if (not is_historical_day and not is_replay_db and receivable_rows is not None)
            else receivable
        )
        if sealed is None and balance_source == "live_account" and not is_historical_day and not is_replay_db:
            if eod_cash is None:
                eod_cash = cash
            if eod_equity is None:
                eod_equity = equity
            mv = sum(
                float(p["quantity"]) * float(p.get("last_price") or p.get("avg_cost") or 0.0)
                for p in pos_rows
            )
            cash = cash - post_cutoff_settled_cash + post_cutoff_reversed_cash
            equity = cash + exported_receivable + mv
        hist_manual_lots_map: dict[str, Any] | None = None
        if sealed is not None:
            # Preserve the original day state across subsequent revisions, scans
            # and D+1 activity. Only official marks are eligible for repricing.
            _compare_close_samples(
                conn, day_iso=day_iso, historical=is_historical_day, cutoff=sealed, sample=sample,
                eod_snap=eod_snap, close_snap=close_snap, sweep=post_close_cash_sweep,
                contradictions=ledger_contradictions,
            )
            pos_rows = sealed["positions"]
            for item in pos_rows:
                official = (sample or {}).get("close_prices", {}).get(item["symbol"])
                if official is not None and float(official) > 0:
                    item["last_price"] = float(official)
            locked_bonus_rows = sealed["locks"]
            receivable_rows = sealed["receipts"]
            for receipt in receivable_rows:
                receipt["amount"] = round(float(receipt["amount"]), 4)
            manual_lots_map = {}
            for sym, raw in sealed["lots"].items():
                lot, missing = _norm_mlot_audit(raw)
                if lot is not None:
                    manual_lots_map[sym] = lot
                    if missing:
                        live_unverifiable_reasons.append(
                            f"incomplete_manual_lot_evidence:{sym}({'+'.join(missing)})"
                        )
            pending_intents_map = {sym: _audit_intent(value) for sym, value in sealed["intents"].items()}
            protections = sealed["protections"]
            if eod_snap is not None:
                eod_cash, eod_equity = float(eod_snap["cash"]), float(eod_snap["equity"])
            cash = float(sealed["cash"])
            mv = sum(float(p["last_price"]) * int(p["quantity"]) for p in pos_rows)
            exported_receivable = sum(float(r["amount"]) for r in receivable_rows if r["status"] == "PENDING")
            equity = cash + mv + exported_receivable
            balance_source = f"audit_close_inputs:{sealed['captured_at']}"
        elif is_historical_day and not is_replay_db:
            # Verify Day D's `manual_reentry_lot:*` on Day D+1+ re-audits too so deleted or
            # corrupted manual-lot metadata can NEVER escape historical audit detection!
            # Legacy days without audit_close_inputs: attribute post-D changes
            # per security. An unrelated resting order never changes a manual lot.
            later_symbols = {
                str(row["symbol"]) for row in conn.execute(
                    "SELECT DISTINCT symbol FROM trades WHERE substr(traded_at,1,10)>?", (day_iso,)
                )
            }
            for ca_row in conn.execute("SELECT key, value FROM metadata WHERE key GLOB 'corp_action_applied:*'"):
                try:
                    ca_data = json.loads(ca_row["value"])
                except (TypeError, ValueError):
                    continue
                if not isinstance(ca_data, dict):
                    continue
                dates = [ca_data.get("applied_recorded_at") or ca_data.get("applied_at")]
                for revisions in ("revisions", "date_revisions"):
                    dates.extend(r.get("revised_at") for r in (ca_data.get(revisions) or ()) if isinstance(r, Mapping))
                if any(str(ts or "")[:10] > day_iso for ts in dates):
                    later_symbols.add(ca_row["key"].split(":", 2)[1])

            def _read_live_mlots_hist() -> dict[str, Any]:
                out_lm: dict[str, Any] = {}
                try:
                    for r_mlh in conn.execute(
                        "SELECT key, value FROM metadata WHERE key LIKE 'manual_reentry_lot:%' ORDER BY key"
                    ).fetchall():
                        s_mlh = str(r_mlh["key"]).split(":", 1)[1]
                        try:
                            v_mlh = json.loads(str(r_mlh["value"] or "{}"))
                        except json.JSONDecodeError:
                            continue
                        if isinstance(v_mlh, Mapping) and int(v_mlh.get("quantity") or 0) > 0:
                            n_mlh, m_mlh = _norm_mlot_audit(v_mlh)
                            if n_mlh is not None:
                                out_lm[s_mlh] = n_mlh
                                if m_mlh:
                                    live_unverifiable_reasons.append(
                                        f"incomplete_manual_lot_evidence:{s_mlh}({'+'.join(m_mlh)})"
                                    )
                except sqlite3.OperationalError:
                    pass
                return out_lm

            snap_ml_row = None
            try:
                snap_ml_row = conn.execute(
                    "SELECT value FROM metadata WHERE key=?",
                    (f"holding_snapshot_manual_lots:{day_iso}:close",),
                ).fetchone()
            except sqlite3.OperationalError:
                snap_ml_row = None
            if snap_ml_row is not None and snap_ml_row["value"]:
                try:
                    raw_sml = json.loads(str(snap_ml_row["value"]))
                except json.JSONDecodeError:
                    raw_sml = None
                if isinstance(raw_sml, Mapping):
                    parsed_sml: dict[str, Any] = {}
                    for s_k, v_k in sorted(raw_sml.items()):
                        if isinstance(v_k, Mapping) and int(v_k.get("quantity") or 0) > 0:
                            n_k, m_k = _norm_mlot_audit(v_k)
                            if n_k is not None:
                                parsed_sml[str(s_k)] = n_k
                                if m_k:
                                    live_unverifiable_reasons.append(
                                        f"incomplete_manual_lot_evidence:{s_k}({'+'.join(m_k)})"
                                    )
                    live_sml = _read_live_mlots_hist()
                    hist_manual_lots_map = dict(parsed_sml)
                    for sym in live_sml.keys() | parsed_sml.keys():
                        if sym in later_symbols:
                            continue
                        current_lot = live_sml.get(sym)
                        if current_lot is None:
                            hist_manual_lots_map.pop(sym, None)  # unexplained deletion
                            continue
                        trigger_day = str(current_lot.get("stop_triggered_at") or "")[:10]
                        if day_iso < trigger_day <= latest_db_day and sym in parsed_sml:
                            # D+1 can trigger a hard stop at the floor without
                            # generating any order, sale or CA event.
                            continue
                        hist_manual_lots_map[sym] = current_lot
            elif not later_symbols:
                live_sml = _read_live_mlots_hist()
                if not any(str(ml.get("stop_triggered_at") or "")[:10] > day_iso for ml in live_sml.values()):
                    hist_manual_lots_map = live_sml

        out: dict[str, Any] = {
            "cash": round(cash, 2),
            "dividend_receivable": round(exported_receivable, 2),
            "mv": round(mv, 2),
            "equity": round(equity, 2),
            "eod_cash": round(eod_cash if eod_cash is not None else cash, 2),
            "eod_equity": round(eod_equity if eod_equity is not None else equity, 2),
            "post_close_cash_sweep": round(post_close_cash_sweep, 2),
            "balance_source": balance_source,
            "positions": pos_rows,
            "trades": trades,
            "orders": orders,
            "ledger_contradictions": ledger_contradictions,
            **(
                {"unverifiable_reasons": live_unverifiable_reasons}
                if live_unverifiable_reasons
                else {}
            ),
            **(
                {
                    "locked_bonus_shares": locked_bonus_rows,
                    "corporate_action_receivables": receivable_rows,
                    "manual_reentry_lots": manual_lots_map,
                    "pending_auto_exit_intents": pending_intents_map,
                    **protections,
                }
                if not is_historical_day or sealed is not None
                else (
                    {"manual_reentry_lots": hist_manual_lots_map}
                    if hist_manual_lots_map is not None
                    else {}
                )
            ),
        }
        return out
    finally:
        conn.close()


def _parse_naive_dt(raw: Any) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            return dt.astimezone(timezone(timedelta(hours=8))).replace(tzinfo=None)
        return dt
    except ValueError:
        return None


def _is_verified_delayed_quote(
    sym: str,
    q: Mapping[str, Any],
    ref_post_dt: datetime | None,
) -> tuple[bool, datetime | None]:
    """L04: Strictly verify a recorded quote candidate for latency stress replay.

    Enforces ALL mandatory quote integrity & causality guards:
      - Explicit `matching_valid is True`
      - Explicit `last_trade_time` inside continuous matching session (excluding closing call auction)
      - Explicit `received_at` on same trading day with strict `t_q <= t_recv` (ZERO future slack)
        and staleness `(t_recv - t_q) <= 60.0s`
      - If `ref_post_dt` is supplied: same trading day, strict `t_q <= ref_post_dt` (ZERO future slack),
        and `(ref_post_dt - t_q) <= 60.0s`
      - Explicit positive `price`, `prev_close`, `volume`, and `amount` (rejects missing/None/<=0)
      - OHLC internal consistency (`low <= price <= high`, `low <= open <= high`, `low <= high`, no negatives)
      - Daily price-band validation for `price`, `open`, `high`, `low` relative to `prev_close`
    """
    if not isinstance(q, Mapping) or q.get("matching_valid") is not True:
        return False, None
    t_q = _parse_naive_dt(q.get("last_trade_time"))
    if t_q is None:
        return False, None
    if not order_matching_session_open(t_q) or is_stock_closing_call_auction(t_q, sym):
        return False, None
    t_recv = _parse_naive_dt(q.get("received_at"))
    if t_recv is None:
        return False, None
    if t_q.date() != t_recv.date():
        return False, None
    if t_q > t_recv:
        return False, None
    if (t_recv - t_q).total_seconds() > 60.0:
        return False, None
    if ref_post_dt is not None:
        if t_q.date() != ref_post_dt.date():
            return False, None
        if t_q > ref_post_dt:
            return False, None
        if (ref_post_dt - t_q).total_seconds() > 60.0:
            return False, None

    def _strict_pos(key: str) -> float | None:
        if key not in q:
            return None
        raw_v = q.get(key)
        if raw_v is None or isinstance(raw_v, bool):
            return None
        try:
            fv = float(raw_v)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(fv) or fv <= 0.0:
            return None
        return fv

    px = _strict_pos("price")
    prev_c = _strict_pos("prev_close")
    vol = _strict_pos("volume")
    amt = _strict_pos("amount")
    if px is None or prev_c is None or vol is None or amt is None:
        return False, None

    def _opt_nonneg(key: str) -> float | None:
        if key not in q or q.get(key) is None:
            return 0.0
        raw_v = q.get(key)
        if isinstance(raw_v, bool):
            return None
        try:
            fv = float(raw_v)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(fv) or fv < 0.0:
            return None
        return fv

    op = _opt_nonneg("open")
    hi = _opt_nonneg("high")
    lo = _opt_nonneg("low")
    if op is None or hi is None or lo is None:
        return False, None
    if hi > 0.0 and lo > 0.0 and hi + 1e-4 < lo:
        return False, None
    if hi > 0.0 and px > hi + 1e-4:
        return False, None
    if lo > 0.0 and px < lo - 1e-4:
        return False, None
    if op > 0.0 and hi > 0.0 and op > hi + 1e-4:
        return False, None
    if op > 0.0 and lo > 0.0 and op < lo - 1e-4:
        return False, None

    probe_q = RealtimeQuote(
        symbol=normalize_symbol(sym),
        name=str(q.get("name") or ""),
        price=px,
        pct_change=0.0,
        open=op,
        high=hi,
        low=lo,
        previous_close=prev_c,
        volume=vol,
        amount=amt,
        last_trade_time=str(q.get("last_trade_time") or ""),
        received_at=str(q.get("received_at") or ""),
    )
    if not _quote_fields_within_band(probe_q, t_q.date()):
        return False, None
    return True, t_q


def _build_symbol_quote_timeline(
    ticks: Sequence[dict[str, Any]],
) -> dict[str, tuple[list[datetime], list[dict[str, Any]]]]:
    """Build per-symbol sorted timeline of verified matching-valid recorded quotes for latency stress replay.

    - L04: Drops any `(sym, last_trade_time)` timestamp with conflicting prices (`abs(p1 - p2) > 1e-4`)
      deterministically regardless of row order; deduplicates identical prices to earliest causal arrival.
    - L05: Records causal visibility timestamp `_vis_ts` (`max(t_q, t_recv, t_post)`) and `_tick_idx` so
      delayed execution and T+0 ETF quote advancement NEVER look ahead into future-arriving ticks.
    """
    by_sym_ts: dict[str, dict[datetime, list[tuple[datetime, int, dict[str, Any]]]]] = {}
    for tick_idx, tick in enumerate(ticks):
        if not tick.get("matching_open"):
            continue
        t_post = _parse_naive_dt(tick.get("post_now"))
        for sym, q in (tick.get("quotes") or {}).items():
            sym_s = _broker_symbol(str(sym)) or str(sym)
            dec_dt = _parse_naive_dt(q.get("decision_at")) if isinstance(q, Mapping) else None
            ref_dt = dec_dt if dec_dt is not None else t_post
            ok, t_q = _is_verified_delayed_quote(sym_s, q, ref_dt)
            if not ok or t_q is None:
                continue
            t_recv = _parse_naive_dt(q.get("received_at")) or t_q
            vis_cands = [t_q, t_recv]
            if t_post is not None:
                vis_cands.append(t_post)
            t_vis = max(vis_cands)
            q_copy = dict(q)
            q_copy["_verified_ts"] = t_q.isoformat(timespec="seconds")
            q_copy["_verified_ts_source"] = "last_trade_time"
            q_copy["_vis_ts"] = t_vis.isoformat()
            q_copy["_tick_idx"] = tick_idx
            by_sym_ts.setdefault(sym_s, {}).setdefault(t_q, []).append((t_vis, tick_idx, q_copy))

    out: dict[str, tuple[list[datetime], list[dict[str, Any]]]] = {}
    for sym, ts_map in by_sym_ts.items():
        pairs: list[tuple[datetime, dict[str, Any]]] = []
        for t_q in sorted(ts_map.keys()):
            cands = ts_map[t_q]
            prices = [_safe_float(item[2].get("price")) for item in cands]
            if max(prices) - min(prices) > 1e-4:
                # L04: Conflicting prices at identical timestamp -> drop deterministically regardless of order.
                continue
            cands.sort(key=lambda item: (item[0], item[1]))
            pairs.append((t_q, cands[0][2]))
        if pairs:
            out[sym] = ([p[0] for p in pairs], [p[1] for p in pairs])
    return out


class _DelayedQuoteUnavailable(RuntimeError):
    """Raised during trigger-first stressed replay when no real delayed market quote exists."""


class _DelayedFillBlocked(RuntimeError):
    """Raised during trigger-first stressed replay when delayed price violates limit or limit-up/down bounds."""


def _lookup_delayed_fill_quote(
    sym: str,
    trigger_dt: datetime,
    lag_seconds: float,
    timeline: Mapping[str, tuple[list[datetime], list[dict[str, Any]]]],
    ext_bars: Mapping[str, Sequence[Mapping[str, Any]]] | None,
    *,
    max_delay_wait_seconds: float = 90.0,
    trigger_vis_dt: datetime | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Return the first REAL verified market quote in `[trigger_dt + lag, trigger_dt + lag + max_delay_wait]`.

    Enforces:
      - Same continuous sub-session (never jumps across lunch break).
      - Strictly verified `last_trade_time`, `received_at`, `volume > 0`, `amount > 0`, `prev_close > 0`, and band.
      - Causal visibility: if `trigger_vis_dt` is supplied, rejects quotes stamped BEFORE `trigger_vis_dt`
        and selects the earliest causally arriving quote `(t_vis, tick_idx, t_q)` so future ticks never
        preempt earlier-arrived fills (100% prefix invariance).
      - Never falls back to pre-trigger price: returns `(None, None)` when unavailable.
    """
    earliest = trigger_dt + timedelta(seconds=float(lag_seconds))
    latest = earliest + timedelta(seconds=float(max_delay_wait_seconds))
    sym_key = _broker_symbol(sym) or str(sym)
    entry = timeline.get(sym_key)
    if entry is None and sym != sym_key:
        entry = timeline.get(sym)
    if entry is None:
        for tk, tv in timeline.items():
            if (_broker_symbol(str(tk)) or str(tk)) == sym_key:
                entry = tv
                break
    if entry is not None:
        times, quotes = entry
        idx = bisect.bisect_left(times, earliest)
        best_choice: tuple[tuple[datetime, int, datetime], dict[str, Any]] | None = None
        while idx < len(times):
            cand_dt = times[idx]
            if cand_dt > latest:
                break
            cand_q = quotes[idx]
            ok_q, ver_dt = _is_verified_delayed_quote(sym_key, cand_q, None)
            if (
                ok_q
                and ver_dt is not None
                and earliest <= ver_dt <= latest
                and (trigger_vis_dt is None or ver_dt >= trigger_vis_dt)
                and (ver_dt.hour >= 13) == (trigger_dt.hour >= 13)
                and (ver_dt - trigger_dt).total_seconds() >= float(lag_seconds) - 1e-6
            ):
                cand_vis = (
                    _parse_naive_dt(cand_q.get("_vis_ts"))
                    or _parse_naive_dt(cand_q.get("received_at"))
                    or ver_dt
                )
                cand_tidx = (
                    int(cand_q["_tick_idx"])
                    if cand_q.get("_tick_idx") is not None
                    else idx
                )
                rank_key = (cand_vis, cand_tidx, ver_dt)
                if best_choice is None or rank_key < best_choice[0]:
                    out_q = dict(cand_q)
                    out_q["_verified_ts"] = ver_dt.isoformat(timespec="seconds")
                    out_q["_verified_ts_source"] = str(cand_q.get("_verified_ts_source") or "last_trade_time")
                    out_q["_vis_ts"] = cand_vis.isoformat()
                    best_choice = (rank_key, out_q)
            idx += 1
        if best_choice is not None:
            return best_choice[1], "recorded_tick"
    ext_sym_bars: list[Mapping[str, Any]] | None = None
    if ext_bars:
        if sym_key in ext_bars:
            ext_sym_bars = list(ext_bars[sym_key])
        elif sym in ext_bars:
            ext_sym_bars = list(ext_bars[sym])
        else:
            for ek, ev in ext_bars.items():
                if (_broker_symbol(str(ek)) or str(ek)) == sym_key:
                    ext_sym_bars = list(ev)
                    break
    if ext_sym_bars:
        # R32-B6: Compute daily price band from timeline `prev_close` when available so
        # corrupt out-of-band external 1m bars never poison delayed stress fills!
        ext_prev_c = 0.0
        ext_is_st = False
        if timeline and sym_key in timeline:
            for _q_tl in timeline[sym_key][1]:
                if isinstance(_q_tl, Mapping):
                    _pc_tl = _safe_float(_q_tl.get("prev_close"))
                    if _pc_tl > 0:
                        ext_prev_c = _pc_tl
                        ext_is_st = "ST" in "".join(str(_q_tl.get("name") or "").upper().split())
                        break
        ext_band = (
            price_band(sym_key, ext_prev_c, trigger_dt.date(), is_st=ext_is_st)
            if ext_prev_c > 0
            else None
        )
        dedup_map, _zv, _io, _cf = _validate_and_dedup_ext_1m_bars(
            ext_sym_bars, day_iso=trigger_dt.date().isoformat()
        )
        for b_dt in sorted(dedup_map.keys()):
            b = dedup_map[b_dt]
            c_px = _safe_float(b.get("close"))
            vol = _safe_float(b.get("volume"))
            if c_px <= 0 or vol <= 0:
                continue
            if ext_band is not None:
                eb_lo, eb_hi = ext_band
                if (eb_lo > 0 and c_px < eb_lo - 1e-6) or (math.isfinite(eb_hi) and c_px > eb_hi + 1e-6):
                    continue
            if (
                earliest <= b_dt <= latest
                and (trigger_vis_dt is None or b_dt >= trigger_vis_dt)
                and (b_dt.hour >= 13) == (trigger_dt.hour >= 13)
                and order_matching_session_open(b_dt)
                and not is_stock_closing_call_auction(b_dt, sym_key)
                and (b_dt - trigger_dt).total_seconds() >= float(lag_seconds) - 1e-6
            ):
                return {
                    "price": c_px,
                    "last_trade_time": b_dt.isoformat() + "+08:00",
                    "_verified_ts": b_dt.isoformat(timespec="seconds"),
                    "_verified_ts_source": "external_1m_bar",
                    "_vis_ts": b_dt.isoformat(),
                }, "external_1m_bar"
    return None, None


class _DelayedStressBroker(PaperBroker):
    """Trigger-first latency stress broker: triggers on exact `t_0` quote, fills at real `[t_0+lag, t_0+lag+wait]` quote."""

    def __init__(
        self,
        settings: PaperTradingSettings,
        *,
        lag_seconds: float,
        max_delay_wait_seconds: float,
        timeline: Mapping[str, tuple[list[datetime], list[dict[str, Any]]]],
        external_1m_bars: Mapping[str, Sequence[Mapping[str, Any]]] | None,
        run_startup_reconcile: bool = True,
    ) -> None:
        super().__init__(settings, run_startup_reconcile=run_startup_reconcile)
        self._stress_lag_seconds = float(lag_seconds)
        self._stress_max_wait = float(max_delay_wait_seconds)
        self._stress_timeline = timeline
        self._stress_ext_bars = external_1m_bars
        self._in_delayed_fill = False
        self._current_trigger_vis_dt: datetime | None = None
        self._last_delayed_vis_dt: datetime | None = None
        self._last_delayed_tick_idx: int | None = None
        self.delayed_fill_trace: list[dict[str, Any]] = []
        self.missing_delayed_fills: list[dict[str, Any]] = []
        self.delayed_blocked_fills: list[dict[str, Any]] = []
        self._missing_keys: set[tuple[str, str, str]] = set()
        self._blocked_keys: set[tuple[str, str, str, str]] = set()

    def _record_blocked(self, sym: str, side: str, trigger_dt: datetime, reason: str, **extra: Any) -> None:
        key = (sym, side, trigger_dt.isoformat(timespec="seconds"), reason)
        if key not in self._blocked_keys:
            self._blocked_keys.add(key)
            rec = {
                "symbol": sym,
                "side": side,
                "trigger_at": trigger_dt.isoformat(timespec="seconds"),
                "reason": reason,
            }
            rec.update(extra)
            self.delayed_blocked_fills.append(rec)

    def _resolve_delayed_fill(
        self,
        sym: str,
        side: str,
        reference_price: float,
        traded_at: datetime | None,
    ) -> tuple[float, datetime | None]:
        self._last_delayed_vis_dt = None
        self._last_delayed_tick_idx = None
        if traded_at is None or self._stress_lag_seconds <= 0:
            return reference_price, traded_at
        trig_naive = traded_at.replace(tzinfo=None)
        dq, src = _lookup_delayed_fill_quote(
            sym,
            trig_naive,
            self._stress_lag_seconds,
            self._stress_timeline,
            self._stress_ext_bars,
            max_delay_wait_seconds=self._stress_max_wait,
            trigger_vis_dt=self._current_trigger_vis_dt,
        )
        delayed_naive = (
            _parse_naive_dt(dq.get("_verified_ts") or dq.get("last_trade_time"))
            if isinstance(dq, Mapping)
            else None
        )
        actual_lag = (
            (delayed_naive - trig_naive).total_seconds()
            if delayed_naive is not None
            else -1.0
        )
        if (
            dq is None
            or src is None
            or delayed_naive is None
            or actual_lag < self._stress_lag_seconds - 1e-6
            or not order_matching_session_open(delayed_naive)
            or is_stock_closing_call_auction(delayed_naive, sym)
        ):
            earliest = trig_naive + timedelta(seconds=self._stress_lag_seconds)
            latest = earliest + timedelta(seconds=self._stress_max_wait)
            key = (sym, side, trig_naive.isoformat(timespec="seconds"))
            if key not in self._missing_keys:
                self._missing_keys.add(key)
                self.missing_delayed_fills.append(
                    {
                        "symbol": sym,
                        "side": side,
                        "trigger_at": trig_naive.isoformat(timespec="seconds"),
                        "trigger_price": round(float(reference_price), 4),
                        "required_window": [
                            earliest.isoformat(timespec="seconds"),
                            latest.isoformat(timespec="seconds"),
                        ],
                        "reason": "no_real_quote_within_max_delay_window",
                    }
                )
            raise _DelayedQuoteUnavailable(f"{sym} {side} 缺少延迟窗口内真实行情")
        delayed_px = _safe_float(dq.get("price"))
        self._last_delayed_vis_dt = (
            _parse_naive_dt(dq.get("_vis_ts"))
            or _parse_naive_dt(dq.get("received_at"))
            or delayed_naive
        )
        raw_tidx = dq.get("_tick_idx")
        self._last_delayed_tick_idx = int(raw_tidx) if raw_tidx is not None else None
        eff_dt = (
            delayed_naive.replace(tzinfo=traded_at.tzinfo)
            if traded_at.tzinfo is not None
            else delayed_naive
        )
        self.delayed_fill_trace.append(
            {
                "symbol": sym,
                "side": side,
                "trigger_at": trig_naive.isoformat(timespec="seconds"),
                "trigger_price": round(float(reference_price), 4),
                "fill_at": delayed_naive.isoformat(timespec="seconds"),
                "fill_market_price": round(delayed_px, 4),
                "actual_lag_seconds": round(actual_lag, 1),
                "price_source": src,
                "time_source": str(dq.get("_verified_ts_source") or "last_trade_time"),
            }
        )
        return delayed_px, eff_dt

    def _advance_t0_etf_state_in_tx(
        self,
        conn: sqlite3.Connection,
        trig_naive: datetime,
        eff_naive: datetime,
        *,
        eff_vis_dt: datetime | None = None,
        eff_tick_idx: int | None = None,
    ) -> dict[str, dict[str, Any]]:
        """L05: Advance T+0 ETF quote cache & halt markers on `conn` across `(trig_naive, eff_naive]`.

        Enforces strict causal visibility (`t_vis <= eff_vis_dt` and `etf_tick_idx <= eff_tick_idx`) so
        future-arriving ETF ticks NEVER leak backward into earlier delayed stock fills (100% prefix invariant).
        Returns pre-advance snapshots so un-liquidated ETFs can be restored cleanly after the delayed fill.
        """
        saved: dict[str, dict[str, Any]] = {}
        if eff_naive <= trig_naive:
            return saved
        vis_cutoff = eff_vis_dt if eff_vis_dt is not None else eff_naive
        if not hasattr(self, "_etf_quotes"):
            self._etf_quotes = {}
        if not hasattr(self, "_etf_quote_history"):
            self._etf_quote_history = {}
        if not hasattr(self, "_etf_halt_ts_by_symbol"):
            self._etf_halt_ts_by_symbol = {}
        if not hasattr(self, "_last_quote_time_by_symbol"):
            self._last_quote_time_by_symbol = {}

        for etf_sym, (times, quotes) in self._stress_timeline.items():
            code = _canon_sym(etf_sym)
            if not is_t0_etf_symbol(code):
                continue
            start_i = bisect.bisect_right(times, trig_naive)
            end_i = bisect.bisect_right(times, eff_naive)
            if start_i >= end_i:
                continue
            visible_indices: list[int] = []
            for i in range(start_i, end_i):
                q = quotes[i]
                q_vis = (
                    _parse_naive_dt(q.get("_vis_ts"))
                    or _parse_naive_dt(q.get("received_at"))
                    or times[i]
                )
                if q_vis > vis_cutoff:
                    continue
                q_tidx = q.get("_tick_idx")
                if eff_tick_idx is not None and q_tidx is not None and int(q_tidx) > int(eff_tick_idx):
                    continue
                visible_indices.append(i)
            if not visible_indices:
                continue
            if code not in saved:
                meta_vals: dict[str, str | None] = {}
                for mk in (
                    f"last_quote_ts:{code}",
                    f"etf_halt_ts:{code}",
                    f"etf_quote_history:{code}",
                ):
                    r_m = conn.execute("SELECT value FROM metadata WHERE key=?", (mk,)).fetchone()
                    meta_vals[mk] = str(r_m["value"]) if r_m is not None else None
                saved[code] = {
                    "etf_quote": self._etf_quotes.get(code),
                    "etf_hist": list(self._etf_quote_history.get(code, [])),
                    "halt_ts": self._etf_halt_ts_by_symbol.get(code),
                    "last_qt": self._last_quote_time_by_symbol.get(code),
                    "meta": meta_vals,
                }
            for i in visible_indices:
                qt_naive = times[i]
                q = quotes[i]
                px = _safe_float(q.get("price"))
                if px <= 0:
                    continue
                prev_c = _safe_float(q.get("prev_close"))
                open_px = _safe_float(q.get("open"))
                is_st = "ST" in "".join(str(q.get("name") or "").upper().split())
                floor, _ceil = price_band(
                    code, prev_c if prev_c > 0 else None, qt_naive.date(), is_st=is_st
                )
                eff_price = px
                is_abnormal_511010 = bool(
                    code == "511010"
                    and prev_c > 0
                    and (
                        abs(px / prev_c - 1.0) > 0.025
                        or (open_px > 0 and abs(open_px / prev_c - 1.0) > 0.025)
                    )
                )
                if is_abnormal_511010:
                    eff_price = floor
                is_floor_halt = bool(eff_price <= floor + 1e-8)
                halt_ts = self._etf_halt_ts_by_symbol.get(code)
                if (
                    not is_floor_halt
                    and halt_ts is not None
                    and halt_ts.date() == qt_naive.date()
                    and qt_naive <= halt_ts
                ):
                    continue
                qt_store = qt_naive.isoformat(timespec="seconds")
                prev_seen = self._last_quote_time_by_symbol.get(code)
                if prev_seen is None or qt_naive > prev_seen:
                    self._last_quote_time_by_symbol[code] = qt_naive
                    conn.execute(
                        "INSERT INTO metadata(key,value) VALUES(?,?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (f"last_quote_ts:{code}", qt_store),
                    )
                if is_floor_halt and (halt_ts is None or qt_naive >= halt_ts):
                    self._etf_halt_ts_by_symbol[code] = qt_naive
                    conn.execute(
                        "INSERT INTO metadata(key,value) VALUES(?,?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (f"etf_halt_ts:{code}", qt_store),
                    )
                rec_etf = (qt_naive, eff_price, floor)
                prev_latest = self._etf_quotes.get(code)
                if prev_latest is None or qt_naive >= prev_latest[0].replace(tzinfo=None):
                    self._etf_quotes[code] = rec_etf
                hist = [
                    item
                    for item in self._etf_quote_history.get(code, [])
                    if item[0].date() == qt_naive.date()
                    and item[0].replace(tzinfo=None) != qt_naive
                ]
                hist.append(rec_etf)
                hist.sort(key=lambda item: item[0].replace(tzinfo=None))
                self._etf_quote_history[code] = hist[-12:]
                self._persist_etf_quote_history(conn, code)
        return saved

    def _restore_t0_etf_state_in_tx(
        self,
        conn: sqlite3.Connection,
        saved: Mapping[str, Mapping[str, Any]],
        *,
        sold_etf_symbols: set[str],
    ) -> None:
        for code, snap in saved.items():
            if code in sold_etf_symbols:
                continue
            if snap["etf_quote"] is None:
                self._etf_quotes.pop(code, None)
            else:
                self._etf_quotes[code] = snap["etf_quote"]
            if snap["etf_hist"]:
                self._etf_quote_history[code] = list(snap["etf_hist"])
            else:
                self._etf_quote_history.pop(code, None)
            if snap["halt_ts"] is None:
                self._etf_halt_ts_by_symbol.pop(code, None)
            else:
                self._etf_halt_ts_by_symbol[code] = snap["halt_ts"]
            if snap["last_qt"] is None:
                self._last_quote_time_by_symbol.pop(code, None)
            else:
                self._last_quote_time_by_symbol[code] = snap["last_qt"]
            for mk, mv in snap["meta"].items():
                if mv is None:
                    conn.execute("DELETE FROM metadata WHERE key=?", (mk,))
                else:
                    conn.execute(
                        "INSERT INTO metadata(key,value) VALUES(?,?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (mk, mv),
                    )

    def _fill_buy(
        self,
        conn: sqlite3.Connection,
        order_id: int,
        reference_price: float,
        reason: str,
        *,
        traded_at: datetime | None = None,
        price_ceiling: float = float("inf"),
        decision_at: datetime | None = None,
        **extra_kwargs: Any,
    ) -> None:
        if self._in_delayed_fill or self._stress_lag_seconds <= 0:
            return super()._fill_buy(
                conn,
                order_id,
                reference_price,
                reason,
                traded_at=traded_at,
                price_ceiling=price_ceiling,
                decision_at=decision_at,
                **extra_kwargs,
            )
        order = conn.execute(
            "SELECT symbol, order_type, requested_price FROM orders WHERE id=?", (order_id,)
        ).fetchone()
        sym = str(order["symbol"]) if order is not None else ""
        trig_naive = (
            traded_at.astimezone(timezone(timedelta(hours=8))).replace(tzinfo=None)
            if (traded_at is not None and traded_at.tzinfo is not None)
            else (traded_at if traded_at is not None else cn_now_naive(datetime))
        )
        trace_len = len(self.delayed_fill_trace)
        prev_max_tid = int(
            conn.execute("SELECT COALESCE(MAX(id), 0) FROM trades").fetchone()[0] or 0
        )
        delayed_px, eff_dt = self._resolve_delayed_fill(sym, "BUY", reference_price, traded_at)
        # Re-enforce limit-up, price-floor, & LIMIT buy price on the delayed market price (R32-B6)!
        if math.isfinite(price_ceiling) and price_ceiling > 0 and delayed_px >= price_ceiling - 1e-6:
            del self.delayed_fill_trace[trace_len:]
            self._record_blocked(
                sym, "BUY", trig_naive, "delayed_at_limit_up",
                delayed_price=round(delayed_px, 4), price_ceiling=round(price_ceiling, 4),
            )
            raise _DelayedFillBlocked(f"{sym} 延迟报价涨停无法买入")
        buy_floor_chk = _safe_float(extra_kwargs.get("price_floor"), 0.0)
        if buy_floor_chk > 0 and delayed_px < buy_floor_chk - 1e-6:
            del self.delayed_fill_trace[trace_len:]
            self._record_blocked(
                sym, "BUY", trig_naive, "delayed_out_of_band",
                delayed_price=round(delayed_px, 4), price_floor=round(buy_floor_chk, 4),
            )
            raise _DelayedFillBlocked(f"{sym} 延迟报价 {delayed_px:.3f} 低于跌停价 {buy_floor_chk:.3f}")
        if order is not None and str(order["order_type"] or "").upper() == "LIMIT":
            lim = float(order["requested_price"] or 0.0)
            if lim > 0 and delayed_px > lim + 1e-9:
                del self.delayed_fill_trace[trace_len:]
                self._record_blocked(
                    sym, "BUY", trig_naive, "delayed_limit_not_met",
                    delayed_price=round(delayed_px, 4), limit_price=round(lim, 4),
                )
                raise _DelayedFillBlocked(f"{sym} 延迟报价 {delayed_px:.3f} 高于买入限价 {lim:.3f}")
        eff_naive = eff_dt.replace(tzinfo=None) if eff_dt is not None else trig_naive
        eff_vis_dt = self._last_delayed_vis_dt or eff_naive
        eff_tick_idx = self._last_delayed_tick_idx
        saved_etf = self._advance_t0_etf_state_in_tx(
            conn,
            trig_naive,
            eff_naive,
            eff_vis_dt=eff_vis_dt,
            eff_tick_idx=eff_tick_idx,
        )
        self._in_delayed_fill = True
        try:
            super()._fill_buy(
                conn,
                order_id,
                delayed_px,
                reason,
                traded_at=eff_dt,
                price_ceiling=price_ceiling,
                decision_at=eff_dt,
                **extra_kwargs,
            )
        except PaperTradingError as pte:
            del self.delayed_fill_trace[trace_len:]
            self._restore_t0_etf_state_in_tx(conn, saved_etf, sold_etf_symbols=set())
            pte_msg = str(pte)
            if "涨停价" in pte_msg or "跌停价" in pte_msg:
                self._record_blocked(
                    sym, "BUY", trig_naive, "delayed_out_of_band",
                    delayed_price=round(delayed_px, 4),
                )
                raise _DelayedFillBlocked(pte_msg) from pte
            raise
        except BaseException:
            del self.delayed_fill_trace[trace_len:]
            self._restore_t0_etf_state_in_tx(conn, saved_etf, sold_etf_symbols=set())
            raise
        finally:
            self._in_delayed_fill = False
        new_max_tid = int(
            conn.execute("SELECT COALESCE(MAX(id), 0) FROM trades").fetchone()[0] or 0
        )
        if new_max_tid <= prev_max_tid:
            del self.delayed_fill_trace[trace_len:]
            self._restore_t0_etf_state_in_tx(conn, saved_etf, sold_etf_symbols=set())
        else:
            sold_etfs = {
                _canon_sym(r[0])
                for r in conn.execute(
                    "SELECT symbol FROM trades WHERE id > ? AND side='SELL'",
                    (prev_max_tid,),
                ).fetchall()
                if r and _canon_sym(r[0])
            }
            self._restore_t0_etf_state_in_tx(conn, saved_etf, sold_etf_symbols=sold_etfs)

    def _sell_position(
        self,
        conn: sqlite3.Connection,
        position: sqlite3.Row,
        quantity: int,
        reference_price: float,
        reason: str,
        order_id: int | None = None,
        *,
        execution_type: str = "MARKET",
        bar_open: float | None = None,
        traded_at: datetime | None = None,
        price_floor: float = 0.0,
        **extra_kwargs: Any,
    ) -> None:
        sym = str(position["symbol"])
        if self._in_delayed_fill or self._stress_lag_seconds <= 0:
            return super()._sell_position(
                conn,
                position,
                quantity,
                reference_price,
                reason,
                order_id=order_id,
                execution_type=execution_type,
                bar_open=bar_open,
                traded_at=traded_at,
                price_floor=price_floor,
                **extra_kwargs,
            )
        trig_naive = (
            traded_at.astimezone(timezone(timedelta(hours=8))).replace(tzinfo=None)
            if (traded_at is not None and traded_at.tzinfo is not None)
            else (traded_at if traded_at is not None else cn_now_naive(datetime))
        )
        trace_len = len(self.delayed_fill_trace)
        prev_max_tid = int(
            conn.execute("SELECT COALESCE(MAX(id), 0) FROM trades").fetchone()[0] or 0
        )
        delayed_px, eff_dt = self._resolve_delayed_fill(sym, "SELL", reference_price, traded_at)
        # Re-enforce limit-down, price-ceiling, & LIMIT sell price (incl. order_id=None TP1/TP2/Dragon!) (R32-B6)
        if price_floor > 0 and delayed_px <= price_floor + 1e-6:
            del self.delayed_fill_trace[trace_len:]
            self._record_blocked(
                sym, "SELL", trig_naive, "delayed_at_limit_down",
                delayed_price=round(delayed_px, 4), price_floor=round(price_floor, 4),
            )
            raise _DelayedFillBlocked(f"{sym} 延迟报价跌停无法卖出")
        sell_ceil_chk = _safe_float(extra_kwargs.get("price_ceiling"), 0.0)
        if math.isfinite(sell_ceil_chk) and sell_ceil_chk > 0 and delayed_px > sell_ceil_chk + 1e-6:
            del self.delayed_fill_trace[trace_len:]
            self._record_blocked(
                sym, "SELL", trig_naive, "delayed_out_of_band",
                delayed_price=round(delayed_px, 4), price_ceiling=round(sell_ceil_chk, 4),
            )
            raise _DelayedFillBlocked(f"{sym} 延迟报价 {delayed_px:.3f} 高于涨停价 {sell_ceil_chk:.3f}")
        if execution_type.upper() == "LIMIT":
            lim = 0.0
            # R35-B2: Partial LIMIT SELL passes `order_id=None, skip_order_id=int(order["id"])`;
            # look up `requested_price` from `eff_oid` so valid fills >= requested_price aren't blocked!
            eff_oid = order_id if order_id is not None else extra_kwargs.get("skip_order_id")
            if eff_oid is not None:
                o_row = conn.execute("SELECT requested_price FROM orders WHERE id=?", (int(eff_oid),)).fetchone()
                if o_row is not None:
                    lim = float(o_row["requested_price"] or 0.0)
            else:
                # TP1/TP2/Dragon/Bear-Cap LIMIT exits pass order_id=None; enforce target2/target1/reference floor!
                pos_keys = set(position.keys()) if hasattr(position, "keys") else set()
                r_str = str(reason or "")
                t2_v = _safe_float(position["target2"], 0.0) if "target2" in pos_keys else 0.0
                t1_v = _safe_float(position["target1"], 0.0) if "target1" in pos_keys else 0.0
                if ("TP2" in r_str or "第二盈利目标" in r_str or "第二目标" in r_str) and t2_v > 0:
                    lim = t2_v
                elif (
                    "TP1" in r_str
                    or "第一盈利目标" in r_str
                    or "第一目标" in r_str
                    or "锁利退出" in r_str
                    or "冰点超跌" in r_str
                    or "达+6%止盈" in r_str
                ) and t1_v > 0:
                    lim = t1_v
                elif reference_price > 0:
                    lim = float(reference_price)
            if lim > 0 and delayed_px < lim - 1e-9:
                del self.delayed_fill_trace[trace_len:]
                self._record_blocked(
                    sym, "SELL", trig_naive, "delayed_limit_not_met",
                    delayed_price=round(delayed_px, 4), limit_price=round(lim, 4),
                )
                raise _DelayedFillBlocked(f"{sym} 延迟报价 {delayed_px:.3f} 低于卖出限价 {lim:.3f}")
        self._in_delayed_fill = True
        try:
            super()._sell_position(
                conn,
                position,
                quantity,
                delayed_px,
                reason,
                order_id=order_id,
                execution_type=execution_type,
                bar_open=delayed_px if bar_open is not None else None,
                traded_at=eff_dt,
                price_floor=price_floor,
                **extra_kwargs,
            )
        except PaperTradingError as pte:
            del self.delayed_fill_trace[trace_len:]
            pte_msg = str(pte)
            if "涨停价" in pte_msg or "跌停价" in pte_msg:
                self._record_blocked(
                    sym, "SELL", trig_naive, "delayed_out_of_band",
                    delayed_price=round(delayed_px, 4),
                )
                raise _DelayedFillBlocked(pte_msg) from pte
            raise
        except BaseException:
            del self.delayed_fill_trace[trace_len:]
            raise
        finally:
            self._in_delayed_fill = False
        new_max_tid = int(
            conn.execute("SELECT COALESCE(MAX(id), 0) FROM trades").fetchone()[0] or 0
        )
        if new_max_tid <= prev_max_tid:
            del self.delayed_fill_trace[trace_len:]


def _filter_ticks_for_drop(
    ticks: Sequence[dict[str, Any]],
    drop_every_n: int,
) -> list[dict[str, Any]]:
    """Apply `drop_every_n` uniformly so trigger stream and delayed lookup timeline share the exact same packet loss."""
    if drop_every_n <= 0:
        return list(ticks)
    out: list[dict[str, Any]] = []
    counter = 0
    for tick in ticks:
        if not tick.get("matching_open"):
            out.append(tick)
            continue
        quotes_map = tick.get("quotes") or {}
        ordered = list(tick.get("ordered_symbols") or quotes_map.keys())
        kept_q: dict[str, Any] = {}
        kept_ord: list[str] = []
        for sym in ordered:
            q = quotes_map.get(sym)
            if not isinstance(q, dict) or not q.get("matching_valid", True):
                continue
            counter += 1
            if counter % drop_every_n == 0:
                continue
            kept_q[sym] = q
            kept_ord.append(sym)
        t_copy = dict(tick)
        t_copy["quotes"] = kept_q
        t_copy["ordered_symbols"] = kept_ord
        out.append(t_copy)
    return out


def _count_pending_due_receivables(
    broker: PaperBroker,
    trading_day: date,
    *,
    symbol: str | None = None,
) -> list[tuple[str, str]]:
    """Return all PENDING confirmed receivables due on or before `trading_day` (optionally filtered by symbol)."""
    db_path = _broker_db_path(broker)
    if db_path is None:
        return []
    day_iso = trading_day.isoformat()
    norm_target = normalize_symbol(symbol) if symbol else None
    conn = _connect_ro(db_path)
    conn.row_factory = sqlite3.Row
    try:
        cols = {
            str(r["name"])
            for r in conn.execute("PRAGMA table_info(corporate_action_receivables)").fetchall()
        }
        if not cols:
            return []
        est_expr = "COALESCE(pay_date_estimated, 0)" if "pay_date_estimated" in cols else "0"
        rows = conn.execute(
            f"SELECT symbol, ex_date FROM corporate_action_receivables "
            f"WHERE status='PENDING' AND {est_expr} = 0 AND pay_date <= ? ORDER BY symbol, ex_date",
            (day_iso,),
        ).fetchall()
        out: list[tuple[str, str]] = []
        for r in rows:
            s_raw = str(r["symbol"] or "")
            ex_raw = str(r["ex_date"] or "")[:10]
            if norm_target is not None and normalize_symbol(s_raw) != norm_target:
                continue
            out.append((normalize_symbol(s_raw), ex_raw))
        return out
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()


def _parse_rejected_ex_ref_conflict(raw_conflict: Any) -> float | None:
    s = str(raw_conflict or "").strip()
    if "->" not in s:
        return None
    tail = s.rsplit("->", 1)[-1].strip()
    try:
        val = float(tail)
        return val if math.isfinite(val) and val > 0 else None
    except ValueError:
        return None


def _quote_ref_conflict(event: Mapping[str, Any]) -> bool:
    # Live matching and a same-terms CA retry can report the very same price,
    # in either phase of a poll. The broker's reason distinguishes them even
    # on older tapes without a separate conflicting_ex_ref_price.
    return str(event.get("ex_ref_conflict") or "").startswith(
        ("applied_ca_prev_close_conflict:", "applied_ca_buy_prev_close_conflict:")
    )


def _replay_ref_guard(
    broker: PaperBroker, event: Mapping[str, Any], symbol: str, ex_date: date,
) -> None:
    """Replay the dispute cap and quote guard without a second CA retry."""
    code = _canon_sym(symbol)
    key = f"corp_action_applied:{code}:{ex_date}"
    cap = _safe_float(event.get("max_disputed_bonus_ref"))
    quote_conflict = _quote_ref_conflict(event)
    if not quote_conflict and cap <= 0:
        return
    reason = str(event.get("ex_ref_conflict") or "")
    price = _safe_float(event.get("conflicting_ex_ref_price")) or _parse_rejected_ex_ref_conflict(reason)
    if not price and event.get("kind") == "ex_ref_reconciliation":
        price = _safe_float(event.get("ex_ref_price"))
    with broker.atomic_transaction() as conn:
        marker = json.loads(broker.get_metadata(key) or "{}")
        if not marker:
            return
        # A post-match event usually describes the quote we just replayed.
        # Do not enqueue it twice or advance the previous disputed reference.
        repeat = marker.get("ex_ref_conflict") == reason and marker.get("conflicting_ex_ref_price") == price
        changed = quote_conflict and not repeat
        if changed:
            broker._record_ex_ref_conflict(marker, reason, price)
            broker.delete_metadata(f"corp_action_checked_ok:{code}:{ex_date}")
            broker.set_metadata(f"corp_action_sync_failed:{code}:{ex_date}", reason)
            broker._enqueue_ca_retry_symbol(conn, ex_date.isoformat(), code)
        # A single recorded event may span several observations.
        if marker.get("ex_ref_conflict") and cap > _safe_float(marker.get("max_disputed_bonus_ref")):
            marker["max_disputed_bonus_ref"] = cap
            changed = True
        if changed:
            broker.set_metadata(key, json.dumps(marker, ensure_ascii=False, allow_nan=False))


def _replay_single_ca_applied(
    broker: PaperBroker,
    act: Mapping[str, Any],
    trading_day: date,
) -> None:
    if not isinstance(act, Mapping):
        return
    sym = str(act.get("symbol") or "")
    ex_raw = act.get("ex_date")
    if not sym or not ex_raw:
        return
    try:
        ex_d = date.fromisoformat(str(ex_raw)[:10])
    except ValueError:
        return
    rec_d = None
    if act.get("record_date"):
        try:
            rec_d = date.fromisoformat(str(act["record_date"])[:10])
        except ValueError:
            rec_d = None
    pay_d = None
    if act.get("pay_date") and not act.get("pay_date_estimated"):
        try:
            pay_d = date.fromisoformat(str(act["pay_date"])[:10])
        except ValueError:
            pay_d = None
    bonus_d = None
    if act.get("bonus_tradable_date") and not act.get("bonus_tradable_date_estimated"):
        try:
            bonus_d = date.fromisoformat(str(act["bonus_tradable_date"])[:10])
        except ValueError:
            bonus_d = None
    # N17 + R3-C1: Preserve `prior_close_synthesized_from_ex_ref` and `prior_close_from_order`
    # replay paths by forwarding `prior_close=None` and exact `ex_ref_price` semantics,
    # or replay the exact rejected bad `ex_ref_price` captured in `ex_ref_conflict`!
    prior_synth = bool(act.get("prior_close_synthesized_from_ex_ref"))
    prior_from_order = bool(act.get("prior_close_from_order"))
    replay_prior_close: float | None = (
        None
        if (prior_synth or prior_from_order)
        else (float(act["prior_close"]) if act.get("prior_close") else None)
    )
    replay_ex_ref: float | None = None
    quote_conflict = _quote_ref_conflict(act)
    if quote_conflict and act.get("position_stop_factor") and not act.get("ex_ref_from_exchange"):
        # The last quote may have replaced the original rejection in a
        # coalesced application. Recover the reference used for its stops.
        replay_ex_ref = round(_safe_float(act.get("prior_close")) * _safe_float(act["position_stop_factor"]), 6)
    elif act.get("ex_ref_conflict") and not quote_conflict:
        replay_ex_ref = _parse_rejected_ex_ref_conflict(act.get("ex_ref_conflict"))
    elif prior_synth:
        ex_px_s = _safe_float(act.get("ex_ref_price"))
        if ex_px_s > 0:
            replay_ex_ref = ex_px_s
    elif prior_from_order:
        if bool(act.get("ex_ref_from_exchange")):
            ex_px_o = _safe_float(act.get("ex_ref_price"))
            if ex_px_o > 0:
                replay_ex_ref = ex_px_o
    elif "ex_ref_from_exchange" in act:
        if bool(act.get("ex_ref_from_exchange")) and act.get("ex_ref_price"):
            ex_px_v = _safe_float(act.get("ex_ref_price"))
            if ex_px_v > 0:
                replay_ex_ref = ex_px_v
    elif act.get("ex_ref_price"):
        ex_px_l = _safe_float(act.get("ex_ref_price"))
        if ex_px_l > 0:
            replay_ex_ref = ex_px_l
    # C4-7: Legacy two-step C18 `already_ex` upgrade (`prior_close_synthesized_from_ex_ref=True`
    # + `prior_close_from_order=True` + `ex_ref_from_exchange=True`): replay Step 1 without `ex_ref_price`
    # followed immediately by Step 2 reconciliation with `replay_ex_ref` so the exact transition replays faithfully!
    two_step_c18_upgrade = bool(
        prior_synth
        and prior_from_order
        and bool(act.get("ex_ref_from_exchange"))
        and replay_ex_ref is not None
        and replay_ex_ref > 0
        and not act.get("ex_ref_conflict")
    )
    applied_dt = _parse_naive_dt(act.get("applied_at"))
    tok_a = replay_time.set(applied_dt) if applied_dt is not None else None
    try:
        broker.apply_corporate_action(
            sym,
            ex_date=ex_d,
            record_date=rec_d,
            pay_date=pay_d,
            bonus_tradable_date=bonus_d,
            trading_date=trading_day,
            cash_per_share=float(act.get("cash_per_share") or 0.0),
            split_per_share=float(act.get("split_per_share") or 0.0),
            prior_close=(None if two_step_c18_upgrade else replay_prior_close),
            ex_ref_price=(None if two_step_c18_upgrade else replay_ex_ref),
            description=str(act.get("description") or ""),
            source=str(act.get("source") or "audit_replay"),
        )
        if two_step_c18_upgrade and replay_ex_ref is not None and replay_ex_ref > 0:
            if hasattr(broker, "reconcile_applied_corporate_action_revision"):
                broker.reconcile_applied_corporate_action_revision(
                    sym,
                    ex_date=ex_d,
                    cash_per_share=float(act.get("cash_per_share") or 0.0),
                    split_per_share=float(act.get("split_per_share") or 0.0),
                    pay_date=pay_d,
                    record_date=rec_d,
                    bonus_tradable_date=bonus_d,
                    trading_date=trading_day,
                    description=str(act.get("description") or ""),
                    ex_ref_price=replay_ex_ref,
                )
            elif hasattr(broker, "adjust_pending_orders_for_applied_corporate_actions"):
                broker.adjust_pending_orders_for_applied_corporate_actions(
                    trading_date=ex_d,
                    symbols=[sym],
                    ex_ref_price_map={sym: replay_ex_ref},
                )
        _replay_ref_guard(broker, act, sym, ex_d)
        issue = act.get("split_revision_conflict")
        if isinstance(issue, Mapping) and issue.get("new_split") is not None:
            _replay_single_ca_revised(broker, {
                "kind": "split_revision_conflict", "symbol": sym, "ex_date": ex_d.isoformat(),
                "cash_per_share": act.get("cash_per_share"), "split_per_share": issue["new_split"],
                "reported_bonus_tradable_date": issue.get("reported_bonus_tradable_date"),
                "detected_at": issue.get("detected_at"), "revised_at": issue.get("updated_at"),
                "updated_at": issue.get("updated_at"), **_split_cash_notice(issue),
            }, trading_day)
    finally:
        if tok_a is not None:
            replay_time.reset(tok_a)


def _replay_single_ca_revised(
    broker: PaperBroker,
    rev: Mapping[str, Any],
    trading_day: date,
) -> None:
    if not isinstance(rev, Mapping):
        return
    sym = str(rev.get("symbol") or "")
    ex_raw = rev.get("ex_date")
    if not sym or not ex_raw:
        return
    rev_kind = str(rev.get("kind") or "")
    if rev_kind == "cascade_share_delta":
        return
    rec_raw = rev.get("record_date")
    pay_raw = rev.get("pay_date")
    bonus_raw = rev.get("bonus_tradable_date")
    try:
        ex_d_rev = date.fromisoformat(str(ex_raw)[:10])
        pay_d_rev = date.fromisoformat(str(pay_raw)[:10]) if pay_raw else None
        bonus_d_rev = date.fromisoformat(str(bonus_raw)[:10]) if bonus_raw else None
    except ValueError:
        return
    rec_d_rev = None
    if rec_raw:
        try:
            rec_d_rev = date.fromisoformat(str(rec_raw)[:10])
        except ValueError:
            rec_d_rev = None
    rev_dt = _parse_naive_dt(rev.get("revised_at") or rev.get("detected_at"))
    tok_r = replay_time.set(rev_dt) if rev_dt is not None else None
    try:
        if rev_kind == "ex_ref_reconciliation":
            quote_conflict = _quote_ref_conflict(rev)
            if quote_conflict and not rev.get("retry_ex_ref_price"):
                _replay_ref_guard(broker, rev, sym, ex_d_rev)
                return
            raw_ref = rev.get("retry_ex_ref_price") if quote_conflict else rev.get("ex_ref_price")
            ex_ref_val = float(raw_ref) if raw_ref else None
            if ex_ref_val and ex_ref_val > 0:
                # R25-D3: Route conflict setting/clearing `ex_ref_reconciliation` through
                # `reconcile_applied_corporate_action_revision` so replay sets/clears
                # `ex_ref_conflict` + `conflicting_ex_ref_price` AND mirrors conflict-release
                # settlement identically to live!
                use_rev_api = bool(
                    (rev.get("ex_ref_conflict") or rev.get("cleared_ex_ref_conflict"))
                    and hasattr(broker, "reconcile_applied_corporate_action_revision")
                )
                if use_rev_api:
                    eff_pay_er = None if rev.get("pay_date_estimated") else pay_d_rev
                    broker.reconcile_applied_corporate_action_revision(
                        sym,
                        ex_date=ex_d_rev,
                        trading_date=trading_day,
                        cash_per_share=float(rev.get("cash_per_share") or 0.0),
                        split_per_share=float(rev.get("split_per_share") or 0.0),
                        pay_date=eff_pay_er,
                        ex_ref_price=ex_ref_val,
                    )
                    _replay_ref_guard(broker, rev, sym, ex_d_rev)
                elif hasattr(broker, "adjust_pending_orders_for_applied_corporate_actions"):
                    broker.adjust_pending_orders_for_applied_corporate_actions(
                        trading_date=ex_d_rev,
                        symbols=[sym],
                        ex_ref_price_map={sym: ex_ref_val},
                    )
                elif hasattr(broker, "reconcile_applied_corporate_action_revision"):
                    broker.reconcile_applied_corporate_action_revision(
                        sym,
                        ex_date=ex_d_rev,
                        trading_date=trading_day,
                        cash_per_share=float(rev.get("cash_per_share") or 0.0),
                        split_per_share=float(rev.get("split_per_share") or 0.0),
                        ex_ref_price=ex_ref_val,
                    )
            return
        if rev_kind in ("split_revision_conflict", "split_revision_conflict_lock"):
            rep_b_raw = rev.get("reported_bonus_tradable_date")
            rep_b_d = None
            if rep_b_raw:
                try:
                    rep_b_d = date.fromisoformat(str(rep_b_raw)[:10])
                except ValueError:
                    rep_b_d = None
            if (
                rev.get("split_per_share") is not None
                and hasattr(broker, "reconcile_applied_corporate_action_revision")
            ):
                # Legacy events carried only the booked amount. New events also carry
                # the proposed amount and the most recent deferral, if any.
                deferred = rev.get("postponed_pay_date")
                proposed = rev.get("reported_cash_per_share", rev.get("cash_per_share"))
                broker.reconcile_applied_corporate_action_revision(
                    sym,
                    ex_date=ex_d_rev,
                    trading_date=trading_day,
                    cash_per_share=float(proposed or 0.0),
                    split_per_share=float(rev.get("split_per_share") or 0.0),
                    pay_date=date.fromisoformat(str(deferred)[:10]) if deferred else None,
                    bonus_tradable_date=rep_b_d,
                    confirm_split_revision=False,
                )
                # Several notices can collapse into one poll. A reversion to the
                # original amount alone never releases a previously disputed credit.
                if rev.get("cash_disputed") is True or rev.get("updated_at"):
                    key = f"corp_action_applied:{_canon_sym(sym)}:{ex_d_rev}"
                    marker = json.loads(broker.get_metadata(key) or "{}")
                    issue = marker.get("split_revision_conflict")
                    if isinstance(issue, dict):
                        if rev.get("cash_disputed") is True:
                            issue["cash_disputed"] = True
                        if rev.get("updated_at") and rev.get("detected_at"):
                            issue["detected_at"] = rev["detected_at"]
                            issue["updated_at"] = rev["updated_at"]
                        broker.set_metadata(key, json.dumps(marker, ensure_ascii=False, allow_nan=False))
            elif hasattr(broker, "_connect"):
                norm_s = normalize_symbol(sym)
                with broker._connect() as conn_f:
                    conn_f.execute(
                        "UPDATE locked_bonus_shares SET release_date_estimated=1 WHERE symbol=? AND ex_date=?",
                        (norm_s, ex_d_rev.isoformat()),
                    )
            return
        if (
            rev_kind == "amount_or_term_revision"
            or "cash_per_share" in rev
            or "split_per_share" in rev
        ) and hasattr(broker, "reconcile_applied_corporate_action_revision"):
            # N66: Never promote estimated pay_date/bonus_tradable_date to confirmed during replay,
            # and forward `confirm_split_revision=True` for confirmed split revisions!
            eff_pay_rev = None if rev.get("pay_date_estimated") else pay_d_rev
            eff_bonus_rev = None if rev.get("bonus_tradable_date_estimated") else bonus_d_rev
            if "ex_ref_from_exchange" in rev:
                if bool(rev.get("ex_ref_from_exchange")) and rev.get("ex_ref_price"):
                    eff_ex_ref_rev = float(rev["ex_ref_price"])
                elif rev.get("conflicting_ex_ref_price"):
                    # R25-D3: Preserve rejected conflicting `ex_ref_price` during replay so
                    # Post-R24 #3 holds disputed cash identically to live!
                    eff_ex_ref_rev = float(rev["conflicting_ex_ref_price"])
                else:
                    eff_ex_ref_rev = None
            else:
                eff_ex_ref_rev = float(rev["ex_ref_price"]) if rev.get("ex_ref_price") else None
            confirm_sp_rev = bool(
                rev.get("confirm_split_revision")
                or (
                    "old_split_per_share" in rev
                    and abs(
                        _safe_float(rev.get("split_per_share"))
                        - _safe_float(rev.get("old_split_per_share"))
                    )
                    > 1e-8
                )
            )
            broker.reconcile_applied_corporate_action_revision(
                sym,
                ex_date=ex_d_rev,
                trading_date=trading_day,
                cash_per_share=float(rev.get("cash_per_share") or 0.0),
                split_per_share=float(rev.get("split_per_share") or 0.0),
                record_date=rec_d_rev,
                pay_date=eff_pay_rev,
                bonus_tradable_date=eff_bonus_rev,
                ex_ref_price=eff_ex_ref_rev,
                description=str(rev.get("description") or ""),
                confirm_split_revision=confirm_sp_rev,
            )
        elif (pay_d_rev or bonus_d_rev) and hasattr(broker, "update_pending_corporate_action_dates"):
            try:
                broker.update_pending_corporate_action_dates(
                    sym,
                    ex_date=ex_d_rev,
                    pay_date=pay_d_rev,
                    bonus_tradable_date=bonus_d_rev,
                    trading_date=trading_day,
                )
            except TypeError:
                broker.update_pending_corporate_action_dates(
                    sym,
                    ex_date=ex_d_rev,
                    pay_date=pay_d_rev,
                    bonus_tradable_date=bonus_d_rev,
                )
    finally:
        if tok_r is not None:
            replay_time.reset(tok_r)


def _replay_single_ca_settled(
    broker: PaperBroker,
    ev: Mapping[str, Any],
    trading_day: date,
    *,
    unverifiable_notes: list[str] | None = None,
) -> None:
    if not isinstance(ev, Mapping) or not hasattr(broker, "settle_due_corporate_receivables"):
        return

    def _run_settle(
        sym_list: list[str] | None,
        verified_set: set[tuple[str, str]],
        settled_dt: datetime | None,
    ) -> None:
        if settled_dt is not None:
            tok_s = replay_time.set(settled_dt)
            try:
                broker.settle_due_corporate_receivables(
                    trading_day,
                    symbols=sym_list,
                    verified_events=verified_set,
                )
            finally:
                replay_time.reset(tok_s)
        else:
            broker.settle_due_corporate_receivables(
                trading_day,
                symbols=sym_list,
                verified_events=verified_set,
            )

    sym_raw = str(ev.get("symbol") or "").strip()
    ex_raw = str(ev.get("ex_date") or "").strip()
    s_dt = _parse_naive_dt(ev.get("settled_at"))
    if sym_raw and ex_raw:
        # N24/N45: Settle ONLY the exact recorded `(symbol, ex_date)` event!
        verified = {(normalize_symbol(sym_raw), ex_raw[:10])}
        _run_settle([sym_raw], verified, s_dt)
    else:
        # Legacy event omitting `ex_date` (or `symbol`): check for ambiguity BEFORE settling!
        due_rows = _count_pending_due_receivables(
            broker, trading_day, symbol=sym_raw or None
        )
        if len(due_rows) > 1:
            if unverifiable_notes is not None:
                tag_sym = normalize_symbol(sym_raw) if sym_raw else "*"
                unverifiable_notes.append(
                    f"ambiguous_ca_settlement:{tag_sym}:{len(due_rows)}"
                )
        elif len(due_rows) == 1:
            only_sym, only_ex = due_rows[0]
            _run_settle([only_sym], {(only_sym, only_ex)}, s_dt)


def _replay_ca_metadata_transition(broker: PaperBroker, mt: Mapping[str, Any]) -> None:
    if not isinstance(mt, Mapping):
        return
    m_key = str(mt.get("key") or "").strip()
    if not (
        m_key.startswith("upcoming_corp_actions:")
        or m_key.startswith("corp_action_sync_failed:")
        or m_key.startswith("corp_action_checked_ok:")
    ):
        return
    op = str(mt.get("op") or "").strip().lower()
    if op == "delete":
        if hasattr(broker, "delete_metadata"):
            broker.delete_metadata(m_key)
    elif op == "set" and mt.get("value") is not None:
        if hasattr(broker, "set_metadata"):
            broker.set_metadata(m_key, str(mt["value"]))


def _replay_corporate_actions_on_tick(
    broker: PaperBroker,
    tick: Mapping[str, Any],
    trading_day: date,
    *,
    unverifiable_notes: list[str] | None = None,
) -> None:
    """Replay any post-preopen-snapshot corporate action applications, date revisions, or settlements."""
    for act in tick.get("corporate_actions_applied") or ():
        _replay_single_ca_applied(broker, act, trading_day)
    for rev in tick.get("corporate_actions_revised") or ():
        _replay_single_ca_revised(broker, rev, trading_day)
    for ev in tick.get("corporate_actions_settled") or ():
        _replay_single_ca_settled(broker, ev, trading_day, unverifiable_notes=unverifiable_notes)
    for mt in tick.get("ca_metadata_transitions") or ():
        _replay_ca_metadata_transition(broker, mt)


def _parse_audit_bar(d: Mapping[str, Any]) -> Bar | None:
    if not isinstance(d, Mapping):
        return None
    bt = _parse_naive_dt(d.get("time"))
    if bt is None:
        return None
    return Bar(
        time=bt,
        open=_safe_float(d.get("open")),
        high=_safe_float(d.get("high")),
        low=_safe_float(d.get("low")),
        close=_safe_float(d.get("close")),
        volume=_safe_float(d.get("volume")),
        amount=_safe_float(d.get("amount")),
        closed=bool(d.get("closed", True)),
    )


def _parse_audit_histories(raw_hist: Any) -> dict[str, tuple[Bar, ...]]:
    out: dict[str, tuple[Bar, ...]] = {}
    if not isinstance(raw_hist, Mapping):
        return out
    for sym, raw_bars in raw_hist.items():
        if not isinstance(raw_bars, Sequence) or isinstance(raw_bars, (str, bytes)):
            continue
        parsed = tuple(
            b
            for b in (_parse_audit_bar(item) for item in raw_bars if isinstance(item, Mapping))
            if b is not None
        )
        out[str(sym)] = parsed
    return out


def _parse_audit_fetches(raw_fetches: Any) -> dict[str, FetchResult]:
    out: dict[str, FetchResult] = {}
    if not isinstance(raw_fetches, Mapping):
        return out
    for sym, item in raw_fetches.items():
        sym_s = str(sym)
        if isinstance(item, Mapping):
            raw_bars = item.get("bars") or ()
            name_s = str(item.get("name") or sym_s)
            tf_s = str(item.get("timeframe") or "1d")
            src_s = str(item.get("source") or "audit_replay")
            qual_s = str(item.get("qualified_symbol") or "")
        elif isinstance(item, Sequence) and not isinstance(item, (str, bytes)):
            raw_bars = item
            name_s = sym_s
            tf_s = "1d"
            src_s = "audit_replay"
            qual_s = ""
        else:
            continue
        parsed = tuple(
            b
            for b in (_parse_audit_bar(b_item) for b_item in raw_bars if isinstance(b_item, Mapping))
            if b is not None
        )
        out[sym_s] = FetchResult(
            symbol=sym_s,
            name=name_s,
            timeframe=tf_s,
            bars=parsed,
            source=src_s,
            qualified_symbol=qual_s,
        )
    return out


def _parse_dataclass_config(cls: type[Any], raw: Any) -> Any | None:
    if not isinstance(raw, Mapping):
        return None
    valid = {f.name for f in fields(cls)}
    kw: dict[str, Any] = {}
    for k, v in raw.items():
        if k not in valid:
            continue
        if k == "cppi_tiers" and isinstance(v, list):
            kw[k] = tuple(
                tuple(float(x) for x in pair)
                for pair in v
                if isinstance(pair, (list, tuple))
            )
        elif k.endswith("_symbols") and isinstance(v, list):
            kw[k] = tuple(str(x) for x in v)
        else:
            kw[k] = v
    try:
        return cls(**kw)
    except Exception:
        return None


def _supports_kwarg_audit(fn: Any, kwarg: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == kwarg:
            return True
    return False


def _replay_single_external_action(
    broker: PaperBroker,
    act: Mapping[str, Any],
    trading_day: date,
    *,
    unverifiable_notes: list[str] | None = None,
    extra_stock_slippage_bps: float = 0.0,
    stressed_slippage_state: dict[str, float] | None = None,
) -> None:
    if not isinstance(act, Mapping):
        return
    kind = str(act.get("action") or "").strip()
    payload = act.get("payload") if isinstance(act.get("payload"), Mapping) else {}
    occ_dt = _parse_naive_dt(act.get("occurred_at"))
    tok = replay_time.set(occ_dt) if occ_dt is not None else None
    try:
        if kind == "set_auto_enabled":
            if "enabled" in payload:
                broker.set_auto_enabled(bool(payload["enabled"]))
            elif unverifiable_notes is not None:
                unverifiable_notes.append("external_action_invalid:set_auto_enabled")
        elif kind == "cancel_order":
            raw_oid = payload.get("order_id")
            if raw_oid is None:
                if unverifiable_notes is not None:
                    unverifiable_notes.append("external_action_invalid:cancel_order")
            else:
                try:
                    broker.cancel_order(int(raw_oid))
                except (ValueError, PaperTradingError):
                    # Under minute/stressed replay an order may already be filled/cancelled before cancel time.
                    pass
        elif kind == "cancel_pending_signals":
            if hasattr(broker, "cancel_pending_signals"):
                broker.cancel_pending_signals(str(payload.get("reason") or "策略切换，撤销旧策略挂单"))
        elif kind == "update_settings":
            vals = payload.get("values")
            if isinstance(vals, Mapping) and vals and hasattr(broker, "update_settings"):
                upd_vals = dict(vals)
                updated_stressed_slip: float | None = None
                if (
                    extra_stock_slippage_bps > 0
                    and "slippage_bps" in upd_vals
                    and upd_vals["slippage_bps"] is not None
                ):
                    try:
                        updated_stressed_slip = float(upd_vals["slippage_bps"]) + float(
                            extra_stock_slippage_bps
                        )
                        upd_vals["slippage_bps"] = updated_stressed_slip
                    except (TypeError, ValueError):
                        updated_stressed_slip = None
                try:
                    broker.update_settings(upd_vals)
                    if updated_stressed_slip is not None and stressed_slippage_state is not None:
                        stressed_slippage_state["target"] = updated_stressed_slip
                except (ValueError, PaperTradingError):
                    pass
        elif kind == "revoke_stale_route_exits":
            if hasattr(broker, "revoke_stale_route_exits"):
                target_s = str(payload.get("target_strategy") or "")
                raw_al = payload.get("allowed_symbols")
                allowed_s = (
                    {str(x) for x in raw_al}
                    if isinstance(raw_al, Sequence) and not isinstance(raw_al, (str, bytes))
                    else None
                )
                broker.revoke_stale_route_exits(target_s, allowed_symbols=allowed_s)
        elif kind == "queue_strict_route_exits":
            if hasattr(broker, "queue_strict_route_exits"):
                target_s = str(payload.get("target_strategy") or "")
                raw_al = payload.get("allowed_symbols")
                allowed_s = (
                    {str(x) for x in raw_al}
                    if isinstance(raw_al, Sequence) and not isinstance(raw_al, (str, bytes))
                    else None
                )
                broker.queue_strict_route_exits(target_s, allowed_symbols=allowed_s)
        elif kind == "reconcile_startup_orders":
            if occ_dt is None or occ_dt.date() != trading_day:
                if unverifiable_notes is not None:
                    unverifiable_notes.append("external_action_invalid:reconcile_startup_orders")
                return
            broker.reconcile_startup_orders(trading_day)
        elif kind == "reconcile_unlocked_exit_intents":
            if hasattr(broker, "reconcile_unlocked_exit_intents"):
                td_raw = payload.get("trading_date")
                td_d = trading_day
                if td_raw:
                    try:
                        td_d = date.fromisoformat(str(td_raw)[:10])
                    except ValueError:
                        td_d = trading_day
                broker.reconcile_unlocked_exit_intents(td_d)
        elif kind == "submit_manual_order":
            sym = str(payload.get("symbol") or "").strip()
            side = str(payload.get("side") or "").strip()
            qty = payload.get("quantity")
            px = payload.get("price")
            if not sym or not side or qty is None or px is None:
                if unverifiable_notes is not None:
                    unverifiable_notes.append("external_action_invalid:submit_manual_order")
                return
            kwargs: dict[str, Any] = {
                "symbol": sym,
                "name": str(payload.get("name") or sym),
                "side": side,
                "quantity": int(qty),
                "price": float(px),
                "order_type": str(payload.get("order_type") or "LIMIT"),
            }
            for opt_f in (
                "current_price",
                "previous_close",
                "open_price",
                "high_price",
                "low_price",
                "volume",
                "amount",
                "vwap",
                "stop_loss",
                "target1",
                "target2",
            ):
                if payload.get(opt_f) is not None:
                    kwargs[opt_f] = float(payload[opt_f])
            # Legacy manual actions did not record a provider. Preserve that
            # absence rather than assigning rounded or exact precision to them.
            if payload.get("quote_source"):
                kwargs["quote_source"] = str(payload["quote_source"])
            for opt_dt in ("quoted_at", "submitted_at"):
                if payload.get(opt_dt):
                    parsed_dt = _parse_naive_dt(payload[opt_dt])
                    if parsed_dt is not None:
                        kwargs[opt_dt] = parsed_dt
            if payload.get("decision_at"):
                parsed_dec = _parse_naive_dt(payload["decision_at"])
                if parsed_dec is not None:
                    kwargs["decision_at"] = parsed_dec
                    if payload.get("enforce_live_decision_clock", True):
                        kwargs["enforce_live_decision_clock"] = True
                        kwargs["decision_clock"] = lambda _d=parsed_dec: _d
            if "submitted_at" not in kwargs and occ_dt is not None:
                kwargs["submitted_at"] = occ_dt
            prev_last_quote_map_m = dict(getattr(broker, "_last_quote_time_by_symbol", {}))
            has_etf_quotes_m = hasattr(broker, "_etf_quotes")
            prev_etf_quotes_m = (
                dict(getattr(broker, "_etf_quotes", {})) if has_etf_quotes_m else None
            )
            has_etf_hist_m = hasattr(broker, "_etf_quote_history")
            prev_etf_hist_m = (
                {
                    k: list(v)
                    for k, v in getattr(broker, "_etf_quote_history", {}).items()
                }
                if has_etf_hist_m
                else None
            )
            has_etf_halt_m = hasattr(broker, "_etf_halt_ts_by_symbol")
            prev_etf_halt_m = (
                dict(getattr(broker, "_etf_halt_ts_by_symbol", {}))
                if has_etf_halt_m
                else None
            )
            has_trace_m = hasattr(broker, "delayed_fill_trace")
            prev_trace_len_m = len(broker.delayed_fill_trace) if has_trace_m else None
            prev_trig_vis_m = getattr(broker, "_current_trigger_vis_dt", None)
            if isinstance(broker, _DelayedStressBroker):
                vis_cands_m: list[datetime] = []
                for cand_dt_m in (kwargs.get("quoted_at"), kwargs.get("submitted_at"), occ_dt):
                    if isinstance(cand_dt_m, datetime):
                        vis_cands_m.append(
                            cand_dt_m.astimezone(timezone(timedelta(hours=8))).replace(tzinfo=None)
                            if cand_dt_m.tzinfo is not None
                            else cand_dt_m
                        )
                broker._current_trigger_vis_dt = max(vis_cands_m) if vis_cands_m else None
            try:
                broker.submit_manual_order(**kwargs)
            except (_DelayedQuoteUnavailable, _DelayedFillBlocked, PaperTradingError):
                if hasattr(broker, "_last_quote_time_by_symbol"):
                    broker._last_quote_time_by_symbol = prev_last_quote_map_m
                if has_etf_quotes_m:
                    broker._etf_quotes = prev_etf_quotes_m
                elif hasattr(broker, "_etf_quotes"):
                    broker._etf_quotes = {}
                if has_etf_hist_m:
                    broker._etf_quote_history = prev_etf_hist_m
                elif hasattr(broker, "_etf_quote_history"):
                    broker._etf_quote_history = {}
                if has_etf_halt_m:
                    broker._etf_halt_ts_by_symbol = prev_etf_halt_m
                elif hasattr(broker, "_etf_halt_ts_by_symbol"):
                    broker._etf_halt_ts_by_symbol = {}
                if has_trace_m and prev_trace_len_m is not None:
                    del broker.delayed_fill_trace[prev_trace_len_m:]
            finally:
                if isinstance(broker, _DelayedStressBroker):
                    broker._current_trigger_vis_dt = prev_trig_vis_m
        elif kind == "sync_signals":
            raw_opps = payload.get("opportunities")
            if isinstance(raw_opps, Sequence) and not isinstance(raw_opps, (str, bytes)):
                opps = [dict(x) for x in raw_opps if isinstance(x, Mapping)]
                if payload.get("published_scan_batch") and hasattr(broker, "set_published_scan_batch"):
                    broker.set_published_scan_batch(str(payload["published_scan_batch"]))
                # R13-C3: Restore updated/recovered Top-7 watchlist and clear stale F8 snapshot
                # BEFORE calling `broker.apply_open_sentiment_scale(...)`.
                raw_wl_sync = payload.get("f8_watchlist")
                if isinstance(raw_wl_sync, Mapping) and raw_wl_sync and hasattr(broker, "set_metadata"):
                    broker.set_metadata(
                        "open_sentiment_top7_watchlist",
                        json.dumps(dict(raw_wl_sync), ensure_ascii=False),
                    )
                if payload.get("clear_stale_f8_snapshot") and hasattr(broker, "delete_metadata"):
                    broker.delete_metadata("open_sentiment_brake_last")
                broker.sync_signals(
                    opps,
                    replace_pending_buys=bool(payload.get("replace_pending_buys", False)),
                )
                if isinstance(payload.get("f8_snapshot"), Mapping) and hasattr(
                    broker, "apply_open_sentiment_scale"
                ):
                    # R32-B1: Persist `open_sentiment_top7_ready` and `open_sentiment_brake_last`
                    # alongside `apply_open_sentiment_scale` so advancing `last_f8_key` never
                    # leaves replay SQLite missing `open_sentiment_brake_last`!
                    f8_sync_d = dict(payload["f8_snapshot"])
                    t7_first_sy = str(f8_sync_d.get("top7_first_ready_at") or "").strip()
                    if (
                        t7_first_sy
                        and hasattr(broker, "get_metadata")
                        and hasattr(broker, "set_metadata")
                    ):
                        wl_fp_sy = str(
                            f8_sync_d.get("watchlist_fingerprint")
                            or (
                                (f8_sync_d.get("top7") or {}).get("watchlist_fingerprint")
                                if isinstance(f8_sync_d.get("top7"), Mapping)
                                else ""
                            )
                            or ""
                        ).strip()
                        t7_rk_sy = (
                            f"open_sentiment_top7_ready:{trading_day.isoformat()}:{wl_fp_sy}"
                            if wl_fp_sy
                            else f"open_sentiment_top7_ready:{trading_day.isoformat()}"
                        )
                        if broker.get_metadata(t7_rk_sy) is None:
                            broker.set_metadata(t7_rk_sy, t7_first_sy)
                    if not payload.get("clear_stale_f8_snapshot") and hasattr(broker, "set_metadata"):
                        broker.set_metadata(
                            "open_sentiment_brake_last",
                            json.dumps(f8_sync_d, ensure_ascii=False),
                        )
                    broker.apply_open_sentiment_scale(
                        trading_day, f8_sync_d, now_time=occ_dt
                    )
                if payload.get("committed_scan_batch") and hasattr(broker, "set_committed_scan_batch"):
                    broker.set_committed_scan_batch(str(payload["committed_scan_batch"]))
                if payload.get("last_auto_scan_bar") and hasattr(broker, "set_metadata"):
                    broker.set_metadata("last_auto_scan_bar", str(payload["last_auto_scan_bar"]))
            elif unverifiable_notes is not None:
                unverifiable_notes.append("external_action_resync")
        elif kind == "set_published_scan_batch":
            # R32-A1: Replay intraday published_scan_batch quarantine changes identically!
            if hasattr(broker, "set_published_scan_batch"):
                pb_val = payload.get("batch_id")
                broker.set_published_scan_batch(str(pb_val) if pb_val else None)
        elif kind == "clear_open_sentiment_brake":
            # R32-A2/B2: Replay intraday watchlist update + stale F8 brake clear identically!
            raw_wl_clr = payload.get("f8_watchlist")
            if isinstance(raw_wl_clr, Mapping) and raw_wl_clr and hasattr(broker, "set_metadata"):
                broker.set_metadata(
                    "open_sentiment_top7_watchlist",
                    json.dumps(dict(raw_wl_clr), ensure_ascii=False),
                )
            if hasattr(broker, "delete_metadata"):
                broker.delete_metadata("open_sentiment_brake_last")
        elif kind == "set_last_auto_scan_bar":
            bar_t_raw = payload.get("bar_time") or payload.get("last_auto_scan_bar")
            if bar_t_raw and hasattr(broker, "set_metadata"):
                broker.set_metadata("last_auto_scan_bar", str(bar_t_raw))
        elif kind == "set_defensive_etf_reference":
            as_of_ref_raw = payload.get("as_of")
            amounts_ref = payload.get("amounts")
            if (
                as_of_ref_raw
                and isinstance(amounts_ref, Mapping)
                and hasattr(broker, "set_defensive_etf_reference")
            ):
                try:
                    as_of_ref_d = date.fromisoformat(str(as_of_ref_raw)[:10])
                    clean_amounts_ref: dict[str, float] = {}
                    for k_ref, v_ref in amounts_ref.items():
                        try:
                            fv_ref = float(v_ref)
                        except (TypeError, ValueError):
                            continue
                        if math.isfinite(fv_ref) and fv_ref > 0.0:
                            clean_amounts_ref[str(k_ref)] = fv_ref
                    if clean_amounts_ref:
                        broker.set_defensive_etf_reference(as_of_ref_d, clean_amounts_ref)
                except (ValueError, PaperTradingError):
                    pass
        elif kind == "apply_open_sentiment_scale":
            raw_wl_f8 = payload.get("f8_watchlist")
            if isinstance(raw_wl_f8, Mapping) and raw_wl_f8 and hasattr(broker, "set_metadata"):
                broker.set_metadata(
                    "open_sentiment_top7_watchlist",
                    json.dumps(dict(raw_wl_f8), ensure_ascii=False),
                )
            raw_snap_f8 = payload.get("f8_snapshot")
            if isinstance(raw_snap_f8, Mapping) and raw_snap_f8:
                f8_snap_d = dict(raw_snap_f8)
                td_f8_raw = payload.get("trading_date") or f8_snap_d.get("trading_date")
                td_f8 = trading_day
                if td_f8_raw:
                    try:
                        td_f8 = date.fromisoformat(str(td_f8_raw)[:10])
                    except ValueError:
                        td_f8 = trading_day
                t7_first_iso_a = str(f8_snap_d.get("top7_first_ready_at") or "").strip()
                if (
                    t7_first_iso_a
                    and hasattr(broker, "get_metadata")
                    and hasattr(broker, "set_metadata")
                ):
                    wl_fp_a = str(
                        f8_snap_d.get("watchlist_fingerprint")
                        or (
                            (f8_snap_d.get("top7") or {}).get("watchlist_fingerprint")
                            if isinstance(f8_snap_d.get("top7"), Mapping)
                            else ""
                        )
                        or ""
                    ).strip()
                    t7_rk_a = (
                        f"open_sentiment_top7_ready:{td_f8.isoformat()}:{wl_fp_a}"
                        if wl_fp_a
                        else f"open_sentiment_top7_ready:{td_f8.isoformat()}"
                    )
                    if broker.get_metadata(t7_rk_a) is None:
                        broker.set_metadata(t7_rk_a, t7_first_iso_a)
                if hasattr(broker, "set_metadata"):
                    broker.set_metadata(
                        "open_sentiment_brake_last",
                        json.dumps(f8_snap_d, ensure_ascii=False),
                    )
                now_f8_dt = _parse_naive_dt(payload.get("now_time")) or occ_dt
                if hasattr(broker, "apply_open_sentiment_scale"):
                    tok_f8_act = (
                        replay_time.set(now_f8_dt)
                        if (now_f8_dt is not None and now_f8_dt != occ_dt)
                        else None
                    )
                    try:
                        broker.apply_open_sentiment_scale(
                            td_f8,
                            f8_snap_d,
                            now_time=now_f8_dt,
                        )
                    finally:
                        if tok_f8_act is not None:
                            replay_time.reset(tok_f8_act)
        elif kind == "queue_defensive_etf_rebalance":
            plan = payload.get("plan")
            as_of_raw = payload.get("as_of")
            if isinstance(plan, Mapping) and as_of_raw:
                try:
                    as_of_d = date.fromisoformat(str(as_of_raw)[:10])
                    broker.queue_defensive_etf_rebalance(dict(plan), as_of=as_of_d)
                except (ValueError, PaperTradingError):
                    if unverifiable_notes is not None:
                        unverifiable_notes.append("external_action_resync")
            elif unverifiable_notes is not None:
                unverifiable_notes.append("external_action_resync")
        elif kind == "set_auto_entry_gate":
            if hasattr(broker, "set_auto_entry_gate"):
                strat_g = str(payload.get("strategy") or "trend_pullback").strip() or "trend_pullback"
                eval_at_g = payload.get("evaluated_at")
                broker.set_auto_entry_gate(
                    strat_g,
                    blocked=bool(payload.get("blocked")),
                    reason=str(payload.get("reason") or ""),
                    evaluated_at=(str(eval_at_g) if eval_at_g else None),
                )
        elif kind == "cancel_defensive_etf_pending_orders":
            if hasattr(broker, "cancel_defensive_etf_pending_orders"):
                broker.cancel_defensive_etf_pending_orders(
                    str(payload.get("reason") or "已离开熊市防守窗口，自动撤销未成交防守ETF调仓单")
                )
        elif kind == "expire_pending_auto_signals":
            if hasattr(broker, "expire_pending_auto_signals"):
                raw_lcb = payload.get("latest_closed_bar") or payload.get("as_of")
                if raw_lcb:
                    try:
                        broker.expire_pending_auto_signals(str(raw_lcb))
                    except (ValueError, PaperTradingError):
                        pass
                elif unverifiable_notes is not None:
                    unverifiable_notes.append("external_action_invalid:expire_pending_auto_signals")
        elif kind == "refresh_trend_profit_trails":
            if hasattr(broker, "refresh_trend_profit_trails"):
                hist_t = _parse_audit_histories(payload.get("histories"))
                raw_unv_t = payload.get("unverified_symbols")
                unv_t = (
                    {normalize_symbol(str(x)) for x in raw_unv_t if str(x).strip()}
                    if isinstance(raw_unv_t, Sequence) and not isinstance(raw_unv_t, (str, bytes))
                    else None
                )
                if unv_t is not None:
                    for sym_h, bars_h in hist_t.items():
                        closed_h = [b for b in bars_h if b.closed]
                        if not closed_h:
                            continue
                        latest_d = max(b.time.date() for b in closed_h)
                        ns_h = normalize_symbol(sym_h)
                        rk_h = f"held_daily_review_pending:{ns_h}:{latest_d.isoformat()}"
                        if ns_h in unv_t and hasattr(broker, "set_metadata"):
                            broker.set_metadata(rk_h, "1")
                        elif ns_h not in unv_t and hasattr(broker, "delete_metadata"):
                            broker.delete_metadata(rk_h)
                raw_qfq_t = payload.get("qfq_as_of_by_symbol")
                qfq_t = (
                    {str(k): str(v)[:10] for k, v in raw_qfq_t.items() if str(k).strip() and len(str(v or "")[:10]) == 10}
                    if isinstance(raw_qfq_t, Mapping)
                    else None
                )
                try:
                    broker.refresh_trend_profit_trails(
                        hist_t,
                        unverified_symbols=unv_t,
                        qfq_as_of_by_symbol=qfq_t,
                    )
                except TypeError:
                    try:
                        broker.refresh_trend_profit_trails(hist_t, unverified_symbols=unv_t)
                    except TypeError:
                        broker.refresh_trend_profit_trails(hist_t)
        elif kind == "queue_small_cap_volume_stagnation_exits":
            if hasattr(broker, "queue_small_cap_volume_stagnation_exits"):
                hist_s = _parse_audit_histories(payload.get("histories"))
                raw_unv_s = payload.get("unverified_symbols")
                unv_s = (
                    {normalize_symbol(str(x)) for x in raw_unv_s if str(x).strip()}
                    if isinstance(raw_unv_s, Sequence) and not isinstance(raw_unv_s, (str, bytes))
                    else None
                )
                if unv_s is not None:
                    for sym_h, bars_h in hist_s.items():
                        closed_h = [b for b in bars_h if b.closed]
                        if not closed_h:
                            continue
                        latest_d = max(b.time.date() for b in closed_h)
                        ns_h = normalize_symbol(sym_h)
                        rk_h = f"held_daily_review_pending:{ns_h}:{latest_d.isoformat()}"
                        if ns_h in unv_s and hasattr(broker, "set_metadata"):
                            broker.set_metadata(rk_h, "1")
                        elif ns_h not in unv_s and hasattr(broker, "delete_metadata"):
                            broker.delete_metadata(rk_h)
                try:
                    broker.queue_small_cap_volume_stagnation_exits(hist_s, unverified_symbols=unv_s)
                except TypeError:
                    broker.queue_small_cap_volume_stagnation_exits(hist_s)
        elif kind == "queue_bear_cash_sleeve_exits":
            if hasattr(broker, "queue_bear_cash_sleeve_exits"):
                fetches_b = _parse_audit_fetches(payload.get("fetches"))
                as_of_b_raw = payload.get("as_of")
                try:
                    as_of_b = (
                        date.fromisoformat(str(as_of_b_raw)[:10])
                        if as_of_b_raw
                        else trading_day
                    )
                except ValueError:
                    as_of_b = trading_day
                router_route_b = str(payload.get("router_route") or "cash")
                raw_tslow = payload.get("target_slow_symbols")
                target_slow_b = (
                    {str(x) for x in raw_tslow}
                    if isinstance(raw_tslow, Sequence) and not isinstance(raw_tslow, (str, bytes))
                    else None
                )
                rebal_due_b = bool(payload.get("rebalance_due", False))
                cfg_b = _parse_dataclass_config(BearCashSleeveConfig, payload.get("config"))
                rev_pend_b = payload.get("review_pending_symbols")
                if isinstance(rev_pend_b, Sequence) and not isinstance(rev_pend_b, (str, bytes)):
                    rev_set_b = {
                        normalize_symbol(str(x)) for x in rev_pend_b if str(x).strip()
                    }
                    as_of_iso_b = as_of_b.isoformat()
                    for sym_f in fetches_b:
                        ns_f = normalize_symbol(sym_f)
                        rk = f"held_daily_review_pending:{ns_f}:{as_of_iso_b}"
                        if ns_f in rev_set_b and hasattr(broker, "set_metadata"):
                            broker.set_metadata(rk, "1")
                        elif ns_f not in rev_set_b and hasattr(broker, "delete_metadata"):
                            broker.delete_metadata(rk)
                susp_b = payload.get("suspension_confirmed_symbols")
                if isinstance(susp_b, Sequence) and not isinstance(susp_b, (str, bytes)):
                    susp_set_b = {
                        normalize_symbol(str(x)) for x in susp_b if str(x).strip()
                    }
                    as_of_iso_b2 = as_of_b.isoformat()
                    for sym_f in fetches_b:
                        ns_f = normalize_symbol(sym_f)
                        sk_b = f"held_daily_suspension_confirmed:{ns_f}:{as_of_iso_b2}"
                        if ns_f in susp_set_b and hasattr(broker, "set_metadata"):
                            broker.set_metadata(sk_b, "1")
                        elif ns_f not in susp_set_b and hasattr(broker, "delete_metadata"):
                            broker.delete_metadata(sk_b)
                br_replay_kwargs: dict[str, Any] = {
                    "router_route": router_route_b,
                    "as_of": as_of_b,
                    "target_slow_symbols": target_slow_b,
                    "rebalance_due": rebal_due_b,
                    "config": cfg_b,
                }
                if (
                    "reconcile_calendar_on_skipped_scan" in payload
                    and _supports_kwarg_audit(
                        broker.queue_bear_cash_sleeve_exits,
                        "reconcile_calendar_on_skipped_scan",
                    )
                ):
                    rec_cal_b = payload.get("reconcile_calendar_on_skipped_scan")
                    br_replay_kwargs["reconcile_calendar_on_skipped_scan"] = (
                        bool(rec_cal_b) if rec_cal_b is not None else None
                    )
                broker.queue_bear_cash_sleeve_exits(
                    fetches_b,
                    **br_replay_kwargs,
                )
        elif kind == "queue_dragon_ultrashort_exits":
            if hasattr(broker, "queue_dragon_ultrashort_exits"):
                fetches_d = _parse_audit_fetches(payload.get("fetches"))
                as_of_d_raw = payload.get("as_of")
                try:
                    as_of_d = (
                        date.fromisoformat(str(as_of_d_raw)[:10])
                        if as_of_d_raw
                        else trading_day
                    )
                except ValueError:
                    as_of_d = trading_day
                cfg_d = _parse_dataclass_config(DragonUltrashortConfig, payload.get("config"))
                as_of_iso_d = as_of_d.isoformat()
                rev_pend_d = payload.get("review_pending_symbols")
                if isinstance(rev_pend_d, Sequence) and not isinstance(rev_pend_d, (str, bytes)):
                    rev_set_d = {
                        normalize_symbol(str(x)) for x in rev_pend_d if str(x).strip()
                    }
                    for sym_f in fetches_d:
                        ns_f = normalize_symbol(sym_f)
                        rk = f"held_daily_review_pending:{ns_f}:{as_of_iso_d}"
                        if ns_f in rev_set_d and hasattr(broker, "set_metadata"):
                            broker.set_metadata(rk, "1")
                        elif ns_f not in rev_set_d and hasattr(broker, "delete_metadata"):
                            broker.delete_metadata(rk)
                susp_d = payload.get("suspension_confirmed_symbols")
                if isinstance(susp_d, Sequence) and not isinstance(susp_d, (str, bytes)):
                    susp_set_d = {
                        normalize_symbol(str(x)) for x in susp_d if str(x).strip()
                    }
                    for sym_f in fetches_d:
                        ns_f = normalize_symbol(sym_f)
                        sk = f"held_daily_suspension_confirmed:{ns_f}:{as_of_iso_d}"
                        if ns_f in susp_set_d and hasattr(broker, "set_metadata"):
                            broker.set_metadata(sk, "1")
                        elif ns_f not in susp_set_d and hasattr(broker, "delete_metadata"):
                            broker.delete_metadata(sk)
                dr_replay_kwargs: dict[str, Any] = {
                    "as_of": as_of_d,
                    "config": cfg_d,
                }
                if (
                    "reconcile_calendar_on_skipped_scan" in payload
                    and _supports_kwarg_audit(
                        broker.queue_dragon_ultrashort_exits,
                        "reconcile_calendar_on_skipped_scan",
                    )
                ):
                    rec_cal_raw = payload.get("reconcile_calendar_on_skipped_scan")
                    dr_replay_kwargs["reconcile_calendar_on_skipped_scan"] = (
                        bool(rec_cal_raw) if rec_cal_raw is not None else None
                    )
                broker.queue_dragon_ultrashort_exits(
                    fetches_d,
                    **dr_replay_kwargs,
                )
        elif kind == "queue_crowding_exits":
            if hasattr(broker, "queue_crowding_exits"):
                hist_c = _parse_audit_histories(payload.get("histories"))
                raw_t50 = payload.get("top50_symbols")
                t50_c = (
                    {str(x) for x in raw_t50}
                    if isinstance(raw_t50, Sequence) and not isinstance(raw_t50, (str, bytes))
                    else set()
                )
                as_of_c_raw = payload.get("as_of")
                try:
                    as_of_c = (
                        date.fromisoformat(str(as_of_c_raw)[:10])
                        if as_of_c_raw
                        else trading_day
                    )
                except ValueError:
                    as_of_c = trading_day
                raw_unver_c = payload.get("unverified_symbols")
                unver_c = (
                    {normalize_symbol(str(x)) for x in raw_unver_c if str(x).strip()}
                    if isinstance(raw_unver_c, Sequence) and not isinstance(raw_unver_c, (str, bytes))
                    else None
                )
                try:
                    broker.queue_crowding_exits(
                        hist_c,
                        top50_symbols=t50_c,
                        as_of=as_of_c,
                        unverified_symbols=unver_c,
                    )
                except TypeError:
                    broker.queue_crowding_exits(
                        hist_c,
                        top50_symbols=t50_c,
                        as_of=as_of_c,
                    )
        elif kind == "reset_account":
            raw_cash_r = payload.get("initial_cash")
            init_cash_r: float | None = None
            if raw_cash_r is not None:
                try:
                    init_cash_r = float(raw_cash_r)
                except (TypeError, ValueError):
                    init_cash_r = None
            pre_reset_slip: float | None = None
            if extra_stock_slippage_bps > 0 and hasattr(broker, "get_settings"):
                try:
                    cur_s_pre = broker.get_settings()
                    if cur_s_pre.get("slippage_bps") is not None:
                        pre_reset_slip = float(cur_s_pre["slippage_bps"])
                except Exception:
                    pre_reset_slip = None
            if hasattr(broker, "reset"):
                broker.reset(init_cash_r)
            if (
                extra_stock_slippage_bps > 0
                and hasattr(broker, "get_settings")
                and hasattr(broker, "update_settings")
            ):
                # R13-C7: `PaperBroker.reset()` preserves `settings`, so never compound
                # `extra_stock_slippage_bps` on top of an already-stressed `slippage_bps`.
                try:
                    target_slip_r: float | None = (
                        float(stressed_slippage_state["target"])
                        if (
                            isinstance(stressed_slippage_state, Mapping)
                            and stressed_slippage_state.get("target") is not None
                        )
                        else pre_reset_slip
                    )
                    if target_slip_r is not None:
                        cur_s_r = broker.get_settings()
                        cur_slip_r = (
                            float(cur_s_r["slippage_bps"])
                            if cur_s_r.get("slippage_bps") is not None
                            else None
                        )
                        if cur_slip_r is None or abs(cur_slip_r - target_slip_r) > 1e-9:
                            broker.update_settings({"slippage_bps": target_slip_r})
                except Exception:
                    pass
            if hasattr(broker, "set_metadata"):
                if "open_sentiment_brake_enabled" in payload:
                    broker.set_metadata(
                        "open_sentiment_brake_enabled",
                        "1" if bool(payload["open_sentiment_brake_enabled"]) else "0",
                    )
                act_s = str(payload.get("active_strategy") or "").strip()
                if act_s:
                    broker.set_metadata("active_strategy_key", act_s)
                    if act_s != STRICT_CASH_GATE_PROFILE:
                        broker.set_metadata("last_manual_strategy_key", act_s)
                broker.set_metadata("installed_router_profile", STRICT_CASH_GATE_PROFILE)
        else:
            if unverifiable_notes is not None:
                unverifiable_notes.append(f"external_action_unsupported:{kind or 'unknown'}")
    finally:
        if tok is not None:
            replay_time.reset(tok)


def _replay_external_actions_on_tick(
    broker: PaperBroker,
    tick: Mapping[str, Any],
    trading_day: date,
    *,
    unverifiable_notes: list[str] | None = None,
    extra_stock_slippage_bps: float = 0.0,
    stressed_slippage_state: dict[str, float] | None = None,
) -> None:
    """N26: Causally replay recorded post-snapshot external operator/control actions."""
    actions = tick.get("external_actions") or ()
    if not actions:
        return
    for act in actions:
        _replay_single_external_action(
            broker,
            act,
            trading_day,
            unverifiable_notes=unverifiable_notes,
            extra_stock_slippage_bps=extra_stock_slippage_bps,
            stressed_slippage_state=stressed_slippage_state,
        )


def _replay_single_ma_checkpoint(broker: PaperBroker, cp: Mapping[str, Any]) -> None:
    if not isinstance(cp, Mapping) or not cp.get("symbol"):
        return
    raw_bar = cp.get("checkpoint_bar")
    if not isinstance(raw_bar, Mapping):
        return

    def _parse_bar(d: Mapping[str, Any]) -> Bar | None:
        bt = _parse_naive_dt(d.get("time"))
        if bt is None:
            return None
        return Bar(
            time=bt,
            open=_safe_float(d.get("open")),
            high=_safe_float(d.get("high")),
            low=_safe_float(d.get("low")),
            close=_safe_float(d.get("close")),
            volume=_safe_float(d.get("volume")),
            amount=_safe_float(d.get("amount")),
            closed=bool(d.get("closed", True)),
        )

    cb = _parse_bar(raw_bar)
    if cb is None:
        return
    dbars = [
        b
        for b in (_parse_bar(x) for x in (cp.get("day_bars") or ()) if isinstance(x, Mapping))
        if b is not None
    ]
    pcloses = [_safe_float(v) for v in (cp.get("prior_closes") or ()) if _safe_float(v) > 0]
    obs_dt = _parse_naive_dt(cp.get("observed_at")) or cb.time
    period = int(cp.get("period") or 5)
    tok_m = replay_time.set(obs_dt)
    try:
        broker.process_projected_ma_checkpoint(
            str(cp["symbol"]),
            cb,
            dbars,
            pcloses,
            period=period,
            observed_at=obs_dt,
        )
    finally:
        replay_time.reset(tok_m)


def _replay_ma_checkpoints_on_tick(
    broker: PaperBroker,
    tick: Mapping[str, Any],
) -> None:
    """Replay recorded 14:45 projected-MA checkpoint evaluations at their exact observed timestamps."""
    for cp in tick.get("ma_checkpoints") or ():
        _replay_single_ma_checkpoint(broker, cp)


def _resolve_replay_settings_seed(pre_open_db: Path, tmp_db: Path) -> PaperTradingSettings:
    """Reconstruct exact PaperTradingSettings seed recorded at pre-open (falling back to config.json)."""
    valid_fields = {f.name for f in fields(PaperTradingSettings) if f.name != "database_path"}
    seed_raw: dict[str, Any] | None = None
    try:
        conn = _connect_ro(tmp_db)
        try:
            row = conn.execute(
                "SELECT value FROM metadata WHERE key='reconcile_settings_seed'"
            ).fetchone()
            if row and row[0]:
                parsed = json.loads(str(row[0]))
                if isinstance(parsed, dict):
                    seed_raw = parsed
        finally:
            conn.close()
    except Exception:
        seed_raw = None

    if seed_raw is None:
        state_json = pre_open_db.parent / "pre_open_state.json"
        if state_json.exists():
            try:
                st = json.loads(state_json.read_text(encoding="utf-8"))
                if isinstance(st, dict) and isinstance(st.get("settings_seed"), dict):
                    seed_raw = dict(st["settings_seed"])
            except Exception:
                seed_raw = None

    if seed_raw is None:
        cfg_path = Path("config.json")
        if cfg_path.exists():
            try:
                app_cfg = load_config(cfg_path)
                seed_raw = {
                    k: v for k, v in asdict(app_cfg.paper_trading).items() if k != "database_path"
                }
            except Exception:
                seed_raw = None

    kwargs = {k: v for k, v in (seed_raw or {}).items() if k in valid_fields}
    kwargs["database_path"] = str(tmp_db)
    return PaperTradingSettings(**kwargs)


def _replay_from_pre_open(
    pre_open_db: Path,
    ticks: Sequence[dict[str, Any]],
    day_iso: str,
    *,
    extra_stock_slippage_bps: float = 0.0,
    lag_seconds: float = 0.0,
    max_delay_wait_seconds: float = 90.0,
    drop_every_n: int = 0,
    external_1m_bars: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    verify_recorded_states: bool = False,
) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="pa_reconcile_", ignore_cleanup_errors=True) as td, ExitStack() as _replay_es:
        tmp_db = Path(td) / "replay.sqlite"
        src_conn = _connect_ro(pre_open_db)
        try:
            dst_conn = sqlite3.connect(tmp_db, timeout=20.0)
            try:
                src_conn.backup(dst_conn)
            finally:
                dst_conn.close()
        finally:
            src_conn.close()
        trading_day = date.fromisoformat(day_iso)
        settings = _resolve_replay_settings_seed(pre_open_db, tmp_db)
        eff_ticks = _filter_ticks_for_drop(ticks, drop_every_n)
        timeline = _build_symbol_quote_timeline(eff_ticks) if lag_seconds > 0 else {}
        # R34-2: Pin `replay_time` to `trading_day` pre-open and disable startup reconciliation
        # so replaying a historical day NEVER runs wall-clock-today bonus unlocks or mutates
        # `pre_open_db.sqlite` before Tick 0!
        _init_tok = replay_time.set(datetime(trading_day.year, trading_day.month, trading_day.day, 9, 25, 0))
        try:
            if lag_seconds > 0:
                broker: PaperBroker = _DelayedStressBroker(
                    settings,
                    lag_seconds=lag_seconds,
                    max_delay_wait_seconds=max_delay_wait_seconds,
                    timeline=timeline,
                    external_1m_bars=external_1m_bars,
                    run_startup_reconcile=False,
                )
            else:
                broker = PaperBroker(settings, run_startup_reconcile=False)
            stressed_slippage_state: dict[str, float] = {}
            if extra_stock_slippage_bps > 0:
                cur_settings = broker.get_settings()
                cur_slip = float(
                    cur_settings["slippage_bps"]
                    if cur_settings.get("slippage_bps") is not None
                    else settings.slippage_bps
                )
                target_stressed_slip = cur_slip + float(extra_stock_slippage_bps)
                stressed_slippage_state["target"] = target_stressed_slip
                broker.update_settings({"slippage_bps": target_stressed_slip})
        finally:
            replay_time.reset(_init_tok)
        last_f8_key: str | None = None
        last_f8_wl_key: str | None = None
        f8_timeout_0935_applied = False
        f8_timeout_0940_applied = False
        missing_post_now_ticks = 0
        intraday_cash_mismatches = 0
        first_intraday_cash_mismatch: dict[str, Any] | None = None
        intraday_state_mismatches = 0
        first_intraday_state_mismatch: dict[str, Any] | None = None
        missing_state_ticks = 0
        first_missing_state_tick: dict[str, Any] | None = None
        replay_unverifiable_notes: list[str] = []
        has_recorder_schema = any(
            "tick_seq" in t or "pre_state" in t or "post_state" in t
            for t in eff_ticks
        )
        check_intraday_state = bool(
            extra_stock_slippage_bps == 0.0
            and lag_seconds == 0.0
            and drop_every_n == 0
            and (verify_recorded_states or has_recorder_schema)
        )
        state_ro_conn = (
            _replay_es.enter_context(closing(_connect_ro(tmp_db)))
            if check_intraday_state
            else None
        )

        def _read_replay_brief_state() -> dict[str, Any]:
            assert state_ro_conn is not None
            _cash = float(
                state_ro_conn.execute("SELECT cash FROM account WHERE id=1").fetchone()[0]
            )
            try:
                _rec = float(
                    state_ro_conn.execute(
                        "SELECT COALESCE(SUM(amount), 0) FROM corporate_action_receivables WHERE status='PENDING'"
                    ).fetchone()[0]
                    or 0.0
                )
            except sqlite3.OperationalError:
                _rec = 0.0
            _pos = state_ro_conn.execute(
                "SELECT symbol, quantity, last_price FROM positions WHERE quantity > 0"
            ).fetchall()
            _etf_mv = 0.0
            _stock_mv = 0.0
            for _p in _pos:
                _mv = float(_p[1]) * float(_p[2] or 0.0)
                if is_etf_symbol(str(_p[0])):
                    _etf_mv += _mv
                else:
                    _stock_mv += _mv
            return {
                "cash": round(_cash, 2),
                "dividend_receivable": round(_rec, 2),
                "etf_mv": round(_etf_mv, 2),
                "stock_mv": round(_stock_mv, 2),
                "equity": round(_cash + _rec + _etf_mv + _stock_mv, 2),
                "position_count": len(_pos),
            }

        def _check_recorded_state_block(
            phase: str,
            tick_obj: Mapping[str, Any],
            rec_obj: Any,
            rep_obj: Mapping[str, Any],
        ) -> None:
            nonlocal intraday_cash_mismatches, first_intraday_cash_mismatch
            nonlocal intraday_state_mismatches, first_intraday_state_mismatch
            nonlocal missing_state_ticks, first_missing_state_tick
            req_keys = ("cash", "equity", "etf_mv", "stock_mv", "position_count")
            if not isinstance(rec_obj, Mapping):
                missing_state_ticks += 1
                if first_missing_state_tick is None:
                    first_missing_state_tick = {
                        "tick_seq": tick_obj.get("tick_seq"),
                        "post_now": tick_obj.get("post_now"),
                        "phase": phase,
                        "reason": "missing_state_object",
                    }
                return
            missing_k = [k for k in req_keys if rec_obj.get(k) is None]
            if missing_k:
                missing_state_ticks += 1
                if first_missing_state_tick is None:
                    first_missing_state_tick = {
                        "tick_seq": tick_obj.get("tick_seq"),
                        "post_now": tick_obj.get("post_now"),
                        "phase": phase,
                        "reason": "missing_state_fields",
                        "missing_fields": missing_k,
                    }
                return
            # R32-B9: Strictly parse finite non-bool floats & non-bool int position_count so
            # corrupt `NaN`/`Inf`/`bool`/`"GARBAGE"` fields never coerce to 0.0 and falsely pass!
            def _strict_rec_float(val: Any) -> tuple[bool, float]:
                if isinstance(val, bool) or val is None:
                    return False, 0.0
                try:
                    fv = float(val)
                except (TypeError, ValueError, OverflowError):
                    return False, 0.0
                return (math.isfinite(fv), fv if math.isfinite(fv) else 0.0)

            ok_c, rec_cash = _strict_rec_float(rec_obj.get("cash"))
            raw_r_val = rec_obj.get("dividend_receivable")
            ok_r, rec_rec = (True, 0.0) if raw_r_val is None else _strict_rec_float(raw_r_val)
            ok_e, rec_etf = _strict_rec_float(rec_obj.get("etf_mv"))
            ok_s, rec_stk = _strict_rec_float(rec_obj.get("stock_mv"))
            ok_q, rec_eq = _strict_rec_float(rec_obj.get("equity"))
            raw_pc_val = rec_obj.get("position_count")
            ok_pc = False
            rec_pc = 0
            if not isinstance(raw_pc_val, bool) and raw_pc_val is not None:
                try:
                    rec_pc_f = float(raw_pc_val)
                    if math.isfinite(rec_pc_f) and rec_pc_f.is_integer() and rec_pc_f >= 0:
                        rec_pc = int(rec_pc_f)
                        ok_pc = True
                except (TypeError, ValueError, OverflowError):
                    ok_pc = False
            if not (ok_c and ok_r and ok_e and ok_s and ok_q and ok_pc):
                intraday_state_mismatches += 1
                if first_intraday_state_mismatch is None:
                    first_intraday_state_mismatch = {
                        "tick_seq": tick_obj.get("tick_seq"),
                        "post_now": tick_obj.get("post_now"),
                        "phase": phase,
                        "reason": "corrupt_state_field",
                    }
                return
            rep_cash = float(rep_obj["cash"])
            rep_etf = float(rep_obj["etf_mv"])
            rep_stk = float(rep_obj["stock_mv"])
            rep_eq = float(rep_obj["equity"])
            rep_pc = int(rep_obj["position_count"])
            if rec_cash < -0.01 or abs(rep_cash - rec_cash) > 0.05:
                intraday_cash_mismatches += 1
                if first_intraday_cash_mismatch is None:
                    first_intraday_cash_mismatch = {
                        "tick_seq": tick_obj.get("tick_seq"),
                        "post_now": tick_obj.get("post_now"),
                        "phase": phase,
                        "recorded_cash": round(rec_cash, 2),
                        "replayed_cash": round(rep_cash, 2),
                        "cash_delta": round(rep_cash - rec_cash, 2),
                    }
                return
            if rec_pc != rep_pc:
                intraday_state_mismatches += 1
                if first_intraday_state_mismatch is None:
                    first_intraday_state_mismatch = {
                        "tick_seq": tick_obj.get("tick_seq"),
                        "post_now": tick_obj.get("post_now"),
                        "phase": phase,
                        "reason": "position_count_mismatch",
                        "recorded_position_count": rec_pc,
                        "replayed_position_count": rep_pc,
                    }
                return
            # Check internal accounting identity of the recorded snapshot itself (catches +1000 equity
            # or +10000 stock_mv tampering even when closing marks match!).
            id_delta = abs((rec_cash + rec_rec + rec_etf + rec_stk) - rec_eq)
            if id_delta > 0.15:
                intraday_state_mismatches += 1
                if first_intraday_state_mismatch is None:
                    first_intraday_state_mismatch = {
                        "tick_seq": tick_obj.get("tick_seq"),
                        "post_now": tick_obj.get("post_now"),
                        "phase": phase,
                        "reason": "state_accounting_identity_mismatch",
                        "recorded_equity": round(rec_eq, 2),
                        "implied_equity": round(rec_cash + rec_rec + rec_etf + rec_stk, 2),
                    }
                return
            if (
                abs(rep_eq - rec_eq) > 0.50
                or abs(rep_stk - rec_stk) > 0.50
                or abs(rep_etf - rec_etf) > 0.50
            ):
                intraday_state_mismatches += 1
                if first_intraday_state_mismatch is None:
                    first_intraday_state_mismatch = {
                        "tick_seq": tick_obj.get("tick_seq"),
                        "post_now": tick_obj.get("post_now"),
                        "phase": phase,
                        "reason": "valuation_mismatch",
                        "recorded_equity": round(rec_eq, 2),
                        "replayed_equity": round(rep_eq, 2),
                        "recorded_stock_mv": round(rec_stk, 2),
                        "replayed_stock_mv": round(rep_stk, 2),
                        "recorded_etf_mv": round(rec_etf, 2),
                        "replayed_etf_mv": round(rep_etf, 2),
                    }

        for tick_idx, tick in enumerate(eff_ticks):
            raw_post_now = _parse_naive_dt(tick.get("post_now"))
            if raw_post_now is None:
                missing_post_now_ticks += 1
            tick_clock = (
                raw_post_now
                or _parse_naive_dt(tick.get("start_now"))
                or datetime(trading_day.year, trading_day.month, trading_day.day, 9, 30)
            )
            next_tick_start_dt = (
                (
                    _parse_naive_dt(eff_ticks[tick_idx + 1].get("start_now"))
                    or _parse_naive_dt(eff_ticks[tick_idx + 1].get("post_now"))
                )
                if tick_idx + 1 < len(eff_ticks)
                else None
            )
            tok = replay_time.set(tick_clock)
            try:
                quotes_map = tick.get("quotes") or {}
                tick_start_dt = _parse_naive_dt(tick.get("start_now"))
                trade_dts = [
                    dt_t
                    for tr in (tick.get("new_trades") or ())
                    if isinstance(tr, Mapping)
                    for dt_t in [_parse_naive_dt(tr.get("traded_at"))]
                    if dt_t is not None
                ]
                quote_dts = [
                    dt_q
                    for q_item in quotes_map.values()
                    if isinstance(q_item, Mapping) and q_item.get("matching_valid", True)
                    for dt_q in [_parse_naive_dt(q_item.get("last_trade_time"))]
                    if dt_q is not None
                ]
                quote_trade_cutoff: datetime | None = None
                if tick.get("matching_open") and (trade_dts or quote_dts):
                    quote_trade_cutoff = max(trade_dts) if trade_dts else max(quote_dts)
                tick_end_candidates = [
                    dt_e
                    for dt_e in (
                        raw_post_now,
                        _parse_naive_dt(tick.get("end_now")),
                        *trade_dts,
                    )
                    if dt_e is not None
                ]
                tick_end_dt = max(tick_end_candidates) if tick_end_candidates else raw_post_now
                if (
                    raw_post_now is not None
                    and next_tick_start_dt is not None
                    and raw_post_now < next_tick_start_dt <= raw_post_now + timedelta(seconds=60)
                ):
                    tick_end_dt = max(tick_end_dt or raw_post_now, next_tick_start_dt)

                def _is_post_quote_ca(
                    ev_dt: datetime | None,
                    ev_obj: Mapping[str, Any] | None = None,
                ) -> bool:
                    if isinstance(ev_obj, Mapping):
                        ev_phase = str(ev_obj.get("phase") or "").strip().lower()
                        if ev_phase == "post":
                            return True
                        if ev_phase == "pre":
                            return False
                    if ev_dt is None or quote_trade_cutoff is None:
                        return False
                    if raw_post_now is not None and ev_dt <= raw_post_now:
                        return False
                    if tick_start_dt is not None and ev_dt <= tick_start_dt:
                        return False
                    if raw_post_now is not None:
                        upper_dt = (
                            max(raw_post_now, tick_end_dt)
                            if tick_end_dt is not None
                            else raw_post_now
                        )
                        if ev_dt > upper_dt + timedelta(seconds=2):
                            return False
                    return ev_dt > quote_trade_cutoff

                raw_pre_events: list[tuple[datetime | None, int, int, str, Mapping[str, Any]]] = []
                raw_post_events: list[tuple[datetime | None, int, int, str, Mapping[str, Any]]] = []
                post_ca_syms: set[str] = set()
                for idx_e, act_ca in enumerate(tick.get("corporate_actions_applied") or ()):
                    if not isinstance(act_ca, Mapping):
                        continue
                    ca_dt = _parse_naive_dt(act_ca.get("applied_at"))
                    item_t = (ca_dt, 0, idx_e, "ca_applied", act_ca)
                    if _is_post_quote_ca(ca_dt, act_ca):
                        raw_post_events.append(item_t)
                        if act_ca.get("symbol"):
                            post_ca_syms.add(normalize_symbol(str(act_ca["symbol"])))
                    else:
                        raw_pre_events.append(item_t)
                for idx_e, rev_ca in enumerate(tick.get("corporate_actions_revised") or ()):
                    if not isinstance(rev_ca, Mapping):
                        continue
                    ca_dt = _parse_naive_dt(rev_ca.get("revised_at") or rev_ca.get("detected_at"))
                    item_t = (ca_dt, 1, idx_e, "ca_revised", rev_ca)
                    if _is_post_quote_ca(ca_dt, rev_ca):
                        raw_post_events.append(item_t)
                        if rev_ca.get("symbol"):
                            post_ca_syms.add(normalize_symbol(str(rev_ca["symbol"])))
                    else:
                        raw_pre_events.append(item_t)
                for idx_e, set_ca in enumerate(tick.get("corporate_actions_settled") or ()):
                    if not isinstance(set_ca, Mapping):
                        continue
                    ca_dt = _parse_naive_dt(set_ca.get("settled_at"))
                    item_t = (ca_dt, 2, idx_e, "ca_settled", set_ca)
                    if _is_post_quote_ca(ca_dt, set_ca):
                        raw_post_events.append(item_t)
                        if set_ca.get("symbol"):
                            post_ca_syms.add(normalize_symbol(str(set_ca["symbol"])))
                    else:
                        raw_pre_events.append(item_t)
                for idx_e, mt_ca in enumerate(tick.get("ca_metadata_transitions") or ()):
                    if not isinstance(mt_ca, Mapping):
                        continue
                    mt_phase = str(mt_ca.get("phase") or "").strip().lower()
                    m_key_s = str(mt_ca.get("key") or "")
                    m_parts = m_key_s.split(":")
                    m_sym = normalize_symbol(m_parts[1]) if len(m_parts) >= 2 and m_parts[1] else ""
                    if mt_phase == "post" or (mt_phase != "pre" and post_ca_syms and m_sym in post_ca_syms):
                        raw_post_events.append((None, 3, idx_e, "ca_meta", mt_ca))
                    else:
                        raw_pre_events.append((None, 3, idx_e, "ca_meta", mt_ca))
                for idx_e, cp_ma in enumerate(tick.get("ma_checkpoints") or ()):
                    if not isinstance(cp_ma, Mapping):
                        continue
                    cp_dt = _parse_naive_dt(cp_ma.get("observed_at"))
                    raw_pre_events.append((cp_dt, 4, idx_e, "ma_checkpoint", cp_ma))
                for idx_e, ext_act in enumerate(tick.get("external_actions") or ()):
                    if not isinstance(ext_act, Mapping):
                        continue
                    ext_dt = _parse_naive_dt(ext_act.get("occurred_at"))
                    item_e = (ext_dt, 5, idx_e, "external_action", ext_act)
                    if (
                        ext_dt is not None
                        and quote_trade_cutoff is not None
                        and raw_post_now is not None
                        and ext_dt > raw_post_now
                    ):
                        raw_post_events.append(item_e)
                    else:
                        raw_pre_events.append(item_e)

                def _resolve_phase_events(
                    raw_list: list[tuple[datetime | None, int, int, str, Mapping[str, Any]]],
                    *,
                    meta_default_dt: datetime,
                ) -> list[tuple[datetime, int, int, str, Mapping[str, Any]]]:
                    def _ev_pair(obj: Mapping[str, Any]) -> tuple[str, str] | None:
                        s_raw = str(obj.get("symbol") or "").strip()
                        ex_raw = str(obj.get("ex_date") or "").strip()[:10]
                        if s_raw and ex_raw:
                            return (normalize_symbol(s_raw), ex_raw)
                        return None

                    def _meta_pair_and_sym(obj: Mapping[str, Any]) -> tuple[tuple[str, str] | None, str]:
                        m_key = str(obj.get("key") or "").strip()
                        parts = m_key.split(":")
                        sym_m = normalize_symbol(parts[1].strip()) if len(parts) >= 2 and parts[1].strip() else ""
                        ex_m = parts[2].strip()[:10] if len(parts) >= 3 and parts[2].strip() else ""
                        pair_m = (sym_m, ex_m) if (sym_m and ex_m) else None
                        return pair_m, sym_m

                    # C4-5: Strictly per-`(symbol, ex_date)` anchoring for legacy timestamp-less
                    # `ca_revised`, `ca_settled`, and `ca_meta` — NEVER let an unrelated symbol's
                    # later `ca_applied` drag another symbol's revision/settlement/meta forward!
                    applied_dt_by_pair: dict[tuple[str, str], datetime] = {}
                    for dt_v, _grp_v, _i_v, kind_v, obj_v in raw_list:
                        if kind_v == "ca_applied" and dt_v is not None:
                            pk = _ev_pair(obj_v)
                            if pk is not None and (
                                pk not in applied_dt_by_pair or dt_v > applied_dt_by_pair[pk]
                            ):
                                applied_dt_by_pair[pk] = dt_v

                    resolved: list[tuple[datetime, int, int, str, Mapping[str, Any]]] = []
                    running_app_dt_by_pair: dict[tuple[str, str], datetime] = {}
                    rev_dt_by_pair: dict[tuple[str, str], datetime] = {}
                    set_dt_by_pair: dict[tuple[str, str], datetime] = {}
                    pair_max_ca_dt: dict[tuple[str, str], datetime] = {}
                    sym_max_ca_dt: dict[str, datetime] = {}
                    deferred_meta: list[tuple[int, int, str, Mapping[str, Any]]] = []

                    def _note_pair_ca_dt(pk_n: tuple[str, str] | None, dt_n: datetime) -> None:
                        if pk_n is None:
                            return
                        if pk_n not in pair_max_ca_dt or dt_n > pair_max_ca_dt[pk_n]:
                            pair_max_ca_dt[pk_n] = dt_n
                        s_n = pk_n[0]
                        if s_n and (s_n not in sym_max_ca_dt or dt_n > sym_max_ca_dt[s_n]):
                            sym_max_ca_dt[s_n] = dt_n

                    for dt_v, grp_v, idx_v, kind_v, obj_v in raw_list:
                        if kind_v == "ca_meta":
                            deferred_meta.append((grp_v, idx_v, kind_v, obj_v))
                            continue
                        if kind_v == "ca_applied":
                            pk = _ev_pair(obj_v)
                            if dt_v is not None:
                                eff_dt = dt_v
                            else:
                                eff_dt = (
                                    running_app_dt_by_pair.get(pk, datetime.min)
                                    if pk is not None
                                    else datetime.min
                                )
                            if pk is not None:
                                if pk not in running_app_dt_by_pair or eff_dt > running_app_dt_by_pair[pk]:
                                    running_app_dt_by_pair[pk] = eff_dt
                                if pk not in applied_dt_by_pair or eff_dt > applied_dt_by_pair[pk]:
                                    applied_dt_by_pair[pk] = eff_dt
                                _note_pair_ca_dt(pk, eff_dt)
                        elif kind_v == "ca_revised":
                            pk = _ev_pair(obj_v)
                            if dt_v is not None:
                                eff_dt = dt_v
                            elif pk is not None:
                                # R3-C2 + C4-5: Anchor legacy timestamp-less `ca_revised` strictly to
                                # the SAME `(symbol, ex_date)` pair's `ca_applied` / prior `ca_revised`!
                                eff_dt = max(
                                    applied_dt_by_pair.get(pk, datetime.min),
                                    rev_dt_by_pair.get(pk, datetime.min),
                                )
                            else:
                                eff_dt = datetime.min
                            if pk is not None:
                                if pk not in rev_dt_by_pair or eff_dt > rev_dt_by_pair[pk]:
                                    rev_dt_by_pair[pk] = eff_dt
                                _note_pair_ca_dt(pk, eff_dt)
                        elif kind_v == "ca_settled":
                            pk = _ev_pair(obj_v)
                            if dt_v is not None:
                                eff_dt = dt_v
                            elif pk is not None:
                                eff_dt = max(
                                    applied_dt_by_pair.get(pk, datetime.min),
                                    rev_dt_by_pair.get(pk, datetime.min),
                                    set_dt_by_pair.get(pk, datetime.min),
                                )
                            else:
                                eff_dt = datetime.min
                            if pk is not None:
                                if pk not in set_dt_by_pair or eff_dt > set_dt_by_pair[pk]:
                                    set_dt_by_pair[pk] = eff_dt
                                _note_pair_ca_dt(pk, eff_dt)
                        else:
                            eff_dt = dt_v if dt_v is not None else datetime.min
                        resolved.append((eff_dt, grp_v, idx_v, kind_v, obj_v))

                    for grp_v, idx_v, kind_v, obj_v in deferred_meta:
                        pk_m, sym_m = _meta_pair_and_sym(obj_v)
                        if pk_m is not None and pk_m in pair_max_ca_dt:
                            ca_meta_dt = pair_max_ca_dt[pk_m]
                        elif sym_m and sym_m in sym_max_ca_dt:
                            ca_meta_dt = sym_max_ca_dt[sym_m]
                        else:
                            ca_meta_dt = meta_default_dt
                        resolved.append((ca_meta_dt, grp_v, idx_v, kind_v, obj_v))
                    return resolved

                pre_events = _resolve_phase_events(raw_pre_events, meta_default_dt=datetime.min)
                post_events = _resolve_phase_events(raw_post_events, meta_default_dt=datetime.max)

                def _norm_f8_for_key(raw_f8_obj: Mapping[str, Any]) -> dict[str, Any]:
                    norm_o = dict(raw_f8_obj)
                    if norm_o.get("top7_triggered") is None and isinstance(norm_o.get("top7"), Mapping):
                        t7_s = norm_o["top7"]
                        if t7_s.get("triggered") is not None:
                            norm_o["top7_triggered"] = bool(t7_s["triggered"])
                    if norm_o.get("open_down_triggered") is None and isinstance(
                        norm_o.get("breadth"), Mapping
                    ):
                        br_s = norm_o["breadth"]
                        if br_s.get("triggered") is not None:
                            norm_o["open_down_triggered"] = bool(br_s["triggered"])
                    return norm_o

                pre_f8_superseded_dt: datetime | None = None
                pre_f8_wl_superseded_dt: datetime | None = None

                def _run_ordered_events(
                    ev_list: list[tuple[datetime, int, int, str, Mapping[str, Any]]],
                    *,
                    record_pre_f8_supersede: bool = False,
                ) -> None:
                    nonlocal last_f8_key, last_f8_wl_key, pre_f8_superseded_dt, pre_f8_wl_superseded_dt
                    nonlocal f8_timeout_0935_applied, f8_timeout_0940_applied
                    ev_list.sort(key=lambda x: (x[0], x[1], x[2]))
                    for _ts, _grp, _idx, ev_kind, ev_obj in ev_list:
                        if ev_kind == "ca_applied":
                            _replay_single_ca_applied(broker, ev_obj, trading_day)
                        elif ev_kind == "ca_revised":
                            _replay_single_ca_revised(broker, ev_obj, trading_day)
                        elif ev_kind == "ca_settled":
                            _replay_single_ca_settled(
                                broker,
                                ev_obj,
                                trading_day,
                                unverifiable_notes=replay_unverifiable_notes,
                            )
                        elif ev_kind == "ca_meta":
                            _replay_ca_metadata_transition(broker, ev_obj)
                        elif ev_kind == "ma_checkpoint":
                            _replay_single_ma_checkpoint(broker, ev_obj)
                        elif ev_kind == "external_action":
                            _replay_single_external_action(
                                broker,
                                ev_obj,
                                trading_day,
                                unverifiable_notes=replay_unverifiable_notes,
                                extra_stock_slippage_bps=extra_stock_slippage_bps,
                                stressed_slippage_state=stressed_slippage_state,
                            )
                            act_name_e = str(ev_obj.get("action") or "").strip()
                            act_payload_e = (
                                ev_obj.get("payload")
                                if isinstance(ev_obj.get("payload"), Mapping)
                                else {}
                            )
                            # C4-3 + R13-C3 + R14-C1 + R16-C2: Keep `last_f8_key` / `last_f8_wl_key` aligned
                            # with F8 actions already applied inside `external_actions` so stale
                            # top-level `f8_snapshot`/`f8_watchlist` cannot clobber them back, while still
                            # preserving newer post-action watchlists inside the same downsampled minute.
                            if act_name_e == "sync_signals":
                                if (
                                    isinstance(act_payload_e.get("f8_watchlist"), Mapping)
                                    and act_payload_e.get("f8_watchlist")
                                ):
                                    last_f8_wl_key = json.dumps(
                                        dict(act_payload_e["f8_watchlist"]),
                                        sort_keys=True,
                                        ensure_ascii=False,
                                    )
                                    if record_pre_f8_supersede:
                                        eff_swl_dt = _ts if _ts != datetime.min else tick_clock
                                        if pre_f8_wl_superseded_dt is None or eff_swl_dt > pre_f8_wl_superseded_dt:
                                            pre_f8_wl_superseded_dt = eff_swl_dt
                                raw_sync_f8 = act_payload_e.get("f8_snapshot")
                                if (
                                    isinstance(raw_sync_f8, Mapping)
                                    and raw_sync_f8
                                    and str(raw_sync_f8.get("trading_date") or day_iso) == day_iso
                                ):
                                    last_f8_key = json.dumps(
                                        _norm_f8_for_key(raw_sync_f8),
                                        sort_keys=True,
                                        ensure_ascii=False,
                                    )
                                    if record_pre_f8_supersede:
                                        eff_s_dts = [
                                            d
                                            for d in (
                                                _ts if _ts != datetime.min else None,
                                                _parse_naive_dt(raw_sync_f8.get("evaluated_at")),
                                            )
                                            if d is not None
                                        ]
                                        eff_s_dt = max(eff_s_dts) if eff_s_dts else tick_clock
                                        if pre_f8_superseded_dt is None or eff_s_dt > pre_f8_superseded_dt:
                                            pre_f8_superseded_dt = eff_s_dt
                                else:
                                    last_f8_key = None
                                    if record_pre_f8_supersede and act_payload_e.get(
                                        "clear_stale_f8_snapshot"
                                    ):
                                        eff_c_dt = _ts if _ts != datetime.min else tick_clock
                                        if pre_f8_superseded_dt is None or eff_c_dt > pre_f8_superseded_dt:
                                            pre_f8_superseded_dt = eff_c_dt
                            elif act_name_e == "apply_open_sentiment_scale":
                                if (
                                    isinstance(act_payload_e.get("f8_watchlist"), Mapping)
                                    and act_payload_e.get("f8_watchlist")
                                ):
                                    last_f8_wl_key = json.dumps(
                                        dict(act_payload_e["f8_watchlist"]),
                                        sort_keys=True,
                                        ensure_ascii=False,
                                    )
                                    if record_pre_f8_supersede:
                                        eff_awl_dt = _ts if _ts != datetime.min else tick_clock
                                        if pre_f8_wl_superseded_dt is None or eff_awl_dt > pre_f8_wl_superseded_dt:
                                            pre_f8_wl_superseded_dt = eff_awl_dt
                                raw_act_f8 = act_payload_e.get("f8_snapshot")
                                if (
                                    isinstance(raw_act_f8, Mapping)
                                    and raw_act_f8
                                    and str(
                                        raw_act_f8.get("trading_date")
                                        or act_payload_e.get("trading_date")
                                        or day_iso
                                    )
                                    == day_iso
                                ):
                                    last_f8_key = json.dumps(
                                        _norm_f8_for_key(raw_act_f8),
                                        sort_keys=True,
                                        ensure_ascii=False,
                                    )
                                    if record_pre_f8_supersede:
                                        eff_a_dts = [
                                            d
                                            for d in (
                                                _ts if _ts != datetime.min else None,
                                                _parse_naive_dt(act_payload_e.get("now_time")),
                                                _parse_naive_dt(raw_act_f8.get("evaluated_at")),
                                            )
                                            if d is not None
                                        ]
                                        eff_a_dt = max(eff_a_dts) if eff_a_dts else tick_clock
                                        if pre_f8_superseded_dt is None or eff_a_dt > pre_f8_superseded_dt:
                                            pre_f8_superseded_dt = eff_a_dt
                                else:
                                    last_f8_key = None
                            elif act_name_e == "clear_open_sentiment_brake":
                                raw_wl_cl = act_payload_e.get("f8_watchlist")
                                if isinstance(raw_wl_cl, Mapping) and raw_wl_cl:
                                    last_f8_wl_key = json.dumps(
                                        dict(raw_wl_cl),
                                        sort_keys=True,
                                        ensure_ascii=False,
                                    )
                                    if record_pre_f8_supersede:
                                        eff_clwl_dt = _ts if _ts != datetime.min else tick_clock
                                        if pre_f8_wl_superseded_dt is None or eff_clwl_dt > pre_f8_wl_superseded_dt:
                                            pre_f8_wl_superseded_dt = eff_clwl_dt
                                last_f8_key = None
                                if record_pre_f8_supersede:
                                    eff_cl_dt = _ts if _ts != datetime.min else tick_clock
                                    if pre_f8_superseded_dt is None or eff_cl_dt > pre_f8_superseded_dt:
                                        pre_f8_superseded_dt = eff_cl_dt
                            elif act_name_e == "reset_account":
                                last_f8_key = None
                                last_f8_wl_key = None
                                f8_timeout_0935_applied = False
                                f8_timeout_0940_applied = False
                                if record_pre_f8_supersede:
                                    eff_r_dt = _ts if _ts != datetime.min else tick_clock
                                    if pre_f8_wl_superseded_dt is None or eff_r_dt > pre_f8_wl_superseded_dt:
                                        pre_f8_wl_superseded_dt = eff_r_dt
                                    if pre_f8_superseded_dt is None or eff_r_dt > pre_f8_superseded_dt:
                                        pre_f8_superseded_dt = eff_r_dt

                _run_ordered_events(pre_events, record_pre_f8_supersede=True)

                # L06 + R9-C10 + R15-C4 + R16-C2: Restore recorded intraday Top-7 watchlist changes
                # BEFORE writing `open_sentiment_brake_last` and reset `last_f8_key` so any matching
                # snapshot re-evaluates cleanly under the updated watchlist — suppressing stale
                # top-level `f8_watchlist` while preserving newer post-action watchlists!
                f8_wl = tick.get("f8_watchlist")
                if isinstance(f8_wl, Mapping):
                    wl_at_dt = _parse_naive_dt(tick.get("f8_watchlist_at"))
                    if pre_f8_wl_superseded_dt is not None and (
                        wl_at_dt is None or wl_at_dt <= pre_f8_wl_superseded_dt
                    ):
                        f8_wl = None
                if isinstance(f8_wl, Mapping):
                    wl_key_now = json.dumps(dict(f8_wl), sort_keys=True, ensure_ascii=False)
                    if wl_key_now != last_f8_wl_key:
                        broker.set_metadata(
                            "open_sentiment_top7_watchlist",
                            json.dumps(dict(f8_wl), ensure_ascii=False),
                        )
                        # R32-A2/B2: Mirror `dashboard.py` invalidation of stale mismatched
                        # `open_sentiment_brake_last` when watchlist updates on a non-import scan!
                        if hasattr(broker, "get_metadata") and hasattr(broker, "delete_metadata"):
                            try:
                                cur_b_raw = broker.get_metadata("open_sentiment_brake_last")
                                cur_b_obj = json.loads(cur_b_raw) if cur_b_raw else None
                            except (TypeError, ValueError, json.JSONDecodeError):
                                cur_b_obj = None
                            if isinstance(cur_b_obj, Mapping) and cur_b_obj:
                                new_fp_wl = watchlist_fingerprint(f8_wl)
                                new_as_wl = str(f8_wl.get("as_of") or "")[:10]
                                cur_t7_b = cur_b_obj.get("top7")
                                cur_fp_b = str(
                                    cur_b_obj.get("watchlist_fingerprint")
                                    or (cur_t7_b.get("watchlist_fingerprint") if isinstance(cur_t7_b, Mapping) else "")
                                    or ""
                                )
                                cur_as_b = str(
                                    cur_b_obj.get("watchlist_as_of")
                                    or (cur_t7_b.get("watchlist_as_of") if isinstance(cur_t7_b, Mapping) else "")
                                    or ""
                                )[:10]
                                if (new_fp_wl and cur_fp_b != new_fp_wl) or (new_as_wl and cur_as_b != new_as_wl):
                                    broker.delete_metadata("open_sentiment_brake_last")
                        last_f8_wl_key = wl_key_now
                        last_f8_key = None

                f8 = tick.get("f8_snapshot")
                if isinstance(f8, dict) and str(f8.get("trading_date") or "") == day_iso:
                    top_f8_eval_dt = _parse_naive_dt(f8.get("evaluated_at"))
                    if pre_f8_superseded_dt is not None:
                        cutoff_sec_r = pre_f8_superseded_dt.replace(microsecond=0)
                        f8_at_dt = _parse_naive_dt(tick.get("f8_snapshot_at"))
                        if (
                            top_f8_eval_dt is None
                            or top_f8_eval_dt < cutoff_sec_r
                            or (
                                top_f8_eval_dt == cutoff_sec_r
                                and (f8_at_dt is None or f8_at_dt <= pre_f8_superseded_dt)
                            )
                        ):
                            f8 = None
                if isinstance(f8, dict) and str(f8.get("trading_date") or "") == day_iso:
                    f8_norm = _norm_f8_for_key(f8)
                    t7_first_iso_r = str(f8_norm.get("top7_first_ready_at") or "").strip()
                    if t7_first_iso_r:
                        wl_fp_r = str(
                            f8_norm.get("watchlist_fingerprint")
                            or (f8_norm.get("top7") or {}).get("watchlist_fingerprint")
                            or ""
                        ).strip()
                        t7_rk_r = (
                            f"open_sentiment_top7_ready:{day_iso}:{wl_fp_r}"
                            if wl_fp_r
                            else f"open_sentiment_top7_ready:{day_iso}"
                        )
                        if broker.get_metadata(t7_rk_r) is None:
                            broker.set_metadata(t7_rk_r, t7_first_iso_r)
                    f8_key = json.dumps(f8_norm, sort_keys=True, ensure_ascii=False)
                    f8_complete_r = bool(f8_norm.get("complete"))
                    f8_t7_avail_r = bool((f8_norm.get("top7") or {}).get("available"))
                    f8_br_avail_r = bool((f8_norm.get("breadth") or {}).get("available"))
                    # R32-B7: On HTTP-straddle ticks (e.g. start_now=09:34:55 -> post_now=09:35:02
                    # or 09:39:55 -> 09:40:02) where live `_run_open_sentiment_guard` ran BEFORE quote
                    # HTTP at `start_now` (already in continuous matching) and did NOT re-run at `post_now`,
                    # evaluate F8 timeout clock at `start_now` (not `post_now`) so replay matches live!
                    f8_eval_clock_r = tick_clock
                    start_dt_r = _parse_naive_dt(tick.get("start_now"))
                    if (
                        tick.get("matching_open")
                        and start_dt_r is not None
                        and start_dt_r.date() == trading_day
                        and order_matching_session_open(start_dt_r)
                        and start_dt_r < tick_clock
                    ):
                        f8_eval_dt_chk = _parse_naive_dt(f8_norm.get("evaluated_at"))
                        if f8_key != last_f8_key and f8_eval_dt_chk is not None and f8_eval_dt_chk.date() == trading_day:
                            f8_eval_clock_r = max(start_dt_r, min(f8_eval_dt_chk, tick_clock))
                        else:
                            f8_eval_clock_r = start_dt_r
                    tick_hhmm_r = (
                        f8_eval_clock_r.hour * 100 + f8_eval_clock_r.minute
                        if f8_eval_clock_r.date() == trading_day
                        else 0
                    )
                    crossed_0935_r = bool(
                        not f8_complete_r
                        and not f8_t7_avail_r
                        and not f8_br_avail_r
                        and tick_hhmm_r >= 935
                        and not f8_timeout_0935_applied
                    )
                    crossed_0940_r = bool(
                        not f8_complete_r
                        and not f8_t7_avail_r
                        and tick_hhmm_r >= 940
                        and not f8_timeout_0940_applied
                    )
                    if f8_key != last_f8_key or crossed_0935_r or crossed_0940_r:
                        if f8_key != last_f8_key:
                            broker.set_metadata(
                                "open_sentiment_brake_last",
                                json.dumps(f8_norm, ensure_ascii=False),
                            )
                            last_f8_key = f8_key
                        if hasattr(broker, "apply_open_sentiment_scale"):
                            f8_now_r = f8_eval_clock_r
                            if tick.get("close_mark_only") and not tick.get("matching_open"):
                                f8_eval_r = _parse_naive_dt(f8_norm.get("evaluated_at"))
                                if (
                                    f8_eval_r is not None
                                    and f8_eval_r.date() == trading_day
                                    and f8_eval_r.hour < 15
                                ):
                                    f8_now_r = f8_eval_r
                            tok_f8 = replay_time.set(f8_now_r) if f8_now_r != tick_clock else None
                            try:
                                broker.apply_open_sentiment_scale(
                                    trading_day, f8_norm, now_time=f8_now_r
                                )
                            finally:
                                if tok_f8 is not None:
                                    replay_time.reset(tok_f8)
                        if crossed_0935_r:
                            f8_timeout_0935_applied = True
                        if crossed_0940_r:
                            f8_timeout_0940_applied = True

                post_ref = raw_post_now or tick_clock
                if not tick.get("matching_open"):
                    # Unversioned sessions may contain genuine lunch revaluations. Only a
                    # non-trading quote tick with independently checkable balances qualifies.
                    lunch_quotes = bool(
                        quotes_map and _in_lunch_interval(post_ref)
                        and not tick.get("external_actions") and not tick.get("ma_checkpoint")
                        and not tick.get("new_trades") and not tick.get("close_mark_only")
                        and not post_events
                    )
                    pre_lunch, post_lunch = tick.get("pre_state"), tick.get("post_state")
                    legacy_lunch = bool(
                        lunch_quotes and "lunch_marks" not in tick
                        and _legacy_lunch_revaluation(pre_lunch, post_lunch)
                    )
                    check_lunch = lunch_quotes and check_intraday_state and has_recorder_schema
                    if check_lunch:
                        _check_recorded_state_block("pre_state", tick, pre_lunch, _read_replay_brief_state())
                    _apply_replay_causal_display_marks(
                        broker,
                        quotes_map,
                        ref_now=post_ref,
                        matching_open=False,
                        legacy_lunch=legacy_lunch,
                    )
                    if check_lunch:
                        _check_recorded_state_block("post_state", tick, post_lunch, _read_replay_brief_state())
                    if post_events:
                        _run_ordered_events(post_events)
                    continue
                # L01: `close_mark_only` MUST NEVER bypass intraday state checks on `matching_open=True` ticks,
                # and setting `close_mark_only=True` on a `matching_open=True` tick is itself a recording tamper!
                if (
                    extra_stock_slippage_bps == 0.0
                    and lag_seconds == 0.0
                    and drop_every_n == 0
                    and tick.get("close_mark_only")
                ):
                    intraday_state_mismatches += 1
                    if first_intraday_state_mismatch is None:
                        first_intraday_state_mismatch = {
                            "tick_seq": tick.get("tick_seq"),
                            "post_now": tick.get("post_now"),
                            "phase": "pre_state",
                            "reason": "close_mark_only_on_matching_tick",
                        }
                if check_intraday_state:
                    _check_recorded_state_block(
                        "pre_state", tick, tick.get("pre_state"), _read_replay_brief_state()
                    )
                if tick.get("dynamic_symbol_order") and hasattr(broker, "realtime_symbol_sort_key_map"):
                    prio_map = broker.realtime_symbol_sort_key_map()
                    ordered = sorted(
                        quotes_map.keys(),
                        key=lambda s: (prio_map.get(_canon_sym(s), (4, 0)), str(s)),
                    )
                else:
                    ordered = list(tick.get("ordered_symbols") or quotes_map.keys())
                canon_quotes_map: dict[str, Any] = {}
                for _qk, _qv in quotes_map.items():
                    _ck = _canon_sym(_qk)
                    if _ck and _ck not in canon_quotes_map:
                        canon_quotes_map[_ck] = _qv
                # Pre-register valid same-batch T+0 ETF quotes before stock buy liquidation (E7 + R7-C1).
                reg_etf_fn = getattr(broker, "register_realtime_etf_quote", None)
                if callable(reg_etf_fn):
                    for sym in ordered:
                        c_sym = _canon_sym(sym)
                        if not c_sym or not is_t0_etf_symbol(c_sym):
                            continue
                        q = quotes_map.get(sym)
                        if not isinstance(q, dict):
                            q = canon_quotes_map.get(c_sym)
                        if not isinstance(q, dict):
                            continue
                        etf_can_prereg = (
                            bool(q.get("etf_preregistered"))
                            if "etf_preregistered" in q
                            else bool(q.get("matching_valid", True))
                        )
                        if not etf_can_prereg:
                            continue
                        raw_ltt = q.get("last_trade_time")
                        if not raw_ltt:
                            continue
                        base_naive = _parse_naive_dt(raw_ltt)
                        if (
                            base_naive is None
                            or not order_matching_session_open(base_naive)
                            or is_stock_closing_call_auction(base_naive, c_sym)
                        ):
                            continue
                        try:
                            qt = datetime.fromisoformat(str(raw_ltt))
                        except ValueError:
                            continue
                        px = _safe_float(q.get("price"))
                        if px <= 0:
                            continue
                        prev_c = _safe_float(q.get("prev_close"))
                        open_px = _safe_float(q.get("open"))
                        hi_e = _safe_float(q.get("high"))
                        lo_e = _safe_float(q.get("low"))
                        vol_e = _safe_float(q.get("volume"))
                        amt_e = _safe_float(q.get("amount"))
                        reg_kw_la: dict[str, Any] = {
                            "name": q.get("name"),
                            "quote_source": str(q.get("source") or ""),
                            "quoted_at": qt,
                            "previous_close": prev_c if prev_c > 0 else None,
                            "open_price": open_px if open_px > 0 else None,
                            "high_price": hi_e if hi_e > 0 else None,
                            "low_price": lo_e if lo_e > 0 else None,
                            "volume": vol_e if vol_e > 0 else None,
                            "amount": amt_e if amt_e > 0 else None,
                            "is_st": "ST" in "".join(str(q.get("name") or "").upper().split()),
                        }
                        try:
                            reg_etf_fn(c_sym, px, **reg_kw_la)
                        except TypeError:
                            for _ek in ("high_price", "low_price", "volume", "amount", "quote_source", "name"):
                                reg_kw_la.pop(_ek, None)
                            reg_etf_fn(c_sym, px, **reg_kw_la)
                processed_syms: set[str] = set()
                for sym in ordered:
                    c_sym = _canon_sym(sym)
                    if not c_sym:
                        continue
                    q = quotes_map.get(sym)
                    if not isinstance(q, dict):
                        q = canon_quotes_map.get(c_sym)
                    if not isinstance(q, dict):
                        continue
                    if not q.get("matching_valid", True):
                        continue
                    raw_ltt = q.get("last_trade_time")
                    if not raw_ltt:
                        continue
                    base_naive = _parse_naive_dt(raw_ltt)
                    if base_naive is None or not order_matching_session_open(base_naive):
                        continue
                    if is_stock_closing_call_auction(base_naive, c_sym):
                        continue
                    try:
                        qt = datetime.fromisoformat(str(raw_ltt))
                    except ValueError:
                        continue
                    px = _safe_float(q.get("price"))
                    if px <= 0:
                        continue
                    prev_c = _safe_float(q.get("prev_close"))
                    has_open_key = "open" in q and q.get("open") is not None
                    open_px = _safe_float(q.get("open")) if has_open_key else None
                    high_px = _safe_float(q.get("high"))
                    low_px = _safe_float(q.get("low"))
                    # R32-B4: Preserve `open_px=None` faithfully (do NOT rewrite `None` to `0.0`
                    # when `buy_matching_valid=False`) so R26-B5 `verified_daily_open` matches live!
                    vwap_val = q.get("vwap")
                    if vwap_val is None:
                        vwap_val = _quote_vwap(q)
                    vwap_parsed = _safe_float(vwap_val, 0.0)
                    vwap_clean = vwap_parsed if vwap_parsed > 0 else None
                    prev_last_quote_map = dict(getattr(broker, "_last_quote_time_by_symbol", {}))
                    prev_last_stats_map = {
                        k: dict(v)
                        for k, v in getattr(broker, "_last_quote_stats_by_symbol", {}).items()
                        if isinstance(v, Mapping)
                    }
                    has_etf_quotes = hasattr(broker, "_etf_quotes")
                    prev_etf_quotes = (
                        dict(getattr(broker, "_etf_quotes", {})) if has_etf_quotes else None
                    )
                    has_etf_hist = hasattr(broker, "_etf_quote_history")
                    prev_etf_hist = (
                        {
                            k: list(v)
                            for k, v in getattr(broker, "_etf_quote_history", {}).items()
                        }
                        if has_etf_hist
                        else None
                    )
                    has_etf_halt = hasattr(broker, "_etf_halt_ts_by_symbol")
                    prev_etf_halt = (
                        dict(getattr(broker, "_etf_halt_ts_by_symbol", {}))
                        if has_etf_halt
                        else None
                    )
                    has_trace = hasattr(broker, "delayed_fill_trace")
                    prev_trace_len = len(broker.delayed_fill_trace) if has_trace else None
                    prev_trig_vis = getattr(broker, "_current_trigger_vis_dt", None)
                    if isinstance(broker, _DelayedStressBroker):
                        q_recv_dt = _parse_naive_dt(q.get("received_at"))
                        if q_recv_dt is not None:
                            broker._current_trigger_vis_dt = max(base_naive, q_recv_dt)
                        elif raw_post_now is not None:
                            broker._current_trigger_vis_dt = max(base_naive, raw_post_now)
                        else:
                            broker._current_trigger_vis_dt = base_naive
                    try:
                        dec_dt_r = _parse_naive_dt(q.get("decision_at")) or raw_post_now
                        proc_kwargs_r: dict[str, Any] = {
                            "quote_source": str(q.get("source") or ""),
                            "quoted_at": qt,
                            "previous_close": prev_c if prev_c > 0 else None,
                            "open_price": open_px,
                            "high_price": high_px if high_px > 0 else None,
                            "low_price": low_px if low_px > 0 else None,
                            "volume": (_safe_float(q.get("volume")) if _safe_float(q.get("volume")) > 0 else None),
                            "amount": (_safe_float(q.get("amount")) if _safe_float(q.get("amount")) > 0 else None),
                            "vwap": vwap_clean,
                            "is_st": "ST" in "".join(str(q.get("name") or "").upper().split()),
                            "is_delisting": bool(q.get("is_delisting")) or ("退" in str(q.get("name") or "")),
                            "decision_at": dec_dt_r,
                        }
                        if "name" in q:
                            proc_kwargs_r["name"] = q.get("name")
                        try:
                            broker.process_realtime_quote(
                                c_sym,
                                px,
                                **proc_kwargs_r,
                            )
                        except TypeError:
                            proc_kwargs_r.pop("quote_source", None)
                            proc_kwargs_r.pop("volume", None)
                            proc_kwargs_r.pop("amount", None)
                            broker.process_realtime_quote(
                                c_sym,
                                px,
                                **proc_kwargs_r,
                            )
                        processed_syms.add(c_sym)
                    except (_DelayedQuoteUnavailable, _DelayedFillBlocked):
                        # Transaction rolled back cleanly by SQLite context manager; also restore
                        # in-memory clock/ETF caches and truncate any rolled-back fill traces.
                        if hasattr(broker, "_last_quote_time_by_symbol"):
                            broker._last_quote_time_by_symbol = prev_last_quote_map
                        if hasattr(broker, "_last_quote_stats_by_symbol"):
                            broker._last_quote_stats_by_symbol = prev_last_stats_map
                        if has_etf_quotes:
                            broker._etf_quotes = prev_etf_quotes
                        elif hasattr(broker, "_etf_quotes"):
                            broker._etf_quotes = {}
                        if has_etf_hist:
                            broker._etf_quote_history = prev_etf_hist
                        elif hasattr(broker, "_etf_quote_history"):
                            broker._etf_quote_history = {}
                        if has_etf_halt:
                            broker._etf_halt_ts_by_symbol = prev_etf_halt
                        elif hasattr(broker, "_etf_halt_ts_by_symbol"):
                            broker._etf_halt_ts_by_symbol = {}
                        if has_trace and prev_trace_len is not None:
                            del broker.delayed_fill_trace[prev_trace_len:]
                        continue
                    finally:
                        if isinstance(broker, _DelayedStressBroker):
                            broker._current_trigger_vis_dt = prev_trig_vis
                if post_events:
                    _run_ordered_events(post_events)
                _apply_replay_causal_display_marks(
                    broker,
                    quotes_map,
                    ref_now=post_ref,
                    matching_open=True,
                    skip_symbols=processed_syms,
                )
                # L01 / N08: Verify per-tick `post_state` on ALL `matching_open=True` ticks (NEVER bypassed by
                # `close_mark_only`) so injected midday anomalies NEVER hide behind closing balance!
                if check_intraday_state:
                    _check_recorded_state_block(
                        "post_state", tick, tick.get("post_state"), _read_replay_brief_state()
                    )
            finally:
                replay_time.reset(tok)

        if state_ro_conn is not None:
            state_ro_conn.close()
        summary = _load_day_trades_and_summary(tmp_db, day_iso, is_replay_db=True)
        summary["missing_post_now_ticks"] = missing_post_now_ticks
        summary["intraday_cash_mismatches"] = intraday_cash_mismatches
        summary["first_intraday_cash_mismatch"] = first_intraday_cash_mismatch
        summary["intraday_state_mismatches"] = intraday_state_mismatches
        summary["first_intraday_state_mismatch"] = first_intraday_state_mismatch
        summary["missing_state_ticks"] = missing_state_ticks
        summary["first_missing_state_tick"] = first_missing_state_tick
        summary["replay_unverifiable_reasons"] = sorted(set(replay_unverifiable_notes))
        if isinstance(broker, _DelayedStressBroker):
            summary["delayed_fill_trace"] = list(broker.delayed_fill_trace)
            summary["delayed_quote_hits"] = len(broker.delayed_fill_trace)
            summary["delayed_quote_missing_fills"] = list(broker.missing_delayed_fills)
            summary["delayed_blocked_fills"] = list(broker.delayed_blocked_fills)
            summary["delayed_quote_missing_symbols"] = sorted(
                {str(m["symbol"]) for m in broker.missing_delayed_fills}
            )
        del broker
        gc.collect()
        return summary


def _in_lunch_interval(ref: datetime) -> bool:
    return is_cn_trading_day(ref.date()) and (11, 30, 0, 0) < (
        ref.hour, ref.minute, ref.second, ref.microsecond
    ) < (13, 0, 0, 0)


def _legacy_lunch_revaluation(before: Any, after: Any) -> bool:
    """Identify the old policy by a stock/ETF-only mark change, never by calendar date.

    This merely selects which quote rules to run. It grants no authority to the
    recorded price or balance. The replay still checks both sides of the tick.
    """
    if not isinstance(before, Mapping) or not isinstance(after, Mapping):
        return False
    try:
        if any(float(before[k]) != float(after[k]) for k in
               ("cash", "dividend_receivable", "position_count", "pending_count")):
            return False
        etf, stock, equity = (
            float(after[k]) - float(before[k]) for k in ("etf_mv", "stock_mv", "equity")
        )
        return bool((etf or stock) and abs(etf + stock - equity) <= .021)
    except (KeyError, ValueError, TypeError, OverflowError):
        return False


def _apply_replay_causal_display_marks(
    broker: PaperBroker,
    quotes_map: Mapping[str, Any],
    *,
    ref_now: datetime,
    matching_open: bool,
    skip_symbols: set[str] | None = None,
    legacy_lunch: bool = False,
) -> None:
    """Mirror `dashboard._apply_causal_display_marks` during live-poll replay so EOD marks align."""
    if not quotes_map or not hasattr(broker, "position_symbols") or not hasattr(broker, "mark_to_market"):
        return
    pos_syms = {_canon_sym(s) for s in broker.position_symbols() if _canon_sym(s)}
    if not pos_syms:
        return
    skip = {_canon_sym(s) for s in (skip_symbols or ()) if _canon_sym(s)}
    ref_naive = (
        ref_now.astimezone(timezone(timedelta(hours=8))).replace(tzinfo=None)
        if ref_now.tzinfo is not None
        else ref_now
    )
    if _in_lunch_interval(ref_naive) and not (legacy_lunch and not matching_open):
        return
    buckets: dict[str, dict[str, float]] = {}
    close_quotes: dict[str, RealtimeQuote] = {}
    sources: dict[str, str] = {}
    for raw_sym, q in quotes_map.items():
        if not isinstance(q, Mapping):
            continue
        sym = _canon_sym(raw_sym)
        if not sym or sym not in pos_syms or sym in skip:
            continue
        px = _safe_float(q.get("price"))
        q_hi = _safe_float(q.get("high"))
        q_lo = _safe_float(q.get("low"))
        q_prev = _safe_float(
            q.get("prev_close") if q.get("prev_close") is not None else q.get("previous_close")
        )
        q_open = _safe_float(q.get("open"))
        if px <= 0:
            continue
        if q_hi > 0 and q_lo > 0 and q_hi + 1e-4 < q_lo:
            continue
        if (q_hi > 0 and px > q_hi + 1e-4) or (q_lo > 0 and px < q_lo - 1e-4):
            continue
        if q_prev > 0:
            probe_q = RealtimeQuote(
                symbol=sym,
                name=str(q.get("name") or sym),
                price=px,
                pct_change=_safe_float(q.get("pct_change")),
                open=q_open,
                high=q_hi,
                low=q_lo,
                previous_close=q_prev,
                volume=_safe_float(q.get("volume")),
                amount=_safe_float(q.get("amount")),
                last_trade_time=str(q.get("last_trade_time") or ""),
                received_at=str(q.get("received_at") or ""),
                source=str(q.get("source") or ""),
            )
            if not _quote_fields_within_band(probe_q, ref_naive.date()):
                continue
        if sym == "511010":
            if q_prev <= 0:
                continue
            if abs(px / q_prev - 1.0) > 0.025 or (
                matching_open and q_open > 0 and abs(q_open / q_prev - 1.0) > 0.025
            ):
                continue
        if (
            not matching_open
            and is_cn_trading_day(ref_naive.date())
            and (ref_naive.hour, ref_naive.minute) >= (15, 0)
            and q_prev <= 0
        ):
            continue
        q_vol = _safe_float(q.get("volume"))
        recv_dt = _parse_naive_dt(q.get("received_at"))
        raw_ltt = q.get("last_trade_time")
        mark_ts: str | None = None
        if raw_ltt:
            q_dt = _parse_naive_dt(raw_ltt)
            if q_dt is None or q_dt > ref_naive:
                continue
            if recv_dt is not None and recv_dt.date() == ref_naive.date() and q_dt > recv_dt:
                continue
            q_hmsu = (q_dt.hour, q_dt.minute, q_dt.second, q_dt.microsecond)
            trading_ref_r = is_cn_trading_day(ref_naive.date())
            if trading_ref_r:
                if q_hmsu < (9, 25, 0, 0) or q_prev <= 0:
                    continue
                if ref_naive.hour >= 15:
                    if not valid_close_mark(broker, probe_q, ref_naive):
                        continue
                    close_quotes[sym] = probe_q
                if q_dt.date() < ref_naive.date() or q_vol <= 0.0:
                    continue
                if (
                    (14, 57, 0, 0) < q_hmsu < (15, 0, 0, 0)
                    and is_stock_closing_call_auction(q_dt, sym)
                ):
                    continue
            if not matching_open:
                if q_dt.date() < ref_naive.date() or q_vol <= 0.0:
                    continue
                if (
                    trading_ref_r
                    and (ref_naive.hour, ref_naive.minute) >= (15, 0)
                    and q_hmsu < (15, 0, 0, 0)
                ):
                    continue
                if (
                    (14, 57, 0, 0) < q_hmsu < (15, 0, 0, 0)
                    and is_stock_closing_call_auction(q_dt, sym)
                ):
                    continue
            mark_ts = q_dt.isoformat(timespec="seconds")
        elif is_cn_trading_day(ref_naive.date()) or not matching_open:
            continue
        elif recv_dt is not None:
            mark_ts = min(recv_dt, ref_naive).isoformat(timespec="seconds")
        else:
            mark_ts = ref_naive.isoformat(timespec="seconds")
        buckets.setdefault(mark_ts, {})[sym] = px
        sources[sym] = str(q.get("source") or "realtime_display")
    for mark_ts, valid_prices in sorted(buckets.items()):
        broker.mark_to_market(
            valid_prices, marked_at=mark_ts, sources={s: sources[s] for s in valid_prices},
            **({"close_quotes": close_quotes} if close_quotes else {}),
        )


def _find_first_divergence(
    ref: Mapping[str, Any],
    cand: Mapping[str, Any],
    *,
    check_timestamps: bool = True,
    check_positions: bool = True,
    check_orders: bool = True,
) -> dict[str, Any] | None:
    ref_trades = list(ref.get("trades") or [])
    cand_trades = list(cand.get("trades") or [])
    cash_delta = round(float(cand["cash"]) - float(ref["cash"]), 2)
    equity_delta = round(float(cand["equity"]) - float(ref["equity"]), 2)
    missing_delayed = list(cand.get("delayed_quote_missing_fills") or [])
    ref_contradictions = list(ref.get("ledger_contradictions") or [])
    if ref_contradictions:
        return {
            "kind": "ledger_contradiction",
            "contradictions": ref_contradictions,
            "cash_delta": cash_delta,
            "equity_delta": equity_delta,
        }

    n = min(len(ref_trades), len(cand_trades))
    for i in range(n):
        rt, ct = ref_trades[i], cand_trades[i]
        mismatched: list[str] = []
        if str(rt.get("symbol")) != str(ct.get("symbol")):
            mismatched.append("symbol")
        if str(rt.get("side")) != str(ct.get("side")):
            mismatched.append("side")
        if int(rt.get("quantity", 0)) != int(ct.get("quantity", 0)):
            mismatched.append("quantity")
        if abs(float(rt.get("price", 0.0)) - float(ct.get("price", 0.0))) > 1e-4:
            mismatched.append("price")
        if abs(float(rt.get("commission", 0.0)) - float(ct.get("commission", 0.0))) > 0.02:
            mismatched.append("commission")
        if abs(float(rt.get("stamp_duty", 0.0)) - float(ct.get("stamp_duty", 0.0))) > 0.02:
            mismatched.append("stamp_duty")
        if "order_id" in rt and "order_id" in ct and rt.get("order_id") != ct.get("order_id"):
            mismatched.append("order_id")
        if (
            "realized_pnl" in rt
            and "realized_pnl" in ct
            and abs(float(rt.get("realized_pnl", 0.0)) - float(ct.get("realized_pnl", 0.0))) > 0.02
        ):
            mismatched.append("realized_pnl")
        if str(rt.get("strategy") or "") != str(ct.get("strategy") or ""):
            mismatched.append("strategy")
        if str(rt.get("reason") or "") != str(ct.get("reason") or ""):
            mismatched.append("reason")
        if check_timestamps and _norm_ts(rt.get("traded_at")) != _norm_ts(ct.get("traded_at")):
            mismatched.append("traded_at")
        if mismatched:
            return {
                "kind": "trade_mismatch",
                "trade_index": i,
                "mismatched_fields": mismatched,
                "reference": rt,
                "candidate": ct,
                "cash_delta": cash_delta,
                "equity_delta": equity_delta,
            }

    if len(ref_trades) != len(cand_trades):
        extra = ref_trades[n] if len(ref_trades) > n else cand_trades[n]
        if missing_delayed:
            return {
                "kind": "missing_delayed_quote",
                "trade_index": n,
                "ref_count": len(ref_trades),
                "cand_count": len(cand_trades),
                "first_extra_or_missing": extra,
                "missing_delayed_fills": missing_delayed,
                "cash_delta": cash_delta,
                "equity_delta": equity_delta,
            }
        return {
            "kind": "trade_count_mismatch",
            "trade_index": n,
            "ref_count": len(ref_trades),
            "cand_count": len(cand_trades),
            "first_extra_or_missing": extra,
            "cash_delta": cash_delta,
            "equity_delta": equity_delta,
        }

    if missing_delayed:
        return {
            "kind": "missing_delayed_quote",
            "missing_delayed_fills": missing_delayed,
            "cash_delta": cash_delta,
            "equity_delta": equity_delta,
        }

    if abs(cash_delta) > 0.05:
        return {
            "kind": "cash_delta_only" if abs(equity_delta) <= 0.05 else "balance_delta",
            "cash_delta": cash_delta,
            "equity_delta": equity_delta,
        }

    if abs(equity_delta) > 0.05:
        return {
            "kind": "equity_delta_only",
            "cash_delta": cash_delta,
            "equity_delta": equity_delta,
        }

    if check_positions and "positions" in ref and "positions" in cand:
        ref_pos_map = {
            str(p["symbol"]): p
            for p in (ref.get("positions") or [])
            if int(p.get("quantity") or 0) > 0
        }
        cand_pos_map = {
            str(p["symbol"]): p
            for p in (cand.get("positions") or [])
            if int(p.get("quantity") or 0) > 0
        }
        if sorted(ref_pos_map) != sorted(cand_pos_map):
            return {
                "kind": "positions_mismatch",
                "ref_positions": sorted((s, int(p["quantity"])) for s, p in ref_pos_map.items()),
                "cand_positions": sorted((s, int(p["quantity"])) for s, p in cand_pos_map.items()),
                "cash_delta": cash_delta,
                "equity_delta": equity_delta,
            }
        _pos_prot_cols = ("stop_loss", "hard_stop", "trend_trail_stop", "target1", "target2")
        for sym in sorted(ref_pos_map):
            rp, cp = ref_pos_map[sym], cand_pos_map[sym]
            pos_diffs: list[str] = []
            if int(rp["quantity"]) != int(cp["quantity"]):
                pos_diffs.append("quantity")
            if ("avg_cost" in rp) or ("avg_cost" in cp):
                rc = _safe_float(rp.get("avg_cost"))
                cc = _safe_float(cp.get("avg_cost"))
                if (rc > 0 or cc > 0) and abs(rc - cc) > 1e-3:
                    pos_diffs.append("avg_cost")
            if ("last_price" in rp) and ("last_price" in cp):
                rlp = _safe_float(rp.get("last_price"))
                clp = _safe_float(cp.get("last_price"))
                if (rlp > 0 or clp > 0) and abs(rlp - clp) > 1e-3:
                    pos_diffs.append("last_price")
            if ("strategy" in rp) or ("strategy" in cp):
                rs = str(rp.get("strategy") or "")
                cs = str(cp.get("strategy") or "")
                if rs != cs:
                    pos_diffs.append("strategy")
            ref_has_any_prot = any(k in rp for k in _pos_prot_cols)
            for stop_col in _pos_prot_cols:
                both_have_key = (stop_col in rp) and (stop_col in cp)
                either_non_none = (rp.get(stop_col) is not None) or (cp.get(stop_col) is not None)
                if either_non_none and (both_have_key or ref_has_any_prot):
                    if (rp.get(stop_col) is None) != (cp.get(stop_col) is None):
                        pos_diffs.append(stop_col)
                    else:
                        rv = _safe_float(rp.get(stop_col))
                        cv = _safe_float(cp.get(stop_col))
                        if abs(rv - cv) > 1e-3:
                            pos_diffs.append(stop_col)
            # R32-B3: Compare execution-critical intraday position state columns when present on both sides
            for st_col in (
                "breakeven_armed",
                "breakeven_pending_on",
                "target1_hit",
                "opened_at",
                "bear_sub_sleeve",
                "dragon_sub_engine",
                "dragon_touched_lu_day",
                "dragon_unreseal_since",
            ):
                if (st_col in rp) and (st_col in cp):
                    rv_s = rp.get(st_col)
                    cv_s = cp.get(st_col)
                    if st_col in ("breakeven_armed", "target1_hit"):
                        if int(rv_s or 0) != int(cv_s or 0):
                            pos_diffs.append(st_col)
                    elif str(rv_s or "") != str(cv_s or ""):
                        pos_diffs.append(st_col)
            if pos_diffs:
                return {
                    "kind": "positions_mismatch",
                    "symbol": sym,
                    "mismatched_fields": pos_diffs,
                    "ref_position": dict(rp),
                    "cand_position": dict(cp),
                    "cash_delta": cash_delta,
                    "equity_delta": equity_delta,
                }

    if check_orders and "orders" in ref and "orders" in cand:
        ref_list = list(ref.get("orders") or [])
        cand_list = list(cand.get("orders") or [])
        if len(ref_list) != len(cand_list):
            return {
                "kind": "orders_mismatch",
                "ref_orders_count": len(ref_list),
                "cand_orders_count": len(cand_list),
                "cash_delta": cash_delta,
                "equity_delta": equity_delta,
            }
        for idx_o, (ro, co) in enumerate(zip(ref_list, cand_list)):
            ord_diffs: list[str] = []
            if ("id" in ro and "id" in co) and int(ro["id"]) != int(co["id"]):
                ord_diffs.append("id")
            if str(ro.get("symbol")) != str(co.get("symbol")):
                ord_diffs.append("symbol")
            if str(ro.get("side")) != str(co.get("side")):
                ord_diffs.append("side")
            if ("order_type" in ro and "order_type" in co) and (
                str(ro.get("order_type") or "") != str(co.get("order_type") or "")
            ):
                ord_diffs.append("order_type")
            if ("source" in ro and "source" in co) and (
                str(ro.get("source") or "") != str(co.get("source") or "")
            ):
                ord_diffs.append("source")
            if str(ro.get("status")) != str(co.get("status")):
                ord_diffs.append("status")
            if int(ro.get("quantity") or 0) != int(co.get("quantity") or 0):
                ord_diffs.append("quantity")
            if ("filled_quantity" in ro and "filled_quantity" in co) and (
                int(ro.get("filled_quantity") or 0) != int(co.get("filled_quantity") or 0)
            ):
                ord_diffs.append("filled_quantity")
            if ("requested_price" in ro and "requested_price" in co) and (
                abs(_safe_float(ro.get("requested_price")) - _safe_float(co.get("requested_price"))) > 1e-4
            ):
                ord_diffs.append("requested_price")
            if ("trigger_price" in ro and "trigger_price" in co) and (
                abs(_safe_float(ro.get("trigger_price")) - _safe_float(co.get("trigger_price"))) > 1e-4
            ):
                ord_diffs.append("trigger_price")
            if ("strategy" in ro or "strategy" in co) and str(ro.get("strategy") or "") != str(co.get("strategy") or ""):
                ord_diffs.append("strategy")
            for opt_col in ("max_chase_pct", "open_sentiment_scale", "stop_loss", "target1", "target2"):
                if (opt_col in ro) or (opt_col in co):
                    if (ro.get(opt_col) is None) != (co.get(opt_col) is None):
                        ord_diffs.append(opt_col)
                    elif ro.get(opt_col) is not None and abs(_safe_float(ro.get(opt_col)) - _safe_float(co.get(opt_col))) > 1e-4:
                        ord_diffs.append(opt_col)
            if check_timestamps and (("created_at" in ro) or ("created_at" in co)):
                if _norm_ts(ro.get("created_at")) != _norm_ts(co.get("created_at")):
                    ord_diffs.append("created_at")
            if ord_diffs:
                return {
                    "kind": "orders_mismatch",
                    "order_index": idx_o,
                    "mismatched_fields": ord_diffs,
                    "ref_order": dict(ro),
                    "cand_order": dict(co),
                    "cash_delta": cash_delta,
                    "equity_delta": equity_delta,
                }

    # R32-B3: Compare dividend_receivable, corporate_action_receivables, locked_bonus_shares,
    # and manual_reentry_lots when present on both sides so silent CA/T+1/lot drift never passes!
    if "locked_bonus_shares" in ref and "locked_bonus_shares" in cand:
        if list(ref.get("locked_bonus_shares") or []) != list(cand.get("locked_bonus_shares") or []):
            return {
                "kind": "locked_bonus_mismatch",
                "ref_locked_bonus": list(ref.get("locked_bonus_shares") or []),
                "cand_locked_bonus": list(cand.get("locked_bonus_shares") or []),
                "cash_delta": cash_delta,
                "equity_delta": equity_delta,
            }
    if "corporate_action_receivables" in ref and "corporate_action_receivables" in cand:
        if list(ref.get("corporate_action_receivables") or []) != list(
            cand.get("corporate_action_receivables") or []
        ):
            return {
                "kind": "receivables_mismatch",
                "ref_receivables": list(ref.get("corporate_action_receivables") or []),
                "cand_receivables": list(cand.get("corporate_action_receivables") or []),
                "cash_delta": cash_delta,
                "equity_delta": equity_delta,
            }
    if "manual_reentry_lots" in ref and "manual_reentry_lots" in cand:
        ref_ml = dict(ref.get("manual_reentry_lots") or {})
        cand_ml = dict(cand.get("manual_reentry_lots") or {})
        if ref_ml != cand_ml:
            first_sym: str | None = None
            ml_fields: list[str] = ["manual_reentry_lots"]
            sym_field_diffs: dict[str, list[str]] = {}
            for sym_k in sorted(set(ref_ml) | set(cand_ml)):
                r_item = ref_ml.get(sym_k)
                c_item = cand_ml.get(sym_k)
                if r_item == c_item:
                    continue
                if first_sym is None:
                    first_sym = sym_k
                if not isinstance(r_item, Mapping) or not isinstance(c_item, Mapping):
                    sym_field_diffs[sym_k] = ["presence"]
                else:
                    f_diffs = [
                        fk
                        for fk in sorted(set(r_item) | set(c_item))
                        if r_item.get(fk) != c_item.get(fk)
                    ]
                    sym_field_diffs[sym_k] = f_diffs or ["value"]
            if first_sym is not None:
                for fk in sym_field_diffs.get(first_sym, ()):
                    ml_fields.append(f"manual_reentry_lots.{first_sym}.{fk}")
            return {
                "kind": "positions_mismatch",
                "symbol": first_sym,
                "mismatched_fields": ml_fields,
                "manual_lot_field_diffs": sym_field_diffs,
                "ref_manual_lots": ref_ml,
                "cand_manual_lots": cand_ml,
                "cash_delta": cash_delta,
                "equity_delta": equity_delta,
            }
    for key in ("locked_stop_triggered", "manual_protection_basis", "manual_cost_basis"):
        if key in ref and key in cand and ref[key] != cand[key]:
            return {
                "kind": "positions_mismatch",
                "mismatched_fields": [key],
                "ref_protection": ref[key], "cand_protection": cand[key],
                "cash_delta": cash_delta, "equity_delta": equity_delta,
            }
    if "pending_auto_exit_intents" in ref and "pending_auto_exit_intents" in cand:
        if dict(ref.get("pending_auto_exit_intents") or {}) != dict(cand.get("pending_auto_exit_intents") or {}):
            return {
                "kind": "positions_mismatch",
                "mismatched_fields": ["pending_auto_exit_intents"],
                "ref_intents": dict(ref.get("pending_auto_exit_intents") or {}),
                "cand_intents": dict(cand.get("pending_auto_exit_intents") or {}),
                "cash_delta": cash_delta,
                "equity_delta": equity_delta,
            }
    if (
        "corporate_action_receivables" in ref
        and "corporate_action_receivables" in cand
        and "dividend_receivable" in ref
        and "dividend_receivable" in cand
        and abs(_safe_float(ref.get("dividend_receivable")) - _safe_float(cand.get("dividend_receivable"))) > 0.05
    ):
        return {
            "kind": "receivables_mismatch",
            "ref_dividend_receivable": round(_safe_float(ref.get("dividend_receivable")), 2),
            "cand_dividend_receivable": round(_safe_float(cand.get("dividend_receivable")), 2),
            "cash_delta": cash_delta,
            "equity_delta": equity_delta,
        }

    return None


def _classify_verdict(
    div: Mapping[str, Any] | None,
    *,
    insufficient_reasons: Sequence[str] = (),
) -> str:
    if div is not None and str(div.get("kind") or "") == "missing_delayed_quote":
        return "unverifiable"
    if div is not None and any(
        str(r).startswith(("ambiguous_ca_settlement", "external_action_resync", "external_action_unsupported"))
        for r in insufficient_reasons
    ) and str(div.get("kind") or "") not in {
        "ledger_contradiction",
        "recorded_trade_integrity_mismatch",
        "intraday_state_mismatch",
        "intraday_cash_mismatch",
    }:
        return "unverifiable"
    if insufficient_reasons and div is None:
        return "unverifiable"
    if div is not None:
        return "diverged"
    return "passed"


def reconcile_live_day(
    day_iso: str,
    *,
    audit_dir: Path | str,
    live_db_path: Path | str | None = None,
    stress_extra_bps: float = 5.0,
    stress_lag_seconds: float = 10.0,
    stress_max_wait_seconds: float = 90.0,
    stress_drop_every_n: int = 20,
    fetch_external_minutes: bool = False,
    session_scope: str = "full_day",
) -> dict[str, Any]:
    """Run 3-way post-close reconciliation for `day_iso` and write JSON + MD reports.

    `session_scope`:
      - `"full_day"` (default): requires full A-share trading session coverage (09:30-15:00) for BOTH
        recorded ticks and external 1m bars before awarding `"passed"`. Truncated recordings are
        explicitly marked `"unverifiable"`.
      - `"window"`: allows partial-session window verification (e.g. unit tests or opening-window replay).
    """
    eff_scope = "window" if str(session_scope or "").strip().lower() == "window" else "full_day"
    require_full_day = eff_scope == "full_day"
    ddir = Path(audit_dir) / day_iso
    pre_open_db = ddir / "pre_open_db.sqlite"
    ticks_path = ddir / "ticks.jsonl"
    if not pre_open_db.exists() or not ticks_path.exists():
        return {
            "ok": False,
            "trading_date": day_iso,
            "reason": "缺少 pre_open_db.sqlite 或 ticks.jsonl，跳过对账",
        }

    ticks, corrupt_tick_lines = _load_ticks_with_stats(ticks_path)
    # Identify all active symbols in pre_open_db AND introduced intraday via ticks/external_actions
    # (R5-C2) BEFORE auditing quote completeness and fetching external 1m bars.
    conn_pre = _connect_ro(pre_open_db)
    try:
        active_syms_set = {
            _canon_sym(r[0])
            for r in conn_pre.execute(
                "SELECT symbol FROM positions UNION SELECT symbol FROM orders WHERE status IN ('NEW','PENDING')"
            ).fetchall()
            if r and _canon_sym(r[0])
        }
        # L10: A valid pre-open baseline MUST NOT already contain intraday trades from `day_iso`!
        pre_open_day_trades = int(
            conn_pre.execute(
                "SELECT COUNT(*) FROM trades WHERE SUBSTR(traded_at, 1, 10) = ?",
                (day_iso,),
            ).fetchone()[0]
            or 0
        )
    finally:
        conn_pre.close()

    for _tk_s in ticks:
        for _tr_s in _tk_s.get("new_trades") or ():
            if isinstance(_tr_s, Mapping) and _tr_s.get("symbol"):
                _s_tr = _canon_sym(_tr_s["symbol"])
                if _s_tr:
                    active_syms_set.add(_s_tr)
        for _ot_s in _tk_s.get("order_transitions") or ():
            if isinstance(_ot_s, Mapping) and _ot_s.get("symbol"):
                _s_ot = _canon_sym(_ot_s["symbol"])
                if _s_ot:
                    active_syms_set.add(_s_ot)
        for _ca_s in _tk_s.get("corporate_actions_applied") or ():
            if isinstance(_ca_s, Mapping) and _ca_s.get("symbol"):
                if (
                    int(_ca_s.get("new_quantity") or 0) > 0
                    or int(_ca_s.get("extra_shares") or 0) > 0
                ):
                    _s_ca = _broker_symbol(str(_ca_s["symbol"]))
                    if _s_ca:
                        active_syms_set.add(_s_ca)
        for _cr_s in _tk_s.get("corporate_actions_revised") or ():
            if isinstance(_cr_s, Mapping) and _cr_s.get("symbol"):
                # R7-C3: Only add a symbol from `corporate_actions_revised` to `active_syms_set`
                # when a real split revision expanded/reopened shares — NEVER on cash-only revisions
                # for already-sold stocks!
                _cr_has_delta = (
                    "delta_extra_shares" in _cr_s
                    and _cr_s.get("delta_extra_shares") is not None
                )
                _cr_delta = int(_cr_s.get("delta_extra_shares") or 0) if _cr_has_delta else 0
                _cr_split_changed = bool(_cr_s.get("split_changed"))
                _cr_new_q = int(_cr_s.get("new_quantity") or 0)
                _cr_reopen = bool(
                    _cr_delta > 0
                    or (
                        _cr_split_changed
                        and not _cr_has_delta
                        and (_cr_new_q > 0 or int(_cr_s.get("extra_shares") or 0) > 0)
                    )
                    or (
                        "split_changed" not in _cr_s
                        and not _cr_has_delta
                        and str(_cr_s.get("kind") or "") == "amount_or_term_revision"
                        and _safe_float(_cr_s.get("split_per_share"))
                        > _safe_float(_cr_s.get("old_split_per_share")) + 1e-9
                        and ("extra_shares" not in _cr_s or int(_cr_s.get("extra_shares") or 0) > 0)
                        and ("new_quantity" not in _cr_s or _cr_new_q > 0)
                    )
                )
                if _cr_reopen:
                    _s_cr = _broker_symbol(str(_cr_s["symbol"]))
                    if _s_cr:
                        active_syms_set.add(_s_cr)
        for _cd_s in _tk_s.get("cascaded_share_deltas") or ():
            if isinstance(_cd_s, Mapping) and _cd_s.get("symbol"):
                if int(_cd_s.get("delta_extra_shares") or 0) > 0:
                    _s_cd = _broker_symbol(str(_cd_s["symbol"]))
                    if _s_cd:
                        active_syms_set.add(_s_cd)
        for _ea_s in _tk_s.get("external_actions") or ():
            if not isinstance(_ea_s, Mapping):
                continue
            _ea_act = str(_ea_s.get("action") or "").strip()
            _pl_s = _ea_s.get("payload")
            if not isinstance(_pl_s, Mapping):
                continue
            # R6-C4: Only include explicit single-symbol order actions here; multi-candidate
            # `sync_signals` / `queue_defensive_etf_rebalance` orders actually created are
            # already captured in `order_transitions` (do NOT union uncreated scan candidates!).
            if _ea_act in {"submit_manual_order", "close_position"} and _pl_s.get("symbol"):
                _s_raw = _broker_symbol(str(_pl_s["symbol"]))
                if _s_raw:
                    active_syms_set.add(_s_raw)
    active_syms = sorted(active_syms_set)

    recording_coverage = _audit_recording_completeness(
        ticks, day_iso, active_syms=active_syms, pre_open_db=pre_open_db
    )
    recording_coverage["corrupt_tick_lines"] = int(corrupt_tick_lines)
    downsampled_minute_ticks, incomplete_post_exit_symbols = _downsample_ticks_to_minutes(ticks)
    minute_ticks = downsampled_minute_ticks

    ext_bars: dict[str, list[dict[str, Any]]] = {}
    ext_coverage: dict[str, Any] | None = None
    minute_bar_source = (
        "downsampled_ticks_incomplete" if incomplete_post_exit_symbols else "downsampled_ticks"
    )
    if fetch_external_minutes and active_syms:
        ext_bars = _fetch_sina_external_1m_bars(active_syms, day_iso)
        ext_coverage = _audit_external_minute_coverage(
            active_syms, ext_bars, ticks, require_full_day=require_full_day
        )
        if ext_bars and ext_coverage["complete"]:
            minute_ticks = _build_external_minute_ticks(pre_open_db, ticks, day_iso, ext_bars)
            minute_bar_source = "external_sina_1m"
            incomplete_post_exit_symbols = []
        elif ext_bars:
            ext_ticks = _build_external_minute_ticks(
                pre_open_db,
                ticks,
                day_iso,
                ext_bars,
                fallback_minute_ticks=downsampled_minute_ticks,
            )
            if ext_ticks:
                minute_ticks = ext_ticks
                minute_bar_source = "external_sina_1m_partial"
                incomplete_post_exit_symbols = list(ext_coverage["incomplete_symbols"])
            else:
                minute_bar_source = "insufficient_external_1m"
                incomplete_post_exit_symbols = list(ext_coverage["incomplete_symbols"])
        else:
            minute_bar_source = "external_fetch_empty_fallback_downsampled"
            incomplete_post_exit_symbols = list(active_syms)

    live_ref = (
        _load_day_trades_and_summary(
            Path(live_db_path), day_iso, ticks=ticks, pre_open_db=pre_open_db
        )
        if live_db_path and Path(live_db_path).exists()
        else None
    )
    poll_replay = _replay_from_pre_open(
        pre_open_db,
        ticks,
        day_iso,
        verify_recorded_states=bool(require_full_day),
    )
    minute_replay = _replay_from_pre_open(pre_open_db, minute_ticks, day_iso)
    stressed_replay = _replay_from_pre_open(
        pre_open_db,
        ticks,
        day_iso,
        extra_stock_slippage_bps=stress_extra_bps,
        lag_seconds=stress_lag_seconds,
        max_delay_wait_seconds=stress_max_wait_seconds,
        drop_every_n=stress_drop_every_n,
        external_1m_bars=ext_bars or None,
    )

    # N08: Cross-check EVERY required field of trades embedded in recorded `ticks.jsonl` against
    # the independent DB ledger (`id`, `order_id`, `symbol`, `side`, `quantity`, `price`,
    # `commission`, `stamp_duty`, `traded_at`, `strategy`, `reason`) and fail on ANY missing field!
    recorded_trade_issues: list[dict[str, Any]] = []
    if live_ref is not None:
        rec_trades: list[tuple[Any, Mapping[str, Any]]] = []
        seen_rec_tids: set[int] = set()
        for t_row in ticks:
            if any(
                isinstance(ea, Mapping) and str(ea.get("action") or "").strip() == "reset_account"
                for ea in (t_row.get("external_actions") or ())
            ):
                rec_trades.clear()
                seen_rec_tids.clear()
            for tr in t_row.get("new_trades") or ():
                if not isinstance(tr, Mapping):
                    recorded_trade_issues.append(
                        {
                            "reason": "invalid_recorded_trade_entry",
                            "tick_seq": t_row.get("tick_seq"),
                            "entry": tr,
                        }
                    )
                    continue
                rec_trades.append((t_row.get("tick_seq"), tr))
                raw_tid = tr.get("id")
                if raw_tid is not None and not isinstance(raw_tid, bool):
                    try:
                        tid_int = int(raw_tid)
                    except (TypeError, ValueError):
                        tid_int = None
                    if tid_int is not None:
                        if tid_int in seen_rec_tids:
                            recorded_trade_issues.append(
                                {
                                    "reason": "duplicate_recorded_trade_id",
                                    "tick_seq": t_row.get("tick_seq"),
                                    "trade_id": tid_int,
                                }
                            )
                        seen_rec_tids.add(tid_int)
        db_trades = list(live_ref.get("trades") or [])
        has_recorded_trade_field = any("new_trades" in t_row for t_row in ticks)
        if has_recorded_trade_field:
            if len(rec_trades) != len(db_trades):
                recorded_trade_issues.append(
                    {
                        "reason": "recorded_trade_count_mismatch",
                        "recorded_count": len(rec_trades),
                        "live_db_count": len(db_trades),
                    }
                )
            _req_trade_fields = (
                "id",
                "order_id",
                "symbol",
                "side",
                "quantity",
                "price",
                "commission",
                "stamp_duty",
                "traded_at",
                "strategy",
                "reason",
            )
            for idx_rt, ((t_seq, rtr), dtr) in enumerate(zip(rec_trades, db_trades)):
                bad_f: list[str] = []
                missing_f = [k for k in _req_trade_fields if k not in rtr]
                bad_f.extend(missing_f)

                def _parse_int_strict(val: Any) -> tuple[bool, int]:
                    if val is None or isinstance(val, bool):
                        return False, 0
                    try:
                        return True, int(val)
                    except (TypeError, ValueError):
                        return False, 0

                def _parse_float_strict(val: Any) -> tuple[bool, float]:
                    if val is None or isinstance(val, bool):
                        return False, 0.0
                    try:
                        fv = float(val)
                        return (math.isfinite(fv), fv)
                    except (TypeError, ValueError):
                        return False, 0.0

                if "id" in rtr:
                    ok_id, r_id = _parse_int_strict(rtr.get("id"))
                    ok_did, d_id = _parse_int_strict(dtr.get("id"))
                    if not ok_id or not ok_did or r_id != d_id:
                        bad_f.append("id")
                if "order_id" in rtr:
                    r_oid = rtr.get("order_id")
                    d_oid = dtr.get("order_id")
                    if (r_oid is None) != (d_oid is None):
                        bad_f.append("order_id")
                    elif r_oid is not None:
                        ok_ro, ro_i = _parse_int_strict(r_oid)
                        ok_do, do_i = _parse_int_strict(d_oid)
                        if not ok_ro or not ok_do or ro_i != do_i:
                            bad_f.append("order_id")
                if "symbol" in rtr:
                    if rtr.get("symbol") is None or str(rtr.get("symbol")) != str(dtr.get("symbol") or ""):
                        bad_f.append("symbol")
                if "side" in rtr:
                    if rtr.get("side") is None or str(rtr.get("side")) != str(dtr.get("side") or ""):
                        bad_f.append("side")
                if "quantity" in rtr:
                    ok_q, rq_i = _parse_int_strict(rtr.get("quantity"))
                    ok_dq, dq_i = _parse_int_strict(dtr.get("quantity"))
                    if not ok_q or not ok_dq or rq_i != dq_i:
                        bad_f.append("quantity")
                if "price" in rtr:
                    ok_p, rp_f = _parse_float_strict(rtr.get("price"))
                    ok_dp, dp_f = _parse_float_strict(dtr.get("price"))
                    if not ok_p or not ok_dp or abs(rp_f - dp_f) > 1e-4:
                        bad_f.append("price")
                if "commission" in rtr:
                    ok_c, rc_f = _parse_float_strict(rtr.get("commission"))
                    ok_dc, dc_f = _parse_float_strict(dtr.get("commission"))
                    if not ok_c or not ok_dc or abs(rc_f - dc_f) > 0.02:
                        bad_f.append("commission")
                if "stamp_duty" in rtr:
                    ok_s, rs_f = _parse_float_strict(rtr.get("stamp_duty"))
                    ok_ds, ds_f = _parse_float_strict(dtr.get("stamp_duty"))
                    if not ok_s or not ok_ds or abs(rs_f - ds_f) > 0.02:
                        bad_f.append("stamp_duty")
                if "traded_at" in rtr:
                    raw_rt_ts = rtr.get("traded_at")
                    if (
                        raw_rt_ts is None
                        or not str(raw_rt_ts).strip()
                        or _norm_ts(raw_rt_ts) != _norm_ts(dtr.get("traded_at"))
                    ):
                        bad_f.append("traded_at")
                if "strategy" in rtr:
                    if str(rtr.get("strategy") or "") != str(dtr.get("strategy") or ""):
                        bad_f.append("strategy")
                if "reason" in rtr:
                    if str(rtr.get("reason") or "") != str(dtr.get("reason") or ""):
                        bad_f.append("reason")
                if bad_f:
                    recorded_trade_issues.append(
                        {
                            "reason": (
                                "recorded_trade_missing_fields"
                                if missing_f and len(missing_f) == len(bad_f)
                                else "recorded_trade_field_mismatch"
                            ),
                            "tick_seq": t_seq,
                            "trade_index": idx_rt,
                            "missing_fields": missing_f,
                            "mismatched_fields": list(dict.fromkeys(bad_f)),
                            "recorded": dict(rtr),
                            "live_db": dict(dtr),
                        }
                    )

    div_live_vs_poll = _find_first_divergence(live_ref, poll_replay) if live_ref else None
    if div_live_vs_poll is None and int(poll_replay.get("intraday_cash_mismatches") or 0) > 0:
        first_cm = poll_replay.get("first_intraday_cash_mismatch") or {}
        div_live_vs_poll = {
            "kind": "intraday_cash_mismatch",
            "mismatched_ticks": int(poll_replay.get("intraday_cash_mismatches") or 0),
            "first_mismatch": first_cm,
            "cash_delta": float(first_cm.get("cash_delta") or 0.0),
        }
    if div_live_vs_poll is None and int(poll_replay.get("intraday_state_mismatches") or 0) > 0:
        first_sm = poll_replay.get("first_intraday_state_mismatch") or {}
        div_live_vs_poll = {
            "kind": "intraday_state_mismatch",
            "mismatched_ticks": int(poll_replay.get("intraday_state_mismatches") or 0),
            "first_mismatch": first_sm,
        }
    if div_live_vs_poll is None and recorded_trade_issues:
        div_live_vs_poll = {
            "kind": "recorded_trade_integrity_mismatch",
            "issues_count": len(recorded_trade_issues),
            "first_issue": recorded_trade_issues[0],
        }
    div_poll_vs_min = _find_first_divergence(poll_replay, minute_replay)
    div_poll_vs_stress = _find_first_divergence(poll_replay, stressed_replay)

    poll_unverifiable: list[str] = []
    if corrupt_tick_lines > 0:
        poll_unverifiable.append(f"corrupt_tick_lines:{corrupt_tick_lines}")
    if pre_open_day_trades > 0:
        pre_reason = f"pre_open_db_contains_intraday_trades:{pre_open_day_trades}"
        poll_unverifiable.append(pre_reason)
    if int(recording_coverage.get("out_of_order_ticks") or 0) > 0:
        poll_unverifiable.append(
            f"out_of_order_ticks:{int(recording_coverage['out_of_order_ticks'])}"
        )
    if live_ref is None:
        poll_unverifiable.append("missing_live_db")
    else:
        if str(live_ref.get("balance_source") or "") == "current_account_fallback":
            poll_unverifiable.append("historical_balance_unavailable")
        # Flag unverified position protection stops/targets whenever historical live_ref lacks
        # stop/target fields that actually exist on the corresponding poll_replay position!
        live_pmap = {
            str(p["symbol"]): p for p in (live_ref.get("positions") or []) if p.get("symbol")
        }
        rep_pmap = {
            str(p["symbol"]): p for p in (poll_replay.get("positions") or []) if p.get("symbol")
        }
        missing_stop_items: list[str] = []
        for sym_k in sorted(set(live_pmap) & set(rep_pmap)):
            lp = live_pmap[sym_k]
            rp = rep_pmap[sym_k]
            miss_f = [
                col
                for col in ("stop_loss", "hard_stop", "trend_trail_stop", "target1", "target2")
                if rp.get(col) is not None and col not in lp
            ]
            if miss_f:
                missing_stop_items.append(f"{sym_k}({'+'.join(miss_f)})")
        if missing_stop_items:
            poll_unverifiable.append(
                f"unverified_position_stops:{','.join(missing_stop_items)}"
            )
        # F20 + Historical manual-lot coverage: Never treat missing/incomplete manual-lot evidence
        # as fully verified when replay ends with active `manual_reentry_lots` on a historical day!
        if (
            "manual_reentry_lots" not in live_ref
            and bool(poll_replay.get("manual_reentry_lots"))
        ):
            poll_unverifiable.append("unverified_historical_manual_lots")
        for live_u_reason in live_ref.get("unverifiable_reasons") or ():
            if live_u_reason not in poll_unverifiable:
                poll_unverifiable.append(str(live_u_reason))
    min_unverifiable: list[str] = []
    if corrupt_tick_lines > 0:
        min_unverifiable.append(f"corrupt_tick_lines:{corrupt_tick_lines}")
    if pre_open_day_trades > 0:
        min_unverifiable.append(f"pre_open_db_contains_intraday_trades:{pre_open_day_trades}")
    if int(recording_coverage.get("out_of_order_ticks") or 0) > 0:
        min_unverifiable.append(
            f"out_of_order_ticks:{int(recording_coverage['out_of_order_ticks'])}"
        )
    if minute_bar_source in (
        "downsampled_ticks_incomplete",
        "external_sina_1m_partial",
        "insufficient_external_1m",
        "external_fetch_empty_fallback_downsampled",
    ):
        min_unverifiable.append(f"incomplete_minute_coverage:{','.join(incomplete_post_exit_symbols)}")
    stress_unverifiable: list[str] = []
    if corrupt_tick_lines > 0:
        stress_unverifiable.append(f"corrupt_tick_lines:{corrupt_tick_lines}")
    if pre_open_day_trades > 0:
        stress_unverifiable.append(f"pre_open_db_contains_intraday_trades:{pre_open_day_trades}")
    if int(recording_coverage.get("out_of_order_ticks") or 0) > 0:
        stress_unverifiable.append(
            f"out_of_order_ticks:{int(recording_coverage['out_of_order_ticks'])}"
        )
    if stressed_replay.get("delayed_quote_missing_fills"):
        stress_unverifiable.append(
            f"missing_delayed_quote:{','.join(stressed_replay.get('delayed_quote_missing_symbols') or [])}"
        )

    if require_full_day and not recording_coverage["is_full_day"]:
        inc_q = recording_coverage.get("incomplete_quote_symbols") or []
        rec_reason = (
            f"incomplete_recording_session:"
            f"mins={recording_coverage['distinct_matching_minutes']},"
            f"quote_mins={recording_coverage.get('distinct_valid_quote_minutes', 0)},"
            f"open={recording_coverage['covers_open']},"
            f"close={recording_coverage['covers_close']}"
            + (f",incomplete_quotes={','.join(inc_q)}" if inc_q else "")
        )
        poll_unverifiable.append(rec_reason)
        min_unverifiable.append(rec_reason)
        stress_unverifiable.append(rec_reason)

    if int(poll_replay.get("missing_post_now_ticks") or 0) > 0:
        poll_unverifiable.append(
            f"missing_tick_post_now:{int(poll_replay['missing_post_now_ticks'])}"
        )
    if int(poll_replay.get("missing_state_ticks") or 0) > 0:
        poll_unverifiable.append(
            f"missing_recorded_state:{int(poll_replay['missing_state_ticks'])}"
        )
    for note in poll_replay.get("replay_unverifiable_reasons") or ():
        if note not in poll_unverifiable:
            poll_unverifiable.append(str(note))
    for note in minute_replay.get("replay_unverifiable_reasons") or ():
        if note not in min_unverifiable:
            min_unverifiable.append(str(note))
    for note in stressed_replay.get("replay_unverifiable_reasons") or ():
        if note not in stress_unverifiable:
            stress_unverifiable.append(str(note))

    independent_minute_verified = bool(
        minute_bar_source == "external_sina_1m" and not min_unverifiable
    )

    poll_verdict = _classify_verdict(div_live_vs_poll, insufficient_reasons=poll_unverifiable)
    min_verdict = _classify_verdict(div_poll_vs_min, insufficient_reasons=min_unverifiable)
    stress_verdict = (
        "unverifiable"
        if stress_unverifiable
        else _classify_verdict(div_poll_vs_stress, insufficient_reasons=stress_unverifiable)
    )

    report = {
        "ok": True,
        "trading_date": day_iso,
        "reconciliation_scope": eff_scope,
        "generated_at": cn_now_naive(datetime).isoformat(timespec="seconds"),
        "ticks_recorded": len(ticks),
        "recording_coverage": recording_coverage,
        "minute_buckets": len(minute_ticks),
        "minute_bar_source": minute_bar_source,
        "incomplete_post_exit_symbols": incomplete_post_exit_symbols,
        "external_minute_coverage": ext_coverage,
        "live_db": {
            "trades_count": len(live_ref["trades"]),
            "cash": live_ref["cash"],
            "equity": live_ref["equity"],
            "eod_cash": live_ref.get("eod_cash", live_ref["cash"]),
            "eod_equity": live_ref.get("eod_equity", live_ref["equity"]),
            "post_close_cash_sweep": live_ref.get("post_close_cash_sweep", 0.0),
            "positions_count": len(live_ref.get("positions") or []),
            "orders_count": len(live_ref.get("orders") or []),
            "balance_source": live_ref.get("balance_source"),
        }
        if live_ref
        else None,
        "replays": {
            "live_poll_replay": {
                "verdict": poll_verdict,
                "unverifiable_reasons": poll_unverifiable,
                "trades_count": len(poll_replay["trades"]),
                "cash": poll_replay["cash"],
                "equity": poll_replay["equity"],
                "positions_count": len(poll_replay.get("positions") or []),
                "orders_count": len(poll_replay.get("orders") or []),
                "first_divergence_vs_live": div_live_vs_poll,
            },
            "minute_bar_replay": {
                "verdict": min_verdict,
                "independent_verified": independent_minute_verified,
                "unverifiable_reasons": min_unverifiable,
                "source": minute_bar_source,
                "incomplete_post_exit_symbols": incomplete_post_exit_symbols,
                "symbol_coverage": (ext_coverage or {}).get("per_symbol"),
                "trades_count": len(minute_replay["trades"]),
                "cash": minute_replay["cash"],
                "equity": minute_replay["equity"],
                "first_divergence_vs_poll": div_poll_vs_min,
            },
            "stressed_replay": {
                "verdict": stress_verdict,
                "unverifiable_reasons": stress_unverifiable,
                "params": {
                    "extra_stock_slippage_bps": stress_extra_bps,
                    "lag_seconds": stress_lag_seconds,
                    "max_delay_wait_seconds": stress_max_wait_seconds,
                    "drop_every_n": stress_drop_every_n,
                    "real_trigger_first_delay": True,
                },
                "delayed_quote_hits": stressed_replay.get("delayed_quote_hits", 0),
                "delayed_fill_trace": stressed_replay.get("delayed_fill_trace", []),
                "delayed_blocked_fills": stressed_replay.get("delayed_blocked_fills", []),
                "delayed_quote_missing_fills": stressed_replay.get("delayed_quote_missing_fills", []),
                "delayed_quote_missing_symbols": stressed_replay.get("delayed_quote_missing_symbols", []),
                "trades_count": len(stressed_replay["trades"]),
                "cash": stressed_replay["cash"],
                "equity": stressed_replay["equity"],
                "first_divergence_vs_poll": div_poll_vs_stress,
            },
        },
    }

    _atomic_write_text(
        ddir / "reconciliation.json",
        json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False),
    )

    _VERDICT_CN = {
        "passed": "核对通过",
        "diverged": "有差异",
        "unverifiable": "证据不足",
    }

    def _fmt_div(verdict: str, div: dict[str, Any] | None, reasons: Sequence[str]) -> str:
        tag = _VERDICT_CN.get(verdict, verdict)
        if div is None:
            if reasons:
                return f"{tag}（{'; '.join(reasons)}）"
            return f"{tag}（逐笔/资金/持仓/委托完全一致）"
        return (
            f"{tag}：{div.get('kind')}（现金差 {div.get('cash_delta', 0):+.2f} 元，"
            f"权益差 {div.get('equity_delta', 0):+.2f} 元）"
        )

    min_label = (
        "2. 独立外部1分钟K线回放 (新浪1m)"
        if minute_bar_source == "external_sina_1m"
        else (
            f"2. 外部1m部分覆盖回放（⚠️ 缺失/不足: {','.join(incomplete_post_exit_symbols)}）"
            if minute_bar_source.startswith("external_") or minute_bar_source == "insufficient_external_1m"
            else (
                f"2. 分钟降采样回放（⚠️ 含退出后失踪标的: {','.join(incomplete_post_exit_symbols)}，非独立1m）"
                if incomplete_post_exit_symbols
                else "2. 录制分钟降采样回放"
            )
        )
    )
    sweep_note = ""
    if live_ref and abs(float(live_ref.get("post_close_cash_sweep") or 0.0)) > 1e-6:
        sweep_note = (
            f"（含盘后现金增强 {live_ref['post_close_cash_sweep']:+.2f} 元后，"
            f"日终现金 ¥{live_ref['eod_cash']:,.2f} / 日终权益 ¥{live_ref['eod_equity']:,.2f}）"
        )
    md_lines = [
        f"# 每日实盘对账报告（{day_iso}）",
        "",
        f"- 生成时间：{report['generated_at']}",
        f"- 录制轮询条数：{len(ticks)} 轮（分钟口径：`{minute_bar_source}`，共 {len(minute_ticks)} 个分钟桶）",
        f"- 线上基准余额来源：`{(live_ref or {}).get('balance_source', 'N/A')}`{sweep_note}",
        "",
        "| 回放口径 | 当日成交笔数 | 期末现金 | 期末权益 | 结论与首处差异 |",
        "| :--- | ---: | ---: | ---: | :--- |",
    ]
    if live_ref:
        md_lines.append(
            f"| 线上模拟盘实际 (收盘时点) | {len(live_ref['trades'])} | ¥{live_ref['cash']:,.2f} | ¥{live_ref['equity']:,.2f} | 基准 |"
        )
    md_lines.append(
        f"| 1. 真实逐轮回放 | {len(poll_replay['trades'])} | ¥{poll_replay['cash']:,.2f} | ¥{poll_replay['equity']:,.2f} | {_fmt_div(poll_verdict, div_live_vs_poll, poll_unverifiable)} |"
    )
    md_lines.append(
        f"| {min_label} | {len(minute_replay['trades'])} | ¥{minute_replay['cash']:,.2f} | ¥{minute_replay['equity']:,.2f} | {_fmt_div(min_verdict, div_poll_vs_min, min_unverifiable)} |"
    )
    md_lines.append(
        f"| 3. 触发优先真延迟压力回放 (+{stress_extra_bps:g}bp / 触发后+{stress_lag_seconds:g}~{stress_lag_seconds + stress_max_wait_seconds:g}s / 5%丢包) | {len(stressed_replay['trades'])} | ¥{stressed_replay['cash']:,.2f} | ¥{stressed_replay['equity']:,.2f} | {_fmt_div(stress_verdict, div_poll_vs_stress, stress_unverifiable)} |"
    )
    _atomic_write_text(ddir / "reconciliation.md", "\n".join(md_lines) + "\n")
    return report
