from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict, replace
from datetime import date
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
RESTORE = ROOT / "cache" / "backtest_restore_tmp"
for item in (ROOT, ROOT / "tools", RESTORE):
    if str(item) not in sys.path:
        sys.path.insert(0, str(item))

from ablate_seven_surgeries_2026 import _filter_stream  # noqa: E402
from ablate_strict_score_2026 import _load_all_histories  # noqa: E402
from ablate_surgery6_bull_sideways_position_2018_2026 import (  # noqa: E402
    MarketStyleTimeline,
    StyleScaledReplay,
    Variant,
)
from backtest_sentiment_rotation_breakout_2018_2026 import _load_bars  # noqa: E402
from compare_surgery6_7_2018_2026 import (  # noqa: E402
    DayMinuteRepository,
    HybridTP1MA5,
    SURGERY6,
)
from compare_surgery6_replace_fast_keep_slow_2018_2026 import KeepSlowPortfolio  # noqa: E402
from pa_rule_engine.market_master_gate import A500MasterGate  # noqa: E402
from pa_rule_engine.market_regime import A500SlowRegime  # noqa: E402
from validate_mixed_2024_2026 import _config  # noqa: E402
from walkforward_ytd import WalkForwardExitSettings  # noqa: E402


DAILY = RESTORE / "cache" / "walkforward_2012_2026_qfq"
MINUTE = RESTORE / "cache" / "walkforward_2018_2026_15m_days"
A500 = RESTORE / "cache" / "alternative_strategy_assets_2012_2026" / "sh_000510_none.json"
CANDIDATES = (
    RESTORE
    / "reports"
    / "experiments"
    / "surgery6_master_gate_2018_2026"
    / "all_candidates_without_old_a500_filter_2018_2026.json"
)
REFERENCE = (
    RESTORE
    / "reports"
    / "optimization_2013_2026"
    / "source_results"
    / "trend"
    / "full_winner"
    / "result.json"
)
OUTPUT = ROOT / "reports" / "expanded_trend_candidate_sources"
INITIAL_CASH = 200_000.0
MAX_POSITIONS = 20
START = date(2018, 1, 2)
END = date(2026, 8, 7)


def run_expanded(
    top_n: int,
    *,
    predictions: list[dict[str, Any]],
    histories: dict[str, Any],
    repository: DayMinuteRepository,
    a500_bars: list[Any],
    variant: Variant,
) -> dict[str, Any]:
    stream, filter_audit = _filter_stream(
        predictions, SURGERY6, histories, None, top_n=top_n
    )
    trading_dates = [date.fromisoformat(str(item["trade_date"])[:10]) for item in stream]
    config = _config(MAX_POSITIONS)
    settings = config.market_regime
    config = replace(
        config,
        paper_trading=replace(config.paper_trading, tp1_exit_pct=0.0),
    )
    exits = WalkForwardExitSettings(hard_stop_atr_multiple=3.0)
    slow_regime = A500SlowRegime(a500_bars, settings)
    fast_gate = A500MasterGate(
        a500_bars,
        ma20_slope_lookback=1,
        block_confirmation_days=2,
        ambiguous_exposure_scale=0.7,
        scale_ambiguous_enabled=True,
    )
    ma = HybridTP1MA5(repository)
    timeline = MarketStyleTimeline(a500_bars, variant)
    runner = StyleScaledReplay(
        config,
        histories,
        trading_dates,
        INITIAL_CASH,
        top_n,
        exit_settings=exits,
        frozen_predictions=stream,
        ma=ma,
        slow_regime=slow_regime,
        fast_gate=fast_gate,
        fast_mode="old",
        style_timeline=timeline,
        variant=variant,
    )
    portfolio = KeepSlowPortfolio(
        config,
        INITIAL_CASH,
        exits,
        tp1_touch_stop_r=SURGERY6.tp1_touch_stop_r,
        tp1_stand_extra_r=SURGERY6.tp1_stand_extra_r,
        regime_settings=settings,
        fast_mode="old",
    )
    runner.portfolio = portfolio
    result = runner.run()
    result.update(
        method="expanded_frozen_trend_candidate_pool",
        top_n=top_n,
        variant=asdict(variant),
        period={"start": trading_dates[0].isoformat(), "end": trading_dates[-1].isoformat()},
        filter_diagnostics=filter_audit,
        style_audit=dict(runner.style_audit),
        slow_signal_audit=dict(runner.regime_signal_audit),
        slow_portfolio_audit=dict(portfolio.regime_audit),
        ma_trailing_summary=ma.summary(),
    )
    output_dir = OUTPUT / f"top{top_n}"
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "result.json").write_text(
        json.dumps(result, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    return result


def main() -> int:
    previous = Path.cwd()
    try:
        os.chdir(RESTORE)
        histories = _load_all_histories(DAILY)
        a500_bars = list(_load_bars(A500))
    finally:
        os.chdir(previous)
    reference = json.loads(REFERENCE.read_text(encoding="utf-8"))
    variant = Variant(**reference["variant"])
    payload = json.loads(CANDIDATES.read_text(encoding="utf-8"))
    predictions = [
        item
        for item in payload.get("daily_predictions") or []
        if START <= date.fromisoformat(str(item["trade_date"])[:10]) <= END
    ]
    repository = DayMinuteRepository(
        start=START,
        end=END,
        cache_dir=MINUTE,
        seed_cache_dir=RESTORE / "cache" / "walkforward_ma5_15m",
    )
    summaries = []
    try:
        for top_n in (20, 30):
            print(f"重新生成趋势候选源 Top {top_n}", flush=True)
            result = run_expanded(
                top_n,
                predictions=predictions,
                histories=histories,
                repository=repository,
                a500_bars=a500_bars,
                variant=variant,
            )
            summaries.append(
                {
                    "top_n": top_n,
                    "total_return_pct": result.get("total_return_pct"),
                    "win_rate_pct": result.get("win_rate_pct"),
                    "max_drawdown_pct": result.get("max_drawdown_pct"),
                    "profit_factor": result.get("profit_factor"),
                    "average_exposure_pct": result.get("average_exposure_pct"),
                    "transactions": len(result.get("transactions") or []),
                    "path": str(OUTPUT / f"top{top_n}" / "result.json"),
                }
            )
    finally:
        repository.close()
    (OUTPUT / "summary.json").write_text(
        json.dumps(summaries, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(summaries, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
