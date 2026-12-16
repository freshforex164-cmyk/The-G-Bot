"""Market data preparation and rolling candidate history buffer.

Preloads and maintains rolling closed-candle history for top candidate assets,
allowing instant strategy state seeding on switch and avoiding redundant broker calls."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from data.candles import Candle

MAX_CANDIDATE_ASSETS = 8
BUFFER_LOOKBACK_CANDLES = 60
CACHE_MAX_AGE_SECONDS = 60.0


class CandidateMarketBuffer:
    """Bounded rolling closed-candle buffer for candidate assets."""

    def __init__(self, max_assets: int = MAX_CANDIDATE_ASSETS, max_candles: int = BUFFER_LOOKBACK_CANDLES):
        self._max_assets = max_assets
        self._max_candles = max_candles
        self._histories: dict[str, tuple[Candle, ...]] = {}
        self._updated_at: dict[str, float] = {}

    def get(self, symbol: str, now: float, max_age: float = CACHE_MAX_AGE_SECONDS) -> tuple[Candle, ...] | None:
        """Return cached closed candles if fresh and sufficiently populated."""
        candles = self._histories.get(symbol)
        at = self._updated_at.get(symbol, 0.0)
        if candles and len(candles) >= 30 and (now - at) <= max_age:
            return candles
        return None

    def store(self, symbol: str, candles: Sequence[Candle], now: float) -> None:
        """Store validated closed candles for symbol, keeping buffer bounded."""
        if not candles:
            return
        if len(self._histories) >= self._max_assets and symbol not in self._histories:
            oldest = min(self._updated_at, key=self._updated_at.get)
            self._histories.pop(oldest, None)
            self._updated_at.pop(oldest, None)
        self._histories[symbol] = tuple(candles[-self._max_candles:])
        self._updated_at[symbol] = now

    def update_closed(self, symbol: str, candle: Candle, now: float) -> None:
        """Append a newly closed candle to symbol's buffer."""
        curr = list(self._histories.get(symbol, ()))
        if not curr or curr[-1].time < candle.time:
            curr.append(candle)
            self._histories[symbol] = tuple(curr[-self._max_candles:])
            self._updated_at[symbol] = now

    def warm_history_for(self, symbol: str) -> tuple[Candle, ...] | None:
        return self._histories.get(symbol)

    def clear(self) -> None:
        self._histories.clear()
        self._updated_at.clear()
