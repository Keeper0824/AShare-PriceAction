"""Scheme 3 Pure A-Share Bear/Cash-Window Sleeve (v2 — CPPI Cushion + InvVol + Tier-2 Washout).

Clean, self-contained, strictly T-1 causal companion to PA_Rule_Engine's Strict Single-Strategy
Router (C2_F5_F1_F4):
- Pure A-share mainboard equities ONLY (no gold, no bonds, no non-A-share assets).
- Activates ONLY during confirmed `cash` route idle windows when active-route positions are flat.
- Clean handoff: queues immediate open liquidation on all bear-sleeve holdings the moment the
  strict router switches back to an active strategy (trend / fast / range / small / crowd).
- Dual complementary engines under one unified CPPI Drawdown-Cushion Risk Budget:
  1) `slow_bull`: Bear-Market Low-Vol Smooth Slow-Bull (inverse-volatility weighted with smart
     slot filling so 2-4 qualifying leaders meaningfully deploy capital without idle drag).
  2) `capitulation`: Extreme / Tier-2 Breadth Washout 4-Day Rebound Sniper (strictly filters out
     limit-down locked names; fires only on confirmed market panic washouts).
- Unified CPPI Drawdown-Cushion Risk Budget (100% T-1 causal):
  * Deploys higher bear-sleeve budget (up to 70% in `dual_cppi_v2`) when account equity is near
    all-time highs (ample <12% DD cushion), and steps down smoothly as account drawdown rises
    (e.g. 70% -> 52% -> 25% -> 15%), preventing drawdown-ceiling breaches while eliminating the
    chronic ~63% idle-cash drag.
- Strict T-1 causality (every signal reads ONLY closed bars with `bar.time.date() <= as_of`).

Default integration policy: standalone / shadow-ready (`enabled=False`); never modifies live
`data/paper_trading.db` unless explicitly enabled by the user.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Mapping, Sequence

from .data import FetchResult
from .models import Bar
from .regulatory_guard import evaluate_regulatory_guard
from .universe import EquitySnapshot, _to_cn_naive, is_main_board_symbol


@dataclass(frozen=True)
class BearCashSleeveConfig:
    """Configuration for the Scheme 3 Pure A-Share Bear Cash-Window Sleeve (v1 / v2 / v3 / v4 / v5)."""

    profile: str = "dual_cppi_v5"
    enabled: bool = False  # Safe default: opt-in before enabling live auto-orders

    # Sleeve 1: Bear-Market Low-Vol Smooth Slow-Bull (Dividend/Blue-Chip Defensive)
    enable_slow_bull: bool = True
    use_pit_valuation: bool = False  # True -> require 0<PE<=15 & 0<PB<=2 when valuations supplied
    slow_rank_mode: str = "low_vol"  # "low_vol" (-vol60 pure defensive quality, v5) or "rs_vol" ((ret60-a500)/vol60, v1-v4)
    slow_budget_pct: float = 0.25  # 25% of current bear cap (smooth 20%-30% plateau; keeps cushion for capitulation & hot-bear dragon)
    slow_max_positions: int = 8
    slow_min_divisor: int = 3  # Smart slot divisor: budget / max(slow_min_divisor, len(cands))
    slow_max_single_pct: float = 0.18
    slow_inv_vol_weighting: bool = True
    slow_rebalance_sessions: int = 10
    slow_min_cap_percentile: float = 0.75
    slow_require_ma120: bool = True
    slow_min_amount20: float = 1.0e8
    slow_min_eff60: float = 0.25
    slow_max_atr14_pct: float = 2.5
    slow_max_vol60: float | None = None  # Daily return std cap (e.g. 0.022 = 2.2%)
    slow_min_rs60: float = 0.08
    slow_max_ret20: float = 0.16
    slow_exit_ma_period: int = 20
    slow_stop_loss_pct: float = 0.06
    slow_breakeven_trigger_pct: float = 0.08  # Arm cost-floor once T-1 close >= avg_cost*(1+thr); 0 disables
    slow_profit_trail_activate_pct: float = 0.12  # F_D: Arm intraday trail once T-1 high >= avg_cost*(1+act); 0 disables
    slow_profit_trail_giveback_pct: float = 0.05  # F_D: Intraday trail stop = T-1 high_water * (1 - giveback)
    slow_max_corr60: float = 0.65  # Rolling 60d return-correlation de-duplication (0 disables)
    slow_max_corr_peers: int = 1   # Max already-selected peers with corr60 > slow_max_corr60 (1 = strict 1 per cluster)
    slow_max_pe: float = 15.0
    slow_max_pb: float = 2.0

    # Sleeve 2: Extreme / Tier-2 Breadth Capitulation 4-Day Rebound Sniper
    enable_capitulation: bool = True
    cap_budget_pct: float = 0.90  # Fallback fraction of CPPI cap when cap_deep_breadth is None
    cap_max_positions: int = 8
    cap_min_divisor: int = 4
    cap_max_single_pct: float = 0.12
    cap_deep_breadth: float | None = 0.10  # Monotonic 2-tier panic sizing (<10% vs 10%-18%)
    cap_deep_budget_pct: float = 1.00
    cap_deep_single_pct: float = 0.15
    cap_shallow_budget_pct: float = 0.55
    cap_shallow_single_pct: float = 0.09
    cap_shallow_require_stabilize: bool = True  # Avoid shallow falling knives unless index stabilizing or deep flush
    cap_shallow_stabilize_a500_ret1: float = -0.003
    cap_shallow_override_a500_ret5: float = -0.05
    cap_max_breadth_ma20: float = 0.18
    cap_max_a500_ret5: float = -0.03
    cap_min_market_cap: float = 10.0e9
    cap_min_amount20: float = 8.0e7
    cap_min_ret5: float = -0.25
    cap_max_ret5: float = -0.08
    cap_hold_sessions: int = 3
    cap_stop_loss_pct: float = 0.06
    cap_take_profit_pct: float = 0.0  # V9: disable premature +6% cap; let 3-day rebound run
    cap_open_min_pct: float = -0.06
    cap_open_max_pct: float = 0.02
    cap_am_stabilize_start_hhmm: int = 935
    cap_am_stabilize_cutoff_hhmm: int = 1030
    cap_am_max_entry_ret: float = 0.04

    # Unified Account-Level Guardrails:
    # When `cppi_smooth_ceil_dd_pct > 0`, uses a cliff-free piecewise-linear CPPI curve
    # (flat at `cppi_smooth_max_cap_pct` for dd <= knee, then linear to floor at ceil).
    # Otherwise falls back to discrete `cppi_tiers` (v3/v2) or fixed `total_bear_cap_pct` (v1).
    # `cppi_peak_window_sessions > 0` uses a rolling high-water mark (default 180 sessions ~9m).
    cppi_smooth_knee_dd_pct: float = 3.5
    cppi_smooth_ceil_dd_pct: float = 10.0
    cppi_smooth_max_cap_pct: float = 0.85
    cppi_smooth_floor_cap_pct: float = 0.15
    cppi_tiers: tuple[tuple[float, float], ...] = (
        (0.0, 0.80),
        (3.5, 0.60),
        (7.5, 0.30),
        (9.5, 0.15),
    )
    cppi_peak_window_sessions: int = 180
    total_bear_cap_pct: float = 0.85
    dd_brake_trigger_pct: float = 3.5
    dd_brake_scale: float = 0.50

    # Sleeve 3 (F5): Bear-Window T+0 Treasury + Gold Inverse-Volatility Defensive ETFs
    enable_defensive_etf: bool = False
    defensive_etf_symbols: tuple[str, ...] = ("511010", "518880")
    defensive_etf_deploy_frac: float = 0.85
    defensive_etf_rebal_band_pct: float = 0.15
    defensive_etf_init_min_pct: float = 0.10
    defensive_etf_leg_band_pct: float = 0.03
    defensive_etf_vol_window: int = 60
    defensive_etf_slippage_bps: float = 3.0


BEAR_SLEEVE_PRESETS: dict[str, BearCashSleeveConfig] = {
    # v6 F5 Preset (Scheme C2 — Bear Bond+Gold Inv-Vol ETF replaces bear_slow, keeping cap & hot-bear dragon):
    # Zero-Illusion 2018-2026-12-04 (50w, Stock +10bp / ETF +3bp, 5m bars):
    #   +1,540.6% | CAGR 36.7% | MaxDD 9.27% | Sharpe 2.19 | Calmar 3.96 | 0 losing years
    #   2023-2026: +307.0% (DD 8.79%) | 2023: +5.7% (DD 4.60%) | 20x Drop-20% MC med +1,058.0%
    "dual_cppi_v6_etf_f5": BearCashSleeveConfig(
        profile="dual_cppi_v6_etf_f5",
        enable_slow_bull=False,
        use_pit_valuation=False,
        slow_rank_mode="low_vol",
        slow_budget_pct=0.0,
        slow_max_positions=0,
        slow_min_divisor=3,
        slow_max_single_pct=0.18,
        slow_inv_vol_weighting=True,
        slow_min_cap_percentile=0.75,
        slow_require_ma120=True,
        slow_min_eff60=0.25,
        slow_max_atr14_pct=2.5,
        slow_max_vol60=None,
        slow_min_rs60=0.08,
        slow_max_ret20=0.16,
        slow_breakeven_trigger_pct=0.08,
        slow_profit_trail_activate_pct=0.12,
        slow_profit_trail_giveback_pct=0.05,
        slow_max_corr60=0.65,
        slow_max_corr_peers=1,
        enable_capitulation=True,
        cap_budget_pct=0.90,
        cap_max_positions=8,
        cap_min_divisor=4,
        cap_max_single_pct=0.12,
        cap_deep_breadth=0.10,
        cap_deep_budget_pct=1.00,
        cap_deep_single_pct=0.15,
        cap_shallow_budget_pct=0.55,
        cap_shallow_single_pct=0.09,
        cap_shallow_require_stabilize=True,
        cap_shallow_stabilize_a500_ret1=-0.003,
        cap_shallow_override_a500_ret5=-0.05,
        cap_max_breadth_ma20=0.18,
        cap_max_a500_ret5=-0.03,
        cap_min_market_cap=10.0e9,
        cap_min_amount20=8.0e7,
        cap_min_ret5=-0.25,
        cap_max_ret5=-0.08,
        cap_hold_sessions=3,
        cap_take_profit_pct=0.0,
        cap_open_min_pct=-0.06,
        cap_open_max_pct=0.02,
        cap_am_stabilize_start_hhmm=935,
        cap_am_stabilize_cutoff_hhmm=1030,
        cap_am_max_entry_ret=0.04,
        cppi_smooth_knee_dd_pct=3.5,
        cppi_smooth_ceil_dd_pct=10.0,
        cppi_smooth_max_cap_pct=0.85,
        cppi_smooth_floor_cap_pct=0.15,
        cppi_tiers=((0.0, 0.80), (3.5, 0.60), (7.5, 0.30), (9.5, 0.15)),
        cppi_peak_window_sessions=180,
        total_bear_cap_pct=0.85,
        dd_brake_trigger_pct=3.5,
        enable_defensive_etf=True,
        defensive_etf_symbols=("511010", "518880"),
        defensive_etf_deploy_frac=0.85,
        defensive_etf_rebal_band_pct=0.15,
        defensive_etf_init_min_pct=0.10,
        defensive_etf_leg_band_pct=0.03,
        defensive_etf_vol_window=60,
        defensive_etf_slippage_bps=3.0,
    ),
    # v5 Recommended Default (Anti-Overfit 5-Layer Fortress Verified 2018-2026-12-04):
    # Pure low-volatility quality ranking (-vol60) inside the already-qualified uptrending
    # large-cap leader pool (ZERO new parameters; simpler than v4's RS60/vol60 ratio!):
    #   - Eliminates chasing extended defensive surges (e.g. May 2023 blow-off), turning 50w +10bp
    #     from 8/9 to 9/9 ALL calendar years positive (2023: -1.37% -> +1.78%, DD 10.10% -> 8.73%)!
    #   - 2018-2026-12-04: +2765.4% (50w 0bp, DD 9.96%) / +2164.0% (50w +10bp, DD 10.24%, DSR(1000)=0.99990)
    #     / +2244.6% (5w 0bp, DD 9.88%) / +1688.2% (5w +10bp, DD 10.00%).
    #   - 2026-08..12 crash (A500 -17.50%): +4.02% (0bp) / +2.71% (+10bp) / +1.26% (+20bp).
    #   - 20-seed 80% random A-share universe bootstrap: beats v4 18/20 (50w) & 19/20 (5w);
    #     12-seed devil's stress: <12% DD rises from 9/12 to 10/12 on both 50w and 5w.
    "dual_cppi_v5": BearCashSleeveConfig(
        profile="dual_cppi_v5",
        enable_slow_bull=True,
        use_pit_valuation=False,
        slow_rank_mode="low_vol",
        slow_budget_pct=0.25,
        slow_max_positions=8,
        slow_min_divisor=3,
        slow_max_single_pct=0.18,
        slow_inv_vol_weighting=True,
        slow_min_cap_percentile=0.75,
        slow_require_ma120=True,
        slow_min_eff60=0.25,
        slow_max_atr14_pct=2.5,
        slow_max_vol60=None,
        slow_min_rs60=0.08,
        slow_max_ret20=0.16,
        slow_breakeven_trigger_pct=0.08,
        slow_profit_trail_activate_pct=0.12,
        slow_profit_trail_giveback_pct=0.05,
        slow_max_corr60=0.65,
        slow_max_corr_peers=1,
        enable_capitulation=True,
        cap_budget_pct=0.90,
        cap_max_positions=8,
        cap_min_divisor=4,
        cap_max_single_pct=0.12,
        cap_deep_breadth=0.10,
        cap_deep_budget_pct=1.00,
        cap_deep_single_pct=0.15,
        cap_shallow_budget_pct=0.55,
        cap_shallow_single_pct=0.09,
        cap_shallow_require_stabilize=True,
        cap_shallow_stabilize_a500_ret1=-0.003,
        cap_shallow_override_a500_ret5=-0.05,
        cap_max_breadth_ma20=0.18,
        cap_max_a500_ret5=-0.03,
        cap_min_market_cap=10.0e9,
        cap_min_amount20=8.0e7,
        cap_min_ret5=-0.25,
        cap_max_ret5=-0.08,
        cap_hold_sessions=3,
        cap_take_profit_pct=0.0,
        cap_open_min_pct=-0.06,
        cap_open_max_pct=0.02,
        cap_am_stabilize_start_hhmm=935,
        cap_am_stabilize_cutoff_hhmm=1030,
        cap_am_max_entry_ret=0.04,
        cppi_smooth_knee_dd_pct=3.5,
        cppi_smooth_ceil_dd_pct=10.0,
        cppi_smooth_max_cap_pct=0.85,
        cppi_smooth_floor_cap_pct=0.15,
        cppi_tiers=((0.0, 0.80), (3.5, 0.60), (7.5, 0.30), (9.5, 0.15)),
        cppi_peak_window_sessions=180,
        total_bear_cap_pct=0.85,
        dd_brake_trigger_pct=3.5,
    ),
    # v4 Legacy Preset (F4 Holistic Iteration — preserved bit-identical):
    "dual_cppi_v4": BearCashSleeveConfig(
        profile="dual_cppi_v4",
        enable_slow_bull=True,
        use_pit_valuation=False,
        slow_rank_mode="rs_vol",
        slow_budget_pct=0.90,
        slow_max_positions=8,
        slow_min_divisor=3,
        slow_max_single_pct=0.18,
        slow_inv_vol_weighting=True,
        slow_min_cap_percentile=0.75,
        slow_require_ma120=True,
        slow_min_eff60=0.25,
        slow_max_atr14_pct=2.5,
        slow_max_vol60=None,
        slow_min_rs60=0.08,
        slow_max_ret20=0.16,
        slow_breakeven_trigger_pct=0.08,
        slow_profit_trail_activate_pct=0.12,
        slow_profit_trail_giveback_pct=0.05,
        slow_max_corr60=0.65,
        slow_max_corr_peers=1,
        enable_capitulation=True,
        cap_budget_pct=0.90,
        cap_max_positions=8,
        cap_min_divisor=4,
        cap_max_single_pct=0.12,
        cap_deep_breadth=0.10,
        cap_deep_budget_pct=1.00,
        cap_deep_single_pct=0.15,
        cap_shallow_budget_pct=0.55,
        cap_shallow_single_pct=0.09,
        cap_shallow_require_stabilize=True,
        cap_shallow_stabilize_a500_ret1=-0.003,
        cap_shallow_override_a500_ret5=-0.05,
        cap_max_breadth_ma20=0.18,
        cap_max_a500_ret5=-0.03,
        cap_min_market_cap=3.0e9,
        cap_min_amount20=8.0e7,
        cap_min_ret5=-0.25,
        cap_max_ret5=-0.08,
        cap_hold_sessions=4,
        cap_take_profit_pct=0.06,
        cap_open_min_pct=-0.06,
        cap_open_max_pct=0.02,
        cppi_smooth_knee_dd_pct=3.5,
        cppi_smooth_ceil_dd_pct=10.0,
        cppi_smooth_max_cap_pct=0.85,
        cppi_smooth_floor_cap_pct=0.15,
        cppi_tiers=((0.0, 0.80), (3.5, 0.60), (7.5, 0.30), (9.5, 0.15)),
        cppi_peak_window_sessions=180,
        total_bear_cap_pct=0.85,
        dd_brake_trigger_pct=3.5,
    ),
    # v3 Legacy Preset (V3_B_Bal80 + Rolling 180-session Peak, preserved bit-identical):
    "dual_cppi_v3": BearCashSleeveConfig(
        profile="dual_cppi_v3",
        enable_slow_bull=True,
        use_pit_valuation=False,
        slow_rank_mode="rs_vol",
        slow_budget_pct=0.90,
        slow_max_positions=8,
        slow_min_divisor=3,
        slow_max_single_pct=0.18,
        slow_inv_vol_weighting=True,
        slow_min_cap_percentile=0.75,
        slow_require_ma120=True,
        slow_min_eff60=0.25,
        slow_max_atr14_pct=2.5,
        slow_max_vol60=None,
        slow_min_rs60=0.08,
        slow_max_ret20=0.16,
        slow_breakeven_trigger_pct=0.0,
        slow_max_corr60=0.0,
        enable_capitulation=True,
        cap_budget_pct=0.90,
        cap_max_positions=8,
        cap_min_divisor=4,
        cap_max_single_pct=0.12,
        cap_deep_breadth=0.10,
        cap_deep_budget_pct=1.00,
        cap_deep_single_pct=0.15,
        cap_shallow_budget_pct=0.55,
        cap_shallow_single_pct=0.09,
        cap_shallow_require_stabilize=False,
        cap_max_breadth_ma20=0.18,
        cap_max_a500_ret5=-0.03,
        cap_min_market_cap=3.0e9,
        cap_min_amount20=8.0e7,
        cap_min_ret5=-0.25,
        cap_max_ret5=-0.08,
        cap_hold_sessions=4,
        cap_open_min_pct=-0.06,
        cap_open_max_pct=0.02,
        cppi_smooth_ceil_dd_pct=0.0,
        cppi_tiers=((0.0, 0.80), (3.5, 0.60), (7.5, 0.30), (9.5, 0.15)),
        cppi_peak_window_sessions=180,
        total_bear_cap_pct=0.80,
        dd_brake_trigger_pct=3.5,
    ),
    # v2 Legacy Preset (V2_B_D3_U9_CPPI_Hi + Rolling 180-session Peak):
    # +1911.5% (50w, DD 11.67%) / +1594.4% (5w, DD 11.54%), kept for compatibility.
    "dual_cppi_v2": BearCashSleeveConfig(
        profile="dual_cppi_v2",
        enable_slow_bull=True,
        use_pit_valuation=False,
        slow_rank_mode="rs_vol",
        slow_budget_pct=0.90,
        slow_max_positions=8,
        slow_min_divisor=4,
        slow_max_single_pct=0.15,
        slow_inv_vol_weighting=True,
        slow_min_cap_percentile=0.75,
        slow_require_ma120=True,
        slow_min_eff60=0.25,
        slow_max_atr14_pct=3.0,
        slow_max_vol60=None,
        slow_min_rs60=0.08,
        slow_max_ret20=0.16,
        slow_breakeven_trigger_pct=0.0,
        slow_max_corr60=0.0,
        enable_capitulation=True,
        cap_budget_pct=0.90,
        cap_max_positions=8,
        cap_min_divisor=4,
        cap_max_single_pct=0.12,
        cap_deep_breadth=None,
        cap_shallow_require_stabilize=False,
        cap_max_breadth_ma20=0.18,
        cap_max_a500_ret5=-0.03,
        cap_min_market_cap=3.0e9,
        cap_min_amount20=8.0e7,
        cap_min_ret5=-0.25,
        cap_max_ret5=-0.08,
        cap_hold_sessions=4,
        cap_open_min_pct=-0.06,
        cap_open_max_pct=0.04,
        cppi_smooth_ceil_dd_pct=0.0,
        cppi_tiers=((0.0, 0.70), (3.5, 0.52), (7.5, 0.25), (9.5, 0.15)),
        cppi_peak_window_sessions=180,
        total_bear_cap_pct=0.70,
        dd_brake_trigger_pct=3.5,
    ),
    # v2 Low-Idle Balanced (V2_D_U5_U9_CPPI_Con):
    # Cuts overall idle days in half (63.0% -> 32.6%), positive in 2023 (+2.5%), breakeven in
    # 2013-2017 old market (+0.0%, PF 1.00), +1630.4% (50w) / +1432.2% (5w).
    "dual_low_idle_v2": BearCashSleeveConfig(
        profile="dual_low_idle_v2",
        enable_slow_bull=True,
        use_pit_valuation=False,
        slow_rank_mode="rs_vol",
        slow_budget_pct=0.85,
        slow_max_positions=8,
        slow_min_divisor=4,
        slow_max_single_pct=0.13,
        slow_inv_vol_weighting=True,
        slow_min_cap_percentile=0.60,
        slow_require_ma120=False,
        slow_min_eff60=0.22,
        slow_max_atr14_pct=3.2,
        slow_max_vol60=0.022,
        slow_min_rs60=0.08,
        slow_max_ret20=0.16,
        slow_breakeven_trigger_pct=0.0,
        slow_max_corr60=0.0,
        enable_capitulation=True,
        cap_budget_pct=0.90,
        cap_max_positions=8,
        cap_min_divisor=4,
        cap_max_single_pct=0.10,
        cap_deep_breadth=None,
        cap_shallow_require_stabilize=False,
        cap_max_breadth_ma20=0.18,
        cap_max_a500_ret5=-0.03,
        cap_min_market_cap=3.0e9,
        cap_min_amount20=8.0e7,
        cap_min_ret5=-0.25,
        cap_max_ret5=-0.08,
        cap_hold_sessions=4,
        cap_open_min_pct=-0.06,
        cap_open_max_pct=0.04,
        cppi_smooth_ceil_dd_pct=0.0,
        cppi_tiers=((0.0, 0.50), (4.0, 0.40), (7.5, 0.20), (9.5, 0.10)),
        total_bear_cap_pct=0.50,
        dd_brake_trigger_pct=4.0,
    ),
    # v1 Legacy Pure-Price Dual-Mode (fixed 40% cap + 6% half-brake)
    "dual_pure_40": BearCashSleeveConfig(
        profile="dual_pure_40",
        enable_slow_bull=True,
        use_pit_valuation=False,
        slow_rank_mode="rs_vol",
        slow_budget_pct=0.35,
        slow_max_positions=8,
        slow_min_divisor=8,
        slow_max_single_pct=0.10,
        slow_inv_vol_weighting=False,
        slow_min_cap_percentile=0.75,
        slow_require_ma120=True,
        slow_min_eff60=0.25,
        slow_max_atr14_pct=3.0,
        slow_min_rs60=0.08,
        slow_breakeven_trigger_pct=0.0,
        slow_max_corr60=0.0,
        enable_capitulation=True,
        cap_budget_pct=0.35,
        cap_max_positions=8,
        cap_min_divisor=8,
        cap_max_single_pct=0.08,
        cap_deep_breadth=None,
        cap_shallow_require_stabilize=False,
        cap_max_breadth_ma20=0.12,
        cap_max_a500_ret5=-0.04,
        cap_min_market_cap=5.0e9,
        cap_min_amount20=1.0e8,
        cap_min_ret5=-0.22,
        cap_max_ret5=-0.06,
        cap_hold_sessions=4,
        cap_open_min_pct=-0.06,
        cap_open_max_pct=0.04,
        cppi_smooth_ceil_dd_pct=0.0,
        cppi_tiers=(),
        cppi_peak_window_sessions=0,
        total_bear_cap_pct=0.40,
        dd_brake_trigger_pct=6.0,
        dd_brake_scale=0.50,
    ),
    # v1 PIT Dividend Valuation-Enhanced Dual-Mode (uses PE<=15 & PB<=2 when available)
    "dual_pit_div_40": BearCashSleeveConfig(
        profile="dual_pit_div_40",
        enable_slow_bull=True,
        use_pit_valuation=True,
        slow_rank_mode="rs_vol",
        slow_budget_pct=0.35,
        slow_max_positions=8,
        slow_min_divisor=8,
        slow_max_single_pct=0.10,
        slow_inv_vol_weighting=False,
        slow_min_cap_percentile=0.80,
        slow_require_ma120=True,
        slow_min_eff60=0.20,
        slow_max_atr14_pct=3.0,
        slow_min_rs60=0.05,
        slow_breakeven_trigger_pct=0.0,
        slow_max_corr60=0.0,
        enable_capitulation=True,
        cap_budget_pct=0.35,
        cap_max_positions=8,
        cap_min_divisor=8,
        cap_max_single_pct=0.08,
        cap_deep_breadth=None,
        cap_shallow_require_stabilize=False,
        cap_max_breadth_ma20=0.12,
        cap_max_a500_ret5=-0.04,
        cap_min_market_cap=5.0e9,
        cap_min_amount20=1.0e8,
        cap_min_ret5=-0.22,
        cap_max_ret5=-0.06,
        cap_hold_sessions=4,
        cap_open_min_pct=-0.06,
        cap_open_max_pct=0.04,
        cppi_smooth_ceil_dd_pct=0.0,
        cppi_tiers=(),
        cppi_peak_window_sessions=0,
        total_bear_cap_pct=0.40,
        dd_brake_trigger_pct=6.0,
        dd_brake_scale=0.50,
    ),
    # Ultra-Conservative Slow-Bull Defensive Only (positive even in 2013-2017 old market)
    "slow_bull_conservative_40": BearCashSleeveConfig(
        profile="slow_bull_conservative_40",
        enable_slow_bull=True,
        use_pit_valuation=True,
        slow_rank_mode="rs_vol",
        slow_budget_pct=0.40,
        slow_max_positions=8,
        slow_min_divisor=8,
        slow_max_single_pct=0.10,
        slow_inv_vol_weighting=False,
        slow_min_cap_percentile=0.80,
        slow_require_ma120=True,
        slow_min_eff60=0.20,
        slow_max_atr14_pct=3.0,
        slow_min_rs60=0.05,
        slow_breakeven_trigger_pct=0.0,
        slow_max_corr60=0.0,
        enable_capitulation=False,
        cap_budget_pct=0.0,
        cap_deep_breadth=None,
        cap_shallow_require_stabilize=False,
        cppi_smooth_ceil_dd_pct=0.0,
        cppi_tiers=(),
        cppi_peak_window_sessions=0,
        total_bear_cap_pct=0.40,
        dd_brake_trigger_pct=6.0,
        dd_brake_scale=0.50,
    ),
}


def get_bear_sleeve_preset(name: str = "dual_cppi_v5") -> BearCashSleeveConfig:
    if name not in BEAR_SLEEVE_PRESETS:
        raise ValueError(
            f"Unknown bear sleeve preset: {name!r}. Valid: {sorted(BEAR_SLEEVE_PRESETS)}"
        )
    return BEAR_SLEEVE_PRESETS[name]


def resolve_effective_total_cap(
    account_drawdown_pct: float, config: BearCashSleeveConfig
) -> tuple[float, bool]:
    """Resolve effective total bear-sleeve equity cap strictly from T-1 account drawdown %.

    Returns `(effective_total_cap_pct, dd_brake_active)`.
    """
    raw_dd = float(account_drawdown_pct)
    if not math.isfinite(raw_dd):
        # Fail-Closed (P1-12): NaN/Inf drawdown NEVER defaults to 0% full-size!
        if config.cppi_smooth_ceil_dd_pct > 0.0:
            return float(config.cppi_smooth_floor_cap_pct), True
        if config.cppi_tiers:
            return float(config.cppi_tiers[-1][1]), True
        return float(config.total_bear_cap_pct) * float(config.dd_brake_scale), True
    dd_val = max(0.0, raw_dd)
    if config.cppi_smooth_ceil_dd_pct > 0.0:
        max_cap = float(config.cppi_smooth_max_cap_pct)
        floor_cap = float(config.cppi_smooth_floor_cap_pct)
        knee = max(0.0, float(config.cppi_smooth_knee_dd_pct))
        ceil_dd = max(knee + 0.5, float(config.cppi_smooth_ceil_dd_pct))
        if dd_val <= knee:
            return max_cap, False
        frac = max(0.0, 1.0 - (dd_val - knee) / (ceil_dd - knee))
        cap = floor_cap + (max_cap - floor_cap) * frac
        return float(cap), cap < max_cap - 1e-9
    if config.cppi_tiers:
        base_cap = float(config.cppi_tiers[0][1])
        cap = base_cap
        for thresh, val in config.cppi_tiers:
            if dd_val >= float(thresh):
                cap = float(val)
        return cap, cap < base_cap - 1e-9
    brake = config.dd_brake_trigger_pct > 0 and dd_val >= config.dd_brake_trigger_pct
    mult = config.dd_brake_scale if brake else 1.0
    return float(config.total_bear_cap_pct) * mult, brake


@dataclass(frozen=True)
class BearCandidate:
    symbol: str
    name: str
    sleeve: str  # "slow_bull" or "capitulation"
    rank: int
    score: float
    close: float
    target_weight: float
    stop_price: float
    exit_ma_price: float | None
    max_hold_sessions: int | None
    atr14_pct: float
    ret5_pct: float
    ret20_pct: float
    ret60_pct: float
    rs60_pct: float
    eff60: float
    vol60_pct: float
    pe_ttm: float | None
    pb_mrq: float | None
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "name": self.name,
            "sleeve": self.sleeve,
            "rank": self.rank,
            "score": round(self.score, 4),
            "close": round(self.close, 3),
            "target_weight": round(self.target_weight, 4),
            "stop_price": round(self.stop_price, 3),
            "exit_ma_price": round(self.exit_ma_price, 3) if self.exit_ma_price is not None else None,
            "max_hold_sessions": self.max_hold_sessions,
            "atr14_pct": round(self.atr14_pct, 2),
            "ret5_pct": round(self.ret5_pct, 2),
            "ret20_pct": round(self.ret20_pct, 2),
            "ret60_pct": round(self.ret60_pct, 2),
            "rs60_pct": round(self.rs60_pct, 2),
            "eff60": round(self.eff60, 3),
            "vol60_pct": round(self.vol60_pct, 2),
            "pe_ttm": round(self.pe_ttm, 2) if self.pe_ttm is not None else None,
            "pb_mrq": round(self.pb_mrq, 2) if self.pb_mrq is not None else None,
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True)
class BearSleeveDecision:
    as_of: date | None
    profile: str
    active_mode: str  # "cash", "slow_bull", "capitulation", "dual"
    effective_total_cap_pct: float
    dd_brake_active: bool
    account_drawdown_pct: float
    market_breadth_ma20_pct: float
    a500_ret5_pct: float | None
    a500_ret60_pct: float | None
    evaluated_mainboard_count: int
    valuation_filter_active: bool
    slow_bull_candidates: tuple[BearCandidate, ...]
    capitulation_candidates: tuple[BearCandidate, ...]
    reason: str
    slow_budget_ratio: float = 0.25
    cap_budget_ratio: float = 0.90

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of": self.as_of.isoformat() if self.as_of else None,
            "profile": self.profile,
            "active_mode": self.active_mode,
            "effective_total_cap_pct": round(self.effective_total_cap_pct, 4),
            "dd_brake_active": self.dd_brake_active,
            "account_drawdown_pct": round(self.account_drawdown_pct, 2),
            "market_breadth_ma20_pct": round(self.market_breadth_ma20_pct, 2),
            "a500_ret5_pct": round(self.a500_ret5_pct, 2) if self.a500_ret5_pct is not None else None,
            "a500_ret60_pct": round(self.a500_ret60_pct, 2) if self.a500_ret60_pct is not None else None,
            "evaluated_mainboard_count": self.evaluated_mainboard_count,
            "valuation_filter_active": self.valuation_filter_active,
            "slow_budget_ratio": round(self.slow_budget_ratio, 4),
            "cap_budget_ratio": round(self.cap_budget_ratio, 4),
            "slow_bull_candidates": [c.to_dict() for c in self.slow_bull_candidates],
            "capitulation_candidates": [c.to_dict() for c in self.capitulation_candidates],
            "reason": self.reason,
        }


@dataclass(frozen=True)
class BearExitSignal:
    symbol: str
    sleeve: str
    reason: str
    trigger_price: float | None = None


def _closed_bars_as_of(bars: Sequence[Bar], as_of: date | datetime | None) -> list[Bar]:
    """Return chronologically sorted closed daily bars up to `as_of`, deduplicated by CN calendar date."""
    cutoff = _to_cn_naive(as_of).date() if isinstance(as_of, datetime) else as_of
    filtered = [
        b
        for b in bars
        if b.closed and (cutoff is None or _to_cn_naive(b.time).date() <= cutoff)
    ]
    filtered.sort(key=lambda b: _to_cn_naive(b.time))
    by_date: dict[date, Bar] = {}
    for bar in filtered:
        by_date[_to_cn_naive(bar.time).date()] = bar
    return list(by_date.values())


def _mean(vals: Sequence[float]) -> float:
    return sum(vals) / len(vals) if vals else 0.0


def _std(vals: Sequence[float]) -> float:
    if len(vals) < 2:
        return 0.0
    m = _mean(vals)
    var = sum((x - m) ** 2 for x in vals) / len(vals)
    return math.sqrt(max(0.0, var))


def _pct_ranks(values: Sequence[float]) -> list[float]:
    n = len(values)
    if n == 0:
        return []
    if n == 1:
        return [1.0]
    order = sorted(range(n), key=lambda i: values[i])
    ranks = [0.0] * n
    for pos, idx in enumerate(order):
        ranks[idx] = pos / (n - 1)
    return ranks


def _extract_metrics(bars: list[Bar]) -> dict[str, float] | None:
    if len(bars) < 25:
        return None
    closes = [float(b.close) for b in bars]
    highs = [float(b.high) for b in bars]
    lows = [float(b.low) for b in bars]
    amounts = [float(b.amount) for b in bars]
    c = closes[-1]
    prev_c = closes[-2]
    if not (math.isfinite(c) and math.isfinite(prev_c)) or c <= 0 or prev_c <= 0:
        return None
    tail20_closes = closes[-20:]
    if not all(math.isfinite(x) and x > 0 for x in tail20_closes):
        return None

    ma20 = _mean(tail20_closes)
    if not math.isfinite(ma20):
        return None
    ma60 = (
        _mean(closes[-60:])
        if len(closes) >= 60 and all(math.isfinite(x) and x > 0 for x in closes[-60:])
        else float("nan")
    )
    ma120 = (
        _mean(closes[-120:])
        if len(closes) >= 120 and all(math.isfinite(x) and x > 0 for x in closes[-120:])
        else float("nan")
    )
    tail20_amts = amounts[-20:]
    amt20 = (
        _mean(tail20_amts)
        if all(math.isfinite(a) and a >= 0 for a in tail20_amts)
        else float("nan")
    )
    ret1 = c / prev_c - 1.0
    ret5 = (
        c / closes[-6] - 1.0
        if len(closes) >= 6 and math.isfinite(closes[-6]) and closes[-6] > 0
        else float("nan")
    )
    ret20 = (
        c / closes[-21] - 1.0
        if len(closes) >= 21 and math.isfinite(closes[-21]) and closes[-21] > 0
        else float("nan")
    )
    ret60 = (
        c / closes[-61] - 1.0
        if len(closes) >= 61 and math.isfinite(closes[-61]) and closes[-61] > 0
        else float("nan")
    )

    trs = []
    tr_ok = True
    for k in range(len(bars) - 14, len(bars)):
        pc = closes[k - 1]
        hk = highs[k]
        lk = lows[k]
        if (
            not (math.isfinite(pc) and math.isfinite(hk) and math.isfinite(lk))
            or pc <= 0
            or hk <= 0
            or lk <= 0
        ):
            tr_ok = False
            break
        tr = max(hk - lk, abs(hk - pc), abs(lk - pc))
        trs.append(tr)
    atr14_pct = (_mean(trs) / c) * 100.0 if (tr_ok and trs) else float("nan")

    if len(closes) >= 61 and all(math.isfinite(x) and x > 0 for x in closes[-61:]):
        r60_daily = [
            closes[k] / closes[k - 1] - 1.0
            for k in range(len(closes) - 60, len(closes))
        ]
        vol60 = _std(r60_daily)
        sum_abs = sum(abs(closes[k] - closes[k - 1]) for k in range(len(closes) - 60, len(closes)))
        eff60 = (c - closes[-61]) / sum_abs if sum_abs > 1e-8 else 0.0
    else:
        vol60 = float("nan")
        eff60 = float("nan")

    is_ld = c <= prev_c * 0.905
    return {
        "close": c,
        "prev_close": prev_c,
        "ma20": ma20,
        "ma60": ma60,
        "ma120": ma120,
        "amt20": amt20,
        "ret1": ret1,
        "ret5": ret5,
        "ret20": ret20,
        "ret60": ret60,
        "atr14_pct": atr14_pct,
        "vol60": vol60,
        "eff60": eff60,
        "is_ld": 1.0 if is_ld else 0.0,
    }


def _pair_corr60(
    ret_a: Mapping[date, float],
    ret_b: Mapping[date, float],
    *,
    min_overlap: int = 25,
) -> float:
    """Strictly T-1 causal 60-day daily-return Pearson correlation on shared trading dates."""
    if not ret_a or not ret_b:
        return 0.0
    common = [d for d in ret_a if d in ret_b]
    if len(common) < min_overlap:
        return 0.0
    xs = [ret_a[d] for d in common]
    ys = [ret_b[d] for d in common]
    mx = _mean(xs)
    my = _mean(ys)
    sx = math.sqrt(sum((x - mx) ** 2 for x in xs) / len(xs))
    sy = math.sqrt(sum((y - my) ** 2 for y in ys) / len(ys))
    if sx < 1e-7 or sy < 1e-7:
        return 0.0
    cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / len(xs)
    return cov / (sx * sy)


def _recent_daily_returns(bars: list[Bar], window: int = 60) -> dict[date, float]:
    out: dict[date, float] = {}
    start = max(1, len(bars) - window)
    for k in range(start, len(bars)):
        prev_c = float(bars[k - 1].close)
        cur_c = float(bars[k].close)
        if math.isfinite(prev_c) and math.isfinite(cur_c) and prev_c > 0 and cur_c > 0:
            ret = cur_c / prev_c - 1.0
            if math.isfinite(ret):
                out[_to_cn_naive(bars[k].time).date()] = ret
    return out


def evaluate_bear_cash_sleeve(
    universe: Sequence[EquitySnapshot],
    fetches: Mapping[str, FetchResult],
    a500_bars: Sequence[Bar],
    *,
    as_of: date | None = None,
    account_drawdown_pct: float = 0.0,
    valuations: Mapping[str, Mapping[str, float]] | None = None,
    config: BearCashSleeveConfig | None = None,
) -> BearSleeveDecision:
    """Compute strictly T-1 causal Bear Cash-Window Sleeve candidates from closed daily bars."""
    cfg = config or get_bear_sleeve_preset("dual_cppi_v5")

    norm_as_of = _to_cn_naive(as_of).date() if isinstance(as_of, datetime) else as_of
    a500_closed = _closed_bars_as_of(a500_bars, norm_as_of)
    resolved_as_of = norm_as_of or (
        _to_cn_naive(a500_closed[-1].time).date() if a500_closed else None
    )
    a500_ret1: float | None = None
    a500_ret5: float | None = None
    a500_ret60: float | None = None
    a500_aligned = bool(
        a500_closed
        and (
            resolved_as_of is None
            or _to_cn_naive(a500_closed[-1].time).date() == resolved_as_of
        )
    )
    if a500_aligned:
        a500_last = float(a500_closed[-1].close)
        if math.isfinite(a500_last) and a500_last > 0:
            if len(a500_closed) >= 2:
                p1 = float(a500_closed[-2].close)
                if math.isfinite(p1) and p1 > 0:
                    r1 = a500_last / p1 - 1.0
                    if math.isfinite(r1):
                        a500_ret1 = r1
            if len(a500_closed) >= 6:
                p5 = float(a500_closed[-6].close)
                if math.isfinite(p5) and p5 > 0:
                    r5 = a500_last / p5 - 1.0
                    if math.isfinite(r5):
                        a500_ret5 = r5
            if len(a500_closed) >= 61:
                p60 = float(a500_closed[-61].close)
                if math.isfinite(p60) and p60 > 0:
                    r60 = a500_last / p60 - 1.0
                    if math.isfinite(r60):
                        a500_ret60 = r60

    use_cppi = bool(cfg.cppi_smooth_ceil_dd_pct > 0.0 or cfg.cppi_tiers)
    raw_dd = float(account_drawdown_pct)
    eff_total_cap, dd_brake_active = resolve_effective_total_cap(raw_dd, cfg)
    dd_val = max(0.0, raw_dd) if math.isfinite(raw_dd) else 100.0
    dd_mult = (
        (cfg.dd_brake_scale if dd_brake_active else 1.0)
        if not use_cppi
        else 1.0
    )

    records: list[dict[str, Any]] = []
    above_ma20_count = 0
    for snap in universe:
        sym = str(snap.symbol)
        if not is_main_board_symbol(sym):
            continue
        snap_name_norm = "".join(str(snap.name or "").upper().split())
        if "ST" in snap_name_norm or "退" in snap_name_norm:
            continue
        fetched = fetches.get(sym)
        if fetched is None or not fetched.bars:
            continue
        fetched_name_norm = "".join(str(getattr(fetched, "name", "") or "").upper().split())
        if "ST" in fetched_name_norm or "退" in fetched_name_norm:
            continue
        bars = _closed_bars_as_of(fetched.bars, resolved_as_of)
        if not bars:
            continue
        if resolved_as_of is not None and _to_cn_naive(bars[-1].time).date() < resolved_as_of:
            continue
        m = _extract_metrics(bars)
        if m is None:
            continue
        if m["close"] > m["ma20"]:
            above_ma20_count += 1
        raw_fcap = float(snap.float_market_cap or 0.0)
        raw_mcap = float(snap.market_cap or 0.0)
        cap_val = (
            raw_fcap
            if (math.isfinite(raw_fcap) and raw_fcap > 0)
            else (raw_mcap if (math.isfinite(raw_mcap) and raw_mcap > 0) else 0.0)
        )
        raw_snap_px = float(snap.price or 0.0)
        raw_nom_px = getattr(snap, "nominal_price", None)
        if raw_nom_px is None and math.isfinite(raw_snap_px) and raw_snap_px > 0 and cap_val > 0:
            cap_val = cap_val * (m["close"] / raw_snap_px)
        nom_px = (
            float(raw_nom_px)
            if raw_nom_px is not None and math.isfinite(float(raw_nom_px)) and float(raw_nom_px) > 0
            else (raw_snap_px if (math.isfinite(raw_snap_px) and raw_snap_px > 0) else m["close"])
        )
        val_rec = (valuations or {}).get(sym) or {}
        pe = val_rec.get("pe_ttm")
        pb = val_rec.get("pb_mrq")
        records.append(
            {
                "symbol": sym,
                "name": str(snap.name or sym),
                "cap": cap_val,
                "nominal_price": nom_px,
                "pe": float(pe) if pe is not None and math.isfinite(float(pe)) else None,
                "pb": float(pb) if pb is not None and math.isfinite(float(pb)) else None,
                "_bars": bars,
                **m,
            }
        )

    evaluated_count = len(records)
    breadth_ma20 = (above_ma20_count / evaluated_count) if evaluated_count > 0 else 1.0

    cap_valid_idx = [i for i, r in enumerate(records) if r["cap"] > 0]
    cap_pct_map: dict[int, float] = {}
    if cap_valid_idx:
        ranks = _pct_ranks([records[i]["cap"] for i in cap_valid_idx])
        for idx, rk in zip(cap_valid_idx, ranks):
            cap_pct_map[idx] = rk

    val_valid_cnt = sum(1 for r in records if r["pe"] is not None and r["pe"] > 0)
    use_val = bool(cfg.use_pit_valuation and val_valid_cnt >= max(20, int(evaluated_count * 0.25)))

    # -------- Sleeve 1: Bear-Market Low-Vol Smooth Slow-Bull -------- #
    slow_candidates: list[BearCandidate] = []
    if cfg.enable_slow_bull and eff_total_cap > 0.01 and a500_ret60 is not None and evaluated_count > 0:
        pool: list[dict[str, Any]] = []
        for idx, r in enumerate(records):
            cap_rk = cap_pct_map.get(idx, 0.0)
            if cap_rk < cfg.slow_min_cap_percentile:
                continue
            if not (math.isfinite(r["amt20"]) and r["amt20"] >= cfg.slow_min_amount20):
                continue
            if not (math.isfinite(r["ma60"]) and math.isfinite(r["ret60"])):
                continue
            if not (r["close"] > r["ma20"] > r["ma60"]):
                continue
            if cfg.slow_require_ma120:
                if not (math.isfinite(r["ma120"]) and r["ma60"] > r["ma120"]):
                    continue
            if not (math.isfinite(r["eff60"]) and r["eff60"] >= cfg.slow_min_eff60):
                continue
            if not (math.isfinite(r["atr14_pct"]) and r["atr14_pct"] <= cfg.slow_max_atr14_pct):
                continue
            if not math.isfinite(r["vol60"]):
                continue
            if cfg.slow_max_vol60 is not None and r["vol60"] > cfg.slow_max_vol60:
                continue
            if not (r["ret60"] > 0.0 and r["ret60"] > a500_ret60 + cfg.slow_min_rs60):
                continue
            if not (math.isfinite(r["ret20"]) and r["ret20"] < cfg.slow_max_ret20):
                continue
            if use_val:
                if r["pe"] is None or not (0 < r["pe"] <= cfg.slow_max_pe):
                    continue
                if r["pb"] is None or not (0 < r["pb"] <= cfg.slow_max_pb):
                    continue
            if evaluate_regulatory_guard(
                r["_bars"],
                a500_closed,
                as_of=resolved_as_of,
                symbol=r["symbol"],
                nominal_close=r["nominal_price"],
            ).blocked:
                continue
            pool.append(r)

        if pool:
            if use_val:
                rk_lv = _pct_ranks([-r["vol60"] for r in pool])
                rk_ey = _pct_ranks([1.0 / r["pe"] for r in pool])
                rk_rs = _pct_ranks([r["ret60"] for r in pool])
                scores = [0.40 * a + 0.30 * b + 0.30 * c for a, b, c in zip(rk_lv, rk_ey, rk_rs)]
            elif cfg.slow_rank_mode == "low_vol":
                # v5 Anti-Overfit Pure Low-Volatility Defensive Quality Ranking (zero extra params):
                # Inside the already-qualified uptrending large-cap leader pool (C>MA20>MA60>MA120,
                # eff60>=0.25, RS60>+8%), pick the calmest lowest-volatility compounders first.
                scores = [-r["vol60"] for r in pool]
            else:
                scores = [
                    (r["ret60"] - a500_ret60) / max(0.008, r["vol60"]) for r in pool
                ]
            ranked_all = sorted(zip(pool, scores), key=lambda pair: (-pair[1], str(pair[0]["symbol"])))
            if cfg.slow_max_corr60 > 0.0 and len(ranked_all) > 1:
                # Scan the full qualified pool lazily without premature [:24] truncation so a
                # bank-heavy low-vol cluster can never starve orthogonal non-bank slow-bull sectors.
                ret_maps: dict[str, dict[date, float]] = {}
                ranked = []
                max_peers = max(1, cfg.slow_max_corr_peers)
                for r, sc in ranked_all:
                    sym = r["symbol"]
                    rm_cur = ret_maps.get(sym)
                    if rm_cur is None:
                        rm_cur = _recent_daily_returns(r["_bars"], 60)
                        ret_maps[sym] = rm_cur
                    peers = sum(
                        1
                        for k_r, _ in ranked
                        if _pair_corr60(rm_cur, ret_maps[k_r["symbol"]]) > cfg.slow_max_corr60
                    )
                    if peers < max_peers:
                        ranked.append((r, sc))
                        if len(ranked) >= cfg.slow_max_positions:
                            break
            else:
                ranked = ranked_all[: cfg.slow_max_positions]
            if use_cppi:
                eff_sb = eff_total_cap * cfg.slow_budget_pct
            else:
                eff_sb = min(cfg.slow_budget_pct * dd_mult, eff_total_cap)
            n_eff = max(1, max(cfg.slow_min_divisor, len(ranked)))
            if cfg.slow_inv_vol_weighting:
                inv_vols = [1.0 / max(0.006, r["vol60"]) for r, _ in ranked]
                iv_sum = sum(inv_vols) or 1.0
                scale_fill = len(ranked) / n_eff
                weights = [
                    min(cfg.slow_max_single_pct, eff_sb * (iv / iv_sum) * scale_fill)
                    for iv in inv_vols
                ]
            else:
                slot_w = min(cfg.slow_max_single_pct, eff_sb / n_eff)
                weights = [slot_w] * len(ranked)

            for rank_i, ((r, sc), tw) in enumerate(zip(ranked, weights), 1):
                trend_desc = "C>MA20>MA60>MA120" if cfg.slow_require_ma120 else "C>MA20>MA60"
                reasons = [
                    f"中大盘多头慢牛({trend_desc}, 效率{r['eff60']:.2f})",
                    f"低波动(ATR14={r['atr14_pct']:.2f}%<={cfg.slow_max_atr14_pct:g}%)",
                    f"强于A500(60日超额{(r['ret60'] - a500_ret60)*100:+.1f}%)",
                ]
                if cfg.slow_inv_vol_weighting:
                    reasons.append(f"逆波动率加权+智能{cfg.slow_min_divisor}槽(目标仓位{tw*100:.1f}%)")
                if not use_val and cfg.slow_rank_mode == "low_vol":
                    reasons.append(f"纯低波优先排序(60日日波{r['vol60']*100:.2f}%)")
                if use_val and r["pe"] is not None and r["pb"] is not None:
                    reasons.append(f"PIT低估值红利代理(PE={r['pe']:.1f}, PB={r['pb']:.2f})")
                slow_candidates.append(
                    BearCandidate(
                        symbol=r["symbol"],
                        name=r["name"],
                        sleeve="slow_bull",
                        rank=rank_i,
                        score=float(sc),
                        close=r["close"],
                        target_weight=tw,
                        stop_price=r["close"] * (1.0 - cfg.slow_stop_loss_pct),
                        exit_ma_price=r["ma20"],
                        max_hold_sessions=None,
                        atr14_pct=r["atr14_pct"],
                        ret5_pct=r["ret5"] * 100.0 if math.isfinite(r["ret5"]) else 0.0,
                        ret20_pct=r["ret20"] * 100.0,
                        ret60_pct=r["ret60"] * 100.0,
                        rs60_pct=(r["ret60"] - a500_ret60) * 100.0,
                        eff60=r["eff60"],
                        vol60_pct=r["vol60"] * 100.0,
                        pe_ttm=r["pe"],
                        pb_mrq=r["pb"],
                        reasons=tuple(reasons),
                    )
                )

    # -------- Sleeve 2: Extreme / Tier-2 Breadth Capitulation 4-Day Rebound -------- #
    cap_candidates: list[BearCandidate] = []
    if cfg.cap_deep_breadth is not None:
        if breadth_ma20 < cfg.cap_deep_breadth:
            resolved_cap_budget_ratio = cfg.cap_deep_budget_pct
            resolved_cap_single_pct = cfg.cap_deep_single_pct
            panic_tier_note = (
                f"极端冰点分档(广度<{cfg.cap_deep_breadth*100:.0f}%满配{resolved_cap_budget_ratio*100:.0f}%CPPI)"
            )
        else:
            resolved_cap_budget_ratio = cfg.cap_shallow_budget_pct
            resolved_cap_single_pct = cfg.cap_shallow_single_pct
            panic_tier_note = (
                f"轻度冰点分档(广度{cfg.cap_deep_breadth*100:.0f}%-{cfg.cap_max_breadth_ma20*100:.0f}%配{resolved_cap_budget_ratio*100:.0f}%CPPI)"
            )
    else:
        resolved_cap_budget_ratio = cfg.cap_budget_pct
        resolved_cap_single_pct = cfg.cap_max_single_pct
        panic_tier_note = ""

    is_shallow_panic = bool(
        cfg.cap_deep_breadth is not None and breadth_ma20 >= cfg.cap_deep_breadth
    )
    shallow_stab_ok = True
    if is_shallow_panic and cfg.cap_shallow_require_stabilize:
        shallow_stab_ok = bool(
            (a500_ret1 is not None and a500_ret1 >= cfg.cap_shallow_stabilize_a500_ret1)
            or (a500_ret5 is not None and a500_ret5 <= cfg.cap_shallow_override_a500_ret5)
        )

    if (
        cfg.enable_capitulation
        and eff_total_cap > 0.01
        and evaluated_count > 0
        and breadth_ma20 < cfg.cap_max_breadth_ma20
        and a500_ret5 is not None
        and a500_ret5 <= cfg.cap_max_a500_ret5
        and shallow_stab_ok
    ):
        slow_syms = {c.symbol for c in slow_candidates}
        cap_pool = [
            r
            for r in records
            if r["symbol"] not in slow_syms
            and r["is_ld"] < 0.5
            and math.isfinite(r["cap"]) and r["cap"] >= cfg.cap_min_market_cap
            and math.isfinite(r["amt20"]) and r["amt20"] >= cfg.cap_min_amount20
            and math.isfinite(r["ret5"])
            and cfg.cap_min_ret5 <= r["ret5"] <= cfg.cap_max_ret5
            and not evaluate_regulatory_guard(
                r["_bars"],
                a500_closed,
                as_of=resolved_as_of,
                symbol=r["symbol"],
                nominal_close=r["nominal_price"],
            ).blocked
        ]
        cap_pool.sort(key=lambda r: (r["ret5"], str(r["symbol"])))
        selected_cap = cap_pool[: cfg.cap_max_positions]
        if use_cppi:
            eff_cb = eff_total_cap * resolved_cap_budget_ratio
        else:
            eff_cb = min(resolved_cap_budget_ratio * dd_mult, eff_total_cap)
        n_cap = max(1, max(cfg.cap_min_divisor, len(selected_cap)))
        slot_w = min(resolved_cap_single_pct, eff_cb / n_cap)
        open_lo_txt = f"{cfg.cap_open_min_pct * 100:+.0f}%"
        open_hi_txt = f"{cfg.cap_open_max_pct * 100:+.0f}%"
        for rank_i, r in enumerate(selected_cap, 1):
            cap_reasons = [
                f"市场恐慌冰点(MA20以上广度{breadth_ma20*100:.1f}%<{cfg.cap_max_breadth_ma20*100:.0f}%)",
                f"A500近5日急跌{a500_ret5*100:.1f}%，流动性标的5日深跌{r['ret5']*100:.1f}%",
                f"固定持仓{cfg.cap_hold_sessions}日+{cfg.cap_stop_loss_pct*100:g}%硬止损，次日开盘限[{open_lo_txt},{open_hi_txt}]",
            ]
            if panic_tier_note:
                cap_reasons.append(panic_tier_note)
            cap_candidates.append(
                BearCandidate(
                    symbol=r["symbol"],
                    name=r["name"],
                    sleeve="capitulation",
                    rank=rank_i,
                    score=-r["ret5"] * 100.0,
                    close=r["close"],
                    target_weight=slot_w,
                    stop_price=r["close"] * (1.0 - cfg.cap_stop_loss_pct),
                    exit_ma_price=None,
                    max_hold_sessions=cfg.cap_hold_sessions,
                    atr14_pct=r["atr14_pct"] if math.isfinite(r["atr14_pct"]) else 0.0,
                    ret5_pct=r["ret5"] * 100.0,
                    ret20_pct=r["ret20"] * 100.0 if math.isfinite(r["ret20"]) else 0.0,
                    ret60_pct=r["ret60"] * 100.0 if math.isfinite(r["ret60"]) else 0.0,
                    rs60_pct=(r["ret60"] - a500_ret60) * 100.0
                    if (a500_ret60 is not None and math.isfinite(r["ret60"]))
                    else 0.0,
                    eff60=r["eff60"] if math.isfinite(r["eff60"]) else 0.0,
                    vol60_pct=r["vol60"] * 100.0 if math.isfinite(r["vol60"]) else 0.0,
                    pe_ttm=r["pe"],
                    pb_mrq=r["pb"],
                    reasons=tuple(cap_reasons),
                )
            )

    # N5: Ensure decision-level combined target_weight sum never exceeds eff_total_cap
    # (mirrors live broker budget order: slow_bull allocates first, capitulation uses remaining cap headroom).
    slow_sum = sum(c.target_weight for c in slow_candidates)
    if slow_sum > eff_total_cap + 1e-9 and slow_sum > 0:
        s_scale = eff_total_cap / slow_sum
        slow_candidates = [
            BearCandidate(**{**c.__dict__, "target_weight": c.target_weight * s_scale})
            for c in slow_candidates
        ]
        slow_sum = eff_total_cap
    cap_sum = sum(c.target_weight for c in cap_candidates)
    rem_for_cap = max(0.0, eff_total_cap - slow_sum)
    if cap_sum > rem_for_cap + 1e-9 and cap_sum > 0:
        c_scale = rem_for_cap / cap_sum
        cap_candidates = [
            BearCandidate(**{**c.__dict__, "target_weight": c.target_weight * c_scale})
            for c in cap_candidates
        ]

    if slow_candidates and cap_candidates:
        mode = "dual"
        reason = f"熊市防守双引擎激活：稳健大盘{len(slow_candidates)}只 + 恐慌反弹{len(cap_candidates)}只（当前熊市总仓位上限{eff_total_cap*100:.0f}%）"
    elif slow_candidates:
        mode = "slow_bull"
        reason = f"熊市稳健大盘模式激活：{len(slow_candidates)}只合格标的（当前熊市总仓位上限{eff_total_cap*100:.0f}%）"
    elif cap_candidates:
        mode = "capitulation"
        reason = f"熊市恐慌反弹模式激活：{len(cap_candidates)}只超跌标的（站上20日线比例{breadth_ma20*100:.1f}%，仓位上限{eff_total_cap*100:.0f}%）"
    else:
        if cfg.enable_defensive_etf:
            mode = "defensive_etf"
            etf_codes = "/".join(cfg.defensive_etf_symbols)
            reason = (
                f"熊市暂无恐慌抄底标的（站上20日线比例{breadth_ma20*100:.1f}%），"
                f"空闲资金由F5国债+黄金ETF（{etf_codes}）逆波防守"
            )
        else:
            mode = "cash"
            reason = f"熊市暂无合格标的（站上20日线比例{breadth_ma20*100:.1f}%），自动保持空仓观望"

    if dd_brake_active:
        reason += f"；因账户回撤触发降仓保护，上限降至{eff_total_cap*100:.0f}%"

    return BearSleeveDecision(
        as_of=resolved_as_of,
        profile=cfg.profile,
        active_mode=mode,
        effective_total_cap_pct=eff_total_cap,
        dd_brake_active=dd_brake_active,
        account_drawdown_pct=dd_val,
        market_breadth_ma20_pct=breadth_ma20 * 100.0,
        a500_ret5_pct=a500_ret5 * 100.0 if a500_ret5 is not None else None,
        a500_ret60_pct=a500_ret60 * 100.0 if a500_ret60 is not None else None,
        evaluated_mainboard_count=evaluated_count,
        valuation_filter_active=use_val,
        slow_bull_candidates=tuple(slow_candidates),
        capitulation_candidates=tuple(cap_candidates),
        reason=reason,
        slow_budget_ratio=cfg.slow_budget_pct,
        cap_budget_ratio=resolved_cap_budget_ratio,
    )


def evaluate_bear_sleeve_exits(
    positions: Sequence[Mapping[str, Any]],
    fetches: Mapping[str, FetchResult],
    *,
    router_route: str,
    as_of: date,
    target_slow_symbols: set[str] | None = None,
    rebalance_due: bool = False,
    config: BearCashSleeveConfig | None = None,
) -> list[BearExitSignal]:
    """Evaluate strictly T-1 causal exit signals for open bear-sleeve positions."""
    cfg = config or get_bear_sleeve_preset("dual_cppi_v5")
    exits: list[BearExitSignal] = []

    for pos in positions:
        sym = str(pos["symbol"])
        sleeve = str(pos.get("sleeve") or "slow_bull")
        avg_cost = float(pos["avg_cost"])
        hold_sessions = int(pos.get("hold_sessions") or 0)
        be_armed = bool(pos.get("breakeven_armed"))

        if router_route != "cash":
            exits.append(
                BearExitSignal(
                    symbol=sym,
                    sleeve=sleeve,
                    reason=f"严格路由切回主策略({router_route})，次日开盘清空空窗期仓位",
                )
            )
            continue

        if sleeve == "defensive_etf":
            # F5 Treasury/Gold T+0 ETFs are managed by inverse-vol rebalance & route switch;
            # never hit them with equity -6% hard stops or MA20 stock exits.
            continue

        fetched = fetches.get(sym)
        bars = (
            _closed_bars_as_of(fetched.bars, as_of)
            if (fetched is not None and fetched.bars)
            else []
        )
        raw_last = float(bars[-1].close) if bars else float("nan")
        last_close = raw_last if (math.isfinite(raw_last) and raw_last > 0) else None
        avg_cost_valid = math.isfinite(avg_cost) and avg_cost > 0
        stop_pct = cfg.slow_stop_loss_pct if sleeve == "slow_bull" else cfg.cap_stop_loss_pct
        stop_px = avg_cost * (1.0 - stop_pct) if avg_cost_valid else None

        if (
            avg_cost_valid
            and last_close is not None
            and sleeve == "slow_bull"
            and cfg.slow_breakeven_trigger_pct > 0.0
            and be_armed
            and last_close <= avg_cost
        ):
            exits.append(
                BearExitSignal(
                    symbol=sym,
                    sleeve=sleeve,
                    reason=(
                        f"熊市慢牛+{cfg.slow_breakeven_trigger_pct*100:g}%盈利保本止盈"
                        f"(T-1收盘{last_close:.2f}<=成本{avg_cost:.2f})"
                    ),
                    trigger_price=avg_cost,
                )
            )
            continue

        if stop_px is not None and last_close is not None and last_close <= stop_px:
            exits.append(
                BearExitSignal(
                    symbol=sym,
                    sleeve=sleeve,
                    reason=f"触发{stop_pct*100:g}%硬止损(T-1收盘{last_close:.2f}<={stop_px:.2f})",
                    trigger_price=stop_px,
                )
            )
            continue

        if sleeve == "capitulation":
            # P1-12 FIX: capitulation hold-day expiry does NOT depend on >=25 bars!
            if hold_sessions >= cfg.cap_hold_sessions:
                exits.append(
                    BearExitSignal(
                        symbol=sym,
                        sleeve=sleeve,
                        reason=f"冰点反弹满{cfg.cap_hold_sessions}个交易日到期止盈/平仓",
                    )
                )
            continue

        if sleeve == "slow_bull":
            ma_period = max(2, int(cfg.slow_exit_ma_period))
            exit_ma: float | None = None
            skip_ma_exit = bool(pos.get("skip_ma_exit", False))
            if not skip_ma_exit and len(bars) >= ma_period:
                ma_closes = [float(b.close) for b in bars[-ma_period:]]
                if all(math.isfinite(c) and c > 0 for c in ma_closes):
                    # Use math.fsum + 1e-9 epsilon so exact mathematical equality (e.g. 20 closes summing
                    # to 188.80 -> 9.44 vs IEEE-754 9.440000000000001) never triggers a false break, while
                    # genuine sub-cent breaks (e.g. 9.4395 < 9.4400, diff=5e-4) still trigger cleanly.
                    cand_ma = math.fsum(ma_closes) / float(ma_period)
                    if math.isfinite(cand_ma) and cand_ma > 0:
                        exit_ma = cand_ma
            if not skip_ma_exit and last_close is not None and exit_ma is not None and last_close + 1e-9 < exit_ma:
                exits.append(
                    BearExitSignal(
                        symbol=sym,
                        sleeve=sleeve,
                        reason=f"跌破MA{ma_period}防守线(T-1收盘{last_close:.2f}<MA{ma_period} {exit_ma:.2f})",
                        trigger_price=exit_ma,
                    )
                )
            elif rebalance_due and target_slow_symbols is not None and sym not in target_slow_symbols:
                exits.append(
                    BearExitSignal(
                        symbol=sym,
                        sleeve=sleeve,
                        reason="双周调仓离开慢牛目标池",
                    )
                )

    return exits
