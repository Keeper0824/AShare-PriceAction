"""Read-only audit of dated dashboard scans and actual paper fills; no imputed trades."""
import json
import sqlite3
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
REPORTS = ROOT / "reports"
START, END = date(2026, 8, 10), date(2026, 11, 18)
CALENDAR = "https://www.sse.com.cn/disclosure/dealinstruc/closed/c/c_20251222_10802510.shtml"


def sessions():
    holidays = {date(2026, 9, 25)} | {date(2026, 10, day) for day in range(1, 8)}
    return [START + timedelta(days=offset) for offset in range((END - START).days + 1)
            if (START + timedelta(days=offset)).weekday() < 5 and START + timedelta(days=offset) not in holidays]


def scan_records():
    trading_days = sessions()
    by_day = defaultdict(list)
    rejected = Counter()
    for source in sorted(REPORTS.glob("market_top_2026????_??????_1d.json")):
        stamp = datetime.strptime(source.stem[11:26], "%Y%m%d_%H%M%S")
        if not START <= stamp.date() <= END:
            continue
        payload = json.loads(source.read_text(encoding="utf-8-sig"))
        scan = datetime.fromisoformat(payload["scanned_at"])
        if scan.date() not in trading_days or scan.time() < time(15):
            rejected["non_session_or_not_after_close"] += 1
            continue
        if str(payload.get("bar_time", ""))[:10] != scan.date().isoformat():
            rejected["bar_not_same_date"] += 1
            continue
        rows = payload["opportunities"]
        by_day[scan.date()].append({
            "source": source.name, "at": scan.isoformat(), "universe": payload["universe_size"],
            "analyzed": payload["analyzed"], "confirmed": payload["confirmed"],
            "published_symbols": [row["snapshot"]["symbol"] for row in rows],
            "errors": payload["error_count"]})
    selected = [max(by_day[day], key=lambda item:item["at"]) for day in trading_days if by_day[day]]
    return {"session_count":len(trading_days), "covered_count":len(selected),
            "missing_days":[str(day) for day in trading_days if not by_day[day]],
            "calendar":CALENDAR, "rejected":dict(rejected),
            "conflicting_duplicate_report_dates":[str(day) for day in trading_days
                if len({tuple(item["published_symbols"]) for item in by_day[day]}) > 1],
            "postclose_confirmed_days":[item["at"][:10] for item in selected if item["confirmed"]],
            "selected":selected}


def main():
    scans = scan_records()
    connection = sqlite3.connect((ROOT / "data" / "paper_trading.db").resolve().as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    connection.execute("BEGIN")
    def rows(query):
        return [dict(row) for row in connection.execute(query)]
    account = rows("select initial_cash,cash,realized_pnl,auto_enabled from account")[0]
    positions = rows("select symbol,quantity from positions")
    trades = rows("select t.traded_at,t.symbol,t.side,t.quantity,t.price,t.gross_amount,t.commission,t.stamp_duty,t.realized_pnl,t.reason, o.source,o.strategy,o.signal_bar_time,o.created_at from trades t left join orders o on o.id=t.order_id order by t.traded_at,t.id")
    if positions or any(row["traded_at"][:10] > str(END) for row in trades):
        raise ValueError("Database no longer matches closed-account audit as of November 18; do not use later fills.")
    events = rows("select created_at,category,message from events where category in ('AUTO','SETTINGS','ACCOUNT') order by id")
    snapshot_days = rows("select substr(recorded_at,1,10) as day,count(*) as records,min(equity) as low,max(equity) as high from equity_snapshots group by day order by day")
    settings = rows("select strict_switch_protection,chinext_enabled,star_market_enabled,enforce_t1 from settings")[0]
    connection.close()
    sells = [row for row in trades if row["side"] == "SELL"]
    net = sum(row["realized_pnl"] for row in sells)
    if abs(account["initial_cash"] + net - account["cash"]) > .02:
        raise ValueError("Ledger does not reconcile")
    turnover = sum(row["gross_amount"] for row in trades)
    hypothetical = {str(bp):round(100*(net - bp * turnover / 10000)/account["initial_cash"],4)
                    for bp in [0,5,10,25,50,100]}
    result = {"as_of":str(END), "not_a_continuous_backtest":True,
              "scans":scans,"paper":{"account":account,"settings_at_read":settings,
              "reset_toggle_events":events,"snapshot_days":snapshot_days,
              "trade_count":len(trades),"sell_winners":sum(row["realized_pnl"]>0 for row in sells),
              "entry_execution_dates":sorted({row["traded_at"][:10] for row in trades if row["side"]=="BUY"}),
              "signal_dates":sorted({str(row["signal_bar_time"])[:10] for row in trades if row["side"]=="BUY"}),
              "breakeven_added_cost_bp_per_side":round(net/turnover*10000,2),
              "extra_cost_bp_vs_account_return_pct":hypothetical,
              "fixed_fills_cost_sensitivity_only":True,"transactions":trades,
              "limitations":"仅为重置后当前留存账户流水；不能验证缺失扫描、每日设置/版本、未挂单候选或历史账户。费用扰动基于固定成交数量，不是重新撮合。"}}
    out = REPORTS / "extension_20261118"
    out.mkdir(exist_ok=True)
    (out / "paper_forward.json").write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding="utf-8")
    print({key:value for key,value in scans.items() if key!="selected"})
    print(result["paper"] | {"transactions":"omitted"})


if __name__=="__main__":
    main()
