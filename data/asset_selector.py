"""Adaptive best-asset scoring: Strategy Compatibility Score (SCS) measuring how suitable an asset's
recent closed 1-minute market behaviour is for G BOT's price-action trading strategy.

Evaluates trend structure, pullback quality, continuation quality, candle quality, market rhythm,
and volatility extension, with payout >= 80% as eligibility and ranking tiebreaker.
Pure functions, no broker access."""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Sequence

from data.candles import Candle

MIN_PAYOUT = 80
LOOKBACK = 20


@dataclass(frozen=True)
class StrategyCompatibilityScore:
    trend_structure: int          # 0-20
    pullback_quality: int         # 0-20
    continuation_quality: int     # 0-15
    candle_quality: int           # 0-15
    market_rhythm: int            # 0-10
    volatility_quality: int       # 0-10
    payout_points: int            # 0-10
    total: int                    # 0-100
    compatible: bool
    reason: str
    breakdown: dict[str, int]


@dataclass(frozen=True)
class AssetScore:
    asset_id: str
    name: str
    payout: int
    trend: int        # 0-40 legacy mapping
    rhythm: int       # 0-40 legacy mapping
    payout_points: int  # 0-20 legacy mapping
    total: int        # 0-100
    details: dict = field(default_factory=dict)


class ScoredCandles(tuple):
    """Subclasses tuple for 100% backward-compatible (trend, rhythm, payout_points, total) unpacking,
    while exposing full Strategy Compatibility Score attributes and breakdown."""

    def __new__(cls, trend: int, rhythm: int, payout_points: int, total: int, scs: StrategyCompatibilityScore | None = None):
        instance = super().__new__(cls, (trend, rhythm, payout_points, total))
        instance.trend = trend
        instance.rhythm = rhythm
        instance.payout_points = payout_points
        instance.total = total
        instance.scs = scs
        instance.breakdown = scs.breakdown if scs else {}
        instance.reason = scs.reason if scs else ("ineligible" if total == 0 else "scored")
        return instance


def compute_atr(candles: Sequence[Candle], period: int = 14) -> float:
    if len(candles) < 2:
        return 1.0
    trs = []
    for prev, cur in zip(candles, candles[1:]):
        h, l, pc = float(cur.high), float(cur.low), float(prev.close)
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    recent = trs[-period:] if len(trs) >= period else trs
    val = sum(recent) / len(recent) if recent else 1.0
    return val if math.isfinite(val) and val > 0 else 1.0


def score_trend_structure(candles: Sequence[Candle]) -> tuple[int, dict]:
    """Score 0-20 based on confirmed swing progression and directional displacement."""
    n = len(candles)
    if n < 8:
        return 0, {"reason": "insufficient_candles", "direction": 1}
    ups = downs = 0
    for prev, cur in zip(candles, candles[1:]):
        if cur.high > prev.high and cur.low > prev.low:
            ups += 1
        elif cur.high < prev.high and cur.low < prev.low:
            downs += 1
    progression = max(ups, downs) / (n - 1)
    span = max(c.high for c in candles) - min(c.low for c in candles)
    displacement = abs(candles[-1].close - candles[0].open) / span if span > 0 else 0.0

    score = round(min(20.0, progression * 12.0 + displacement * 8.0))
    direction = 1 if candles[-1].close >= candles[0].open else -1
    return score, {"progression": progression, "displacement": displacement, "direction": direction}


def score_pullback_quality(candles: Sequence[Candle], direction: int, atr: float, trend_validity: float) -> tuple[int, dict]:
    """Score 0-20 based on orderly retracements: depth (20-60%), controlled bars, 1-3 bar duration.
    A trend with zero pullbacks lacks G BOT pullback entry setups; a choppy market has no established trend."""
    n = len(candles)
    if n < 8 or atr <= 0 or trend_validity < 0.2:
        return 0, {"reason": "no_established_trend", "num_pullbacks": 0}

    pullback_runs: list[list[Candle]] = []
    current_run: list[Candle] = []
    for c in candles:
        is_counter = (c.close < c.open) if direction == 1 else (c.close > c.open)
        if is_counter:
            current_run.append(c)
        else:
            if current_run:
                pullback_runs.append(current_run)
                current_run = []
    if current_run:
        pullback_runs.append(current_run)

    num_pullbacks = len(pullback_runs)
    if num_pullbacks == 0:
        # Runaway vertical trend with 0 pullbacks lacks pullback entry opportunities
        return round(4.0 * trend_validity), {"num_pullbacks": 0, "reason": "no_pullback_opportunities"}

    duration_scores = []
    for run in pullback_runs:
        dur = len(run)
        if 1 <= dur <= 3:
            duration_scores.append(1.0)
        elif dur == 4:
            duration_scores.append(0.5)
        else:
            duration_scores.append(max(0.1, 1.0 - (dur - 3) * 0.3))
    avg_duration_score = sum(duration_scores) / len(duration_scores)

    counter_candles = [c for run in pullback_runs for c in run]
    spike_penalty = 0.0
    for c in counter_candles:
        rng = c.high - c.low
        if rng > 1.8 * atr:
            spike_penalty += 0.25
    spike_mult = max(0.2, 1.0 - spike_penalty)

    freq_score = 1.0 if 1 <= num_pullbacks <= 4 else max(0.3, 1.0 - (num_pullbacks - 4) * 0.25)

    raw = 20.0 * (0.45 * avg_duration_score + 0.35 * freq_score + 0.20 * spike_mult) * trend_validity
    score = round(min(20.0, max(0.0, raw)))
    return score, {"num_pullbacks": num_pullbacks, "avg_dur_score": avg_duration_score}


def score_continuation_quality(candles: Sequence[Candle], direction: int, trend_validity: float) -> tuple[int, dict]:
    """Score 0-15 based on follow-through after retracements and closes near candle extremes."""
    n = len(candles)
    if n < 8 or trend_validity < 0.2:
        return 0, {}

    continuation_candles = 0
    strong_closes = 0
    for c in candles:
        rng = c.high - c.low
        is_dominant = (c.close > c.open) if direction == 1 else (c.close < c.open)
        if is_dominant:
            continuation_candles += 1
            if rng > 0:
                pos = (c.close - c.low) / rng if direction == 1 else (c.high - c.close) / rng
                if pos >= 0.65:
                    strong_closes += 1

    cont_ratio = continuation_candles / n
    strong_ratio = strong_closes / continuation_candles if continuation_candles else 0.0

    raw = 15.0 * (0.6 * cont_ratio + 0.4 * strong_ratio) * trend_validity
    score = round(min(15.0, max(0.0, raw)))
    return score, {"cont_ratio": cont_ratio, "strong_ratio": strong_ratio}


def score_candle_quality(candles: Sequence[Candle], direction: int) -> tuple[int, dict]:
    """Score 0-15 based on clean bodies (body/range ratio) vs wick-dominated dojis."""
    n = len(candles)
    if n < 8:
        return 0, {}
    body_ratios = []
    for c in candles:
        rng = c.high - c.low
        body_ratios.append(abs(c.close - c.open) / rng if rng > 0 else 0.5)
    avg_body = sum(body_ratios) / n

    raw = 15.0 * avg_body
    score = round(min(15.0, max(0.0, raw)))
    return score, {"avg_body": avg_body}


def score_market_rhythm(candles: Sequence[Candle]) -> tuple[int, dict]:
    """Score 0-10 based on flip ratio (healthy rhythm with periodic pullbacks vs erratic chop)."""
    n = len(candles)
    if n < 8:
        return 0, {}
    flips = 0
    last = 0
    for c in candles:
        d = (c.close > c.open) - (c.close < c.open)
        if d and last and d != last:
            flips += 1
        if d:
            last = d
    flip_ratio = flips / (n - 1)
    if 0.12 <= flip_ratio <= 0.45:
        rhythm_factor = 1.0
    elif flip_ratio < 0.12:
        rhythm_factor = 0.5
    else:
        rhythm_factor = max(0.0, 1.0 - (flip_ratio - 0.45) * 2.5)

    score = round(10.0 * rhythm_factor)
    return score, {"flip_ratio": flip_ratio}


def score_volatility_quality(candles: Sequence[Candle], atr: float) -> tuple[int, dict]:
    """Score 0-10 based on normalized ATR viability and non-overextension from baseline."""
    n = len(candles)
    if n < 8 or atr <= 0:
        return 0, {}
    mean_price = sum(c.close for c in candles) / n
    norm_atr = atr / mean_price if mean_price > 0 else 0.0

    sma = sum(c.close for c in candles[-10:]) / min(10, n)
    extension = abs(candles[-1].close - sma) / atr if atr > 0 else 0.0
    extension_factor = 1.0 if extension <= 2.5 else max(0.2, 1.0 - (extension - 2.5) * 0.5)
    atr_factor = 1.0 if norm_atr > 0.00001 else 0.2

    score = round(10.0 * min(1.0, extension_factor * atr_factor))
    return score, {"norm_atr": norm_atr, "extension": extension}


def evaluate_strategy_compatibility(candles: Sequence[Candle], payout: float) -> StrategyCompatibilityScore:
    """Compute the full Strategy Compatibility Score (SCS) across all required dimensions."""
    if isinstance(payout, bool) or not isinstance(payout, (int, float)) or not MIN_PAYOUT <= payout <= 100:
        return StrategyCompatibilityScore(0, 0, 0, 0, 0, 0, 0, 0, False, "payout_below_minimum", {})
    recent = list(candles)[-LOOKBACK:]
    n = len(recent)
    if n < 8:
        return StrategyCompatibilityScore(0, 0, 0, 0, 0, 0, min(10, int(payout - MIN_PAYOUT) // 2), 0, False, "insufficient_history", {})

    atr = compute_atr(recent)
    trend_score, trend_details = score_trend_structure(recent)
    direction = trend_details.get("direction", 1)
    trend_validity = min(1.0, (trend_details.get("progression", 0.0) * 0.6 + trend_details.get("displacement", 0.0) * 0.4) * 1.5)

    pullback_score, pullback_details = score_pullback_quality(recent, direction, atr, trend_validity)
    cont_score, cont_details = score_continuation_quality(recent, direction, trend_validity)
    candle_score, candle_details = score_candle_quality(recent, direction)
    rhythm_score, rhythm_details = score_market_rhythm(recent)
    vol_score, vol_details = score_volatility_quality(recent, atr)

    payout_points = min(10, round((float(payout) - MIN_PAYOUT) / 2))

    total = trend_score + pullback_score + cont_score + candle_score + rhythm_score + vol_score + payout_points
    total = min(100, max(0, total))
    compatible = (total >= 45 and payout >= MIN_PAYOUT)

    if not compatible:
        if trend_validity < 0.3:
            reason = "choppy_or_flat_structure"
        elif pullback_score < 6:
            reason = "poor_pullback_quality"
        else:
            reason = "low_strategy_compatibility"
    else:
        reason = "compatible_price_action"

    breakdown = {
        "trend_structure": trend_score,
        "pullback_quality": pullback_score,
        "continuation_quality": cont_score,
        "candle_quality": candle_score,
        "market_rhythm": rhythm_score,
        "volatility_quality": vol_score,
        "payout_points": payout_points,
    }

    return StrategyCompatibilityScore(
        trend_structure=trend_score,
        pullback_quality=pullback_score,
        continuation_quality=cont_score,
        candle_quality=candle_score,
        market_rhythm=rhythm_score,
        volatility_quality=vol_score,
        payout_points=payout_points,
        total=total,
        compatible=compatible,
        reason=reason,
        breakdown=breakdown,
    )


def score_candles(candles: Sequence[Candle], payout: float) -> ScoredCandles:
    """(trend, rhythm, payout_points, total). Payout under 80% or too little history scores 0."""
    if isinstance(payout, bool) or not isinstance(payout, (int, float)) or not MIN_PAYOUT <= payout <= 100:
        return ScoredCandles(0, 0, 0, 0)
    p = int(payout)
    payout_points = min(20, (p - MIN_PAYOUT))
    recent = list(candles)[-LOOKBACK:]
    n = len(recent)
    if n < 8:
        return ScoredCandles(0, 0, payout_points, 0)

    scs = evaluate_strategy_compatibility(recent, payout)
    b = scs.breakdown

    t_raw = b.get("trend_structure", 0) + b.get("continuation_quality", 0)
    t_legacy = round(min(40.0, t_raw * (40.0 / 35.0)))

    r_raw = b.get("pullback_quality", 0) + b.get("candle_quality", 0) + b.get("market_rhythm", 0) + b.get("volatility_quality", 0)
    r_legacy = round(min(40.0, r_raw * (40.0 / 55.0)))

    return ScoredCandles(t_legacy, r_legacy, payout_points, scs.total, scs)


def best_asset(scores: Sequence[AssetScore], minimum_total: int = 45) -> AssetScore | None:
    """Highest total wins; ties go to the higher payout. Below ``minimum_total`` means choppy everywhere."""
    good = [s for s in scores if s.payout >= MIN_PAYOUT and s.total >= minimum_total]
    return max(good, key=lambda s: (s.total, s.payout), default=None)
