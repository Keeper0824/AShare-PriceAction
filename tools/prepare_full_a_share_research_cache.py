from __future__ import annotations

import argparse
import json
import os
import shutil
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]


def _link_or_copy(source: Path, target: Path) -> str:
    if target.exists():
        return "exists"
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(source, target)
        return "linked"
    except OSError:
        shutil.copy2(source, target)
        return "copied"


def _load_universe(path: Path) -> list[dict[str, Any]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    rows = list(raw.get("items") or [])
    found: dict[str, dict[str, Any]] = {}
    for row in rows:
        symbol = str(row.get("symbol") or "")
        name = str(row.get("name") or symbol).strip()
        upper_name = name.upper().replace(" ", "")
        no_quote = all(float(row.get(key) or 0) <= 0 for key in ("price", "volume", "amount"))
        no_identity = all(
            float(row.get(key) or 0) <= 0 for key in ("market_cap", "float_market_cap")
        )
        if (
            "ST" not in upper_name
            and "退" not in name
            and not upper_name.startswith(("N", "C"))
            and not (no_quote and no_identity)
            and symbol.startswith(
            ("000", "001", "002", "003", "300", "301", "600", "601", "603", "605", "688", "689")
            )
        ):
            found[symbol] = row
    if not found:
        raise RuntimeError("全A股名单为空")
    return [found[key] for key in sorted(found)]


def main() -> int:
    parser = argparse.ArgumentParser(description="准备主板+创业板+科创板研究缓存目录")
    parser.add_argument(
        "--universe", type=Path, default=ROOT / "cache" / "a_share_universe.json"
    )
    parser.add_argument(
        "--restore", type=Path, default=ROOT / "cache" / "backtest_restore_tmp"
    )
    parser.add_argument(
        "--output", type=Path, default=ROOT / "cache" / "full_a_share_backtest"
    )
    parser.add_argument("--exclude-symbol", action="append", default=[])
    args = parser.parse_args()

    excluded = {str(item) for item in args.exclude_symbol}
    rows = [
        row for row in _load_universe(args.universe) if str(row["symbol"]) not in excluded
    ]
    seed_dir = args.output / "universe_seed"
    daily_dir = args.output / "walkforward_2012_2026_qfq"
    factor_dir = args.output / "historical_factors_2012_2026_weekly_em"
    seed_dir.mkdir(parents=True, exist_ok=True)
    daily_dir.mkdir(parents=True, exist_ok=True)
    factor_dir.mkdir(parents=True, exist_ok=True)

    old_daily = args.restore / "cache" / "walkforward_2012_2026_qfq"
    old_factors = (
        args.restore / "cache" / "historical_factors_2012_2026_weekly_em"
    )
    counters = {
        "symbols": len(rows),
        "main": 0,
        "chinext": 0,
        "star": 0,
        "daily_reused": 0,
        "factor_reused": 0,
        "excluded_no_history": sorted(excluded),
    }
    selected = {str(row["symbol"]) for row in rows}
    for directory, suffix in (
        (seed_dir, ".json"),
        (daily_dir, ".json"),
        (factor_dir, ".json.gz"),
    ):
        for existing in directory.glob(f"*{suffix}"):
            if existing.name == "manifest.json":
                continue
            symbol = existing.name[: -len(suffix)]
            if symbol not in selected:
                existing.unlink()
    for row in rows:
        symbol = str(row["symbol"])
        board = (
            "chinext"
            if symbol.startswith(("300", "301"))
            else "star"
            if symbol.startswith(("688", "689"))
            else "main"
        )
        counters[board] += 1
        seed = {
            "symbol": symbol,
            "name": str(row.get("name") or symbol),
            "board": board,
        }
        (seed_dir / f"{symbol}.json").write_text(
            json.dumps(seed, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
        source_daily = old_daily / f"{symbol}.json"
        if source_daily.exists():
            _link_or_copy(source_daily, daily_dir / source_daily.name)
            counters["daily_reused"] += 1
        source_factor = old_factors / f"{symbol}.json.gz"
        if source_factor.exists():
            _link_or_copy(source_factor, factor_dir / source_factor.name)
            counters["factor_reused"] += 1

    (args.output / "prepare_manifest.json").write_text(
        json.dumps(counters, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(counters, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
