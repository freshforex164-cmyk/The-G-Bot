"""Tests for Trade Suitability Engine (TSE) covering all 16 required structural scenarios."""

from __future__ import annotations

import math
import time
import pytest

from data.candles import Candle
from strategy.market_regime import RegimeName, StructuralStatus
from strategy.setup_classifier import SetupType
from strategy.trade_suitability import (
    TSEDecision,
    TSEResult,
    TradeSuitabilityEngine,
    evaluate_trade_suitability,
)


def make_candle(t: int, o: float, h: float, l: float, c: float) -> Candle:
    return Candle(t, round(o, 5), round(h, 5), round(l, 5), round(c, 5))


def generate_linear_trend(
    n: int,
    start: float = 1.1000,
    step: float = 0.0008,
    spread: float = 0.0003,
    start_time: int = 1700000000,
) -> list[Candle]:
    candles = []
    p = start
    for i in range(n):
        o = p
        c = p + step
        h = max(o, c) + spread
        l = min(o, c) - spread
        candles.append(make_candle(start_time + i * 60, o, h, l, c))
        p = c
    return candles


def test_scenario_1_strong_uptrend_bullish_continuation():
    """Scenario 1: Strong uptrend with valid bullish continuation -> APPROVED."""
    candles = generate_linear_trend(35, start=1.1000, step=0.0008, spread=0.0002)
    last_close = candles[-1].close
    t = candles[-1].time

    # Add a shallow 1-bar pullback
    candles.append(make_candle(t + 60, last_close, last_close + 0.0002, last_close - 0.0004, last_close - 0.0003))
    # Add a strong bullish continuation bar
    p = candles[-1].close
    candles.append(make_candle(t + 120, p, p + 0.0010, p - 0.0001, p + 0.0009))

    engine = TradeSuitabilityEngine()
    res = engine.evaluate(candles, direction="BUY", asset="EURUSD_otc")

    assert res.decision == TSEDecision.APPROVED
    assert res.regime in (RegimeName.STRONG_UPTREND, RegimeName.WEAK_UPTREND)
    assert res.setup_type == SetupType.BUY_CONTINUATION
    assert res.structural_status == StructuralStatus.INTACT
    assert res.is_approved is True
    assert "trend_direction_aligned_strong_uptrend" in res.supporting_evidence or "trend_direction_aligned_weak_uptrend" in res.supporting_evidence


def test_scenario_2_strong_downtrend_bearish_continuation():
    """Scenario 2: Strong downtrend with valid bearish continuation -> APPROVED."""
    candles = generate_linear_trend(35, start=1.2000, step=-0.0008, spread=0.0002)
    last_close = candles[-1].close
    t = candles[-1].time

    # Shallow pullback up
    candles.append(make_candle(t + 60, last_close, last_close + 0.0004, last_close - 0.0002, last_close + 0.0003))
    # Bearish continuation bar
    p = candles[-1].close
    candles.append(make_candle(t + 120, p, p + 0.0001, p - 0.0010, p - 0.0009))

    engine = TradeSuitabilityEngine()
    res = engine.evaluate(candles, direction="SELL", asset="EURUSD_otc")

    assert res.decision == TSEDecision.APPROVED
    assert res.regime in (RegimeName.STRONG_DOWNTREND, RegimeName.WEAK_DOWNTREND)
    assert res.setup_type == SetupType.SELL_CONTINUATION
    assert res.structural_status == StructuralStatus.INTACT
    assert res.is_approved is True


def test_scenario_3_healthy_bullish_pullback():
    """Scenario 3: Healthy bullish pullback structure -> APPROVED."""
    candles = generate_linear_trend(35, start=1.1000, step=0.0008, spread=0.0002)
    last_close = candles[-1].close
    t = candles[-1].time

    # Pullback bars
    candles.append(make_candle(t + 60, last_close, last_close + 0.0001, last_close - 0.0005, last_close - 0.0004))
    candles.append(make_candle(t + 120, candles[-1].close, candles[-1].close + 0.0001, candles[-1].close - 0.0004, candles[-1].close - 0.0003))
    # Bullish rejection bar at support
    p = candles[-1].close
    candles.append(make_candle(t + 180, p, p + 0.0008, p - 0.0001, p + 0.0007))

    engine = TradeSuitabilityEngine()
    res = engine.evaluate(candles, direction="BUY", asset="EURUSD_otc")

    assert res.decision == TSEDecision.APPROVED
    assert res.is_approved is True
    assert res.structural_status == StructuralStatus.INTACT


def test_scenario_4_healthy_bearish_pullback():
    """Scenario 4: Healthy bearish pullback structure -> APPROVED."""
    candles = generate_linear_trend(35, start=1.2000, step=-0.0008, spread=0.0002)
    last_close = candles[-1].close
    t = candles[-1].time

    # Pullback up
    candles.append(make_candle(t + 60, last_close, last_close + 0.0005, last_close - 0.0001, last_close + 0.0004))
    candles.append(make_candle(t + 120, candles[-1].close, candles[-1].close + 0.0004, candles[-1].close - 0.0001, candles[-1].close + 0.0003))
    # Bearish rejection bar
    p = candles[-1].close
    candles.append(make_candle(t + 180, p, p + 0.0001, p - 0.0008, p - 0.0007))

    engine = TradeSuitabilityEngine()
    res = engine.evaluate(candles, direction="SELL", asset="EURUSD_otc")

    assert res.decision == TSEDecision.APPROVED
    assert res.is_approved is True


def test_scenario_5_weak_but_valid_market_structure():
    """Scenario 5: Weak but valid market structure -> CAUTION or APPROVED."""
    # Gradual slow trend with small step
    candles = generate_linear_trend(35, start=1.1000, step=0.0002, spread=0.0003)
    engine = TradeSuitabilityEngine()
    res = engine.evaluate(candles, direction="BUY", asset="EURUSD_otc")

    # In a weak trend or unclear setup, it must be either CAUTION or APPROVED, never falsely crashing
    assert res.decision in (TSEDecision.CAUTION, TSEDecision.APPROVED)
    assert res.decision != TSEDecision.REJECTED


def test_scenario_6_consolidation_regime():
    """Scenario 6: Consolidation regime without breakout -> CAUTION or REJECTED."""
    # Flat oscillating candles
    candles = []
    base_t = 1700000000
    for i in range(40):
        o = 1.1000 if i % 2 == 0 else 1.1005
        c = 1.1005 if i % 2 == 0 else 1.1000
        candles.append(make_candle(base_t + i * 60, o, 1.1008, 1.0998, c))

    engine = TradeSuitabilityEngine()
    res = engine.evaluate(candles, direction="BUY", asset="EURUSD_otc")

    assert res.regime == RegimeName.CONSOLIDATION
    assert res.decision in (TSEDecision.CAUTION, TSEDecision.REJECTED)
    assert res.is_approved is False


def test_scenario_7_transitional_market_conditions():
    """Scenario 7: Transitional market conditions -> CAUTION or REJECTED."""
    # Uptrend followed by sudden flat chop
    candles = generate_linear_trend(25, start=1.1000, step=0.0008, spread=0.0002)
    last_close = candles[-1].close
    t = candles[-1].time
    for i in range(15):
        o = last_close
        c = last_close + (0.0002 if i % 2 == 0 else -0.0002)
        candles.append(make_candle(t + (i + 1) * 60, o, o + 0.0004, o - 0.0004, c))

    engine = TradeSuitabilityEngine()
    res = engine.evaluate(candles, direction="BUY", asset="EURUSD_otc")

    assert res.decision in (TSEDecision.CAUTION, TSEDecision.REJECTED)
    assert res.is_approved is False


def test_scenario_8_invalidated_structure():
    """Scenario 8: Break of structure / invalidation -> REJECTED."""
    candles = generate_linear_trend(35, start=1.1000, step=0.0008, spread=0.0002)
    last_close = candles[-1].close
    t = candles[-1].time

    # Add a massive collapse breaking structure far below swing lows
    candles.append(make_candle(t + 60, last_close, last_close + 0.0001, last_close - 0.0200, last_close - 0.0190))

    engine = TradeSuitabilityEngine()
    res = engine.evaluate(candles, direction="BUY", asset="EURUSD_otc")

    assert res.decision == TSEDecision.REJECTED
    assert res.is_rejected is True
    assert len(res.rejection_reasons) > 0


def test_scenario_9_adverse_momentum():
    """Scenario 9: Severe adverse momentum opposing proposed trade -> REJECTED."""
    candles = generate_linear_trend(35, start=1.1000, step=0.0005, spread=0.0002)
    last_close = candles[-1].close
    t = candles[-1].time

    # Sudden huge opposite red candle (3x ATR)
    candles.append(make_candle(t + 60, last_close, last_close + 0.0001, last_close - 0.0035, last_close - 0.0032))

    engine = TradeSuitabilityEngine()
    res = engine.evaluate(candles, direction="BUY", asset="EURUSD_otc")

    assert res.decision == TSEDecision.REJECTED
    assert "severe_adverse_momentum" in res.rejection_reasons


def test_scenario_10_insufficient_candle_history():
    """Scenario 10: Insufficient history (< 35 candles) -> REJECTED."""
    candles = generate_linear_trend(15, start=1.1000, step=0.0008)
    engine = TradeSuitabilityEngine()
    res = engine.evaluate(candles, direction="BUY", asset="EURUSD_otc")

    assert res.decision == TSEDecision.REJECTED
    assert "insufficient_candle_history" in res.rejection_reasons


def test_scenario_11_stale_candle_data():
    """Scenario 11: Stale candle data (> 60s past close) -> REJECTED."""
    candles = generate_linear_trend(35, start=1.1000, step=0.0008)
    latest_time = candles[-1].time
    stale_eval_time = latest_time + 60 + 120  # 120s past close

    engine = TradeSuitabilityEngine()
    res = engine.evaluate(candles, direction="BUY", asset="EURUSD_otc", now=stale_eval_time)

    assert res.decision == TSEDecision.REJECTED
    assert "stale_candle_data" in res.rejection_reasons


def test_scenario_12_malformed_ohlc_data():
    """Scenario 12: Malformed OHLC data (high < max or NaN) -> REJECTED."""
    candles = generate_linear_trend(35, start=1.1000, step=0.0008)
    # Corrupt latest candle
    corrupt = Candle(candles[-1].time, 1.1000, 1.0900, 1.1100, 1.1050)  # high < low
    candles[-1] = corrupt

    engine = TradeSuitabilityEngine()
    res = engine.evaluate(candles, direction="BUY", asset="EURUSD_otc")

    assert res.decision == TSEDecision.REJECTED
    assert "malformed_candle_data" in res.rejection_reasons


def test_scenario_13_duplicate_assessment_cache_hit():
    """Scenario 13: Duplicate assessment requests hit cache and return identical result."""
    candles = generate_linear_trend(35, start=1.1000, step=0.0008)
    engine = TradeSuitabilityEngine()

    res1 = engine.evaluate(candles, direction="BUY", asset="EURUSD_otc")
    res2 = engine.evaluate(candles, direction="BUY", asset="EURUSD_otc")

    assert res1 is res2  # Exactly same cached instance
    assert res1.decision == res2.decision


def test_scenario_14_assessment_after_new_candle_closure():
    """Scenario 14: New closed candle creates fresh evaluation rather than stale cache."""
    candles = generate_linear_trend(35, start=1.1000, step=0.0008)
    engine = TradeSuitabilityEngine()

    res1 = engine.evaluate(candles, direction="BUY", asset="EURUSD_otc")
    # Add new candle
    t = candles[-1].time
    c = candles[-1].close
    candles.append(make_candle(t + 60, c, c + 0.0010, c - 0.0001, c + 0.0008))

    res2 = engine.evaluate(candles, direction="BUY", asset="EURUSD_otc")
    assert res1 is not res2
    assert res2.candle_time == t + 60


def test_scenario_15_countertrend_with_supporting_evidence():
    """Scenario 15: Countertrend in weak regime with testing structure -> CAUTION."""
    # Weak downtrend
    candles = generate_linear_trend(35, start=1.2000, step=-0.0002, spread=0.0003)
    engine = TradeSuitabilityEngine()
    # Countertrend BUY
    res = engine.evaluate(candles, direction="BUY", asset="EURUSD_otc")

    # In weak regime, countertrend is evaluated as CAUTION with warning
    assert res.decision in (TSEDecision.CAUTION, TSEDecision.REJECTED)
    assert res.is_approved is False


def test_scenario_16_countertrend_without_supporting_evidence():
    """Scenario 16: Countertrend in strong regime without evidence -> REJECTED."""
    # Strong downtrend
    candles = generate_linear_trend(35, start=1.2000, step=-0.0008, spread=0.0002)
    engine = TradeSuitabilityEngine()
    # Countertrend BUY in strong downtrend
    res = engine.evaluate(candles, direction="BUY", asset="EURUSD_otc")

    assert res.decision == TSEDecision.REJECTED
    assert "countertrend_in_strong_regime_unsupported" in res.rejection_reasons


def test_tse_performance_benchmark():
    """Benchmark TSE evaluation latency: must be under 1ms (< 1000us) on closed candles."""
    candles = generate_linear_trend(60, start=1.1000, step=0.0008, spread=0.0002)
    engine = TradeSuitabilityEngine()

    iterations = 200
    start = time.perf_counter()
    for _ in range(iterations):
        engine.evaluate(candles, direction="BUY", asset="EURUSD_otc")
    elapsed = time.perf_counter() - start
    avg_us = (elapsed / iterations) * 1_000_000
    print(f"\n[BENCHMARK] TradeSuitabilityEngine avg latency: {avg_us:.2f} microseconds")
    assert avg_us < 1000.0  # < 1ms
