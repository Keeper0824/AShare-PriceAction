from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
RESTORE = ROOT / "cache" / "backtest_restore_tmp"
for item in (ROOT, RESTORE):
    if str(item) not in sys.path:
        sys.path.insert(0, str(item))

from validate_score_order_oos import _generate_candidates  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--daily-dir", type=Path, required=True)
    parser.add_argument("--a500", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--start", type=date.fromisoformat, default=date(2013, 1, 1))
    parser.add_argument("--end", type=date.fromisoformat, default=date(2026, 8, 7))
    parser.add_argument("--initial-cash", type=float, default=500_000.0)
    args = parser.parse_args()
    os.chdir(RESTORE)
    raw = json.loads(args.a500.read_text(encoding="utf-8"))
    dates = [
        str(row[0])[:10]
        for row in raw.get("bars") or []
        if args.start <= date.fromisoformat(str(row[0])[:10]) <= args.end
    ]
    reference = {
        "equity_curve": [
            {"date": value, "equity": args.initial_cash} for value in dates
        ]
    }
    result, _config, _histories, _dates = _generate_candidates(
        reference,
        daily_cache_dir=args.daily_dir,
        market_cache_file=str(args.a500),
        initial_cash=args.initial_cash,
    )
    result["period"] = {"start": dates[0], "end": dates[-1]}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    temp = args.output.with_suffix(args.output.suffix + ".tmp")
    temp.write_text(
        json.dumps(result, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    temp.replace(args.output)
    print(
        json.dumps(
            {
                "days": len(result.get("daily_predictions") or []),
                "signals": sum(
                    len(row.get("signals") or [])
                    for row in result.get("daily_predictions") or []
                ),
                "output": str(args.output),
            },
            ensure_ascii=False,
            indent=2,
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
