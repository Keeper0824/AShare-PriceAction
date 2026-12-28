"""Five-Layer A-Share Abnormal-Move, Focus-Monitor & Delisting Shield (Strictly T-1 Causal).

Aligned directly with SSE/SZSE Main-Board 《交易规则》:
  - General abnormal move: cumulative 3-session close return deviation vs index >= +20% or <= -20%
    (non-overlapping reset window after trigger, matching exchange calculation).
  - Severe abnormal move (小黑屋 / 重点监控停牌核查红线):
      * 10-session deviation >= +100% or <= -50%
      * 30-session deviation >= +200% or <= -70%
      * >= 4 same-direction non-overlapping 3-session abnormal moves in 10 sessions

Five-Layer Pre-Trade Shield (scale-invariant, 100% T-1 closed-bar causal):
  1. Upward abnormal preemption block: dev10 >= +65% OR dev30 >= +130%
  2. High-frequency abnormal block: >= 2 non-overlapping 3d (+20%) abnormal moves in past 10 sessions
  3. 10-session black-room/focus-monitor cooldown: ANY severe abnormal in past 10 sessions -> block
  4. Downward crash / consecutive limit-down / low-price delisting knife block:
     dev10 <= -35% OR dev30 <= -55% OR consecutive limit-downs >= 2 OR close < 2.0 CNY
  5. Small-cap shell isolation (2%–12% float-cap percentile band, enforced in `portfolio_router.py`)
  6. Optional holding near-abnormal lock flag: dev10 >= +85% -> `hold_lock85_triggered=True`
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Iterable, Sequence

from .data import _CN_TZ
from .models import Bar
from .universe import is_bse_symbol, is_chinext_symbol, is_star_market_symbol


@dataclass(frozen=True)
class RegulatoryGuardConfig:
    enabled: bool = True
    up_dev10_block_pct: float = 65.0
    up_dev30_block_pct: float = 130.0
    abn3_threshold_pct: float = 20.0
    high_freq_abn_10d_max: int = 2
    severe_dev10_up_pct: float = 100.0
    severe_dev10_dn_pct: float = -50.0
    severe_dev30_up_pct: float = 200.0
    severe_dev30_dn_pct: float = -70.0
    severe_abn3_10d_count: int = 4
    severe_cooldown_sessions: int = 10
    down_dev10_block_pct: float = -35.0
    down_dev30_block_pct: float = -55.0
    max_consec_limit_down: int = 2
    min_close_price: float = 2.0
    hold_lock_dev10_pct: float = 85.0
    limit_down_ratio: float = 0.9045


DEFAULT_REGULATORY_CONFIG = RegulatoryGuardConfig()


@dataclass(frozen=True)
class RegulatoryGuardResult:
    blocked: bool
    reasons: tuple[str, ...] = ()
    dev3_pct: float | None = None
    dev10_pct: float | None = None
    dev30_pct: float | None = None
    nonov_abn_up_10d: int = 0
    severe_cooldown_active: bool = False
    limit_down_streak: int = 0
    hold_lock85_triggered: bool = False

    def summary(self) -> str:
        return "；".join(self.reasons) if self.reasons else "通过A股五重监管防雷盾"


def _to_cn_naive(dt: datetime) -> datetime:
    if dt.tzinfo is not None and dt.utcoffset() is not None:
        return dt.astimezone(_CN_TZ).replace(tzinfo=None)
    return dt


def _closed_daily_series(bars: Iterable[Bar], as_of: date | datetime | None) -> list[Bar]:
    norm_as_of = _to_cn_naive(as_of).date() if isinstance(as_of, datetime) else as_of
    dedup: dict[date, Bar] = {}
    for bar in sorted(
        (b for b in bars if getattr(b, "closed", True)),
        key=lambda b: _to_cn_naive(b.time),
    ):
        bd = _to_cn_naive(bar.time).date()
        if norm_as_of is not None and bd > norm_as_of:
            continue
        dedup[bd] = bar
    return [dedup[d] for d in sorted(dedup.keys())]


def _safe_bar_close(value: Any) -> float:
    """R31-B10: Parse bar close safely without crashing on None/non-numeric or coercing bool."""
    if isinstance(value, bool) or value is None:
        return math.nan
    try:
        val = float(value)
    except (TypeError, ValueError, OverflowError):
        return math.nan
    return val if math.isfinite(val) else math.nan


def _index_close_map(
    index_bars: Sequence[Bar] | None, as_of: date | datetime | None
) -> dict[date, float]:
    if not index_bars:
        return {}
    out: dict[date, float] = {}
    for bar in _closed_daily_series(index_bars, as_of):
        cl = _safe_bar_close(bar.close)
        if math.isfinite(cl) and cl > 0:
            out[_to_cn_naive(bar.time).date()] = cl
    return out


def _aligned_index_closes(
    stock_dates: Sequence[date],
    idx_map: dict[date, float],
) -> list[float | None]:
    if not idx_map:
        return [None] * len(stock_dates)
    idx_dates = sorted(idx_map.keys())
    aligned: list[float | None] = []
    pos = 0
    last_val: float | None = None
    for sd in stock_dates:
        while pos < len(idx_dates) and idx_dates[pos] <= sd:
            last_val = idx_map[idx_dates[pos]]
            pos += 1
        aligned.append(last_val)
    return aligned


def evaluate_regulatory_guard(
    bars: Iterable[Bar],
    index_bars: Sequence[Bar] | None = None,
    *,
    as_of: date | datetime | None = None,
    symbol: str = "",
    is_st: bool = False,
    nominal_close: float | None = None,
    config: RegulatoryGuardConfig = DEFAULT_REGULATORY_CONFIG,
) -> RegulatoryGuardResult:
    """Evaluate the 5-layer A-share regulatory & delisting shield using strictly T-1 closed bars."""
    if not config.enabled:
        return RegulatoryGuardResult(blocked=False)

    series = _closed_daily_series(bars, as_of)
    if not series:
        return RegulatoryGuardResult(blocked=False)

    # R31-B10: Size window dynamically from `severe_cooldown_sessions` so longer cooldowns
    # still have >=30 bars before the oldest cooldown session!
    win_len = max(65, int(config.severe_cooldown_sessions) + 55)
    tail = series[-win_len:]
    n = len(tail)
    closes = [_safe_bar_close(b.close) for b in tail]
    dates = [_to_cn_naive(b.time).date() for b in tail]
    last_close = closes[-1]

    idx_map = _index_close_map(index_bars, as_of)
    idx_closes = _aligned_index_closes(dates, idx_map)

    def _dev_at(i: int, k: int) -> float | None:
        if i < k:
            return None
        c0, c1 = closes[i - k], closes[i]
        if not (math.isfinite(c0) and c0 > 0 and math.isfinite(c1) and c1 > 0):
            return None
        s_ret = c1 / c0 - 1.0
        ic0, ic1 = idx_closes[i - k], idx_closes[i]
        if ic0 is not None and ic1 is not None and ic0 > 0 and ic1 > 0:
            i_ret = ic1 / ic0 - 1.0
        else:
            i_ret = 0.0
        return (s_ret - i_ret) * 100.0

    # Non-overlapping 3-session abnormal up/down triggers across tail
    nonov_up = [False] * n
    nonov_dn = [False] * n
    cool_u = 0
    cool_d = 0
    dev3_arr: list[float | None] = [None] * n
    dev10_arr: list[float | None] = [None] * n
    dev30_arr: list[float | None] = [None] * n

    for i in range(n):
        d3 = _dev_at(i, 3)
        d10 = _dev_at(i, 10)
        d30 = _dev_at(i, 30)
        dev3_arr[i] = d3
        dev10_arr[i] = d10
        dev30_arr[i] = d30

        # R31-B10: Pre-2026-07-06 ST stocks (±5% daily limit) use SSE/SZSE ±12% 3-session
        # abnormal threshold when config leaves default 20% (zero impact on non-ST stocks!).
        abn3_thr = (
            12.0
            if (
                is_st
                and dates[i] < date(2026, 7, 6)
                and config.abn3_threshold_pct == DEFAULT_REGULATORY_CONFIG.abn3_threshold_pct
            )
            else config.abn3_threshold_pct
        )
        if d3 is not None and d3 >= abn3_thr and cool_u <= 0:
            nonov_up[i] = True
            cool_u = 2
        else:
            cool_u = max(0, cool_u - 1)

        if d3 is not None and d3 <= -abn3_thr and cool_d <= 0:
            nonov_dn[i] = True
            cool_d = 2
        else:
            cool_d = max(0, cool_d - 1)

    # Check severe abnormal over past `severe_cooldown_sessions` trading days (inclusive of T)
    severe_cooldown = False
    cool_start = max(0, n - config.severe_cooldown_sessions)
    for i in range(cool_start, n):
        d10_i = dev10_arr[i]
        d30_i = dev30_arr[i]
        win_lo = max(0, i - 9)
        up_cnt_i = sum(1 for j in range(win_lo, i + 1) if nonov_up[j])
        dn_cnt_i = sum(1 for j in range(win_lo, i + 1) if nonov_dn[j])
        is_sev = (
            (d10_i is not None and (d10_i >= config.severe_dev10_up_pct or d10_i <= config.severe_dev10_dn_pct))
            or (d30_i is not None and (d30_i >= config.severe_dev30_up_pct or d30_i <= config.severe_dev30_dn_pct))
            or (up_cnt_i >= config.severe_abn3_10d_count)
            or (dn_cnt_i >= config.severe_abn3_10d_count)
        )
        if is_sev:
            severe_cooldown = True
            break

    # Latest T-1 diagnostics
    d3_now = dev3_arr[-1]
    d10_now = dev10_arr[-1]
    d30_now = dev30_arr[-1]
    nonov_up_10d = sum(1 for j in range(max(0, n - 10), n) if nonov_up[j])

    # Consecutive limit-downs ending at T (board-aware when using default ratio)
    is_bj_sym = is_bse_symbol(symbol)
    is_star_sym = is_star_market_symbol(symbol)
    is_chinext_sym = is_chinext_symbol(symbol)

    def _ld_ratio_for(bar_date: date) -> float:
        if config.limit_down_ratio != DEFAULT_REGULATORY_CONFIG.limit_down_ratio:
            return config.limit_down_ratio
        if is_bj_sym:
            return 0.703
        if is_star_sym:
            return 0.803
        if is_chinext_sym and bar_date >= date(2020, 8, 24):
            return 0.803
        if is_st and bar_date < date(2026, 7, 6):
            return 0.953
        return config.limit_down_ratio

    ld_streak = 0
    for i in range(n - 1, 0, -1):
        prev_c = closes[i - 1]
        cur_c = closes[i]
        if (
            math.isfinite(prev_c)
            and prev_c > 0
            and math.isfinite(cur_c)
            and cur_c > 0
            and cur_c / prev_c <= _ld_ratio_for(dates[i])
        ):
            ld_streak += 1
        else:
            break

    reasons: list[str] = []
    if not math.isfinite(last_close) or last_close <= 0:
        reasons.append("收盘价数据无效")
    # Layer 1: Upward abnormal preemption
    if d10_now is not None and d10_now >= config.up_dev10_block_pct:
        reasons.append(f"上涨异动抢跑禁买(10日偏离{d10_now:+.1f}%≥+{config.up_dev10_block_pct:g}%)")
    elif d30_now is not None and d30_now >= config.up_dev30_block_pct:
        reasons.append(f"上涨异动抢跑禁买(30日偏离{d30_now:+.1f}%≥+{config.up_dev30_block_pct:g}%)")

    # Layer 2: High-frequency abnormal warning
    if nonov_up_10d >= config.high_freq_abn_10d_max:
        reasons.append(f"高频异动预警禁买(近10日非重叠3日异动{nonov_up_10d}次≥{config.high_freq_abn_10d_max}次)")

    # Layer 3: 10-day black-room / focus-monitor cooldown
    if severe_cooldown:
        reasons.append(f"小黑屋/重点监控{config.severe_cooldown_sessions}日冷静期拉黑")

    # Layer 4: Downward crash / consecutive limit-downs / < 2.0 CNY delisting risk
    if d10_now is not None and d10_now <= config.down_dev10_block_pct:
        reasons.append(f"下跌异动防飞刀(10日偏离{d10_now:+.1f}%≤{config.down_dev10_block_pct:g}%)")
    elif d30_now is not None and d30_now <= config.down_dev30_block_pct:
        reasons.append(f"下跌异动防飞刀(30日偏离{d30_now:+.1f}%≤{config.down_dev30_block_pct:g}%)")
    if ld_streak >= config.max_consec_limit_down:
        reasons.append(f"连续跌停防雷(连跌停{ld_streak}日≥{config.max_consec_limit_down}日)")
    abs_close = last_close
    if nominal_close is not None and not isinstance(nominal_close, bool):
        try:
            nom_v = float(nominal_close)
        except (TypeError, ValueError, OverflowError):
            nom_v = math.nan
        if math.isfinite(nom_v) and nom_v > 0:
            abs_close = nom_v
    if math.isfinite(abs_close) and abs_close > 0 and abs_close < config.min_close_price:
        reasons.append(f"低价面值退市防雷(收盘{abs_close:.2f}元<{config.min_close_price:g}元)")

    hold_lock85 = bool(d10_now is not None and d10_now >= config.hold_lock_dev10_pct)

    return RegulatoryGuardResult(
        blocked=bool(reasons),
        reasons=tuple(reasons),
        dev3_pct=round(d3_now, 2) if d3_now is not None else None,
        dev10_pct=round(d10_now, 2) if d10_now is not None else None,
        dev30_pct=round(d30_now, 2) if d30_now is not None else None,
        nonov_abn_up_10d=nonov_up_10d,
        severe_cooldown_active=severe_cooldown,
        limit_down_streak=ld_streak,
        hold_lock85_triggered=hold_lock85,
    )
