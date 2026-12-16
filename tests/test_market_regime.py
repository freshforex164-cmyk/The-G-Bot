"""Tests for deterministic Market Regime Engine."""

from __future__ import annotations

import time
import pytest

from data.candles import Candle
from strategy.market_regime import (
    MarketRegimeEngine,
    MarketRegimeResult,
    RegimeName,
    StructuralStatus,
    TrendDirection,
    evaluate_market_regime,
)
from strategy.settings import STRATEGY_SETTINGS


def make_candles(prices: list[tuple[float, float, float, float]], start_time: int = 1700000000) -> list[Candle]:
    """Construct consecutive 1-minute Candle objects from (open, high, low, close)."""
    return [
        Candle(time=start_time + i * 60, open=o, high=h, low=l, close=c)
        for i, (o, h, l, c) in enumerate(prices)
    ]


def generate_linear_trend(n: int, start: float = 1.0000, step: float = 0.0010, spread: float = 0.0004) -> list[Candle]:
    """Generate clean synthetic trend candles."""
    candles = []
    base_time = 1700000000
    p = start
    for i in range(n):
        o = p
        c = p + step
        h = max(o, c) + spread
        l = min(o, c) - spread
        candles.append(Candle(time=base_time + i * 60, open=round(o, 5), high=round(h, 5), low=round(l, 5), close=round(c, 5)))
        p = c
    return candles


def test_insufficient_candle_history():
    """History shorter than min_regime_candles yields INSUFFICIENT_DATA."""
    candles = generate_linear_trend(25)
    res = evaluate_market_regime(candles)
    assert res.regime == RegimeName.INSUFFICIENT_DATA
    assert res.trend_direction == TrendDirection.NEUTRAL
    assert res.trend_strength == 0.0
    assert "insufficient_history" in res.reasons[0]


def test_invalid_ohlc_geometry():
    """High less than open/close or low greater than open/close yields INSUFFICIENT_DATA."""
    candles = generate_linear_trend(35)
    # Corrupt candle 10: high is lower than close
    c = candles[10]
    candles[10] = Candle(time=c.time, open=c.open, high=c.close - 0.01, low=c.low, close=c.close)
    res = evaluate_market_regime(candles)
    assert res.regime == RegimeName.INSUFFICIENT_DATA
    assert "invalid_ohlc_geometry" in res.reasons[0]


def test_non_finite_values():
    """Non-finite float values are caught safely."""
    candles = generate_linear_trend(35)
    c = candles[15]
    candles[15] = Candle(time=c.time, open=c.open, high=float("nan"), low=c.low, close=c.close)
    res = evaluate_market_regime(candles)
    assert res.regime == RegimeName.INSUFFICIENT_DATA
    assert "invalid_non_finite_ohlc" in res.reasons[0]


def test_duplicate_or_backwards_timestamps():
    """Duplicate or unordered timestamps trigger INSUFFICIENT_DATA."""
    candles = generate_linear_trend(35)
    # Duplicate timestamp
    candles[20] = Candle(time=candles[19].time, open=candles[20].open, high=candles[20].high, low=candles[20].low, close=candles[20].close)
    res = evaluate_market_regime(candles)
    assert res.regime == RegimeName.INSUFFICIENT_DATA
    assert "invalid_timestamp_sequence" in res.reasons[0]


def test_strong_uptrend_classification():
    """Clean directional upward progression yields STRONG_UPTREND."""
    candles = generate_linear_trend(40, start=1.1000, step=0.0008, spread=0.0002)
    res = evaluate_market_regime(candles)
    assert res.regime == RegimeName.STRONG_UPTREND
    assert res.trend_direction == TrendDirection.BULLISH
    assert res.trend_strength >= 0.70
    assert res.normalized_slope > 1.0
    assert res.structural_status in (StructuralStatus.INTACT, StructuralStatus.PULLBACK)
    assert res.atr > 0


def test_strong_downtrend_classification():
    """Clean directional downward progression yields STRONG_DOWNTREND."""
    candles = generate_linear_trend(40, start=1.1000, step=-0.0008, spread=0.0002)
    res = evaluate_market_regime(candles)
    assert res.regime == RegimeName.STRONG_DOWNTREND
    assert res.trend_direction == TrendDirection.BEARISH
    assert res.trend_strength >= 0.70
    assert res.normalized_slope < -1.0
    assert res.structural_status in (StructuralStatus.INTACT, StructuralStatus.PULLBACK)
    assert res.atr > 0


def test_consolidation_and_erratic_chop():
    """Scenario F: Range-bound choppy price action yields CONSOLIDATION."""
    # Alternating up and down bars of equal size
    prices = []
    base = 1.2000
    for i in range(40):
        if i % 2 == 0:
            prices.append((base, base + 0.0004, base - 0.0002, base + 0.0002))
        else:
            prices.append((base + 0.0002, base + 0.0004, base - 0.0002, base))
    candles = make_candles(prices)
    res = evaluate_market_regime(candles)
    assert res.regime == RegimeName.CONSOLIDATION
    assert res.trend_direction == TrendDirection.NEUTRAL
    assert res.structural_status == StructuralStatus.UNDEFINED


def test_scenario_c_aggressive_correction_in_uptrend():
    """Scenario C: Uptrend hit by massive adverse counter-impulse yields TRANSITIONAL."""
    candles = generate_linear_trend(35, start=1.1000, step=0.0008, spread=0.0002)
    last_time = candles[-1].time
    last_close = candles[-1].close
    atr_est = 0.0010
    # Add 2 large bearish bars totaling -2.5 ATR
    candles.append(Candle(time=last_time + 60, open=last_close, high=last_close + 0.0002, low=last_close - 1.2 * atr_est, close=last_close - 1.2 * atr_est))
    c2_open = last_close - 1.2 * atr_est
    candles.append(Candle(time=last_time + 120, open=c2_open, high=c2_open + 0.0002, low=c2_open - 1.3 * atr_est, close=c2_open - 1.3 * atr_est))

    res = evaluate_market_regime(candles)
    assert res.regime == RegimeName.TRANSITIONAL
    assert res.structural_status in (StructuralStatus.DEEP_CORRECTION, StructuralStatus.BREAK_OF_STRUCTURE)


def test_scenario_d_aggressive_correction_in_downtrend():
    """Scenario D: Downtrend hit by massive adverse counter-impulse yields TRANSITIONAL."""
    candles = generate_linear_trend(35, start=1.1000, step=-0.0008, spread=0.0002)
    last_time = candles[-1].time
    last_close = candles[-1].close
    atr_est = 0.0010
    # Add 2 large bullish bars totaling +2.5 ATR
    candles.append(Candle(time=last_time + 60, open=last_close, high=last_close + 1.2 * atr_est, low=last_close - 0.0002, close=last_close + 1.2 * atr_est))
    c2_open = last_close + 1.2 * atr_est
    candles.append(Candle(time=last_time + 120, open=c2_open, high=c2_open + 1.3 * atr_est, low=c2_open - 0.0002, close=c2_open + 1.3 * atr_est))

    res = evaluate_market_regime(candles)
    assert res.regime == RegimeName.TRANSITIONAL
    assert res.structural_status in (StructuralStatus.DEEP_CORRECTION, StructuralStatus.BREAK_OF_STRUCTURE)


def test_scenario_e_genuine_market_reversal():
    """Scenario E: Break of previous swing pivot level promptly flips regime to TRANSITIONAL."""
    # Build uptrend with a swing low
    prices = []
    p = 1.0000
    for _ in range(25):
        prices.append((p, p + 0.0006, p - 0.0002, p + 0.0004))
        p += 0.0004
    # A shallow dip (forms swing low)
    prices.append((p, p + 0.0001, p - 0.0005, p - 0.0004))
    swing_low_val = p - 0.0005
    p -= 0.0004
    # Rally up to new peak
    for _ in range(5):
        prices.append((p, p + 0.0008, p - 0.0002, p + 0.0006))
        p += 0.0006
    # Now sharp break of structure closing well below swing_low_val
    prices.append((p, p + 0.0001, swing_low_val - 0.0010, swing_low_val - 0.0008))

    candles = make_candles(prices)
    res = evaluate_market_regime(candles)
    assert res.regime == RegimeName.TRANSITIONAL
    assert res.structural_status == StructuralStatus.BREAK_OF_STRUCTURE
    assert res.invalidation_level is not None


def test_regime_persistence_filtering():
    """Ordinary classification changes require 2 bars, but structural events switch immediately."""
    engine = MarketRegimeEngine(persistence_threshold=2)

    # 1. Initialize with strong uptrend
    uptrend_candles = generate_linear_trend(35, start=1.1000, step=0.0008, spread=0.0002)
    res1 = engine.update(uptrend_candles)
    assert res1.regime == RegimeName.STRONG_UPTREND

    # 2. Mild consolidation bar (single candle jitter)
    flat_bar = Candle(
        time=uptrend_candles[-1].time + 60,
        open=uptrend_candles[-1].close,
        high=uptrend_candles[-1].close + 0.0001,
        low=uptrend_candles[-1].close - 0.0001,
        close=uptrend_candles[-1].close,
    )
    candles_plus_one = [*uptrend_candles[1:], flat_bar]
    res2 = engine.update(candles_plus_one)
    # Should maintain STRONG_UPTREND or pending note because of persistence threshold 2
    assert res2.regime in (RegimeName.STRONG_UPTREND, RegimeName.WEAK_UPTREND)

    # 3. Structural Break: Close penetrating swing low triggers instant TRANSITIONAL
    last_time = flat_bar.time
    break_bar = Candle(
        time=last_time + 60,
        open=flat_bar.close,
        high=flat_bar.close,
        low=flat_bar.close - 0.0200,
        close=flat_bar.close - 0.0190,
    )
    res3 = engine.update([*candles_plus_one[1:], break_bar])
    assert res3.regime == RegimeName.TRANSITIONAL
    assert res3.structural_status in (StructuralStatus.BREAK_OF_STRUCTURE, StructuralStatus.DEEP_CORRECTION)


def test_performance_benchmark():
    """Evaluate execution speed over 60-candle history."""
    candles = generate_linear_trend(60, start=1.1000, step=0.0005, spread=0.0002)
    iterations = 500
    start_time = time.perf_counter()
    for _ in range(iterations):
        evaluate_market_regime(candles)
    elapsed = time.perf_counter() - start_time
    avg_us = (elapsed / iterations) * 1_000_000
    print(f"\n[BENCHMARK] MarketRegimeEngine avg latency: {avg_us:.2f} microseconds")
    assert avg_us < 2000.0  # Must be under 2 milliseconds (< 2000 us)
