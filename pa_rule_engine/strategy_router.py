from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Iterable

from .config import AppConfig, MarketRegimeSettings, validate_config
from .models import Bar

TREND = "trend_pullback"
RANGE_ROTATION = "range_rotation_sentiment"
FAST_BREAKOUT = "leader_breakout_sentiment"
STRICT_SINGLE_CASH_GATE = "strict_single_cash_gate_405"
SMALL_CAP_REVERSAL = "small_cap_reversal"
CROWDING_MOMENTUM = "crowding_momentum"
MANUAL_STRATEGIES = (
    TREND,
    RANGE_ROTATION,
    FAST_BREAKOUT,
    CROWDING_MOMENTUM,
    SMALL_CAP_REVERSAL,
)
SELECTABLE_STRATEGIES = (STRICT_SINGLE_CASH_GATE, *MANUAL_STRATEGIES)

PUBLIC_BULL = "bull"
PUBLIC_SIDEWAYS = "sideways"
PUBLIC_BEAR = "bear"
PUBLIC_UNKNOWN = "unknown"


@dataclass(frozen=True)
class StrategySpec:
    key: str
    label: str
    environment: str
    summary: str
    entry_rules: tuple[str, ...]
    exit_rules: tuple[str, ...]
    evidence: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "environment": self.environment,
            "summary": self.summary,
            "entry_rules": list(self.entry_rules),
            "exit_rules": list(self.exit_rules),
            "evidence": self.evidence,
        }


STRATEGY_SPECS = {
    STRICT_SINGLE_CASH_GATE: StrategySpec(
        key=STRICT_SINGLE_CASH_GATE,
        label="严格单策略切换 + 弱势门（存在熊市风险）",
        environment="A500判断牛市、震荡或熊市；任何时点只运行一个子策略，风险过高时暂停新开仓",
        summary="固定使用18只持仓版本：市场状态先在五个子策略中只选一个；原技术条件决定股票能否入选，趋势回调和快速突破再用日线走势结构给合格候选排先后；资金活跃、同群走强和倍量异动只调整买入份额。检测到熊市风险或快速行情扩散转弱时暂停新开仓。",
        entry_rules=("新子策略信号连续出现3天才切换", "市场只由少数龙头带动时，优先使用抱团龙头策略", "第一层：原技术条件决定买不买；趋势强牛原始分至少103、普通震荡至少108", "趋势回调和快速突破内部：持续上涨、高低点抬高、二次转强、突破回踩等结构排在前面；过热、方向混乱和趋势末端靠后，但不新增或删除候选", "第二层：普通技术信号按原仓位1.75倍；过去252日涨停至少6次且近22日至少1次、但同群未确认时按1.60倍；同群20日收益中位数不低于0且上涨宽度至少70%时按2.00倍", "第三层：趋势回调或小市值反转若近7日至少1日成交量达到20日均量的1.75倍，再把买入份额乘1.75", "强牛且当日有买入信号时再乘1.10；所有叠加后单票仍不超过20%", "弱势风险门：A500比近250日平均价格低至少2%，且近20日涨幅不超过8%", "快速策略保护：指数仍强但上涨面收窄、小盘明显落后时不再追突破"),
        exit_rules=("切换先撤旧自动挂单", "下一可交易日退出旧策略仓位", "旧仓未清完前禁止新策略买入", "趋势回调：浮盈达到25%后，按此前最高价回落15%设置次日保护价，且不低于成本", "仅小市值反转：已有8%浮盈后若放量但涨不动，收盘确认并在下一交易日开盘止盈"),
        evidence="2018–2026主板时点回放（价格行为排序＋趋势25%启动/最高价回吐15%保护）：50万元累计收益+1017.41%、胜率57.02%、历史最大下跌11.50%、PF 2.300；5万元累计收益+959.73%、胜率55.90%、历史最大下跌11.86%、PF 2.336。训练期、2025-10后的留出期和2024-10-10后的重点期回撤均低于12%；排序只作用于已通过原技术条件的趋势回调与快速突破候选。",
    ),
    TREND: StrategySpec(
        key=TREND,
        label="趋势回调",
        environment="牛市、正常上升趋势",
        summary="上涨趋势中等回落后再买，并用成交量确认；强牛评分至少103，震荡至少108。原门槛通过后，再按持续上涨、二次转强、突破回踩等走势结构排先后。倍量异动只给已合格信号更多预算。",
        entry_rules=("价格方向与成交量互相确认", "近5日涨幅达到24%时不再追入", "近5日涨幅达到20%时最多追价2%，其余趋势信号最多追价3%", "强牛信号连续3天成立，评分至少103", "震荡时评分至少108，不固定把仓位砍半", "近7日至少1日成交量达到20日均量1.75倍时，原买入份额再乘1.75", "A500前一日收盘不低于近20日平均价格"),
        exit_rules=("初始保护价距离约为近14日平均波动的3倍", "盈利达到初始风险的1.12倍后把保护价抬到成本附近", "达到第一目标后，14:45跌破近5日平均价格则退出", "浮盈达到25%后，按前一日以前的最高价回落15%设置保护价，且不低于成本；下一交易日才生效"),
        evidence="2018–2026完整资金回放：累计收益+94.02%，历史最大下跌24.36%，盈利金额约为亏损金额的1.435倍（当前主板池仍可能高估历史表现，因为退市股票数据不完整）。",
    ),
    RANGE_ROTATION: StrategySpec(
        key=RANGE_ROTATION,
        label="横盘轮动",
        environment="非系统熊市、非快速上涨的横盘环境",
        summary="股价回到近40日震荡区间下沿时低吸；只选择明显止跌、成交量适中、当天没有突然暴涨的股票。",
        entry_rules=("近5日跌幅约为日常波动的0.8～4.5倍", "当天成交量约为近20日平均量的1.0～2.2倍", "当天上涨3%～8%，且价格表现评分在58～94之间"),
        exit_rules=("达到第一盈利目标卖出80%", "剩余仓位等区间上沿", "不再使用固定5日到期卖出"),
        evidence="2018–2026连续回放：累计收益+38.65%，历史最大下跌17.66%，盈利金额约为亏损金额的1.189倍。",
    ),
    FAST_BREAKOUT: StrategySpec(
        key=FAST_BREAKOUT,
        label="快速突破",
        environment="A500快速上涨",
        summary="只做强势核心股突破近40日高点；原技术条件合格后，再按持续上涨、连续确认和突破回踩等走势结构排先后。信号出现后的下一交易日，价格真正越过信号高点才买，不提前追。",
        entry_rules=("价格表现评分至少90", "当天成交量约为近20日平均量的1.3～2.6倍", "当天上涨4%～8%，并接近近60日最高价"),
        exit_rules=("3个可卖日内连初始风险的一半都没赚到就退出", "达到第一盈利目标卖出30%", "关闭达到两倍初始风险后的动态跟随"),
        evidence="2018–2026连续回放：累计收益+15.81%，历史最大下跌13.64%，只作为特定强势行情的补充。",
    ),
}


COMPONENT_STRATEGY_SPECS = {
    CROWDING_MOMENTUM: StrategySpec(
        key=CROWDING_MOMENTUM,
        label="抱团龙头动量",
        environment="创新高的股票很少，成交和上涨主要集中在少数大公司",
        summary="识别“指数在涨，但钱只涌向少数龙头”的行情；每周从成交额前100只中，选择近20日涨幅最强的8只。",
        entry_rules=("创新高股票占全市场0.2%～5%", "创新高股票的总市值至少一半来自大市值前100只", "四项集中度检查至少通过三项，而且连续2天成立"),
        exit_rules=("信号瓦解退出", "距最高收盘回撤8%退出", "连续3日跌出成交额前50退出"),
        evidence="它是总策略里的组合选择规则。A500只能说明大盘龙头整体强弱，不能代替这种“上涨是否只集中在少数股票”的检查。",
    ),
    SMALL_CAP_REVERSAL: StrategySpec(
        key=SMALL_CAP_REVERSAL,
        label="小市值反转",
        environment="市场偏弱震荡，但小盘股连续3天没有跑输大盘股",
        summary="从主板可交易股票中挑流通市值最小的10%，再选近5日跌幅最大的20只；每周调整一次。倍量异动可让已入选股票获得更高份额；已有明显浮盈后若出现放量但价格涨不动，则在下一交易日止盈。",
        entry_rules=("股价2～100元", "近20日平均成交额至少3000万元", "近5日下跌，且当前没有涨停或跌停", "每周调整一次，总仓位95%，基础份额平均分配", "近7日至少1日成交量达到20日均量1.75倍时，原买入份额再乘1.75，单票仍受20%上限保护"),
        exit_rules=("周频离开目标池换仓", "路由切换时严格清仓", "浮盈至少8%、当日量达到前20日均量1.5倍且涨不动时，收盘确认后在下一交易日全部止盈", "系统熊市或弱势风险门触发时禁止开仓"),
        evidence="2018–2026总策略回放中，加入仅限小市值反转的放量滞涨止盈后，累计收益由+925.76%提高到+956.68%，胜率由56.66%提高到57.00%，最大回撤基本不变，PF由2.233提高到2.263。该规则八年触发16次，属于低频利润保护，仍需模拟盘继续观察。",
    ),
}


def strategy_config(base: AppConfig, key: str) -> AppConfig:
    if key not in STRATEGY_SPECS and key not in COMPONENT_STRATEGY_SPECS:
        raise ValueError(f"不支持策略：{key}")
    if key in {
        STRICT_SINGLE_CASH_GATE,
        TREND,
        SMALL_CAP_REVERSAL,
        CROWDING_MOMENTUM,
    }:
        config = replace(
            base,
            profile=(
                f"paper_{key}"
                if key in {SMALL_CAP_REVERSAL, CROWDING_MOMENTUM}
                else base.profile
            ),
            rules=replace(base.rules, strategies=(TREND,)),
        )
    elif key == RANGE_ROTATION:
        config = replace(
            base,
            profile="paper_range_rotation",
            rules=replace(
                base.rules,
                strategies=(RANGE_ROTATION,),
                min_trade_score=75,
                watch_score=58,
                max_signal_bar_atr=2.2,
                dynamic_targets_by_quality=False,
            ),
            market_scan=replace(base.market_scan, min_raw_trade_score=0),
        )
    else:
        config = replace(
            base,
            profile="paper_fast_breakout",
            rules=replace(
                base.rules,
                strategies=(FAST_BREAKOUT,),
                min_trade_score=75,
                watch_score=58,
                max_signal_bar_atr=2.2,
                breakout_target1_r=2.0,
                breakout_target2_r=4.0,
                dynamic_targets_by_quality=False,
            ),
            market_scan=replace(base.market_scan, min_raw_trade_score=0),
        )
    validate_config(config)
    return config


def classify_strategy_environment(
    bars: Iterable[Bar], settings: MarketRegimeSettings | None = None
) -> dict[str, Any]:
    settings = settings or MarketRegimeSettings()
    usable = tuple(sorted((bar for bar in bars if bar.closed), key=lambda bar: bar.time))
    if len(usable) < 140:
        return {
            "available": False,
            "label": "数据不足",
            "reason": f"A500策略路由预热不足（{len(usable)}/140）",
            "systemic_bear": False,
            "fast_rise": False,
            "range_rotation": False,
        }
    closes = [float(bar.close) for bar in usable]
    close = closes[-1]
    ma20 = sum(closes[-20:]) / 20
    ma60 = sum(closes[-60:]) / 60
    ma120 = sum(closes[-120:]) / 120
    ma20_5 = sum(closes[-25:-5]) / 20
    ma120_20 = sum(closes[-140:-20]) / 120
    ret5 = (close / closes[-6] - 1) * 100
    ret20 = (close / closes[-21] - 1) * 100
    drawdown250 = (close / max(closes[-250:]) - 1) * 100
    ma20_slope5 = (ma20 / ma20_5 - 1) * 100
    systemic_bear = close < ma120 and ma120 < ma120_20 and drawdown250 <= -12.0
    fast_rise = (
        not systemic_bear
        and close > ma20 > ma60
        and ma20_slope5 >= 0.50
        and ret5 > 0.0
        and ret20 >= 4.0
    )
    range_rotation = (
        not systemic_bear
        and not fast_rise
        and abs(ret20) <= 8.0
        and abs((close / ma20 - 1) * 100) <= 6.0
        and abs((ma20 / ma60 - 1) * 100) <= 8.0
        and abs(ma20_slope5) <= 4.0
    )
    bull_market = (
        not systemic_bear
        and close > ma20 >= ma60
        and ma20_slope5 > 0.0
    )
    style_raw_states = [
        _public_style_raw(closes[:end], settings)
        for end in range(max(65, len(closes) - 20), len(closes) + 1)
    ]
    style_raw_states = [item for item in style_raw_states if item is not None]
    style_state, style_pending, style_pending_days = _confirmed_public_style(
        style_raw_states, confirmation_days=settings.public_bull_confirmation_days
    )
    label = (
        "系统性熊市"
        if systemic_bear
        else "快速上涨"
        if fast_rise
        else "横盘轮动"
        if range_rotation
        else "普通趋势"
    )
    return {
        "available": True,
        "date": usable[-1].time.date().isoformat(),
        "label": label,
        "close": round(close, 4),
        "ma20": round(ma20, 4),
        "ma60": round(ma60, 4),
        "ma120": round(ma120, 4),
        "ma20_slope5_pct": round(ma20_slope5, 3),
        "ret5_pct": round(ret5, 3),
        "ret20_pct": round(ret20, 3),
        "drawdown250_pct": round(drawdown250, 3),
        "systemic_bear": systemic_bear,
        "fast_rise": fast_rise,
        "range_rotation": range_rotation,
        "bull_market": bull_market,
        "public_style_raw": style_raw_states[-1] if style_raw_states else "unknown",
        "public_style_state": style_state,
        "public_style_pending": style_pending,
        "public_style_pending_days": style_pending_days,
        "public_bull_confirmation_days": settings.public_bull_confirmation_days,
        "sideways_trend_min_raw_score": settings.sideways_trend_min_raw_score,
        "reason": (
            f"A500收盘{close:.2f}，MA20/MA60={ma20:.2f}/{ma60:.2f}，"
            f"MA20五日斜率{ma20_slope5:+.2f}%，20日涨幅{ret20:+.2f}%，"
            f"250日回撤{drawdown250:.2f}%"
        ),
    }


def _public_style_raw(
    closes: list[float], settings: MarketRegimeSettings | None = None
) -> str | None:
    settings = settings or MarketRegimeSettings()
    if len(closes) < 80:
        return None
    close = closes[-1]
    ma20 = sum(closes[-20:]) / 20
    ma60 = sum(closes[-60:]) / 60
    ma20_5 = sum(closes[-25:-5]) / 20
    ma60_20 = sum(closes[-80:-20]) / 60
    ma20_slope5 = (ma20 / ma20_5 - 1) * 100 if ma20_5 else 0.0
    ma60_slope20 = (ma60 / ma60_20 - 1) * 100 if ma60_20 else 0.0
    return20 = (close / closes[-21] - 1) * 100
    return (
        PUBLIC_BULL
        if (
            close > ma20 > ma60
            and ma20_slope5 >= settings.public_bull_min_ma20_slope5_pct
            and return20 >= settings.public_bull_min_return20_pct
            and (not settings.public_bull_require_ma60_up or ma60_slope20 >= 0.0)
        )
        else PUBLIC_SIDEWAYS
    )


def _confirmed_public_style(
    raw_states: list[str], *, confirmation_days: int
) -> tuple[str, str | None, int]:
    if not raw_states:
        return PUBLIC_UNKNOWN, None, 0
    latched = raw_states[0]
    pending: str | None = None
    pending_days = 0
    for raw in raw_states[1:]:
        if raw == latched:
            pending = None
            pending_days = 0
            continue
        if raw == pending:
            pending_days += 1
        else:
            pending = raw
            pending_days = 1
        if pending_days >= confirmation_days:
            latched = raw
            pending = None
            pending_days = 0
    return latched, pending, pending_days


def public_market_state(
    environment: dict[str, Any], slow_state: dict[str, Any]
) -> dict[str, Any]:
    """Map internal risk states to the three states shown to the user.

    ``transition`` remains an internal hysteresis state. It is exposed as
    sideways so a recovery probe is never presented as a confirmed bull.
    """

    internal_state = str(slow_state.get("state") or "unknown")
    slow_transition = internal_state == "transition"
    style_pending = bool(environment.get("public_style_pending"))
    bear_candidate = bool(
        environment.get("systemic_bear") and internal_state != "systemic_bear"
    )
    transition_active = slow_transition or style_pending or bear_candidate
    slow_available = bool(slow_state.get("available"))
    environment_available = bool(environment.get("available"))
    if internal_state == "systemic_bear":
        state = PUBLIC_BEAR
        reason = str(
            slow_state.get("reason") or environment.get("reason") or "系统性熊市"
        )
    elif slow_transition:
        state = PUBLIC_SIDEWAYS
        reason = (
            "内部处于熊市恢复缓冲期：公开显示震荡，策略仍按隐藏过渡规则控仓；"
            + str(slow_state.get("reason") or "等待恢复确认")
        )
    elif bear_candidate:
        state = PUBLIC_SIDEWAYS
        reason = (
            "内部正在确认系统性熊市，公开状态暂列震荡；"
            + str(environment.get("reason") or "等待慢熊确认")
        )
    elif slow_available and bool(slow_state.get("entry_ma_blocked")):
        state = PUBLIC_SIDEWAYS
        reason = (
            "A500前收低于MA20，快熊规则禁止趋势策略新仓；"
            + str(environment.get("reason") or "等待重新站回MA20")
        )
    elif slow_available and environment_available:
        state = str(environment.get("public_style_state") or "")
        if state not in {PUBLIC_BULL, PUBLIC_SIDEWAYS}:
            state = (
                PUBLIC_SIDEWAYS
                if environment.get("range_rotation")
                else PUBLIC_BULL
            )
        if style_pending:
            target = str(environment.get("public_style_pending"))
            target_label = "牛市" if target == PUBLIC_BULL else "震荡"
            reason = (
                f"内部正在确认切换到{target_label}，公开状态暂保持；"
                + str(
                    environment.get("reason")
                    or f"等待连续{environment.get('public_bull_confirmation_days', 3)}日确认"
                )
            )
        else:
            reason = str(
                environment.get("reason")
                or slow_state.get("reason")
                or "非熊市市场环境"
            )
    else:
        state = PUBLIC_UNKNOWN
        reason = str(
            slow_state.get("reason")
            or environment.get("reason")
            or "A500市场状态数据不足"
        )
    labels = {
        PUBLIC_BULL: "牛市",
        PUBLIC_SIDEWAYS: "震荡",
        PUBLIC_BEAR: "熊市",
        PUBLIC_UNKNOWN: "数据不足",
    }
    colors = {
        PUBLIC_BULL: "green",
        PUBLIC_SIDEWAYS: "yellow",
        PUBLIC_BEAR: "red",
        PUBLIC_UNKNOWN: "gray",
    }
    return {
        "public_state": state,
        "public_label": labels[state],
        "public_color": colors[state],
        "public_reason": reason,
        "internal_state": internal_state,
        "transition_active": transition_active,
    }


def strategy_recommendation(
    environment: dict[str, Any], slow_state: dict[str, Any]
) -> dict[str, Any]:
    if not environment.get("available"):
        return {
            "key": None,
            "label": "暂不推荐",
            "reason": str(environment.get("reason") or "A500数据不足"),
        }
    if environment.get("systemic_bear") or slow_state.get("state") == "systemic_bear":
        return {
            "key": None,
            "label": "建议暂停开新仓",
            "reason": "A500处于系统性熊市，三类做多策略都不具备合适环境。",
        }
    if slow_state.get("state") == "transition":
        trend_policy = str(
            (slow_state.get("policy") or {}).get("trend_pullback") or ""
        )
        if not trend_policy or "禁止" in trend_policy or "暂停" in trend_policy:
            return {
                "key": None,
                "label": "建议继续观察",
                "reason": "公开状态为震荡，但内部仍在熊市恢复缓冲期；当前过渡规则未放行新仓。",
            }
        return {
            "key": TREND,
            "label": STRATEGY_SPECS[TREND].label,
            "reason": f"公开状态为震荡，内部仍在恢复确认；只建议按过渡规则执行{trend_policy}。",
        }
    if environment.get("fast_rise"):
        return {
            "key": FAST_BREAKOUT,
            "label": STRATEGY_SPECS[FAST_BREAKOUT].label,
            "reason": (
                "A500满足收盘>MA20>MA60、MA20五日斜率≥0.5%且20日涨幅≥4%，"
                "当前更适合只做高质量核心突破。"
            ),
        }
    if environment.get("range_rotation"):
        return {
            "key": RANGE_ROTATION,
            "label": STRATEGY_SPECS[RANGE_ROTATION].label,
            "reason": "A500不是系统熊市也不是快速上涨，且均线/20日涨幅受限，适合区间分歧低吸。",
        }
    return {
        "key": TREND,
        "label": STRATEGY_SPECS[TREND].label,
        "reason": "A500不属于快速上涨或标准横盘区间，当前优先使用经过慢熊过滤的趋势回调策略。",
    }


def trend_public_style_gate(
    *,
    public_state: str,
    internal_state: str,
    raw_score: int | None,
    settings: MarketRegimeSettings,
) -> tuple[bool, str]:
    """Apply the validated full-size sideways quality gate to new trend orders."""

    if internal_state != "normal" or public_state != PUBLIC_SIDEWAYS:
        return True, "非普通震荡状态，交由原快熊/慢熊/过渡规则处理"
    if raw_score is None or raw_score < settings.sideways_trend_min_raw_score:
        return (
            False,
            f"震荡状态要求原始分≥{settings.sideways_trend_min_raw_score}",
        )
    return True, f"震荡高质量信号，原始分≥{settings.sideways_trend_min_raw_score}且保持满仓"
