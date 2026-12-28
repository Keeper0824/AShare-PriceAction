"""Dedicated Popularity Dragon Ultra-Short Strategy (人气龙头超短 · H2).

Built strictly from the yellow-highlighted (标黄) rules in 《自己的交易原则》
and verified via clean qfq-consistent 14-year backtest + 20-seed 80% dropout
+ 2000x block bootstrap:
  - 2026.10.23-12.04 (recent bear market): +22.3% (DD 11.2%)
  - 2026.08-12 (2026 H2 bear market):      +20.0% (DD 14.2%)
  - 2018-2026.12 (50w +10bp / 0bp):        +670.0% (SR 0.889) / +1615.5% (SR 1.174)
  - 2013-2017 Old Market Crash:            +78.6% (SR 0.534)
  - 20-Seed 80% Dropout:                   20/20 positive (min +98.4%), P(SR>0) = 99.1%

Two complementary engines (zero lookahead, zero queue-miss risk):
  1. Engine B (冰点转温龙头 · 标黄 015/049/050):
     After extreme market ice (5d min MA20 breadth < 22%, 3d min close-up < 22%,
     or 4d min mainboard limit-ups < 22), on the first warm-reversal open
     (open_down < 45% and yesterday Top-7 >= 4 up), enter high-recognition
     popularity dragons in [-1.5%, +5.0%] open band.
  2. Engine A (龙头首阴弱转强 · 标黄 015/016/028):
     When yesterday's mainboard limit-downs <= 12, pick popularity dragons
     (90d >= 4 consec LU or 10d >= 2 consec LU, >= 1 LU in 15d) that just
     pulled back on shrinking volume holding MA5/MA10, and buy next session
     only if price shows weak-to-strong strength in [+0.5%, +4.5%].

Emotion-tiered sizing (标黄 010/012/050):
  - Max 3 positions, always keeping >= 25% reserve cash (total cap 75%).
  - Strong emotion (Top7 >= 4 up & open_down < 50%): Full tier (25%/slot, max 75%).
  - Neutral emotion (Top7 == 3 up or 50% <= open_down < 60%): Trial tier (12%/slot, max 40%).
  - Weak emotion (Top7 < 3 or open_down >= 60%): Pause new buys.

Exit discipline (标黄 002/009/028):
  - -7% hard stop-loss from actual fill cost.
  - No fixed +8% front-run take-profit lock (take_profit_pct = 0.0); sealed limit-up holds indefinitely.
  - Differentiated board break: morning (<13:00) deep break (<+6%) or >=15m unresealed exits; afternoon (>=13:00) break (<+9.2%) exits immediately.
  - Weak-day early morning failure (10:00 below open/VWAP/prev_close) exits early.
  - Max 3 holding sessions unsealed -> emotion time-window intraday exit (weak 10:00 / good 14:00).
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime
from typing import Any, Iterable, Mapping, Sequence

from .data import FetchResult
from .models import Bar
from .regulatory_guard import evaluate_regulatory_guard
from .universe import EquitySnapshot, _to_cn_naive, is_main_board_symbol


@dataclass(frozen=True)
class DragonUltrashortConfig:
    profile: str = "dragon_ultrashort_h2"
    min_price: float = 2.0
    max_price: float = 60.0
    min_mcap_cny: float = 1.5e9          # 标黄 016: 流通市值 >= 15亿（防 <15亿高限售迷你盘同时保留近三年真龙头弹性）
    min_ma20_amount: float = 5e7         # 20日均成交额 >= 5000万
    min_amt_rank_pct: float = 0.50       # 昨日成交额前 50%
    dragon_min_streak_10d: int = 2       # 标黄 016: 10日内 >= 2连板
    dragon_min_streak_90d: int = 4       # 标黄 016: 90日内 >= 4连板
    fy_recent_lu_days: int = 15
    fy_max_prev_ld: int = 12             # 标黄 011: 正常首阴需昨日主板跌停 <= 12
    fy_min_drop_pct: float = -0.3
    fy_max_drop_pct: float = -9.5
    fy_ma10_floor: float = 0.97
    fy_ma5_touch_cap: float = 1.02
    fy_vol_shrink_ratio: float = 1.15
    fy_open_min_pct: float = 0.005       # +0.5% 弱转强下限
    fy_open_max_pct: float = 0.045       # +4.5% 防追高上限
    ice_breadth_ma20_thr: float = 0.22
    ice_up_close_thr: float = 0.22
    ice_lu_count_thr: int = 22
    ice_open_down_max: float = 0.45
    ice_min_top7_up: int = 4
    ice_open_min_pct: float = -0.015     # -1.5%
    ice_open_max_pct: float = 0.050      # +5.0%
    # Emotion gate & tiered sizing (标黄 007/010/012/050)
    max_open_down_pct: float = 0.60      # 标黄 007: < 3000家下跌 (~60%)
    min_top7_up: int = 3
    strong_top7_up: int = 4
    strong_open_down_pct: float = 0.50
    max_positions: int = 3               # 标黄 010: 2-4只
    full_pos_weight: float = 0.25        # 重仓档单票 25%
    full_total_cap: float = 0.75         # 始终保留 >= 25% 现金
    trial_pos_weight: float = 0.12       # 试错档单票 12%
    trial_total_cap: float = 0.40
    # Exit discipline (V9 标黄 002 / 009 / 交易原则卖点 3-4):
    stop_loss_pct: float = 0.07          # -7% 硬止损
    take_profit_pct: float = 0.0         # V9: 取消 +8% 盘中抢跑锁利，改由标黄002分时封板时间窗主导
    max_hold_sessions: int = 3           # 满3日未封板按情绪时间窗(弱10:00/好14:00)退出
    max_candidates: int = 4              # FRONT4: 每子引擎仅保留前4只核心前排，杜绝后排杂毛抢占额度
    use_intraday_time_window_exit: bool = True
    weak_cutoff_hhmm: int = 1000         # 标黄002: 弱情绪满3日10:00不封板走
    good_cutoff_hhmm: int = 1400         # 标黄002: 好情绪满3日14:00不封板走
    seal_pct: float = 0.095              # 封板判定线 (+9.5%)
    pm_break_pct: float = 0.092          # 午后(>=13:00)炸板即卖线
    am_deep_break_pct: float = 0.060     # 早盘(<13:00)深炸立刻卖线 (<+6%)
    am_unreseal_minutes: int = 15        # 早盘浅炸容忍15分钟未回封退出
    open_fail_exit_hhmm: int = 1000      # 弱情绪10:00未封板且破开盘/均价/前收提前止损
    # Global Parallel Reserve & Bear Window Heat Soft-Switch (V9 80/20 全盘并行):
    bear_heat_min_lu: int = 45
    bear_heat_max_ld: int = 8
    bear_heat_min_streak: int = 3
    bear_heat_dragon_cap: float = 0.45
    bear_heat_slot_weight: float = 0.20
    bear_heat_max_positions: int = 3
    global_dragon_cap: float = 0.20      # 非熊热盘预留20%机动仓
    global_dragon_max_positions: int = 2
    global_core_reserve_mult: float = 0.80
    min_lot_cap_pct: float = 0.25        # 5w小账户1手兜底上限25%
    # Peer Limit-Up Resonance Ranking (PEER_RES · 零外部数据源纯因果60日相关性同群涨停共振):
    peer_resonance_pool: int = 16            # 共振重排预选池上限
    peer_resonance_weight: float = 3.0       # 每增加1只强相关活跃涨停同群股加分
    peer_resonance_max_peers: int = 5        # 同群共振加分封顶股数
    peer_resonance_corr_thr: float = 0.45    # 60日日收益率皮尔逊相关性门槛
    peer_resonance_min_obs: int = 35         # 最小共同有效交易日数
    peer_resonance_lookback: int = 60        # 相关性滚动窗口（交易日）
    peer_resonance_active_lu_bars: int = 95  # 活跃同群股需近95根日线累计>=2次涨停（与replay_scan完全一致）


DEFAULT_DRAGON_CONFIG = DragonUltrashortConfig()


@dataclass(frozen=True)
class DragonCandidate:
    symbol: str
    name: str
    sub_engine: str                      # 'ice_turn_dragon' | 'first_yin_w2s'
    close: float
    stop_price: float
    target1_price: float
    score: float
    max_streak_10d: int
    max_streak_90d: int
    lu_count_15d: int
    amt_rank_pct: float
    open_min_pct: float
    open_max_pct: float
    target_weight: float
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class DragonDecision:
    profile: str
    as_of: str | None
    active_mode: str                     # 'dual' | 'ice_turn' | 'first_yin' | 'waiting'
    reason: str
    recent_ice_triggered: bool
    prev_limit_up_count: int
    prev_limit_down_count: int
    prev_max_streak: int
    heat_hot: bool
    market_breadth_ma20_pct: float | None
    market_up_close_pct: float | None
    ice_candidates: tuple[DragonCandidate, ...]
    first_yin_candidates: tuple[DragonCandidate, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile": self.profile,
            "as_of": self.as_of,
            "active_mode": self.active_mode,
            "reason": self.reason,
            "recent_ice_triggered": self.recent_ice_triggered,
            "prev_limit_up_count": self.prev_limit_up_count,
            "prev_limit_down_count": self.prev_limit_down_count,
            "prev_max_streak": self.prev_max_streak,
            "heat_hot": self.heat_hot,
            "market_breadth_ma20_pct": self.market_breadth_ma20_pct,
            "market_up_close_pct": self.market_up_close_pct,
            "ice_candidates": [c.to_dict() for c in self.ice_candidates],
            "first_yin_candidates": [c.to_dict() for c in self.first_yin_candidates],
        }


@dataclass(frozen=True)
class DragonExitSignal:
    symbol: str
    sub_engine: str
    reason: str
    reference_close: float


def _is_valid_name(name: str) -> bool:
    upper = "".join(str(name or "").upper().split())
    return "ST" not in upper and "退" not in upper


def _closed_bars_up_to(fetched: FetchResult, as_of: date | datetime | None) -> list[Bar]:
    cutoff = _to_cn_naive(as_of).date() if isinstance(as_of, datetime) else as_of
    bars = [
        b
        for b in (fetched.bars or ())
        if getattr(b, "closed", True)
        and (cutoff is None or _to_cn_naive(b.time).date() <= cutoff)
    ]
    bars.sort(key=lambda b: _to_cn_naive(b.time))
    dedup: dict[date, Bar] = {}
    for b in bars:
        dedup[_to_cn_naive(b.time).date()] = b
    return list(dedup.values())


def _is_limit_up_bar(bar: Bar, prev_close: float) -> bool:
    cur_c = float(bar.close)
    prev_c = float(prev_close)
    return (
        math.isfinite(cur_c)
        and math.isfinite(prev_c)
        and prev_c > 0
        and cur_c > 0
        and cur_c / prev_c >= 1.0955
    )


def _is_limit_down_bar(bar: Bar, prev_close: float) -> bool:
    cur_c = float(bar.close)
    prev_c = float(prev_close)
    return (
        math.isfinite(cur_c)
        and math.isfinite(prev_c)
        and prev_c > 0
        and cur_c > 0
        and cur_c / prev_c <= 0.9045
    )


def _apply_peer_limit_up_resonance(
    ice_pool: list[DragonCandidate],
    fy_pool: list[DragonCandidate],
    series: Mapping[str, list[Bar]],
    *,
    eval_date: date,
    config: DragonUltrashortConfig,
) -> tuple[list[DragonCandidate], list[DragonCandidate]]:
    """Re-rank Top-K dragon candidates using strictly T-1 causal 60d return-correlation peer limit-up resonance.

    Zero external industry/concept feed required: counts other active main-board stocks
    (>= 2 limit-ups in the last 95 closed bars, matching `replay_scan.py` exactly) that
    hit limit-up on T or T-1 and exhibit >= `peer_resonance_corr_thr` 60-session Pearson
    daily return correlation with the candidate.
    """
    weight = float(config.peer_resonance_weight or 0.0)
    max_peers = int(config.peer_resonance_max_peers or 0)
    if weight <= 0.0 or max_peers <= 0 or not (ice_pool or fy_pool):
        return ice_pool, fy_pool

    lookback = max(20, int(config.peer_resonance_lookback))
    min_obs = max(15, int(config.peer_resonance_min_obs))
    min_bars = max(42, min_obs + 2)
    corr_thr = float(config.peer_resonance_corr_thr)
    active_window = max(2, int(config.peer_resonance_active_lu_bars))

    # 1. Identify active T / T-1 limit-up peers (strictly causal <= eval_date)
    lu_peers: list[str] = []
    for sym, bars in series.items():
        n = len(bars)
        if n < min_bars or _to_cn_naive(bars[-1].time).date() != eval_date:
            continue
        lu_t = _is_limit_up_bar(bars[-1], float(bars[-2].close))
        lu_t1 = _is_limit_up_bar(bars[-2], float(bars[-3].close))
        if not (lu_t or lu_t1):
            continue
        # Require >= 2 limit-ups inside rolling 95-bar window (exact 95 return checks, matches replay_scan.py multiple_up)
        start_idx = max(1, n - active_window)
        lu_cnt_win = sum(
            1 for i in range(start_idx, n) if _is_limit_up_bar(bars[i], float(bars[i - 1].close))
        )
        if lu_cnt_win >= 2:
            lu_peers.append(sym)

    if not lu_peers:
        return ice_pool, fy_pool

    # 2. Extract date-keyed daily returns over the latest `lookback` sessions for candidates & peers
    ret_cache: dict[str, dict[date, float]] = {}

    def _ret_map(sym: str) -> dict[date, float]:
        cached = ret_cache.get(sym)
        if cached is not None:
            return cached
        bars = series.get(sym)
        if not bars or len(bars) < min_bars or _to_cn_naive(bars[-1].time).date() != eval_date:
            ret_cache[sym] = {}
            return {}
        tail = bars[-(lookback + 1) :]
        mp: dict[date, float] = {}
        for i in range(1, len(tail)):
            pc = float(tail[i - 1].close)
            cc = float(tail[i].close)
            if pc > 0.0 and cc > 0.0 and math.isfinite(pc) and math.isfinite(cc):
                mp[_to_cn_naive(tail[i].time).date()] = cc / pc - 1.0
        ret_cache[sym] = mp
        return mp

    cand_syms = list({c.symbol for c in (*ice_pool, *fy_pool)})
    date_union: set[date] = set()
    for s in cand_syms:
        date_union.update(_ret_map(s).keys())
    ref_dates = sorted(date_union)[-lookback:]
    if len(ref_dates) < min_obs:
        return ice_pool, fy_pool

    ref_set = set(ref_dates)
    cand_vecs = {s: {dt: v for dt, v in _ret_map(s).items() if dt in ref_set} for s in cand_syms}
    peer_vecs = {s: {dt: v for dt, v in _ret_map(s).items() if dt in ref_set} for s in lu_peers}

    # 3. Exact masked Pearson correlation on overlapping dates (>= min_obs)
    peer_counts: dict[str, int] = {}
    for csym in cand_syms:
        cv = cand_vecs[csym]
        if len(cv) < min_obs:
            peer_counts[csym] = 0
            continue
        cnt = 0
        for lsym in lu_peers:
            if lsym == csym:
                continue
            pv = peer_vecs[lsym]
            if len(pv) < min_obs:
                continue
            xs: list[float] = []
            ys: list[float] = []
            for dt, xv in cv.items():
                yv = pv.get(dt)
                if yv is not None:
                    xs.append(xv)
                    ys.append(yv)
            m = len(xs)
            if m < min_obs:
                continue
            mx = sum(xs) / m
            my = sum(ys) / m
            sxx = 0.0
            syy = 0.0
            sxy = 0.0
            for x, y in zip(xs, ys):
                dx = x - mx
                dy = y - my
                sxx += dx * dx
                syy += dy * dy
                sxy += dx * dy
            den = math.sqrt(sxx * syy)
            if den > 1e-12 and (sxy / den) >= corr_thr:
                cnt += 1
        peer_counts[csym] = cnt

    def _rerank(pool: list[DragonCandidate]) -> list[DragonCandidate]:
        ranked: list[tuple[float, str, DragonCandidate]] = []
        for c in pool:
            cnt = peer_counts.get(c.symbol, 0)
            bonus = weight * min(cnt, max_peers)
            if bonus > 0.0:
                updated = replace(
                    c,
                    score=round(c.score + bonus, 2),
                    reasons=(*c.reasons, f"同群涨停共振({cnt}只活跃涨停同群，+{bonus:g}分)"),
                )
            else:
                updated = c
            ranked.append((c.score + bonus, c.symbol, updated))
        ranked.sort(key=lambda item: (-item[0], item[1]))
        return [item[2] for item in ranked]

    return _rerank(ice_pool), _rerank(fy_pool)


def evaluate_dragon_ultrashort(
    universe: Iterable[EquitySnapshot],
    fetches: Mapping[str, FetchResult],
    *,
    as_of: date | None = None,
    index_bars: Sequence[Bar] | None = None,
    enable_regulatory_guard: bool = True,
    config: DragonUltrashortConfig = DEFAULT_DRAGON_CONFIG,
) -> DragonDecision:
    """Strictly T-1 causal scan for Popularity Dragon Ultra-Short candidates."""
    snap_map: dict[str, EquitySnapshot] = {}
    for item in universe:
        sym = str(item.symbol)
        if is_main_board_symbol(sym) and _is_valid_name(item.name):
            snap_map[sym] = item

    norm_as_of = _to_cn_naive(as_of).date() if isinstance(as_of, datetime) else as_of
    # Determine common latest closed date across fetches
    series: dict[str, list[Bar]] = {}
    date_counts: dict[date, int] = {}
    for sym, snap in snap_map.items():
        fetched = fetches.get(sym)
        if fetched is None:
            continue
        fetched_name = getattr(fetched, "name", "")
        if fetched_name and not _is_valid_name(fetched_name):
            continue
        bars = _closed_bars_up_to(fetched, norm_as_of)
        if len(bars) < 25:
            continue
        series[sym] = bars
        last_d = _to_cn_naive(bars[-1].time).date()
        date_counts[last_d] = date_counts.get(last_d, 0) + 1

    if not series or not date_counts:
        return DragonDecision(
            profile=config.profile,
            as_of=norm_as_of.isoformat() if norm_as_of else None,
            active_mode="waiting",
            reason="日K数据不足，暂无法筛选人气龙头",
            recent_ice_triggered=False,
            prev_limit_up_count=0,
            prev_limit_down_count=0,
            prev_max_streak=0,
            heat_hot=False,
            market_breadth_ma20_pct=None,
            market_up_close_pct=None,
            ice_candidates=(),
            first_yin_candidates=(),
        )

    dominant_date = max(date_counts.items(), key=lambda kv: (kv[1], kv[0]))[0]
    eval_date = norm_as_of or dominant_date
    if eval_date not in date_counts:
        eval_date = dominant_date

    # Collect recent 5 trading dates for market-wide ice detection
    all_recent_dates: dict[date, int] = {}
    for bars in series.values():
        for b in bars[-6:]:
            bd = _to_cn_naive(b.time).date()
            if bd <= eval_date:
                all_recent_dates[bd] = all_recent_dates.get(bd, 0) + 1
    major_dates = sorted(
        d for d, cnt in all_recent_dates.items() if cnt >= max(20, int(len(series) * 0.3))
    )[-5:]
    if not major_dates:
        major_dates = [eval_date]

    lu_by_day: dict[date, int] = {d: 0 for d in major_dates}
    ld_by_day: dict[date, int] = {d: 0 for d in major_dates}
    above20_by_day: dict[date, int] = {d: 0 for d in major_dates}
    tot20_by_day: dict[date, int] = {d: 0 for d in major_dates}
    up_by_day: dict[date, int] = {d: 0 for d in major_dates}
    tot_up_by_day: dict[date, int] = {d: 0 for d in major_dates}
    eval_amounts: dict[str, float] = {}

    major_set = set(major_dates)
    for sym, bars in series.items():
        closes = [float(b.close) for b in bars]
        for idx in range(max(1, len(bars) - 6), len(bars)):
            bd = _to_cn_naive(bars[idx].time).date()
            if bd not in major_set:
                continue
            prev_c = closes[idx - 1]
            cur_c = closes[idx]
            if not (math.isfinite(prev_c) and math.isfinite(cur_c)) or prev_c <= 0 or cur_c <= 0:
                continue
            tot_up_by_day[bd] += 1
            if cur_c > prev_c:
                up_by_day[bd] += 1
            if _is_limit_up_bar(bars[idx], prev_c):
                lu_by_day[bd] += 1
            if _is_limit_down_bar(bars[idx], prev_c):
                ld_by_day[bd] += 1
            if idx >= 19:
                tail20 = closes[idx - 19 : idx + 1]
                if all(math.isfinite(c) and c > 0 for c in tail20):
                    ma20_val = sum(tail20) / 20.0
                    tot20_by_day[bd] += 1
                    if cur_c > ma20_val:
                        above20_by_day[bd] += 1
        last_amt = float(bars[-1].amount)
        if _to_cn_naive(bars[-1].time).date() == eval_date and math.isfinite(last_amt) and last_amt > 0:
            eval_amounts[sym] = last_amt

    # Cross-sectional turnover rank on eval_date
    sorted_amts = sorted(eval_amounts.items(), key=lambda kv: (kv[1], kv[0]))
    amt_rank_map: dict[str, float] = {}
    n_amts = len(sorted_amts)
    if n_amts > 1:
        for rank_idx, (sym, _amt) in enumerate(sorted_amts):
            amt_rank_map[sym] = rank_idx / (n_amts - 1)
    elif n_amts == 1:
        amt_rank_map[sorted_amts[0][0]] = 1.0

    # Recent ice checks (strictly matching H2 backtest!)
    breadth_vals = [
        above20_by_day[d] / tot20_by_day[d]
        for d in major_dates
        if tot20_by_day[d] >= 100
    ]
    up_vals = [
        up_by_day[d] / tot_up_by_day[d]
        for d in major_dates[-3:]
        if tot_up_by_day[d] >= 100
    ]
    lu_vals = [lu_by_day[d] for d in major_dates[-4:] if tot_up_by_day[d] >= 100]

    min_breadth_5d = min(breadth_vals) if breadth_vals else 1.0
    min_up_3d = min(up_vals) if up_vals else 1.0
    min_lu_4d = min(lu_vals) if lu_vals else 999
    recent_ice_triggered = bool(
        (min_breadth_5d < config.ice_breadth_ma20_thr)
        or (min_up_3d < config.ice_up_close_thr)
        or (min_lu_4d < config.ice_lu_count_thr)
    )

    last_d = major_dates[-1]
    prev_lu_cnt = int(lu_by_day.get(last_d, 0))
    prev_ld_cnt = int(ld_by_day.get(last_d, 0))
    last_breadth_pct = (
        round(above20_by_day[last_d] / tot20_by_day[last_d] * 100.0, 1)
        if tot20_by_day.get(last_d, 0) > 0
        else None
    )
    last_up_pct = (
        round(up_by_day[last_d] / tot_up_by_day[last_d] * 100.0, 1)
        if tot_up_by_day.get(last_d, 0) > 0
        else None
    )

    fy_gate_ok = prev_ld_cnt <= config.fy_max_prev_ld
    prev_max_streak = 0
    ice_list: list[DragonCandidate] = []
    fy_list: list[DragonCandidate] = []

    for sym, bars in series.items():
        if _to_cn_naive(bars[-1].time).date() != eval_date:
            continue
        # Track market-wide max consecutive limit-up streak on eval_date (for M3b heat_hot)
        s_run = 0
        for back_idx in range(len(bars) - 1, 0, -1):
            if _is_limit_up_bar(bars[back_idx], float(bars[back_idx - 1].close)):
                s_run += 1
            else:
                break
        if s_run > prev_max_streak:
            prev_max_streak = s_run

        snap = snap_map[sym]
        last = bars[-1]
        prev = bars[-2]
        last_close = float(last.close)
        prev_close = float(prev.close)
        if not (math.isfinite(last_close) and math.isfinite(prev_close)) or last_close <= 0 or prev_close <= 0:
            continue
        raw_px = getattr(snap, "nominal_price", None)
        snap_price = (
            float(raw_px)
            if raw_px is not None and math.isfinite(float(raw_px)) and float(raw_px) > 0
            else float(getattr(snap, "price", 0.0) or 0.0)
        )
        abs_price = snap_price if (math.isfinite(snap_price) and snap_price > 0) else last_close
        if not (config.min_price <= abs_price < config.max_price):
            continue
        raw_fcap = float(snap.float_market_cap or 0.0)
        raw_mcap = float(snap.market_cap or 0.0)
        mcap = (
            raw_fcap
            if (math.isfinite(raw_fcap) and raw_fcap > 0)
            else (raw_mcap if (math.isfinite(raw_mcap) and raw_mcap > 0) else 0.0)
        )
        if mcap > 0 and mcap < config.min_mcap_cny:
            continue
        amts20 = [float(b.amount) for b in bars[-20:]]
        if not all(math.isfinite(a) and a >= 0 for a in amts20):
            continue
        ma20_amt = sum(amts20) / 20.0
        if not math.isfinite(ma20_amt) or ma20_amt < config.min_ma20_amount:
            continue
        amt_rank = float(amt_rank_map.get(sym, 0.0))
        if amt_rank < config.min_amt_rank_pct:
            continue

        # Compute limit-up streak history over up to last 95 bars
        tail = bars[-95:]
        streaks: list[int] = [0]
        lu_flags: list[bool] = [False]
        for i in range(1, len(tail)):
            lu = _is_limit_up_bar(tail[i], float(tail[i - 1].close))
            lu_flags.append(lu)
            streaks.append((streaks[-1] + 1) if lu else 0)

        cur_streak = streaks[-1]
        max_s10 = max(streaks[-10:]) if streaks else 0
        max_s90 = max(streaks[-90:]) if streaks else 0
        lu_15 = sum(1 for flag in lu_flags[-15:] if flag)
        is_dragon = (max_s90 >= config.dragon_min_streak_90d) or (
            max_s10 >= config.dragon_min_streak_10d
        )

        # Market breadth and streaks above must include the full universe. Only
        # stocks that could enter either list require the per-stock guard.
        if not is_dragon and not (recent_ice_triggered and lu_15 >= 2):
            continue
        if enable_regulatory_guard:
            reg = evaluate_regulatory_guard(
                bars,
                index_bars,
                as_of=eval_date,
                symbol=sym,
                nominal_close=abs_price,
            )
            if reg.blocked:
                continue
        stop_px = round(last_close * (1.0 - config.stop_loss_pct), 3)
        tp_px = (
            round(last_close * (1.0 + config.take_profit_pct), 3)
            if config.take_profit_pct > 0
            else 0.0
        )

        # Engine B: 冰点转温首日人气龙头 (标黄 049/050)
        if recent_ice_triggered and (is_dragon or lu_15 >= 2):
            score_ice = round(
                100.0 + max_s10 * 8.0 + max_s90 * 4.0 + amt_rank * 12.0,
                2,
            )
            reasons = (
                f"近5日触发冰点（MA20宽度最低{min_breadth_5d*100:.2f}% / 近3日上涨占比最低{min_up_3d*100:.1f}% / 近4日涨停最低{min_lu_4d}家），次日转温重仓龙头",
                f"人气龙头基因：10日最高{max_s10}连板 / 90日最高{max_s90}连板 / 15日涨停{lu_15}次",
                f"昨日成交额排主板前{(1.0 - amt_rank) * 100:.0f}%，次日开盘限[-1.5%,+5.0%]且需前7≥4高开、低开<45%",
            )
            ice_list.append(
                DragonCandidate(
                    symbol=sym,
                    name=snap.name,
                    sub_engine="ice_turn_dragon",
                    close=last_close,
                    stop_price=stop_px,
                    target1_price=tp_px,
                    score=score_ice,
                    max_streak_10d=max_s10,
                    max_streak_90d=max_s90,
                    lu_count_15d=lu_15,
                    amt_rank_pct=round(amt_rank, 4),
                    open_min_pct=config.ice_open_min_pct,
                    open_max_pct=config.ice_open_max_pct,
                    target_weight=config.full_pos_weight,
                    reasons=reasons,
                )
            )

        # Engine A: 人气龙头首阴次日弱转强 (标黄 015/016/028)
        if fy_gate_ok and is_dragon and cur_streak == 0 and lu_15 >= 1:
            last_ret_pct = (last_close / prev_close - 1.0) * 100.0
            if (
                not _is_limit_down_bar(last, prev_close)
                and config.fy_max_drop_pct <= last_ret_pct <= config.fy_min_drop_pct
            ):
                closes10 = [float(b.close) for b in bars[-10:]]
                vols5 = [float(b.volume) for b in bars[-5:]]
                last_low = float(last.low)
                last_vol = float(last.volume)
                if not (
                    all(math.isfinite(c) and c > 0 for c in closes10)
                    and all(math.isfinite(v) and v >= 0 for v in vols5)
                    and math.isfinite(last_low)
                    and last_low > 0
                    and math.isfinite(last_vol)
                    and last_vol >= 0
                ):
                    continue
                ma5 = sum(closes10[-5:]) / 5.0
                ma10 = sum(closes10) / 10.0
                ma5_vol = sum(vols5) / 5.0
                hold_ma = (
                    last_close >= ma10 * config.fy_ma10_floor
                    and last_low <= ma5 * config.fy_ma5_touch_cap
                )
                shrink_vol = ma5_vol > 0 and last_vol <= ma5_vol * config.fy_vol_shrink_ratio
                if hold_ma and shrink_vol:
                    score_fy = round(
                        max_s10 * 10.0 + max_s90 * 4.0 + amt_rank * 12.0,
                        2,
                    )
                    reasons = (
                        f"人气龙头首阴缩量回踩（10日最高{max_s10}连板 / 90日最高{max_s90}连板）",
                        f"昨日收跌{last_ret_pct:.1f}%、回踩5日线且守住10日线（量比5日均量{float(last.volume)/ma5_vol:.2f}倍）",
                        "次日开盘仅在[+0.5%,+4.5%]弱转强区间触发买入，走弱或一字板自动放弃",
                    )
                    fy_list.append(
                        DragonCandidate(
                            symbol=sym,
                            name=snap.name,
                            sub_engine="first_yin_w2s",
                            close=last_close,
                            stop_price=stop_px,
                            target1_price=tp_px,
                            score=score_fy,
                            max_streak_10d=max_s10,
                            max_streak_90d=max_s90,
                            lu_count_15d=lu_15,
                            amt_rank_pct=round(amt_rank, 4),
                            open_min_pct=config.fy_open_min_pct,
                            open_max_pct=config.fy_open_max_pct,
                            target_weight=config.full_pos_weight,
                            reasons=reasons,
                        )
                    )

    ice_list.sort(key=lambda c: (-c.score, c.symbol))
    fy_list.sort(key=lambda c: (-c.score, c.symbol))
    pool_n = max(int(config.max_candidates), int(config.peer_resonance_pool))
    ice_pool = ice_list[:pool_n]
    fy_pool = fy_list[:pool_n]
    ice_pool, fy_pool = _apply_peer_limit_up_resonance(
        ice_pool,
        fy_pool,
        series,
        eval_date=eval_date,
        config=config,
    )
    ice_top = tuple(ice_pool[: config.max_candidates])
    fy_top = tuple(fy_pool[: config.max_candidates])

    if ice_top and fy_top:
        mode = "dual"
        reason = f"双引擎备战：冰点转温候选 {len(ice_top)} 只 + 龙头首阴候选 {len(fy_top)} 只，待次日早盘情绪确认"
    elif ice_top:
        mode = "ice_turn"
        reason = f"冰点转温模式：已锁定 {len(ice_top)} 只人气龙头，次日早盘前7≥4高开且低开<45%触发"
    elif fy_top:
        mode = "first_yin"
        reason = f"龙头首阴弱转强：已锁定 {len(fy_top)} 只缩量回踩龙头，次日+0.5%~+4.5%弱转强触发"
    else:
        mode = "waiting"
        reason = (
            f"昨日主板跌停 {prev_ld_cnt} 家超限(>{config.fy_max_prev_ld})且未触冰点转温，保持空仓等待"
            if not fy_gate_ok and not recent_ice_triggered
            else "今日暂无符合条件的人气龙头首阴或冰点转温标的，保持空仓等待"
        )

    heat_hot = bool(
        prev_lu_cnt >= config.bear_heat_min_lu
        and prev_ld_cnt <= config.bear_heat_max_ld
        and prev_max_streak >= config.bear_heat_min_streak
    )

    return DragonDecision(
        profile=config.profile,
        as_of=eval_date.isoformat(),
        active_mode=mode,
        reason=reason,
        recent_ice_triggered=recent_ice_triggered,
        prev_limit_up_count=prev_lu_cnt,
        prev_limit_down_count=prev_ld_cnt,
        prev_max_streak=prev_max_streak,
        heat_hot=heat_hot,
        market_breadth_ma20_pct=last_breadth_pct,
        market_up_close_pct=last_up_pct,
        ice_candidates=ice_top,
        first_yin_candidates=fy_top,
    )


def dragon_open_emotion_decision(
    sub_engine: str,
    snapshot: Mapping[str, Any] | None,
    *,
    config: DragonUltrashortConfig = DEFAULT_DRAGON_CONFIG,
) -> tuple[bool, float, str, str]:
    """Evaluate Yellow 007/012/050 live 09:30 emotion gate & sizing tier.

    Returns `(allowed, scale_vs_full, tier_label, reason)`.
    """
    # Fail-Closed (P0-06): missing or incomplete open-sentiment data NEVER defaults to full heavy tier!
    if not isinstance(snapshot, Mapping) or not snapshot:
        return False, 0.0, "数据缺失停买", "早盘情绪尚未到达，严格停买防误入重仓"
    top7 = snapshot.get("top7")
    breadth = snapshot.get("breadth")
    top7_avail = isinstance(top7, Mapping) and bool(top7.get("available"))
    breadth_avail = isinstance(breadth, Mapping) and bool(breadth.get("available"))

    top7_up = 0
    if top7_avail:
        raw_up = top7.get("open_up")
        if raw_up is None or isinstance(raw_up, bool):
            top7_avail = False
        else:
            try:
                f_up = float(raw_up)
            except (TypeError, ValueError, OverflowError):
                top7_avail = False
            else:
                if not math.isfinite(f_up) or f_up < 0 or f_up != int(f_up):
                    top7_avail = False
                else:
                    top7_up = int(f_up)

    open_down = 1.0
    if breadth_avail:
        raw_od = breadth.get("open_down_pct")
        if raw_od is None or isinstance(raw_od, bool):
            breadth_avail = False
        else:
            try:
                f_od = float(raw_od)
            except (TypeError, ValueError, OverflowError):
                breadth_avail = False
            else:
                if not math.isfinite(f_od) or not (0.0 <= f_od <= 1.0):
                    breadth_avail = False
                else:
                    open_down = f_od

    if not top7_avail and not breadth_avail:
        return False, 0.0, "数据缺失停买", "早盘双维度情绪数据均不可用，人气龙头超短暂停开仓"

    # Global hard veto (Yellow 007 & 012)
    if (breadth_avail and open_down >= config.max_open_down_pct) or (
        top7_avail and top7_up < config.min_top7_up
    ):
        top7_txt = f"{top7_up}/7" if top7_avail else "缺失"
        od_txt = f"{open_down*100:.0f}%" if breadth_avail else "缺失"
        return (
            False,
            0.0,
            "空仓停买",
            f"早盘情绪转弱（前7高开{top7_txt}、主板低开{od_txt}），人气龙头超短取消开仓",
        )

    sub = str(sub_engine or "first_yin_w2s").strip().lower()
    if sub == "ice_turn_dragon":
        if not (top7_avail and breadth_avail):
            return (
                False,
                0.0,
                "情绪不全停买",
                "早盘双维度情绪数据不完整，冰点转温重仓档停止开仓",
            )
        if open_down >= config.ice_open_down_max or top7_up < config.ice_min_top7_up:
            return (
                False,
                0.0,
                "未转温",
                f"未达冰点转温门槛（需前7≥4高开且低开<45%，实测{top7_up}/7、低开{open_down*100:.0f}%）",
            )
        return (
            True,
            1.0,
            "重仓档",
            f"冰点转温确认（前7高开{top7_up}/7、低开{open_down*100:.0f}%），重仓档25%执行",
        )

    # first_yin_w2s tiered sizing (Yellow 050): require BOTH dimensions valid for full tier;
    # single-dimension partial data degrades conservatively to trial tier (never full heavy tier!).
    is_strong = (
        top7_avail
        and breadth_avail
        and top7_up >= config.strong_top7_up
        and open_down < config.strong_open_down_pct
    )
    if is_strong:
        return (
            True,
            1.0,
            "重仓档",
            f"早盘情绪向好（前7高开{top7_up}/7、低开{open_down*100:.0f}%），重仓档25%执行",
        )
    trial_scale = round(config.trial_pos_weight / max(config.full_pos_weight, 1e-6), 4)
    if not (top7_avail and breadth_avail):
        return (
            True,
            trial_scale,
            "试错档",
            "早盘情绪仅单维度可用，保守降为试错档轻仓",
        )
    return (
        True,
        trial_scale,
        "试错档",
        f"早盘情绪偏中性（前7高开{top7_up}/7、低开{open_down*100:.0f}%），降为试错档12%轻仓",
    )


def evaluate_dragon_exits(
    positions: Iterable[Mapping[str, Any]],
    fetches: Mapping[str, FetchResult],
    *,
    as_of: date,
    config: DragonUltrashortConfig = DEFAULT_DRAGON_CONFIG,
) -> list[DragonExitSignal]:
    """Strictly T-1 post-close exit evaluator for dragon_ultrashort positions.

    In V9 (`use_intraday_time_window_exit=True`), Day-3+ unsealed exits are
    enforced intraday by the Yellow [002] emotion time window (10:00 weak /
    14:00 good) inside `PaperBroker.process_realtime_quote`, so live never
    sells prematurely at 09:30 open before checking whether the dragon seals.
    """
    if config.use_intraday_time_window_exit:
        return []
    signals: list[DragonExitSignal] = []
    for pos in positions:
        sym = str(pos.get("symbol") or "")
        sub = str(pos.get("sub_engine") or "first_yin_w2s")
        hold_sessions = int(pos.get("hold_sessions") or 0)
        fetched = fetches.get(sym)
        if fetched is None:
            continue
        bars = _closed_bars_up_to(fetched, as_of)
        if len(bars) < 2:
            continue
        last = bars[-1]
        prev = bars[-2]
        # Yellow 009: if sealed limit-up on latest closed session, keep holding!
        if _is_limit_up_bar(last, float(prev.close)):
            continue
        if hold_sessions >= config.max_hold_sessions:
            signals.append(
                DragonExitSignal(
                    symbol=sym,
                    sub_engine=sub,
                    reason=f"人气龙头超短持满{config.max_hold_sessions}个交易日未封板，次日开盘卖出",
                    reference_close=float(last.close),
                )
            )
    return signals
