from __future__ import annotations

import json
import multiprocessing as mp
import sys
from datetime import date
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
DEPS = ROOT / ".deps"
if str(DEPS) not in sys.path:
    sys.path.insert(0, str(DEPS))

OUTPUT = ROOT / "cache" / "research" / "baostock_industry_quarterly_2017_2026.json"


def quarter_dates() -> list[str]:
    output = ["2017-12-31"]
    for year in range(2018, 2027):
        for month, day in ((3, 31), (6, 30), (9, 30), (12, 31)):
            current = date(year, month, day)
            if current <= date(2026, 8, 7):
                output.append(current.isoformat())
    return output


def fetch_one(requested: str) -> dict[str, Any]:
    import baostock as bs

    login = bs.login()
    if login.error_code != "0":
        return {"requested_date": requested, "error": login.error_msg, "rows": {}}
    try:
        result = bs.query_stock_industry(date=requested)
        rows: dict[str, dict[str, str]] = {}
        update_dates = set()
        while result.error_code == "0" and result.next():
            row = result.get_row_data()
            if len(row) < 5 or not row[3]:
                continue
            code = str(row[1]).split(".")[-1]
            rows[code] = {
                "name": str(row[2]),
                "industry": str(row[3]),
                "classification": str(row[4]),
            }
            update_dates.add(str(row[0]))
        return {
            "requested_date": requested,
            "update_dates": sorted(update_dates),
            "error_code": result.error_code,
            "error": result.error_msg,
            "rows": rows,
        }
    finally:
        bs.logout()


def main() -> int:
    requested = quarter_dates()
    existing: dict[str, Any] = {}
    if OUTPUT.exists():
        existing = json.loads(OUTPUT.read_text(encoding="utf-8")).get("snapshots") or {}
    missing = [
        item
        for item in requested
        if item not in existing
        or existing[item].get("error_code") != "0"
        or existing[item].get("error") != "success"
        or len(existing[item].get("rows") or {}) < 3_000
    ]
    if missing:
        # BaoStock's anonymous session is global enough that concurrent logins
        # can log each other out mid-pagination.  It also occasionally leaves a
        # reused process in a stale socket state, so each serial query gets a
        # fresh child process and that process exits immediately afterwards.
        context = mp.get_context("spawn")
        with context.Pool(processes=1, maxtasksperchild=1) as pool:
            iterator = pool.imap(fetch_one, missing, chunksize=1)
            for number, result in enumerate(iterator, 1):
                existing[result["requested_date"]] = result
                partial = {
                "source": "BaoStock query_stock_industry(date=quarter_end)",
                "classification": "CSRC industry classification",
                "requested_dates": requested,
                "snapshots": {key: existing[key] for key in sorted(existing) if key in requested},
            }
                OUTPUT.parent.mkdir(parents=True, exist_ok=True)
                OUTPUT.write_text(json.dumps(partial, ensure_ascii=False), encoding="utf-8")
                print(
                    f"[{number}/{len(missing)}] {result['requested_date']} "
                    f"rows={len(result.get('rows') or {})} error={result.get('error')}",
                    flush=True,
                )
    payload = {
        "source": "BaoStock query_stock_industry(date=quarter_end)",
        "classification": "CSRC industry classification",
        "requested_dates": requested,
        "snapshots": {key: existing[key] for key in sorted(existing) if key in requested},
    }
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    print(OUTPUT)
    return 0


if __name__ == "__main__":
    mp.freeze_support()
    raise SystemExit(main())
