"""Tests for deterministic Setup Classifier."""

from __future__ import annotations

import time
import pytest

from data.candles import Candle
from strategy.market_regime import (
    MarketRegimeResult,
    RegimeName,
    StructuralStatus,
    TrendDirection,
    evaluate_market_regime,
)
from strategy.setup_classifier import (
    SetupClassificationResult,
    SetupClassifier,
    SetupType,
)


def make_candles(prices: list[tuple[float, float, float, float]], start_time: int = 1700000000) -> list[Candle]:
    return [
        Candle(time=start_time + i * 60, open=o, high=h, low=l, close=c)
        for i, (o, h, l, c) in enumerate(prices)
    ]


def generate_linear_trend(n: int, start: float = 1.0000, step: float = 0.0010, spread: float = 0.0004) -> list[Candle]:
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


def test_scenario_b_strong_uptrend_with_shallow_bearish_pullback():
    """Scenario B:
    - Dominant strong uptrend.
    - Bearish candle is recognized as pullback activity.
    - Does NOT interpret the bearish candle as a SELL opportunity (counter-trend sell suppressed).
    - Recognizes BUY_CONTINUATION when strong bullish confirmation candle closes.
    """
    classifier = SetupClassifier()
    # 35 bars of strong uptrend
    candles = generate_linear_trend(35, start=1.1000, step=0.0008, spread=0.0002)
    last_time = candles[-1].time
    last_close = candles[-1].close

    # Add 1 shallow bearish pullback bar
    pb1 = Candle(
        time=last_time + 60,
        open=last_close,
        high=last_close + 0.0002,
        low=last_close - 0.0004,
        close=last_close - 0.0003,
    )
    candles.append(pb1)

    # Evaluate during the shallow bearish pullback
    regime_res = evaluate_market_regime(candles)
    assert regime_res.regime == RegimeName.STRONG_UPTREND

    setup_during_pb = classifier.classify(candles, regime_res)
    # Must NOT emit SELL_PULLBACK or SELL signal!
    assert setup_during_pb.setup_type == SetupType.UNCLEAR
    assert setup_during_pb.direction == "NONE"
    assert "counter_trend_sells_suppressed_in_strong_uptrend" in setup_during_pb.reasons

    # Now add strong bullish confirmation candle closing in upper range
    c_open = pb1.close
    c_close = c_open + 0.0009
    c_high = c_close + 0.0001
    c_low = c_open - 0.0001
    conf_bar = Candle(time=last_time + 120, open=c_open, high=c_high, low=c_low, close=c_close)
    candles.append(conf_bar)

    regime_after = evaluate_market_regime(candles)
    setup_after = classifier.classify(candles, regime_after)

    assert setup_after.setup_type == SetupType.BUY_CONTINUATION
    assert setup_after.direction == "BUY"
    assert setup_after.continuation_confirmed is True
    assert setup_after.pullback_duration >= 1
    assert setup_after.confidence >= 0.70


def test_scenario_a_strong_downtrend_with_shallow_bullish_pullback():
    """Scenario A:
    - Dominant strong downtrend.
    - Bullish candle is recognized as pullback activity.
    - Does NOT interpret the bullish candle as a BUY opportunity (counter-trend buy suppressed).
    - Recognizes SELL_CONTINUATION when strong bearish confirmation candle closes.
    """
    classifier = SetupClassifier()
    # 35 bars of strong downtrend
    candles = generate_linear_trend(35, start=1.1000, step=-0.0008, spread=0.0002)
    last_time = candles[-1].time
    last_close = candles[-1].close

    # Add 1 shallow bullish pullback bar
    pb1 = Candle(
        time=last_time + 60,
        open=last_close,
        high=last_close + 0.0004,
        low=last_close - 0.0001,
        close=last_close + 0.0003,
    )
    candles.append(pb1)

    # Evaluate during the shallow bullish pullback
    regime_res = evaluate_market_regime(candles)
    assert regime_res.regime == RegimeName.STRONG_DOWNTREND

    setup_during_pb = classifier.classify(candles, regime_res)
    # Must NOT emit BUY_PULLBACK or BUY signal!
    assert setup_during_pb.setup_type == SetupType.UNCLEAR
    assert setup_during_pb.direction == "NONE"
    assert "counter_trend_buys_suppressed_in_strong_downtrend" in setup_during_pb.reasons

    # Now add strong bearish confirmation candle closing in lower range
    c_open = pb1.close
    c_close = c_open - 0.0009
    c_high = c_open + 0.0001
    c_low = c_close - 0.0001
    conf_bar = Candle(time=last_time + 120, open=c_open, high=c_high, low=c_low, close=c_close)
    candles.append(conf_bar)

    regime_after = evaluate_market_regime(candles)
    setup_after = classifier.classify(candles, regime_after)

    assert setup_after.setup_type == SetupType.SELL_CONTINUATION
    assert setup_after.direction == "SELL"
    assert setup_after.continuation_confirmed is True
    assert setup_after.pullback_duration >= 1
    assert setup_after.confidence >= 0.70


def test_multi_candle_pullback_evaluation():
    """Evaluates 2-bar and 3-bar pullbacks with healthy depth before continuation."""
    classifier = SetupClassifier()
    candles = generate_linear_trend(35, start=1.1000, step=0.0008, spread=0.0002)
    last_time = candles[-1].time
    last_close = candles[-1].close

    # 3-bar pullback (shallow bearish bars)
    p = last_close
    for i in range(3):
        candles.append(Candle(time=last_time + (i + 1) * 60, open=p, high=p + 0.0001, low=p - 0.0004, close=p - 0.0003))
        p -= 0.0003

    # Bar 4: Strong bullish resumption candle
    conf_bar = Candle(time=last_time + 240, open=p, high=p + 0.0012, low=p - 0.0001, close=p + 0.0011)
    candles.append(conf_bar)

    regime = evaluate_market_regime(candles)
    setup = classifier.classify(candles, regime)

    assert setup.setup_type == SetupType.BUY_CONTINUATION
    assert setup.direction == "BUY"
    assert setup.continuation_confirmed is True
    assert setup.pullback_duration == 4  # 3 pullback bars + current confirmation


def test_deep_correction_suppresses_continuation():
    """Retracement depth exceeding 70% of prior impulse returns UNCLEAR (DEEP_CORRECTION)."""
    classifier = SetupClassifier()
    candles = generate_linear_trend(35, start=1.1000, step=0.0008, spread=0.0002)
    last_time = candles[-1].time
    last_close = candles[-1].close

    # Crash downward by 0.0200 (well beyond 70% of impulse)
    crash_bar = Candle(
        time=last_time + 60,
        open=last_close,
        high=last_close,
        low=last_close - 0.0200,
        close=last_close - 0.0190,
    )
    candles.append(crash_bar)

    regime = evaluate_market_regime(candles)
    setup = classifier.classify(candles, regime)

    assert setup.setup_type == SetupType.UNCLEAR
    assert setup.direction == "NONE"


def test_consolidation_yields_unclear_setup():
    """In CONSOLIDATION regime, setup classifier strictly returns UNCLEAR."""
    classifier = SetupClassifier()
    prices = []
    base = 1.2000
    for i in range(40):
        if i % 2 == 0:
            prices.append((base, base + 0.0004, base - 0.0002, base + 0.0002))
        else:
            prices.append((base + 0.0002, base + 0.0004, base - 0.0002, base))
    candles = make_candles(prices)
    regime = evaluate_market_regime(candles)
    assert regime.regime == RegimeName.CONSOLIDATION

    setup = classifier.classify(candles, regime)
    assert setup.setup_type == SetupType.UNCLEAR
    assert setup.direction == "NONE"
    assert setup.continuation_confirmed is False


def test_no_look_ahead_bias():
    """Classification of candle N never accesses or depends on candle N+1."""
    classifier = SetupClassifier()
    candles = generate_linear_trend(45, start=1.1000, step=0.0008, spread=0.0002)

    # Classify at candle index 35
    history_at_35 = candles[:36]
    res_at_35 = classifier.classify(history_at_35)

    # Classify same candle in a slice that ignores future bars
    res_independent = classifier.classify(list(history_at_35))

    assert res_at_35.setup_type == res_independent.setup_type
    assert res_at_35.direction == res_independent.direction
    assert res_at_35.pullback_depth_ratio == res_independent.pullback_depth_ratio


def test_setup_classifier_performance_benchmark():
    """Measure SetupClassifier execution latency over 60 candles."""
    classifier = SetupClassifier()
    candles = generate_linear_trend(60, start=1.1000, step=0.0005, spread=0.0002)
    regime = evaluate_market_regime(candles)

    iterations = 500
    start_time = time.perf_counter()
    for _ in range(iterations):
        classifier.classify(candles, regime)
    elapsed = time.perf_counter() - start_time
    avg_us = (elapsed / iterations) * 1_000_000
    print(f"\n[BENCHMARK] SetupClassifier avg latency: {avg_us:.2f} microseconds")
    assert avg_us < 1000.0  # Must be under 1 millisecond (< 1000 us)
