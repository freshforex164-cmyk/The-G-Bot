"""Read-only menu recommendations from observed closed candles, never trade decisions.

No history means no badge. A score measures recent structural cleanliness, not
win probability; it cannot influence strategy state, subscriptions or orders.
"""
from __future__ import annotations

from dataclasses import dataclass
from math import isfinite
from typing import Sequence

from data.candles import Candle

MIN_HISTORY = 20
MAX_HISTORY = 60
MAX_AGE_SECONDS = 300


@dataclass(frozen=True)
class PatternQuality:
    score: float
    samples: int
    structures: int

    @property
    def recommended(self) -> bool:
        return self.score >= 60 and self.structures >= 2


def pattern_quality(candles: Sequence[Candle], now: float) -> PatternQuality | None:
    """Score directionality, decisive bodies and repeated clean structures.

    Require contiguous one-minute observations and a recent close. Consolidation,
    dojis and alternating noise never receive a recommendation.
    """
    bars = tuple(candles[-MAX_HISTORY:])
    if len(bars) < MIN_HISTORY or not isfinite(now):
        return None
    if not 0 <= now - (bars[-1].time + 60) <= MAX_AGE_SECONDS:
        return None
    if any(b.time - a.time != 60 for a, b in zip(bars, bars[1:])):
        return None
    for b in bars:
        if not all(isfinite(float(v)) for v in (b.open, b.high, b.low, b.close)):
            return None
        if b.low > min(b.open, b.close) or b.high < max(b.open, b.close) or b.high <= b.low:
            return None
    drift = bars[-1].close - bars[0].close
    travel = sum(abs(b.close - a.close) for a, b in zip(bars, bars[1:]))
    efficiency = abs(drift) / travel if travel else 0
    body_quality = sum(abs(b.close - b.open) / (b.high - b.low) for b in bars) / len(bars)
    if efficiency < 0.35 or body_quality < 0.55:
        return PatternQuality(0, len(bars), 0)
    trend = 1 if drift > 0 else -1
    directions = [1 if b.close > b.open else -1 if b.close < b.open else 0 for b in bars]
    structures = 0
    run_direction, run_length = 0, 0
    for direction in directions:
        if direction == run_direction:
            run_length += 1
            continue
        if run_direction == -trend and run_length >= 2 and direction == trend:
            structures += 1
        elif run_direction == trend and run_length >= 3:
            structures += 1
        run_direction, run_length = direction, 1
    if run_direction == trend and run_length >= 3:
        structures += 1
    score = 100 * (0.5 * efficiency + 0.3 * body_quality + 0.2 * min(structures / 3, 1))
    return PatternQuality(round(score, 1), len(bars), structures)


def recommended_symbols(pairs: dict, now: float) -> frozenset[str]:
    """Inspect existing scanner history only; no fetch or strategy evaluation."""
    result = set()
    for symbol, state in tuple(pairs.items()):
        history = getattr(getattr(state, "candles", None), "closed", ())
        quality = pattern_quality(tuple(history), now)
        if quality is not None and quality.recommended:
            result.add(symbol)
    return frozenset(result)