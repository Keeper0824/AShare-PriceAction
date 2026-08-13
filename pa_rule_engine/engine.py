from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime

from .config import RuleSettings
from .features import compute_features
from .models import AnalysisResult, Bar, StrategyCandidate
from .rules import STRATEGY_REGISTRY


class RuleEngine:
    def __init__(self, settings: RuleSettings | None = None) -> None:
        self.settings = settings or RuleSettings()

    def analyze(
        self,
        *,
        symbol: str,
        name: str,
        timeframe: str,
        bars: Sequence[Bar],
        higher_bars: Sequence[Bar] | None = None,
        source: str = "eastmoney",
    ) -> AnalysisResult:
        features = compute_features(bars, self.settings)
        higher = None
        warnings: list[str] = []
        if higher_bars:
            try:
                higher = compute_features(higher_bars, self.settings)
            except ValueError as exc:
                warnings.append(f"高周期确认不可用：{exc}")

        candidates: list[StrategyCandidate] = []
        for key in self.settings.strategies:
            strategy = STRATEGY_REGISTRY.get(key)
            if strategy is None:
                warnings.append(f"未找到策略模块：{key}")
                continue
            candidates.append(
                strategy.evaluate(
                    symbol=symbol,
                    bars=bars,
                    features=features,
                    higher=higher,
                    settings=self.settings,
                )
            )
        if not candidates:
            candidates.append(_empty_candidate("没有启用任何可用策略"))

        global_blockers: list[str] = []
        if features.barbwire:
            global_blockers.append("全局风控：铁丝网环境不交易")
        if features.regime == "unknown" and features.regime_confidence < 55:
            global_blockers.append("全局风控：市场结构置信度不足")
        if global_blockers:
            candidates = [
                replace(
                    candidate,
                    action="avoid",
                    plan=None,
                    blockers=tuple(global_blockers) + candidate.blockers,
                )
                for candidate in candidates
            ]

        candidates.sort(key=lambda item: (item.is_trade, item.score), reverse=True)
        primary = candidates[0]
        opportunity = bool(primary.is_trade and primary.score >= self.settings.min_trade_score)
        explanation = _build_explanation(features, higher, primary, opportunity)
        return AnalysisResult(
            symbol=symbol,
            name=name,
            timeframe=timeframe,
            analyzed_at=datetime.now(),
            bar_time=features.last_time,
            features=features,
            candidates=tuple(candidates),
            primary=primary,
            opportunity=opportunity,
            explanation=tuple(explanation),
            data_warnings=tuple(warnings),
            source=source,
        )


def _empty_candidate(reason: str) -> StrategyCandidate:
    return StrategyCandidate(
        strategy="none",
        action="avoid",
        score=0,
        title="无可用策略",
        reasons=(),
        risks=(),
        watch_for=(),
        blockers=(reason,),
    )


def _build_explanation(features, higher, primary, opportunity: bool) -> list[str]:
    direction = {"bullish": "多头", "bearish": "空头", "neutral": "中性"}.get(
        features.direction, features.direction
    )
    regime = {
        "spike": "尖峰",
        "tight_channel": "窄通道",
        "normal_channel": "正常通道",
        "broad_channel": "宽通道",
        "trending_range": "趋势型交易区间",
        "trading_range": "交易区间",
        "barbwire": "铁丝网",
        "unknown": "未知结构",
    }.get(features.regime, features.regime)
    lines = [
        f"市场状态：{regime}，方向={direction}（方向分 {features.direction_score:+.2f}）。",
        (
            f"位置：前序区间 {features.range_low:.3f}～{features.range_high:.3f}，"
            f"当前分位 {features.range_position:.2f}；ATR14={features.atr14:.3f}。"
        ),
    ]
    if higher is not None:
        htf = {"bullish": "多头", "bearish": "空头", "neutral": "中性"}.get(
            higher.direction, higher.direction
        )
        lines.append(f"高周期确认：{htf}（方向分 {higher.direction_score:+.2f}）。")
    if opportunity and primary.plan:
        side = "做多" if primary.plan.direction == "long" else "做空"
        lines.append(
            f"结论：存在{side}候选，策略={primary.title}，评分={primary.score}/100。"
        )
    else:
        lines.append(
            f"结论：当前没有达到下单标准；最接近的是{primary.title}，评分={primary.score}/100。"
        )
    return lines
