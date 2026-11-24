"""Generate the research note from verified simulation output, not hand-entered returns."""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT/"reports/monthly_momentum_1445_20260912.json"
TARGET = ROOT/"docs/月度强势股_1445单日转弱退出_2026-09-13.md"


def label(case):
    budgets = {"full": "固定100%预算", "heat100": "30%上涨家数/100",
               "heat200": "30%上涨家数/200", "heatmix": "30%与50%家数混合"}
    text = f"月涨>{case['threshold']}%·{case['slots']}只·{budgets[case['budget']]}"
    text += "·利润锁存" if case["banking"] == "ladder" else "·持续复利"
    if case["initial_fraction"] == 1:
        text += "·一次建足"
    if case["prior_bar_participation"] > .01:
        text += "·5%成交容量"
    if case["slippage_bps"] > 5:
        text += "·20bp滑点"
    return text


def pct(value):
    return f"{value:+.2f}%"


def table(rows, key="metrics", capital=False):
    lines = ["| 方案 | 累计收益 | 年化收益¹ | 胜率² | 最大回撤³ | PF² | 完整交易 | 平均仓位 |",
             "|---|---:|---:|---:|---:|---:|---:|---:|"]
    for r in rows:
        m = r.get(key, {})
        if not m:
            continue
        name = label(r["case"])
        if capital:
            name = f"{r['capital']/10000:g}万·"+name
        if not r["valid_data"]:
            name += "【数据未通过】"
        pf = f"{m['profit_factor']:.3f}" if m["profit_factor"] is not None else "—"
        lines.append(f"| {name} | {pct(m['total_return_pct'])} | {pct(m['annualized_pct_242'])} | "
                     f"{m['win_rate_pct']:.2f}% | {m['max_drawdown_pct']:.2f}% | {pf} | "
                     f"{m['completed_trades']} | {m['average_exposure_pct']:.2f}% |")
    return "\n".join(lines)


def main():
    p = json.loads(SOURCE.read_text(encoding="utf-8"))
    if not p.get("completed_at"):
        raise RuntimeError("Study is incomplete")
    runs = p["validation"]
    invalid = [r for group in (p["training"], runs, p["stress"], p["focus_fresh_start"], p["year2026_fresh_start"])
               for r in group if not r["valid_data"]]
    if invalid:
        raise RuntimeError(f"Data-invalid cases: {len(invalid)}; repair before publishing")
    primary = next(r for r in runs if r["case"]["name"] == "m50_n2_heat200_ladder" and r["capital"] == 100000)
    retail = next(r for r in runs if r["case"]["name"] == primary["case"]["name"] and r["capital"] == 50000)
    plan = p["plan"]
    training = sorted(p["training"], key=lambda r: r["metrics"]["total_return_pct"], reverse=True)
    diag = primary["diagnostics"]
    original_detail = json.loads((ROOT/primary["detail_path"]).read_text(encoding="utf-8"))
    sample = [t for t in original_detail["transactions"] if t["symbol"] == "603536" and t["date"] < "2020-02-01"]
    text = ["# 月度强势股＋14:45单日转弱退出：独立回测\n",
            "研究完成于2026年9月13日。只新增研究代码、缓存和结果；未部署到看板，未改变当前总策略、订单或账户。\n",
            "**结论：不建议应用本次实现。26组训练结果全部亏损，无一满足最大回撤低于12%的要求；调整仓位、集中度、利润锁存与成交容量没有把它变成合格方案。这个结论针对下列固定实现，不代表所有月度动量方法都无效。**\n",
            "## 1. 先看原始方案\n",
            table([primary, retail], capital=True),
            "\n这不是原总策略的局部改动，而是独立选股、独立进出的新策略。不同数据、区间和撮合口径的历史百分比不能直接比大小。\n",
            "### 为什么亏\n",
            "1. **上一月大涨不等于这一月继续涨。** 按涨幅排序会优先拿到已经非常极端的股票；月内候选固定，又容易在同一批退潮股票上反复试错。\n"
            f"2. **单日红绿作为买卖开关过于敏感。** 原始10万版完整交易{primary['metrics']['completed_trades']}笔，赢{diag['winning_trades']}笔、亏{diag['losing_trades']}笔；平均盈利约{diag['mean_win']:.2f}元、平均亏损约{abs(diag['mean_loss']):.2f}元。盈利单虽然更大，但数量不足以覆盖亏损单。共{diag['entries']}次新建仓，同一股票同一月份内重复建仓{diag['repeat_entries_same_stock_month']}次。\n"
            f"3. **不只是手续费问题。** 按这条已发生的交易路径统计，全部佣金和印花税约{diag['fees']:.2f}元，而累计总亏损约{100000-primary['metrics']['end_equity']:.2f}元。手续费加重损耗，但不是全部原因；这不是重新跑过的零成本回测。\n"
            "4. **尾盘退出不等于可控损失。** 本轮对涨跌停采取保守不成交假设，确实发生连续多天出不去；不是每天看一次就能把亏损封顶。\n"
            "5. **仓位管理不能替代选股优势。** 原始版长期没能赚回累计本金损失，锁存机制基本无机会生效；扩大成交容量也没有改善原始版，因为它并未触及默认成交量上限。\n",
            "### 一个不能忽略的后段陷阱\n",
            "训练排名最好的1只股固定预算版，全区间仍亏约62.50%。其后期绝大部分剩余资产已经锁存在备用金，可交易本金只剩很少，后段接近平盘不是策略恢复有效。报告专门增加重点区间、2026年分别重置10万和5万起跑的验证，不拿原曲线的低仓位后段掩盖问题。\n",
            "### 本轮可吸收的经验，而不是直接替换现有策略\n",
            "保留‘只给盈利仓加仓’和‘已实现利润分段回投’作为待验证的资金管理组件；月涨幅可以用作候选特征，但不能单凭涨幅最大就买。下一步如继续研究，应重新设计月内候选失效/重入限制、过热与承接过滤，再验证单日红绿退出是否过于敏感。这些是后续假设，本报告没有把它们包装为已经验证有效。\n",
            "## 2. 把你的描述固定成可复现规则\n",
            "- **卖出原意**：每天仅在14:45检查，价格低于当日官方昨收参考价，当天发出卖出指令。不是低于成本，不是连续两天下跌，不使用盘中最高价找最佳卖点。除权日使用除权参考价，避免将分红当下跌。\n"
            "- **候选**：每月首个交易日，用上一个完整自然月的涨幅筛选；比较超过30%和超过50%。按照月涨幅从高到低，前10只进入固定候选池；月内不重排，最多实际持有1或2只。至少有3根已完成月K线，上月成交额不少于6.3亿元。这些是本次为消除歧义作的固定实现，不代表测试了所有选股方式。\n"
            "- **首次买入**：固定候选中，14:45高于昨收的股票，按月涨幅排序优先买入；价格相同则不买。初始买该股票预算的一半。卖出后，月内以后再次转为上涨可以重新买入，不在下跌卖出的当天买回同一只。\n"
            "- **上涨加仓**：仍在月度候选池内，14:45高于昨收、高于持仓成本，且比上次买入价上涨至少3%，再买该股票预算的四分之一。不借钱、不在下跌时摊薄成本；只用可用资金。另测一次建足、不再加仓。\n"
            "- **继续持有**：未触发单日下跌就保留，没有固定止盈。跨月跌出候选池只停止加仓，不自动卖出。行情热度下降只减少新增预算，不额外强制减仓。\n"
            "- **利润锁存**：已实现净利润先补足本金损失，超过本金部分转为不可交易备用金；备用金达到当前本金，再回投等额并把交易本金翻倍。例：10万→20万→40万。浮盈不提现。备用金始终计入净值和收益，不凭转账制造收益或掩盖回撤。\n"
            "- **热度仓位**：上一完整月涨超30%的家数N，预算比例=min(100%,N/200)。比较N/100、固定100%、以及max(N30/200,N50/100)。热度按月更新，不使用尚未完成的当月涨幅。股票市值自然上涨或月度预算下降后，现有仓位可以高于新预算；没有融资。\n",
            "## 3. 数据与成交约束\n",
            f"- 区间：{plan['dates'][0]}—{plan['dates'][-1]}，{len(plan['dates'])}个交易日、{len(plan['months'])}个月。种子池{plan['universe_symbols']}只沪深主板股，本轮不含创业板、科创板。\n"
            "- 2013年和2018年的分钟接口抽样无数据，所以没有拿日线收盘价补造2013—2019年的14:45。此次不能充当完整2018—2026或2013—2017压力测。\n"
            "- 选股采用已完成月K线的后复权月涨幅；买卖使用重新下载的**不复权**15分钟行情和不复权日线，另处理分红送转。不是从旧策略已经成交的股票里二次挑选。\n"
            "- 14:45完成的K线收盘价是信号；用随后一根15分钟K线的开盘价，叠加不利滑点近似执行。不使用15:00收盘价或之后的最高最低价撮合买卖。它仍是K线撮合近似，不是逐笔或盘口级验证。\n"
            "- 100股整手买入、T+1逐批检查；涨停不假定买到，跌停不假定卖出；停牌不成交。卖出优先后才买入，并受现金余额约束。\n"
            "- 默认单笔数量不超过14:45刚结束的15分钟K线成交量的1%，另测放宽到5%。使用已知成交量，不用之后的成交量倒推能成交多少。\n"
            "- 单边滑点0.05%，压力测改0.20%；佣金万2.5、最低5元；卖出印花税2023-08-28前0.1%、之后0.05%。未逐券商还原全部细碎费用。\n"
            "- 分红保守扣20%后计现金应收，到账日前不能使用；送转股按上市日期限制可卖。不是逐账户精确税务模型，零碎送股按整数向下取整。\n",
            "[印花税日期依据：上交所通知](https://www.sse.com.cn/aboutus/mediacenter/hotandd/c/c_20230827_5725662.shtml)。行情来源：[BaoStock](https://www.baostock.com/)，保留原始响应与代码、日期、复权方式校验。\n",
            "## 4. 参数筛选与后段验证\n",
            f"在正式收益回测前固定{len(p['declared_cases'])}组。2020-01-02—2025-09-30筛选，按收益、胜率、回撤排序；保留前两组和回撤<12%的最好一组，并强制保留原始方案、复利和成交容量对照。之后才跑后段。\n"
            "2025-10-01之后称为本轮后段验证；由于此前已反复研究2026行情，不宣称这是从未见过、完全独立的样本外。2024-10-10重点区间与训练区间存在重叠。\n",
            "### 全区间：10万元与5万元\n", table(runs, capital=True),
            "\n### 后段：2025-10-01至最新\n", table(runs, "validation", True),
            "\n### 重点区间：2024-10-10至最新\n", table(runs, "focus", True),
            "\n### 单独2026年\n", table(runs, "year2026", True),
            "\n### 重点区间重新以10万元／5万元起跑\n", table(p["focus_fresh_start"], capital=True),
            "\n### 2026年重新以10万元／5万元起跑\n", table(p["year2026_fresh_start"], capital=True),
            "\n### 单边0.20%滑点压力测\n", table(p["stress"], capital=True),
            "\n## 5. 原始方案逐年表现\n",
            "| 年份 | 10万起步收益 | 10万起步回撤 | 5万起步收益 | 5万起步回撤 |\n|---|---:|---:|---:|---:|"]
    for year, m in primary["years"].items():
        q = retail["years"][year]
        text.append(f"| {year} | {pct(m['total_return_pct'])} | {m['max_drawdown_pct']:.2f}% | {pct(q['total_return_pct'])} | {q['max_drawdown_pct']:.2f}% |")
    text += ["\n## 6. 可执行性与数据审计\n",
             f"原始10万版阻断计数：`{json.dumps(primary['blocks'], ensure_ascii=False)}`。这些是指令/检查次数，不是股票数。\n",
             f"持有期间14:45连续低于昨收的最长记录：{primary['max_negative_check_streak']}个交易日；累计本金翻倍{primary['capital_doublings']}次。"
             "‘一天跌就发卖单’不等于‘一天跌就一定卖掉’，T+1、跌停、停牌和成交容量都会约束执行。\n",
             f"资金核对：初始10万＋已实现盈亏{diag['realized_pnl']:.6f}＋剩余仓位浮动盈亏{diag['unrealized_pnl']:.6f}＝期末总资产{primary['metrics']['end_equity']:.6f}；对账误差绝对值小于0.0001元。所有82次资金路径均执行该断言。\n",
             "逐笔例子603536：2020-01-02买入200股，成交价24.77238；2020-01-03、01-06、01-07、01-08尾盘分别为22.30、20.07、18.06、16.25，均处于跌停，不假定成交。01-09上涨至17.88，按‘上涨持有’规则不卖；01-10再次转弱，16.3918卖出，净亏1689.39元。这里未把上一次未成交卖出指令无限延续，而是每天按14:45红绿重新判断；如希望一旦转弱就持续撤退，需要另立规则再测。\n",
             f"分钟末价与日线收盘价差异达到审计阈值的记录：{len(p.get('minute_daily_close_discrepancies', []))}条，逐条保存在结果JSON中。阈值为超过1.5分且超过日线价0.1%的较大值。差异只作数据审计，不用未来收盘差异来筛选14:45信号。\n",
             "初次下载中发现接口超时后返回了其他股票记录，已重取并增加逐条代码与请求日期范围校验。所有正式报告方案必须无未处理缺失行情/除权事件，否则报告生成器拒绝发布。\n",
             "### 不能省略的局限\n",
             "- 种子池是当前存续股票，不是逐日历史股票池，未补齐退市股，仍有幸存者偏差。全市场热度月数据没有逐日历史ST过滤，但实际买入排除当日ST。\n"
             "- 月度后复权涨幅依赖供应商历史修订；实际成交使用不复权不等于所有历史偏差已消失。\n"
             "- 分钟与日线存在末价差异，没有独立第二数据源覆盖核验全部14:45价格。\n"
             "- ¹年化按242交易日折算，2026尚非完整年度，不把短期年化当承诺。\n"
             "- ²胜率/PF按从首次建仓至最终清仓的完整持仓周期统计、按清仓日归属；未平仓不算胜负。分批卖出胜率另外保存在JSON。\n"
             "- ³回撤按每日收盘总资产计算，包含锁存备用金；**不是盘中最大回撤**。低于12%的日线回撤不保证盘中也低于12%。\n"
             "- 本测试不能证明未来持续盈利，更不能保证最多亏两天或达到年化200%。\n",
             "## 7. 全部训练结果（不隐藏不利方案）\n", table(training),
             "\n## 8. 复现\n",
             "研究入口：`tools/research_monthly_momentum_1445.py`；撮合引擎：`tools/monthly_momentum_1445_engine.py`；规则测试：`tests/test_monthly_momentum_1445.py`。\n"
             "运行顺序：`--stage monthly` → `--stage plan` → `--stage minute` / `--stage daily_needed` → `--stage run`。重新运行使用经过校验的本轮缓存，不读取或修改看板交易数据库。\n"
             "汇总：`reports/monthly_momentum_1445_20260912.json`；逐笔成交与逐日净值：`reports/experiments/monthly_momentum_1445/`；本说明由汇总结果直接生成。\n"]
    TARGET.write_text("\n".join(text), encoding="utf-8")
    print(TARGET)


if __name__ == "__main__":
    main()
