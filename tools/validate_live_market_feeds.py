"""Read-only shadow scan: no dashboard, broker, orders or strategy-state writes."""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pa_rule_engine.config import load_config
from pa_rule_engine.market import MarketWideScanner
from pa_rule_engine.market_feeds import ResilientKlineProvider, ResilientUniverseProvider
from pa_rule_engine.service import AnalysisService


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--all-boards", action="store_true")
    parser.add_argument("--output", default="reports/data_feed_validation_2026-09-30.json")
    args = parser.parse_args()
    config = load_config("config.json")
    provider = ResilientKlineProvider()
    universe = ResilientUniverseProvider(cache_path="cache/a_share_universe_multisource_v1.json")
    service = AnalysisService(config, provider=provider)
    scanner = MarketWideScanner(config, service, universe)
    index = provider.fetch("sh.000510", "1d", bars=1000, adjust="none")
    print(f"A500: {index.source}, {len(index.bars)} bars, {index.bars[-1].time}", flush=True)
    result = scanner.scan(max_symbols=args.limit, workers=6,
                          include_chinext=args.all_boards, include_star_market=args.all_boards,
                          progress=True)
    latest = index.bars[-1].time.date()
    same_day = sum(bool(f.bars) and f.bars[-1].time.date() == latest for f in scanner.last_fetches.values())
    payload = {"validated_at":datetime.now().isoformat(timespec="seconds"),
               "mode":"shadow_scan_no_broker", "all_boards":args.all_boards,
               "index_source": index.source, "index_bars":len(index.bars),
               "closed_day":str(latest), "same_day":same_day,
               "same_day_coverage": same_day/max(1,result.universe_size),
               "sources":dict(Counter(f.source for f in scanner.last_fetches.values())),
               "feed_status":provider.status(),
               "scan":result.to_dict()}
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k:v for k,v in payload.items() if k != "scan"}, ensure_ascii=False), flush=True)
    print(f"Shadow scan: {result.analyzed}/{result.universe_size}; errors={result.error_count}; report={output}", flush=True)
    return 0 if payload["same_day_coverage"] >= .95 else 2


if __name__ == "__main__":
    raise SystemExit(main())
