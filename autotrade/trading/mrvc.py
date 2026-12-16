"""Recovery permission derived from Martingale Suitability Assessment (MSA) & Regime Rules."""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Sequence

from data.candles import Candle
from strategy.martingale_suitability import (
    MSADecision,
    MSAResult,
    evaluate_martingale_suitability,
)


class MRVCDecision(str, Enum):
    VALID = "VALID"
    INVALIDATED = "INVALIDATED"
    UNCERTAIN = "UNCERTAIN"
    DATA_UNAVAILABLE = "DATA_UNAVAILABLE"


@dataclass(frozen=True)
class MRVCResult:
    decision: MRVCDecision
    reason: str
    invalidation_level: float | None = None
    candle_time: int | None = None
    candle_close: float | None = None
    msa: MSAResult | None = None


def validate_recovery_thesis(
    candles: Sequence[Candle],
    context: dict[str, Any],
    now: float,
) -> MRVCResult:
    """Validate Martingale recovery thesis using the deterministic MSA engine.

    Backward-compatible adapter mapping MSA intelligence into MRVCResult:
    - Data/integrity faults -> DATA_UNAVAILABLE with specific reason
    - SUITABLE -> VALID
    - CAUTION -> UNCERTAIN
    - UNSUITABLE -> INVALIDATED
    """
    msa = evaluate_martingale_suitability(candles, context, now=now)
    latest = candles[-1] if candles else None

    level = (
        context.get("pullback_extreme")
        if "CONTINUATION" in str(context.get("setup", ""))
        else context.get("swing_level")
    )
    inv_level = float(level) if isinstance(level, (int, float)) else None

    # Map data unavailability reasons
    data_reasons = {
        "insufficient_closed_history",
        "invalid_ohlc",
        "gapped_history",
        "stale_closed_history",
        "missing_original_setup_context",
        "inconsistent_original_context",
        "history_precedes_original_signal",
        "invalid_atr",
        "missing_original_structural_level",
    }
    first_rej = msa.rejection_reasons[0] if msa.rejection_reasons else None
    if first_rej in data_reasons:
        return MRVCResult(
            decision=MRVCDecision.DATA_UNAVAILABLE,
            reason=first_rej,
            invalidation_level=inv_level,
            candle_time=msa.candle_time,
            candle_close=float(latest.close) if latest else None,
            msa=msa,
        )

    if msa.decision == MSADecision.UNSUITABLE:
        reason = first_rej or "msa_unsuitable"
        return MRVCResult(
            decision=MRVCDecision.INVALIDATED,
            reason=reason,
            invalidation_level=inv_level,
            candle_time=msa.candle_time,
            candle_close=float(latest.close) if latest else None,
            msa=msa,
        )
    elif msa.decision == MSADecision.CAUTION:
        reason = msa.warning_conditions[0] if msa.warning_conditions else "msa_caution_pending_confirmation"
        return MRVCResult(
            decision=MRVCDecision.UNCERTAIN,
            reason=reason,
            invalidation_level=inv_level,
            candle_time=msa.candle_time,
            candle_close=float(latest.close) if latest else None,
            msa=msa,
        )
    else:  # SUITABLE
        reason = "original_setup_regime_intact"
        return MRVCResult(
            decision=MRVCDecision.VALID,
            reason=reason,
            invalidation_level=inv_level,
            candle_time=msa.candle_time,
            candle_close=float(latest.close) if latest else None,
            msa=msa,
        )
