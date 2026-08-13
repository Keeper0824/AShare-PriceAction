from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta

from pa_rule_engine.config import RuleSettings
from pa_rule_engine.features import compute_features
from pa_rule_engine.models import Bar
from pa_rule_engine.rules import (
    LeaderBreakoutSentimentStrategy,
    RangeRotationSentimentStrategy,
)


def _bars() -> list[Bar]:
    out: list[Bar] = []
    price = 10.0
    for index in range(80):
        close = price + 0.04
        out.append(
            Bar(
                time=datetime(2026, 1, 1) + timedelta(days=index),
                open=price,
                high=close + 0.04,
                low=price - 0.03,
                close=close,
                volume=1_000_000,
                amount=100_000_000,
            )
        )
        price = close
    return out


def test_range_rotation_requires_disagreement_reclaim_and_sane_volume() -> None:
    bars = _bars()
    previous = bars[-2].close
    bars[-1] = replace(
        bars[-1],
        open=previous * 1.01,
        high=previous * 1.06,
        low=previous * 0.99,
        close=previous * 1.05,
    )
    settings = replace(RuleSettings(), min_trade_score=70)
    base = compute_features(bars, settings)
    close = bars[-1].close
    features = replace(
        base,
        regime="trading_range",
        range_low=close - 0.50,
        range_high=close + 3.50,
        range_position=0.10,
        range_width_atr=7.0,
        direction="neutral",
        direction_score=0.0,
        ema20_slope_atr=0.0,
        ema50_slope_atr=0.0,
        failed_breakout_down=True,
        price_signal_quality_long=72,
        recent_drawdown_atr=1.4,
        volume_ratio_20=1.1,
        atr14=0.30,
    )
    candidate = RangeRotationSentimentStrategy().evaluate(
        symbol="600000",
        bars=bars,
        features=features,
        higher=None,
        settings=settings,
    )

    assert candidate.action == "buy"
    assert candidate.plan is not None
    assert candidate.plan.order_type == "limit"
    assert candidate.plan.reward_r1 >= settings.range_rotation_min_rr - 0.05

    dry = RangeRotationSentimentStrategy().evaluate(
        symbol="600000",
        bars=bars,
        features=replace(features, volume_ratio_20=0.30),
        higher=None,
        settings=settings,
    )
    assert dry.action != "buy"
    assert any("承接过弱" in item for item in dry.blockers)


def test_leader_breakout_requires_strength_volume_and_near_high() -> None:
    bars = _bars()
    previous = bars[-2].close
    bars[-1] = replace(
        bars[-1],
        open=previous * 1.01,
        high=previous * 1.06,
        low=previous * 0.99,
        close=previous * 1.05,
    )
    settings = replace(
        RuleSettings(),
        min_trade_score=72,
        breakout_target2_r=4.0,
        max_signal_bar_atr=2.2,
    )
    base = compute_features(bars, settings)
    features = replace(
        base,
        breakout_up=True,
        follow_through_up=False,
        direction="bullish",
        direction_score=5.2,
        price_signal_quality_long=95,
        latest_close_location=0.86,
        latest_body_ratio=0.62,
        latest_range_atr=1.2,
        volume_ratio_20=1.6,
        return_5d_pct=6.0,
        return_20d_pct=18.0,
        distance_from_60d_high_pct=-0.5,
        ema20_extension_atr=2.1,
        breakout_base_width_atr=4.5,
        range_high=bars[-1].close - 0.05,
        atr14=0.20,
    )
    candidate = LeaderBreakoutSentimentStrategy().evaluate(
        symbol="600000",
        bars=bars,
        features=features,
        higher=None,
        settings=settings,
    )

    assert candidate.action == "buy"
    assert candidate.plan is not None
    assert candidate.plan.order_type == "stop"
    assert candidate.plan.reward_r2 >= 3.9

    stale = LeaderBreakoutSentimentStrategy().evaluate(
        symbol="600000",
        bars=bars,
        features=replace(features, return_20d_pct=1.0),
        higher=None,
        settings=settings,
    )
    assert stale.action != "buy"
    assert any("不是强势核心" in item for item in stale.blockers)
