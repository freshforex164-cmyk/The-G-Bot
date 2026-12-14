import unittest

from ..notify import asset_switched_text
from ..trading.models import Decision, TradingSettings
from ..trading.router import select_next_asset
from ..trading.worker import StakeTracker
from .fakes import Env, wait_until


class AssetRotationLogicTests(unittest.TestCase):
    def test_select_next_asset_filters_payout_and_excludes_current(self):
        payouts = {
            "EURUSD_otc": 92,   # excluded (just triggered loss limit)
            "GBPUSD_otc": 75,   # below 80% floor
            "USDJPY_otc": 88,
            "XAUUSD_otc": 92,
            "UKBrent_otc": 92,
        }
        # On equal 92% payout, Brent Oil OTC (UKBrent_otc) is prioritized first
        self.assertEqual(
            select_next_asset(payouts, exclude="EURUSD_otc", min_payout=80),
            ("UKBrent_otc", 92),
        )
        # Excluding UKBrent_otc picks Gold OTC (XAUUSD_otc) at 92%
        self.assertEqual(
            select_next_asset(payouts, exclude="UKBrent_otc", min_payout=80),
            ("XAUUSD_otc", 92),
        )
        # All below 80% -> None
        self.assertIsNone(
            select_next_asset({"EURUSD_otc": 79, "GBPUSD_otc": 70}, exclude="USDJPY_otc", min_payout=80)
        )

    def test_fixed_mode_triggers_after_three_consecutive_losses_per_asset(self):
        s = TradingSettings(stake_mode="fixed", stake=2.0)
        t = StakeTracker()
        self.assertFalse(t.record(s, "loss", asset="EURUSD_otc"))
        self.assertEqual(t.asset_losses["EURUSD_otc"], 1)
        # Win resets consecutive losses on that asset
        self.assertFalse(t.record(s, "win", asset="EURUSD_otc"))
        self.assertEqual(t.asset_losses["EURUSD_otc"], 0)
        # Three consecutive losses on EURUSD_otc triggers rotation
        self.assertFalse(t.record(s, "loss", asset="EURUSD_otc"))
        self.assertFalse(t.record(s, "loss", asset="EURUSD_otc"))
        self.assertTrue(t.record(s, "loss", asset="EURUSD_otc"))
        # Resetting clears counter
        t.reset_asset_losses("EURUSD_otc")
        self.assertEqual(t.asset_losses.get("EURUSD_otc", 0), 0)

    def test_martingale_triggers_after_complete_3_trade_loss_sequence(self):
        s = TradingSettings(stake_mode="martingale", stake=1.0)
        t = StakeTracker()
        # Base 1x loss -> step 1 (no switch yet)
        self.assertFalse(t.record(s, "loss", asset="EURUSD_otc"))
        self.assertEqual(t.step, 1)
        # Step 1 (2x) loss -> step 2 (no switch yet)
        self.assertFalse(t.record(s, "loss", asset="EURUSD_otc"))
        self.assertEqual(t.step, 2)
        # Step 2 (4x) loss -> resets to step 0 AND triggers switch
        self.assertTrue(t.record(s, "loss", asset="EURUSD_otc"))
        self.assertEqual(t.step, 0)

    def test_asset_switched_notification_format(self):
        msg = asset_switched_text(old_asset="EUR/USD OTC", new_asset="Brent Oil OTC", payout=92)
        self.assertEqual(
            msg,
            "🔄 Loss limit reached on EUR/USD OTC. Switched automatically to Brent Oil OTC (Payout: 92%) to continue trading.",
        )


class WorkerAssetRotationTests(unittest.IsolatedAsyncioTestCase):
    async def test_martingale_3_loss_sequence_rotates_asset_and_notifies(self):
        e = Env()
        await e.add_user("u", kinds=("demo",))
        world = e.world("u")
        world.balance = 100.0
        world.results.extend(["loss", "loss", "loss"])
        world.payout = 85
        world.payouts = {
            "EURUSD_otc": 90,
            "GBPUSD_otc": 75,
            "UKBrent_otc": 92,
            "XAUUSD_otc": 90,
        }
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0, symbol_otc="EURUSD_otc"))
        try:
            await e.rt.manager.start("u")
            w = e.rt.manager._workers["u"]
            self.assertTrue(await wait_until(lambda: w.status.value == "running"))
            d = Decision("EURUSD_otc", "CALL", 60, "Uptrend Pullback", {"asset_name": "EUR/USD OTC"})
            await e.rt.manager.submit_signal("u", d)
            # Wait for all 3 trades (1x, 2x, 4x) to settle and rotation to complete
            self.assertTrue(await wait_until(lambda: len(world.placed) == 3 and w.settings.symbol_otc == "UKBrent_otc"))
            self.assertEqual([p[2] for p in world.placed], [1.0, 2.0, 4.0])
            self.assertEqual(w.stakes.step, 0)
            self.assertEqual(w.stakes.asset_losses.get("EURUSD_otc", 0), 0)
            saved = await e.repo.get_settings("u")
            self.assertEqual(saved.symbol_otc, "UKBrent_otc")
            alerts = [text for _, text in e.rt.notifier.sent]
            self.assertTrue(
                any("🔄 Loss limit reached on EUR/USD OTC. Switched automatically to Brent Oil OTC (Payout: 92%)" in a for a in alerts),
                alerts,
            )
        finally:
            await e.rt.manager.stop("u", drain=False)

    async def test_fixed_mode_3_consecutive_losses_rotates_asset_and_resets_counter(self):
        e = Env()
        await e.add_user("u", kinds=("demo",))
        world = e.world("u")
        world.balance = 100.0
        world.results.extend(["loss", "loss", "loss"])
        world.payout = 85
        world.payouts = {
            "EURUSD_otc": 90,
            "XAUUSD_otc": 92,
            "UKBrent_otc": 88,
        }
        await e.repo.save_settings("u", TradingSettings(stake_mode="fixed", stake=2.0, cooldown_seconds=5, symbol_otc="EURUSD_otc"))
        try:
            await e.rt.manager.start("u")
            w = e.rt.manager._workers["u"]
            self.assertTrue(await wait_until(lambda: w.status.value == "running"))
            await e.rt.manager.submit_signal("u", Decision("EURUSD_otc", "CALL", 60, "Uptrend Pullback", {"asset_name": "EUR/USD OTC", "signal_id": "s1"}))
            self.assertTrue(await wait_until(lambda: len(world.placed) == 1 and not w._trackers))
            # After 1 loss, symbol has not switched yet
            self.assertEqual(w.settings.symbol_otc, "EURUSD_otc")
            self.assertEqual(w.stakes.asset_losses.get("EURUSD_otc"), 1)
            # Advance clock past cooldown and send 2nd trade on EURUSD_otc
            e.clock.advance(10)
            await e.rt.manager.submit_signal("u", Decision("EURUSD_otc", "PUT", 60, "Downtrend Pullback", {"asset_name": "EUR/USD OTC", "signal_id": "s2"}))
            self.assertTrue(await wait_until(lambda: len(world.placed) == 2 and not w._trackers))
            self.assertEqual(w.settings.symbol_otc, "EURUSD_otc")
            self.assertEqual(w.stakes.asset_losses.get("EURUSD_otc"), 2)
            # Advance clock past cooldown and send 3rd trade on EURUSD_otc -> triggers rotation
            e.clock.advance(10)
            await e.rt.manager.submit_signal("u", Decision("EURUSD_otc", "CALL", 60, "Uptrend Pullback", {"asset_name": "EUR/USD OTC", "signal_id": "s3"}))
            self.assertTrue(await wait_until(lambda: len(world.placed) == 3 and w.settings.symbol_otc == "XAUUSD_otc"))
            self.assertEqual(w.stakes.asset_losses.get("EURUSD_otc", 0), 0)
            self.assertEqual(w.stakes.asset_losses.get("XAUUSD_otc", 0), 0)
            alerts = [text for _, text in e.rt.notifier.sent]
            self.assertTrue(
                any("🔄 Loss limit reached on EUR/USD OTC. Switched automatically to Gold OTC (Payout: 92%)" in a for a in alerts),
                alerts,
            )
        finally:
            await e.rt.manager.stop("u", drain=False)

    async def test_inactivity_window_resets_after_rotation_and_requires_full_window(self):
        e = Env()
        await e.add_user("u", kinds=("demo",))
        world = e.world("u")
        world.balance = 100.0
        world.payout = 85
        world.payouts = {
            "EURUSD_otc": 90,
            "UKBrent_otc": 92,
            "XAUUSD_otc": 90,
        }
        await e.repo.save_settings("u", TradingSettings(stake_mode="fixed", stake=1.0, symbol_otc="EURUSD_otc"))
        try:
            await e.rt.manager.start("u")
            w = e.rt.manager._workers["u"]
            self.assertTrue(await wait_until(lambda: w.status.value == "running"))

            # Advance clock by 301 seconds without trades -> triggers 5-min inactivity rotation
            e.clock.advance(301)
            self.assertTrue(await wait_until(lambda: w.settings.symbol_otc == "UKBrent_otc"))
            self.assertEqual(w.settings.symbol_otc, "UKBrent_otc")

            # Crucial check: verify that _idle_since was cleanly reset
            self.assertLessEqual(e.clock.monotonic() - w._idle_since, 2.0)

            # Advance clock by only 15 seconds (passing rotation retry timer of 10s)
            e.clock.advance(15)
            # Worker must NOT rotate again to XAUUSD_otc because only 15 seconds elapsed
            self.assertEqual(w.settings.symbol_otc, "UKBrent_otc")

            # Now advance full 301 seconds on the new asset -> only then rotates to XAUUSD_otc
            e.clock.advance(301)
            self.assertTrue(await wait_until(lambda: w.settings.symbol_otc == "XAUUSD_otc"))
            self.assertEqual(w.settings.symbol_otc, "XAUUSD_otc")
        finally:
            await e.rt.manager.stop("u", drain=False)
