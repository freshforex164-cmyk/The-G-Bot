import asyncio
import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

from asset_rotation_sync import sync_rotations
from autotrade.trading.models import TradingSettings
from autotrade.trading.risk import RiskManager
from autotrade.trading.rotation import select_open_asset
from autotrade.trading.router import display_asset_name, select_next_asset
from autotrade.trading.worker import StakeTracker, UserWorker
from autotrade.tests.fakes import Env, FakeClock, wait_until
from data.asset_selector import score_candles
from data.candles import Candle
from market_assets import CATALOG, CATALOG_BY_ID, match_runtime_assets


class RotationSyncUnitTests(unittest.IsolatedAsyncioTestCase):
    async def test_worker_rotation_visible_to_manager_and_cleared_on_ack(self):
        e = Env()
        await e.add_user("u1", kinds=("demo",))
        world = e.world("u1")
        world.balance = 100.0
        world.payout = 85
        world.payouts = {"EURUSD_otc": 90, "UKBrent_otc": 92, "XAUUSD_otc": 90}
        await e.repo.save_settings("u1", TradingSettings(symbol_otc="EURUSD_otc", follow_signals=True))

        try:
            await e.rt.manager.start("u1")
            w = e.rt.manager._workers["u1"]
            self.assertTrue(await wait_until(lambda: w.status.value == "running"))

            # Advance clock by 301 seconds without trades -> triggers 5-min inactivity rotation to UKBrent_otc
            e.clock.advance(301)
            self.assertTrue(await wait_until(lambda: w.settings.symbol_otc == "UKBrent_otc"))

            # 1. worker.rotation is kept visible for manager.rotations()
            self.assertIsNotNone(w.rotation)
            self.assertEqual(w.rotation["asset"], "UKBrent_otc")
            rotations = e.rt.manager.rotations()
            self.assertIn("u1", rotations)
            self.assertEqual(rotations["u1"]["asset"], "UKBrent_otc")

            # 2. worker.run does not block or freeze because _rotation_pending is None
            self.assertIsNone(w._rotation_pending)

            # 3. Scanner acknowledges the rotation via manager
            ack_ok = e.rt.manager.acknowledge_rotation("u1", "UKBrent_otc")
            self.assertTrue(ack_ok)

            # 4. Acknowledgement clears w.rotation and resets _idle_since
            self.assertIsNone(w.rotation)
            self.assertEqual(e.rt.manager.rotations(), {})
        finally:
            await e.rt.manager.stop("u1", drain=False)

    async def test_sync_rotations_calls_scanner_and_acknowledges(self):
        client = AsyncMock()
        client.rotations.return_value = {
            "u1": {"old_asset": "EURUSD_otc", "asset": "UKBrent_otc", "payout": 92, "reason": "loss"}
        }
        client.acknowledge_rotation = AsyncMock(return_value=True)

        scanner = AsyncMock()
        mock_asset = MagicMock(symbol="UKBrent_otc", catalog_id="brent-oil", is_open=True)
        scanner.refresh_asset_matches.return_value = {"brent-oil": mock_asset}
        scanner.rotate_asset.return_value = mock_asset

        subscriber = MagicMock(subscribed=True, selected_asset="EURUSD_otc")
        subscribers = MagicMock(subscribers={"u1": subscriber})

        await sync_rotations(client, scanner, subscribers)

        scanner.rotate_asset.assert_awaited_once_with("u1", "EURUSD_otc", "brent-oil")
        client.acknowledge_rotation.assert_awaited_once_with("u1", "UKBrent_otc")


class CatalogSafeRotationAndCooldownTests(unittest.TestCase):
    def test_catalog_safe_filtering_rejects_uncatalogued_symbols(self):
        rows = [
            {"symbol": "RANDOM_STOCK_otc", "is_open": True},  # Not in catalog
            {"symbol": "EURUSD_otc", "is_open": True},         # In catalog
            {"symbol": "UKBrent_otc", "is_open": True},        # In catalog
        ]
        payouts = {
            "RANDOM_STOCK_otc": 99,  # High payout but not in catalog!
            "EURUSD_otc": 85,
            "UKBrent_otc": 92,
        }
        # RANDOM_STOCK_otc must be rejected; UKBrent_otc (92%) chosen over EURUSD_otc (85%)
        picked = select_open_asset(rows, payouts, old="EURUSD_otc", minimum=80)
        self.assertEqual(picked, ("UKBrent_otc", 92))

    def test_cooldown_prevents_ping_pong_bouncing(self):
        rows = [
            {"symbol": "EURUSD_otc", "is_open": True},
            {"symbol": "UKBrent_otc", "is_open": True},
            {"symbol": "XAUUSD_otc", "is_open": True},
        ]
        payouts = {
            "EURUSD_otc": 95,
            "UKBrent_otc": 92,
            "XAUUSD_otc": 90,
        }
        # Even though EURUSD_otc has 95%, it is in cooling -> skipped!
        cooling = {"EURUSD_otc"}
        picked = select_open_asset(rows, payouts, old="UKBrent_otc", minimum=80, cooling=cooling)
        self.assertEqual(picked, ("XAUUSD_otc", 90))


class DebouncedPayoutFloorTests(unittest.IsolatedAsyncioTestCase):
    async def test_single_blip_below_80_does_not_trigger_rotation(self):
        clock = FakeClock()
        w = UserWorker(
            "u1",
            repo=MagicMock(),
            vault=MagicMock(),
            feed=MagicMock(),
            broker_factory=MagicMock(),
            risk=RiskManager(),
            clock=clock,
        )
        s = TradingSettings(symbol_otc="EURUSD_otc")

        broker = AsyncMock()
        # First check returns 75% (blip)
        broker.payout.return_value = 75
        broker.rotation_market = AsyncMock()

        clock.advance(16)
        await w._check_payout_floor(broker, s)
        # 1st check -> count = 1, rotation NOT pending
        self.assertEqual(w._low_payout_count, 1)
        self.assertIsNone(w._rotation_pending)

        # Feed recovers to 85% on next check
        clock.advance(16)
        broker.payout.return_value = 85
        await w._check_payout_floor(broker, s)
        # Resets back to 0, still no rotation
        self.assertEqual(w._low_payout_count, 0)
        self.assertIsNone(w._rotation_pending)

    async def test_two_consecutive_checks_below_80_triggers_rotation(self):
        clock = FakeClock()
        w = UserWorker(
            "u1",
            repo=MagicMock(),
            vault=MagicMock(),
            feed=MagicMock(),
            broker_factory=MagicMock(),
            risk=RiskManager(),
            clock=clock,
        )
        s = TradingSettings(symbol_otc="EURUSD_otc")

        broker = AsyncMock()
        broker.payout.return_value = 75
        broker.rotation_market = AsyncMock()

        # Check 1 after check interval
        clock.advance(16)
        await w._check_payout_floor(broker, s)
        self.assertEqual(w._low_payout_count, 1)
        self.assertIsNone(w._rotation_pending)

        # Check 2 after 15 seconds
        clock.advance(16)
        await w._check_payout_floor(broker, s)
        # Second consecutive check triggers rotation
        self.assertIsNotNone(w._rotation_pending)
        self.assertEqual(w._rotation_pending[0], "EURUSD_otc")
        self.assertEqual(w._rotation_pending[2], "payout")


class UniversalPairScanningTests(unittest.TestCase):
    def test_standard_pairs_have_exact_broker_symbols_in_catalog(self):
        standard_expected = {
            "eur-usd": "EURUSD",
            "gbp-usd": "GBPUSD",
            "aud-cad": "AUDCAD",
            "aud-chf": "AUDCHF",
            "cad-chf": "CADCHF",
            "cad-jpy": "CADJPY",
            "chf-jpy": "CHFJPY",
            "eur-nzd": "EURNZD",
            "nzd-usd": "NZDUSD",
        }
        for catalog_id, expected_sym in standard_expected.items():
            asset = CATALOG_BY_ID.get(catalog_id)
            self.assertIsNotNone(asset, f"Missing catalog asset: {catalog_id}")
            self.assertEqual(asset.symbol, expected_sym)

    def test_standard_and_otc_assets_both_matched_by_runtime(self):
        rows = [
            {"symbol": "EURUSD", "name": "EUR/USD", "is_active": True},
            {"symbol": "EURUSD_otc", "name": "EUR/USD OTC", "is_active": True},
            {"symbol": "GBPUSD", "name": "GBP/USD", "is_active": False},  # weekend closed
            {"symbol": "GBPUSD_otc", "name": "GBP/USD OTC", "is_active": True},
        ]
        payouts = {"EURUSD": 88, "EURUSD_otc": 92, "GBPUSD": 0, "GBPUSD_otc": 85}
        matches = match_runtime_assets(rows, payouts)

        self.assertIn("eur-usd", matches)
        self.assertTrue(matches["eur-usd"].is_open)
        self.assertEqual(matches["eur-usd"].symbol, "EURUSD")
        self.assertEqual(matches["eur-usd"].payout, 88.0)

        self.assertIn("eur-usd-otc", matches)
        self.assertTrue(matches["eur-usd-otc"].is_open)
        self.assertEqual(matches["eur-usd-otc"].symbol, "EURUSD_otc")

        self.assertIn("gbp-usd", matches)
        self.assertFalse(matches["gbp-usd"].is_open)

        self.assertIn("gbp-usd-otc", matches)
        self.assertTrue(matches["gbp-usd-otc"].is_open)

    def test_standard_forex_display_name_resolution(self):
        self.assertEqual(display_asset_name("EURUSD"), "EUR/USD")
        self.assertEqual(display_asset_name("GBPUSD"), "GBP/USD")
        self.assertEqual(display_asset_name("AUDCAD"), "AUD/CAD")
        self.assertEqual(display_asset_name("EURUSD_otc"), "EUR/USD OTC")

    def test_candle_scoring_identical_for_standard_and_otc(self):
        def make_trend_candles():
            out, price = [], 1.1000
            for i in range(20):
                pull = i % 4 == 3
                o = price
                c = price - 0.0004 if pull else price + 0.0010
                out.append(Candle(i * 60, o, max(o, c) + 0.0001, min(o, c) - 0.0001, c))
                price = c
            return out

        candles = make_trend_candles()
        trend, rhythm, pts, total = score_candles(candles, 88)
        self.assertGreater(trend, 20)
        self.assertGreater(rhythm, 20)
        self.assertGreater(total, 50)


class FinalSafetyTests(unittest.TestCase):
    def test_direct_router_never_selects_unknown_catalog_symbol(self):
        self.assertEqual(select_next_asset({"UNKNOWN": 100, "EURUSD": 80}, exclude="GBPUSD"), ("EURUSD", 80))

    def test_execution_keeps_80_floor_even_for_legacy_lower_setting(self):
        s = TradingSettings(min_payout=50)
        risk = RiskManager()
        self.assertFalse(risk.check_payout(s, 79.99).ok)
        self.assertTrue(risk.check_payout(s, 80).ok)

    def test_scoring_does_not_round_79_99_up_to_80(self):
        from tests.test_asset_selector import trend
        self.assertEqual(score_candles(trend(), 79.99)[3], 0)
        self.assertGreater(score_candles(trend(), 80)[3], 0)

    def test_router_rejects_invalid_payouts(self):
        for raw in (True, float("nan"), float("inf"), 101, 79.99):
            with self.subTest(raw=raw):
                self.assertIsNone(select_next_asset({"EURUSD": raw}, exclude="GBPUSD"))


class FullCatalogScannerTests(unittest.IsolatedAsyncioTestCase):
    async def test_lower_payout_standard_pair_beyond_first_eight_is_scored_selected_and_streamed(self):
        from tempfile import TemporaryDirectory
        from tests.test_availability import FakeBroker, make_scanner, close
        from tests.test_asset_selector import trend, chop
        from dataclasses import asdict
        # Nine higher-paying OTC markets are choppy; a standard market has a clean setup.
        otc = [a for a in CATALOG if a.symbol and a.symbol.endswith("_otc")][:9]
        rows = [{"symbol": a.symbol, "name": a.name, "is_active": True, "payout": 92} for a in otc]
        rows += [{"symbol": "EURUSD", "name": "EUR/USD", "is_active": True, "payout": 80},
                 {"symbol": "GBPUSD", "name": "GBP/USD", "is_active": False, "payout": 95},
                 {"symbol": "AUDCAD", "name": "AUD/CAD", "is_active": True, "payout": 79.99}]
        seen, busy, peak = [], 0, 0
        class Broker(FakeBroker):
            async def active_assets(self):
                return rows
            async def candle_history(self, symbol, *_args):
                nonlocal busy, peak
                seen.append(symbol)
                busy += 1
                peak = max(peak, busy)
                try:
                    await asyncio.sleep(0.01)
                    return [asdict(c) for c in (trend() if symbol == "EURUSD" else chop())]
                finally:
                    busy -= 1
        broker = Broker({"EURUSD": 1})
        with TemporaryDirectory() as folder:
            scanner, store = make_scanner(broker, folder)
            try:
                result = await scanner.auto_select_best(7)
                self.assertIsNotNone(result)
                self.assertEqual(result[0].symbol, "EURUSD")
                self.assertEqual(set(seen), {a.symbol for a in otc} | {"EURUSD"})
                self.assertLessEqual(peak, 4)
                self.assertGreater(peak, 1)
                self.assertEqual(broker.subscriptions, ["EURUSD"])
                self.assertEqual(store.subscribed_chat_ids("EURUSD"), [7])
            finally:
                await close(scanner)

    async def test_cooldown_is_900_seconds_and_can_expire(self):
        e = Env()
        await e.add_user("u", kinds=("demo",))
        world = e.world("u")
        world.balance = 100
        world.payouts = {"EURUSD_otc": 90, "UKBrent_otc": 92, "XAUUSD_otc": 85}
        try:
            await e.rt.manager.start("u")
            w = e.rt.manager._workers["u"]
            self.assertTrue(await wait_until(lambda: w.status.value == "running"))
            e.clock.advance(300)
            self.assertTrue(await wait_until(lambda: w.settings.symbol_otc == "UKBrent_otc"))
            remaining = w._cooldown["EURUSD_otc"] - e.clock.monotonic()
            self.assertEqual(remaining, 900)
            e.rt.manager.acknowledge_rotation("u", "UKBrent_otc")
            e.clock.advance(300)
            self.assertTrue(await wait_until(lambda: w.settings.symbol_otc == "XAUUSD_otc"))
            e.rt.manager.acknowledge_rotation("u", "XAUUSD_otc")
            e.clock.advance(600)
            self.assertTrue(await wait_until(lambda: w.settings.symbol_otc == "EURUSD_otc"))
        finally:
            await e.rt.manager.stop("u", drain=False)
