from __future__ import annotations

import time
from collections.abc import Sequence

from .config import AppConfig
from .data import CsvProvider, EastMoneyProvider, FetchResult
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

    def fetch_main(self, symbol: str, *, timeframe: str | None = None, bars: int | None = None) -> FetchResult:
        return self.provider.fetch(
            symbol,
            timeframe or self.config.timeframe,
            bars=bars or self.config.bars,
            adjust=self.config.adjust,
            closed_only=self.config.closed_bars_only,
        )

    def analyze_symbol(
        self,
        symbol: str,
        *,
        timeframe: str | None = None,
        bars: int | None = None,
        use_confirmation: bool = True,
    ) -> AnalysisResult:
        main = self.fetch_main(symbol, timeframe=timeframe, bars=bars)
        return self.analyze_fetch(main, use_confirmation=use_confirmation)

    def analyze_fetch(self, main: FetchResult, *, use_confirmation: bool = True) -> AnalysisResult:
        higher_bars = None
        confirmation = self.confirmation_timeframe_for(main.timeframe) if use_confirmation else None
        if confirmation:
            higher = self.provider.fetch(
                main.symbol,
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
            except Exception as exc:  # noqa: BLE001
                errors.append((symbol, exc))
            if index + 1 < len(symbols):
                time.sleep(self.config.request_delay_seconds)
        return results, errors
