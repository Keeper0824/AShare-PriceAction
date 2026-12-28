from __future__ import annotations

import time
from datetime import datetime

from .config import AppConfig
from .market import MarketScanResult, MarketWideScanner, _validate_positive_int
from .report import print_market_scan, write_market_scan_report


class MarketWideMonitor:
    def __init__(self, config: AppConfig, scanner: MarketWideScanner | None = None) -> None:
        self.config = config
        self.scanner = scanner or MarketWideScanner(config)
        self._last_bar: datetime | None = None
        self._last_signature: tuple[tuple[str, str, float], ...] = ()

    def run(
        self,
        *,
        timeframe: str | None = None,
        top_n: int | None = None,
        interval_seconds: int | None = None,
        workers: int | None = None,
        max_symbols: int | None = None,
        max_cycles: int | None = None,
    ) -> None:
        tf = timeframe or self.config.market_scan.timeframe
        top = _validate_positive_int(
            "top_n", self.config.market_scan.top_n if top_n is None else top_n
        )
        interval = _validate_positive_int(
            "interval_seconds",
            self.config.market_scan.interval_seconds
            if interval_seconds is None
            else interval_seconds,
        )
        if workers is not None:
            workers = _validate_positive_int("workers", workers)
        if max_symbols is not None:
            max_symbols = _validate_positive_int("max_symbols", max_symbols)
        print(
            f"全主板循环雷达启动：周期={tf}，Top {top}，检查间隔={interval}s。"
        )
        print("每轮扫描后保存排行榜；按 Ctrl+C 停止。")
        cycle = 0
        try:
            while max_cycles is None or cycle < max_cycles:
                cycle += 1
                cycle_started = time.monotonic()
                try:
                    if cycle > 1 and not self.config.market_scan.rescan_same_bar:
                        latest = self.scanner.latest_closed_bar_time(tf)
                        if self._last_bar is not None and latest <= self._last_bar:
                            print(
                                f"\n[{datetime.now():%Y-%m-%d %H:%M:%S}] "
                                f"最新已收盘 {tf} K线仍为 {latest:%Y-%m-%d %H:%M}，跳过全量重扫。"
                            )
                            result = None
                        else:
                            result = self._scan(tf, top, workers, max_symbols, cycle)
                    else:
                        result = self._scan(tf, top, workers, max_symbols, cycle)
                    if (
                        result is not None
                        and result.bar_time is not None
                        and result.universe_size > 0
                        and (result.analyzed / result.universe_size) >= 0.95
                    ):
                        self._last_bar = result.bar_time
                except Exception as exc:  # noqa: BLE001
                    print(f"[{datetime.now():%H:%M:%S}] 本轮失败：{exc}；到下一检查点自动重试。")
                if max_cycles is not None and cycle >= max_cycles:
                    break
                elapsed = time.monotonic() - cycle_started
                wait = max(3.0, interval - elapsed)
                print(f"下一轮约在 {wait:.0f} 秒后开始。")
                time.sleep(wait)
        except KeyboardInterrupt:
            print("\n全主板循环雷达已停止。")

    def _scan(
        self,
        timeframe: str,
        top_n: int,
        workers: int | None,
        max_symbols: int | None,
        cycle: int,
    ) -> MarketScanResult:
        print(f"\n[{datetime.now():%Y-%m-%d %H:%M:%S}] 开始第 {cycle} 轮全市场扫描")
        result = self.scanner.scan(
            timeframe=timeframe,
            top_n=top_n,
            workers=workers,
            max_symbols=max_symbols,
        )
        print_market_scan(result)
        paths = write_market_scan_report(result, self.config.reports_dir)
        print(f"排行榜已保存：{paths[0]} | {paths[1]}")
        self._alert_if_changed(result)
        return result

    def _alert_if_changed(self, result: MarketScanResult) -> None:
        signature = tuple(
            (item.result.symbol, item.result.primary.plan.direction, item.result.primary.plan.entry)
            for item in result.opportunities
            if item.result.primary.plan is not None
        )
        if signature == self._last_signature:
            return
        self._last_signature = signature
        if not signature or not self.config.beep_on_opportunity:
            return
        try:
            import winsound

            winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
        except (ImportError, RuntimeError):
            print("\a", end="", flush=True)
