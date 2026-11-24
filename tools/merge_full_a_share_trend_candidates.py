from __future__ import annotations

import argparse
import json
from pathlib import Path


def rank_key(item: dict) -> tuple[float, float, float, float]:
    """Frozen cross-board ranking used by the original scanner."""
    return (
        int(item.get("raw_trade_score") or item.get("score") or 0),
        float(item.get("amount") or 0),
        float(item.get("reward_r1") or 0),
        -abs(float(item.get("pct_change") or 0)),
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--main", type=Path, required=True)
    parser.add_argument("--incremental", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    main = json.loads(args.main.read_text(encoding="utf-8"))
    extra = json.loads(args.incremental.read_text(encoding="utf-8"))
    main_days = {str(row["trade_date"]): row for row in main["daily_predictions"]}
    extra_days = {str(row["trade_date"]): row for row in extra["daily_predictions"]}
    if not set(extra_days).issubset(main_days):
        raise AssertionError("创业板/科创板候选包含主板基准日历之外的交易日")

    output = []
    audit = {
        "main_signals": 0,
        "incremental_signals": 0,
        "merged_signals": 0,
        "incremental_missing_calendar_days": 0,
    }
    for trading_date in sorted(main_days):
        left = main_days[trading_date]
        right = extra_days.get(trading_date)
        if right is not None and str(left["information_cutoff"]) != str(right["information_cutoff"]):
            raise AssertionError(f"{trading_date} 的信息截止日不一致")
        left_signals = list(left.get("signals") or [])
        right_signals = list(right.get("signals") or []) if right is not None else []
        if right is None:
            audit["incremental_missing_calendar_days"] += 1
        merged = sorted([*left_signals, *right_signals], key=rank_key, reverse=True)
        audit["main_signals"] += len(left_signals)
        audit["incremental_signals"] += len(right_signals)
        audit["merged_signals"] += len(merged)
        output.append(
            {
                **left,
                "analyzed": int(left.get("analyzed") or 0)
                + int(right.get("analyzed") or 0) if right is not None else int(left.get("analyzed") or 0),
                "eligible": len(merged),
                "orders_created": 0,
                "signals": merged,
            }
        )

    payload = {
        "purpose": "full_eligible_main_chinext_star_stream_frozen_rules",
        "period": {"start": output[0]["trade_date"], "end": output[-1]["trade_date"]},
        "daily_predictions": output,
        "merge_audit": audit,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8"
    )
    print(json.dumps(audit, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
