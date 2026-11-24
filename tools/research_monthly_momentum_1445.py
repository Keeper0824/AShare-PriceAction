"""Monthly extreme momentum, one/two names, 14:45-only execution research.

New point-in-time candidate generation; not the archived strategy-trade replay.
Completed calendar-month bars build momentum; raw daily bars support execution.
Raw fifteen-minute bars distinguish the completed 14:45 signal from its next bar.
Never import or mutate the application, broker database, or config.
"""
from __future__ import annotations

import argparse
import bisect
import calendar
import gzip
import json
import math
import os
import socket
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass, asdict, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / "cache/research_monthly_momentum_1445"
OUTPUT = ROOT / "reports/monthly_momentum_1445_20260912.json"
PLAN = CACHE / "plan.json"
DAILY_FIELDS = "date,code,open,high,low,close,preclose,volume,amount,pctChg,tradestatus,isST"
MINUTE_FIELDS = "date,time,code,open,high,low,close,volume,amount"
MONTH_FIELDS = "date,code,close,amount,volume,pctChg"
_BS = None


def dump_gzip(path: Path, value: Any):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".part")
    with gzip.open(temp, "wt", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, separators=(",", ":"))
    temp.replace(path)


def load_gzip(path):
    with gzip.open(path, "rt", encoding="utf-8") as stream:
        return json.load(stream)


def init_worker():
    global _BS
    socket.setdefaulttimeout(15)
    import baostock as bs
    result = bs.login()
    if str(result.error_code) != "0":
        raise RuntimeError(f"BaoStock login: {result.error_code} {result.error_msg}")
    _BS = bs


def qualified(symbol):
    return ("sh." if symbol.startswith("6") else "sz.") + symbol


def rows_match_request(rows, kind, symbol, start, end):
    index = 2 if kind == "minute" else 1
    return all(len(row) > index and row[index] == qualified(symbol)
               and start <= row[0] <= end for row in rows)


def download(task):
    kind, symbol, start, end = task
    tag = f"{symbol}_{start}_{end}_{kind}"
    path = CACHE / kind / (tag + ".json.gz")
    if path.exists():
        cached = load_gzip(path)
        if cached.get("rows") and rows_match_request(cached["rows"], kind, symbol, start, end):
            return {"tag": tag, "path": str(path), "rows": len(cached["rows"]), "cached": True}
    for attempt in range(2):
        try:
            result = _BS.query_history_k_data_plus(
                qualified(symbol), {"daily": DAILY_FIELDS, "minute": MINUTE_FIELDS,
                                    "monthly": MONTH_FIELDS}[kind],
                start_date=start, end_date=end, frequency={"daily": "d", "minute": "15", "monthly": "m"}[kind],
                adjustflag="1" if kind == "monthly" else "3")
            rows = []
            while str(result.error_code) == "0" and result.next():
                rows.append(result.get_row_data())
            if str(result.error_code) != "0":
                raise RuntimeError(f"{result.error_code} {result.error_msg}")
            if not rows_match_request(rows, kind, symbol, start, end):
                raise RuntimeError("Returned rows do not match requested stock/date window")
            payload = {"symbol": symbol, "start": start, "end": end, "kind": kind,
                       "source": "BaoStock", "adjust": "hfq" if kind == "monthly" else "none", "fields": result.fields,
                       "frequency": {"daily": "d", "monthly": "m", "minute": "15"}[kind],
                       "fetched_at": datetime.now().isoformat(), "rows": rows}
            dump_gzip(path, payload)
            time.sleep(.06)
            return {"tag": tag, "path": str(path), "rows": len(rows), "cached": False}
        except Exception as exc:
            if attempt == 1:
                return {"tag": tag, "error": f"{type(exc).__name__}: {exc}"}
            time.sleep(.5)
            init_worker()  # A timeout may leave a partial response on the socket.


def batch_download(tasks, workers=3):
    output = []
    if not tasks:
        return output
    with ProcessPoolExecutor(max_workers=workers, initializer=init_worker) as pool:
        futures = {pool.submit(download, task): task for task in tasks}
        for future in as_completed(futures):
            try:
                output.append(future.result())
            except Exception as exc:
                output.append({"task": futures[future], "error": str(exc)})
            if len(output) % 100 == 0 or len(output) == len(tasks):
                print(json.dumps({"downloaded": len(output), "total": len(tasks),
                                  "errors": sum("error" in r for r in output)}), flush=True)
    return output


def universe():
    """Fixed observed main-board seed, explicitly not a survivorship-free pool."""
    rows = []
    for path in sorted((ROOT / "cache/full_a_share_backtest/universe_seed").glob("*.json")):
        symbol = path.stem
        if not symbol.startswith(("000", "001", "002", "003", "600", "601", "603", "605")):
            continue
        data = json.loads(path.read_text(encoding="utf-8"))
        rows.append({"symbol": symbol, "name": data.get("name", symbol)})
    return rows


@dataclass(frozen=True)
class Daily:
    day: str
    open: float
    high: float
    low: float
    close: float
    preclose: float
    volume: float
    amount: float
    change: float
    trading: bool
    st: bool


def read_daily(start="2019-01-01", end="2026-09-11"):
    data = {}
    errors = []
    for row in universe():
        symbol = row["symbol"]
        path = CACHE / "daily" / f"{symbol}_{start}_{end}_daily.json.gz"
        if not path.exists():
            errors.append(symbol)
            continue
        payload = load_gzip(path)
        parsed = []
        for values in payload["rows"]:
            try:
                parsed.append(Daily(values[0], *[float(values[i]) for i in range(2, 10)],
                                    values[10] == "1", values[11] == "1"))
            except (ValueError, IndexError):
                continue
        if parsed:
            data[symbol] = parsed
    return data, errors


def build_plan(daily, start, end):
    """21-session price momentum, using no future close/amount/ST metadata."""
    dates = sorted({r.day for bars in daily.values() for r in bars if r.trading and start <= r.day <= end})
    monthly_days = {}
    for d in dates:
        monthly_days.setdefault(d[:7], d)
    day_index = {d: i for i, d in enumerate(dates)}
    month_candidates = {d: [] for d in monthly_days.values()}
    breadth = {d: {"n30": 0, "n50": 0, "eligible": 0} for d in dates}
    excluded_bad_change = 0
    for symbol, bars in daily.items():
        # Bars include a full year of warm-up; new listings need >=60 observations.
        changes = np.array([r.change / 100 for r in bars])
        amounts = np.array([r.amount for r in bars])
        valid = np.array([r.trading and math.isfinite(r.change) and r.change > -100 for r in bars])
        logs = np.log1p(np.where(valid, changes, 0.))
        logsum = np.concatenate(([0.], np.cumsum(logs)))
        amountsum = np.concatenate(([0.], np.cumsum(amounts)))
        validcount = np.concatenate(([0], np.cumsum(valid)))
        for i in range(60, len(bars)):
            current = bars[i]
            if current.day not in day_index:
                continue
            if validcount[i]-validcount[i-21] != 21 or bars[i-1].close <= 0:
                excluded_bad_change += 1
                continue
            previous = bars[i-1]
            if previous.st or not previous.trading:
                continue
            ret = math.expm1(float(logsum[i]-logsum[i-21]))
            # Liquidity is a basic executable-universe requirement, not a fitted score.
            amount = float((amountsum[i]-amountsum[i-21])/21)
            breadth[current.day]["eligible"] += 1
            breadth[current.day]["n30"] += int(ret > .30)
            breadth[current.day]["n50"] += int(ret > .50)
            if current.day in month_candidates and amount >= 30_000_000:
                month_candidates[current.day].append((symbol, ret, amount, previous.day))
    months = {}
    for d, values in month_candidates.items():
        ordered = sorted(values, key=lambda r: (-r[1], r[0]))
        if monthly_days[d[:7]] == d:
            months[d[:7]] = {
                "first_day": d, "asof": max((r[3] for r in ordered), default=None),
                "candidates": {str(threshold): [{"symbol": r[0], "momentum_pct": r[1]*100,
                                                "prior_mean_amount": r[2]} for r in ordered
                                               if r[1] > threshold/100][:10]
                               for threshold in (30, 50)},
                **breadth[d]}
    return {"dates": dates, "months": months, "breadth": breadth,
            "excluded_bad_change_or_nontrading_windows": excluded_bad_change,
            "scope": "main_board", "thresholds": [30, 50], "lookback": 21,
            "monthly_pool_top_n": 10, "minimum_prior_mean_amount": 30000000,
            "selection": "monthly fixed; known raw daily pctChg compounded through T-1",
            "data_start": start, "data_end": end}


def minute_tasks(plan):
    pairs = set()
    months = list(plan["months"])
    for idx, (month, spec) in enumerate(plan["months"].items()):
        symbols = {r["symbol"] for values in spec["candidates"].values() for r in values}
        # Include following month for positions retained through the next rotation.
        for m in months[idx:idx+2]:
            year, mo = map(int, m.split("-"))
            end = min(date(year, mo, calendar.monthrange(year, mo)[1]).isoformat(), plan["data_end"])
            for symbol in symbols:
                pairs.add(("minute", symbol, m+"-01", end))
    return sorted(pairs)


def month_based_plan(start, end):
    init_worker()
    calendar_path = CACHE / f"calendar_{start}_{end}.json"
    if calendar_path.exists():
        dates = json.loads(calendar_path.read_text(encoding="utf-8"))
    else:
        result = _BS.query_trade_dates(start_date=start, end_date=end)
        dates = []
        while str(result.error_code) == "0" and result.next():
            row = result.get_row_data()
            if row[1] == "1":
                dates.append(row[0])
        if str(result.error_code) != "0" or not dates:
            raise RuntimeError("Trading calendar unavailable")
        calendar_path.write_text(json.dumps(dates), encoding="utf-8")
    first = {}
    for d in dates:
        first.setdefault(d[:7], d)
    monthly = {}
    missing = []
    for r in universe():
        path = CACHE / "monthly" / f"{r['symbol']}_2019-01-01_{end}_monthly.json.gz"
        if not path.exists():
            missing.append(r["symbol"])
            continue
        bars = load_gzip(path)["rows"]
        if not rows_match_request(bars, "monthly", r["symbol"], "2019-01-01", end):
            raise ValueError(f"Mismatched monthly response: {path}")
        monthly[r["symbol"]] = bars
    months = {}
    for month, day in first.items():
        candidates, all_returns = [], []
        prior_month = (date.fromisoformat(month+"-01") - timedelta(days=1)).strftime("%Y-%m")
        for symbol, bars in monthly.items():
            known = [r for r in bars if r[0] < day]
            if len(known) < 3 or known[-1][0][:7] != prior_month:
                continue
            try:
                ret = float(known[-1][5])
                amount = float(known[-1][3])
            except (ValueError, IndexError):
                continue
            if not math.isfinite(ret) or ret <= -100:
                continue
            all_returns.append(ret)
            if amount >= 630_000_000:  # 30m/day * nominal 21 sessions; fixed, not optimized
                candidates.append({"symbol": symbol, "momentum_pct": ret, "previous_month_amount": amount})
        candidates.sort(key=lambda r: (-r["momentum_pct"], r["symbol"]))
        months[month] = {"first_day": day, "asof_month": prior_month,
                         "n30": sum(r > 30 for r in all_returns), "n50": sum(r > 50 for r in all_returns),
                         "eligible": len(all_returns),
                         "candidates": {str(t): [r for r in candidates if r["momentum_pct"] > t][:10]
                                        for t in (30, 50)}}
    return {"dates": dates, "months": months,
            "breadth": {d: {k: months[d[:7]][k] for k in ("n30", "n50", "eligible")} for d in dates},
            "scope": "main_board", "thresholds": [30, 50], "lookback": "previous completed calendar month",
            "monthly_pool_top_n": 10, "minimum_previous_month_amount": 630000000,
            "selection": "monthly fixed rank; prior completed calendar month only; monthly risk budget",
            "data_start": start, "data_end": end, "monthly_missing_symbols": missing,
            "universe_symbols": len(monthly), "monthly_ret_source": "BaoStock hfq monthly pctChg"}


class MarketStore:
    def __init__(self, plan):
        from monthly_momentum_1445_engine import Snapshot
        self.snapshot_type = Snapshot
        self.plan = plan
        self.daily = {}
        self.daily_by_symbol = {}
        self.sorted_days = {}
        self.minutes = {}
        self.snapshots = {}
        self.attempted = set()
        self.actions = {}
        self.extra_downloads = []
        self.close_discrepancies = {}
        for path in (CACHE/"daily").glob("*.json.gz"):
            self.load_daily(path)
        for path in (CACHE/"minute").glob("*.json.gz"):
            self.load_minute(path)

    def load_daily(self, path):
        payload = load_gzip(path)
        symbol = payload["symbol"]
        if payload.get("adjust") != "none" or not rows_match_request(
                payload["rows"], "daily", symbol, payload["start"], payload["end"]):
            raise ValueError(f"Invalid raw daily response: {path}")
        for r in payload.get("rows", []):
            try:
                numbers = [float(r[i]) if r[i] else 0. for i in range(2, 10)]
                point = Daily(r[0], *numbers, r[10] == "1", r[11] == "1")
                self.daily[(symbol, r[0])] = point
                self.daily_by_symbol.setdefault(symbol, {})[r[0]] = point
            except (ValueError, IndexError):
                continue
        self.sorted_days.pop(symbol, None)

    def load_minute(self, path):
        payload = load_gzip(path)
        if payload.get("adjust") != "none" or payload.get("frequency", "15") != "15":
            raise ValueError(f"Expected raw 15-minute data: {path}")
        symbol = payload["symbol"]
        if not rows_match_request(payload["rows"], "minute", symbol, payload["start"], payload["end"]):
            raise ValueError(f"Invalid raw minute response: {path}")
        for r in payload.get("rows", []):
            try:
                stamp = str(r[1])
                hm = stamp[8:10]+":"+stamp[10:12]
                if hm[-2:] not in ("00", "15", "30", "45"):
                    raise ValueError("Wrong minute frequency")
                values = tuple(float(r[i]) if r[i] else 0. for i in range(3, 9))
                self.minutes[(symbol, r[0], hm)] = values
            except (ValueError, IndexError):
                continue

    def ensure_month(self, symbol, day):
        month = day[:7]
        if (symbol, month) in self.attempted:
            return
        self.attempted.add((symbol, month))
        year, mo = map(int, month.split("-"))
        end = min(date(year, mo, calendar.monthrange(year, mo)[1]).isoformat(), self.plan["data_end"])
        start = month+"-01"
        if _BS is None:
            init_worker()
        for task in (("daily", symbol, (date.fromisoformat(start)-timedelta(days=35)).isoformat(), end),
                     ("minute", symbol, start, end)):
            result = download(task)
            self.extra_downloads.append(result)
            if "path" in result:
                (self.load_daily if task[0] == "daily" else self.load_minute)(Path(result["path"]))

    def get(self, symbol, day):
        key = symbol, day
        if key in self.snapshots:
            return self.snapshots[key]
        if key not in self.daily or (symbol, day, "14:45") not in self.minutes:
            self.ensure_month(symbol, day)
        daily = self.daily.get(key)
        if daily is None:
            return None
        if symbol not in self.sorted_days:
            self.sorted_days[symbol] = sorted(self.daily_by_symbol.get(symbol, {}))
        known = self.sorted_days[symbol]
        offset = bisect.bisect_left(known, day)-1
        prior_raw = self.daily[(symbol, known[offset])].close if offset >= 0 else daily.preclose
        if not daily.trading or daily.volume <= 0:
            snapshot = self.snapshot_type(day, symbol, daily.preclose, 0., daily.preclose,
                                          daily.close, 0., False, daily.st, prior_raw)
            self.snapshots[key] = snapshot
            return snapshot
        signal = self.minutes.get((symbol, day, "14:45"))
        fill = self.minutes.get((symbol, day, "15:00"))
        if signal is None or fill is None or signal[3] <= 0 or fill[0] <= 0:
            return None
        if abs(fill[3]-daily.close) > max(.015, daily.close*.001):
            # Minute and official daily close can differ (auction coverage).
            # Audit this; never use a future closing discrepancy to veto a
            # perfectly available 14:45 signal and thereby alter selection.
            self.close_discrepancies[key] = {"symbol": symbol, "date": day,
                "minute_close": fill[3], "daily_close": daily.close,
                "difference_pct": (fill[3]/daily.close-1)*100 if daily.close else None}
        snapshot = self.snapshot_type(day, symbol, signal[3], fill[0], daily.preclose,
                                      daily.close, signal[4], True, daily.st, prior_raw)
        self.snapshots[key] = snapshot
        return snapshot

    def action(self, symbol, day):
        key = symbol, day[:4]
        if key not in self.actions:
            path = CACHE/"dividends"/f"{symbol}_{day[:4]}.json.gz"
            payload = load_gzip(path) if path.exists() else None
            if payload is None or str(payload.get("error_code")) != "0":
                if _BS is None:
                    init_worker()
                for attempt in range(2):
                    try:
                        result = _BS.query_dividend_data(qualified(symbol), year=day[:4], yearType="operate")
                        rows = []
                        while str(result.error_code) == "0" and result.next():
                            rows.append(dict(zip(result.fields, result.get_row_data())))
                        if str(result.error_code) != "0" or any(r["code"] != qualified(symbol) for r in rows):
                            raise RuntimeError("Invalid corporate-action response")
                        payload = {"rows": rows, "error_code": result.error_code}
                        dump_gzip(path, payload)
                        break
                    except Exception:
                        if attempt:
                            raise
                        init_worker()
            self.actions[key] = {r["dividOperateDate"]: r for r in payload.get("rows", [])}
        return self.actions[key].get(day)


def study_run(plan, store, case, capital, start=None, end=None, detail=False):
    from monthly_momentum_1445_engine import replay, metrics
    account = replay(plan, store, case, capital, start, end)
    realized = sum(t["realized_pnl"] for t in account.transactions if t["side"] == "SELL")
    unrealized = sum(h.qty*h.last_mark-h.cost for h in account.positions.values())
    ledger_error = account.total()-(capital+realized+unrealized)
    if abs(ledger_error) > .0001:
        raise AssertionError(f"Account wealth does not reconcile: {ledger_error}")
    wins = [t["realized_pnl"] for t in account.closed_trades if t["realized_pnl"] > 0]
    losses = [t["realized_pnl"] for t in account.closed_trades if t["realized_pnl"] < 0]
    entries = [t for t in account.transactions if t["kind"] == "monthly-pool positive-day entry"]
    repeat_entries = len(entries)-len({(t["symbol"], t["date"][:7]) for t in entries})
    row = {"case": asdict(case), "capital": capital, "start_requested": start,
           "end_requested": end, "metrics": metrics(account),
           "train": metrics(account, end="2025-09-30"),
           "validation": metrics(account, start="2025-10-01"),
           "focus": metrics(account, start="2024-10-10"),
           "year2026": metrics(account, start="2026-01-01"),
           "years": {str(y): metrics(account, f"{y}-01-01", f"{y}-12-31") for y in range(2020, 2027)},
           "blocks": account.blocks, "missing": account.missing,
           "corporate_events": account.corporate_events,
           "max_negative_check_streak": account.max_negative_streak,
           "valid_data": not account.missing and not plan.get("monthly_missing_symbols"),
           "reserve_transfers": len(account.transfers),
           "capital_doublings": sum(t["kind"] == "double_base" for t in account.transfers)}
    row["diagnostics"] = {"ledger_error": ledger_error, "realized_pnl": realized,
                          "unrealized_pnl": unrealized, "fees": sum(t["fee"] for t in account.transactions),
                          "winning_trades": len(wins), "losing_trades": len(losses),
                          "mean_win": sum(wins)/len(wins) if wins else 0.,
                          "mean_loss": sum(losses)/len(losses) if losses else 0.,
                          "entries": len(entries), "repeat_entries_same_stock_month": repeat_entries}
    if detail:
        path = ROOT/"reports/experiments/monthly_momentum_1445"/f"{case.name}_{int(capital)}_{start or 'full'}_{end or 'latest'}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"summary": row, "equity_curve": account.equity_curve,
                                    "transactions": account.transactions, "transfers": account.transfers,
                                    "closed_trades": account.closed_trades},
                                   ensure_ascii=False, indent=2), encoding="utf-8")
        row["detail_path"] = str(path.relative_to(ROOT))
    m = row["metrics"]
    print(json.dumps({"case": case.name, "capital": capital, "end": end, "return": round(m["total_return_pct"], 2),
                      "win": round(m["win_rate_pct"], 2), "dd": round(m["max_drawdown_pct"], 2),
                      "pf": m["profit_factor"], "sales": m["sell_batches"], "valid": row["valid_data"],
                      "missing": len(account.missing)}), flush=True)
    return row


def run_study(plan):
    from dataclasses import replace
    from monthly_momentum_1445_engine import Case, cases
    store = MarketStore(plan)
    declared = cases()
    payload = {"created_at": datetime.now().isoformat(), "rule_confirmation": "14:45 price < prior reference close -> sell same window",
               "plan": plan, "declared_cases": [asdict(c) for c in declared], "training": [], "validation": [], "stress": []}
    def checkpoint():
        OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    checkpoint()
    for case in declared:
        payload["training"].append(study_run(plan, store, case, 100000., end="2025-09-30"))
        checkpoint()
    ranked = sorted([r for r in payload["training"] if r["valid_data"]],
                    key=lambda r: (r["metrics"]["total_return_pct"], r["metrics"]["win_rate_pct"],
                                   -r["metrics"]["max_drawdown_pct"]), reverse=True)
    under12 = [r for r in ranked if r["metrics"]["max_drawdown_pct"] < 12]
    primary = Case("m50_n2_heat200_ladder")
    selected_names = {primary.name, "m50_n2_full_ladder", "m50_n2_heat200_compound",
                      "m50_n2_heat200_capacity5", "m50_n2_full_capacity5"}
    selected_names.update(r["case"]["name"] for r in ranked[:2])
    selected_names.update(r["case"]["name"] for r in under12[:1])
    selected = [c for c in declared if c.name in selected_names]
    payload["selected_before_validation"] = [c.name for c in selected]
    checkpoint()
    for case in selected:
        for capital in (100000., 50000.):
            payload["validation"].append(study_run(plan, store, case, capital, detail=True))
            checkpoint()
    for case in selected:
        for capital in (100000., 50000.):
            variant = replace(case, name=case.name+"_slip20", slippage_bps=20.)
            payload["stress"].append(study_run(plan, store, variant, capital))
            checkpoint()
    payload["focus_fresh_start"] = [study_run(plan, store, c, capital, start="2024-10-10")
                                    for c in selected for capital in (100000., 50000.)]
    payload["year2026_fresh_start"] = [study_run(plan, store, c, capital, start="2026-01-01")
                                       for c in selected for capital in (100000., 50000.)]
    payload["extra_downloads"] = store.extra_downloads
    payload["minute_daily_close_discrepancies"] = list(store.close_discrepancies.values())
    payload["completed_at"] = datetime.now().isoformat()
    checkpoint()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--stage", choices=("daily", "monthly", "plan", "minute", "daily_needed", "run"), required=True)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--start", default="2020-01-02")
    parser.add_argument("--end", default="2026-09-11")
    args = parser.parse_args()
    CACHE.mkdir(parents=True, exist_ok=True)
    if args.stage in ("daily", "monthly"):
        symbols = universe()
        print(f"Daily fresh mainboard symbols: {len(symbols)}", flush=True)
        tasks = [(args.stage, r["symbol"], "2019-01-01", args.end) for r in symbols]
        results = batch_download(tasks, args.workers)
        (CACHE/f"{args.stage}_download_manifest.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    elif args.stage == "plan":
        plan = month_based_plan(args.start, args.end)
        PLAN.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
        tasks = minute_tasks(plan)
        print(json.dumps({"days": len(plan["dates"]), "months": len(plan["months"]),
                          "minute_requests": len(tasks), "missing_monthly": len(plan["monthly_missing_symbols"]),
                          "first_month": next(iter(plan["months"].items())),
                          "last_month": list(plan["months"].items())[-1]}, ensure_ascii=False), flush=True)
    elif args.stage == "run":
        run_study(json.loads(PLAN.read_text(encoding="utf-8")))
    else:
        plan = json.loads(PLAN.read_text(encoding="utf-8"))
        tasks = minute_tasks(plan)
        if args.stage == "daily_needed":
            tasks = [("daily", symbol, (date.fromisoformat(start)-timedelta(days=35)).isoformat(), end)
                     for _, symbol, start, end in tasks]
        print(f"Minute stock-month requests: {len(tasks)}", flush=True)
        results = batch_download(tasks, args.workers)
        (CACHE/f"{args.stage}_download_manifest.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
