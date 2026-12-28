from __future__ import annotations

import threading
import time
from collections.abc import Sequence
from dataclasses import replace

from .config import AppConfig
from .data import CsvProvider, EastMoneyProvider, FetchResult, _qualified_symbol, normalize_symbol
from .engine import RuleEngine
from .models import AnalysisResult


class AnalysisService:
    def __init__(
        self,
        config: AppConfig,
        *,
        provider: EastMoneyProvider | None = None,
    ) -> None:
        self.config = config
        self.provider = provider or EastMoneyProvider()
        self.engine = RuleEngine(config.rules)
        self._thread_local = threading.local()

    @property
    def _last_scan_symbols(self) -> tuple[str, ...]:
        tl = getattr(self, "_thread_local", None)
        if tl is None:
            return ()
        val = getattr(tl, "last_scan_symbols", ())
        return val if isinstance(val, tuple) else ()

    @_last_scan_symbols.setter
    def _last_scan_symbols(self, value: Sequence[str]) -> None:
        tl = getattr(self, "_thread_local", None)
        if tl is None:
            tl = self.__dict__.setdefault("_thread_local", threading.local())
        tl.last_scan_symbols = tuple(value)

    def fetch_main(self, symbol: str, *, timeframe: str | None = None, bars: int | None = None) -> FetchResult:
        main = self.provider.fetch(
            symbol,
            timeframe or self.config.timeframe,
            bars=self.config.bars if bars is None else bars,
            adjust=self.config.adjust,
            closed_only=self.config.closed_bars_only,
        )
        if isinstance(main, FetchResult) and not main.qualified_symbol:
            code = normalize_symbol(symbol)
            qualified = _qualified_symbol(symbol, code or main.symbol) if code else ""
            if qualified:
                main = replace(main, qualified_symbol=qualified)
        return main

    def analyze_symbol(
        self,
        symbol: str,
        *,
        timeframe: str | None = None,
        bars: int | None = None,
        use_confirmation: bool = True,
    ) -> AnalysisResult:
        main = self.fetch_main(symbol, timeframe=timeframe, bars=bars)
        if isinstance(main, FetchResult) and not main.qualified_symbol:
            code = normalize_symbol(symbol)
            qualified = _qualified_symbol(symbol, code or main.symbol) if code else ""
            if qualified:
                main = replace(main, qualified_symbol=qualified)
        return self.analyze_fetch(main, use_confirmation=use_confirmation)

    def analyze_fetch(self, main: FetchResult, *, use_confirmation: bool = True) -> AnalysisResult:
        higher_bars = None
        confirmation = self.confirmation_timeframe_for(main.timeframe) if use_confirmation else None
        if confirmation:
            fetch_symbol = getattr(main, "qualified_symbol", "") or main.symbol
            higher = self.provider.fetch(
                fetch_symbol,
                confirmation,
                bars=max(self.config.rules.min_bars, min(self.config.bars, 140)),
                adjust=self.config.adjust,
                closed_only=self.config.closed_bars_only,
            )
            higher_bars = higher.bars
        return self.engine.analyze(
            symbol=main.symbol,
            name=main.name,
            timeframe=main.timeframe,
            bars=main.bars,
            higher_bars=higher_bars,
            source=main.source,
        )

    def confirmation_timeframe_for(self, main_timeframe: str) -> str | None:
        rank = {"5m": 5, "15m": 15, "30m": 30, "60m": 60, "1d": 1440}
        configured = self.config.confirmation_timeframe
        if configured and rank.get(configured, 0) > rank.get(main_timeframe, 0):
            return configured
        return {"5m": "30m", "15m": "60m", "30m": "60m", "60m": "1d", "1d": None}.get(
            main_timeframe
        )

    def analyze_csv(
        self,
        path: str,
        *,
        symbol: str,
        timeframe: str,
        bars: int | None = None,
    ) -> AnalysisResult:
        fetched = CsvProvider().fetch(path, symbol=symbol, timeframe=timeframe, bars=bars)
        return self.engine.analyze(
            symbol=fetched.symbol,
            name=fetched.name,
            timeframe=fetched.timeframe,
            bars=fetched.bars,
            source=fetched.source,
        )

    def scan(
        self,
        symbols: Sequence[str],
        *,
        timeframe: str | None = None,
        use_confirmation: bool = True,
    ) -> tuple[list[AnalysisResult], list[tuple[str, Exception]]]:
        results: list[AnalysisResult] = []
        succeeded_symbols: list[str] = []
        errors: list[tuple[str, Exception]] = []
        for index, symbol in enumerate(symbols):
            try:
                results.append(
                    self.analyze_symbol(
                        symbol,
                        timeframe=timeframe,
                        use_confirmation=use_confirmation,
                    )
                )
                succeeded_symbols.append(symbol)
            except Exception as exc:  # noqa: BLE001
                errors.append((symbol, exc))
            if index + 1 < len(symbols):
                time.sleep(self.config.request_delay_seconds)
        self._last_scan_symbols = tuple(succeeded_symbols)
        return results, errors
