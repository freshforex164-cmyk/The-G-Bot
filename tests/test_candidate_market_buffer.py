import unittest
from autotrade.trading.preparation import CandidateMarketBuffer
from data.candles import Candle


def make_dummy_candles(start_time: int, count: int = 35) -> list[Candle]:
    return [
        Candle(start_time + i * 60, 100.0 + i, 101.0 + i, 99.0 + i, 100.5 + i)
        for i in range(count)
    ]


class CandidateMarketBufferTests(unittest.TestCase):
    def test_buffer_stores_and_retrieves_fresh_candles(self):
        buf = CandidateMarketBuffer(max_assets=4, max_candles=45)
        now = 1000000.0
        candles = make_dummy_candles(int(now) - 35 * 60, count=35)

        buf.store("EURUSD_otc", candles, now)

        # Immediate read
        cached = buf.get("EURUSD_otc", now)
        self.assertIsNotNone(cached)
        self.assertEqual(len(cached), 35)

        # Stale read (> 60s) returns None
        stale = buf.get("EURUSD_otc", now + 65.0)
        self.assertIsNone(stale)

    def test_buffer_bounds_maximum_assets_fifo(self):
        buf = CandidateMarketBuffer(max_assets=2, max_candles=45)
        now = 1000000.0
        c = make_dummy_candles(int(now) - 35 * 60, count=35)

        buf.store("A", c, now)
        buf.store("B", c, now + 1)
        buf.store("C", c, now + 2)  # Should evict "A"

        self.assertIsNone(buf.get("A", now + 2))
        self.assertIsNotNone(buf.get("B", now + 2))
        self.assertIsNotNone(buf.get("C", now + 2))

    def test_update_closed_candle(self):
        buf = CandidateMarketBuffer(max_assets=4, max_candles=45)
        now = 1000000.0
        candles = make_dummy_candles(int(now) - 35 * 60, count=35)
        buf.store("GBPUSD_otc", candles, now)

        new_candle = Candle(int(now), 135.0, 136.0, 134.0, 135.5)
        buf.update_closed("GBPUSD_otc", new_candle, now + 60)

        updated = buf.get("GBPUSD_otc", now + 60)
        self.assertIsNotNone(updated)
        self.assertEqual(len(updated), 36)
        self.assertEqual(updated[-1].time, int(now))
