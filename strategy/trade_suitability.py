"""Trade Suitability Engine (TSE) for G BOT.

Deterministic evaluation of individual trade opportunities across six structural dimensions:
1. Market Regime (MarketRegimeEngine)
2. Setup Quality (SetupClassifier)
3. Structural Integrity (Confirmed Swings & Invalidation Levels)
4. Momentum & Displacement (Slope, Efficiency, Adverse Movement)
5. Volatility & Market Conditions (ATR Viability, Abnormal Expansion, Freshness)
6. Historical Behaviour (Empirical Outcome Filtering)

Pure in-memory calculation; zero external network, LLM, or database dependencies.
"""

from __future__ import annotations

import math
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Sequence

from data.candles import Candle
from strategy.market_regime import (
    MarketRegimeEngine,
    MarketRegimeResult,
    RegimeName,
    StructuralStatus,
    TrendDirection,
    evaluate_market_regime,
)
from strategy.price_action import average_true_range
from strategy.settings import STRATEGY_SETTINGS, StrategySettings
from strategy.setup_classifier import (
    SetupClassificationResult,
    SetupClassifier,
    SetupType,
)


class TSEDecision(str, Enum):
    APPROVED = "APPROVED"
    CAUTION = "CAUTION"
    REJECTED = "REJECTED"


@dataclass(frozen=True)
class TSEResult:
    decision: TSEDecision
    asset: str
    direction: str  # "BUY" | "SELL"
    regime: RegimeName
    setup_type: SetupType
    structural_status: StructuralStatus
    momentum_score: float  # -1.0 to 1.0 (positive in trade direction)
    volatility_score: float  # 0.0 to 1.0
    supporting_evidence: tuple[str, ...] = ()
    warning_conditions: tuple[str, ...] = ()
    rejection_reasons: tuple[str, ...] = ()
    timestamp: float = field(default_factory=time.time)
    candle_time: int | None = None
    explanation: str = ""

    @property
    def is_approved(self) -> bool:
        return self.decision == TSEDecision.APPROVED

    @property
    def is_caution(self) -> bool:
        return self.decision == TSEDecision.CAUTION

    @property
    def is_rejected(self) -> bool:
        return self.decision == TSEDecision.REJECTED

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision": self.decision.value,
            "asset": self.asset,
            "direction": self.direction,
            "regime": self.regime.value,
            "setup_type": self.setup_type.value,
            "structural_status": self.structural_status.value,
            "momentum_score": round(self.momentum_score, 4),
            "volatility_score": round(self.volatility_score, 4),
            "supporting_evidence": list(self.supporting_evidence),
            "warning_conditions": list(self.warning_conditions),
            "rejection_reasons": list(self.rejection_reasons),
            "timestamp": self.timestamp,
            "candle_time": self.candle_time,
            "explanation": self.explanation,
        }


class TradeSuitabilityEngine:
    """Shared Trade Suitability Engine evaluating individual trade opportunities."""

    def __init__(
        self,
        settings: StrategySettings = STRATEGY_SETTINGS,
        cache_size: int = 256,
    ) -> None:
        self.settings = settings
        self.classifier = SetupClassifier(settings)
        self.regime_engine = MarketRegimeEngine(persistence_threshold=2)
        self.cache_size = cache_size
        self._cache: OrderedDict[tuple[str, str, int, float], TSEResult] = OrderedDict()

    def evaluate(
        self,
        candles: Sequence[Candle],
        direction: str,
        asset: str = "",
        now: float | None = None,
        historical_outcomes: Sequence[dict[str, Any]] | None = None,
        regime_result: MarketRegimeResult | None = None,
        setup_result: SetupClassificationResult | None = None,
        setup: str | None = None,
    ) -> TSEResult:
        """Evaluate an individual trade opportunity from closed candles."""
        eval_time = time.time() if now is None else now
        norm_dir = direction.upper()
        if norm_dir in ("CALL", "BUY"):
            norm_dir = "BUY"
        elif norm_dir in ("PUT", "SELL"):
            norm_dir = "SELL"

        # 1. Basic Data & Geometry Sanity Checks
        if len(candles) < self.settings.min_regime_candles:
            return TSEResult(
                decision=TSEDecision.REJECTED,
                asset=asset,
                direction=norm_dir,
                regime=RegimeName.INSUFFICIENT_DATA,
                setup_type=SetupType.UNCLEAR,
                structural_status=StructuralStatus.UNDEFINED,
                momentum_score=0.0,
                volatility_score=0.0,
                rejection_reasons=("insufficient_candle_history",),
                timestamp=eval_time,
                candle_time=candles[-1].time if candles else None,
                explanation="Insufficient closed candle history for structural assessment.",
            )

        # Check OHLC validity
        for c in candles[-self.settings.min_regime_candles:]:
            if not all(math.isfinite(float(v)) for v in (c.open, c.high, c.low, c.close)):
                return TSEResult(
                    decision=TSEDecision.REJECTED,
                    asset=asset,
                    direction=norm_dir,
                    regime=RegimeName.INSUFFICIENT_DATA,
                    setup_type=SetupType.UNCLEAR,
                    structural_status=StructuralStatus.UNDEFINED,
                    momentum_score=0.0,
                    volatility_score=0.0,
                    rejection_reasons=("malformed_candle_data",),
                    timestamp=eval_time,
                    candle_time=candles[-1].time,
                    explanation="Candle contains non-finite numerical values.",
                )
            if c.high < max(c.open, c.close) or c.low > min(c.open, c.close):
                return TSEResult(
                    decision=TSEDecision.REJECTED,
                    asset=asset,
                    direction=norm_dir,
                    regime=RegimeName.INSUFFICIENT_DATA,
                    setup_type=SetupType.UNCLEAR,
                    structural_status=StructuralStatus.UNDEFINED,
                    momentum_score=0.0,
                    volatility_score=0.0,
                    rejection_reasons=("malformed_candle_data",),
                    timestamp=eval_time,
                    candle_time=candles[-1].time,
                    explanation="Candle geometry is malformed (high < max or low > min).",
                )

        latest = candles[-1]
        candle_time = latest.time

        # Stale candle data protection (> 60s since candle close)
        if now is not None:
            close_time = latest.time + 60
            if now - close_time > 60:
                return TSEResult(
                    decision=TSEDecision.REJECTED,
                    asset=asset,
                    direction=norm_dir,
                    regime=RegimeName.INSUFFICIENT_DATA,
                    setup_type=SetupType.UNCLEAR,
                    structural_status=StructuralStatus.UNDEFINED,
                    momentum_score=0.0,
                    volatility_score=0.0,
                    rejection_reasons=("stale_candle_data",),
                    timestamp=eval_time,
                    candle_time=candle_time,
                    explanation=f"Candle history is stale ({now - close_time:.1f}s since close).",
                )

        # Cache check
        cache_key = (asset, norm_dir, candle_time, round(latest.close, 6), setup or "")
        if cache_key in self._cache:
            hit = self._cache[cache_key]
            self._cache.move_to_end(cache_key)
            return hit

        # 2. Market Regime & Setup Classifier Invocations
        if regime_result is None:
            regime_result = evaluate_market_regime(candles, self.settings)
        if setup_result is None:
            setup_result = self.classifier.classify(candles, regime_result)

        supporting: list[str] = []
        warnings: list[str] = []
        rejections: list[str] = []

        # 3. Dimension 1: Market Regime Assessment
        regime = regime_result.regime
        struct_status = regime_result.structural_status

        if regime == RegimeName.INSUFFICIENT_DATA:
            rejections.append("regime_insufficient_data")
        elif struct_status in (StructuralStatus.INVALIDATED, StructuralStatus.BREAK_OF_STRUCTURE):
            rejections.append(f"market_structure_{struct_status.value.lower()}")

        # Trend agreement
        is_bullish_trend = regime in (RegimeName.STRONG_UPTREND, RegimeName.WEAK_UPTREND)
        is_bearish_trend = regime in (RegimeName.STRONG_DOWNTREND, RegimeName.WEAK_DOWNTREND)

        is_trend_aligned = (
            (norm_dir == "BUY" and is_bullish_trend)
            or (norm_dir == "SELL" and is_bearish_trend)
        )
        is_countertrend = (
            (norm_dir == "BUY" and is_bearish_trend)
            or (norm_dir == "SELL" and is_bullish_trend)
        )

        # Identify whether this is a structurally recognized trend pullback/retracement
        is_pullback = (
            bool(setup and "PULLBACK" in setup)
            or (
                setup_result is not None
                and setup_result.setup_type in (SetupType.SELL_PULLBACK, SetupType.BUY_PULLBACK)
                and setup_result.direction == norm_dir
                and setup is not None
            )
        )

        if is_trend_aligned:
            supporting.append(f"trend_direction_aligned_{regime.value.lower()}")
        elif is_pullback:
            # A confirmed trend pullback retracement is structurally evaluated rather than rejected as countertrend
            if struct_status in (StructuralStatus.INTACT, StructuralStatus.PULLBACK, StructuralStatus.TESTING):
                supporting.append("trend_pullback_structurally_confirmed")
            else:
                warnings.append(f"trend_pullback_with_structural_status_{struct_status.value.lower()}")
        elif is_countertrend:
            # Genuine countertrend trades (not a recognized pullback setup) require exceptional setup quality
            if regime in (RegimeName.STRONG_UPTREND, RegimeName.STRONG_DOWNTREND):
                rejections.append("countertrend_in_strong_regime_unsupported")
            else:
                warnings.append("countertrend_in_weak_regime_requires_confirmation")

        if regime == RegimeName.CONSOLIDATION:
            warnings.append("market_in_consolidation_requires_boundary_confirmation")
        elif regime == RegimeName.TRANSITIONAL:
            warnings.append("market_in_transitional_regime")

        # 4. Dimension 2: Setup Quality Assessment
        setup_type = setup_result.setup_type
        if is_pullback and setup_type == SetupType.UNCLEAR:
            setup_type = SetupType.SELL_PULLBACK if norm_dir == "SELL" else SetupType.BUY_PULLBACK

        # Direction match with setup classifier
        if setup_result.direction not in ("NONE", norm_dir) and not is_pullback:
            rejections.append(f"setup_direction_contradiction_{setup_result.direction.lower()}")

        if setup_type == SetupType.UNCLEAR:
            if not is_trend_aligned and not is_pullback:
                rejections.append("unclear_setup_structure")
            else:
                warnings.append("setup_unconfirmed_pending_confirmation")
        else:
            supporting.append(f"setup_classified_{setup_type.value.lower()}")

        # Pullback characteristics
        if setup_result.pullback_depth_ratio > 0.75 or struct_status == StructuralStatus.DEEP_CORRECTION:
            warnings.append("deep_pullback_correction")
        elif 0.15 <= setup_result.pullback_depth_ratio <= 0.65:
            supporting.append("healthy_pullback_depth")

        # Microstructure characteristics
        if setup_result.body_ratio >= 0.50:
            supporting.append("decisive_candle_body")
        elif setup_result.body_ratio < 0.20:
            warnings.append("indecisive_candle_body_doji")

        # 5. Dimension 3: Structural Integrity & Invalidation Level
        if struct_status == StructuralStatus.INTACT:
            supporting.append("structural_highs_lows_intact")
        elif struct_status == StructuralStatus.TESTING:
            warnings.append("structural_level_currently_testing")

        # Invalidation level proximity
        inv_level = regime_result.invalidation_level
        atr = regime_result.atr
        if inv_level is not None and atr > 0:
            if norm_dir == "BUY":
                if latest.close <= inv_level:
                    rejections.append("price_breached_invalidation_level")
                elif latest.close - inv_level < 0.15 * atr:
                    warnings.append("price_adjacent_to_invalidation_level")
            elif norm_dir == "SELL":
                if latest.close >= inv_level:
                    rejections.append("price_breached_invalidation_level")
                elif inv_level - latest.close < 0.15 * atr:
                    warnings.append("price_adjacent_to_invalidation_level")

        # 6. Dimension 4: Momentum & Displacement Assessment
        slope = regime_result.normalized_slope
        if norm_dir == "BUY":
            momentum_score = math.tanh(slope * 5.0)
        else:
            momentum_score = math.tanh(-slope * 5.0)

        # Check for sharp adverse displacement in recent 2 candles
        if len(candles) >= 2 and atr > 0:
            prev = candles[-2]
            if norm_dir == "BUY":
                adverse_move = prev.close - latest.close
                adverse_body = latest.open - latest.close
                if adverse_body > 1.8 * atr and latest.close < latest.open:
                    rejections.append("severe_adverse_momentum")
                elif adverse_move > 1.2 * atr:
                    warnings.append("moderate_adverse_displacement")
            else:
                adverse_move = latest.close - prev.close
                adverse_body = latest.close - latest.open
                if adverse_body > 1.8 * atr and latest.close > latest.open:
                    rejections.append("severe_adverse_momentum")
                elif adverse_move > 1.2 * atr:
                    warnings.append("moderate_adverse_displacement")

        if regime_result.directional_efficiency >= 0.40 and is_trend_aligned:
            supporting.append("strong_directional_efficiency")

        # 7. Dimension 5: Volatility & Market Conditions
        if atr <= 0 or not math.isfinite(atr):
            rejections.append("invalid_atr_volatility")
            volatility_score = 0.0
        else:
            latest_range = latest.high - latest.low
            vol_ratio = latest_range / atr
            volatility_score = min(1.0, max(0.0, vol_ratio / 2.0))
            if vol_ratio > 3.5:
                warnings.append("abnormal_volatility_expansion")
                if is_countertrend:
                    rejections.append("abnormal_expansion_against_trade")

        # 8. Dimension 6: Historical Behaviour (where available)
        if historical_outcomes:
            matching = [
                h for h in historical_outcomes
                if h.get("setup") == setup_type.value and h.get("regime") == regime.value
            ]
            if len(matching) >= 10:
                wins = sum(1 for h in matching if h.get("result") == "win")
                win_rate = wins / len(matching)
                if win_rate < 0.35:
                    warnings.append("historical_win_rate_subpar")
                elif win_rate >= 0.60:
                    supporting.append("historical_win_rate_favourable")
            else:
                supporting.append("historical_sample_insufficient_neutral")
        else:
            supporting.append("no_historical_data_neutral")

        # 9. Decision Synthesis
        is_pullback_approved = (
            is_pullback
            and not rejections
            and not warnings
            and struct_status in (StructuralStatus.INTACT, StructuralStatus.PULLBACK, StructuralStatus.TESTING)
            and (setup_result is None or setup_result.pullback_depth_ratio <= 0.70)
        )

        if rejections:
            decision = TSEDecision.REJECTED
            explanation = f"Trade rejected: {'; '.join(rejections)}."
        elif warnings or (setup_type == SetupType.UNCLEAR and not is_pullback):
            decision = TSEDecision.CAUTION
            reasons_summary = warnings if warnings else ["setup_requires_further_confirmation"]
            explanation = f"Trade deferred for caution: {'; '.join(reasons_summary)}."
        elif not is_trend_aligned and not is_pullback_approved:
            decision = TSEDecision.CAUTION
            explanation = "Trade deferred for caution: countertrend setup requires further confirmation."
        else:
            decision = TSEDecision.APPROVED
            setup_desc = "pullback retracement" if is_pullback else "continuation"
            explanation = f"Trade approved: {regime.value} {setup_type.value} ({setup_desc}) with intact structure."

        result = TSEResult(
            decision=decision,
            asset=asset,
            direction=norm_dir,
            regime=regime,
            setup_type=setup_type,
            structural_status=struct_status,
            momentum_score=momentum_score,
            volatility_score=volatility_score,
            supporting_evidence=tuple(supporting),
            warning_conditions=tuple(warnings),
            rejection_reasons=tuple(rejections),
            timestamp=eval_time,
            candle_time=candle_time,
            explanation=explanation,
        )

        # Store in cache
        if len(self._cache) >= self.cache_size:
            self._cache.popitem(last=False)
        self._cache[cache_key] = result

        return result


def evaluate_trade_suitability(
    candles: Sequence[Candle],
    direction: str,
    asset: str = "",
    now: float | None = None,
    settings: StrategySettings = STRATEGY_SETTINGS,
) -> TSEResult:
    """Convenience function to evaluate trade suitability without managing an engine instance."""
    engine = TradeSuitabilityEngine(settings)
    return engine.evaluate(candles, direction, asset=asset, now=now)
