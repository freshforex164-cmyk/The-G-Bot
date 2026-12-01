import unittest
from types import SimpleNamespace

from asset_recommendations import RecommendationCache, pattern_quality, recommended_symbols
from data.candles import Candle


def history(moves):
    result, price = [], 100.0
    for i, move in enumerate(moves):
        close = price + move
        result.append(Candle(i * 60, price, max(price, close) + .05,
                             min(price, close) - .05, close))
        price = close
    return result


class RecommendationTests(unittest.TestCase):
    def test_multi_candle_pullbacks_and_continuations_qualify_in_both_trends(self):
        moves = [1, 1, 1, -.3, -.3, 1] * 5
        for sign in (1, -1):
            with self.subTest(sign=sign):
                bars = history([sign * m for m in moves])
                score = pattern_quality(bars, 1800)
                self.assertIsNotNone(score)
                self.assertTrue(score.recommended)
                self.assertGreaterEqual(score.structures, 2)

    def test_choppy_alternating_range_never_qualifies(self):
        score = pattern_quality(history([1, -1] * 15), 1800)
        self.assertIsNotNone(score)
        self.assertFalse(score.recommended)

    def test_flat_candles_never_qualify(self):
        score = pattern_quality(history([0] * 30), 1800)
        self.assertIsNotNone(score)
        self.assertFalse(score.recommended)

    def test_missing_short_stale_gapped_and_future_history_have_no_badge(self):
        bars = history([1, 1, 1, -.3, -.3, 1] * 5)
        for data, now in (([], 1800), (bars[:9], 540), (bars, 2101),
                          (bars, 1799), (bars[:5] + bars[6:], 1800)):
            with self.subTest(size=len(data), now=now):
                self.assertIsNone(pattern_quality(data, now))

    def test_recommendations_do_not_mutate_candles_or_strategy(self):
        bars = history([1, 1, 1, -.3, -.3, 1] * 5)
        snapshot = list(bars)
        state = SimpleNamespace(candles=SimpleNamespace(closed=bars), strategy=object())
        strategy = state.strategy
        self.assertEqual(recommended_symbols({'EURUSD_otc': state}, 1800), frozenset({'EURUSD_otc'}))
        self.assertEqual(bars, snapshot)
        self.assertIs(state.strategy, strategy)

class AdaptiveRecommendationTests(unittest.TestCase):
    def test_ten_closed_candle_continuation_qualifies(self):
        score = pattern_quality(history([1] * 10), 600)
        self.assertIsNotNone(score)
        self.assertTrue(score.recommended)
        self.assertEqual(score.samples, 10)

    def test_cached_observed_badge_survives_chart_switch_then_expires(self):
        cache = RecommendationCache()
        bars = history([1] * 10)
        state = SimpleNamespace(candles=SimpleNamespace(closed=bars))
        self.assertEqual(cache.update({'EURUSD_otc': state}, 600), {'EURUSD_otc'})
        self.assertEqual(cache.update({}, 899), {'EURUSD_otc'})
        self.assertEqual(cache.update({}, 901), set())
        self.assertEqual(cache.update({}, 600), set())

    def test_stale_gapped_or_unknown_chart_never_gets_invented_badge(self):
        cache = RecommendationCache()
        bars = history([1] * 10)
        state = SimpleNamespace(candles=SimpleNamespace(closed=bars[:4] + bars[5:]))
        self.assertEqual(cache.update({'EURUSD_otc': state}, 600), set())
        self.assertEqual(cache.update({}, 600), set())
