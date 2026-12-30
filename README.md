# PA Rule Engine

**Deterministic A-share rule-based market scanner, paper-trading engine, real-time web dashboard, and daily live-audit reconciler.**

> **Simulation Only**: PA Rule Engine runs 100% locally against a SQLite paper-trading ledger. It has **no broker integration**, **no API keys**, and **no live order-routing capability**. Nothing in this repository constitutes investment advice.

---

## Overview

PA Rule Engine turns rule-based A-share trading discipline into a self-contained local workflow: after each market close it evaluates broad-market conditions, screens eligible mainboard symbols through regulatory and liquidity filters, prepares next-session orders, monitors real-time quotes every 10 seconds during market hours, and records every polling cycle for independent end-of-day reconciliation.

### Key Features

- **4-Strategy 80/20 Adaptive Architecture**
  - **80% Core Sleeve** (routed daily using CSI A500 regime & mainboard breadth, with 3-day confirmation on offensive switches and immediate bear-gate protection):
    - **Trend Pullback**: Mainboard stocks (free-float market cap >= 5B CNY) pulling back to the 20-day moving average, morning breakout entry before 10:40, portfolio open-risk cap (4.5% across un-breakeven positions), -9% stop cap, breakeven + 14:45 MA5 exit, and +25%/-15% profit trail.
    - **Small-Cap Reversal**: Weekly locked pool (2%–12% free-float cap percentile), anti-falling-knife open filter, and volume-stagnation take-profit during non-bear weak sideways regimes.
    - **Bear Defensive Dual Engine**: Allocates 85% of free cash into SSE T+0 Treasury (`511010`) and Gold (`518880`) ETFs weighted by 60-day inverse volatility with a 60-day moving-average momentum tilt and low-turnover deadbands, with instant T+0 pro-rata liquidation when panic capitulation rebounds or hot-bear dragon trades trigger.
  - **Dragon Ultrashort (20% parallel budget, 10% under C03)**: Activates during hot short-term sentiment regimes (up to 45% in hot-bear windows), ranking front-runner leaders with peer limit-up resonance and strict intraday board/time-window exits.
  - **Overnight Idle Cash Sweep**: Accrues conservative overnight yield referencing SSE money-market ETF `511880` without locking intraday buying power.
- **Execution & Accounting Guardrails**
  - Strict A-share **T+1** stock rules (and SSE **T+0** ETF rules), 100-share lot sizing (200-share minimum for STAR Market when enabled), configurable commission, stamp duty, and slippage.
  - **09:26 pre-open sentiment brake** (fail-closed if opening breadth/leader data is incomplete).
  - **5-layer regulatory & risk filter** excluding low-price (<2 CNY), ST/*ST/delisting-period, severe abnormal volatility, regulatory cooldown, consecutive limit-down, and suspended stocks.
  - **14:57–15:00 closing call auction protection**, permanent over-chase / limit-up cancellation, persistent candidate queue ordering across restarts, and monotonic quote-timestamp guards.
  - **Complete corporate-action accounting**: ex-dividend receivable registration and pay-date cash settlement, bonus-share listing-date lock, ex-reference stop-loss validation, and disputed-dividend cash freeze.
  - **Decoupled EOD close-out**: Daily valuation archive, expired auto-order cleanup, and cash sweep run independently of full-market scanning.
  - **Manual vs. Auto isolation**: Manual orders (`MANUAL`) are tracked separately and are never liquidated by automatic strategy switches.
- **Real-Time Web Dashboard & Daily Audit**
  - Clean local web UI (`http://127.0.0.1:8669`) with read-only browsing isolated from the matching engine.
  - Intraday tick recording under `data/live_audit/` with independent single-day replay verification via `tools/reconcile_live_day.py`.

---

## C03 parallel sizing (2026-12-30)

When automatic routing selects Trend Pullback or Small-Cap Reversal, the parallel Dragon sleeve uses the signal day's existing entry MA filter (`entry_ma_blocked`). By default the filter triggers when the CSI A500 closes strictly below its 20-day moving average. A close on the average leaves the full budget available.

For hot-market entries, apply portfolio volatility scaling and round both the per-order target and the aggregate Dragon cap to four decimal places as fractions of equity. If the filter triggers, halve each value once and round to six decimal places. At a volatility multiplier of 0.8 the default 20% budget becomes 16%, then 8% under C03. Existing Dragon holdings count against the cap. C03 does not force a sale.

The 80% core allocation, combined exposure limit, two-position limit, bear-market sizing and standalone mode keep their original rules. The dashboard shows the base limit and the volatility adjustment separately. Section 5.1 of the revised v7.0 manual compares two historical C03 simulations with different equity slippage and sentiment signal timing assumptions. Both used the research sample.

## Quick Start (Windows / Python 3.11+)

### 1. Clone the repository

Use the `release` branch for the lean standalone runtime, or `main` if you also want the test suite and engineering utilities:

```powershell
git clone -b release https://github.com/Keeper0824/AShare-PriceAction.git
cd AShare-PriceAction
```

### 2. Create a virtual environment and install dependencies

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

### 3. Initialize local configuration

```powershell
if (!(Test-Path -LiteralPath config.json)) {
    Copy-Item config.example.json config.json
}
```

`config.example.json` ships with an empty watchlist and default simulation parameters (500,000 CNY initial paper capital, mainboard-only permissions). Adjust `config.json` or use the Settings page in the web UI.

### 4. Launch the dashboard

```powershell
.\.venv\Scripts\python.exe run.py dashboard --host 127.0.0.1 --port 8669
```

Open [http://127.0.0.1:8669](http://127.0.0.1:8669) in your browser. On Windows you can also double-click `启动模拟交易看板.bat`, or run the windowless background launcher:

```powershell
.\.venv\Scripts\pythonw.exe tools\launch_dashboard_background.py
```

By default, the background launcher binds to `127.0.0.1` only. To expose the dashboard on a trusted local/private network interface, put the bind IP on a single line in a local-only file named `dashboard_host.local.txt` in the project root (ignored by Git; never commit it).

---

## Documentation

A complete, plain-language Chinese operations manual (v7.0) covering daily workflows, strategy logic, risk guardrails, corporate-action handling, and troubleshooting is included in [`docs/`](docs/):

- **Markdown**: [`docs/PA量化平台使用说明书_v7.0正式版.md`](docs/PA量化平台使用说明书_v7.0正式版.md)
- **PDF**: [`docs/PA量化平台使用说明书_v7.0正式版.pdf`](docs/PA量化平台使用说明书_v7.0正式版.pdf)
- **Word (DOCX)**: [`docs/PA量化平台使用说明书_v7.0正式版.docx`](docs/PA量化平台使用说明书_v7.0正式版.docx)

---

## Account Data, Backup & Daily Reconciliation

- **Local configuration**: `config.json` (gitignored; preserve during upgrades).
- **Paper-trading ledger**: `data/paper_trading.db` stores paper cash, positions, dividend receivables, orders, fills, equity curve, and restart state. **Treat `data/` as persistent user data, not cache.**
- **Safe upgrades & migration**: Stop the running dashboard process first, then back up `config.json` and the entire `data/` directory (including SQLite `-wal` / `-shm` files, or take a consistent SQLite backup). Never run two dashboard instances against the same database simultaneously.
- **Daily independent reconciliation**: Replay a recorded trading session against the broker engine to verify fills, cash, and closing equity:

```powershell
.\.venv\Scripts\python.exe tools\reconcile_live_day.py --date YYYY-MM-DD --no-external-minutes
```

---

## Branch Layout & Project Structure

| Branch | Purpose |
| :--- | :--- |
| `release` | Lean standalone production runtime (`pa_rule_engine/`, `web/`, `tools/`, `docs/`, `config.example.json`). Contains no personal config, account DB, or research caches. |
| `main` | Full engineering repository including automated test suites (`tests/`) and development tooling. |

Recommended workflow: develop and test in `dev` -> merge verified changes into `main` -> publish clean runtime snapshots to `release`.

### Running Tests (`main` branch)

Run the C03 regression tests and frontend checks from a clean checkout of `main`. Some legacy research tests also depend on archived modules outside the public tree.

```powershell
.\.venv\Scripts\python.exe -m pip install pytest numpy
.\.venv\Scripts\python.exe -m pytest -p no:cacheprovider tests/test_c03_parallel_dragon.py
node --check web/app.js
node tests/test_scan_banner.cjs
```

With the archived research dependencies available, run the full Python suite with `.\.venv\Scripts\python.exe -m pytest -p no:cacheprovider`.

```text
AShare-PriceAction/
├── pa_rule_engine/          # Core scanner, regime router, strategies, paper broker, dashboard server
├── web/                     # Local web dashboard UI (index.html, app.js, styles.css)
├── tools/                   # Background launcher and daily live-audit reconciler
├── docs/                    # Formal User Manual v7.0 (Markdown, PDF, DOCX, architecture diagrams)
├── config.example.json      # Clean template configuration (copy to config.json)
├── requirements.txt         # Runtime Python dependencies
├── pyproject.toml           # Package metadata
├── run.py                   # CLI & dashboard entry point
├── LICENSE                  # GNU General Public License v3.0
├── LICENSE-APACHE           # Preserved Apache-2.0 notice from initial repository commit
└── NOTICE                   # Copyright, licensing summary, and attribution notice
```

---

## Disclaimer

This software is provided strictly for **local paper trading, quantitative strategy research, and educational purposes**:

- It does **not** connect to any live brokerage, trading terminal, or real-money account.
- Historical backtests and simulated executions cannot fully replicate real order-book depth, queue priority, slippage, or extreme liquidity shocks. Past simulated performance does not guarantee future results.
- You are solely responsible for any real-world financial decisions you make independently of this tool.

---

## License

This project is licensed under the **GNU General Public License v3.0 (GPL-3.0)** — see [LICENSE](LICENSE) for the full terms and [NOTICE](NOTICE) for copyright and attribution details.

[`LICENSE-APACHE`](LICENSE-APACHE) is retained verbatim as a historical notice for portions originally committed under the Apache License 2.0 in the initial commit of this repository; combined distributions and all subsequent code are governed by GNU GPL v3.0.
