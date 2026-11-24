from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict
from datetime import date
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
RESTORE = ROOT / "cache" / "backtest_restore_tmp"
for item in (ROOT, RESTORE):
    if str(item) not in sys.path:
        sys.path.insert(0, str(item))

from ablate_strict_score_2026 import _load_all_histories  # noqa: E402
from backtest_alternative_strategies_2018_2026 import (  # noqa: E402
    build_market_timeline,
    run_crowding_momentum,
    run_small_cap_reversal,
)
from backtest_box_range_reversal_2018_2026 import (  # noqa: E402
    BoxParams,
    run_box_range_reversal,
)
from backtest_sentiment_rotation_breakout_2018_2026 import _load_bars  # noqa: E402
from backtest_trend_source_2013_2026 import (  # noqa: E402
    DayMinuteRepository,
    HybridTP1MA5,
    VARIANTS,
    run_variant as run_trend,
)
from build_dense_market_2012_2026 import load_cached_dense_market  # noqa: E402


class LocalOnlyDayMinuteRepository(DayMinuteRepository):
    """Use archived 15-minute bars when present and never fetch during research."""

    def day(self, symbol, trading_date):  # noqa: ANN001, ANN201
        bars = self._load_local(symbol)
        return tuple(bar for bar in bars if bar.time.date() == trading_date)


class LocalMinuteWithDailyFallback(HybridTP1MA5):
    """Exact cached 14:45 check, otherwise a same-day close MA5 proxy."""

    def process(self, portfolio, trading_date, histories):  # noqa: ANN001, ANN201
        super().process(portfolio, trading_date, histories)
        for symbol in list(portfolio.positions):
            position = portfolio.positions.get(symbol)
            if (
                position is None
                or position.strategy != "trend_pullback"
                or not position.target1_hit
                or position.entry_date >= trading_date
                or self.repository.day(symbol, trading_date)
            ):
                continue
            history = histories.get(symbol)
            current = history.by_date.get(trading_date) if history is not None else None
            if current is None or current.low <= position.stop:
                continue
            previous = [bar.close for bar in history.bars if bar.time.date() < trading_date]
            if len(previous) < 4:
                continue
            projected = (sum(previous[-4:]) + current.close) / 5
            if current.close + 1e-9 >= projected:
                continue
            portfolio._sell(
                position,
                position.quantity,
                current.close,
                trading_date,
                "TP1后无15分钟缓存，按日收盘近似跌破MA5",
                execution_type="market",
                bar_open=current.close,
            )
            self.proxy_checks += 1
            self.proxy_exits += 1
            self.exits["post_tp1"] += 1


def save(path: Path, result: dict) -> None:
    path.mkdir(parents=True, exist_ok=True)
    (path / "result.json").write_text(
        json.dumps(result, ensure_ascii=False, separators=(",", ":")), encoding="utf-8"
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dense", type=Path, required=True)
    parser.add_argument("--daily", type=Path, required=True)
    parser.add_argument("--a500", type=Path, required=True)
    parser.add_argument("--candidates", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--initial-cash", type=float, default=500_000.0)
    parser.add_argument("--refresh-nontrend", action="store_true")
    args = parser.parse_args()
    # The archived experiment modules still assume their old working directory.
    # Resolve user-supplied paths first so changing cwd cannot redirect them.
    args.dense = args.dense.resolve()
    args.daily = args.daily.resolve()
    args.a500 = args.a500.resolve()
    args.candidates = args.candidates.resolve()
    args.output = args.output.resolve()
    os.chdir(RESTORE)
    market = load_cached_dense_market(args.dense)
    timeline = build_market_timeline(market)
    start, end = date(2013, 1, 1), date(2026, 8, 7)

    small_path = args.output / "small" / "result.json"
    if small_path.exists() and not args.refresh_nontrend:
        small = json.loads(small_path.read_text(encoding="utf-8"))
    else:
        small = run_small_cap_reversal(
            market, timeline, initial_cash=args.initial_cash, start=start, end=end
        )
        save(args.output / "small", small)
    crowd_path = args.output / "crowd" / "result.json"
    if crowd_path.exists() and not args.refresh_nontrend:
        crowd = json.loads(crowd_path.read_text(encoding="utf-8"))
    else:
        crowd = run_crowding_momentum(
            market,
            timeline,
            initial_cash=args.initial_cash,
            amount_share_min=0.08,
            confirmation_days=3,
            start=start,
            end=end,
        )
        save(args.output / "crowd", crowd)
    box_params = BoxParams(
        lookback=40,
        lower_quantile=10.0,
        upper_quantile=90.0,
        entry_buffer_pct=5.0,
        volume_ratio_max=0.75,
        relative_strength20_min_pct=8.0,
        box_width_min_pct=8.0,
        box_width_max_pct=25.0,
        ma20_slope10_abs_max_pct=5.0,
        max_hold_days=30,
        total_position_pct=30.0,
        single_position_pct=10.0,
        stop_confirmation_days=2,
    )
    box_path = args.output / "box" / "result.json"
    if box_path.exists() and not args.refresh_nontrend:
        box = json.loads(box_path.read_text(encoding="utf-8"))
    else:
        box = run_box_range_reversal(
            market, timeline, box_params, initial_cash=args.initial_cash, start=start, end=end
        )
        save(args.output / "box", box)

    predictions = json.loads(args.candidates.read_text(encoding="utf-8"))["daily_predictions"]
    histories = _load_all_histories(args.daily)
    a500 = list(_load_bars(args.a500))
    winner = next(item for item in VARIANTS if item.key == "strong2_q109_s100")
    repository = LocalOnlyDayMinuteRepository(
        start=start,
        end=end,
        cache_dir=ROOT / "cache" / "full_a_share_backtest" / "minute_on_demand",
        seed_cache_dir=RESTORE / "cache" / "walkforward_ma5_15m",
    )
    try:
        # The runner constructs HybridTP1MA5 internally, so pass our hybrid through
        # the module global used by run_variant.
        import backtest_trend_source_2013_2026 as trend_module

        original_hybrid = trend_module.HybridTP1MA5
        trend_module.HybridTP1MA5 = LocalMinuteWithDailyFallback
        trend = run_trend(
            winner,
            predictions=predictions,
            histories=histories,
            repository=repository,
            a500_bars=a500,
            initial_cash=args.initial_cash,
            max_positions=18,
            output_dir=args.output / "trend" / "full_winner",
        )
    finally:
        trend_module.HybridTP1MA5 = original_hybrid
        repository.close()
    print(
        json.dumps(
            {
                "trend_variant": asdict(winner),
                "trend_return_pct": trend["total_return_pct"],
                "small_return_pct": small["total_return_pct"],
                "crowd_return_pct": crowd["total_return_pct"],
                "box_return_pct": box["total_return_pct"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
