import asyncio
import unittest
from dataclasses import asdict

from autotrade.trading.rotation import scan_and_select_best_asset
from tests.test_asset_selector import chop, trend

ROWS = [{"symbol": s, "is_open": True} for s in ("EURUSD_otc", "UKBrent_otc", "XAUUSD_otc", "AUDCAD_otc")]
PAY = {"EURUSD_otc": 92, "UKBrent_otc": 92, "XAUUSD_otc": 85, "AUDCAD_otc": 79}


class Broker:
    def __init__(self, good):
        self.good, self.seen = good, []

    async def candle_history(self, sym, *_):
        self.seen.append(sym)
        return [asdict(c) for c in (trend() if sym == self.good else chop())]


def run(*a, **k):
    return asyncio.run(scan_and_select_best_asset(*a, **k))


class RotationScanTests(unittest.TestCase):
    def test_picks_best_trend_not_highest_payout(self):
        b = Broker("XAUUSD_otc")
        sym, pay, score = run(b, ROWS, PAY, "EURUSD_otc", 80)
        self.assertEqual((sym, pay), ("XAUUSD_otc", 85))
        self.assertIsNotNone(score)
        self.assertNotIn("EURUSD_otc", b.seen)      # old asset never rescanned
        self.assertNotIn("AUDCAD_otc", b.seen)      # under 80% never scanned

    def test_respects_cooldown(self):
        sym, _, _ = run(Broker("XAUUSD_otc"), ROWS, PAY, "EURUSD_otc", 80, {"XAUUSD_otc"})
        self.assertEqual(sym, "UKBrent_otc")

    def test_all_choppy_falls_back_deterministically(self):
        r1 = run(Broker(None), ROWS, PAY, "EURUSD_otc", 80)
        r2 = run(Broker(None), ROWS, PAY, "EURUSD_otc", 80)
        self.assertEqual(r1, ("UKBrent_otc", 92, None))
        self.assertEqual(r1, r2)

    def test_none_when_nothing_qualifies(self):
        self.assertIsNone(run(Broker(None), ROWS, {"EURUSD_otc": 90, "AUDCAD_otc": 70}, "EURUSD_otc", 80))
