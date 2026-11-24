from __future__ import annotations

"""Strict pilot for the 14:30 first-up gainer / rising 10-minute MA5 idea.

The script deliberately separates an executable replay from the impossible
"sell at tomorrow morning's high" upper bound.  Five-minute EastMoney bars are
paired into completed ten-minute bars.  A signal at a ten-minute close is
filled no earlier than the next five-minute bar open.
"""

import argparse
import gzip
import json
import math
import statistics
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from datetime import date, datetime, time as clock_time
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Iterable


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pa_rule_engine.data import EastMoneyProvider, _UT  # noqa: E402


DAILY_DIR = ROOT / "cache" / "full_a_share_backtest" / "walkforward_2012_2026_qfq"
SEED_DIR = ROOT / "cache" / "full_a_share_backtest" / "universe_seed"
CACHE_DIR = ROOT / "cache" / "research_first_up_gainer_10m" / "minute_5m"
REPORT_JSON = ROOT / "reports" / "first_up_gainer_10m_pilot_2026.json"
REPORT_MD = ROOT / "docs" / "首涨榜_10分钟MA5_次日上午卖出_严格回测_2026-08-28.md"
CHECKPOINTS = (clock_time(14, 30), clock_time(14, 40), clock_time(14, 50))


@dataclass(frozen=True)
class DailyPoint:
    symbol: str
    name: str
    board: str
    day: date
    prev2_close: float
    prev_close: float
    high: float
    amount: float
    listing_age: int

    @property
    def upper_pct(self) -> float:
        return (self.high / self.prev_close - 1.0) * 100.0

    @property
    def first_up_possible(self) -> bool:
        return self.prev_close <= self.prev2_close and self.high > self.prev_close


@dataclass(frozen=True)
class Bar5:
    at: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float
    amount: float


@dataclass(frozen=True)
class Bar10:
    at: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float
    amount: float


@dataclass
class Signal:
    symbol: str
    name: str
    board: str
    signal_day: str
    signal_time: str
    rank: int
    pct_at_signal: float
    ma5: float
    ma5_previous: float
    ma5_previous2: float
    buy_time: str
    raw_buy_price: float
    next_day: str


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="严格测试14:30首涨榜+10分钟MA5刚上扬")
    parser.add_argument("--start", default="2026-07-17")
    parser.add_argument("--end", default="2026-08-07")
    parser.add_argument("--minute-end", default="2026-08-10")
    parser.add_argument("--top-n", type=int, default=20)
    parser.add_argument("--initial-upper-n", type=int, default=100)
    parser.add_argument("--workers", type=int, default=12)
    parser.add_argument("--refresh", action="store_true")
    parser.add_argument("--capital", type=float, default=50_000.0)
    return parser.parse_args()


def load_seed(symbol: str) -> tuple[str, str]:
    path = SEED_DIR / f"{symbol}.json"
    if not path.exists():
        return symbol, "unknown"
    payload = json.loads(path.read_text(encoding="utf-8"))
    return str(payload.get("name") or symbol), str(payload.get("board") or "unknown")


def eligible_name(name: str) -> bool:
    upper = name.upper()
    return "ST" not in upper and "退" not in name and "B" != name[-1:].upper()


def load_daily_points(start: date, end: date) -> tuple[dict[date, list[DailyPoint]], list[date]]:
    by_day: dict[date, list[DailyPoint]] = defaultdict(list)
    for path in DAILY_DIR.glob("*.json"):
        payload = json.loads(path.read_text(encoding="utf-8"))
        symbol = str(payload.get("symbol") or path.stem)
        name, board = load_seed(symbol)
        if not eligible_name(name):
            continue
        rows = payload.get("bars") or []
        for index in range(2, len(rows)):
            row = rows[index]
            day = date.fromisoformat(str(row[0])[:10])
            if day < start or day > end:
                continue
            prev2_close = float(rows[index - 2][4])
            prev_close = float(rows[index - 1][4])
            high = float(row[2])
            amount = float(row[6]) if len(row) > 6 else 0.0
            if min(prev2_close, prev_close, high) <= 0:
                continue
            by_day[day].append(
                DailyPoint(
                    symbol=symbol,
                    name=name,
                    board=board,
                    day=day,
                    prev2_close=prev2_close,
                    prev_close=prev_close,
                    high=high,
                    amount=amount,
                    listing_age=index + 1,
                )
            )
    dates = sorted(by_day)
    return by_day, dates


def secid(symbol: str) -> str:
    return f"1.{symbol}" if symbol.startswith(("5", "6", "9")) else f"0.{symbol}"


def cache_path(symbol: str, minute_end: date) -> Path:
    return CACHE_DIR / f"{symbol}_{minute_end:%Y%m%d}_5m_qfq.json.gz"


def parse_bar(row: str) -> Bar5 | None:
    fields = row.split(",")
    if len(fields) < 8:
        return None
    try:
        return Bar5(
            at=datetime.strptime(fields[0], "%Y-%m-%d %H:%M"),
            open=float(fields[1]),
            close=float(fields[2]),
            high=float(fields[3]),
            low=float(fields[4]),
            volume=float(fields[5]),
            amount=float(fields[6]),
        )
    except (TypeError, ValueError):
        return None


def fetch_symbol(symbol: str, minute_end: date, refresh: bool) -> tuple[str, list[Bar5], str | None]:
    path = cache_path(symbol, minute_end)
    if path.exists() and not refresh:
        try:
            with gzip.open(path, "rt", encoding="utf-8") as handle:
                payload = json.load(handle)
            bars = [parse_bar(row) for row in payload.get("rows") or []]
            return symbol, [bar for bar in bars if bar is not None], None
        except Exception:  # noqa: BLE001
            pass
    params = {
        "fields1": "f1,f2,f3,f4,f5,f6",
        "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
        "ut": _UT,
        "klt": "5",
        "fqt": "1",
        "secid": secid(symbol),
        "beg": "0",
        "end": minute_end.strftime("%Y%m%d"),
        "lmt": "1200",
    }
    try:
        provider = EastMoneyProvider(timeout=12.0, attempts=3)
        payload = provider._request(params)  # noqa: SLF001
        rows = ((payload.get("data") or {}).get("klines") or [])
        bars = [parse_bar(row) for row in rows]
        parsed = [bar for bar in bars if bar is not None]
        if not parsed:
            return symbol, [], "no minute bars"
        path.parent.mkdir(parents=True, exist_ok=True)
        with gzip.open(path, "wt", encoding="utf-8") as handle:
            json.dump({"symbol": symbol, "minute_end": minute_end.isoformat(), "rows": rows}, handle)
        return symbol, parsed, None
    except Exception as exc:  # noqa: BLE001
        return symbol, [], str(exc)


def fetch_batch(
    symbols: Iterable[str],
    *,
    minute_end: date,
    refresh: bool,
    workers: int,
) -> tuple[dict[str, list[Bar5]], dict[str, str]]:
    unique = sorted(set(symbols))
    bars: dict[str, list[Bar5]] = {}
    errors: dict[str, str] = {}
    if not unique:
        return bars, errors
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = {
            pool.submit(fetch_symbol, symbol, minute_end, refresh): symbol for symbol in unique
        }
        done = 0
        for future in as_completed(futures):
            symbol, rows, error = future.result()
            done += 1
            if rows:
                bars[symbol] = rows
            if error:
                errors[symbol] = error
            if done % 100 == 0 or done == len(unique):
                print(f"分钟数据 {done}/{len(unique)}，成功 {len(bars)}，失败 {len(errors)}", flush=True)
    return bars, errors


def group_by_day(rows: list[Bar5]) -> dict[date, list[Bar5]]:
    output: dict[date, list[Bar5]] = defaultdict(list)
    for row in rows:
        output[row.at.date()].append(row)
    for day in output:
        output[day].sort(key=lambda item: item.at)
    return output


def to_ten_minute(rows: list[Bar5]) -> list[Bar10]:
    rows = sorted(rows, key=lambda item: item.at)
    output: list[Bar10] = []
    for index in range(0, len(rows) - 1, 2):
        first, second = rows[index], rows[index + 1]
        # Do not bridge the lunch break or a missing five-minute bar.
        delta = (second.at - first.at).total_seconds() / 60.0
        if delta != 5.0:
            continue
        output.append(
            Bar10(
                at=second.at,
                open=first.open,
                high=max(first.high, second.high),
                low=min(first.low, second.low),
                close=second.close,
                volume=first.volume + second.volume,
                amount=first.amount + second.amount,
            )
        )
    return output


def close_at(rows: list[Bar5], checkpoint: clock_time) -> float | None:
    for row in rows:
        if row.at.time() == checkpoint:
            return row.close
    return None


def next_bar(rows: list[Bar5], at: datetime) -> Bar5 | None:
    for row in rows:
        if row.at > at:
            return row
    return None


def round_tick(value: float) -> float:
    return float(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def price_limit(board: str, prev_close: float, upper: bool) -> float:
    pct = 0.20 if board in {"chinext", "star"} else 0.10
    return round_tick(prev_close * (1.0 + pct if upper else 1.0 - pct))


def ma5_turns_up(rows10: list[Bar10], checkpoint: clock_time) -> tuple[bool, float, float, float]:
    index = next((i for i, row in enumerate(rows10) if row.at.time() == checkpoint), None)
    if index is None or index < 6:
        return False, math.nan, math.nan, math.nan
    closes = [row.close for row in rows10]
    ma_now = statistics.fmean(closes[index - 4 : index + 1])
    ma_prev = statistics.fmean(closes[index - 5 : index])
    ma_prev2 = statistics.fmean(closes[index - 6 : index - 1])
    return ma_now > ma_prev and ma_prev <= ma_prev2, ma_now, ma_prev, ma_prev2


def exact_rank_batches(
    by_day: dict[date, list[DailyPoint]],
    dates: list[date],
    minute_by_symbol: dict[str, dict[date, list[Bar5]]],
    *,
    top_n: int,
) -> tuple[dict[tuple[date, clock_time], list[tuple[float, DailyPoint]]], dict[str, Any]]:
    ranks: dict[tuple[date, clock_time], list[tuple[float, DailyPoint]]] = {}
    unresolved: list[dict[str, Any]] = []
    fetched = set(minute_by_symbol)
    for day in dates:
        # Rebuild the ordinary market-wide gainer list first.  The "first up"
        # condition is applied only after ranking, matching the user's wording:
        # open the gainer list, then find names whose rise is on day one.
        possible = [
            point
            for point in by_day[day]
            if point.high > point.prev_close and point.listing_age >= 60
        ]
        for checkpoint in CHECKPOINTS:
            actual: list[tuple[float, DailyPoint]] = []
            for point in possible:
                rows = minute_by_symbol.get(point.symbol, {}).get(day, [])
                price = close_at(rows, checkpoint)
                if price is not None and price > point.prev_close:
                    actual.append(((price / point.prev_close - 1.0) * 100.0, point))
            actual.sort(key=lambda item: (item[0], item[1].amount), reverse=True)
            ranks[(day, checkpoint)] = actual[:top_n]
            threshold = actual[top_n - 1][0] if len(actual) >= top_n else -math.inf
            remaining_upper = max(
                (point.upper_pct for point in possible if point.symbol not in fetched),
                default=-math.inf,
            )
            if remaining_upper > threshold + 1e-9:
                unresolved.append(
                    {
                        "day": day.isoformat(),
                        "time": checkpoint.strftime("%H:%M"),
                        "threshold": threshold,
                        "max_unfetched_upper": remaining_upper,
                        "actual_count": len(actual),
                    }
                )
    return ranks, {"unresolved": unresolved, "resolved": not unresolved}


def required_more_symbols(
    by_day: dict[date, list[DailyPoint]],
    dates: list[date],
    minute_by_symbol: dict[str, dict[date, list[Bar5]]],
    *,
    top_n: int,
) -> set[str]:
    fetched = set(minute_by_symbol)
    required: set[str] = set()
    for day in dates:
        possible = [
            point
            for point in by_day[day]
            if point.high > point.prev_close and point.listing_age >= 60
        ]
        for checkpoint in CHECKPOINTS:
            actual: list[float] = []
            for point in possible:
                rows = minute_by_symbol.get(point.symbol, {}).get(day, [])
                price = close_at(rows, checkpoint)
                if price is not None and price > point.prev_close:
                    actual.append((price / point.prev_close - 1.0) * 100.0)
            actual.sort(reverse=True)
            threshold = actual[top_n - 1] if len(actual) >= top_n else -math.inf
            for point in possible:
                if point.symbol not in fetched and point.upper_pct > threshold + 1e-9:
                    required.add(point.symbol)
    return required


def build_signals(
    ranks: dict[tuple[date, clock_time], list[tuple[float, DailyPoint]]],
    minute_by_symbol: dict[str, dict[date, list[Bar5]]],
    dates: list[date],
) -> list[Signal]:
    date_index = {day: index for index, day in enumerate(dates)}
    signals: list[Signal] = []
    seen: set[tuple[date, str]] = set()
    for day in dates:
        if date_index[day] + 1 >= len(dates):
            continue
        next_day_value = dates[date_index[day] + 1]
        for checkpoint in CHECKPOINTS:
            for rank, (pct, point) in enumerate(ranks.get((day, checkpoint), []), start=1):
                key = (day, point.symbol)
                if key in seen:
                    continue
                if point.prev_close > point.prev2_close:
                    continue
                rows = minute_by_symbol.get(point.symbol, {}).get(day, [])
                rows10 = to_ten_minute(rows)
                turned, ma_now, ma_prev, ma_prev2 = ma5_turns_up(rows10, checkpoint)
                if not turned:
                    continue
                signal_at = datetime.combine(day, checkpoint)
                buy_bar = next_bar(rows, signal_at)
                if buy_bar is None or buy_bar.at.date() != day:
                    continue
                upper_limit = price_limit(point.board, point.prev_close, True)
                # A sealed or nearly sealed limit-up cannot be assumed filled.
                if buy_bar.open >= upper_limit - 0.005:
                    continue
                if not minute_by_symbol.get(point.symbol, {}).get(next_day_value):
                    continue
                seen.add(key)
                signals.append(
                    Signal(
                        symbol=point.symbol,
                        name=point.name,
                        board=point.board,
                        signal_day=day.isoformat(),
                        signal_time=checkpoint.strftime("%H:%M"),
                        rank=rank,
                        pct_at_signal=pct,
                        ma5=ma_now,
                        ma5_previous=ma_prev,
                        ma5_previous2=ma_prev2,
                        buy_time=buy_bar.at.isoformat(timespec="minutes"),
                        raw_buy_price=buy_bar.open,
                        next_day=next_day_value.isoformat(),
                    )
                )
    return sorted(signals, key=lambda item: (item.signal_day, item.buy_time, item.rank))


def morning_exit_price(
    rows: list[Bar5],
    *,
    mode: str,
    retrace: float = 0.01,
    prior_rows: list[Bar5] | None = None,
    reference_buy: float | None = None,
) -> tuple[float, str, str]:
    morning = [row for row in rows if clock_time(9, 35) <= row.at.time() <= clock_time(11, 30)]
    if not morning:
        return math.nan, "", "missing"
    if mode == "open":
        return morning[0].open, morning[0].at.isoformat(timespec="minutes"), "next_open"
    if mode.startswith("fixed_"):
        target = {
            "fixed_1000": clock_time(10, 5),
            "fixed_1030": clock_time(10, 35),
            "fixed_1125": clock_time(11, 30),
        }[mode]
        bar = next((item for item in morning if item.at.time() == target), morning[-1])
        return bar.open, bar.at.isoformat(timespec="minutes"), mode
    if mode == "theoretical_high":
        bar = max(morning, key=lambda item: item.high)
        return bar.high, bar.at.isoformat(timespec="minutes"), "future_high_invalid"
    if mode == "ma5_down":
        previous10 = to_ten_minute(prior_rows or [])
        morning10 = to_ten_minute(morning)
        history_closes = [row.close for row in previous10]
        for row10 in morning10:
            closes = history_closes + [row10.close]
            if len(closes) < 7:
                history_closes.append(row10.close)
                continue
            ma_now = statistics.fmean(closes[-5:])
            ma_prev = statistics.fmean(closes[-6:-1])
            ma_prev2 = statistics.fmean(closes[-7:-2])
            if ma_now < ma_prev and ma_prev >= ma_prev2:
                fill = next_bar(morning, row10.at)
                if fill is not None:
                    return fill.open, fill.at.isoformat(timespec="minutes"), "ma5_turn_down"
            history_closes.append(row10.close)
        return morning[-1].open, morning[-1].at.isoformat(timespec="minutes"), "hard_1125"
    if mode == "gap_hybrid" and reference_buy is not None and morning[0].open < reference_buy:
        return morning[-1].open, morning[-1].at.isoformat(timespec="minutes"), "gap_down_wait_1125"
    trigger_after = clock_time(10, 0) if mode == "trailing_after_1000" else clock_time(9, 35)
    peak = -math.inf
    for index, bar in enumerate(morning[:-1]):
        peak = max(peak, bar.high)
        if index >= 1 and bar.at.time() >= trigger_after and bar.close <= peak * (1.0 - retrace):
            fill = morning[index + 1]
            return fill.open, fill.at.isoformat(timespec="minutes"), f"peak_retrace_{retrace:.3f}"
    return morning[-1].open, morning[-1].at.isoformat(timespec="minutes"), "hard_1125"


def commission(value: float) -> float:
    return max(5.0, value * 0.00025)


def simulate(
    signals: list[Signal],
    minute_by_symbol: dict[str, dict[date, list[Bar5]]],
    *,
    capital: float,
    max_positions: int,
    exit_mode: str,
    retrace: float,
    slippage_bps: float,
) -> dict[str, Any]:
    cash = capital
    equity_curve: list[dict[str, Any]] = [{"date": signals[0].signal_day if signals else "", "equity": cash}]
    trades: list[dict[str, Any]] = []
    by_signal_day: dict[str, list[Signal]] = defaultdict(list)
    for signal in signals:
        by_signal_day[signal.signal_day].append(signal)
    for signal_day in sorted(by_signal_day):
        cohort = sorted(by_signal_day[signal_day], key=lambda item: (item.buy_time, item.rank))[:max_positions]
        slot_budget = cash / max_positions
        positions: list[dict[str, Any]] = []
        for signal in cohort:
            buy_price = signal.raw_buy_price * (1.0 + slippage_bps / 10_000.0)
            shares = math.floor((slot_budget - 5.0) / buy_price / 100.0) * 100
            if shares < 100:
                continue
            buy_value = shares * buy_price
            buy_fee = commission(buy_value)
            if buy_value + buy_fee > cash:
                continue
            cash -= buy_value + buy_fee
            positions.append({"signal": signal, "shares": shares, "buy_price": buy_price, "buy_fee": buy_fee})
        for position in positions:
            signal = position["signal"]
            next_day_value = date.fromisoformat(signal.next_day)
            morning = minute_by_symbol[signal.symbol][next_day_value]
            raw_sell, sell_time, reason = morning_exit_price(
                morning,
                mode=exit_mode,
                retrace=retrace,
                prior_rows=minute_by_symbol[signal.symbol][date.fromisoformat(signal.signal_day)],
                reference_buy=signal.raw_buy_price,
            )
            if not math.isfinite(raw_sell):
                continue
            sell_price = raw_sell * (1.0 - slippage_bps / 10_000.0)
            sell_value = position["shares"] * sell_price
            sell_fee = commission(sell_value) + sell_value * 0.0005
            cash += sell_value - sell_fee
            cost = position["shares"] * position["buy_price"] + position["buy_fee"]
            proceeds = sell_value - sell_fee
            profit = proceeds - cost
            trades.append(
                {
                    **asdict(signal),
                    "shares": position["shares"],
                    "buy_price": position["buy_price"],
                    "sell_price": sell_price,
                    "sell_time": sell_time,
                    "exit_reason": reason,
                    "profit": profit,
                    "return_pct": profit / cost * 100.0,
                }
            )
        equity_curve.append({"date": positions[0]["signal"].next_day if positions else signal_day, "equity": cash})
    profits = [float(item["profit"]) for item in trades]
    gross_profit = sum(value for value in profits if value > 0)
    gross_loss = -sum(value for value in profits if value < 0)
    peak = -math.inf
    max_drawdown = 0.0
    for point in equity_curve:
        equity = float(point["equity"])
        peak = max(peak, equity)
        if peak > 0:
            max_drawdown = max(max_drawdown, (peak - equity) / peak)
    return {
        "capital": capital,
        "max_positions": max_positions,
        "exit_mode": exit_mode,
        "retrace": retrace,
        "slippage_bps": slippage_bps,
        "trades": len(trades),
        "signal_days": len({item["signal_day"] for item in trades}),
        "total_return_pct": (cash / capital - 1.0) * 100.0,
        "win_rate_pct": (sum(value > 0 for value in profits) / len(profits) * 100.0) if profits else 0.0,
        "profit_factor": gross_profit / gross_loss if gross_loss > 0 else math.inf,
        "max_drawdown_pct": max_drawdown * 100.0,
        "average_trade_pct": statistics.fmean(item["return_pct"] for item in trades) if trades else 0.0,
        "ending_equity": cash,
        "equity_curve": equity_curve,
        "trade_log": trades,
    }


def audit_price_path(
    signals: list[Signal],
    minute_by_symbol: dict[str, dict[date, list[Bar5]]],
) -> dict[str, float | int]:
    rows: list[tuple[float, float, float, float]] = []
    for signal in signals:
        morning = [
            row
            for row in minute_by_symbol.get(signal.symbol, {}).get(
                date.fromisoformat(signal.next_day), []
            )
            if clock_time(9, 35) <= row.at.time() <= clock_time(11, 30)
        ]
        if not morning or signal.raw_buy_price <= 0:
            continue
        buy = signal.raw_buy_price
        high = max(item.high for item in morning)
        rows.append(
            (
                (morning[0].open / buy - 1.0) * 100.0,
                (high / buy - 1.0) * 100.0,
                (morning[-1].open / buy - 1.0) * 100.0,
                (morning[0].open / high - 1.0) * 100.0,
            )
        )
    if not rows:
        return {"samples": 0}
    return {
        "samples": len(rows),
        "average_next_open_pct": statistics.fmean(item[0] for item in rows),
        "median_next_open_pct": statistics.median(item[0] for item in rows),
        "next_open_win_rate_pct": sum(item[0] > 0 for item in rows) / len(rows) * 100.0,
        "average_morning_high_pct": statistics.fmean(item[1] for item in rows),
        "median_morning_high_pct": statistics.median(item[1] for item in rows),
        "morning_high_win_rate_pct": sum(item[1] > 0 for item in rows) / len(rows) * 100.0,
        "average_1125_open_pct": statistics.fmean(item[2] for item in rows),
        "average_open_to_morning_high_gap_pct": statistics.fmean(item[3] for item in rows),
    }


def render_report(payload: dict[str, Any]) -> str:
    rows = payload["results"]
    lines = [
        "# 首涨榜 + 10分钟MA5刚上扬 + 次日上午卖出：严格分钟回测",
        "",
        "> 生成日期：2026-08-28。结论只针对分钟数据可被严格重建的试验窗口，不能外推成2018—2026长期业绩。",
        "",
        "## 一、把口头规则固定为可执行规则",
        "",
        "1. 每个交易日14:30、14:40、14:50先重建当时的全市场涨幅榜Top 20，再从榜内找‘第一天涨’：当时价格高于前收，且前一交易日收盘不高于再前一日收盘。",
        "2. 只使用已收完的10分钟K线。MA5本根高于上一根、上一根不高于上上根，才叫‘刚开始上扬’。",
        "3. 信号出现后不按本根收盘成交，而在下一根5分钟K线开盘买；接近封死涨停的股票不假设可以买到。",
        "4. 严格执行T+1。次日上午卖出采用可观察的移动高点回落、10分钟MA5转弱或固定时点；最迟按11:25之后第一笔可执行价格退出。",
        "5. ‘次日上午最高价卖出’另外列为未来函数上限，不能用于实盘评价。",
        "",
        "## 二、数据与真实性检查",
        "",
        f"- 严格窗口：{payload['period']['start']} 至 {payload['period']['end']}，最后一批于 {payload['period']['minute_end']} 早盘退出。",
        f"- 股票范围：沪深主板、创业板、科创板；剔除当前ST/退市标记、上市不足60个交易日和无分钟数据标的。日线股票数 {payload['coverage']['daily_symbols']}。",
        f"- 分钟数据：东方财富前复权5分钟线，两根合成10分钟；成功 {payload['coverage']['minute_symbols']} 只，失败 {payload['coverage']['minute_errors']} 只。",
        f"- 榜单严格证明：{payload['coverage']['ranking_resolved']}；未证明的时点数 {payload['coverage']['unresolved_checkpoints']}。日线最高价只作为未下载股票在14:30涨幅的上界，不参与信号或收益计算。",
        "- 资金5万元；100股整数倍；佣金0.025%且最低5元；卖出印花税0.05%；基准滑点5bp，并做10/20bp压力。",
        "- 局限：使用当前股票清单，仍有轻微幸存者偏差；试验窗口短，结果只能决定是否值得继续购买/补齐历史分钟数据。",
        f"- 价格路径审计（未扣费）：次日首个可交易价相对买价平均 {payload['path_audit']['average_next_open_pct']:+.2f}%（胜率 {payload['path_audit']['next_open_win_rate_pct']:.2f}%）；次日上午最高价相对买价平均 {payload['path_audit']['average_morning_high_pct']:+.2f}%（胜率 {payload['path_audit']['morning_high_win_rate_pct']:.2f}%）；11:25可执行价平均 {payload['path_audit']['average_1125_open_pct']:+.2f}%。",
        "",
        "## 三、结果",
        "",
        "|持仓上限|卖出规则|滑点|交易数|总收益|胜率|最大回撤|PF|单笔均值|",
        "|---:|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in rows:
        label = row["exit_label"]
        pf = row["profit_factor"]
        pf_text = "∞" if not math.isfinite(pf) else f"{pf:.3f}"
        lines.append(
            f"|{row['max_positions']}|{label}|{row['slippage_bps']:.0f}bp|{row['trades']}|"
            f"{row['total_return_pct']:+.2f}%|{row['win_rate_pct']:.2f}%|"
            f"{row['max_drawdown_pct']:.2f}%|{pf_text}|{row['average_trade_pct']:+.3f}%|"
        )
    executable = [row for row in rows if not row["future_function"] and row["slippage_bps"] == 5.0]
    best = max(executable, key=lambda row: row["total_return_pct"], default=None)
    theoretical = [row for row in rows if row["future_function"] and row["slippage_bps"] == 5.0]
    lines.extend(["", "## 四、判断", ""])
    if best:
        lines.append(
            f"- 本窗口内最好的可执行版本是“{best['exit_label']} / 最多{best['max_positions']}只”，"
            f"收益 {best['total_return_pct']:+.2f}%、胜率 {best['win_rate_pct']:.2f}%、"
            f"回撤 {best['max_drawdown_pct']:.2f}%、PF {best['profit_factor']:.3f}。"
        )
    if theoretical:
        top = max(theoretical, key=lambda row: row["total_return_pct"])
        lines.append(
            f"- 若作弊地按次日上午最高价卖，理论上限为 {top['total_return_pct']:+.2f}%。"
            "它只用于衡量早盘可利用空间，不能当作策略成绩。"
        )
    fragility = payload.get("fragility_audit") or {}
    if fragility:
        lines.append(
            f"- 事后探索的转正版仅有{fragility['trades']}笔；删掉最大盈利一笔后，"
            f"总收益从 {fragility['reported_return_pct']:+.2f}% 变成"
            f" {fragility['return_without_best_trade_pct']:+.2f}%。前两笔盈利占全部毛盈利"
            f" {fragility['top_two_share_of_gross_profit_pct']:.2f}%，稳定性不合格。"
        )
    lines.extend(
        [
            "- 样本交易数若不足30笔，任何参数优劣都不具备统计说服力；不应直接接入自动交易。",
            "- 若可执行版本在10—20bp滑点下迅速转负，说明收益来自撮合幻想而不是稳定优势。",
            "",
            "## 五、信号样本",
            "",
            "|日期|股票|板块|榜内名次|触发时刻|当时涨幅|下一根开盘买价|",
            "|---|---|---|---:|---:|---:|---:|",
        ]
    )
    for signal in payload["signals"][:40]:
        lines.append(
            f"|{signal['signal_day']}|{signal['name']} {signal['symbol']}|{signal['board']}|"
            f"{signal['rank']}|{signal['signal_time']}|{signal['pct_at_signal']:+.2f}%|"
            f"{signal['raw_buy_price']:.2f}|"
        )
    return "\n".join(lines) + "\n"


def main() -> int:
    args = parse_args()
    start = date.fromisoformat(args.start)
    end = date.fromisoformat(args.end)
    minute_end = date.fromisoformat(args.minute_end)
    print("载入三板日线与时点股票池……", flush=True)
    by_day, all_dates = load_daily_points(start, minute_end)
    signal_dates = [day for day in all_dates if start <= day <= end]
    replay_dates = [day for day in all_dates if start <= day <= minute_end]
    if not signal_dates:
        raise RuntimeError("指定窗口没有交易日")
    initial_symbols: set[str] = set()
    for day in signal_dates:
        possible = sorted(
            (
                point
                for point in by_day[day]
                if point.high > point.prev_close and point.listing_age >= 60
            ),
            key=lambda item: item.upper_pct,
            reverse=True,
        )
        initial_symbols.update(point.symbol for point in possible[: args.initial_upper_n])
    print(f"首批分钟候选 {len(initial_symbols)} 只", flush=True)
    raw_bars, errors = fetch_batch(
        initial_symbols,
        minute_end=minute_end,
        refresh=args.refresh,
        workers=args.workers,
    )
    minute_by_symbol = {symbol: group_by_day(rows) for symbol, rows in raw_bars.items()}
    for iteration in range(6):
        more = required_more_symbols(
            by_day, signal_dates, minute_by_symbol, top_n=args.top_n
        )
        more -= set(errors)
        if not more:
            break
        print(f"榜单证明第{iteration + 2}轮还需补 {len(more)} 只", flush=True)
        fetched, batch_errors = fetch_batch(
            more,
            minute_end=minute_end,
            refresh=args.refresh,
            workers=args.workers,
        )
        errors.update(batch_errors)
        minute_by_symbol.update({symbol: group_by_day(rows) for symbol, rows in fetched.items()})
    ranks, proof = exact_rank_batches(
        by_day, signal_dates, minute_by_symbol, top_n=args.top_n
    )
    signals = build_signals(ranks, minute_by_symbol, replay_dates)
    print(f"严格信号 {len(signals)} 笔，覆盖 {len({s.signal_day for s in signals})} 日", flush=True)
    exit_specs = [
        ("open", 0.0, "次日开盘"),
        ("fixed_1000", 0.0, "10:00后首价"),
        ("fixed_1030", 0.0, "10:30后首价"),
        ("fixed_1125", 0.0, "11:25执行"),
        ("trailing", 0.005, "早盘高点回落0.5%"),
        ("trailing", 0.010, "早盘高点回落1.0%"),
        ("trailing", 0.015, "早盘高点回落1.5%"),
        ("trailing", 0.020, "早盘高点回落2.0%"),
        ("trailing_after_1000", 0.010, "10:00后再按高点回落1.0%"),
        ("gap_hybrid", 0.010, "高开跟踪1.0%/低开等到11:25"),
        ("ma5_down", 0.0, "早盘10分钟MA5转弱"),
        ("theoretical_high", 0.0, "次日上午最高价（未来函数上限）"),
    ]
    results: list[dict[str, Any]] = []
    for max_positions in (1, 3):
        for mode, retrace, label in exit_specs:
            for slip in (5.0, 10.0, 20.0) if mode != "theoretical_high" else (5.0,):
                row = simulate(
                    signals,
                    minute_by_symbol,
                    capital=args.capital,
                    max_positions=max_positions,
                    exit_mode=mode,
                    retrace=retrace,
                    slippage_bps=slip,
                )
                row["exit_label"] = label
                row["future_function"] = mode == "theoretical_high"
                # Keep the JSON compact while retaining the exploratory winner
                # and one broad baseline for line-by-line audit.
                keep_audit = (
                    max_positions == 1 and mode == "gap_hybrid" and slip == 5.0
                ) or (
                    max_positions == 3
                    and mode == "trailing"
                    and retrace == 0.01
                    and slip == 5.0
                )
                if not keep_audit:
                    row.pop("trade_log", None)
                    row.pop("equity_curve", None)
                results.append(row)
    exploratory = next(
        (
            row
            for row in results
            if row["max_positions"] == 1
            and row["exit_mode"] == "gap_hybrid"
            and row["slippage_bps"] == 5.0
        ),
        None,
    )
    fragility_audit: dict[str, Any] = {}
    if exploratory and exploratory.get("trade_log"):
        profits = sorted(
            (float(item["profit"]) for item in exploratory["trade_log"]), reverse=True
        )
        gross_profit = sum(value for value in profits if value > 0)
        fragility_audit = {
            "trades": len(profits),
            "reported_return_pct": exploratory["total_return_pct"],
            "best_trade_profit": profits[0],
            "return_without_best_trade_pct": (
                (exploratory["ending_equity"] - profits[0]) / exploratory["capital"] - 1.0
            )
            * 100.0,
            "top_two_share_of_gross_profit_pct": (
                sum(profits[:2]) / gross_profit * 100.0 if gross_profit > 0 else 0.0
            ),
        }
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "strategy": {
            "top_n": args.top_n,
            "checkpoints": [value.strftime("%H:%M") for value in CHECKPOINTS],
            "ranking": "ordinary market-wide gainer Top N at each checkpoint, then filter first-up",
            "first_up": "checkpoint_price > previous_close AND previous_close <= close_two_days_ago",
            "ma5_turn": "MA5[t] > MA5[t-1] AND MA5[t-1] <= MA5[t-2]",
            "execution": "next 5-minute bar open; T+1 sell only",
        },
        "period": {"start": args.start, "end": args.end, "minute_end": args.minute_end},
        "coverage": {
            "daily_symbols": len({point.symbol for day in signal_dates for point in by_day[day]}),
            "minute_symbols": len(minute_by_symbol),
            "minute_errors": len(errors),
            "ranking_resolved": proof["resolved"],
            "unresolved_checkpoints": len(proof["unresolved"]),
            "unresolved": proof["unresolved"],
            "errors": errors,
        },
        "signals": [asdict(signal) for signal in signals],
        "path_audit": audit_price_path(signals, minute_by_symbol),
        "fragility_audit": fragility_audit,
        "results": results,
    }
    REPORT_JSON.parent.mkdir(parents=True, exist_ok=True)
    REPORT_JSON.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    REPORT_MD.parent.mkdir(parents=True, exist_ok=True)
    REPORT_MD.write_text(render_report(payload), encoding="utf-8")
    print(f"JSON: {REPORT_JSON}", flush=True)
    print(f"报告: {REPORT_MD}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
