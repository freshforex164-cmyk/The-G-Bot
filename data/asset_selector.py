"""Adaptive best-asset scoring: payout >= 80% first, then trend structure and candle rhythm
over the last ~20 closed 1-minute candles. Pure functions, no broker access."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from data.candles import Candle

MIN_PAYOUT = 80
LOOKBACK = 20


@dataclass(frozen=True)
class AssetScore:
    asset_id: str
    name: str
    payout: int
    trend: int        # 0-40
    rhythm: int       # 0-40
    payout_points: int  # 0-20
    total: int        # 0-100


def score_candles(candles: Sequence[Candle], payout: float) -> tuple[int, int, int, int]:
    """(trend, rhythm, payout_points, total). Payout under 80% or too little history scores 0."""
    if isinstance(payout, bool) or not isinstance(payout, (int, float)) or not MIN_PAYOUT <= payout <= 100:
        return 0, 0, 0, 0
    p = int(payout)
    payout_points = min(20, (p - MIN_PAYOUT))
    recent = list(candles)[-LOOKBACK:]
    n = len(recent)
    if n < 8:
        return 0, 0, payout_points, 0
    ups = downs = 0
    for prev, cur in zip(recent, recent[1:]):
        if cur.high > prev.high and cur.low > prev.low:
            ups += 1
        elif cur.high < prev.high and cur.low < prev.low:
            downs += 1
    structure = max(ups, downs) / (n - 1)                       # share of HH/HL (or LL/LH) steps
    span = max(c.high for c in recent) - min(c.low for c in recent)
    displacement = abs(recent[-1].close - recent[0].open) / span if span > 0 else 0.0
    trend = round(min(40.0, structure * 25 + displacement * 15))
    direction = 1 if recent[-1].close >= recent[0].open else -1
    bodies, with_trend, flips = [], 0, 0
    last = 0
    for c in recent:
        rng = c.high - c.low
        bodies.append(abs(c.close - c.open) / rng if rng > 0 else 0.0)
        d = (c.close > c.open) - (c.close < c.open)
        if d == direction:
            with_trend += 1
        if d and last and d != last:
            flips += 1
        if d:
            last = d
    body_quality = sum(bodies) / n                               # clean bodies, not wick-dominated
    continuation = with_trend / n                                # most candles follow the trend
    # Pullbacks are allowed: some flips are healthy; alternating every candle is chop.
    flip_ratio = flips / (n - 1)
    rhythm_shape = 1.0 if 0.1 <= flip_ratio <= 0.45 else (0.6 if flip_ratio < 0.1 else max(0.0, 1.0 - (flip_ratio - 0.45) * 2))
    rhythm = round(min(40.0, body_quality * 15 + continuation * 15 + rhythm_shape * 10))
    return trend, rhythm, payout_points, min(100, trend + rhythm + payout_points)


def best_asset(scores: Sequence[AssetScore], minimum_total: int = 45) -> AssetScore | None:
    """Highest total wins; ties go to the higher payout. Below ``minimum_total`` means choppy everywhere."""
    good = [s for s in scores if s.payout >= MIN_PAYOUT and s.total >= minimum_total]
    return max(good, key=lambda s: (s.total, s.payout), default=None)
