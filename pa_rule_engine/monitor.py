from __future__ import annotations

import time
from collections.abc import Sequence
from datetime import datetime

from .config import AppConfig
from .report import print_result, print_scan_table, write_analysis_report
from .service import AnalysisService


class MarketMonitor:
    def __init__(self, config: AppConfig, service: AnalysisService | None = None) -> None:
        self.config = config
        self.service = service or AnalysisService(config)
        self._last_bar: dict[str, datetime] = {}
        self._last_alert: dict[str, tuple[str, str, float]] = {}

    def run(
        self,
        symbols: Sequence[str],
        *,
        timeframe: str | None = None,
        max_cycles: int | None = None,
    ) -> None:
        tf = timeframe or self.config.timeframe
        symbols = tuple(symbols)
        confirmation = self.service.confirmation_timeframe_for(tf)
        print(
            f"规则雷达启动：{len(symbols)} 个标的，执行周期={tf}，"
            f"确认周期={confirmation or '关闭'}，轮询={self.config.poll_seconds}s"
        )
        print("只在出现新的已收盘K线时重新分析；按 Ctrl+C 停止。")
        cycle = 0
        try:
            while max_cycles is None or cycle < max_cycles:
                cycle += 1
                updated = []
                errors: list[tuple[str, Exception]] = []
                for index, symbol in enumerate(symbols):
                    try:
                        main = self.service.fetch_main(symbol, timeframe=tf)
                        closed_bars = [
                            b for b in (main.bars or ()) if getattr(b, "closed", True)
                        ]
                        if not closed_bars:
                            continue
                        bar_time = max(b.time for b in closed_bars)
                        track_key = main.qualified_symbol or main.symbol or symbol
                        prev_bar = self._last_bar.get(track_key)
                        if prev_bar is not None and bar_time <= prev_bar:
                            continue
                        result = self.service.analyze_fetch(main, use_confirmation=True)
                        # Mark the bar handled only after the full analysis
                        # succeeds; transient HTF/network failures should retry.
                        self._last_bar[track_key] = bar_time
                        updated.append(result)
                        print_result(result, verbose=False)
                        write_analysis_report(
                            result,
                            self.config.reports_dir,
                            file_symbol=track_key,
                        )
                        self._alert_if_new(result, track_key=track_key)
                    except Exception as exc:  # noqa: BLE001
                        errors.append((symbol, exc))
                    if index + 1 < len(symbols):
                        time.sleep(self.config.request_delay_seconds)
                if updated:
                    print_scan_table(updated)
                for symbol, exc in errors:
                    print(f"[{symbol}] 数据/分析失败：{exc}")
                if not updated and cycle % max(1, int(300 / max(1, self.config.poll_seconds))) == 0:
                    print(f"[{datetime.now():%H:%M:%S}] 雷达运行正常，尚无新收盘K线。")
                if max_cycles is None or cycle < max_cycles:
                    time.sleep(max(3, self.config.poll_seconds))
        except KeyboardInterrupt:
            print("\n规则雷达已停止。")

    def _alert_if_new(self, result, *, track_key: str | None = None) -> None:
        alert_key = track_key or result.symbol
        if not result.opportunity or not result.primary.plan:
            self._last_alert.pop(alert_key, None)
            return
        plan = result.primary.plan
        signature = (result.primary.strategy, plan.direction, plan.entry)
        if self._last_alert.get(alert_key) == signature:
            return
        self._last_alert[alert_key] = signature
        print(
            f"\n>>> 新下单候选：{result.symbol} {result.name} "
            f"{'做多' if plan.direction == 'long' else '做空'} "
            f"{result.primary.score}分 入场={plan.entry} 止损={plan.stop} <<<"
        )
        if self.config.beep_on_opportunity:
            try:
                import winsound

                winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
            except (ImportError, RuntimeError):
                print("\a", end="", flush=True)
