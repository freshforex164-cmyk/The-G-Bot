"""Deterministic Setup Classifier for G BOT Trade Suitability & Recovery Intelligence.

Evaluates trading setups using:
- Market regime classification from MarketRegimeEngine
- Recent closed-candle sequence and swing structure
- Multi-candle pullback depth and duration (1, 2, 3+ bars)
- Directional displacement and ATR-relative movement
- Candle microstructure (body-to-range ratio, wick rejection metrics)
- Continuation confirmation versus counter-trend suppression

Pure in-memory calculation; zero broker, network, or database dependencies.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from enum import Enum
from typing import Sequence

from data.candles import Candle
from strategy.market_regime import (
    MarketRegimeResult,
    RegimeName,
    StructuralStatus,
    TrendDirection,
    evaluate_market_regime,
)
from strategy.settings import STRATEGY_SETTINGS, StrategySettings


class SetupType(str, Enum):
    BUY_CONTINUATION = "BUY_CONTINUATION"
    SELL_CONTINUATION = "SELL_CONTINUATION"
    BUY_PULLBACK = "BUY_PULLBACK"
    SELL_PULLBACK = "SELL_PULLBACK"
    UNCLEAR = "UNCLEAR"


@dataclass(frozen=True)
class SetupClassificationResult:
    setup_type: SetupType
    direction: str  # "BUY" | "SELL" | "NONE"
    regime: RegimeName
    pullback_depth_ratio: float
    pullback_duration: int
    body_ratio: float
    wick_metrics: dict[str, float] = field(default_factory=dict)
    continuation_confirmed: bool = False
    structural_status: StructuralStatus = StructuralStatus.UNDEFINED
    confidence: float = 0.0  # Evidence quality score (0.0 to 1.0)
    reasons: tuple[str, ...] = ()
    candle_time: int | None = None


class SetupClassifier:
    """Classify setups from closed candles and market regime."""

    def __init__(self, settings: StrategySettings = STRATEGY_SETTINGS) -> None:
        self.settings = settings

    def classify(
        self,
        candles: Sequence[Candle],
        regime_result: MarketRegimeResult | None = None,
    ) -> SetupClassificationResult:
        """Classify the latest opportunity from closed candles."""
        if regime_result is None:
            regime_result = evaluate_market_regime(candles, self.settings)

        # 1. Guard against insufficient data or invalid regime
        if (
            regime_result.regime == RegimeName.INSUFFICIENT_DATA
            or len(candles) < 3
        ):
            return SetupClassificationResult(
                setup_type=SetupType.UNCLEAR,
                direction="NONE",
                regime=regime_result.regime,
                pullback_depth_ratio=0.0,
                pullback_duration=0,
                body_ratio=0.0,
                wick_metrics={"upper_wick_ratio": 0.0, "lower_wick_ratio": 0.0},
                continuation_confirmed=False,
                structural_status=regime_result.structural_status,
                confidence=0.0,
                reasons=("insufficient_candles_for_setup_classification",),
                candle_time=candles[-1].time if candles else None,
            )

        latest = candles[-1]
        candle_time = latest.time
        atr = regime_result.atr if regime_result.atr > 1e-9 else (latest.high - latest.low)
        atr = max(atr, 1e-6)

        # Calculate candle microstructure metrics
        c_open = float(latest.open)
        c_high = float(latest.high)
        c_low = float(latest.low)
        c_close = float(latest.close)
        candle_range = max(1e-9, c_high - c_low)
        candle_body = abs(c_close - c_open)
        body_ratio = round(candle_body / candle_range, 4)

        upper_wick = c_high - max(c_open, c_close)
        lower_wick = min(c_open, c_close) - c_low
        upper_wick_ratio = round(upper_wick / candle_range, 4)
        lower_wick_ratio = round(lower_wick / candle_range, 4)
        wick_metrics = {
            "upper_wick_ratio": upper_wick_ratio,
            "lower_wick_ratio": lower_wick_ratio,
        }

        # 2. Consolidation / Transitional markets have no directional setups
        if regime_result.regime in (RegimeName.CONSOLIDATION, RegimeName.TRANSITIONAL):
            return SetupClassificationResult(
                setup_type=SetupType.UNCLEAR,
                direction="NONE",
                regime=regime_result.regime,
                pullback_depth_ratio=0.0,
                pullback_duration=0,
                body_ratio=body_ratio,
                wick_metrics=wick_metrics,
                continuation_confirmed=False,
                structural_status=regime_result.structural_status,
                confidence=regime_result.confidence,
                reasons=(f"non_directional_regime_{regime_result.regime.value.lower()}",),
                candle_time=candle_time,
            )

        # 3. Analyze Bullish Regimes (STRONG_UPTREND, WEAK_UPTREND)
        if regime_result.regime in (RegimeName.STRONG_UPTREND, RegimeName.WEAK_UPTREND):
            return self._evaluate_bullish_setup(candles, regime_result, body_ratio, wick_metrics, atr, candle_time)

        # 4. Analyze Bearish Regimes (STRONG_DOWNTREND, WEAK_DOWNTREND)
        if regime_result.regime in (RegimeName.STRONG_DOWNTREND, RegimeName.WEAK_DOWNTREND):
            return self._evaluate_bearish_setup(candles, regime_result, body_ratio, wick_metrics, atr, candle_time)

        return SetupClassificationResult(
            setup_type=SetupType.UNCLEAR,
            direction="NONE",
            regime=regime_result.regime,
            pullback_depth_ratio=0.0,
            pullback_duration=0,
            body_ratio=body_ratio,
            wick_metrics=wick_metrics,
            continuation_confirmed=False,
            structural_status=StructuralStatus.UNDEFINED,
            confidence=0.0,
            reasons=("unhandled_regime_condition",),
            candle_time=candle_time,
        )

    def _evaluate_bullish_setup(
        self,
        candles: Sequence[Candle],
        regime: MarketRegimeResult,
        body_ratio: float,
        wick_metrics: dict[str, float],
        atr: float,
        candle_time: int,
    ) -> SetupClassificationResult:
        """Evaluate uptrend continuation vs pullback in bullish market."""
        window = candles[-15:]
        latest = window[-1]
        c_open, c_high, c_low, c_close = float(latest.open), float(latest.high), float(latest.low), float(latest.close)
        candle_range = max(1e-9, c_high - c_low)

        # Find recent local peak prior to the latest bar
        prior_window = window[:-1]
        peak_idx = max(range(len(prior_window)), key=lambda i: float(prior_window[i].high))
        peak_high = float(prior_window[peak_idx].high)

        # Baseline impulse: from lowest low before peak to peak
        pre_peak = prior_window[: peak_idx + 1] if peak_idx > 0 else prior_window[:1]
        base_low = min(float(c.low) for c in pre_peak)
        impulse = max(1e-9, peak_high - base_low)

        # Count counter-trend (bearish or flat) candles from peak to current
        pullback_bars = window[peak_idx + 1 :]
        pullback_duration = len(pullback_bars)
        pullback_lowest = min(float(c.low) for c in pullback_bars) if pullback_bars else c_low
        depth = max(0.0, peak_high - pullback_lowest)
        depth_ratio = round(depth / impulse, 4) if impulse > 0 else 0.0

        # Structural Invalidation Check
        if regime.invalidation_level is not None and c_close < regime.invalidation_level:
            return SetupClassificationResult(
                setup_type=SetupType.UNCLEAR,
                direction="NONE",
                regime=regime.regime,
                pullback_depth_ratio=depth_ratio,
                pullback_duration=pullback_duration,
                body_ratio=body_ratio,
                wick_metrics=wick_metrics,
                continuation_confirmed=False,
                structural_status=StructuralStatus.INVALIDATED,
                confidence=0.70,
                reasons=(f"uptrend_structure_invalidated_close_{c_close:.5f}_below_{regime.invalidation_level:.5f}",),
                candle_time=candle_time,
            )

        # Deep / Aggressive Correction (> 70% of impulse)
        if depth_ratio > 0.70:
            return SetupClassificationResult(
                setup_type=SetupType.UNCLEAR,
                direction="NONE",
                regime=regime.regime,
                pullback_depth_ratio=depth_ratio,
                pullback_duration=pullback_duration,
                body_ratio=body_ratio,
                wick_metrics=wick_metrics,
                continuation_confirmed=False,
                structural_status=StructuralStatus.DEEP_CORRECTION,
                confidence=0.65,
                reasons=(f"deep_correction_depth_{depth_ratio:.2f}_exceeds_threshold_0.70",),
                candle_time=candle_time,
            )

        # Check for Bullish Continuation:
        # 1. Pullback occurred (1 to 5 bars) with healthy retracement depth (0.10 <= depth_ratio <= 0.68)
        # 2. Latest candle is decisively bullish (close > open)
        # 3. Closed in upper 40% of range
        # 4. Decent body size
        is_bullish_bar = c_close > c_open
        close_in_upper_pct = (c_close - c_low) / candle_range >= 0.55

        if (
            is_bullish_bar
            and close_in_upper_pct
            and body_ratio >= 0.35
            and 1 <= pullback_duration <= 5
            and depth_ratio <= 0.68
        ):
            conf = min(1.0, round(0.70 + body_ratio * 0.20 + (1.0 - depth_ratio) * 0.10, 3))
            return SetupClassificationResult(
                setup_type=SetupType.BUY_CONTINUATION,
                direction="BUY",
                regime=regime.regime,
                pullback_depth_ratio=depth_ratio,
                pullback_duration=pullback_duration,
                body_ratio=body_ratio,
                wick_metrics=wick_metrics,
                continuation_confirmed=True,
                structural_status=StructuralStatus.INTACT,
                confidence=conf,
                reasons=(
                    f"bullish_continuation_confirmed_after_{pullback_duration}_bar_pullback",
                    f"retracement_depth_{depth_ratio:.2f}_within_healthy_range",
                    f"strong_bullish_close_body_{body_ratio:.2f}",
                ),
                candle_time=candle_time,
            )

        # Check for Counter-trend Pullback Opportunity:
        # In STRONG_UPTREND: Counter-trend sells are suppressed (shallow pullbacks are not sell signals)
        if regime.regime == RegimeName.STRONG_UPTREND:
            return SetupClassificationResult(
                setup_type=SetupType.UNCLEAR,
                direction="NONE",
                regime=regime.regime,
                pullback_depth_ratio=depth_ratio,
                pullback_duration=pullback_duration,
                body_ratio=body_ratio,
                wick_metrics=wick_metrics,
                continuation_confirmed=False,
                structural_status=StructuralStatus.PULLBACK if not is_bullish_bar else StructuralStatus.INTACT,
                confidence=0.75,
                reasons=("counter_trend_sells_suppressed_in_strong_uptrend",),
                candle_time=candle_time,
            )

        # In WEAK_UPTREND: A counter-trend SELL_PULLBACK is only permitted if severe overextension and upper wick rejection
        if (
            not is_bullish_bar
            and wick_metrics["upper_wick_ratio"] >= 0.40
            and body_ratio >= 0.25
            and c_close < float(window[-2].low)
        ):
            return SetupClassificationResult(
                setup_type=SetupType.SELL_PULLBACK,
                direction="SELL",
                regime=regime.regime,
                pullback_depth_ratio=depth_ratio,
                pullback_duration=pullback_duration,
                body_ratio=body_ratio,
                wick_metrics=wick_metrics,
                continuation_confirmed=False,
                structural_status=StructuralStatus.PULLBACK,
                confidence=0.60,
                reasons=(
                    "weak_uptrend_pullback_sell_with_upper_wick_rejection",
                    f"upper_wick_ratio_{wick_metrics['upper_wick_ratio']:.2f}",
                ),
                candle_time=candle_time,
            )

        # Default unclear / awaiting confirmation
        return SetupClassificationResult(
            setup_type=SetupType.UNCLEAR,
            direction="NONE",
            regime=regime.regime,
            pullback_depth_ratio=depth_ratio,
            pullback_duration=pullback_duration,
            body_ratio=body_ratio,
            wick_metrics=wick_metrics,
            continuation_confirmed=False,
            structural_status=StructuralStatus.PULLBACK if not is_bullish_bar else StructuralStatus.TESTING,
            confidence=0.50,
            reasons=("awaiting_clear_continuation_or_pullback_confirmation",),
            candle_time=candle_time,
        )

    def _evaluate_bearish_setup(
        self,
        candles: Sequence[Candle],
        regime: MarketRegimeResult,
        body_ratio: float,
        wick_metrics: dict[str, float],
        atr: float,
        candle_time: int,
    ) -> SetupClassificationResult:
        """Evaluate downtrend continuation vs pullback in bearish market."""
        window = candles[-15:]
        latest = window[-1]
        c_open, c_high, c_low, c_close = float(latest.open), float(latest.high), float(latest.low), float(latest.close)
        candle_range = max(1e-9, c_high - c_low)

        # Find recent local trough prior to the latest bar
        prior_window = window[:-1]
        trough_idx = min(range(len(prior_window)), key=lambda i: float(prior_window[i].low))
        trough_low = float(prior_window[trough_idx].low)

        # Baseline impulse: from highest high before trough to trough
        pre_trough = prior_window[: trough_idx + 1] if trough_idx > 0 else prior_window[:1]
        base_high = max(float(c.high) for c in pre_trough)
        impulse = max(1e-9, base_high - trough_low)

        # Count counter-trend (bullish or flat) candles from trough to current
        pullback_bars = window[trough_idx + 1 :]
        pullback_duration = len(pullback_bars)
        pullback_highest = max(float(c.high) for c in pullback_bars) if pullback_bars else c_high
        depth = max(0.0, pullback_highest - trough_low)
        depth_ratio = round(depth / impulse, 4) if impulse > 0 else 0.0

        # Structural Invalidation Check
        if regime.invalidation_level is not None and c_close > regime.invalidation_level:
            return SetupClassificationResult(
                setup_type=SetupType.UNCLEAR,
                direction="NONE",
                regime=regime.regime,
                pullback_depth_ratio=depth_ratio,
                pullback_duration=pullback_duration,
                body_ratio=body_ratio,
                wick_metrics=wick_metrics,
                continuation_confirmed=False,
                structural_status=StructuralStatus.INVALIDATED,
                confidence=0.70,
                reasons=(f"downtrend_structure_invalidated_close_{c_close:.5f}_above_{regime.invalidation_level:.5f}",),
                candle_time=candle_time,
            )

        # Deep / Aggressive Correction (> 70% of impulse)
        if depth_ratio > 0.70:
            return SetupClassificationResult(
                setup_type=SetupType.UNCLEAR,
                direction="NONE",
                regime=regime.regime,
                pullback_depth_ratio=depth_ratio,
                pullback_duration=pullback_duration,
                body_ratio=body_ratio,
                wick_metrics=wick_metrics,
                continuation_confirmed=False,
                structural_status=StructuralStatus.DEEP_CORRECTION,
                confidence=0.65,
                reasons=(f"deep_correction_depth_{depth_ratio:.2f}_exceeds_threshold_0.70",),
                candle_time=candle_time,
            )

        # Check for Bearish Continuation:
        # 1. Pullback occurred (1 to 5 bars) with healthy retracement depth (0.10 <= depth_ratio <= 0.68)
        # 2. Latest candle is decisively bearish (close < open)
        # 3. Closed in lower 40% of range
        # 4. Decent body size
        is_bearish_bar = c_close < c_open
        close_in_lower_pct = (c_high - c_close) / candle_range >= 0.55

        if (
            is_bearish_bar
            and close_in_lower_pct
            and body_ratio >= 0.35
            and 1 <= pullback_duration <= 5
            and depth_ratio <= 0.68
        ):
            conf = min(1.0, round(0.70 + body_ratio * 0.20 + (1.0 - depth_ratio) * 0.10, 3))
            return SetupClassificationResult(
                setup_type=SetupType.SELL_CONTINUATION,
                direction="SELL",
                regime=regime.regime,
                pullback_depth_ratio=depth_ratio,
                pullback_duration=pullback_duration,
                body_ratio=body_ratio,
                wick_metrics=wick_metrics,
                continuation_confirmed=True,
                structural_status=StructuralStatus.INTACT,
                confidence=conf,
                reasons=(
                    f"bearish_continuation_confirmed_after_{pullback_duration}_bar_pullback",
                    f"retracement_depth_{depth_ratio:.2f}_within_healthy_range",
                    f"strong_bearish_close_body_{body_ratio:.2f}",
                ),
                candle_time=candle_time,
            )

        # Check for Counter-trend Pullback Opportunity:
        # In STRONG_DOWNTREND: Counter-trend buys are suppressed (shallow pullbacks are not buy signals)
        if regime.regime == RegimeName.STRONG_DOWNTREND:
            return SetupClassificationResult(
                setup_type=SetupType.UNCLEAR,
                direction="NONE",
                regime=regime.regime,
                pullback_depth_ratio=depth_ratio,
                pullback_duration=pullback_duration,
                body_ratio=body_ratio,
                wick_metrics=wick_metrics,
                continuation_confirmed=False,
                structural_status=StructuralStatus.PULLBACK if not is_bearish_bar else StructuralStatus.INTACT,
                confidence=0.75,
                reasons=("counter_trend_buys_suppressed_in_strong_downtrend",),
                candle_time=candle_time,
            )

        # In WEAK_DOWNTREND: A counter-trend BUY_PULLBACK is only permitted if severe overextension and lower wick rejection
        if (
            not is_bearish_bar
            and wick_metrics["lower_wick_ratio"] >= 0.40
            and body_ratio >= 0.25
            and c_close > float(window[-2].high)
        ):
            return SetupClassificationResult(
                setup_type=SetupType.BUY_PULLBACK,
                direction="BUY",
                regime=regime.regime,
                pullback_depth_ratio=depth_ratio,
                pullback_duration=pullback_duration,
                body_ratio=body_ratio,
                wick_metrics=wick_metrics,
                continuation_confirmed=False,
                structural_status=StructuralStatus.PULLBACK,
                confidence=0.60,
                reasons=(
                    "weak_downtrend_pullback_buy_with_lower_wick_rejection",
                    f"lower_wick_ratio_{wick_metrics['lower_wick_ratio']:.2f}",
                ),
                candle_time=candle_time,
            )

        # Default unclear / awaiting confirmation
        return SetupClassificationResult(
            setup_type=SetupType.UNCLEAR,
            direction="NONE",
            regime=regime.regime,
            pullback_depth_ratio=depth_ratio,
            pullback_duration=pullback_duration,
            body_ratio=body_ratio,
            wick_metrics=wick_metrics,
            continuation_confirmed=False,
            structural_status=StructuralStatus.PULLBACK if not is_bearish_bar else StructuralStatus.TESTING,
            confidence=0.50,
            reasons=("awaiting_clear_continuation_or_pullback_confirmation",),
            candle_time=candle_time,
        )
