"""CLI for daily post-close 3-way reconciliation of live paper-trading recordings.

Usage:
    python tools/reconcile_live_day.py --date 2026-12-15
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pa_rule_engine.live_audit import reconcile_live_day


def main() -> int:
    parser = argparse.ArgumentParser(description="PA Rule Engine 每日模拟盘三口径自动对账")
    parser.add_argument("--date", default=date.today().isoformat(), help="交易日期 YYYY-MM-DD")
    parser.add_argument(
        "--audit-dir",
        default=str(ROOT / "data" / "live_audit"),
        help="录制目录（默认 data/live_audit）",
    )
    parser.add_argument(
        "--live-db",
        default=str(ROOT / "data" / "paper_trading.db"),
        help="线上模拟盘 SQLite 路径（只读）",
    )
    parser.add_argument("--extra-bps", type=float, default=5.0, help="压力回放额外股票滑点(bp)")
    parser.add_argument("--lag-seconds", type=float, default=10.0, help="压力回放行情延迟(秒)")
    parser.add_argument("--drop-every", type=int, default=20, help="压力回放每N条丢弃1条报价")
    parser.add_argument(
        "--no-external-minutes",
        action="store_true",
        help="禁用独立外部1分钟K线拉取，仅用录制轮询降采样",
    )
    args = parser.parse_args()

    result = reconcile_live_day(
        args.date,
        audit_dir=args.audit_dir,
        live_db_path=args.live_db,
        stress_extra_bps=args.extra_bps,
        stress_lag_seconds=args.lag_seconds,
        stress_drop_every_n=args.drop_every,
        fetch_external_minutes=not args.no_external_minutes,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
