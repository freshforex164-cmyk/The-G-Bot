import unittest
from data.candles import Candle
from autotrade.trading.mrvc import MRVCDecision, validate_recovery_thesis


def make_candle(t: int, o: float, h: float, l: float, c: float) -> Candle:
    return Candle(t, o, h, l, c)


def generate_uptrend_candles(start_time: int, count: int = 35) -> list[Candle]:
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


def generate_downtrend_candles(start_time: int, count: int = 35) -> list[Candle]:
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


class MRVCTests(unittest.TestCase):
    def setUp(self):
        self.now = 1000000.0
        self.start = int(self.now) - 35 * 60

    def test_insufficient_history_returns_data_unavailable(self):
        candles = generate_uptrend_candles(self.start, count=15)
        ctx = {
            "setup": "UP_CONTINUATION_BUY",
            "direction": "BUY",
            "regime": "UPTREND",
            "candle_time": candles[-1].time,
            "pullback_extreme": 1.1200,
        }
        res = validate_recovery_thesis(candles, ctx, self.now)
        self.assertEqual(res.decision, MRVCDecision.DATA_UNAVAILABLE)
        self.assertEqual(res.reason, "insufficient_closed_history")

    def test_stale_history_returns_data_unavailable(self):
        candles = generate_uptrend_candles(self.start - 300, count=35)
        ctx = {
            "setup": "UP_CONTINUATION_BUY",
            "direction": "BUY",
            "regime": "UPTREND",
            "candle_time": candles[-1].time,
            "pullback_extreme": 1.1200,
        }
        res = validate_recovery_thesis(candles, ctx, self.now)
        self.assertEqual(res.decision, MRVCDecision.DATA_UNAVAILABLE)
        self.assertEqual(res.reason, "stale_closed_history")

    def test_missing_or_inconsistent_context_returns_data_unavailable(self):
        candles = generate_uptrend_candles(self.start, count=35)
        res = validate_recovery_thesis(candles, {}, self.now)
        self.assertEqual(res.decision, MRVCDecision.DATA_UNAVAILABLE)
        self.assertEqual(res.reason, "missing_original_setup_context")

        bad_dir_ctx = {
            "setup": "UP_CONTINUATION_BUY",
            "direction": "SELL",
            "regime": "UPTREND",
            "candle_time": candles[-1].time,
            "pullback_extreme": 1.1200,
        }
        res2 = validate_recovery_thesis(candles, bad_dir_ctx, self.now)
        self.assertEqual(res2.decision, MRVCDecision.DATA_UNAVAILABLE)

    def test_valid_uptrend_thesis(self):
        candles = generate_uptrend_candles(self.start, count=35)
        ctx = {
            "setup": "UP_CONTINUATION_BUY",
            "direction": "BUY",
            "regime": "UPTREND",
            "candle_time": candles[-2].time,
            "pullback_extreme": candles[10].low,
        }
        res = validate_recovery_thesis(candles, ctx, self.now)
        self.assertEqual(res.decision, MRVCDecision.VALID)
        self.assertEqual(res.reason, "original_setup_regime_intact")

    def test_invalidated_when_regime_transitions_opposite(self):
        candles = generate_downtrend_candles(self.start, count=35)
        ctx = {
            "setup": "UP_CONTINUATION_BUY",
            "direction": "BUY",
            "regime": "UPTREND",
            "candle_time": candles[0].time,
            "pullback_extreme": 1.1500,
        }
        res = validate_recovery_thesis(candles, ctx, self.now)
        self.assertEqual(res.decision, MRVCDecision.INVALIDATED)
        self.assertEqual(res.reason, "confirmed_opposite_setup_regime")

    def test_reverse_mode_evaluates_original_thesis_not_executed_direction(self):
        candles = generate_uptrend_candles(self.start, count=35)
        ctx = {
            "setup": "UP_CONTINUATION_BUY",
            "direction": "BUY",
            "regime": "UPTREND",
            "candle_time": candles[-2].time,
            "pullback_extreme": candles[5].low,
        }
        res = validate_recovery_thesis(candles, ctx, self.now)
        self.assertEqual(res.decision, MRVCDecision.VALID)
