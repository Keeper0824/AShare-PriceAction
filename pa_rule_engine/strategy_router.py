from __future__ import annotations

import math
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from .config import AppConfig, MarketRegimeSettings, validate_config
from .models import Bar

_CN_TZ = ZoneInfo("Asia/Shanghai")


def _to_cn_naive(dt: datetime) -> datetime:
    if dt.tzinfo is not None and dt.utcoffset() is not None:
        return dt.astimezone(_CN_TZ).replace(tzinfo=None)
    return dt

TREND = "trend_pullback"
RANGE_ROTATION = "range_rotation_sentiment"
FAST_BREAKOUT = "leader_breakout_sentiment"
# Legacy SQLite metadata profile identifier ("405" was the initial research run ID);
# preserved verbatim for backward compatibility with existing `data/paper_trading.db`.
STRICT_SINGLE_CASH_GATE = "strict_single_cash_gate_405"
SMALL_CAP_REVERSAL = "small_cap_reversal"
CROWDING_MOMENTUM = "crowding_momentum"
BEAR_CASH_SLEEVE = "bear_cash_sleeve"
DRAGON_ULTRASHORT = "dragon_ultrashort"
ACTIVE_MANUAL_STRATEGIES = (
    TREND,
    SMALL_CAP_REVERSAL,
    BEAR_CASH_SLEEVE,
    DRAGON_ULTRASHORT,
)
MANUAL_STRATEGIES = (
    TREND,
    RANGE_ROTATION,
    FAST_BREAKOUT,
    CROWDING_MOMENTUM,
    SMALL_CAP_REVERSAL,
    BEAR_CASH_SLEEVE,
    DRAGON_ULTRASHORT,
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
        label="全天候自动切换 + 热盘并行短线龙头",
        environment="按大盘强弱自动在多套策略之间协同运行",
        summary="平时拿 80% 主仓在「趋势回调」和「小市值反转」之间随行情切换（弱市且非拥挤/非窄幅横盘时自动切入小市值反转），同时留 20% 机动仓做热盘「人气龙头超短」（A500 低于 MA20 时上限降至 10%）；账户近 20 天走势剧烈震荡时自动按波动率收紧新仓（最低 35%）控制回撤，遇到大盘走熊或连续 4 天走弱自动切入「熊市国债+黄金逆波防守 + 恐慌反弹」体系，日终剩余闲置现金自动按 511880 银华日利计提现金收益。",
        entry_rules=(
            "常规换策略需连续 3 天确认，避免反复折腾；走熊或连续 4 天走弱直接切入熊市防守；日终未占用现金自动计提 511880 货币ETF/逆回购现金增强收益",
            "80/20 仓位分工：平时主策略占 80%，热盘龙头基础上限 20%，C03 在 A500 低于 MA20 时将波动调整后的龙头单笔目标和总额度减半（盘后备选最多 16 只，开盘择优买满 2 只即自动撤销其余挂单）",
            "账户波动自动控仓：持续跟踪近 20 个交易日账户净值起伏，行情平稳时满额 100% 下单；一旦震荡加大（折合年化波动超过 12%），新开仓位自动按比例缩减（最低保留 35%），等账户重新稳住再自动恢复满仓",
            "趋势回调精选最多 5 只、均等分仓（不再给放量股额外加仓），只在上午 10:40 前突破时买入，10:40 后不追高；每天 09:26 集合竞价后自动看市场情绪，偏弱时减仓或停买",
            "熊市防守（F5）：将闲置现金的 85% 按近 60 日波动率倒数动态配置上交所 T+0 国债ETF（511010）+ 黄金ETF（518880），设 15% 总池死区低换手；遇恐慌急跌自动 T+0 变现抄底百亿大盘反弹，熊市短线转热（涨停 ≥ 45 家、跌停 ≤ 8 家且最高连板 ≥ 3 板）改做人气龙头短线",
        ),
        exit_rules=(
            "切换策略先撤销旧买单，次日开盘清旧主策略仓位（含熊市防守 ETF；并行的人气龙头不受主策略切换影响，仅在全盘空仓避险时清仓）",
            "趋势回调：最大亏损封顶 -9%；涨到第一目标不急着卖半，而是次日起把止损抬到成本价保本并按每天 14:45 跌破 5 日均线跟踪主升浪，浮盈达 25% 后从高点回落 15% 自动锁利",
            "人气龙头超短：按成交价 -7% 硬止损，不设固定 8% 提前止盈，涨停封死继续拿；早盘炸板跌幅过大或 15 分钟未回封就卖，午后炸板立刻卖，弱市早盘走弱或持满 3 天未封板按时间点果断退出",
        ),
        evidence="V13 历史对照（2018–2026，50 万元，股票 10bp）累计 +1,470.7%，最大回撤 9.37%。旧版使用日线极值修补和不同的挂单、开盘成交假设，不能据此推断模拟盘或实盘表现。",
    ),
    TREND: StrategySpec(
        key=TREND,
        label="趋势回调",
        environment="牛市与正常震荡行情的主力策略",
        summary="专买上升趋势里缩量回踩 20 日均线企稳的强势股，精选最多 5 只均等分仓，只在上午 10:40 前突破时买入、10:40 后不追高；自带 -9% 止损封顶、不提前卖半，靠成本保本 + 5 日线跟踪完整吃透主升浪。",
        entry_rules=(
            "牛市与震荡期分别按高分门槛筛选，剔除流通市值不足 50 亿的高限售/小微股、孤立独涨股及监管异动高危股，优先挑走势稳健、波动适中的领涨股",
            "只在上午 10:40 前越过信号高点才触发买入（追价不超 2%–3%，10:40 后自动撤单不追高）",
            "精选最多同时持 5 只，均等分仓不再给放量股额外加仓（自动模式下占 80% 主仓，每只约 15.4%，账户波动偏大时按比例缩仓）",
        ),
        exit_rules=(
            "初始止损取波动距离与 -9% 封顶中更严格的一档；涨到第一目标不再提前卖半，保留全仓吃主升浪，次日起把止损抬到成本价保本",
            "触发第一目标次日起，每天 14:45 跌破 5 日均线清仓；浮盈达到 25% 后，从最高价回落 15% 自动止盈锁利",
        ),
        evidence="精选 5 只均等分仓并取消提前卖半后，单笔盈亏比与收益效率大幅提升，严格控制单笔最大亏损不超过 9%。",
    ),
    RANGE_ROTATION: StrategySpec(
        key=RANGE_ROTATION,
        label="横盘轮动",
        environment="抱团过热或箱体横盘",
        summary="专在 40 日震荡箱体底部低吸止跌反抽、温和放量的股票，涨到箱体中线先落袋八成利润，不追涨。",
        entry_rules=(
            "近 5 日跌 0.8–4.5 倍波动，当天温和放量（1.0–2.2 倍）且收涨 3%–8%",
            "评分 58–94 分，挂限价低吸不追高",
        ),
        exit_rules=(
            "到第一盈利目标先卖 80%，剩余 20% 博箱体上沿",
            "盈利达 1.0R 自动抬保本，不再按固定 5 天到期硬卖",
        ),
        evidence="2018–2026 单独回测累计 +38.65%，用于在市场拥挤过热时避开追高踩踏。",
    ),
    FAST_BREAKOUT: StrategySpec(
        key=FAST_BREAKOUT,
        label="快速突破",
        environment="牛市普涨加速期",
        summary="大盘和多数股票齐涨时，专打强势核心股突破 40 日高点的瞬间；自动拦截高波动妖股，3 天走弱直接撤。",
        entry_rules=(
            "突破 40 日高点且接近 60 日高点，评分 ≥ 90、量比 1.3–2.6、收涨 4%–8%",
            "拦掉前日振幅波动 ≥ 6% 的高波妖股；次日真过信号高点才买",
        ),
        exit_rules=(
            "3 个可卖日内连 0.5R 都没赚到就认输退出",
            "到第一盈利目标先卖 30%，到 1.2R 抬保本",
        ),
        evidence="仅在牛市普涨加速期启用，遇过热或扩散转弱当天自动暂停。",
    ),
}


COMPONENT_STRATEGY_SPECS = {
    CROWDING_MOMENTUM: StrategySpec(
        key=CROWDING_MOMENTUM,
        label="抱团龙头动量",
        environment="强牛分化避雷位",
        summary="平时未满 3 日确认时主动空仓躲牛市见顶；真正确认大资金抱团后，每周挑选成交前 100 里最强的 8 只龙头。",
        entry_rules=(
            "创新高极少且大市值占主导，连续 3 日确认抱团才开仓，未确认则空仓避雷",
            "每周锁池选站上 MA20、成交前 100 中 20 日涨幅前 8 只，总仓 95% 等权",
        ),
        exit_rules=(
            "抱团信号瓦解立刻清仓",
            "收盘距最高收盘回撤 8%，或连续 3 日跌出成交额前 50 退出",
        ),
        evidence="强牛见顶分化期默认避雷阀，避免高位追涨把历史回撤放大到 30% 以上。",
    ),
    SMALL_CAP_REVERSAL: StrategySpec(
        key=SMALL_CAP_REVERSAL,
        label="小市值反转",
        environment="偏弱震荡（非拥挤、非窄幅横盘）时启用",
        summary="每周从剔除尾部垃圾股后的小盘主板股票里，精选短期超跌的最多 8 只做反弹；兼顾小资金手续费效率与大资金流动性，开盘急跌不盲目抄底。",
        entry_rules=(
            "股价 3–100 元、日均成交 ≥ 5000 万、近 5 天未出现极端闪崩；剔除末尾 2% 壳股，在市值后段 2%–12% 区间挑 15 只备选、最多持 8 只",
            "每周定期换仓（自动模式下占 80% 主仓，每只约 9.5%，5 万小资金也保证至少买够一手）",
            "防接飞刀条件买：次日高开超 5% 放弃追高；低开跌破 -1% 先观望，等盘中拉回 -1% 以上企稳再买入",
        ),
        exit_rules=(
            "每周换仓卖出掉出名单的股票；大盘切换策略或转熊时严格清仓",
            "浮盈达到 8% 以上，如果突然放量超过平时 1.5 倍却涨不动，次日开盘全部止盈落袋",
        ),
        evidence="近 9 年含退市股去幻觉实测胜率超 72%，精简为 8 只持仓后小资金和大资金表现都更稳健。",
    ),
    BEAR_CASH_SLEEVE: StrategySpec(
        key=BEAR_CASH_SLEEVE,
        label="熊市空窗双引擎",
        environment="熊市或持续阴跌防御期（避险空窗时自动接管）",
        summary="熊市行情偏冷时，以 T+0 国债ETF（511010）+ 黄金ETF（518880）按近 60 日波动率倒数风险平价打底（替代原选股慢牛），遇到全市场恐慌急跌自动 T+0 变现抄底百亿大盘股反弹，并随账户回撤平滑收紧股票仓位上限（最高 85%，回撤加大时最低降至 15%）；如果熊市里短线行情回暖，自动切到「人气龙头超短」抓主升浪。",
        entry_rules=(
            "F5 国债+黄金逆波打底：把扣除待买股票挂单后的闲置资金 85% 投入上交所 T+0 国债ETF（511010）与黄金ETF（518880），按 T-1 60 日波动率倒数定权，总池偏离 ≥ 15% 净值且单腿偏离 ≥ 3% 才调仓，免印花税、低换手",
            "恐慌超跌反弹：全市场站上 20 日均线的股票不足 18% 且指数急跌时，自动按比例 T+0 变现 ETF 狙击百亿市值错杀股，等早盘 09:35–10:30 站稳分时均价且涨幅不超 4% 再买",
            "熊市热盘切换：熊市里如果前一天主板涨停 ≥ 45 家、跌停 ≤ 8 家且最高连板 ≥ 3 板，改做人气龙头短线（需要资金时同样自动 T+0 变现防守 ETF，剩余闲钱继续留在国债+黄金）",
            "动态回撤控仓：按近半年净值高点计算回撤，回撤从 3.5% 扩大到 10% 时，熊市股票仓位上限平滑从 85% 降到 15%",
        ),
        exit_rules=(
            "防守 ETF 不设股票式 -6% 硬止损，仅在逆波再平衡超重、股票买入需 T+0 变现、或总策略切回进攻主策略时次日开盘清仓",
            "恐慌反弹执行 -6% 硬止损、不设固定 6% 提前封顶，持满 3 个交易日次日开盘平仓；一旦大盘转好切回进攻策略，次日开盘全部清仓交接",
        ),
        evidence="防守 ETF 的成交受前一日成交额、可用报价及账户余额约束。V13 的历史收益及回撤仅作旧版本对照。",
    ),
    DRAGON_ULTRASHORT: StrategySpec(
        key=DRAGON_ULTRASHORT,
        label="人气龙头超短",
        environment="短线热盘时自动并行（常规 20%，C03 触发时 10%，熊市热盘最高 45%），也可手动单跑",
        summary="专做市场最有辨识度的热门龙头（大跌冰点后转暖 + 强势龙头首日缩量回调后的次日转强）。盘后备选最多 16 只，开盘按强弱择优进场；不设固定 8% 提前止盈，涨停封死就继续拿，盘中炸板或走弱按时间点果断退出。",
        entry_rules=(
            "选股范围：主板非 ST、流通市值 ≥ 15 亿、股价低于 60 元、近期走出连板的人气龙头，成交活跃排市场前半段，每天盘后最多备选 16 只",
            "两种买法：全市场极度冰点后次日转暖时重仓抢龙头；昨日跌停不多时，做强势龙头首日缩量回踩 5/10 日线、次日高开 +0.5%～+4.5% 转强买入",
            "仓位与情绪风控：趋势或小市值模式下热盘龙头基础上限 20%，A500 低于 MA20 时降至 10%，最多买 2 只；熊市热盘最高 45% 最多买 3 只；早盘热门股普遍走弱或全市场低开超 60% 时空仓停买",
        ),
        exit_rules=(
            "按真实成交价 -7% 硬止损；取消提前 8% 止盈，封死涨停继续拿吃连板溢价",
            "分时炸板规则：上午炸板跌破 +6% 或超过 15 分钟没封回去就卖；下午一旦炸板立刻卖；弱市早盘 10:00 跌破开盘价和分时均价提前撤退",
            "时间退出：持满 3 个交易日仍未封涨停，弱市在 10:00、强市在 14:00 按现价离场不恋战",
        ),
        evidence="全套体系里弹性最高的短线收益引擎，近 9 年实测在 5 万、50 万、200 万三档资金下均稳定有效。",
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
        BEAR_CASH_SLEEVE,
        DRAGON_ULTRASHORT,
    }:
        config = replace(
            base,
            profile=(
                f"paper_{key}"
                if key in {SMALL_CAP_REVERSAL, CROWDING_MOMENTUM, BEAR_CASH_SLEEVE, DRAGON_ULTRASHORT}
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
    ordered_closed = sorted(
        (bar for bar in bars if bar.closed),
        key=lambda bar: _to_cn_naive(bar.time),
    )
    dedup_by_day: dict[date, Bar] = {}
    for bar in ordered_closed:
        dedup_by_day[_to_cn_naive(bar.time).date()] = bar
    usable = tuple(dedup_by_day.values())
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
    active_window = closes[-250:]
    if not all(math.isfinite(c) and c > 0.0 for c in active_window):
        return {
            "available": False,
            "label": "数据不足",
            "reason": "A500策略路由收盘价包含非有限或非正异常值",
            "systemic_bear": False,
            "fast_rise": False,
            "range_rotation": False,
        }
    close = closes[-1]
    ma20 = sum(closes[-20:]) / 20
    ma60 = sum(closes[-60:]) / 60
    ma120 = sum(closes[-120:]) / 120
    ma20_5 = sum(closes[-25:-5]) / 20
    ma120_20 = sum(closes[-140:-20]) / 120
    max250 = max(active_window)
    if not all(
        math.isfinite(v) and v > 0.0
        for v in (close, ma20, ma60, ma120, ma20_5, ma120_20, max250)
    ):
        return {
            "available": False,
            "label": "数据不足",
            "reason": "A500策略路由指标包含非有限异常值",
            "systemic_bear": False,
            "fast_rise": False,
            "range_rotation": False,
        }
    ret5 = (close / closes[-6] - 1) * 100
    ret20 = (close / closes[-21] - 1) * 100
    drawdown250 = (close / max250 - 1) * 100
    ma20_slope5 = (ma20 / ma20_5 - 1) * 100
    if not all(math.isfinite(v) for v in (ret5, ret20, drawdown250, ma20_slope5)):
        return {
            "available": False,
            "label": "数据不足",
            "reason": "A500策略路由指标包含非有限异常值",
            "systemic_bear": False,
            "fast_rise": False,
            "range_rotation": False,
        }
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
        for end in range(80, len(closes) + 1)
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
        "date": _to_cn_naive(usable[-1].time).date().isoformat(),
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
    window = closes[-80:]
    if not all(math.isfinite(c) and c > 0.0 for c in window):
        return None
    close = window[-1]
    ma20 = sum(window[-20:]) / 20
    ma60 = sum(window[-60:]) / 60
    ma20_5 = sum(window[-25:-5]) / 20
    ma60_20 = sum(window[-80:-20]) / 60
    prev21 = window[-21]
    if not all(
        math.isfinite(v) and v > 0.0
        for v in (close, ma20, ma60, ma20_5, ma60_20, prev21)
    ):
        return None
    ma20_slope5 = (ma20 / ma20_5 - 1) * 100
    ma60_slope20 = (ma60 / ma60_20 - 1) * 100
    return20 = (close / prev21 - 1) * 100
    if not all(math.isfinite(v) for v in (ma20_slope5, ma60_slope20, return20)):
        return None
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
    latched = PUBLIC_SIDEWAYS
    pending: str | None = None
    pending_days = 0
    for raw in raw_states:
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
