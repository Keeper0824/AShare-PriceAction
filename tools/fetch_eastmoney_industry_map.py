from __future__ import annotations

import argparse
import json
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import requests


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "cache" / "research_industry_map_eastmoney_2026-08-20.json"
HOSTS = (
    "https://82.push2.eastmoney.com/api/qt/clist/get",
    "https://push2.eastmoney.com/api/qt/clist/get",
)


def _request_page(page: int, page_size: int, timeout: float) -> dict[str, Any]:
    params = {
        "pn": page,
        "pz": page_size,
        "po": 1,
        "np": 1,
        "fltt": 2,
        "invt": 2,
        "fid": "f3",
        "fs": "m:1+t:2,m:0+t:6",
        "fields": "f12,f14,f100",
    }
    error: Exception | None = None
    for attempt in range(6):
        for host in HOSTS:
            try:
                response = requests.get(
                    host,
                    params=params,
                    headers={"User-Agent": "Mozilla/5.0"},
                    timeout=timeout,
                )
                response.raise_for_status()
                return dict(response.json().get("data") or {})
            except Exception as exc:  # noqa: BLE001
                error = exc
        time.sleep(min(3.0, 0.4 * (attempt + 1)))
    raise RuntimeError(f"东方财富行业页{page}读取失败：{error}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="保存当前东方财富行业映射（研究代理）")
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--page-size", type=int, default=100)
    parser.add_argument("--timeout", type=float, default=20.0)
    args = parser.parse_args(argv)

    rows: dict[str, dict[str, str]] = {}
    page = 1
    total = None
    while total is None or len(rows) < total:
        data = _request_page(page, max(20, min(200, args.page_size)), args.timeout)
        total = int(data.get("total") or 0)
        diff = data.get("diff") or []
        if not diff:
            break
        for item in diff:
            symbol = str(item.get("f12") or "")
            if not symbol:
                continue
            rows[symbol] = {
                "name": str(item.get("f14") or symbol),
                "industry": str(item.get("f100") or "未分类"),
            }
        print(f"行业映射 {len(rows)}/{total}", flush=True)
        page += 1
        time.sleep(0.05)

    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "source": "EastMoney current industry field f100",
        "point_in_time": False,
        "warning": "这是2026-08-20附近的当前行业标签；用于历史回测仅是代理，会产生行业重分类前视偏差，不可直接作为上线依据。",
        "symbols": len(rows),
        "rows": rows,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    temporary = args.output.with_suffix(args.output.suffix + ".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    temporary.replace(args.output)
    print(json.dumps({key: value for key, value in payload.items() if key != "rows"}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
