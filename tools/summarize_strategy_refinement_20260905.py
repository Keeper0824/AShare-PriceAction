"""Generate the transparent research report from actual saved replay results."""
from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INPUT = ROOT / "reports/strategy_refinement_20260905.json"
OUTPUT = ROOT / "docs/总策略再优化与时序核验_2026-09-05.md"


def table_row(r, label=None):
    m = r["metrics"]
    return (f"|{label or r['proposal']['label']}|{r['capital']/10000:g}万|"
            f"{m['total_return_pct']:+.2f}%|{m['win_rate_pct']:.2f}%|"
            f"{m['max_drawdown_pct']:.2f}%|{m['profit_factor']:.3f}|"
            f"{m['focus'].get('return_pct', 0):+.2f}%|"
            f"{m['holdout'].get('return_pct', 0):+.2f}%|"
            f"{m['year2026'].get('return_pct', 0):+.2f}%|")


HEADER = ["|方案|初始资金|累计收益|卖出批次胜率|最大日末回撤|PF|重点区间|后续复核段|2026年|",
          "|---|---:|---:|---:|---:|---:|---:|---:|---:|"]


def find(rows, name, capital):
    return next(r for r in rows if r["proposal"]["name"] == name and r["capital"] == capital)


def pnl_summary(path):
    replay = json.loads((ROOT / path).read_text(encoding="utf-8"))
    by_strategy, by_symbol = defaultdict(list), defaultdict(float)
    for t in replay["transaction_details"]:
        if t["side"] == "SELL":
            pnl = float(t["realized_pnl"])
            by_strategy[t["strategy"]].append(pnl)
            by_symbol[t["symbol"]] += pnl
    rows = []
    for strategy, pnl in by_strategy.items():
        loss = -sum(p for p in pnl if p < 0)
        rows.append({"strategy": strategy, "pnl": sum(pnl), "sells": len(pnl),
                     "win": sum(p > 0 for p in pnl) / len(pnl) * 100,
                     "pf": sum(p for p in pnl if p > 0) / loss if loss else None})
    ordered = sorted(by_symbol.values(), reverse=True)
    return rows, sum(ordered[:5]) / sum(ordered) * 100 if sum(ordered) else 0


def main():
    p = json.loads(INPUT.read_text(encoding="utf-8"))
    corrected = p["timing_audit"]["frozen"]
    focus_names = ("baseline", "vol_tf_0.045")
    rows = [find(corrected, name, capital) for capital in (500000, 50000) for name in focus_names]
    training_large = {r["proposal"]["name"]: r for r in p["training"]}
    training_small = {r["proposal"]["name"]: r for r in p["capital_training"]}
    baseline = find(corrected, "baseline", 500000)
    proposal = find(corrected, "vol_tf_0.045", 500000)
    lines = [
        "# 总策略再优化与时序核验",
        "",
        f"整理时间：{datetime.now():%Y-%m-%d %H:%M}。数据截止：{p['data_cutoff']}。",
        "",
        "## 1. 结论先说",
        "",
        "本轮研究了22个改法，另含1个归档对照。没有发现同时提高所有资金规模收益、"
        "并在各项压力测试中守住12%回撤的全面替代方案。保留现有面板策略，不自动部署研究候选。",
        "",
        "值得保留的是 **仅对趋势回调和快速突破实施4.5%波动预算**："
        "在50万元归档口径下，累计收益提高、胜率与PF改善、回撤下降；"
        "在5万元下，累计收益略降，但回撤更低、2026年表现更好。它是收益与风险的折中，"
        "不是可以保证更赚钱的升级。",
        "",
        "研究公共函数里还发现并修复了‘强牛额外加仓’读取交易日当天收盘状态的问题。"
        "修正后原1017.41%方案的实际成交结果未变；不能因此保留有时序问题的代码。"
        "本轮没有修改面板配置、当前持仓、挂单或模拟账户。",
        "",
        "## 2. 先把比较口径钉住",
        "",
        "- 全区间：2018-01-02～2026-08-07；没有冒充回测到9月5日。",
        "- 训练：2018年初～2025-09-30。先运行截断训练回放，再选候选。",
        "- 后续复核：2025-10-01～2026-08-07；这段历史已被多次研究，不称为独立、全新的样本外验证。",
        "- 重点区间：2024-10-10～2026-08-07；2026年栏为年初至8月7日，不是全年收益或年化。",
        "- 旧市场压力：2013～2017。该段不是参与本轮选参的收益加权项。",
        "- 本轮使用3044只沪深主板股票的历史矩阵，不包含创业板、科创板；不代表三板已验证。",
        "- 严格单策略换仓、最多18只、单股原上限20%、无杠杆；不改变A500门、弱势门和子策略切换规则。",
        "- 保留归档佣金（万2.5、最低5元）、分时期印花税、原成交价中的基础滑点、整手与既有T+1限制。",
        "- 压力测试10bp/20bp是**额外每次成交的不利滑点**，不能写成总滑点仅10bp/20bp。",
        "- 胜率按卖出批次计数，分批卖出可能多次计数，不等于完整一买一卖交易的胜率。",
        "- 最大回撤按日末净值计算，不等于盘中回撤上限，更不是实盘最大亏损保证。",
        "",
        "## 3. 为什么本轮不再推倒重来",
        "",
        "已复核此前热门股筛选、打分重构、弱子策略替换、熊市补仓、行业/倍量前置发现、"
        "29份价格行为文档研究、MA5/MA10退出、取消A500均线门、替换市场指数等报告与实现。",
        "",
        "|过去的方向|既有证据及本轮处理|",
        "|---|---|",
        "|统一只买热门股|会排除原有有效信号并压低仓位，不再次给所有子策略套同一个硬门。|",
        "|统一放宽技术评分、熊市硬补仓|此前部分收益增加伴随回撤或后续表现恶化，保留熊市防线。|",
        "|行业强度＋倍量前置发现|既有小幅收益改善并不稳健；同群相关性只是行业代理，不冒充真实历史行业/同花顺热榜。|",
        "|替换弱子策略|强行拿趋势或小市值替换其他分支，会改变不同环境下的暴露；旧测试未显示通用优势。|",
        "|统一MA5/MA10卖出、重入、取消A500门|已有多轮反复试验，不继续围绕同一段历史无限抠参数。|",
        "|价格行为排序＋趋势盈利尾部保护|保留已用基础；本轮尝试温和连贯度评分与风险预算，不取消原硬止损。|",
        "",
        "目前可验证的改进空间更偏向：让不同波动的股票不要占用相同的风险份额，"
        "而非认定市场空窗期必须满仓。",
        "",
        "## 4. 本轮具体改法及训练结果",
        "",
        "1. 趋势/突破按ATR14占价格比例缩放原买入金额，目标2.5%/3.5%/4.5%，最低保留60%，最高100%。",
        "2. 同样预算推广到全部子策略，用来检验是否伤害小市值反转。",
        "3. 两个温和再分配方案允许低波动票最高1.2倍，最低0.75倍，组合和单股上限不变。",
        "4. 在原排序上加入20日走势连贯度，或扣除20日下跌波动；只排序，不降低技术准入条件。",
        "5. 趋势/突破或仅趋势持有5/8/12个交易日后，仍亏损、低于10日均价，"
        "且持有期间最佳收盘价没超过成本加1个入场ATR，则收盘发出退出意图、下一交易日开盘卖出。"
        "保留原止损；禁止同日退出后又被同一来源信号买回；停牌/跌停延后。",
        "6. 单股上限12%/15%/18%；另预先固定‘连贯度＋波动预算’和‘连贯度＋时间退出’两个组合。",
        "",
        "下表全部是截断到2025-09-30的训练结果。最初阶段为归档兼容口径；"
        "最终入围方案另外执行修正加仓时序的复核。相同结果不意味着不同方案相互独立。",
        "",
        "|方案|50万训练收益|胜率|回撤|5万训练收益|胜率|回撤|",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for definition in p["declared_candidates"]:
        name = definition["name"]
        large, small = training_large[name]["metrics"], training_small[name]["metrics"]
        lines.append(f"|{definition['label']}|{large['total_return_pct']:+.2f}%|"
                     f"{large['win_rate_pct']:.2f}%|{large['max_drawdown_pct']:.2f}%|"
                     f"{small['total_return_pct']:+.2f}%|{small['win_rate_pct']:.2f}%|{small['max_drawdown_pct']:.2f}%|")
    lines += [
        "",
        "第一次只按50万训练结果筛选：回撤<12%、胜率下降不超过0.5个百分点、"
        "累计收益数值至少达到基线97%，按收益→胜率→回撤→PF排序取前三。"
        "3.5%预算和加连贯度的组合在训练中恰好产生相同结果，均如实保留。",
        "",
        "随后发现小账户不适配，因此进行了明确标注为**探索性**的第二次筛选："
        "同一组22个改法、不新增参数，加入5万元训练回放；两种资金都须满足回撤和胜率要求，"
        "50万元收益不低于其基线97%，再按5万元训练收益取两个未复核的不同结果。"
        "该步骤不是假装后续数据从未看过。",
        "",
        "总体观察：统一压缩所有子策略仓位伤害收益；时间退出提高部分50万收益但降低胜率、"
        "且对5万账户不利；小幅改排序改变的成交很少；较温和的策略专属波动预算更值得继续观察。",
        "",
        "## 5. 最值得保留的候选：4.5%波动预算",
        "",
        "只作用于趋势回调、快速突破。取买入日之前14个交易日的真实波幅均值ATR14，"
        "除以前一交易日收盘价，得到日常波动比例v。买入金额调整倍数：",
        "",
        "`倍数 = min(1.0, max(0.60, 0.045 / v))`",
        "",
        "例如v=3%时不变；v=6%时按原金额75%；v=9%时按原金额60%。"
        "这是**买入金额缩放，不是把止损改成4.5%，也不是账户波动上限**。"
        "它在现有活跃度/倍量金额加成之后、组合预算/单股20%上限/整手取整之前执行。"
        "不强行花掉节省下来的资金，不向其他子策略挪仓，不改变卖出条件。",
        "",
        "归档统一口径、且已修正强牛加仓时序的最终比较：",
        "",
        *HEADER,
        *[table_row(r) for r in rows],
        "",
        f"50万元的交易日年化估算由{baseline['metrics']['annualized_pct']:.2f}%到"
        f"{proposal['metrics']['annualized_pct']:.2f}%（统一按每年242个交易日换算）。"
        "上述上千个百分点是多年累计收益，绝不是年化1000%。",
        "",
        "为什么小账户没有一起增收：相同的金额缩放会经过100股整手门槛、最低佣金和剩余预算限制，"
        "形成不同持仓路径；减仓既会少亏，也会少赚。当前证据支持这一机制，"
        "但未做逐一移除手续费/取整约束的完整因果分解，不能把差异全归因于手续费。",
        "",
        "### 逐年收益比较",
        "",
        "|年份|50万原方案|50万候选|5万原方案|5万候选|",
        "|---|---:|---:|---:|---:|",
    ]
    years = [{int(y["year"]): y["return_pct"] for y in r["metrics"]["year_breakdown"]} for r in rows]
    for year in range(2018, 2027):
        lines.append("|" + str(year) + ("（至8/7）" if year == 2026 else "") + "|" +
                     "|".join(f"{values[year]:+.2f}%" for values in years) + "|")
    lines += ["", "### 按子策略分解已实现盈亏（50万元归档口径）", "",
              "|方案|子策略|已实现盈亏元|卖出批次|胜率|PF|",
              "|---|---|---:|---:|---:|---:|"]
    top_notes = []
    strategy_labels = {"trend": "趋势回调", "small": "小市值反转", "fast": "快速突破",
                       "range": "横盘轮动", "crowd": "抱团龙头动量"}
    for r in rows[:2]:
        attributed, top5 = pnl_summary(r["replay_path"])
        for a in attributed:
            pf = f"{a['pf']:.3f}" if a['pf'] is not None else "无亏损批次"
            lines.append(f"|{r['proposal']['label']}|{strategy_labels.get(a['strategy'], a['strategy'])}|{a['pnl']:,.2f}|"
                         f"{a['sells']}|{a['win']:.2f}%|{pf}|")
        top_notes.append(f"{r['proposal']['label']}前5只股票贡献的已实现净利润占比：{top5:.2f}%。")
    lines.extend(["", *top_notes, ""])
    lines += [
        "盈亏按实际回放成交归属子策略，不等于其独立收益率。未平仓浮盈亏不计入本表，但计入净值收益。",
        "",
        "## 6. 压力测试——不能只看漂亮那一列",
        "",
        "以下沿用归档兼容压力回放。原基线与4.5%候选在常规成交下的加仓时序修正不改变结果；"
        "本表仍按其实际执行版本标注，不冒充所有压力情景都已在修正时序后重跑。",
        "",
        "|方案|资金|额外不利滑点|丢弃买入事件|累计收益|回撤|PF|",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for r in p["stress"] + p["capital_stress"]:
        if r["proposal"]["name"] in focus_names:
            m = r["metrics"]
            lines.append(f"|{r['proposal']['label']}|{r['capital']/10000:g}万|{r['extra_slippage_bps']:g}bp|"
                         f"{r['drop']:.0%}|{m['total_return_pct']:+.2f}%|{m['max_drawdown_pct']:.2f}%|{m['profit_factor']:.3f}|")
    lines += [
        "",
        "漏单为日期/代码/子策略的确定性哈希过滤：5%用种子11、10%用种子29。"
        "不同种子会漏掉不同的关键盈利交易，所以10%漏单的收益不一定低于5%。"
        "这不是完整蒙特卡洛分布或最坏损失估计。",
        "",
        "2013～2017压力回放（50万元）：",
        "",
        "|方案|累计收益|胜率|回撤|PF|",
        "|---|---:|---:|---:|---:|",
    ]
    for r in p["old_market"] + p["capital_old_market"]:
        if r["proposal"]["name"] in ("baseline", "vol_tf_0.035", "vol_tf_0.045"):
            m = r["metrics"]
            lines.append(f"|{r['proposal']['label']}|{m['total_return_pct']:+.2f}%|{m['win_rate_pct']:.2f}%|"
                         f"{m['max_drawdown_pct']:.2f}%|{m['profit_factor']:.3f}|")
    lines += [
        "",
        "结论：候选没有治好旧市场亏损，也没有证明12%是一个跨时期、跨成交条件的绝对上限。",
        "",
        "## 7. 代码、参数与日期核验",
        "",
        "### 7.1 真实存在的参数不一致",
        "",
        "|小市值放量滞涨退出参数|面板实现|1017.41%归档研究规则|",
        "|---|---:|---:|",
        "|前期平均成交量天数|20日|30日|",
        "|当日涨幅上限|2.5%|1.5%|",
        "",
        "只把这两项替换为面板值、其余归档来源不变，50万元回放为"
        f"{p['volume_parameter_audit'][0]['metrics']['total_return_pct']:+.2f}%，不是1017.41%。"
        "这不证明面板更差或更好，只证明‘面板策略等于某个旧回测数字’不能直接成立。",
        "",
        "### 7.2 强牛加仓的时序问题及修复",
        "",
        "`validate_joint_return_expansion.build_callback` 原来使用 `date_index[T]` 读取"
        "`bull_current/bull_breadth`。这些数组含T日收盘信息，因此不应参与T日盘中买入金额。"
        "现已默认改为 `date_index[T] - 1`，第一条没有前日状态时不加速；"
        "`state_lag_sessions=0` 只用于显式复现旧研究。`_current_fraction` 也已接通该参数。",
        "",
        f"实际找到{len(p['timing_audit']['fraction_differences'])}条买入来源事件的理论金额发生变化，"
        f"其中{sum(r['active_route'] for r in p['timing_audit']['fraction_differences'])}条位于当时激活的子策略。"
        "原归档基线及4.5%候选的50万/5万最终结果不变，原因是成交路径中还存在单股上限等约束；"
        "3.5%候选的50万元结果有小幅变化。因此时序错误不是本次全部收益的来源，"
        "但必须修正，不能因为恰好被仓位上限遮住就保留。",
        "",
        "主策略路由本身通过 `desired_route(..., index-1)` 读取前日状态，"
        "本次没有再整体平移路由，否则会制造额外一天延迟。",
        "",
        "### 7.3 使用当前模块、近期重建趋势源、当前退出参数的交叉检查",
        "",
        "以下使用当前项目的市场状态/配置模块，历史缺失辅助模块才回退到恢复包；"
        "趋势源使用先前已保存的A500重建成交记录，同时修正强牛加仓时序。"
        "**仍然不是从全市场逐日重新生成所有信号的完整生产等价回测。**",
        "",
        *HEADER,
        *[table_row(r) for r in p["runtime_audit"]["results"] if r["extra_slippage_bps"] == 0],
        "",
        "这一口径下每次成交额外增加10bp不利滑点：",
        "",
        "|方案|资金|累计收益|回撤|PF|",
        "|---|---:|---:|---:|---:|",
    ]
    for r in p["runtime_audit"]["results"]:
        if r["extra_slippage_bps"]:
            m = r["metrics"]
            lines.append(f"|{r['proposal']['label']}|{r['capital']/10000:g}万|{m['total_return_pct']:+.2f}%|"
                         f"{m['max_drawdown_pct']:.2f}%|{m['profit_factor']:.3f}|")
    lines += [
        "",
        "4.5%候选在这一交叉口径下风险改善较明显，但小账户长期收益仍非严格增加。"
        "这些数字不能跟1017.41%的归档表交叉相减，声称全是优化贡献。",
        "",
        "## 8. 必须说明的回测边界",
        "",
        "- 本轮是**已有各子策略成交来源的组合再回放**。未入选、原独立账户没钱买的信号不在来源中，"
        "改变退出后也不会自动重建全部候选与重入机会。不能据此宣称完成了全市场新策略发现。",
        "- 旧组合引擎按每日先处理卖出、再处理买入，来源缺乏完整盘中时间顺序。"
        "同日卖出资金是否来得及支持每一笔新买入，尚未完成逐分钟时序重建。",
        "- 股池有现存股票/退市样本不足风险，使用当前前复权历史，真实每日涨跌停价、历史ST与成交量队列并不完整。",
        "- 行业用历史相关性同群代理；未假造同花顺全历史热度榜。",
        "- 新增特征只读取T-1及之前数据，新增时间退出T收盘判断、后续交易日执行。"
        "这些测试通过不等于整个历史引擎已排除所有未来函数和交易可行性偏差。",
        "- 从几十到几百次历史尝试中筛选，必然有多重检验风险。模型更新不会让旧数据重新变成未见过的数据。",
        "",
        "方法参考：波动管理是有研究依据、但需要本地验证的假设，见"
        "[Moreira与Muir：Volatility Managed Portfolios](https://www.nber.org/papers/w22208)。"
        "本轮并不直接复刻该论文，更不能从其他市场的论文推导A股必然增收。"
        "反复选择历史最优方案的风险，见"
        "[Bailey等：The Probability of Backtest Overfitting](https://www.davidhbailey.com/dhbpapers/backtest-prob.pdf)。",
        "",
        "## 9. 测试、文件与下一步",
        "",
        "相关17项测试通过（8项本轮新增）：T日/未来数据不影响入场特征、缺失历史不伪造信号、"
        "次日退出、跌停/停牌延期、禁止同日原信号买回、基线不额外卖出、选参不读取后续结果、"
        "强牛金额使用前日状态；并运行已有活跃度、价格行为/盈利跟随、放量滞涨测试。",
        "",
        "本轮变更：研究驱动脚本、8项测试、研究公共加仓函数的T-1修复及参数透传、报告生成器。"
        "没有改动现有面板、策略开关、仓位或订单。",
        "",
        "复现（项目根目录、Python环境含`.deps`）：",
        "",
        "```text",
        "python tools/research_strategy_refinement_20260905.py --stage main",
        "python tools/research_strategy_refinement_20260905.py --stage stress",
        "python tools/research_strategy_refinement_20260905.py --stage capital",
        "python tools/research_strategy_refinement_20260905.py --stage audit",
        "python tools/research_strategy_refinement_20260905.py --stage timing",
        "python tools/research_strategy_refinement_20260905.py --stage runtime --current-runtime",
        "python tools/summarize_strategy_refinement_20260905.py",
        "python -m pytest tests/test_strategy_refinement_20260905.py tests/test_activity_overlay.py tests/test_price_action_priority_and_profit_trail.py tests/test_volume_stagnation_exit.py -q",
        "```",
        "",
        "`main/stress/capital/audit` 显式复现旧加仓时序，供历史对照；"
        "`timing/runtime` 才是修正时序后的复核。研究公共函数正常调用已默认使用T-1。"
        "先前保存的报告与结果不被这个修复自动重写。",
        "",
        "建议下一步：固定4.5%候选做真正的新日期观察；统一面板与研究参数来源；"
        "逐日从完整候选池重新生成信号并保留精确成交时刻，再验证剩余预算、整手、T+1和真实涨跌停约束。"
        "在这些工作完成前，继续使用已选方案，不能把候选称为已验证的实盘升级。",
        "",
        "原始结果：`reports/strategy_refinement_20260905.json`；"
        "逐日净值和成交明细：`reports/experiments/strategy_refinement_20260905/`。",
    ]
    OUTPUT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    paths = ["tools/research_strategy_refinement_20260905.py", "tools/validate_joint_return_expansion.py",
             "tools/research_price_action_29_documents.py", "tools/backtest_total_trend_exit_2018_2026.py",
             "config.json", "pa_rule_engine/market_regime.py", "pa_rule_engine/exit_overlays.py"]
    manifest = {"created_at": datetime.now().isoformat(), "data_cutoff": p["data_cutoff"],
                "file_sha256": {name: hashlib.sha256((ROOT/name).read_bytes()).hexdigest() for name in paths},
                "report_sha256": hashlib.sha256(OUTPUT.read_bytes()).hexdigest(),
                "results_sha256": hashlib.sha256(INPUT.read_bytes()).hexdigest(),
                "application_unchanged_by_this_study": True}
    (ROOT / "reports/strategy_refinement_20260905_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(OUTPUT)
    print(f"Report lines: {len(lines)}")


if __name__ == "__main__":
    main()
