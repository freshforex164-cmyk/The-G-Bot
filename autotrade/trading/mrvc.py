"""Recovery permission derived only from the existing price-action regime rules."""
from dataclasses import dataclass
from enum import Enum
from math import isfinite
from typing import Sequence

from data.candles import Candle
from strategy.price_action import TREND_SETUPS, classify_regime, average_true_range
from strategy.settings import STRATEGY_SETTINGS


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


def validate_recovery_thesis(candles: Sequence[Candle], context: dict, now: float) -> MRVCResult:
    """No generic swing thresholds: the existing classifier is the sole regime authority.

    The strategy has no explicit pullback close-invalidation rule. Only a confirmed
    opposite regime invalidates its setup regime; consolidation remains uncertain.
    Original direction is never inferred from the executed/reversed broker direction.
    """
    s = STRATEGY_SETTINGS
    closed = tuple(c for c in candles if c.time + s.timeframe_seconds <= now)
    if len(closed) < s.min_regime_candles:
        return MRVCResult(MRVCDecision.DATA_UNAVAILABLE, "insufficient_closed_history")
    if any(not all(isfinite(float(v)) for v in (c.open, c.high, c.low, c.close))
           or c.high < max(c.open, c.close, c.low) or c.low > min(c.open, c.close)
           for c in closed):
        return MRVCResult(MRVCDecision.DATA_UNAVAILABLE, "invalid_ohlc")
    if any(b.time - a.time != 60 for a, b in zip(closed, closed[1:])):
        return MRVCResult(MRVCDecision.DATA_UNAVAILABLE, "gapped_history")
    latest = closed[-1]
    if now - (latest.time + 60) >= 60:
        return MRVCResult(MRVCDecision.DATA_UNAVAILABLE, "stale_closed_history")
    setup = context.get("setup")
    directions = {"UP_CONTINUATION_BUY": "BUY", "UP_PULLBACK_SELL": "SELL",
                  "DOWN_CONTINUATION_SELL": "SELL", "DOWN_PULLBACK_BUY": "BUY"}
    if setup not in TREND_SETUPS or context.get("direction") != directions.get(setup):
        return MRVCResult(MRVCDecision.DATA_UNAVAILABLE, "missing_original_setup_context")
    original_regime = "UPTREND" if setup.startswith("UP_") else "DOWNTREND"
    if context.get("regime") != original_regime or not isinstance(context.get("candle_time"), int):
        return MRVCResult(MRVCDecision.DATA_UNAVAILABLE, "inconsistent_original_context")
    if latest.time < context["candle_time"]:
        return MRVCResult(MRVCDecision.DATA_UNAVAILABLE, "history_precedes_original_signal")
    atr = average_true_range(closed[-s.regime_lookback:], s.atr_period)
    if atr is None or not isfinite(atr) or atr <= 0:
        return MRVCResult(MRVCDecision.DATA_UNAVAILABLE, "invalid_atr")
    current = classify_regime(closed)
    level = context.get("pullback_extreme") if "CONTINUATION" in setup else context.get("swing_level")
    if not isinstance(level, (int, float)) or not isfinite(level):
        return MRVCResult(MRVCDecision.DATA_UNAVAILABLE, "missing_original_structural_level")
    if current.name == "CONSOLIDATION":
        decision, reason = MRVCDecision.UNCERTAIN, "structure_conflicting_or_consolidating"
    elif current.name != original_regime:
        decision, reason = MRVCDecision.INVALIDATED, "confirmed_opposite_setup_regime"
    else:
        decision, reason = MRVCDecision.VALID, "original_setup_regime_intact"
    return MRVCResult(decision, reason, float(level), latest.time, float(latest.close))
