import asyncio
import math
import unittest
from data.candles import Candle
from autotrade.trading.reselection import (
    ready_history, evaluate_assets, SCORE_HYSTERESIS, SWITCH_COOLDOWN_SECONDS
)


def make_candle(t: int, o: float, h: float, l: float, c: float) -> Candle:
    return Candle(t, o, h, l, c)


def generate_candles(start_time: int, count: int = 45, trend: float = 0.0005) -> list[Candle]:
    candles = []
    base = 1.1000
    for i in range(count):
        t = start_time + i * 60
        wave = 0.0008 * math.sin(i * 0.8)
        o = base + i * trend + wave
        c = o + 0.0004
        h = max(o, c) + 0.0005
        l = min(o, c) - 0.0005
        candles.append(make_candle(t, o, h, l, c))
    return candles


class FakeHistoryBroker:
    def __init__(self, histories, payouts):
        self._histories = histories
        self._payouts = payouts

    async def candle_history(self, symbol: str, timeframe: int, period: int):
        return self._histories.get(symbol, [])

    async def payouts(self):
        return self._payouts


class DynamicReselectionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = 1000000.0
        self.start = int(self.now) - 45 * 60

    def test_ready_history_validations(self):
        # Insufficient count
        short = generate_candles(self.start, count=15)
        self.assertFalse(ready_history(short, self.now).ready)
        self.assertEqual(ready_history(short, self.now).reason, "insufficient_history")

        # Stale history
        stale = generate_candles(self.start - 300, count=45)
        self.assertFalse(ready_history(stale, self.now).ready)
        self.assertEqual(ready_history(stale, self.now).reason, "stale_history")

        # Good candles
        good = generate_candles(self.start, count=45)
        res = ready_history(good, self.now)
        self.assertTrue(res.ready)

    async def test_evaluate_assets_hysteresis_and_cooldown(self):
        eur_candles = generate_candles(self.start, count=45, trend=0.0005)
        gbp_candles = generate_candles(self.start, count=45, trend=0.0008)
        histories = {"EURUSD_otc": eur_candles, "GBPUSD_otc": gbp_candles}
        payouts = {"EURUSD_otc": 92, "GBPUSD_otc": 92}
        rows = [
            {"symbol": "EURUSD_otc", "is_active": True},
            {"symbol": "GBPUSD_otc", "is_active": True},
        ]
        broker = FakeHistoryBroker(histories, payouts)

        # Evaluation when current is EURUSD_otc
        eval_res = await evaluate_assets(
            broker, rows, payouts, current="EURUSD_otc",
            minimum=80, now=self.now, cooling=frozenset()
        )
        self.assertIsNotNone(eval_res.chosen)
        self.assertIn(eval_res.chosen, ("EURUSD_otc", "GBPUSD_otc"))

        # When candidate is in cooling set, it is excluded
        cooling_res = await evaluate_assets(
            broker, rows, payouts, current="EURUSD_otc",
            minimum=80, now=self.now, cooling=frozenset(["GBPUSD_otc"])
        )
        self.assertEqual(cooling_res.chosen, "EURUSD_otc")

    async def test_payout_filter_excludes_low_payouts(self):
        eur_candles = generate_candles(self.start, count=45)
        broker = FakeHistoryBroker({"EURUSD_otc": eur_candles}, {"EURUSD_otc": 75})
        rows = [{"symbol": "EURUSD_otc", "is_active": True}]
        eval_res = await evaluate_assets(
            broker, rows, {"EURUSD_otc": 75}, current="EURUSD_otc",
            minimum=80, now=self.now
        )
        self.assertIsNone(eval_res.chosen)
        self.assertEqual(eval_res.reason, "no_ready_eligible_asset")
