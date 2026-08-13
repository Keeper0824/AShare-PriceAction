from __future__ import annotations

import argparse
import json
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pa_rule_engine.data import EastMoneyProvider


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--meta",
        default=r"..\A股本地量化预测模型\data\raw\stock_meta.parquet",
    )
    parser.add_argument(
        "--output", default=str(ROOT / "cache" / "research_2026_mainboard")
    )
    parser.add_argument("--workers", type=int, default=12)
    parser.add_argument("--bars", type=int, default=220)
    args = parser.parse_args()

    meta = pd.read_parquet(args.meta)
    meta["code"] = meta["code"].astype(str).str.zfill(6)
    codes = sorted(
        code
        for code, is_st in zip(meta["code"], meta["is_st"], strict=False)
        if not bool(is_st) and _is_main_board(code)
    )
    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=True)
    failures: list[tuple[str, str]] = []
    provider = EastMoneyProvider(timeout=12, attempts=3)

    def fetch(code: str) -> tuple[str, int, str]:
        target = output / f"{code}.parquet"
        result = provider.fetch(code, "1d", bars=args.bars, adjust="qfq", closed_only=True)
        frame = pd.DataFrame(
            [
                {
                    "date": bar.time,
                    "code": code,
                    "open": bar.open,
                    "close": bar.close,
                    "high": bar.high,
                    "low": bar.low,
                    "volume": bar.volume,
                    "amount": bar.amount,
                    "turnover": bar.turnover_rate,
                }
                for bar in result.bars
            ]
        )
        frame.to_parquet(target, index=False)
        return code, len(frame), frame.iloc[-1]["date"].isoformat()

    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = {pool.submit(fetch, code): code for code in codes}
        completed = 0
        latest = ""
        for future in as_completed(futures):
            code = futures[future]
            try:
                _, _, stamp = future.result()
                latest = max(latest, stamp)
            except Exception as exc:  # noqa: BLE001
                failures.append((code, str(exc)))
            completed += 1
            if completed % 100 == 0 or completed == len(codes):
                print(
                    f"downloaded={completed - len(failures)}/{completed}/{len(codes)} "
                    f"failed={len(failures)} latest={latest}",
                    flush=True,
                )
    manifest = {
        "requested": len(codes),
        "success": len(codes) - len(failures),
        "failed": failures,
        "latest": latest,
    }
    (output / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps({**manifest, "failed": failures[:20]}, ensure_ascii=False, indent=2))


def _is_main_board(code: str) -> bool:
    return code.startswith(("000", "001", "002", "003", "600", "601", "603", "605"))


if __name__ == "__main__":
    main()
