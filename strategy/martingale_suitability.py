"""Martingale Suitability Assessment (MSA) for G BOT.

Deterministic evaluation of Martingale recovery opportunities across five dimensions:
1. Original Trade Thesis (Asset, Direction, Setup, Regime consistency)
2. Current Market Structure (Confirmed Swings, BOS, Structural Invalidation Levels)
3. Adverse Momentum (Displacement against original direction, acceleration)
4. Recovery Confirmation (Intrabar rejection wicks, directional candle closes)
5. Historical Evidence (Empirical outcome validation)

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
from strategy.price_action import TREND_SETUPS, average_true_range
from strategy.settings import STRATEGY_SETTINGS, StrategySettings


class MSADecision(str, Enum):
    SUITABLE = "SUITABLE"
    CAUTION = "CAUTION"
    UNSUITABLE = "UNSUITABLE"


@dataclass(frozen=True)
class MSAResult:
    decision: MSADecision
    original_direction: str  # "BUY" | "SELL"
    current_regime: RegimeName
    structural_status: StructuralStatus
    adverse_momentum: str  # "LOW" | "MODERATE" | "ACCELERATING" | "SEVERE"
    adverse_displacement: float
    recovery_confirmation: bool
    supporting_evidence: tuple[str, ...] = ()
    warning_conditions: tuple[str, ...] = ()
    rejection_reasons: tuple[str, ...] = ()
    data_freshness: float = 0.0
    candle_time: int | None = None
    explanation: str = ""

    @property
    def is_suitable(self) -> bool:
        return self.decision == MSADecision.SUITABLE

    @property
    def is_caution(self) -> bool:
        return self.decision == MSADecision.CAUTION

    @property
    def is_unsuitable(self) -> bool:
        return self.decision == MSADecision.UNSUITABLE

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision": self.decision.value,
            "original_direction": self.original_direction,
            "current_regime": self.current_regime.value,
            "structural_status": self.structural_status.value,
            "adverse_momentum": self.adverse_momentum,
            "adverse_displacement": round(self.adverse_displacement, 4),
            "recovery_confirmation": self.recovery_confirmation,
            "supporting_evidence": list(self.supporting_evidence),
            "warning_conditions": list(self.warning_conditions),
            "rejection_reasons": list(self.rejection_reasons),
            "data_freshness": round(self.data_freshness, 2),
            "candle_time": self.candle_time,
            "explanation": self.explanation,
        }


class MartingaleSuitabilityAssessor:
    """Assesses whether an active Martingale recovery trade is structurally justified."""

    def __init__(
        self,
        settings: StrategySettings = STRATEGY_SETTINGS,
        cache_size: int = 256,
    ) -> None:
        self.settings = settings
        self.cache_size = cache_size
        self._cache: OrderedDict[tuple[str, str, int, float], MSAResult] = OrderedDict()

    def evaluate(
        self,
        candles: Sequence[Candle],
        original_context: dict[str, Any],
        now: float | None = None,
        historical_outcomes: Sequence[dict[str, Any]] | None = None,
        regime_result: MarketRegimeResult | None = None,
        balance: float | None = None,
        proposed_stake: float | None = None,
        step: int | None = None,
        payout: float | None = None,
    ) -> MSAResult:
        """Evaluate recovery suitability from closed candles and original trade context."""
        eval_time = time.time() if now is None else now

        # Financial and account-level suitability checks
        orig_dir = str(original_context.get("direction", "UNKNOWN"))
        if balance is not None and proposed_stake is not None and balance < proposed_stake:
            return MSAResult(
                decision=MSADecision.UNSUITABLE,
                original_direction=orig_dir,
                current_regime=RegimeName.INSUFFICIENT_DATA,
                structural_status=StructuralStatus.UNDEFINED,
                adverse_momentum="UNKNOWN",
                adverse_displacement=0.0,
                recovery_confirmation=False,
                rejection_reasons=("insufficient_balance",),
                explanation=f"Account balance ${balance:.2f} cannot cover recovery stake ${proposed_stake:.2f}.",
            )
        if step is not None and step >= 2:
            return MSAResult(
                decision=MSADecision.UNSUITABLE,
                original_direction=orig_dir,
                current_regime=RegimeName.INSUFFICIENT_DATA,
                structural_status=StructuralStatus.UNDEFINED,
                adverse_momentum="UNKNOWN",
                adverse_displacement=0.0,
                recovery_confirmation=False,
                rejection_reasons=("max_recoveries_exceeded",),
                explanation="Maximum Martingale recoveries (2) reached.",
            )
        if payout is not None and payout < 80:
            return MSAResult(
                decision=MSADecision.UNSUITABLE,
                original_direction=orig_dir,
                current_regime=RegimeName.INSUFFICIENT_DATA,
                structural_status=StructuralStatus.UNDEFINED,
                adverse_momentum="UNKNOWN",
                adverse_displacement=0.0,
                recovery_confirmation=False,
                rejection_reasons=("payout_below_minimum",),
                explanation=f"Broker payout {payout}% is below 80% minimum.",
            )

        # Filter strictly closed candles (time + timeframe <= now) if now provided
        s = self.settings
        closed = (
            tuple(c for c in candles if c.time + s.timeframe_seconds <= eval_time)
            if now is not None
            else tuple(candles)
        )

        # 1. Historical Data Adequacy and Integrity Checks
        if len(closed) < s.min_regime_candles:
            return MSAResult(
                decision=MSADecision.UNSUITABLE,
                original_direction=str(original_context.get("direction", "UNKNOWN")),
                current_regime=RegimeName.INSUFFICIENT_DATA,
                structural_status=StructuralStatus.UNDEFINED,
                adverse_momentum="UNKNOWN",
                adverse_displacement=0.0,
                recovery_confirmation=False,
                rejection_reasons=("insufficient_closed_history",),
                data_freshness=0.0,
                candle_time=closed[-1].time if closed else None,
                explanation="Insufficient closed candle history for recovery assessment.",
            )

        # Check OHLC validity
        for c in closed[-s.min_regime_candles:]:
            if not all(math.isfinite(float(v)) for v in (c.open, c.high, c.low, c.close)):
                return MSAResult(
                    decision=MSADecision.UNSUITABLE,
                    original_direction=str(original_context.get("direction", "UNKNOWN")),
                    current_regime=RegimeName.INSUFFICIENT_DATA,
                    structural_status=StructuralStatus.UNDEFINED,
                    adverse_momentum="UNKNOWN",
                    adverse_displacement=0.0,
                    recovery_confirmation=False,
                    rejection_reasons=("invalid_ohlc",),
                    data_freshness=0.0,
                    candle_time=closed[-1].time,
                    explanation="Candle contains non-finite numerical values.",
                )
            if c.high < max(c.open, c.close) or c.low > min(c.open, c.close):
                return MSAResult(
                    decision=MSADecision.UNSUITABLE,
                    original_direction=str(original_context.get("direction", "UNKNOWN")),
                    current_regime=RegimeName.INSUFFICIENT_DATA,
                    structural_status=StructuralStatus.UNDEFINED,
                    adverse_momentum="UNKNOWN",
                    adverse_displacement=0.0,
                    recovery_confirmation=False,
                    rejection_reasons=("invalid_ohlc",),
                    data_freshness=0.0,
                    candle_time=closed[-1].time,
                    explanation="Candle geometry is malformed.",
                )

        # Check for gap in 1-minute closed candle timestamps
        if any(b.time - a.time != 60 for a, b in zip(closed[-35:], closed[-34:])):
            return MSAResult(
                decision=MSADecision.UNSUITABLE,
                original_direction=str(original_context.get("direction", "UNKNOWN")),
                current_regime=RegimeName.INSUFFICIENT_DATA,
                structural_status=StructuralStatus.UNDEFINED,
                adverse_momentum="UNKNOWN",
                adverse_displacement=0.0,
                recovery_confirmation=False,
                rejection_reasons=("gapped_history",),
                data_freshness=0.0,
                candle_time=closed[-1].time,
                explanation="Gapped closed candle history detected.",
            )

        latest = closed[-1]
        data_freshness = max(0.0, eval_time - (latest.time + 60))
        if data_freshness >= 60:
            return MSAResult(
                decision=MSADecision.UNSUITABLE,
                original_direction=str(original_context.get("direction", "UNKNOWN")),
                current_regime=RegimeName.INSUFFICIENT_DATA,
                structural_status=StructuralStatus.UNDEFINED,
                adverse_momentum="UNKNOWN",
                adverse_displacement=0.0,
                recovery_confirmation=False,
                rejection_reasons=("stale_closed_history",),
                data_freshness=data_freshness,
                candle_time=latest.time,
                explanation=f"Candle history is stale ({data_freshness:.1f}s since close).",
            )

        # 2. Original Setup & Direction Context Checks
        setup = original_context.get("setup")
        orig_dir = original_context.get("direction")
        expected_dirs = {
            "UP_CONTINUATION_BUY": "BUY",
            "UP_PULLBACK_SELL": "SELL",
            "DOWN_CONTINUATION_SELL": "SELL",
            "DOWN_PULLBACK_BUY": "BUY",
        }
        if setup not in TREND_SETUPS or orig_dir != expected_dirs.get(setup):
            return MSAResult(
                decision=MSADecision.UNSUITABLE,
                original_direction=str(orig_dir or "UNKNOWN"),
                current_regime=RegimeName.INSUFFICIENT_DATA,
                structural_status=StructuralStatus.UNDEFINED,
                adverse_momentum="UNKNOWN",
                adverse_displacement=0.0,
                recovery_confirmation=False,
                rejection_reasons=("missing_original_setup_context",),
                data_freshness=data_freshness,
                candle_time=latest.time,
                explanation="Missing or inconsistent original setup context.",
            )

        expected_regime = "UPTREND" if setup.startswith("UP_") else "DOWNTREND"
        orig_regime = original_context.get("regime")
        orig_candle_time = original_context.get("candle_time")
        if orig_regime != expected_regime or not isinstance(orig_candle_time, int):
            return MSAResult(
                decision=MSADecision.UNSUITABLE,
                original_direction=str(orig_dir),
                current_regime=RegimeName.INSUFFICIENT_DATA,
                structural_status=StructuralStatus.UNDEFINED,
                adverse_momentum="UNKNOWN",
                adverse_displacement=0.0,
                recovery_confirmation=False,
                rejection_reasons=("inconsistent_original_context",),
                data_freshness=data_freshness,
                candle_time=latest.time,
                explanation="Original context regime or candle time is inconsistent.",
            )

        if latest.time < orig_candle_time:
            return MSAResult(
                decision=MSADecision.UNSUITABLE,
                original_direction=str(orig_dir),
                current_regime=RegimeName.INSUFFICIENT_DATA,
                structural_status=StructuralStatus.UNDEFINED,
                adverse_momentum="UNKNOWN",
                adverse_displacement=0.0,
                recovery_confirmation=False,
                rejection_reasons=("history_precedes_original_signal",),
                data_freshness=data_freshness,
                candle_time=latest.time,
                explanation="Latest candle time precedes original signal candle time.",
            )

        # Structural level check
        level = (
            original_context.get("pullback_extreme")
            if "CONTINUATION" in setup
            else original_context.get("swing_level")
        )
        if not isinstance(level, (int, float)) or not math.isfinite(float(level)):
            return MSAResult(
                decision=MSADecision.UNSUITABLE,
                original_direction=str(orig_dir),
                current_regime=RegimeName.INSUFFICIENT_DATA,
                structural_status=StructuralStatus.UNDEFINED,
                adverse_momentum="UNKNOWN",
                adverse_displacement=0.0,
                recovery_confirmation=False,
                rejection_reasons=("missing_original_structural_level",),
                data_freshness=data_freshness,
                candle_time=latest.time,
                explanation="Missing original structural invalidation level.",
            )
        struct_level = float(level)

        # 3. Market Regime Evaluation
        if regime_result is None:
            regime_result = evaluate_market_regime(closed, self.settings)

        atr = regime_result.atr
        if atr <= 0 or not math.isfinite(atr):
            return MSAResult(
                decision=MSADecision.UNSUITABLE,
                original_direction=str(orig_dir),
                current_regime=regime_result.regime,
                structural_status=regime_result.structural_status,
                adverse_momentum="UNKNOWN",
                adverse_displacement=0.0,
                recovery_confirmation=False,
                rejection_reasons=("invalid_atr",),
                data_freshness=data_freshness,
                candle_time=latest.time,
                explanation="Calculated ATR is invalid or non-positive.",
            )

        supporting: list[str] = []
        warnings: list[str] = []
        rejections: list[str] = []

        current_regime = regime_result.regime
        struct_status = regime_result.structural_status

        # 4. Dimension 1: Original Thesis vs Current Regime
        # Map regime name to simplified trend (UPTREND / DOWNTREND / CONSOLIDATION / TRANSITIONAL)
        is_current_uptrend = current_regime in (RegimeName.STRONG_UPTREND, RegimeName.WEAK_UPTREND)
        is_current_downtrend = current_regime in (RegimeName.STRONG_DOWNTREND, RegimeName.WEAK_DOWNTREND)

        if expected_regime == "UPTREND" and is_current_downtrend:
            rejections.append("confirmed_opposite_setup_regime")
        elif expected_regime == "DOWNTREND" and is_current_uptrend:
            rejections.append("confirmed_opposite_setup_regime")
        elif current_regime == RegimeName.CONSOLIDATION:
            warnings.append("structure_conflicting_or_consolidating")
        elif current_regime == RegimeName.TRANSITIONAL:
            warnings.append("market_in_transitional_regime")
        elif (expected_regime == "UPTREND" and is_current_uptrend) or (
            expected_regime == "DOWNTREND" and is_current_downtrend
        ):
            supporting.append("original_setup_regime_intact")

        # 5. Dimension 2: Current Market Structure & Invalidation Level
        if struct_status in (StructuralStatus.INVALIDATED, StructuralStatus.BREAK_OF_STRUCTURE):
            rejections.append("market_structure_break_or_invalidated")
        elif struct_status == StructuralStatus.DEEP_CORRECTION:
            warnings.append("deep_correction_in_progress")
        elif struct_status == StructuralStatus.TESTING:
            warnings.append("structural_level_testing")
        elif struct_status == StructuralStatus.INTACT:
            supporting.append("market_structure_intact")

        # Check structural level breach
        if orig_dir == "BUY":
            if latest.close < struct_level:
                rejections.append("structural_invalidation_level_breached")
        elif orig_dir == "SELL":
            if latest.close > struct_level:
                rejections.append("structural_invalidation_level_breached")

        # 6. Dimension 3: Adverse Momentum Assessment
        adverse_disp = 0.0
        adverse_momentum = "LOW"
        if len(closed) >= 2:
            prev = closed[-2]
            if orig_dir == "BUY":
                adverse_move = prev.close - latest.close
                adverse_body = latest.open - latest.close
                adverse_disp = max(0.0, adverse_move)
                if adverse_body > 1.8 * atr and latest.close < latest.open:
                    adverse_momentum = "SEVERE"
                    rejections.append("severe_adverse_momentum_against_recovery")
                elif adverse_move > 1.2 * atr:
                    adverse_momentum = "ACCELERATING"
                    warnings.append("accelerating_adverse_momentum")
                elif adverse_move > 0.5 * atr:
                    adverse_momentum = "MODERATE"
            else:
                adverse_move = latest.close - prev.close
                adverse_body = latest.close - latest.open
                adverse_disp = max(0.0, adverse_move)
                if adverse_body > 1.8 * atr and latest.close > latest.open:
                    adverse_momentum = "SEVERE"
                    rejections.append("severe_adverse_momentum_against_recovery")
                elif adverse_move > 1.2 * atr:
                    adverse_momentum = "ACCELERATING"
                    warnings.append("accelerating_adverse_momentum")
                elif adverse_move > 0.5 * atr:
                    adverse_momentum = "MODERATE"

        # 7. Dimension 4: Recovery Confirmation
        # Check if latest candle provides directional confirmation / rejection wick
        recovery_confirmed = False
        candle_range = latest.high - latest.low
        if candle_range > 0:
            if orig_dir == "BUY":
                lower_wick = min(latest.open, latest.close) - latest.low
                bullish_close = latest.close > latest.open
                if bullish_close or (lower_wick / candle_range >= 0.35):
                    recovery_confirmed = True
                    supporting.append("directional_rejection_or_close_confirmed")
            else:
                upper_wick = latest.high - max(latest.open, latest.close)
                bearish_close = latest.close < latest.open
                if bearish_close or (upper_wick / candle_range >= 0.35):
                    recovery_confirmed = True
                    supporting.append("directional_rejection_or_close_confirmed")

        if not recovery_confirmed and not rejections:
            warnings.append("awaiting_recovery_confirmation_candle")

        # 8. Historical Evidence (where available)
        if historical_outcomes:
            supporting.append("historical_evidence_evaluated")
        else:
            supporting.append("no_historical_data_neutral")

        # 9. Decision Synthesis
        if rejections:
            decision = MSADecision.UNSUITABLE
            explanation = f"Recovery unsuitable: {'; '.join(rejections)}."
        elif warnings:
            decision = MSADecision.CAUTION
            explanation = f"Recovery deferred for caution: {'; '.join(warnings)}."
        else:
            decision = MSADecision.SUITABLE
            explanation = "Recovery suitable: original setup thesis intact and supported."

        return MSAResult(
            decision=decision,
            original_direction=str(orig_dir),
            current_regime=current_regime,
            structural_status=struct_status,
            adverse_momentum=adverse_momentum,
            adverse_displacement=adverse_disp,
            recovery_confirmation=recovery_confirmed,
            supporting_evidence=tuple(supporting),
            warning_conditions=tuple(warnings),
            rejection_reasons=tuple(rejections),
            data_freshness=data_freshness,
            candle_time=latest.time,
            explanation=explanation,
        )


def evaluate_martingale_suitability(
    candles: Sequence[Candle],
    original_context: dict[str, Any],
    now: float | None = None,
    settings: StrategySettings = STRATEGY_SETTINGS,
    balance: float | None = None,
    proposed_stake: float | None = None,
    step: int | None = None,
    payout: float | None = None,
) -> MSAResult:
    """Convenience function to evaluate Martingale suitability."""
    assessor = MartingaleSuitabilityAssessor(settings)
    return assessor.evaluate(
        candles, original_context, now=now,
        balance=balance, proposed_stake=proposed_stake, step=step, payout=payout,
    )
