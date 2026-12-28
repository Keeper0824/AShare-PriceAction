# PA Rule Engine 工程分支

[精简运行版与启动步骤](https://github.com/Keeper0824/PA_Rule_Engine/tree/release) 位于 release 分支。工程分支保留历史工具、测试与研究资料。下方原有说明仅作历史参考，当前启动方式请参阅运行版说明。

使用 Python 3.11 或更高版本，安装 requirements.txt 后运行以下命令。

```powershell
python run.py dashboard --host 127.0.0.1 --port 8669
```

仓库示例配置使用空自选池。升级前请单独保存已有的 config.json 和 data 目录。请勿提交个人配置和交易记录。

---

# PA Rule Engine

这是一个只在本机运行的 A 股规则扫描与模拟交易平台。当前生产版本只保留“自动总策略（严格单策略切换 + 弱势门）”及它的五个子策略，不连接真实券商，也不会发送实盘委托。

## 从 GitHub 安装

需要 Python 3.11 或更新版本。在终端运行：

```powershell
git clone https://github.com/Keeper0824/PA_Rule_Engine.git
cd PA_Rule_Engine
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
.\.venv\Scripts\python.exe run.py dashboard
```

打开终端输出的本地地址即可使用。仓库不包含本机模拟账户数据库、行情缓存或临时文件；首次运行会创建所需的运行数据。下文的 Conda 路径及批处理脚本用于原开发机器，其他机器可使用上述虚拟环境命令启动。

运行回归测试需要额外安装 `pytest` 和 `numpy`；前端检查需要 Node.js：

```powershell
.\.venv\Scripts\python.exe -m pip install pytest numpy
.\.venv\Scripts\python.exe -m pytest -p no:cacheprovider --basetemp=tmp/pytest-check
node --check web/app.js
node tests/test_scan_banner.cjs
```

## 当前保留的策略

自动总策略会根据 A500、市场宽度、大小盘强弱和新高集中程度，在以下状态中选择一个运行：

- 抱团龙头动量：上涨集中在少数龙头时，跟随成交活跃且走势最强的核心股票。
- 小市值反转：偏弱震荡且小盘开始占优时，选择流通市值较小、近期超跌并满足流动性要求的股票。
- 趋势回调：市场处于上升趋势时，等待强势股回落企稳后再挂买单。
- 快速突破：只在快速上涨环境中，等待核心强势股真正越过触发价后成交。
- 横盘轮动：非系统性弱市的横盘阶段，在区间偏低位置寻找止跌与反弹信号。
- 存在熊市风险：不创建新的买入单，并按换仓保护设置处理旧自动仓位。

任意时刻只允许一个子策略成为自动运行目标。策略切换计数按交易日推进；同一天重复扫描、反复开关自动模式，都不会把确认天数多算。

## 自动与手动切换

- 开启“自动”：扫描会重新计算市场状态，并由总策略决定唯一运行的子策略或“存在熊市风险”。
- 关闭“自动”：只停止自动切换和自动执行；推荐栏仍使用同一套总策略判断，不会退回另一套分析逻辑。
- 手动切换：保留已有持仓和卖出保护，只撤销旧策略尚未成交的买单。
- 自动切换：撤销旧策略买单，给旧自动仓安排退出，并按“严格换仓保护”决定是否同步建立新策略挂单。

“严格换仓保护”开启时，旧自动仓退出后才允许新策略买入；关闭时，旧仓挂卖、新策略可使用动态剩余预算挂买单。

## 扫描与成交规则

- “立即扫描”会同时刷新市场状态、总策略推荐和全主板候选列表。
- 工作日开盘前（09:10—09:30）和收盘后（15:10以后）会自动执行一次状态与策略检查。
- 扫描只创建策略条件单，不会把扫描价格当作成交价格。
- 手动普通限价单与价格条件单分开：买入限价不低于现价、卖出限价不高于现价时，可在连续竞价时段按最新有效报价立即模拟成交；价格条件单只有达到明确选择的上涨或下跌条件才触发。
- T+1按数量控制可卖额度：当日买入部分不进入可卖数量，提交卖单时就会校验，不能先挂一张违法卖单等后端再拒绝。
- 自动买入信号当日未触发会过期，避免把旧信号拖到下一天追价。
- 默认执行 A 股 T+1、100 股整数倍、手续费、印花税和滑点规则。
- 手动模拟仓与自动策略仓分开管理，自动换挡不会误清手动仓。

## 启动看板

双击 [启动模拟交易看板.bat](启动模拟交易看板.bat)，或在 PowerShell 中运行：

```powershell
cd .\PA_Rule_Engine
& "$env:USERPROFILE\.conda\envs\pa-agent\python.exe" run.py dashboard
```

默认地址为 `http://127.0.0.1:8765`。修改 Python 后需要重启看板进程，浏览器刷新本身不会重新加载后端代码。

## 其他保留命令

```powershell
# 单股分析
& "$env:USERPROFILE\.conda\envs\pa-agent\python.exe" run.py analyze 600552

# 扫描自选池
& "$env:USERPROFILE\.conda\envs\pa-agent\python.exe" run.py scan

# 全主板扫描
& "$env:USERPROFILE\.conda\envs\pa-agent\python.exe" run.py market-scan

# 列出当前基础选股策略
& "$env:USERPROFILE\.conda\envs\pa-agent\python.exe" run.py strategies

# 对当前基础选股规则做诊断性回测
& "$env:USERPROFILE\.conda\envs\pa-agent\python.exe" run.py backtest 600552 --timeframe 1d --bars 1000
```

通用回测命令用于验证当前策略的信号与成交规则，不包含已删除的历史实验策略。

## 目录说明

- `pa_rule_engine/`：当前平台、扫描、自动总策略、五个子策略和模拟交易实现。
- `web/`：看板前端。
- `data/paper_trading.db`：模拟账户、订单、成交和策略状态；这是运行数据，不是缓存。
- `reports/market_top_latest.*`：最近一次扫描结果。
- `reports/交付/`：当前严格单策略版本的最终报告、PDF 和净值图。
- `docs/`：平台操作手册。
- `tests/`：当前生产链路的回归测试。

## 安全边界

平台没有真实券商接口、账户密钥或实盘委托通道。所有“买入”“卖出”“成交”都只写入本地 SQLite 模拟账户。扫描、历史结果和界面提示不构成投资建议。

## 许可证

当前项目采用 [GNU GPL v3.0](LICENSE)。[LICENSE-APACHE](LICENSE-APACHE) 保留本地项目原有的 Apache-2.0 许可文本，作为既有代码的许可记录。
