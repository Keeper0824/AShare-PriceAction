from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pa_rule_engine.config import load_config
from pa_rule_engine.engine import RuleEngine
from pa_rule_engine.models import Bar


@dataclass(frozen=True)
class ExitRule:
    name: str
    breakeven_r: float = 1.5
    lock_trigger_r: float | None = None
    lock_profit_r: float = 0.0
    atr_trigger_r: float | None = None
    atr_multiple: float = 0.0
    low5_trigger_r: float | None = None
    turnover_threshold: float | None = None


@dataclass(frozen=True)
class Trade:
    symbol: str
    signal_date: str
    entry_date: str
    exit_date: str
    entry: float
    exit: float
    initial_stop: float
    target1: float
    r_multiple: float
    pnl_pct: float
    outcome: str


RULES = (
    ExitRule("baseline_1.5R_BE"),
    ExitRule("early_BE_0.75R", breakeven_r=0.75),
    ExitRule("early_BE_1.0R", breakeven_r=1.0),
    ExitRule("lock_1.25R_to_0.25R", breakeven_r=0.75, lock_trigger_r=1.25, lock_profit_r=0.25),
    ExitRule("lock_1.5R_to_0.5R", breakeven_r=0.75, lock_trigger_r=1.5, lock_profit_r=0.5),
    ExitRule("ATR2_after_1R", breakeven_r=1.0, atr_trigger_r=1.0, atr_multiple=2.0),
    ExitRule("low5_after_1R", breakeven_r=1.0, low5_trigger_r=1.0),
    ExitRule("turnover25", turnover_threshold=25.0),
    ExitRule("early_BE_1R_turnover25", breakeven_r=1.0, turnover_threshold=25.0),
    ExitRule("early_BE_1R_turnover20", breakeven_r=1.0, turnover_threshold=20.0),
    ExitRule("early_BE_1R_turnover30", breakeven_r=1.0, turnover_threshold=30.0),
    ExitRule(
        "low5_after_1R_turnover25",
        breakeven_r=1.0,
        low5_trigger_r=1.0,
        turnover_threshold=25.0,
    ),
    ExitRule(
        "ATR2_after_1R_turnover25",
        breakeven_r=1.0,
        atr_trigger_r=1.0,
        atr_multiple=2.0,
        turnover_threshold=25.0,
    ),
    ExitRule(
        "step_lock_turnover25",
        breakeven_r=0.75,
        lock_trigger_r=1.25,
        lock_profit_r=0.25,
        turnover_threshold=25.0,
    ),
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--stocks-dir",
        default=r"..\A股本地量化预测模型\data\raw\stocks",
    )
    parser.add_argument(
        "--meta",
        default=r"..\A股本地量化预测模型\data\raw\stock_meta.parquet",
    )
    parser.add_argument("--start", default="2026-01-01")
    parser.add_argument("--end", default="2026-12-31")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument(
        "--output", default=str(ROOT / "reports" / "trend_exit_2026.json")
    )
    parser.add_argument(
        "--signals-output", default=str(ROOT / "reports" / "trend_signals_2026.json")
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    config = load_config(ROOT / "config.json")
    engine = RuleEngine(config.rules)
    meta = pd.read_parquet(args.meta)
    meta["code"] = meta["code"].astype(str).str.zfill(6)
    allowed = set(
        meta.loc[
            (~meta["is_st"].astype(bool)) & meta["code"].map(_is_main_board), "code"
        ]
    )
    files = [
        path
        for path in sorted(Path(args.stocks_dir).glob("*.parquet"))
        if path.stem in allowed
    ]
    if args.limit:
        files = files[: args.limit]

    all_trades: dict[str, list[Trade]] = {rule.name: [] for rule in RULES}
    scanned = 0
    data_end: datetime | None = None
    signal_rows: list[dict] = []
    def analyze_path(path: Path):
        frame = pd.read_parquet(path)
        if frame.empty or len(frame) < config.rules.min_bars + 2:
            return path, None, None, []
        bars = _bars(frame)
        if len(bars) < config.rules.min_bars + 2:
            return path, None, None, []
        signals = _generate_signals(
            path.stem,
            bars,
            engine,
            start=datetime.fromisoformat(args.start),
            end=datetime.fromisoformat(args.end),
            min_raw_score=config.market_scan.min_raw_trade_score,
        )
        result = {
            rule.name: _run_symbol(path.stem, bars, signals, rule) for rule in RULES
        }
        serialized = [
            {
                "symbol": path.stem,
                "signal_index": index,
                "signal_date": bars[index].time.date().isoformat(),
                "score": score,
                "raw_score": raw_score,
                "amount": bars[index].amount,
                "atr14": atr,
                "plan": {
                    "entry": plan.entry,
                    "stop": plan.stop,
                    "target1": plan.target1,
                    "target2": plan.target2,
                },
            }
            for index, (plan, atr, score, raw_score) in signals.items()
        ]
        return path, bars[-1].time, result, serialized

    if args.workers <= 1:
        iterator = map(analyze_path, files)
        for _path, last_time, result, serialized in iterator:
            if result is None:
                continue
            data_end = max(data_end or last_time, last_time)
            for name, trades in result.items():
                all_trades[name].extend(trades)
            signal_rows.extend(serialized)
            scanned += 1
            if scanned % 250 == 0:
                print(f"scanned={scanned}/{len(files)}", flush=True)
    else:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            for _path, last_time, result, serialized in pool.map(analyze_path, files):
                if result is None:
                    continue
                data_end = max(data_end or last_time, last_time)
                for name, trades in result.items():
                    all_trades[name].extend(trades)
                signal_rows.extend(serialized)
                scanned += 1
                if scanned % 250 == 0:
                    print(f"scanned={scanned}/{len(files)}", flush=True)

    summaries = [_summary(rule, all_trades[rule.name]) for rule in RULES]
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "period_requested": [args.start, args.end],
        "data_end": data_end.isoformat() if data_end else None,
        "symbols_scanned": scanned,
        "method": {
            "entry": "T close signal; T+1 only STOP trigger; fill=max(open, trigger)",
            "exit": "T+1 enforced; conservative stop-first daily OHLC; 12bp round-trip proxy",
            "turnover": "historical end-of-day turnover > threshold; exit next open",
            "scope": "trend_pullback only; raw score gate from checked-in config",
        },
        "summaries": summaries,
        "portfolio_top10_max18": _portfolio_comparison(
            signal_rows,
            Path(args.stocks_dir),
            max_positions=18,
            daily_top=10,
        ),
    }
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    Path(args.signals_output).write_text(
        json.dumps(signal_rows, ensure_ascii=False), encoding="utf-8"
    )
    output.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summaries, ensure_ascii=False, indent=2))
    print(f"saved={output}")


def _run_symbol(
    symbol: str,
    bars: list[Bar],
    signals: dict[int, tuple[object, float]],
    rule: ExitRule,
) -> list[Trade]:
    trades: list[Trade] = []
    if not signals:
        return trades
    index = min(signals)
    while index < len(bars) - 1:
        signal = signals.get(index)
        if signal is None:
            index += 1
            continue
        plan, signal_atr, _score, _raw_score = signal
        simulated = _simulate(
            symbol,
            bars,
            signal_index=index,
            plan=plan,
            signal_atr=signal_atr,
            rule=rule,
        )
        if simulated is None:
            index += 1
            continue
        trade, exit_index = simulated
        trades.append(trade)
        index = max(index + 1, exit_index + 1)
    return trades


def _generate_signals(
    symbol: str,
    bars: list[Bar],
    engine: RuleEngine,
    *,
    start: datetime,
    end: datetime,
    min_raw_score: int,
) -> dict[int, tuple[object, float, int, int]]:
    output: dict[int, tuple[object, float, int, int]] = {}
    first = max(engine.settings.min_bars - 1, _first_index(bars, start))
    for index in range(first, len(bars) - 1):
        if bars[index].time > end:
            break
        result = engine.analyze(
            symbol=symbol,
            name=symbol,
            timeframe="1d",
            bars=bars[: index + 1],
            source="local-2026-exit-research",
        )
        primary = result.primary
        if (
            result.opportunity
            and primary.strategy == "trend_pullback"
            and primary.plan is not None
            and primary.plan.direction == "long"
            and int(primary.raw_score or 0) >= min_raw_score
        ):
            output[index] = (
                primary.plan,
                result.features.atr14,
                int(primary.score or 0),
                int(primary.raw_score or 0),
            )
    return output


def _simulate(symbol: str, bars: list[Bar], *, signal_index: int, plan, signal_atr: float, rule: ExitRule):
    entry_index = signal_index + 1
    if entry_index >= len(bars):
        return None
    entry_bar = bars[entry_index]
    if entry_bar.high < plan.entry:
        return None
    entry = max(float(plan.entry), entry_bar.open)
    initial_stop = max(float(plan.stop), entry - 3.0 * float(signal_atr))
    risk = entry - initial_stop
    if risk <= 0:
        return None
    active_stop = initial_stop
    highest_prior = entry
    tp1_hit = False
    turnover_pending = False
    max_exit = min(len(bars) - 1, entry_index + 32)

    for index in range(entry_index + 1, max_exit + 1):
        bar = bars[index]
        if turnover_pending:
            return _trade(symbol, bars, signal_index, entry_index, index, entry, bar.open, initial_stop, plan.target1, "turnover_next_open"), index

        if bar.low <= active_stop:
            fill = min(active_stop, bar.open)
            return _trade(symbol, bars, signal_index, entry_index, index, entry, fill, initial_stop, plan.target1, "protective_stop"), index

        if not tp1_hit and bar.high >= plan.target1:
            tp1_hit = True
        if tp1_hit:
            active_stop = max(active_stop, entry)
            ma5 = sum(item.close for item in bars[max(0, index - 4) : index + 1]) / min(5, index + 1)
            if bar.close < ma5:
                return _trade(symbol, bars, signal_index, entry_index, index, entry, bar.close, initial_stop, plan.target1, "post_tp1_ma5"), index
        else:
            favorable_r = (highest_prior - entry) / risk
            if favorable_r >= rule.breakeven_r:
                active_stop = max(active_stop, entry)
            if rule.lock_trigger_r is not None and favorable_r >= rule.lock_trigger_r:
                active_stop = max(active_stop, entry + rule.lock_profit_r * risk)
            if rule.atr_trigger_r is not None and favorable_r >= rule.atr_trigger_r:
                active_stop = max(active_stop, highest_prior - rule.atr_multiple * signal_atr)
            if rule.low5_trigger_r is not None and favorable_r >= rule.low5_trigger_r:
                prior_lows = [item.low for item in bars[max(entry_index, index - 5) : index]]
                if prior_lows:
                    active_stop = max(active_stop, min(prior_lows))

        if rule.turnover_threshold is not None and bar.turnover_rate > rule.turnover_threshold:
            turnover_pending = True
        highest_prior = max(highest_prior, bar.high)

    exit_bar = bars[max_exit]
    return _trade(symbol, bars, signal_index, entry_index, max_exit, entry, exit_bar.close, initial_stop, plan.target1, "timeout"), max_exit


def _trade(symbol, bars, signal_index, entry_index, exit_index, entry, exit_price, initial_stop, target1, outcome):
    risk = entry - initial_stop
    gross_r = (exit_price - entry) / risk
    cost_r = entry * 0.0012 / risk
    return Trade(
        symbol=symbol,
        signal_date=bars[signal_index].time.date().isoformat(),
        entry_date=bars[entry_index].time.date().isoformat(),
        exit_date=bars[exit_index].time.date().isoformat(),
        entry=round(entry, 4),
        exit=round(exit_price, 4),
        initial_stop=round(initial_stop, 4),
        target1=round(float(target1), 4),
        r_multiple=round(gross_r - cost_r, 4),
        pnl_pct=round((exit_price / entry - 1.0) * 100 - 0.12, 4),
        outcome=outcome,
    )


def _summary(rule: ExitRule, trades: list[Trade]) -> dict:
    ordered = sorted(trades, key=lambda item: (item.exit_date, item.symbol))
    rs = [item.r_multiple for item in ordered]
    wins = sum(value > 0 for value in rs)
    gross_win = sum(value for value in rs if value > 0)
    gross_loss = abs(sum(value for value in rs if value < 0))
    equity = peak = drawdown = 0.0
    compound = 1.0
    for item in ordered:
        equity += item.r_multiple
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
        compound *= max(0.01, 1.0 + item.r_multiple * 0.01)
    return {
        "rule": asdict(rule),
        "trades": len(ordered),
        "total_r": round(sum(rs), 3),
        "avg_r": round(sum(rs) / len(rs), 4) if rs else 0.0,
        "win_rate_pct": round(wins / len(rs) * 100, 2) if rs else 0.0,
        "max_drawdown_r": round(drawdown, 3),
        "profit_factor": round(gross_win / gross_loss, 3) if gross_loss else None,
        "one_pct_risk_compound_proxy_pct": round((compound - 1.0) * 100, 2),
        "turnover_exits": sum(item.outcome == "turnover_next_open" for item in ordered),
        "outcomes": {key: sum(item.outcome == key for item in ordered) for key in sorted({item.outcome for item in ordered})},
    }


def _portfolio_comparison(
    signals: list[dict],
    stocks_dir: Path,
    *,
    max_positions: int,
    daily_top: int,
) -> list[dict]:
    by_date: dict[str, list[dict]] = {}
    for signal in signals:
        by_date.setdefault(signal["signal_date"], []).append(signal)
    for rows in by_date.values():
        rows.sort(
            key=lambda item: (
                int(item["score"]),
                float(item["amount"]),
                float(item["plan"]["target1"] - item["plan"]["entry"]),
            ),
            reverse=True,
        )
    cache: dict[str, list[Bar]] = {}
    output: list[dict] = []
    for rule in (RULES[0], next(item for item in RULES if item.name == "low5_after_1R_turnover25")):
        open_positions: list[tuple[int, Trade]] = []
        trades: list[Trade] = []
        for signal_date in sorted(by_date):
            ordinal = datetime.fromisoformat(signal_date).date().toordinal()
            open_positions = [item for item in open_positions if item[0] >= ordinal]
            room = max_positions - len(open_positions)
            if room <= 0:
                continue
            for signal in by_date[signal_date][:daily_top]:
                if room <= 0:
                    break
                symbol = signal["symbol"]
                if any(trade.symbol == symbol for _, trade in open_positions):
                    continue
                bars = cache.get(symbol)
                if bars is None:
                    bars = _bars(pd.read_parquet(stocks_dir / f"{symbol}.parquet"))
                    cache[symbol] = bars
                index = next(
                    (i for i, bar in enumerate(bars) if bar.time.date().isoformat() == signal_date),
                    -1,
                )
                if index < 0:
                    continue
                p = signal["plan"]
                plan = type("Plan", (), p)()
                simulated = _simulate(
                    symbol,
                    bars,
                    signal_index=index,
                    plan=plan,
                    signal_atr=float(signal["atr14"]),
                    rule=rule,
                )
                if simulated is None:
                    continue
                trade, _ = simulated
                trades.append(trade)
                open_positions.append(
                    (datetime.fromisoformat(trade.exit_date).date().toordinal(), trade)
                )
                room -= 1
        summary = _summary(rule, trades)
        summary["scope"] = f"daily_top{daily_top}_max{max_positions}"
        output.append(summary)
    return output


def _bars(frame: pd.DataFrame) -> list[Bar]:
    frame = frame.sort_values("date")
    turnover = pd.to_numeric(frame.get("turnover", 0), errors="coerce").fillna(0.0)
    # This local dataset stores turnover as a ratio; platform Bar stores
    # percentage points to match East Money's f61/f168 convention.
    turnover_pct = turnover * 100.0 if turnover.max() <= 2.0 else turnover
    return [
        Bar(
            time=pd.Timestamp(row.date).to_pydatetime(),
            open=float(row.open),
            high=float(row.high),
            low=float(row.low),
            close=float(row.close),
            volume=float(row.volume),
            amount=float(row.amount),
            turnover_rate=float(turnover_pct.iloc[pos]),
        )
        for pos, row in enumerate(frame.itertuples(index=False))
        if all(math.isfinite(float(getattr(row, field))) and float(getattr(row, field)) > 0 for field in ("open", "high", "low", "close"))
    ]


def _first_index(bars: list[Bar], start: datetime) -> int:
    for index, bar in enumerate(bars):
        if bar.time >= start:
            return index
    return len(bars)


def _is_main_board(code: str) -> bool:
    return code.startswith(("000", "001", "002", "003", "600", "601", "603", "605"))


if __name__ == "__main__":
    main()
