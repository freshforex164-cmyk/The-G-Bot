"""Deterministic Market Regime Engine for G BOT Trade Suitability & Recovery Intelligence.

Evaluates multi-factor market conditions from closed 1-minute OHLC candles:
- Normalized regression slope
- Directional displacement and efficiency
- Confirmed swing structure (higher-highs/higher-lows, lower-highs/lower-lows)
- ATR-relative volatility and price travel
- Structural invalidation and break of structure (BOS)
- Regime persistence with immediate bypass for structural failures

Pure in-memory calculation; zero broker, network, or database dependencies.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum
from typing import Sequence

from data.candles import Candle
from strategy.price_action import Swing, average_true_range, confirmed_swings
from strategy.settings import STRATEGY_SETTINGS, StrategySettings


class RegimeName(str, Enum):
    STRONG_UPTREND = "STRONG_UPTREND"
    WEAK_UPTREND = "WEAK_UPTREND"
    STRONG_DOWNTREND = "STRONG_DOWNTREND"
    WEAK_DOWNTREND = "WEAK_DOWNTREND"
    CONSOLIDATION = "CONSOLIDATION"
    TRANSITIONAL = "TRANSITIONAL"
    INSUFFICIENT_DATA = "INSUFFICIENT_DATA"


class TrendDirection(str, Enum):
    BULLISH = "BULLISH"
    BEARISH = "BEARISH"
    NEUTRAL = "NEUTRAL"


class StructuralStatus(str, Enum):
    INTACT = "INTACT"
    TESTING = "TESTING"
    PULLBACK = "PULLBACK"
    DEEP_CORRECTION = "DEEP_CORRECTION"
    BREAK_OF_STRUCTURE = "BREAK_OF_STRUCTURE"
    INVALIDATED = "INVALIDATED"
    UNDEFINED = "UNDEFINED"


@dataclass(frozen=True)
class MarketRegimeResult:
    regime: RegimeName
    trend_direction: TrendDirection
    trend_strength: float  # 0.0 to 1.0 (deterministic strength score, not a win probability)
    confidence: float  # 0.0 to 1.0 (evidence quality score based on data cleanliness and structural clarity)
    structural_status: StructuralStatus
    latest_confirmed_swing_high: Swing | None
    latest_confirmed_swing_low: Swing | None
    invalidation_level: float | None
    atr: float
    normalized_slope: float
    directional_efficiency: float
    displacement: float
    reasons: tuple[str, ...]
    candle_time: int | None = None


def evaluate_market_regime(
    candles: Sequence[Candle],
    settings: StrategySettings = STRATEGY_SETTINGS,
) -> MarketRegimeResult:
    """Evaluate closed candles and classify the current market regime deterministically."""
    # 1. Data adequacy and geometric sanity checks
    if len(candles) < settings.min_regime_candles:
        return MarketRegimeResult(
            regime=RegimeName.INSUFFICIENT_DATA,
            trend_direction=TrendDirection.NEUTRAL,
            trend_strength=0.0,
            confidence=0.0,
            structural_status=StructuralStatus.UNDEFINED,
            latest_confirmed_swing_high=None,
            latest_confirmed_swing_low=None,
            invalidation_level=None,
            atr=0.0,
            normalized_slope=0.0,
            directional_efficiency=0.0,
            displacement=0.0,
            reasons=(f"insufficient_history_{len(candles)}_lt_{settings.min_regime_candles}",),
            candle_time=candles[-1].time if candles else None,
        )

    # Validate OHLC geometric validity & finite values
    for i, c in enumerate(candles):
        vals = (float(c.open), float(c.high), float(c.low), float(c.close))
        if not all(math.isfinite(v) for v in vals):
            return MarketRegimeResult(
                regime=RegimeName.INSUFFICIENT_DATA,
                trend_direction=TrendDirection.NEUTRAL,
                trend_strength=0.0,
                confidence=0.0,
                structural_status=StructuralStatus.UNDEFINED,
                latest_confirmed_swing_high=None,
                latest_confirmed_swing_low=None,
                invalidation_level=None,
                atr=0.0,
                normalized_slope=0.0,
                directional_efficiency=0.0,
                displacement=0.0,
                reasons=(f"invalid_non_finite_ohlc_at_index_{i}",),
                candle_time=c.time,
            )
        if c.high < max(c.open, c.close, c.low) or c.low > min(c.open, c.close):
            return MarketRegimeResult(
                regime=RegimeName.INSUFFICIENT_DATA,
                trend_direction=TrendDirection.NEUTRAL,
                trend_strength=0.0,
                confidence=0.0,
                structural_status=StructuralStatus.UNDEFINED,
                latest_confirmed_swing_high=None,
                latest_confirmed_swing_low=None,
                invalidation_level=None,
                atr=0.0,
                normalized_slope=0.0,
                directional_efficiency=0.0,
                displacement=0.0,
                reasons=(f"invalid_ohlc_geometry_at_index_{i}",),
                candle_time=c.time,
            )

    # Validate timestamp ordering (must be strictly increasing, no duplicates)
    for i in range(1, len(candles)):
        if candles[i].time <= candles[i - 1].time:
            return MarketRegimeResult(
                regime=RegimeName.INSUFFICIENT_DATA,
                trend_direction=TrendDirection.NEUTRAL,
                trend_strength=0.0,
                confidence=0.0,
                structural_status=StructuralStatus.UNDEFINED,
                latest_confirmed_swing_high=None,
                latest_confirmed_swing_low=None,
                invalidation_level=None,
                atr=0.0,
                normalized_slope=0.0,
                directional_efficiency=0.0,
                displacement=0.0,
                reasons=(f"invalid_timestamp_sequence_at_index_{i}",),
                candle_time=candles[i].time,
            )

    # 2. Extract window and volatility
    lookback = min(settings.regime_lookback, len(candles))
    window = tuple(candles[-lookback:])
    atr = average_true_range(window, settings.atr_period)
    if atr is None or not math.isfinite(atr) or atr <= 1e-9:
        return MarketRegimeResult(
            regime=RegimeName.INSUFFICIENT_DATA,
            trend_direction=TrendDirection.NEUTRAL,
            trend_strength=0.0,
            confidence=0.0,
            structural_status=StructuralStatus.UNDEFINED,
            latest_confirmed_swing_high=None,
            latest_confirmed_swing_low=None,
            invalidation_level=None,
            atr=0.0,
            normalized_slope=0.0,
            directional_efficiency=0.0,
            displacement=0.0,
            reasons=("zero_or_invalid_atr",),
            candle_time=window[-1].time,
        )

    # 3. Trend Slope & Momentum Metrics
    closes = [float(item.close) for item in window]
    midpoint = (len(closes) - 1) / 2.0
    mean = sum(closes) / len(closes)
    var_denom = sum((i - midpoint) ** 2 for i in range(len(closes)))
    slope = sum((i - midpoint) * (c - mean) for i, c in enumerate(closes)) / var_denom if var_denom > 0 else 0.0
    normalized_slope = slope * (len(closes) - 1) / atr

    recent_n = min(6, len(window))
    recent_closes = closes[-recent_n:]
    travel = sum(abs(b - a) for a, b in zip(recent_closes, recent_closes[1:]))
    displacement = recent_closes[-1] - recent_closes[0]
    directional_efficiency = abs(displacement) / travel if travel > 1e-9 else 0.0

    recent_candles = window[-recent_n:]
    recent_height = max(float(c.high) for c in recent_candles) - min(float(c.low) for c in recent_candles)

    # 4. Swing Structure Analysis
    highs = confirmed_swings(window, "high", settings.swing_lag)
    lows = confirmed_swings(window, "low", settings.swing_lag)
    latest_high = highs[0] if highs else None
    prev_high = highs[1] if len(highs) >= 2 else None
    latest_low = lows[0] if lows else None
    prev_low = lows[1] if len(lows) >= 2 else None

    high_move = (latest_high.price - prev_high.price) / atr if (latest_high and prev_high) else 0.0
    low_move = (latest_low.price - prev_low.price) / atr if (latest_low and prev_low) else 0.0
    higher_highs = high_move > 0.08
    higher_lows = low_move > 0.08
    lower_highs = high_move < -0.08
    lower_lows = low_move < -0.08

    up_structure = higher_highs and higher_lows
    down_structure = lower_highs and lower_lows

    # Invalidation threshold: breach of previous swing against the trend
    latest_close = closes[-1]
    latest_bar = window[-1]
    candle_time = latest_bar.time

    # Opposing displacement over last 3 bars
    opposing_lookback = min(3, len(closes))
    short_disp = closes[-1] - closes[-opposing_lookback]

    reasons: list[str] = []

    # 5. Consolidation Evaluation
    # High alternating flip count
    flips = sum(1 for a, b in zip(window[-8:], window[-7:]) if (float(a.close) >= float(a.open)) != (float(b.close) >= float(b.open)))
    is_choppy = flips >= 5

    balanced = (
        recent_height <= 1.2 * atr
        or (abs(displacement) <= 0.35 * atr and directional_efficiency < 0.25 and recent_height <= 1.5 * atr)
        or (abs(normalized_slope) < 0.4 and directional_efficiency < 0.30)
    )

    # Breakout check across prior 6 bars
    prior_bars = window[-7:-1] if len(window) >= 7 else window[:-1]
    prior_high = max(float(c.high) for c in prior_bars) if prior_bars else latest_close
    prior_low = min(float(c.low) for c in prior_bars) if prior_bars else latest_close
    up_break = latest_close > prior_high + 0.1 * atr
    down_break = latest_close < prior_low - 0.1 * atr

    # 6. Structural Invalidation / Transitional Checks
    # Check if a prior uptrend is experiencing a structural break
    if normalized_slope > 0.5:
        invalidation_level = latest_low.price if latest_low else (min(float(c.low) for c in window[-10:]) if len(window) >= 10 else None)
        # Structural break: close penetrates below swing low
        if invalidation_level is not None and latest_close < invalidation_level - 0.05 * atr:
            reasons.append(f"bullish_structure_broken_close_{latest_close:.5f}_below_{invalidation_level:.5f}")
            return MarketRegimeResult(
                regime=RegimeName.TRANSITIONAL,
                trend_direction=TrendDirection.BEARISH,
                trend_strength=0.45,
                confidence=0.75,
                structural_status=StructuralStatus.BREAK_OF_STRUCTURE,
                latest_confirmed_swing_high=latest_high,
                latest_confirmed_swing_low=latest_low,
                invalidation_level=invalidation_level,
                atr=atr,
                normalized_slope=normalized_slope,
                directional_efficiency=directional_efficiency,
                displacement=displacement,
                reasons=tuple(reasons),
                candle_time=candle_time,
            )
        # Aggressive adverse correction against uptrend
        if short_disp < -1.8 * atr:
            reasons.append(f"aggressive_counter_impulse_{short_disp / atr:.2f}_atr")
            return MarketRegimeResult(
                regime=RegimeName.TRANSITIONAL,
                trend_direction=TrendDirection.NEUTRAL,
                trend_strength=0.35,
                confidence=0.70,
                structural_status=StructuralStatus.DEEP_CORRECTION,
                latest_confirmed_swing_high=latest_high,
                latest_confirmed_swing_low=latest_low,
                invalidation_level=invalidation_level,
                atr=atr,
                normalized_slope=normalized_slope,
                directional_efficiency=directional_efficiency,
                displacement=displacement,
                reasons=tuple(reasons),
                candle_time=candle_time,
            )

    elif normalized_slope < -0.5:
        invalidation_level = latest_high.price if latest_high else (max(float(c.high) for c in window[-10:]) if len(window) >= 10 else None)
        # Structural break: close penetrates above swing high
        if invalidation_level is not None and latest_close > invalidation_level + 0.05 * atr:
            reasons.append(f"bearish_structure_broken_close_{latest_close:.5f}_above_{invalidation_level:.5f}")
            return MarketRegimeResult(
                regime=RegimeName.TRANSITIONAL,
                trend_direction=TrendDirection.BULLISH,
                trend_strength=0.45,
                confidence=0.75,
                structural_status=StructuralStatus.BREAK_OF_STRUCTURE,
                latest_confirmed_swing_high=latest_high,
                latest_confirmed_swing_low=latest_low,
                invalidation_level=invalidation_level,
                atr=atr,
                normalized_slope=normalized_slope,
                directional_efficiency=directional_efficiency,
                displacement=displacement,
                reasons=tuple(reasons),
                candle_time=candle_time,
            )
        # Aggressive adverse correction against downtrend
        if short_disp > 1.8 * atr:
            reasons.append(f"aggressive_counter_impulse_{short_disp / atr:.2f}_atr")
            return MarketRegimeResult(
                regime=RegimeName.TRANSITIONAL,
                trend_direction=TrendDirection.NEUTRAL,
                trend_strength=0.35,
                confidence=0.70,
                structural_status=StructuralStatus.DEEP_CORRECTION,
                latest_confirmed_swing_high=latest_high,
                latest_confirmed_swing_low=latest_low,
                invalidation_level=invalidation_level,
                atr=atr,
                normalized_slope=normalized_slope,
                directional_efficiency=directional_efficiency,
                displacement=displacement,
                reasons=tuple(reasons),
                candle_time=candle_time,
            )

    # 7. Directional Trend Classification
    if not balanced or up_break or down_break:
        # Check Strong Uptrend Breakout
        if up_break and displacement > 0.5 * atr:
            reasons.append("bullish_breakout_with_strong_displacement")
            inval = latest_low.price if latest_low else None
            return MarketRegimeResult(
                regime=RegimeName.STRONG_UPTREND,
                trend_direction=TrendDirection.BULLISH,
                trend_strength=min(1.0, 0.70 + (displacement / atr) * 0.15),
                confidence=0.85,
                structural_status=StructuralStatus.INTACT,
                latest_confirmed_swing_high=latest_high,
                latest_confirmed_swing_low=latest_low,
                invalidation_level=inval,
                atr=atr,
                normalized_slope=normalized_slope,
                directional_efficiency=directional_efficiency,
                displacement=displacement,
                reasons=tuple(reasons),
                candle_time=candle_time,
            )

        # Check Strong Downtrend Breakout
        if down_break and displacement < -0.5 * atr:
            reasons.append("bearish_breakout_with_strong_displacement")
            inval = latest_high.price if latest_high else None
            return MarketRegimeResult(
                regime=RegimeName.STRONG_DOWNTREND,
                trend_direction=TrendDirection.BEARISH,
                trend_strength=min(1.0, 0.70 + (abs(displacement) / atr) * 0.15),
                confidence=0.85,
                structural_status=StructuralStatus.INTACT,
                latest_confirmed_swing_high=latest_high,
                latest_confirmed_swing_low=latest_low,
                invalidation_level=inval,
                atr=atr,
                normalized_slope=normalized_slope,
                directional_efficiency=directional_efficiency,
                displacement=displacement,
                reasons=tuple(reasons),
                candle_time=candle_time,
            )

        # Uptrend evaluation
        if normalized_slope > 0.6 and (up_structure or (normalized_slope > 1.0 and displacement > -0.5 * atr)):
            inval = latest_low.price if latest_low else None
            is_strong = (
                normalized_slope >= 1.0
                and displacement > 0.3 * atr
                and directional_efficiency >= 0.40
                and (up_structure or higher_highs or normalized_slope >= 1.5)
            )
            reg = RegimeName.STRONG_UPTREND if is_strong else RegimeName.WEAK_UPTREND
            str_score = min(1.0, 0.50 + (normalized_slope / 3.0) * 0.35 + directional_efficiency * 0.15)
            conf = 0.85 if up_structure else 0.70
            status = StructuralStatus.INTACT if displacement > 0 else StructuralStatus.PULLBACK
            reasons.append(f"{reg.value.lower()}_slope_{normalized_slope:.2f}_eff_{directional_efficiency:.2f}")
            return MarketRegimeResult(
                regime=reg,
                trend_direction=TrendDirection.BULLISH,
                trend_strength=round(str_score, 3),
                confidence=conf,
                structural_status=status,
                latest_confirmed_swing_high=latest_high,
                latest_confirmed_swing_low=latest_low,
                invalidation_level=inval,
                atr=atr,
                normalized_slope=normalized_slope,
                directional_efficiency=directional_efficiency,
                displacement=displacement,
                reasons=tuple(reasons),
                candle_time=candle_time,
            )

        # Downtrend evaluation
        if normalized_slope < -0.6 and (down_structure or (normalized_slope < -1.0 and displacement < 0.5 * atr)):
            inval = latest_high.price if latest_high else None
            is_strong = (
                normalized_slope <= -1.0
                and displacement < -0.3 * atr
                and directional_efficiency >= 0.40
                and (down_structure or lower_lows or normalized_slope <= -1.5)
            )
            reg = RegimeName.STRONG_DOWNTREND if is_strong else RegimeName.WEAK_DOWNTREND
            str_score = min(1.0, 0.50 + (abs(normalized_slope) / 3.0) * 0.35 + directional_efficiency * 0.15)
            conf = 0.85 if down_structure else 0.70
            status = StructuralStatus.INTACT if displacement < 0 else StructuralStatus.PULLBACK
            reasons.append(f"{reg.value.lower()}_slope_{normalized_slope:.2f}_eff_{directional_efficiency:.2f}")
            return MarketRegimeResult(
                regime=reg,
                trend_direction=TrendDirection.BEARISH,
                trend_strength=round(str_score, 3),
                confidence=conf,
                structural_status=status,
                latest_confirmed_swing_high=latest_high,
                latest_confirmed_swing_low=latest_low,
                invalidation_level=inval,
                atr=atr,
                normalized_slope=normalized_slope,
                directional_efficiency=directional_efficiency,
                displacement=displacement,
                reasons=tuple(reasons),
                candle_time=candle_time,
            )

    # 8. Consolidation (Default when no directional regime qualifies)
    reasons.append("range_bound_consolidation_or_low_momentum")
    if is_choppy:
        reasons.append("frequent_alternating_color_flips")
    return MarketRegimeResult(
        regime=RegimeName.CONSOLIDATION,
        trend_direction=TrendDirection.NEUTRAL,
        trend_strength=round(max(0.0, 1.0 - directional_efficiency), 3),
        confidence=0.80 if is_choppy or balanced else 0.65,
        structural_status=StructuralStatus.UNDEFINED,
        latest_confirmed_swing_high=latest_high,
        latest_confirmed_swing_low=latest_low,
        invalidation_level=None,
        atr=atr,
        normalized_slope=normalized_slope,
        directional_efficiency=directional_efficiency,
        displacement=displacement,
        reasons=tuple(reasons),
        candle_time=candle_time,
    )


class MarketRegimeEngine:
    """Stateful Market Regime Engine with persistence filtering.

    Prevents transient single-candle threshold jitter from causing rapid regime flapping,
    while allowing immediate transition when structural invalidation or strong opposing
    breakout occurs.
    """

    def __init__(
        self,
        settings: StrategySettings = STRATEGY_SETTINGS,
        persistence_threshold: int = 2,
    ) -> None:
        self.settings = settings
        self.persistence_threshold = max(1, persistence_threshold)
        self._current_result: MarketRegimeResult | None = None
        self._pending_regime: RegimeName | None = None
        self._pending_count: int = 0

    @property
    def current_regime(self) -> MarketRegimeResult | None:
        return self._current_result

    def reset(self) -> None:
        self._current_result = None
        self._pending_regime = None
        self._pending_count = 0

    def update(self, candles: Sequence[Candle]) -> MarketRegimeResult:
        """Evaluate latest closed candles and update regime state respecting persistence rules."""
        raw_result = evaluate_market_regime(candles, self.settings)

        # Always initialize immediately on first evaluation or insufficient data
        if self._current_result is None or raw_result.regime == RegimeName.INSUFFICIENT_DATA:
            self._current_result = raw_result
            self._pending_regime = None
            self._pending_count = 0
            return raw_result

        # Fast-Path: Structural break or major impulse bypasses persistence delay
        is_structural_event = (
            raw_result.structural_status in (StructuralStatus.BREAK_OF_STRUCTURE, StructuralStatus.INVALIDATED)
            or raw_result.regime == RegimeName.TRANSITIONAL
            or "breakout" in " ".join(raw_result.reasons)
        )
        if is_structural_event:
            self._current_result = raw_result
            self._pending_regime = None
            self._pending_count = 0
            return raw_result

        # Same regime as current: update metrics directly
        if raw_result.regime == self._current_result.regime:
            self._current_result = raw_result
            self._pending_regime = None
            self._pending_count = 0
            return self._current_result

        # Different regime candidate: check persistence counter
        if raw_result.regime == self._pending_regime:
            self._pending_count += 1
        else:
            self._pending_regime = raw_result.regime
            self._pending_count = 1

        if self._pending_count >= self.persistence_threshold:
            self._current_result = raw_result
            self._pending_regime = None
            self._pending_count = 0
            return self._current_result

        # Otherwise retain current regime with updated swing / ATR metrics
        retained = MarketRegimeResult(
            regime=self._current_result.regime,
            trend_direction=self._current_result.trend_direction,
            trend_strength=self._current_result.trend_strength,
            confidence=self._current_result.confidence,
            structural_status=self._current_result.structural_status,
            latest_confirmed_swing_high=raw_result.latest_confirmed_swing_high,
            latest_confirmed_swing_low=raw_result.latest_confirmed_swing_low,
            invalidation_level=self._current_result.invalidation_level,
            atr=raw_result.atr,
            normalized_slope=raw_result.normalized_slope,
            directional_efficiency=raw_result.directional_efficiency,
            displacement=raw_result.displacement,
            reasons=(*self._current_result.reasons, f"persistence_pending_{raw_result.regime.value}_{self._pending_count}/{self.persistence_threshold}"),
            candle_time=raw_result.candle_time,
        )
        return retained
