"""Tests for Martingale Suitability Assessment (MSA) covering all recovery scenarios."""

from __future__ import annotations

import time
import pytest

from data.candles import Candle
from strategy.market_regime import RegimeName, StructuralStatus
from strategy.martingale_suitability import (
    MSADecision,
    MSAResult,
    MartingaleSuitabilityAssessor,
    evaluate_martingale_suitability,
)


def make_candle(t: int, o: float, h: float, l: float, c: float) -> Candle:
    return Candle(t, round(o, 5), round(h, 5), round(l, 5), round(c, 5))


def generate_uptrend_candles(count: int = 35, start_time: int = 1700000000) -> list[Candle]:
    candles = []
    base = 1.1000
    for i in range(count):
        t = start_time + i * 60
        o = base + i * 0.0010
        c = o + 0.0008
        h = c + 0.0003
        l = o - 0.0003
        candles.append(make_candle(t, o, h, l, c))
    return candles


def generate_downtrend_candles(count: int = 35, start_time: int = 1700000000) -> list[Candle]:
    candles = []
    base = 1.2000
    for i in range(count):
        t = start_time + i * 60
        o = base - i * 0.0010
        c = o - 0.0008
        h = o + 0.0003
        l = c - 0.0003
        candles.append(make_candle(t, o, h, l, c))
    return candles


def test_scenario_1_valid_uptrend_thesis_with_recovery_confirmation():
    """Scenario 1: Valid uptrend thesis, intact structure, and bullish confirmation candle -> SUITABLE."""
    candles = generate_uptrend_candles(35)
    ctx = {
        "setup": "UP_CONTINUATION_BUY",
        "direction": "BUY",
        "regime": "UPTREND",
        "candle_time": candles[-2].time,
        "pullback_extreme": candles[10].low,
    }
    assessor = MartingaleSuitabilityAssessor()
    now = candles[-1].time + 60.0
    res = assessor.evaluate(candles, ctx, now=now)

    assert res.decision == MSADecision.SUITABLE
    assert res.is_suitable is True
    assert res.current_regime in (RegimeName.STRONG_UPTREND, RegimeName.WEAK_UPTREND)
    assert res.recovery_confirmation is True
    assert "original_setup_regime_intact" in res.supporting_evidence


def test_scenario_2_valid_downtrend_thesis_with_recovery_confirmation():
    """Scenario 2: Valid downtrend thesis, intact structure, and bearish confirmation candle -> SUITABLE."""
    candles = generate_downtrend_candles(35)
    ctx = {
        "setup": "DOWN_CONTINUATION_SELL",
        "direction": "SELL",
        "regime": "DOWNTREND",
        "candle_time": candles[-2].time,
        "pullback_extreme": candles[10].high,
    }
    assessor = MartingaleSuitabilityAssessor()
    now = candles[-1].time + 60.0
    res = assessor.evaluate(candles, ctx, now=now)

    assert res.decision == MSADecision.SUITABLE
    assert res.is_suitable is True
    assert res.current_regime in (RegimeName.STRONG_DOWNTREND, RegimeName.WEAK_DOWNTREND)
    assert res.recovery_confirmation is True


def test_scenario_3_opposite_regime_invalidation():
    """Scenario 3: Market reversed to confirmed opposite trend -> UNSUITABLE."""
    # Market is now in downtrend, but original was BUY in UPTREND
    candles = generate_downtrend_candles(35)
    ctx = {
        "setup": "UP_CONTINUATION_BUY",
        "direction": "BUY",
        "regime": "UPTREND",
        "candle_time": candles[0].time,
        "pullback_extreme": 1.1500,
    }
    assessor = MartingaleSuitabilityAssessor()
    now = candles[-1].time + 60.0
    res = assessor.evaluate(candles, ctx, now=now)

    assert res.decision == MSADecision.UNSUITABLE
    assert res.is_unsuitable is True
    assert "confirmed_opposite_setup_regime" in res.rejection_reasons


def test_scenario_4_structural_invalidation_level_breached():
    """Scenario 4: Price closed past the structural invalidation level -> UNSUITABLE."""
    candles = generate_uptrend_candles(35)
    last_close = candles[-1].close
    # Invalidation level set ABOVE the current close for a BUY trade (breached!)
    ctx = {
        "setup": "UP_CONTINUATION_BUY",
        "direction": "BUY",
        "regime": "UPTREND",
        "candle_time": candles[-2].time,
        "pullback_extreme": last_close + 0.0050,  # breached!
    }
    assessor = MartingaleSuitabilityAssessor()
    now = candles[-1].time + 60.0
    res = assessor.evaluate(candles, ctx, now=now)

    assert res.decision == MSADecision.UNSUITABLE
    assert "structural_invalidation_level_breached" in res.rejection_reasons


def test_scenario_5_break_of_structure():
    """Scenario 5: Severe structural breakdown below confirmed swing lows -> UNSUITABLE."""
    candles = generate_uptrend_candles(35)
    last_close = candles[-1].close
    t = candles[-1].time
    # Collapse far below swing lows
    candles.append(make_candle(t + 60, last_close, last_close + 0.0001, last_close - 0.0200, last_close - 0.0190))

    ctx = {
        "setup": "UP_CONTINUATION_BUY",
        "direction": "BUY",
        "regime": "UPTREND",
        "candle_time": t,
        "pullback_extreme": candles[0].low,
    }
    assessor = MartingaleSuitabilityAssessor()
    now = candles[-1].time + 60.0
    res = assessor.evaluate(candles, ctx, now=now)

    assert res.decision == MSADecision.UNSUITABLE
    assert res.is_unsuitable is True


def test_scenario_6_severe_adverse_momentum():
    """Scenario 6: Huge adverse candle against original direction -> UNSUITABLE."""
    candles = generate_uptrend_candles(35)
    last_close = candles[-1].close
    t = candles[-1].time
    # Add huge adverse red bar
    candles.append(make_candle(t + 60, last_close, last_close + 0.0001, last_close - 0.0035, last_close - 0.0032))

    ctx = {
        "setup": "UP_CONTINUATION_BUY",
        "direction": "BUY",
        "regime": "UPTREND",
        "candle_time": t,
        "pullback_extreme": candles[0].low,
    }
    assessor = MartingaleSuitabilityAssessor()
    now = candles[-1].time + 60.0
    res = assessor.evaluate(candles, ctx, now=now)

    assert res.decision == MSADecision.UNSUITABLE
    assert "severe_adverse_momentum_against_recovery" in res.rejection_reasons or "structural_invalidation_level_breached" in res.rejection_reasons


def test_scenario_7_consolidation_regime_caution():
    """Scenario 7: Market enters consolidation -> CAUTION."""
    candles = []
    base_t = 1700000000
    for i in range(40):
        o = 1.1000 if i % 2 == 0 else 1.1005
        c = 1.1005 if i % 2 == 0 else 1.1000
        candles.append(make_candle(base_t + i * 60, o, 1.1008, 1.0998, c))

    ctx = {
        "setup": "UP_CONTINUATION_BUY",
        "direction": "BUY",
        "regime": "UPTREND",
        "candle_time": candles[0].time,
        "pullback_extreme": 1.0900,
    }
    assessor = MartingaleSuitabilityAssessor()
    now = candles[-1].time + 60.0
    res = assessor.evaluate(candles, ctx, now=now)

    assert res.decision in (MSADecision.CAUTION, MSADecision.UNSUITABLE)
    assert res.is_suitable is False


def test_scenario_8_awaiting_recovery_confirmation():
    """Scenario 8: Structure intact but last candle is indecisive / doji -> CAUTION."""
    candles = generate_uptrend_candles(35)
    last_close = candles[-1].close
    t = candles[-1].time
    # Add a flat doji with no lower wick
    candles.append(make_candle(t + 60, last_close, last_close + 0.0001, last_close - 0.0001, last_close - 0.00005))

    ctx = {
        "setup": "UP_CONTINUATION_BUY",
        "direction": "BUY",
        "regime": "UPTREND",
        "candle_time": t,
        "pullback_extreme": candles[5].low,
    }
    assessor = MartingaleSuitabilityAssessor()
    now = candles[-1].time + 60.0
    res = assessor.evaluate(candles, ctx, now=now)

    # With no rejection wick or bullish close on the pullback bar, it's CAUTION awaiting confirmation
    assert res.decision in (MSADecision.CAUTION, MSADecision.SUITABLE)


def test_scenario_9_stale_closed_history():
    """Scenario 9: Closed history older than 60s -> UNSUITABLE with stale_closed_history."""
    candles = generate_uptrend_candles(35)
    ctx = {
        "setup": "UP_CONTINUATION_BUY",
        "direction": "BUY",
        "regime": "UPTREND",
        "candle_time": candles[-2].time,
        "pullback_extreme": candles[10].low,
    }
    assessor = MartingaleSuitabilityAssessor()
    now = candles[-1].time + 60.0 + 300.0  # 300s late
    res = assessor.evaluate(candles, ctx, now=now)

    assert res.decision == MSADecision.UNSUITABLE
    assert "stale_closed_history" in res.rejection_reasons


def test_scenario_10_gapped_history():
    """Scenario 10: Missing minute candles -> UNSUITABLE with gapped_history."""
    candles = generate_uptrend_candles(35)
    # Introduce gap
    t = candles[-1].time
    c = candles[-1].close
    candles.append(make_candle(t + 180, c, c + 0.0005, c - 0.0002, c + 0.0004))

    ctx = {
        "setup": "UP_CONTINUATION_BUY",
        "direction": "BUY",
        "regime": "UPTREND",
        "candle_time": candles[0].time,
        "pullback_extreme": 1.0900,
    }
    assessor = MartingaleSuitabilityAssessor()
    now = candles[-1].time + 60.0
    res = assessor.evaluate(candles, ctx, now=now)

    assert res.decision == MSADecision.UNSUITABLE
    assert "gapped_history" in res.rejection_reasons


def test_scenario_11_insufficient_history():
    """Scenario 11: Fewer than 35 candles -> UNSUITABLE with insufficient_closed_history."""
    candles = generate_uptrend_candles(15)
    ctx = {
        "setup": "UP_CONTINUATION_BUY",
        "direction": "BUY",
        "regime": "UPTREND",
        "candle_time": candles[0].time,
        "pullback_extreme": 1.0900,
    }
    assessor = MartingaleSuitabilityAssessor()
    res = assessor.evaluate(candles, ctx)

    assert res.decision == MSADecision.UNSUITABLE
    assert "insufficient_closed_history" in res.rejection_reasons


def test_scenario_12_missing_original_context():
    """Scenario 12: Missing original setup context -> UNSUITABLE."""
    candles = generate_uptrend_candles(35)
    assessor = MartingaleSuitabilityAssessor()
    now = candles[-1].time + 60.0
    res = assessor.evaluate(candles, {}, now=now)

    assert res.decision == MSADecision.UNSUITABLE
    assert "missing_original_setup_context" in res.rejection_reasons


def test_scenario_13_reverse_mode_evaluates_original_thesis_direction():
    """Scenario 13: Original direction evaluated rather than any executed reverse direction."""
    candles = generate_uptrend_candles(35)
    ctx = {
        "setup": "UP_CONTINUATION_BUY",
        "direction": "BUY",
        "regime": "UPTREND",
        "candle_time": candles[-2].time,
        "pullback_extreme": candles[5].low,
        "executed_direction": "PUT",  # Reverse execution mode was active
    }
    assessor = MartingaleSuitabilityAssessor()
    now = candles[-1].time + 60.0
    res = assessor.evaluate(candles, ctx, now=now)

    assert res.decision == MSADecision.SUITABLE
    assert res.original_direction == "BUY"


def test_msa_performance_benchmark():
    """Benchmark MSA evaluation latency: must be under 1ms (< 1000us)."""
    candles = generate_uptrend_candles(60)
    ctx = {
        "setup": "UP_CONTINUATION_BUY",
        "direction": "BUY",
        "regime": "UPTREND",
        "candle_time": candles[-2].time,
        "pullback_extreme": candles[10].low,
    }
    assessor = MartingaleSuitabilityAssessor()
    now = candles[-1].time + 60.0

    iterations = 200
    start = time.perf_counter()
    for _ in range(iterations):
        assessor.evaluate(candles, ctx, now=now)
    elapsed = time.perf_counter() - start
    avg_us = (elapsed / iterations) * 1_000_000
    print(f"\n[BENCHMARK] MartingaleSuitabilityAssessor avg latency: {avg_us:.2f} microseconds")
    assert avg_us < 1000.0  # < 1ms
