"""F5 Bear-Window T+0 Defensive ETF Sleeve (511010 Treasury + 518880 Gold Inv-Vol).

Strictly T-1 causal implementation matching `LIVE_DEPLOYED_SCHEME_C2_E2_F5_ETF`
(`C2_SC_PLUS_F5_ETF3bp`):
- Activates ONLY during confirmed `bear_cash_sleeve` windows (replaces stock-picking
  `bear_slow`, while preserving `bear_cap` panic dip-buyer & `heat_hot` dragon).
- Allocates `85%` of free cash (minus pending intraday stock buy notional) across SSE T+0
  `511010` (国债ETF) and `518880` (黄金ETF), weighted inversely by T-1 60-day realized
  daily return volatility: `w_i = (1 / max(0.001, vol60_i)) / sum_j`.
- Low-turnover deadbands:
  * Total pool rebalance trigger: `|target_pool - current_etf_mv| >= 15% * equity`, OR
    initial deployment when `current_etf_mv == 0` and `target_pool >= 10% * equity`.
  * Per-leg adjustment deadband: `3% * equity`, executed in 100-share ETF lots (SELL trims
    before BUY top-ups).
- Instant T+0 cash release: when `bear_cap` or `dragon` stock buys need cash during the
  session, the paper broker automatically liquidates held defensive ETFs pro-rata (T+0,
  stamp-duty-exempt, 1bp ETF commission, 3bp ETF slippage).
- Route-switch exit: leaving `bear_cash_sleeve` liquidates all defensive ETF holdings cleanly
  at the next open via `queue_strict_route_exits`.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo

from .models import Bar
from .universe import _bare_symbol_code

_CN_TZ = ZoneInfo("Asia/Shanghai")


def _norm_etf_symbol(sym: Any) -> str:
    text = str(sym or "").strip()
    if not text:
        return ""
    bare = _bare_symbol_code(text)
    return bare or text


def _safe_finite_float(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        fv = float(val)
    except (TypeError, ValueError, OverflowError):
        return None
    return fv if math.isfinite(fv) else None


def _safe_nonneg_int_qty(val: Any) -> int | None:
    if val is None or val == "":
        return 0
    if isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val if val >= 0 else None
    fv = _safe_finite_float(val)
    if fv is None or fv < 0.0:
        return None
    try:
        return int(fv)
    except (ValueError, OverflowError):
        return None


def _to_cn_naive(dt: datetime) -> datetime:
    if dt.tzinfo is not None and dt.utcoffset() is not None:
        return dt.astimezone(_CN_TZ).replace(tzinfo=None)
    return dt

DEFENSIVE_ETF_SUB_SLEEVE = "defensive_etf"
DEFAULT_DEFENSIVE_ETF_SYMBOLS: tuple[str, ...] = ("511010", "518880")
DEFENSIVE_ETF_NAMES: dict[str, str] = {
    "511010": "国债ETF",
    "518880": "黄金ETF",
    "511260": "十年国债ETF",
}


@dataclass(frozen=True)
class BearDefensiveEtfConfig:
    """Configuration for the F5 Bear-Window T+0 Treasury + Gold Inv-Vol ETF Sleeve."""

    enabled: bool = True
    symbols: tuple[str, ...] = DEFAULT_DEFENSIVE_ETF_SYMBOLS
    deploy_frac: float = 0.85
    rebal_band_pct: float = 0.15
    init_min_pct: float = 0.10
    leg_band_pct: float = 0.03
    vol_window: int = 60
    min_vol_samples: int = 40
    min_vol_floor: float = 0.001
    momentum_tilt_enabled: bool = True
    momentum_ma_window: int = 60
    momentum_above_mult: float = 1.5
    momentum_below_mult: float = 0.5
    min_order_value: float = 1000.0
    etf_slippage_bps: float = 3.0
    etf_commission_rate: float = 0.0001


DEFAULT_DEFENSIVE_ETF_CONFIG = BearDefensiveEtfConfig()


def _closed_bars_as_of(bars: Sequence[Bar] | None, as_of: date | datetime | None) -> list[Bar]:
    cutoff = _to_cn_naive(as_of).date() if isinstance(as_of, datetime) else as_of
    valid_bars: list[Bar] = []
    for b in (bars or ()):
        if not getattr(b, "closed", True):
            continue
        if cutoff is not None and _to_cn_naive(b.time).date() > cutoff:
            continue
        c_val = _safe_finite_float(getattr(b, "close", None))
        if c_val is not None and c_val > 0.0:
            valid_bars.append(b)
    ordered = sorted(valid_bars, key=lambda b: _to_cn_naive(b.time))
    by_day: dict[date, Bar] = {}
    for b in ordered:
        by_day[_to_cn_naive(b.time).date()] = b
    return list(by_day.values())


def _pop_std(vals: Sequence[float]) -> float:
    n = len(vals)
    if n < 2:
        return 0.0
    mean_v = sum(vals) / n
    var = sum((x - mean_v) ** 2 for x in vals) / n
    return math.sqrt(max(0.0, var))


def compute_defensive_etf_weights(
    bars_by_symbol: Mapping[str, Sequence[Bar]],
    *,
    as_of: date | None = None,
    config: BearDefensiveEtfConfig | None = None,
) -> dict[str, Any]:
    """Compute strictly T-1 causal inverse-volatility target weights for defensive ETFs.

    Returns a dictionary containing `weights`, `vol60_pct`, `ref_prices`, `bar_dates`,
    and `as_of`. Only symbols with valid positive close and at least `min_vol_samples`
    daily returns up to `as_of` are included.
    """
    cfg = config or DEFAULT_DEFENSIVE_ETF_CONFIG
    window = max(5, int(cfg.vol_window))
    min_samples = max(5, min(window, int(cfg.min_vol_samples)))
    raw_floor = _safe_finite_float(cfg.min_vol_floor)
    vol_floor = max(1e-6, raw_floor) if (raw_floor is not None and raw_floor > 0.0) else 0.001

    raw_ivs: dict[str, float] = {}
    closes_by_code: dict[str, list[float]] = {}
    vol60_pct: dict[str, float] = {}
    ref_prices: dict[str, float] = {}
    bar_dates: dict[str, str] = {}

    norm_bars_map: dict[str, Sequence[Bar]] = {}
    for rk, rv in (bars_by_symbol or {}).items():
        nk = _norm_etf_symbol(rk)
        if nk and nk not in norm_bars_map:
            norm_bars_map[nk] = rv

    cutoff = _to_cn_naive(as_of).date() if isinstance(as_of, datetime) else as_of
    norm_cfg_symbols: list[str] = []
    seen_cfg_syms: set[str] = set()
    for sym in cfg.symbols:
        code = _norm_etf_symbol(sym)
        if not code or code in seen_cfg_syms:
            continue
        seen_cfg_syms.add(code)
        norm_cfg_symbols.append(code)
        closed = _closed_bars_as_of(bars_by_symbol.get(str(sym).strip()) or norm_bars_map.get(code), cutoff)
        if len(closed) < 2:
            continue
        closes = [float(b.close) for b in closed]
        last_close = closes[-1]
        if not (math.isfinite(last_close) and last_close > 0):
            continue
        ref_prices[code] = round(last_close, 4)
        bar_dates[code] = _to_cn_naive(closed[-1].time).date().isoformat()
        # Daily returns over the trailing `window` sessions (strictly <= as_of)
        tail_start = max(1, len(closes) - window)
        rets = [
            closes[k] / closes[k - 1] - 1.0
            for k in range(tail_start, len(closes))
            if closes[k - 1] > 0 and closes[k] > 0
        ]
        if len(rets) < min_samples:
            continue
        vol = _pop_std(rets)
        if not math.isfinite(vol):
            continue
        vol60_pct[code] = round(vol * 100.0, 4)
        raw_ivs[code] = 1.0 / max(vol_floor, vol)
        closes_by_code[code] = closes

    total_iv = sum(raw_ivs.values())
    weights = (
        {code: round(val / total_iv, 6) for code, val in raw_ivs.items()}
        if (math.isfinite(total_iv) and total_iv > 0)
        else {}
    )
    momentum_mult: dict[str, float] = {}
    ma_ref: dict[str, float] = {}
    hi_mult = _safe_finite_float(cfg.momentum_above_mult)
    lo_mult = _safe_finite_float(cfg.momentum_below_mult)
    if (
        cfg.momentum_tilt_enabled
        and len(weights) >= 2
        and hi_mult is not None
        and lo_mult is not None
        and hi_mult > 0.0
        and lo_mult > 0.0
    ):
        ma_len = max(5, int(cfg.momentum_ma_window))
        tilted: dict[str, float] = {}
        for code, base_w in weights.items():
            closes = closes_by_code.get(code) or []
            if len(closes) >= ma_len:
                tail_c = closes[-ma_len:]
                ma_val = sum(tail_c) / ma_len
                if math.isfinite(ma_val) and ma_val > 0.0:
                    ma_ref[code] = round(ma_val, 4)
                    mult = hi_mult if closes[-1] >= ma_val else lo_mult
                else:
                    mult = 1.0
            else:
                mult = 1.0
            momentum_mult[code] = mult
            tilted[code] = base_w * mult
        tot_tilted = sum(tilted.values())
        if math.isfinite(tot_tilted) and tot_tilted > 0:
            weights = {code: round(val / tot_tilted, 6) for code, val in tilted.items()}
    resolved_as_of = cutoff.isoformat() if cutoff is not None else (
        max(bar_dates.values()) if bar_dates else None
    )
    return {
        "as_of": resolved_as_of,
        "symbols": norm_cfg_symbols,
        "weights": weights,
        "vol60_pct": vol60_pct,
        "momentum_mult": momentum_mult,
        "ma_ref": ma_ref,
        "ref_prices": ref_prices,
        "bar_dates": bar_dates,
    }


def plan_defensive_etf_rebalance(
    weights_info: Mapping[str, Any],
    *,
    equity: float,
    free_cash: float,
    pending_stock_buy_notional: float = 0.0,
    current_positions: Mapping[str, Mapping[str, Any]] | None = None,
    config: BearDefensiveEtfConfig | None = None,
) -> dict[str, Any]:
    """Compute exact F5 defensive ETF rebalance plan (SELL trims first, then BUY top-ups).

    Parameters
    ----------
    weights_info:
        Output of `compute_defensive_etf_weights`.
    equity:
        Current total account equity (cash + stocks + ETFs).
    free_cash:
        Current account cash before pending stock orders.
    pending_stock_buy_notional:
        Estimated cash needed by pending intraday stock buy orders (e.g. `bear_cap`, `dragon`).
    current_positions:
        Mapping `{symbol: {"quantity": int, "last_price": float, "avg_cost": float}}`
        of currently held `defensive_etf` positions.
    """
    cfg = config or DEFAULT_DEFENSIVE_ETF_CONFIG
    raw_eq = _safe_finite_float(equity)
    raw_cash = _safe_finite_float(free_cash)
    raw_pending = _safe_finite_float(pending_stock_buy_notional)
    deploy_frac = _safe_finite_float(cfg.deploy_frac)
    rebal_band_pct = _safe_finite_float(cfg.rebal_band_pct)
    init_min_pct = _safe_finite_float(cfg.init_min_pct)
    leg_band_pct = _safe_finite_float(cfg.leg_band_pct)
    min_order_val = _safe_finite_float(cfg.min_order_value)
    etf_slip_bps = _safe_finite_float(cfg.etf_slippage_bps)
    etf_comm_rate = _safe_finite_float(cfg.etf_commission_rate)
    cfg_valid = (
        deploy_frac is not None and 0.0 <= deploy_frac <= 1.0
        and rebal_band_pct is not None and rebal_band_pct >= 0.0
        and init_min_pct is not None and init_min_pct >= 0.0
        and leg_band_pct is not None and leg_band_pct >= 0.0
        and min_order_val is not None and min_order_val >= 0.0
        and etf_slip_bps is not None and etf_slip_bps >= 0.0
        and etf_comm_rate is not None and 0.0 <= etf_comm_rate < 1.0
    )
    inputs_finite = (
        raw_eq is not None
        and raw_cash is not None
        and raw_pending is not None
        and cfg_valid
    )
    eq = max(0.0, raw_eq) if raw_eq is not None else 0.0
    cash = max(0.0, raw_cash) if raw_cash is not None else 0.0
    pending_need = max(0.0, raw_pending) if raw_pending is not None else 0.0

    pos_map: dict[str, dict[str, Any]] = {}
    pos_qty_map: dict[str, int] = {}
    positions_valid = True
    for k, v in (current_positions or {}).items():
        nk = _norm_etf_symbol(k)
        if not nk or not isinstance(v, Mapping):
            positions_valid = False
            break
        q_int = _safe_nonneg_int_qty(v.get("quantity"))
        if q_int is None:
            positions_valid = False
            break
        if nk in pos_map:
            pos_qty_map[nk] = pos_qty_map[nk] + q_int
            merged = dict(pos_map[nk])
            merged["quantity"] = pos_qty_map[nk]
            pos_map[nk] = merged
        else:
            entry = dict(v)
            entry["quantity"] = q_int
            pos_map[nk] = entry
            pos_qty_map[nk] = q_int

    weights: dict[str, float] = {}
    weights_valid = True
    for k, v in (weights_info.get("weights") or {}).items():
        nk = _norm_etf_symbol(k)
        fv = _safe_finite_float(v)
        if not nk or fv is None or fv < 0.0:
            weights_valid = False
            break
        if fv > 0.0:
            weights[nk] = weights.get(nk, 0.0) + fv
    w_sum = sum(weights.values())
    if not weights_valid or not math.isfinite(w_sum) or (weights and (w_sum <= 0.0 or w_sum > 1.0 + 1e-3)):
        weights_valid = False
        weights = {}
    ref_prices: dict[str, float] = {}
    for k, v in (weights_info.get("ref_prices") or {}).items():
        nk = _norm_etf_symbol(k)
        fv = _safe_finite_float(v)
        if nk and fv is not None and fv > 0.0:
            ref_prices[nk] = fv

    def _px(sym: str) -> float:
        pos = pos_map.get(sym) or {}
        if pos_qty_map.get(sym, 0) > 0:
            lp = _safe_finite_float(pos.get("last_price"))
            if lp is not None and lp > 0.0:
                return lp
        p = ref_prices.get(sym)
        if p is not None and math.isfinite(p) and p > 0.0:
            return p
        for fld in ("last_price", "avg_cost"):
            v_px = _safe_finite_float(pos.get(fld))
            if v_px is not None and v_px > 0.0:
                return v_px
        return 0.0

    current_mv = 0.0
    cur_values: dict[str, float] = {}
    for sym, pos in pos_map.items():
        qty = pos_qty_map.get(sym, 0)
        px = _px(sym)
        mv = qty * px if qty > 0 and px > 0 else 0.0
        cur_values[sym] = mv
        current_mv += mv

    base_out: dict[str, Any] = {
        "enabled": bool(cfg.enabled),
        "as_of": weights_info.get("as_of"),
        "equity": round(eq, 2),
        "free_cash": round(cash, 2),
        "pending_stock_buy_notional": round(pending_need, 2),
        "current_mv": round(current_mv, 2) if math.isfinite(current_mv) else 0.0,
        "total_pool": 0.0,
        "deploy_frac": deploy_frac if deploy_frac is not None else 0.0,
        "rebal_band_pct": rebal_band_pct if rebal_band_pct is not None else 0.0,
        "leg_band_pct": leg_band_pct if leg_band_pct is not None else 0.0,
        "weights": weights,
        "vol60_pct": dict(weights_info.get("vol60_pct") or {}),
        "ref_prices": ref_prices,
        "triggered": False,
        "orders": [],
        "reason": "",
    }

    if (
        not cfg.enabled
        or not inputs_finite
        or not positions_valid
        or not weights_valid
        or eq <= 0
        or not weights
        or not math.isfinite(current_mv)
    ):
        base_out["reason"] = (
            "熊市防守ETF子仓未启用"
            if not cfg.enabled
            else (
                "账户净值、资金、持仓、配置或目标权重包含非有限异常值，暂不调仓"
                if (not inputs_finite or not positions_valid or not weights_valid or not math.isfinite(current_mv))
                else ("国债/黄金ETF历史波动数据不足，暂不调仓" if not weights else "账户净值无效")
            )
        )
        return base_out

    assert deploy_frac is not None and rebal_band_pct is not None and init_min_pct is not None
    assert leg_band_pct is not None and min_order_val is not None and etf_slip_bps is not None and etf_comm_rate is not None
    raw_pool = (cash + current_mv - pending_need) * deploy_frac
    if not math.isfinite(raw_pool):
        base_out["reason"] = "目标防守ETF资金池计算异常，暂不调仓"
        return base_out
    total_pool = max(0.0, raw_pool)
    base_out["total_pool"] = round(total_pool, 2)

    pool_diff = abs(total_pool - current_mv)
    init_trigger = current_mv <= 1e-6 and total_pool >= eq * init_min_pct
    band_trigger = pool_diff >= eq * rebal_band_pct
    stray_symbols = [
        sym for sym in pos_map
        if pos_qty_map.get(sym, 0) > 0 and sym not in weights
    ]
    triggered = bool(init_trigger or band_trigger or stray_symbols)
    base_out["triggered"] = triggered

    if not triggered:
        base_out["reason"] = (
            f"当前防守ETF市值 {current_mv:,.0f} 与目标池 {total_pool:,.0f} 偏离 "
            f"{(pool_diff / eq * 100.0):.1f}%（低于 {rebal_band_pct * 100:.0f}% 调仓死区），维持不动"
        )
        return base_out

    slip = etf_slip_bps / 10_000.0
    comm_r = etf_comm_rate
    leg_band_val = eq * leg_band_pct
    orders: list[dict[str, Any]] = []
    projected_cash = cash

    # 1) Exit any stray defensive ETF no longer in target weights
    for sym in stray_symbols:
        qty = pos_qty_map.get(sym, 0)
        px = _px(sym)
        if qty > 0 and px > 0:
            est_val = qty * px * (1.0 - slip)
            projected_cash += max(0.0, est_val * (1.0 - comm_r))
            orders.append(
                {
                    "symbol": sym,
                    "name": DEFENSIVE_ETF_NAMES.get(sym, sym),
                    "side": "SELL",
                    "quantity": qty,
                    "ref_price": round(px, 4),
                    "target_weight": 0.0,
                    "target_value": 0.0,
                    "current_value": round(cur_values.get(sym, 0.0), 2),
                    "delta_value": round(-cur_values.get(sym, 0.0), 2),
                    "reason": "移出熊市防守ETF目标池，次日开盘卖出",
                }
            )

    # 2) Trim overweight legs (> 3% equity above target)
    for sym, w in weights.items():
        px = _px(sym)
        if px <= 0:
            continue
        tgt_val = total_pool * w
        cur_val = cur_values.get(sym, 0.0)
        cur_qty = pos_qty_map.get(sym, 0)
        if cur_val > tgt_val + leg_band_val and cur_qty >= 100:
            raw_diff_lots = (cur_val - tgt_val) / px / 100.0
            if not math.isfinite(raw_diff_lots):
                continue
            diff_qty = int(math.floor(raw_diff_lots) * 100)
            sell_qty = min(cur_qty, diff_qty)
            if sell_qty >= 100:
                est_proceeds = sell_qty * px * (1.0 - slip) * (1.0 - comm_r)
                projected_cash += max(0.0, est_proceeds)
                orders.append(
                    {
                        "symbol": sym,
                        "name": DEFENSIVE_ETF_NAMES.get(sym, sym),
                        "side": "SELL",
                        "quantity": sell_qty,
                        "ref_price": round(px, 4),
                        "target_weight": round(w, 4),
                        "target_value": round(tgt_val, 2),
                        "current_value": round(cur_val, 2),
                        "delta_value": round(tgt_val - cur_val, 2),
                        "reason": f"熊市国债+黄金逆波调仓减持（目标权重 {w * 100:.1f}%）",
                    }
                )

    # 3) Buy underweight legs (> 3% equity below target)
    spendable_cash = max(0.0, projected_cash - pending_need)
    for sym, w in weights.items():
        px = _px(sym)
        if px <= 0:
            continue
        tgt_val = total_pool * w
        cur_val = cur_values.get(sym, 0.0)
        if tgt_val > cur_val + leg_band_val:
            need_val = tgt_val - cur_val
            if need_val < min_order_val or spendable_cash < min_order_val:
                continue
            eff_px = px * (1.0 + slip)
            denom = eff_px * (1.0 + comm_r)
            if not (math.isfinite(eff_px) and eff_px > 0 and math.isfinite(denom) and denom > 0 and math.isfinite(need_val) and math.isfinite(spendable_cash)):
                continue
            raw_max_aff = max(0.0, spendable_cash - 5.0) / denom
            raw_want = need_val / eff_px
            if not (math.isfinite(raw_max_aff) and math.isfinite(raw_want)):
                continue
            max_aff_qty = int(raw_max_aff)
            want_qty = int(raw_want)
            buy_qty = (min(want_qty, max_aff_qty) // 100) * 100
            if buy_qty >= 100:
                est_gross = buy_qty * eff_px
                est_cost = est_gross + max(5.0, est_gross * comm_r)
                spendable_cash = max(0.0, spendable_cash - est_cost)
                orders.append(
                    {
                        "symbol": sym,
                        "name": DEFENSIVE_ETF_NAMES.get(sym, sym),
                        "side": "BUY",
                        "quantity": buy_qty,
                        "ref_price": round(px, 4),
                        "target_weight": round(w, 4),
                        "target_value": round(tgt_val, 2),
                        "current_value": round(cur_val, 2),
                        "delta_value": round(need_val, 2),
                        "reason": f"熊市国债+黄金逆波配置（目标权重 {w * 100:.1f}%）",
                    }
                )

    base_out["orders"] = orders
    if orders:
        legs_txt = " / ".join(
            f"{o['symbol']}({o['name']}){'买' if o['side'] == 'BUY' else '卖'}{o['quantity']}份"
            for o in orders
        )
        base_out["reason"] = f"触发熊市国债+黄金逆波调仓（目标池 {total_pool:,.0f}）：{legs_txt}"
    else:
        base_out["reason"] = (
            f"总池偏离触发检查，但各ETF分腿偏离均小于 {leg_band_pct * 100:.0f}% 净值死区或不足1手，维持不动"
        )
    return base_out
