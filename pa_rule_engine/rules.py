from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence
import math
import re

from .config import RuleSettings
from .models import Bar, MarketFeatures, StrategyCandidate, TradePlan
from .universe import is_etf_symbol


class Strategy(ABC):
    key: str

    @abstractmethod
    def evaluate(
        self,
        *,
        symbol: str,
        bars: Sequence[Bar],
        features: MarketFeatures,
        higher: MarketFeatures | None,
        settings: RuleSettings,
    ) -> StrategyCandidate:
        raise NotImplementedError


class TrendPullbackStrategy(Strategy):
    key = "trend_pullback"

    def evaluate(
        self,
        *,
        symbol: str,
        bars: Sequence[Bar],
        features: MarketFeatures,
        higher: MarketFeatures | None,
        settings: RuleSettings,
    ) -> StrategyCandidate:
        allowed_regimes = {"tight_channel", "normal_channel", "broad_channel", "trending_range"}
        blockers: list[str] = []
        reasons: list[str] = []
        risks: list[str] = []
        watch: list[str] = []
        score = 15

        if features.direction == "neutral":
            blockers.append("执行周期方向仍为中性")
            watch.append("等待价格与EMA20/EMA50重新形成同向排列")
        else:
            score += min(28, int(abs(features.direction_score) * 5))
            reasons.append(
                f"执行周期方向={_direction_cn(features.direction)}，方向分 {features.direction_score:+.2f}"
            )
        if features.regime not in allowed_regimes:
            blockers.append(f"当前周期形态为 {_regime_cn(features.regime)}，不是趋势回调环境")
        else:
            score += 14
            reasons.append(f"市场处于{_regime_cn(features.regime)}")
        if features.touched_ema20_recently:
            score += 12
            reasons.append("最近4根K线回踩/触及EMA20")
        else:
            score -= 8
            watch.append("等待一次靠近EMA20的有序回调")
        if 0.35 <= features.pullback_depth_atr <= 2.4:
            score += 8
            reasons.append(f"回调深度 {features.pullback_depth_atr:.2f} ATR，仍在可控范围")
        elif features.pullback_depth_atr > 3.0:
            blockers.append(f"回调深度 {features.pullback_depth_atr:.2f} ATR，可能已破坏趋势")
        if features.second_entry_label:
            bonus = 7 if features.second_entry_label in ("H2", "L2") else 3
            score += bonus
            reasons.append(
                f"程序计数识别 {features.second_entry_label}（回调腿数={features.pullback_legs}）"
            )

        side = "long" if features.direction == "bullish" else "short"
        if settings.use_volume_factor:
            if features.volume_trend == "shrinking":
                score += 6
                reasons.append("缩量回踩，抛压枯竭")
            elif features.volume_trend == "expanding" and features.latest_body_ratio > 0.6:
                score += 8
                reasons.append("放量实体攻击，资金参与度提高")
        quality = features.signal_quality_long if side == "long" else features.signal_quality_short
        score += int(quality * 0.22)
        if quality >= 65:
            reasons.append(f"最新信号棒质量 {quality}/100")
        else:
            blockers.append(f"最新信号棒质量仅 {quality}/100")
            watch.append("等待同向实体棒收在自身高/低位附近")
        if features.latest_range_atr > settings.max_signal_bar_atr:
            blockers.append(f"信号棒长 {features.latest_range_atr:.2f} ATR，止损过宽")

        higher_adjustment = _higher_timeframe_adjustment(side, higher, reasons, blockers)
        raw_score = score + higher_adjustment
        strict_score = _strict_trend_score(features, side) + higher_adjustment
        if settings.trade_score_mode == "strict_v2":
            score = strict_score
            reasons.append(f"严格评分V2={_clamp(score)}/100（价格行为与量能不重复计分）")
        else:
            score = raw_score
        if settings.trade_score_mode != "raw_legacy":
            score = _clamp(score)
        plan = None
        action = "watch"
        if not blockers:
            plan = _trend_plan(symbol, bars, features, side, settings)
            # Tick-size rounding can shave a few hundredths of R from the
            # theoretical target.  Treat <=0.05R as harmless price granularity.
            if plan.reward_r1 + 0.05 < settings.min_rr:
                blockers.append(f"可用结构目标只有 {plan.reward_r1:.2f}R，低于 {settings.min_rr:.2f}R")
                plan = None
            elif score >= settings.min_trade_score:
                action = "buy" if side == "long" else "sell"
        if score < settings.watch_score:
            action = "avoid"
        if action in ("buy", "sell"):
            watch = ["突破入场若未触发，不追价；出现反向强实体棒则取消计划"]
        elif not watch:
            watch.append("信号失效后等待下一次EMA20回调，而不是追价")
        return StrategyCandidate(
            strategy=self.key,
            action=action,  # type: ignore[arg-type]
            score=score,
            title="趋势回调 H1/H2/L1/L2",
            reasons=tuple(reasons),
            risks=tuple(risks or ["趋势回调可能演变为宽通道或交易区间"]),
            watch_for=tuple(watch),
            plan=plan,
            blockers=tuple(blockers),
            raw_score=raw_score,
            strict_score=_clamp(strict_score),
        )


class RangeRotationSentimentStrategy(Strategy):
    """Long-only range rotation inspired by public sentiment-trading ideas.

    This is deliberately a price/amount proxy, not a claim that OHLC data can
    reproduce discretionary theme recognition or a trader's actual order flow.
    """

    key = "range_rotation_sentiment"

    def evaluate(
        self,
        *,
        symbol: str,
        bars: Sequence[Bar],
        features: MarketFeatures,
        higher: MarketFeatures | None,
        settings: RuleSettings,
    ) -> StrategyCandidate:
        blockers: list[str] = []
        reasons: list[str] = []
        watch: list[str] = []
        score = 0
        last = bars[-1]

        if features.regime in {"trading_range", "broad_channel", "trending_range"}:
            score += 16
            reasons.append(f"个股处于{_regime_cn(features.regime)}，允许做轮动低吸")
        else:
            blockers.append(f"个股为{_regime_cn(features.regime)}，不是轮动低吸环境")

        edge = settings.range_edge_fraction
        if -0.20 <= features.range_position <= edge:
            score += 16
            reasons.append(f"价格落在40日区间下沿（分位{features.range_position:.2f}）")
        elif features.range_position < -0.20:
            blockers.append("价格已深度跌破区间下沿，不把下跌加速误判为低吸")
        else:
            blockers.append(f"价格不在区间下沿（分位{features.range_position:.2f}）")

        rejection = features.failed_breakout_down or (
            last.is_bull
            and features.latest_close_location >= 0.62
            and features.price_signal_quality_long
            >= settings.range_rotation_min_signal_quality
        )
        if rejection:
            score += 18
            reasons.append("下沿出现失败跌破或收盘承接，分歧开始转一致")
        else:
            blockers.append("只有下跌，没有可验证的收回/承接信号")
            watch.append("等待下沿假跌破收回，或强收盘反转棒")

        quality = features.price_signal_quality_long
        if (
            settings.range_rotation_min_signal_quality
            <= quality
            <= settings.range_rotation_max_signal_quality
        ):
            score += round(quality * 0.18)
            reasons.append(f"纯价格反转质量{quality}/100")
        elif quality > settings.range_rotation_max_signal_quality:
            blockers.append(
                f"纯价格反转质量{quality}/100过热，防止把高潮棒当分歧低吸"
            )
        else:
            blockers.append(
                f"纯价格反转质量{quality}/100，低于"
                f"{settings.range_rotation_min_signal_quality}"
            )

        reversal_pct = (last.close / bars[-2].close - 1.0) * 100
        if (
            settings.range_rotation_min_reversal_pct
            <= reversal_pct
            <= settings.range_rotation_max_reversal_pct
        ):
            reasons.append(f"反转日涨幅{reversal_pct:+.2f}%，确认分歧转一致且未到涨停拥挤")
        else:
            blockers.append(
                f"反转日涨幅{reversal_pct:+.2f}%，不在"
                f"{settings.range_rotation_min_reversal_pct:.1f}%～"
                f"{settings.range_rotation_max_reversal_pct:.1f}%确认带"
            )

        drawdown = features.recent_drawdown_atr
        if (
            settings.range_rotation_min_drawdown_atr
            <= drawdown
            <= settings.range_rotation_max_drawdown_atr
        ):
            score += max(5, round(10 - abs(drawdown - 1.8) * 1.5))
            reasons.append(f"近5日分歧回撤{drawdown:.2f}ATR，存在释放而未失控")
        elif drawdown < settings.range_rotation_min_drawdown_atr:
            blockers.append("分歧释放不足，低吸没有足够价格空间")
        else:
            blockers.append(f"近5日回撤{drawdown:.2f}ATR，疑似下跌加速")

        ratio = features.volume_ratio_20
        if settings.range_rotation_min_volume_ratio <= ratio <= settings.range_rotation_max_volume_ratio:
            score += max(5, round(10 - abs(ratio - 1.20) * 4))
            reasons.append(f"成交额为20日均值{ratio:.2f}倍，承接未枯竭且非极端爆量")
        elif ratio < settings.range_rotation_min_volume_ratio:
            blockers.append(f"量比仅{ratio:.2f}，人气与承接过弱")
        else:
            blockers.append(f"量比{ratio:.2f}过高，先防恐慌/派发棒")

        if 3.0 <= features.range_width_atr <= 14.0:
            score += 6
        elif features.range_width_atr < 3.0:
            blockers.append("区间过窄，扣除摩擦成本后空间不足")
        else:
            blockers.append("区间过宽，结构更像高波动趋势而非横盘轮动")

        if features.direction_score <= -4.0 or (
            features.ema20_slope_atr < -0.45 and features.ema50_slope_atr < -0.15
        ):
            blockers.append("中短均线同步下压，禁止在下降趋势里把弱反弹叫低吸")

        score += _higher_timeframe_adjustment(
            "long", higher, reasons, blockers, hard_block=False
        )
        score = _clamp(score)
        plan = None
        action = "watch"
        if not blockers:
            plan = _range_rotation_plan(symbol, bars, features, settings)
            if plan.reward_r1 + 0.05 < settings.range_rotation_min_rr:
                blockers.append(
                    f"到区间中线仅{plan.reward_r1:.2f}R，低于轮动最低"
                    f"{settings.range_rotation_min_rr:.2f}R"
                )
                plan = None
            elif score >= settings.min_trade_score:
                action = "buy"
        if score < settings.watch_score:
            action = "avoid"
        return StrategyCandidate(
            strategy=self.key,
            action=action,  # type: ignore[arg-type]
            score=score,
            title="横盘轮动：分歧低吸",
            reasons=tuple(reasons),
            risks=("题材与板块主线只能用量价强度代理，日K无法还原席位和盘口辨识度",),
            watch_for=tuple(watch or ["跌破区间下沿或承接消失则退出，不补仓摊薄"]),
            plan=plan,
            blockers=tuple(blockers),
            raw_score=score,
            strict_score=score,
        )


class LeaderBreakoutSentimentStrategy(Strategy):
    """Long-only leader/continuation proxy for fast rising markets."""

    key = "leader_breakout_sentiment"

    def evaluate(
        self,
        *,
        symbol: str,
        bars: Sequence[Bar],
        features: MarketFeatures,
        higher: MarketFeatures | None,
        settings: RuleSettings,
    ) -> StrategyCandidate:
        blockers: list[str] = []
        reasons: list[str] = []
        watch: list[str] = []
        score = 0

        if features.breakout_up:
            score += 18
            reasons.append("收盘突破40日结构高点，次日只在继续转强时触发")
        elif features.follow_through_up:
            score += 16
            reasons.append("突破后仍守在原结构上方，出现正向跟随")
        else:
            blockers.append("没有向上突破或有效跟随")
            watch.append(f"等待收盘突破{features.range_high:.3f}")

        if features.direction == "bullish":
            score += 8
            reasons.append(f"方向分{features.direction_score:+.2f}，强者恒强条件成立")
        elif features.direction_score < 0:
            blockers.append("个股方向尚未转多，不把单日脉冲当龙头")

        quality = features.price_signal_quality_long
        if quality >= settings.leader_breakout_min_signal_quality:
            score += round(quality * 0.18)
            reasons.append(f"突破棒纯价格质量{quality}/100")
        else:
            blockers.append(
                f"突破棒质量{quality}/100，低于"
                f"{settings.leader_breakout_min_signal_quality}"
            )

        if features.breakout_up:
            if features.latest_close_location >= 0.72 and features.latest_body_ratio >= 0.45:
                score += 8
                reasons.append("突破棒实体与收盘位置强，卖压未把价格压回结构内")
            else:
                blockers.append("突破棒上影/弱收盘明显，不追伪突破")
        elif features.latest_close_location >= 0.52:
            score += 6
        else:
            blockers.append("跟随日收盘偏弱，疑似分歧转退潮")

        signal_pct = (bars[-1].close / bars[-2].close - 1.0) * 100
        if (
            settings.leader_breakout_min_signal_pct
            <= signal_pct
            <= settings.leader_breakout_max_signal_pct
        ):
            reasons.append(f"信号日涨幅{signal_pct:+.2f}%，强而未进入涨停排队失真区")
        else:
            blockers.append(
                f"信号日涨幅{signal_pct:+.2f}%，不在"
                f"{settings.leader_breakout_min_signal_pct:.1f}%～"
                f"{settings.leader_breakout_max_signal_pct:.1f}%有效带"
            )

        ratio = features.volume_ratio_20
        if settings.leader_breakout_min_volume_ratio <= ratio <= settings.leader_breakout_max_volume_ratio:
            score += max(5, round(10 - abs(ratio - 1.65) * 4))
            reasons.append(f"量比{ratio:.2f}，有增量资金且未到极端高潮")
        elif ratio < settings.leader_breakout_min_volume_ratio:
            blockers.append(f"量比{ratio:.2f}，突破缺乏增量资金确认")
        else:
            blockers.append(f"量比{ratio:.2f}过热，日K模型无法确认封单与真实换手")

        if features.return_5d_pct >= settings.leader_breakout_min_return_5d_pct:
            score += min(
                10,
                4
                + round(
                    (features.return_5d_pct - settings.leader_breakout_min_return_5d_pct)
                    / 2.0
                ),
            )
        else:
            blockers.append(f"5日强度仅{features.return_5d_pct:+.2f}%，辨识度不足")
        if features.return_20d_pct >= settings.leader_breakout_min_return_20d_pct:
            score += min(
                12,
                4
                + round(
                    (features.return_20d_pct - settings.leader_breakout_min_return_20d_pct)
                    / 4.0
                ),
            )
            reasons.append(
                f"5日/20日涨幅{features.return_5d_pct:+.1f}%/"
                f"{features.return_20d_pct:+.1f}%，具备相对强势代理"
            )
        else:
            blockers.append(f"20日强度仅{features.return_20d_pct:+.2f}%，不是强势核心")

        if features.distance_from_60d_high_pct >= -5.0:
            score += 8
            reasons.append("价格贴近60日新高，避免把低位反抽误当龙头")
        else:
            blockers.append(f"距60日高点{features.distance_from_60d_high_pct:.1f}%，辨识度不足")

        if features.ema20_extension_atr <= settings.leader_breakout_max_extension_atr:
            score += 6
        else:
            blockers.append(
                f"价格高于EMA20达{features.ema20_extension_atr:.2f}ATR，追涨位置过度延伸"
            )
        if features.latest_range_atr > settings.max_signal_bar_atr:
            blockers.append(f"信号棒{features.latest_range_atr:.2f}ATR，止损与滑点风险过大")
        if not 1.5 <= features.breakout_base_width_atr <= 10.0:
            blockers.append("突破前10日结构过窄或过散，不属于可控的蓄势突破")

        score += _higher_timeframe_adjustment("long", higher, reasons, blockers)
        score = _clamp(score)
        plan = None
        action = "watch"
        if not blockers:
            plan = _leader_breakout_plan(symbol, bars, features, settings)
            if score >= settings.min_trade_score:
                action = "buy"
        if score < settings.watch_score:
            action = "avoid"
        return StrategyCandidate(
            strategy=self.key,
            action=action,  # type: ignore[arg-type]
            score=score,
            title="快速上涨：核心突破跟随",
            reasons=tuple(reasons),
            risks=("日K无法识别真实题材主线、封板队列和席位合力，只能使用强度/量能代理",),
            watch_for=tuple(watch or ["次日不继续转强则订单失效；入场后数日无扩张则退出"]),
            plan=plan,
            blockers=tuple(blockers),
            raw_score=score,
            strict_score=score,
        )


STRATEGY_REGISTRY: dict[str, Strategy] = {
    strategy.key: strategy
    for strategy in (
        TrendPullbackStrategy(),
        RangeRotationSentimentStrategy(),
        LeaderBreakoutSentimentStrategy(),
    )
}


def _higher_timeframe_adjustment(
    side: str,
    higher: MarketFeatures | None,
    reasons: list[str],
    blockers: list[str],
    *,
    hard_block: bool = True,
) -> int:
    if higher is None:
        return 0
    expected = "bullish" if side == "long" else "bearish"
    opposite = "bearish" if side == "long" else "bullish"
    if higher.direction == expected:
        reasons.append(f"高周期方向同向（{_direction_cn(higher.direction)}）")
        return 10
    if higher.direction == opposite and abs(higher.direction_score) >= 4.0:
        text = f"高周期为强{_direction_cn(higher.direction)}，与计划方向冲突"
        if hard_block:
            blockers.append(text)
        else:
            reasons.append(text + "，已降低评分")
        return -22
    reasons.append("高周期方向中性或强度不足，不加分")
    return -3


def _strict_trend_score(features: MarketFeatures, side: str) -> int:
    """Non-saturating 0-100 score for trend-pullback entries.

    The legacy score can exceed 100 before clamping because signal-bar shape and
    volume are rewarded both inside signal quality and again by the strategy.
    V2 gives each independent idea one fixed budget and uses price-only signal
    quality, leaving volume to its own component.
    """

    strength = abs(features.direction_score)
    # A just-qualified trend receives 6/15; only unusually clean trends reach 15.
    direction_points = round(6 + max(0.0, min(1.0, (strength - 3.0) / 3.5)) * 9)
    regime_points = {
        "tight_channel": 15,
        "normal_channel": 13,
        "broad_channel": 8,
        "trending_range": 6,
    }.get(features.regime, 0)
    ema_points = 15 if features.touched_ema20_recently else 0

    depth = features.pullback_depth_atr
    if 0.50 <= depth <= 1.80:
        pullback_points = 15
    elif 0.35 <= depth < 0.50 or 1.80 < depth <= 2.20:
        pullback_points = 10
    elif 2.20 < depth <= 2.40:
        pullback_points = 5
    else:
        pullback_points = 0

    price_quality = (
        features.price_signal_quality_long
        if side == "long"
        else features.price_signal_quality_short
    )
    quality_points = round(max(0.0, min(1.0, (price_quality - 55) / 45)) * 25)
    if features.second_entry_label in {"H2", "L2"}:
        second_entry_points = 5
    elif features.second_entry_label:
        second_entry_points = 3
    else:
        second_entry_points = 0

    ratio = features.volume_ratio_20
    if 1.00 <= ratio <= 1.30:
        volume_points = 10
    elif 1.30 < ratio <= 1.70:
        volume_points = 9
    elif 0.80 <= ratio < 1.00 or 1.70 < ratio <= 1.90:
        volume_points = 6
    elif 0.70 <= ratio < 0.80 or 1.90 < ratio <= 2.20:
        volume_points = 2
    else:
        volume_points = 0

    return int(
        direction_points
        + regime_points
        + ema_points
        + pullback_points
        + quality_points
        + second_entry_points
        + volume_points
    )


def _trend_plan(
    symbol: str,
    bars: Sequence[Bar],
    f: MarketFeatures,
    side: str,
    settings: RuleSettings,
) -> TradePlan:
    tick = _tick_size(symbol)
    recent = bars[-6:]
    buffer_atr = (
        settings.structure_stop_atr_buffer
        if settings.trend_stop_mode == "structure"
        else settings.stop_atr_buffer
    )
    buffer = buffer_atr * f.atr14
    target1_r, target2_r = _quality_targets(
        f,
        side,
        settings,
        fallback1=max(settings.min_rr + 0.03, settings.trend_target1_r),
        fallback2=settings.trend_target2_r,
    )
    if side == "long":
        entry = max(tick, _round_up(bars[-1].high + tick, tick))
        raw_stop = min(b.low for b in recent)
        if settings.trend_stop_mode == "structure":
            supports = [level for level in f.support_levels if level < entry]
            if supports:
                raw_stop = max(supports)
        stop = max(tick, _round_down(raw_stop - buffer, tick))
        return _plan(
            side,
            "stop",
            entry,
            stop,
            target1_r,
            target2_r,
            (
                "收盘跌破最近确认支撑则多头计划失效"
                if settings.trend_stop_mode == "structure"
                else "收盘跌破回调低点则多头计划失效"
            ),
            tick,
        )
    entry = max(tick, _round_down(bars[-1].low - tick, tick))
    raw_stop = max(b.high for b in recent)
    if settings.trend_stop_mode == "structure":
        resistances = [level for level in f.resistance_levels if level > entry]
        if resistances:
            raw_stop = min(resistances)
    stop = max(tick, _round_up(raw_stop + buffer, tick))
    return _plan(
        side,
        "stop",
        entry,
        stop,
        target1_r,
        target2_r,
        (
            "收盘突破最近确认阻力则空头计划失效"
            if settings.trend_stop_mode == "structure"
            else "收盘突破回调高点则空头计划失效"
        ),
        tick,
    )


def _range_rotation_plan(
    symbol: str,
    bars: Sequence[Bar],
    f: MarketFeatures,
    settings: RuleSettings,
) -> TradePlan:
    tick = _tick_size(symbol)
    last = bars[-1]
    entry = max(
        tick,
        _round_down(
            min(last.close, max(f.range_low + 0.08 * f.atr14, last.close - 0.12 * f.atr14)),
            tick,
        ),
    )
    stop = max(
        tick,
        _round_down(
            min(f.range_low, last.low) - max(0.25, settings.stop_atr_buffer) * f.atr14,
            tick,
        ),
    )
    risk = max(tick, entry - stop)
    midpoint = (f.range_low + f.range_high) / 2.0
    upper_rotation = f.range_high - 0.12 * f.atr14
    target1_r = max(0.0, (midpoint - entry) / risk)
    target2_r = max(target1_r + 0.35, (upper_rotation - entry) / risk)
    return _plan(
        "long",
        "limit",
        entry,
        stop,
        target1_r,
        target2_r,
        "收盘有效跌破区间下沿，或反转承接消失",
        tick,
    )


def _leader_breakout_plan(
    symbol: str,
    bars: Sequence[Bar],
    f: MarketFeatures,
    settings: RuleSettings,
) -> TradePlan:
    tick = _tick_size(symbol)
    last = bars[-1]
    entry = max(tick, _round_up(last.high + tick, tick))
    if f.breakout_up:
        raw_stop = max(f.range_high - 0.30 * f.atr14, last.low - 0.15 * f.atr14)
    else:
        raw_stop = min(bar.low for bar in bars[-2:]) - 0.15 * f.atr14
    stop = max(tick, _round_down(raw_stop, tick))
    return _plan(
        "long",
        "stop",
        entry,
        stop,
        max(settings.min_rr + 0.03, settings.breakout_target1_r),
        settings.breakout_target2_r,
        "收盘跌回突破结构，或入场后数日没有继续扩张",
        tick,
    )


def _quality_targets(
    features: MarketFeatures,
    side: str,
    settings: RuleSettings,
    *,
    fallback1: float,
    fallback2: float,
) -> tuple[float, float]:
    if not settings.dynamic_targets_by_quality:
        return fallback1, fallback2
    quality = (
        features.signal_quality_long if side == "long" else features.signal_quality_short
    )
    if quality >= settings.dynamic_target_high_quality:
        target1_r = settings.target_r_base
        target2_r = settings.target_r_boost
    elif quality >= settings.dynamic_target_mid_quality:
        target1_r = max(settings.min_rr, 2.0)
        target2_r = max(target1_r + 0.5, 3.2)
    else:
        target1_r = settings.min_rr
        target2_r = max(target1_r + 0.5, 2.0)
    return target1_r, target2_r


def _plan(
    side: str,
    order_type: str,
    entry: float,
    stop: float,
    reward_r1: float,
    reward_r2: float,
    invalidation: str,
    tick: float,
) -> TradePlan:
    decimals = 3 if tick < 0.01 else 2
    entry = max(tick, entry)
    stop = max(tick, stop)
    risk = entry - stop if side == "long" else stop - entry
    if risk <= tick * 0.5:
        if side == "long":
            if entry - tick < tick - 1e-9:
                entry = round(tick * 2, decimals)
            stop = round(max(tick, entry - tick), decimals)
            risk = entry - stop
        else:
            stop = round(entry + tick, decimals)
            risk = stop - entry
    reward_r1 = max(0.0, reward_r1)
    reward_r2 = max(reward_r1, reward_r2)
    if side == "long":
        target1 = max(tick, _round_up(entry + reward_r1 * risk, tick))
        target2 = max(tick, _round_up(entry + reward_r2 * risk, tick))
    else:
        target1 = max(tick, _round_down(entry - reward_r1 * risk, tick))
        target2 = max(tick, _round_down(entry - reward_r2 * risk, tick))
    actual_r1 = abs(target1 - entry) / risk
    actual_r2 = abs(target2 - entry) / risk
    return TradePlan(
        order_type=order_type,  # type: ignore[arg-type]
        direction=side,  # type: ignore[arg-type]
        entry=entry,
        stop=stop,
        target1=target1,
        target2=target2,
        risk=round(risk, 6),
        reward_r1=round(actual_r1, 3),
        reward_r2=round(actual_r2, 3),
        invalidation=invalidation,
    )


_ETF_TICK_PREFIXES = ("15", "16", "50", "51", "56", "58")


def _tick_size(symbol: str) -> float:
    return 0.001 if is_etf_symbol(symbol) else 0.01


def _round_up(value: float, tick: float) -> float:
    units = math.ceil(value / tick - 1e-9)
    return round(units * tick, 3 if tick < 0.01 else 2)


def _round_down(value: float, tick: float) -> float:
    units = math.floor(value / tick + 1e-9)
    return round(units * tick, 3 if tick < 0.01 else 2)


def _clamp(score: int) -> int:
    return max(0, min(100, int(score)))


def _direction_cn(direction: str) -> str:
    return {"bullish": "多头", "bearish": "空头", "neutral": "中性"}.get(direction, direction)


def _regime_cn(regime: str) -> str:
    return {
        "spike": "尖峰",
        "tight_channel": "窄通道",
        "normal_channel": "正常通道",
        "broad_channel": "宽通道",
        "trending_range": "趋势型交易区间",
        "trading_range": "交易区间",
        "barbwire": "铁丝网",
        "unknown": "未知结构",
    }.get(regime, regime)
