# PA Rule Engine 运行版

A 股行情扫描、模拟撮合、账户看板与逐日对账。仅在本地维护模拟账户，不向券商发送委托。

## Windows 快速启动

使用 Python 3.11 或更高版本。首次运行时在项目根目录执行以下 PowerShell 命令。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
if (!(Test-Path -LiteralPath config.json)) { Copy-Item config.example.json config.json }
.\.venv\Scripts\python.exe run.py dashboard --host 127.0.0.1 --port 8669
```

访问 [本机看板](http://127.0.0.1:8669)。使用已有虚拟环境也可运行 `启动模拟交易看板.bat`。
后台入口为 `tools/launch_dashboard_background.py`，默认仅监听本机。指定本地网卡地址时，可将地址单独写入根目录的 `dashboard_host.local.txt`。请仅在可信环境中使用。

## 账户与对账

- 本地设置在 `config.json`。示例配置的自选池为空，按需填入。升级时保留已有设置。
- 持仓、委托、成交、资金和开关保存在 `data/paper_trading.db`。录制、扫描和市场快照位于 `data/`。新装不会带入已有账户。
- 迁移前先停用旧实例并备份整个数据目录，保留 SQLite 的 WAL 文件或使用 SQLite 一致性备份。切勿同时运行两套自动任务。
- 逐日对账可执行 `python tools/reconcile_live_day.py --date YYYY-MM-DD --no-external-minutes`，日期用已录制的交易日替换。

## 版本

`release` 只保留运行所需的模块、网页、配置示例和启动工具。`main` 同时保留工程资料。运行版不附带历史行情、研究脚本、实验快照、个人配置或账户。

许可条款见 [LICENSE](LICENSE) 和 [LICENSE-APACHE](LICENSE-APACHE)。
