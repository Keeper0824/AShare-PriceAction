from __future__ import annotations

import sys
from collections import Counter
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
RESTORE = ROOT / "cache" / "backtest_restore_tmp"
for item in (ROOT, ROOT / "tools", RESTORE):
    if str(item) not in sys.path:
        sys.path.insert(0, str(item))

from audit_dynamic_router_transaction_replay import _prepared_events  # noqa: E402
from backtest_total_trend_exit_2018_2026 import load_inputs  # noqa: E402


def main() -> int:
    _market, dates, sources, _weights = load_inputs()
    events = _prepared_events(sources, dates)
    for strategy, source in sources.items():
        predictions = source.get("daily_predictions") or ()
        signals = [signal for row in predictions for signal in (row.get("signals") or ())]
        raw = [
            float(signal.get("raw_trade_score"))
            for signal in signals
            if signal.get("raw_trade_score") is not None
        ]
        scores = [float(signal.get("score") or 0) for signal in signals]
        print(
            strategy,
            "keys=", sorted(source),
            "days=", len(predictions),
            "signals=", len(signals),
            "raw=", len(raw),
            "raw_range=", (min(raw), max(raw)) if raw else None,
            "score_range=", (min(scores), max(scores)) if scores else None,
        )
        buckets = Counter(int(value // 5 * 5) for value in raw)
        print("raw_buckets=", sorted(buckets.items()))
        if signals:
            print("sample_keys=", sorted(signals[0]))
    buys = [
        event
        for rows in events.values()
        for event in rows
        if str(event.get("side")) == "BUY"
    ]
    print("buy_events", len(buys), "sample", buys[:2])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
