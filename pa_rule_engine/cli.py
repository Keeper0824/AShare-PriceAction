from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Sequence
import math
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

from .backtest import run_backtest
from .config import AppConfig, SUPPORTED_TIMEFRAMES, load_config, validate_config
from .data import CsvProvider, DataError, _qualified_symbol, normalize_symbol
from .monitor import MarketMonitor
from .market import MarketWideScanner
from .market_monitor import MarketWideMonitor
from .report import (
    print_backtest,
    print_market_scan,
    print_result,
    print_scan_table,
    write_analysis_report,
    write_backtest_report,
    write_market_scan_report,
)
from .rules import STRATEGY_REGISTRY
from .service import AnalysisService


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="PA Rule Engine",
        description="本地确定性价格行为分析、扫描、监控与回测工具",
    )
    parser.add_argument("--config", default="config.json", help="配置文件路径")
    sub = parser.add_subparsers(dest="command", required=True)

    analyze = sub.add_parser("analyze", help="立即分析一个标的")
    analyze.add_argument("symbol", help="A股代码，例如 600519")
    analyze.add_argument("--timeframe", choices=SUPPORTED_TIMEFRAMES)
    analyze.add_argument("--bars", type=int)
    analyze.add_argument("--csv", help="改从本地CSV读取K线")
    analyze.add_argument("--no-htf", action="store_true", help="关闭高周期确认")
    analyze.add_argument("--no-save", action="store_true", help="不保存JSON/Markdown报告")

    scan = sub.add_parser("scan", help="扫描自选池或指定代码列表")
    scan.add_argument("symbols", nargs="*", help="留空则读取配置 watchlist")
    scan.add_argument("--timeframe", choices=SUPPORTED_TIMEFRAMES)
    scan.add_argument("--no-htf", action="store_true")
    scan.add_argument("--details", action="store_true", help="逐只打印完整解释")

    monitor = sub.add_parser("monitor", help="实时轮询，仅在新收盘K线出现时分析")
    monitor.add_argument("symbols", nargs="*", help="留空则读取配置 watchlist")
    monitor.add_argument("--timeframe", choices=SUPPORTED_TIMEFRAMES)
    monitor.add_argument("--poll", type=int, help="轮询秒数")

    market_scan = sub.add_parser("market-scan", help="扫描全部沪深主板并输出最佳进场机会")
    market_scan.add_argument("--timeframe", choices=SUPPORTED_TIMEFRAMES)
    market_scan.add_argument("--top", type=int, help="输出前N名，默认读取配置")
    market_scan.add_argument("--workers", type=int, help="并发数，默认读取配置")
    market_scan.add_argument("--limit", type=int, help="只扫前N只，用于测试接口")

    market_monitor = sub.add_parser("market-monitor", help="循环扫描全部主板并输出Top N")
    market_monitor.add_argument("--timeframe", choices=SUPPORTED_TIMEFRAMES)
    market_monitor.add_argument("--top", type=int, help="输出前N名")
    market_monitor.add_argument("--interval", type=int, help="每轮起始间隔秒数")
    market_monitor.add_argument("--workers", type=int, help="并发数")
    market_monitor.add_argument("--limit", type=int, help="只扫前N只，用于测试接口")

    dashboard = sub.add_parser("dashboard", help="启动本地模拟交易Web看板")
    dashboard.add_argument("--host", default="127.0.0.1", help="监听地址，默认仅本机")
    dashboard.add_argument("--port", type=int, default=8765, help="监听端口")
    dashboard.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")

    backtest = sub.add_parser("backtest", help="对规则做基础历史回测")
    backtest.add_argument("symbol", help="A股代码或CSV标识")
    backtest.add_argument("--timeframe", choices=SUPPORTED_TIMEFRAMES)
    backtest.add_argument("--bars", type=int, default=1000)
    backtest.add_argument("--csv", help="从本地CSV回测")
    backtest.add_argument("--max-hold", type=int, default=32, help="最大持有K线数")
    backtest.add_argument(
        "--cost-bps", type=float, default=12.0, help="每笔往返总摩擦成本，默认12个基点"
    )
    backtest.add_argument(
        "--cost-r", type=float, default=0.0, help="额外固定成本，单位R（兼容旧参数）"
    )
    backtest.add_argument(
        "--partial-exit", type=float, default=0.5, help="TP1退出比例，默认0.5"
    )
    backtest.add_argument(
        "--breakeven-trigger-r",
        type=float,
        default=1.5,
        help="达到多少R后将剩余止损移至成本，默认1.5R",
    )
    backtest.add_argument(
        "--no-t1", action="store_true", help="关闭A股T+1限制，仅用于特殊市场或对照测试"
    )

    sub.add_parser("strategies", help="列出内置策略模块")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        config = load_config(args.config)
        if args.command == "strategies":
            for key, strategy in STRATEGY_REGISTRY.items():
                print(f"{key:<28} {strategy.__class__.__name__}")
            return 0
        return _dispatch(args, config)
    except (DataError, ValueError, OSError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2


def _dispatch(args, config: AppConfig) -> int:
    _validate_cli_overrides(args)
    requested_timeframe = getattr(args, "timeframe", None)
    if args.command in {"market-scan", "market-monitor"}:
        timeframe = requested_timeframe or config.market_scan.timeframe
    else:
        timeframe = requested_timeframe or config.timeframe
    if getattr(args, "poll", None) is not None:
        config = replace(config, poll_seconds=args.poll)
    validate_config(config)
    service = AnalysisService(config)

    if args.command == "analyze":
        if args.csv:
            result = service.analyze_csv(
                args.csv,
                symbol=args.symbol,
                timeframe=timeframe,
                bars=args.bars,
            )
        else:
            result = service.analyze_symbol(
                args.symbol,
                timeframe=timeframe,
                bars=args.bars,
                use_confirmation=not args.no_htf,
            )
        print_result(result)
        if not args.no_save:
            json_path, md_path = write_analysis_report(
                result,
                config.reports_dir,
                file_symbol=_report_file_symbol(args.symbol, result.symbol),
            )
            print(f"\n报告已保存：{json_path} | {md_path}")
        return 0

    if args.command == "scan":
        symbols = tuple(args.symbols or config.watchlist)
        if not symbols:
            raise ValueError("扫描列表为空")
        results, errors = service.scan(
            symbols,
            timeframe=timeframe,
            use_confirmation=not args.no_htf,
        )
        print_scan_table(results)
        if args.details:
            for result in results:
                print_result(result)
        file_symbols = _resolve_scan_file_symbols(
            symbols,
            results,
            errors,
            getattr(service, "_last_scan_symbols", None),
        )
        for file_sym, result in zip(file_symbols, results):
            write_analysis_report(
                result,
                config.reports_dir,
                file_symbol=file_sym,
            )
        for symbol, exc in errors:
            print(f"[{symbol}] 失败：{exc}", file=sys.stderr)
        opportunities = sum(result.opportunity for result in results)
        print(f"\n扫描完成：成功={len(results)} 失败={len(errors)} 下单候选={opportunities}")
        return 1 if errors and not results else 0

    if args.command == "monitor":
        symbols = tuple(args.symbols or config.watchlist)
        if not symbols:
            raise ValueError("监控列表为空")
        MarketMonitor(config, service).run(symbols, timeframe=timeframe)
        return 0

    if args.command == "market-scan":
        result = MarketWideScanner(config, service).scan(
            timeframe=timeframe,
            top_n=args.top,
            workers=args.workers,
            max_symbols=args.limit,
        )
        print_market_scan(result)
        json_path, md_path = write_market_scan_report(result, config.reports_dir)
        print(f"\n排行榜已保存：{json_path} | {md_path}")
        return 0 if result.analyzed else 2

    if args.command == "market-monitor":
        MarketWideMonitor(config, MarketWideScanner(config, service)).run(
            timeframe=timeframe,
            top_n=args.top,
            interval_seconds=args.interval,
            workers=args.workers,
            max_symbols=args.limit,
        )
        return 0

    if args.command == "dashboard":
        from .dashboard import run_dashboard

        run_dashboard(
            config,
            host=args.host,
            port=args.port,
            open_browser=not args.no_browser,
        )
        return 0

    if args.command == "backtest":
        if args.csv:
            fetched = CsvProvider().fetch(
                args.csv,
                symbol=args.symbol,
                timeframe=timeframe,
                bars=args.bars,
            )
        else:
            fetched = service.fetch_main(args.symbol, timeframe=timeframe, bars=args.bars)
        result = run_backtest(
            symbol=getattr(fetched, "qualified_symbol", "") or fetched.symbol,
            timeframe=timeframe,
            bars=fetched.bars,
            engine=service.engine,
            max_hold_bars=args.max_hold,
            cost_r=args.cost_r,
            cost_bps=args.cost_bps,
            partial_exit=args.partial_exit,
            breakeven_trigger_r=args.breakeven_trigger_r,
            enforce_t1=not args.no_t1,
        )
        print_backtest(result)
        path = write_backtest_report(
            result,
            config.reports_dir,
            file_symbol=_report_file_symbol(args.symbol, result.symbol),
        )
        print(f"  明细：{path}")
        return 0

    raise ValueError(f"未知命令：{args.command}")


def _parse_symbol_parts(symbol: str | None) -> tuple[str, str]:
    """Return (exchange, code6) where exchange is 'sh'/'sz'/'bj'/'' and code6 is 6 digits or ''."""
    raw = str(symbol or "").strip()
    if not raw:
        return "", ""
    code = normalize_symbol(raw)
    if not code:
        return "", ""
    qualified = _qualified_symbol(raw, code)
    if len(qualified) == 8 and qualified[:2] in ("sh", "sz", "bj") and qualified[2:].isdigit():
        return qualified[:2], qualified[2:]
    if len(qualified) == 6 and qualified.isdigit():
        return "", qualified
    return "", ""


def _symbols_compatible(raw_symbol: str | None, result_symbol: str | None) -> bool:
    """Return True only when raw_symbol and result_symbol refer to the same security."""
    raw_s = str(raw_symbol or "").strip()
    res_s = str(result_symbol or "").strip()
    if not raw_s or not res_s:
        return False
    raw_exch, raw_code = _parse_symbol_parts(raw_s)
    res_exch, res_code = _parse_symbol_parts(res_s)
    if not raw_code or not res_code:
        return not raw_code and not res_code and raw_s.lower() == res_s.lower()
    if raw_code != res_code:
        return False
    if res_exch and raw_exch != res_exch:
        return False
    return True


def _resolve_scan_file_symbols(
    symbols: Sequence[str],
    results: Sequence[Any],
    errors: Sequence[tuple[str, Exception]],
    last_scan_symbols: Any,
) -> list[str | None]:
    """Pair scan results with exchange-qualified report stems without fabricating swapped mappings."""
    sym_counts = Counter(symbols)
    if (
        isinstance(last_scan_symbols, tuple)
        and len(last_scan_symbols) == len(results)
    ):
        last_counts = Counter(last_scan_symbols)
        if all(last_counts[s] <= sym_counts[s] for s in last_counts) and all(
            _symbols_compatible(raw_sym, result.symbol)
            for raw_sym, result in zip(last_scan_symbols, results)
        ):
            return [
                _report_file_symbol(raw_sym, result.symbol)
                for raw_sym, result in zip(last_scan_symbols, results)
            ]
    err_counts = Counter(sym for sym, _exc in errors)
    if len(symbols) == len(results) + len(errors) and all(
        err_counts[s] == sym_counts[s] for s in err_counts
    ):
        matched = [raw_sym for raw_sym in symbols if raw_sym not in err_counts]
        if len(matched) == len(results) and all(
            _symbols_compatible(raw_sym, result.symbol)
            for raw_sym, result in zip(matched, results)
        ):
            return [
                _report_file_symbol(raw_sym, result.symbol)
                for raw_sym, result in zip(matched, results)
            ]

    def _sym_key(sym: str) -> str:
        norm = normalize_symbol(sym)
        if len(norm) >= 6 and norm[-6:].isdigit():
            return norm[-6:]
        return str(sym or "").strip().lower()

    file_syms_by_key: dict[str, set[str | None]] = {}
    for raw_sym in symbols:
        k = _sym_key(raw_sym)
        file_syms_by_key.setdefault(k, set()).add(_report_file_symbol(raw_sym, k))

    resolved: list[str | None] = []
    for result in results:
        direct = _report_file_symbol(result.symbol, result.symbol)
        if direct is not None:
            resolved.append(direct)
            continue
        candidates = file_syms_by_key.get(_sym_key(result.symbol), set())
        resolved.append(next(iter(candidates)) if len(candidates) == 1 else None)
    return resolved


def _report_file_symbol(raw_symbol: str | None, result_symbol: str) -> str | None:
    """Return an exchange-qualified report stem only when input carries sh/sz/bj and matches result_symbol."""
    raw = str(raw_symbol or "").strip()
    if not raw or not _symbols_compatible(raw, result_symbol):
        return None
    code = normalize_symbol(raw)
    if code:
        qualified = _qualified_symbol(raw, code)
        if qualified.startswith(("sh", "sz", "bj")):
            return qualified
    return None


def _validate_cli_overrides(args) -> None:
    poll = getattr(args, "poll", None)
    port = getattr(args, "port", None)
    top = getattr(args, "top", None)
    workers = getattr(args, "workers", None)
    interval = getattr(args, "interval", None)
    limit = getattr(args, "limit", None)
    bars = getattr(args, "bars", None)
    max_hold = getattr(args, "max_hold", None)
    cost_r = getattr(args, "cost_r", None)
    cost_bps = getattr(args, "cost_bps", None)
    partial_exit = getattr(args, "partial_exit", None)
    breakeven_trigger_r = getattr(args, "breakeven_trigger_r", None)
    if poll is not None and (isinstance(poll, bool) or not isinstance(poll, int) or poll < 3):
        raise ValueError("--poll 不能小于 3 秒")
    if port is not None and (
        isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535
    ):
        raise ValueError("--port 必须在 1~65535")
    if top is not None and (isinstance(top, bool) or not isinstance(top, int) or top < 1):
        raise ValueError("--top 必须至少为 1")
    if workers is not None and (isinstance(workers, bool) or not isinstance(workers, int) or not 1 <= workers <= 64):
        raise ValueError("--workers 必须在 1~64")
    if interval is not None and (isinstance(interval, bool) or not isinstance(interval, int) or interval < 3):
        raise ValueError("--interval 不能小于 3 秒")
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 1):
        raise ValueError("--limit 必须至少为 1")
    if bars is not None and (isinstance(bars, bool) or not isinstance(bars, int) or bars < 1):
        raise ValueError("--bars 必须至少为 1")
    if max_hold is not None and (isinstance(max_hold, bool) or not isinstance(max_hold, int) or max_hold < 1):
        raise ValueError("--max-hold 必须至少为 1")
    if cost_r is not None and (
        isinstance(cost_r, bool)
        or not isinstance(cost_r, (int, float))
        or not math.isfinite(cost_r)
        or cost_r < 0
    ):
        raise ValueError("--cost-r 必须为非负有限数值")
    if cost_bps is not None and (
        isinstance(cost_bps, bool)
        or not isinstance(cost_bps, (int, float))
        or not math.isfinite(cost_bps)
        or cost_bps < 0
    ):
        raise ValueError("--cost-bps 必须为非负有限数值")
    if partial_exit is not None and (
        isinstance(partial_exit, bool)
        or not isinstance(partial_exit, (int, float))
        or not math.isfinite(partial_exit)
        or not 0 <= partial_exit < 1
    ):
        raise ValueError("--partial-exit 必须在0（含）和1之间")
    if breakeven_trigger_r is not None and (
        isinstance(breakeven_trigger_r, bool)
        or not isinstance(breakeven_trigger_r, (int, float))
        or not math.isfinite(breakeven_trigger_r)
        or breakeven_trigger_r <= 0
    ):
        raise ValueError("--breakeven-trigger-r 必须为大于0的有限数值")
