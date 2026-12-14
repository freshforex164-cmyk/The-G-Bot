import unittest

from autotrade.trading.rotation import select_open_asset
from data.asset_selector import AssetScore, best_asset, score_candles
from data.candles import Candle


def trend(n=20, step=1.0):
    out, price = [], 100.0
    for i in range(n):
        pull = i % 4 == 3
        o = price
        c = price - step * 0.4 if pull else price + step
        out.append(Candle(i * 60, o, max(o, c) + 0.1, min(o, c) - 0.1, c))
        price = c
    return out


def chop(n=20):
    return [Candle(i * 60, 100, 101, 99, 100.5 if i % 2 else 99.5) for i in range(n)]


class ScoringTests(unittest.TestCase):
    def test_payout_below_80_scores_zero(self):
        self.assertEqual(score_candles(trend(), 79)[3], 0)

    def test_trend_with_pullbacks_beats_chop(self):
        self.assertGreater(score_candles(trend(), 85)[3], score_candles(chop(), 85)[3] + 20)

    def test_best_asset_picks_highest_and_rejects_choppy(self):
        a = AssetScore("a", "A", 90, 30, 30, 10, 70)
        b = AssetScore("b", "B", 92, 10, 10, 12, 32)
        self.assertEqual(best_asset([a, b]).asset_id, "a")
        self.assertIsNone(best_asset([b]))


class RotationCooldownTests(unittest.TestCase):
    rows = [{"symbol": "AUDCAD_otc", "is_open": True}, {"symbol": "CADJPY_otc", "is_open": True}]

    def test_cooling_asset_is_skipped(self):
        payouts = {"AUDCAD_otc": 92, "CADJPY_otc": 85}
        self.assertEqual(select_open_asset(self.rows, payouts, "XXX", 80, {"AUDCAD_otc"}), ("CADJPY_otc", 85))

    def test_payout_under_80_never_chosen(self):
        self.assertIsNone(select_open_asset(self.rows, {"AUDCAD_otc": 79, "CADJPY_otc": 70}, "XXX", 80))
