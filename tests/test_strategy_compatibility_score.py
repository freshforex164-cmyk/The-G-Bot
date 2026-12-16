import unittest
from data.asset_selector import (
    AssetScore,
    ScoredCandles,
    StrategyCompatibilityScore,
    best_asset,
    evaluate_strategy_compatibility,
    score_candle_quality,
    score_candles,
    score_continuation_quality,
    score_market_rhythm,
    score_pullback_quality,
    score_trend_structure,
    score_volatility_quality,
)
from data.candles import Candle


def make_orderly_uptrend(n=25, step=1.0):
    """3 green candles (+1.0), 1 controlled red pullback (-0.4)."""
    out, price = [], 100.0
    for i in range(n):
        pull = (i % 4 == 3)
        o = price
        c = price - step * 0.4 if pull else price + step
        out.append(Candle(i * 60, o, max(o, c) + 0.1, min(o, c) - 0.1, c))
        price = c
    return out


def make_orderly_downtrend(n=25, step=1.0):
    """3 red candles (-1.0), 1 controlled green pullback (+0.4)."""
    out, price = [], 100.0
    for i in range(n):
        pull = (i % 4 == 3)
        o = price
        c = price + step * 0.4 if pull else price - step
        out.append(Candle(i * 60, o, max(o, c) + 0.1, min(o, c) - 0.1, c))
        price = c
    return out


def make_runaway_trend(n=25, step=1.5):
    """Steep vertical movement with zero pullbacks."""
    out, price = [], 100.0
    for i in range(n):
        o = price
        c = price + step
        out.append(Candle(i * 60, o, c + 0.05, o - 0.05, c))
        price = c
    return out


def make_chop(n=25):
    """Alternating 100.5 / 99.5 candles with zero progress."""
    return [Candle(i * 60, 100.0, 101.0, 99.0, 100.5 if i % 2 else 99.5) for i in range(n)]


def make_erratic_whipsaw(n=25):
    """Massive opposing spikes and volatile whipsawing."""
    out, price = [], 100.0
    for i in range(n):
        o = price
        c = price + 2.0 if i % 2 == 0 else price - 2.5
        out.append(Candle(i * 60, o, max(o, c) + 3.0, min(o, c) - 3.0, c))
        price = c
    return out


class StrategyCompatibilityScoringTests(unittest.TestCase):
    def test_orderly_trend_with_pullbacks_beats_steep_runaway_trend(self):
        orderly = evaluate_strategy_compatibility(make_orderly_uptrend(), 88)
        runaway = evaluate_strategy_compatibility(make_runaway_trend(), 88)

        self.assertTrue(orderly.compatible)
        self.assertGreater(orderly.total, runaway.total)
        # Pullback quality on orderly market must significantly beat runaway market
        self.assertGreater(orderly.pullback_quality, runaway.pullback_quality + 10)

    def test_symmetrical_evaluation_for_uptrend_and_downtrend(self):
        up = evaluate_strategy_compatibility(make_orderly_uptrend(), 88)
        down = evaluate_strategy_compatibility(make_orderly_downtrend(), 88)

        self.assertTrue(up.compatible)
        self.assertTrue(down.compatible)
        self.assertAlmostEqual(up.total, down.total, delta=3)
        self.assertAlmostEqual(up.pullback_quality, down.pullback_quality, delta=2)

    def test_choppy_and_erratic_markets_rejected_as_incompatible(self):
        chop_res = evaluate_strategy_compatibility(make_chop(), 88)
        whipsaw_res = evaluate_strategy_compatibility(make_erratic_whipsaw(), 88)

        self.assertFalse(chop_res.compatible)
        self.assertFalse(whipsaw_res.compatible)
        self.assertLess(chop_res.total, 45)
        self.assertLess(whipsaw_res.total, 45)

    def test_high_payout_cannot_compensate_for_poor_structure(self):
        # 100% payout on a choppy chart must still be rejected
        chop_100 = evaluate_strategy_compatibility(make_chop(), 100)
        self.assertFalse(chop_100.compatible)
        self.assertLess(chop_100.total, 45)

    def test_component_scores_are_bounded_and_positive(self):
        scs = evaluate_strategy_compatibility(make_orderly_uptrend(), 85)
        self.assertGreaterEqual(scs.trend_structure, 0)
        self.assertLessEqual(scs.trend_structure, 20)
        self.assertGreaterEqual(scs.pullback_quality, 0)
        self.assertLessEqual(scs.pullback_quality, 20)
        self.assertGreaterEqual(scs.continuation_quality, 0)
        self.assertLessEqual(scs.continuation_quality, 15)
        self.assertGreaterEqual(scs.candle_quality, 0)
        self.assertLessEqual(scs.candle_quality, 15)
        self.assertGreaterEqual(scs.market_rhythm, 0)
        self.assertLessEqual(scs.market_rhythm, 10)
        self.assertGreaterEqual(scs.volatility_quality, 0)
        self.assertLessEqual(scs.volatility_quality, 10)
        self.assertGreaterEqual(scs.payout_points, 0)
        self.assertLessEqual(scs.payout_points, 10)
        self.assertGreaterEqual(scs.total, 0)
        self.assertLessEqual(scs.total, 100)

    def test_scored_candles_unpacking_and_metadata(self):
        res = score_candles(make_orderly_uptrend(), 88)
        self.assertIsInstance(res, tuple)
        t, r, p, total = res
        self.assertEqual(res.trend, t)
        self.assertEqual(res.rhythm, r)
        self.assertEqual(res.payout_points, p)
        self.assertEqual(res.total, total)
        self.assertIn("pullback_quality", res.breakdown)
        self.assertGreater(res.total, 50)

    def test_best_asset_selects_most_compatible_not_highest_payout(self):
        # Asset A: Orderly trend with 85% payout
        # Asset B: Choppy asset with 98% payout
        score_a = score_candles(make_orderly_uptrend(), 85)
        score_b = score_candles(make_chop(), 98)

        cand_a = AssetScore("A", "Asset A", 85, score_a[0], score_a[1], score_a[2], score_a[3], score_a.breakdown)
        cand_b = AssetScore("B", "Asset B", 98, score_b[0], score_b[1], score_b[2], score_b[3], score_b.breakdown)

        pick = best_asset([cand_a, cand_b])
        self.assertIsNotNone(pick)
        self.assertEqual(pick.asset_id, "A")
