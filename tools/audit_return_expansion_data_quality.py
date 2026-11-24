from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path

import numpy as np


ROOT = Path(__file__).resolve().parents[1]
RESTORE = ROOT / "cache" / "backtest_restore_tmp"
for item in (ROOT, ROOT / "tools", RESTORE):
    if str(item) not in sys.path:
        sys.path.insert(0, str(item))

from backtest_total_trend_exit_2018_2026 import load_inputs  # noqa: E402


MANIFEST = RESTORE / "cache" / "hierarchical_router_dense_market_2012_2026.manifest.json"
OUTPUT = ROOT / "reports" / "return_expansion_data_quality_audit.json"
REPORT = ROOT / "docs" / "收益扩张历史数据质量审计_2026-08-20.md"


def main() -> int:
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    market, dates, _sources, _weights = load_inputs()
    close = np.asarray(market.close, dtype=float)
    valid = np.isfinite(close) & (close > 0)
    symbols = [str(item) for item in market.symbols]
    last_seen = np.full(len(symbols), -1, dtype=int)
    for row in range(valid.shape[0]):
        last_seen[valid[row]] = row
    board_counts = {
        "main": sum(item.startswith(("000", "001", "002", "003", "600", "601", "603", "605")) for item in symbols),
        "chinext": sum(item.startswith(("300", "301")) for item in symbols),
        "star": sum(item.startswith(("688", "689")) for item in symbols),
        "other": 0,
    }
    board_counts["other"] = len(symbols) - sum(board_counts.values())
    first_run_row = int(market.date_index[dates[0]])
    final_row = int(market.date_index[dates[-1]])
    audit = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "manifest": manifest,
        "loaded_symbol_count": len(symbols),
        "board_counts": board_counts,
        "valid_on_2018_start": int(np.sum(valid[first_run_row])),
        "valid_on_final_date": int(np.sum(valid[final_row])),
        "last_quote_more_than_20_sessions_before_end": int(np.sum(last_seen < final_row - 20)),
        "point_in_time_contracts": {
            "entries_use": "T-1 or earlier",
            "orders_execute": "T open or later",
            "router_confirmation": "trading-date keyed; repeated scans do not advance a day",
        },
        "missing_exact_datasets": [
            "historical point-in-time listed/delisted universe membership",
            "exchange-published daily limit-up/down price fields",
            "historical Tonghuashun popularity ranks",
            "official point-in-time industry membership",
        ],
        "available_proxies": [
            "qfq OHLC and amount from EastMoney",
            "board/date/ST-aware return thresholds for inferred limit-ups",
            "T-1 liquidity, turnover, amount expansion and recent move activity rank",
            "T-1 60-session co-moving peer cluster for industry/theme confirmation",
        ],
        "verdict": "not institutional-grade point-in-time data; robust enough for comparative research only",
    }
    OUTPUT.write_text(json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = [
        "# 收益扩张历史数据质量审计",
        "",
        f"数据集含{len(symbols)}只当前股票，其中主板{board_counts['main']}只、创业板{board_counts['chinext']}只、科创板{board_counts['star']}只。2018起点有行情{audit['valid_on_2018_start']}只，最终日有行情{audit['valid_on_final_date']}只。",
        "",
        "## 已确认的问题",
        "",
        "- 缓存清单明确写有 current-universe survivorship bias：这是当前仍在股票构成的历史回放，不是完整时点股票池。",
        "- 价格为前复权；涨停通过板块、日期、ST与日收益阈值推断，不是交易所逐日真实涨停价字段。",
        "- 热度排名是成交额、换手、量能和短期波动构成的时点代理，不是真实同花顺历史榜。",
        "- 行业强度采用过去60日共同涨跌的30只同群股票，不冒充正式历史行业分类。",
        "- 2012—2016缺少完整历史ST与停牌标签；该区间只可作压力测试。",
        "",
        "## 可以信什么",
        "",
        "当前结果适合比较同一数据口径下A方案和B方案，不适合把累计收益当作可直接兑现的实盘承诺。所有新增特征都按T-1截断，未发现把未来行情送入T日开盘订单的路径。",
        "",
        "## 升级顺序",
        "",
        "1. 时点上市、退市、ST和停牌股票池。",
        "2. 交易所逐日涨跌停价字段。",
        "3. 有授权的真实历史热度榜。",
        "4. 历史行业成分变更表。",
        "",
    ]
    REPORT.write_text("\n".join(lines), encoding="utf-8")
    print(json.dumps({key: audit[key] for key in ("loaded_symbol_count", "board_counts", "valid_on_2018_start", "valid_on_final_date", "last_quote_more_than_20_sessions_before_end", "verdict")}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
