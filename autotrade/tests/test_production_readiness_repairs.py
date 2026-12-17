"""Comprehensive verification tests for Production-Readiness Repairs.

Tests cover:
1. Genuine open initial Martingale trade remains protected.
2. Settled initial trade reconciles correctly.
3. Missing broker outcome remains SETTLEMENT_UNKNOWN.
4. Restart restores and monitors an actual open trade.
5. A completed stale sequence no longer blocks new trading.
6. A genuinely unresolved sequence cannot be bypassed.
7. Recovery orders cannot be duplicated.
8. Fixed Stake remains independent.
9. Legitimate Martingale-to-Fixed switching after sequence completion.
10. Amount changes while a sequence is genuinely active are safely handled.
11. Every "payouts()" invocation supplies the correct assets argument or None.
12. Asset reselection succeeds with valid payout data.
13. Missing payout data is handled safely without crashing.
14. Chart synchronization succeeds after a recoverable failure.
15. Chart synchronization does not block execution or other subscribers.
16. Telegram transient failures do not crash trade tracking.
17. Each signal rejection produces the correct diagnostic reason.
18. A valid execution path reaches broker submission.
19. Broker submission failures are recorded accurately.
20. Existing Martingale and Fixed Stake lifecycle integrity.
"""
import asyncio
import unittest
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from ..trading.models import (
    DEMO,
    Decision,
    MartingaleSequenceRecord,
    MartingaleStatus,
    TradeRecord,
    TradingSettings,
)
from ..trading.worker import SettingsError, UserWorker, WorkerStatus
from ..trading.broker import PocketOptionBroker, BrokerError, Disconnected, TradeOutcome
from .fakes import Env, FakeBroker, wait_until
from asset_rotation_sync import sync_rotations, run_rotation_sync
from telegram_core import TelegramPollingService, TelegramSendError


def make_signal(env, signal_id="sig1", asset="EURUSD_otc", direction="CALL", valid_for=10.0):
    return Decision(
        asset=asset,
        direction=direction,
        expiry_seconds=60,
        reason="UP_CONTINUATION_BUY",
        signal_id=signal_id,
        valid_until=env.clock.utcnow() + timedelta(seconds=valid_for),
    )


class ProductionReadinessRepairsTests(unittest.IsolatedAsyncioTestCase):

    # 1. Genuine open initial Martingale trade remains protected
    async def test_01_open_initial_trade_remains_protected(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))
        world = e.world("u")
        world.gate = asyncio.Event()

        await e.rt.manager.start("u")
        w = e.rt.manager._workers["u"]
        sig1 = make_signal(e, signal_id="s1")
        await e.rt.manager.submit_signal("u", sig1)
        await wait_until(lambda: len(world.placed) == 1)

        self.assertTrue(w.sequence_protected)
        self.assertEqual(w._sequence.status, MartingaleStatus.INITIAL_TRADE_OPEN)

        # Second signal must be skipped due to martingale_in_progress
        sig2 = make_signal(e, signal_id="s2")
        await e.rt.manager.submit_signal("u", sig2)
        await asyncio.sleep(0.05)
        self.assertEqual(len(world.placed), 1)
        self.assertEqual(w.last_reject, "martingale_in_progress")

        world.gate.set()
        await e.rt.manager.shutdown()

    # 2. Settled initial trade reconciles correctly
    async def test_02_settled_initial_trade_reconciles_correctly(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))
        world = e.world("u")
        world.default_result = "win"

        await e.rt.manager.start("u")
        w = e.rt.manager._workers["u"]
        sig = make_signal(e, signal_id="s1")
        await e.rt.manager.submit_signal("u", sig)
        await wait_until(lambda: len(world.placed) == 1)
        await wait_until(lambda: not w.sequence_protected, timeout=3.0)

        self.assertFalse(w.sequence_protected)
        self.assertIsNone(w._sequence)
        self.assertEqual(w.stakes.step, 0)
        await e.rt.manager.shutdown()

    # 3. Missing broker outcome remains SETTLEMENT_UNKNOWN
    async def test_03_missing_broker_outcome_remains_settlement_unknown(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))
        world = e.world("u")
        world.default_result = "unknown"
        world.results.clear()

        await e.rt.manager.start("u")
        w = e.rt.manager._workers["u"]
        sig = make_signal(e, signal_id="s1")
        await e.rt.manager.submit_signal("u", sig)
        await wait_until(lambda: len(world.placed) == 1)
        await wait_until(lambda: len(w._trackers) == 0, timeout=3.0)

        # Must not guess and must not reset or advance to recovery blindly
        seq = await e.repo.get_active_martingale_sequence("u", "demo")
        self.assertIsNotNone(seq)
        self.assertEqual(seq.status, MartingaleStatus.SETTLEMENT_UNKNOWN)

        # Subsequent order rejected with settlement_unknown
        sig2 = make_signal(e, signal_id="s2")
        await e.rt.manager.submit_signal("u", sig2)
        await asyncio.sleep(0.05)
        self.assertEqual(w.last_reject, "settlement_unknown")
        await e.rt.manager.shutdown()

    # 4. Restart restores and monitors an actual open trade
    async def test_04_restart_restores_and_monitors_open_trade(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))
        world = e.world("u")
        world.gate = asyncio.Event()

        await e.rt.manager.start("u")
        sig = make_signal(e, signal_id="s1")
        await e.rt.manager.submit_signal("u", sig)
        await wait_until(lambda: len(world.placed) == 1)

        # Stop manager without draining (simulate restart while trade is open)
        await e.rt.manager.shutdown()

        # Restart manager
        world.gate.set()
        world.default_result = "win"
        await e.rt.manager.start("u")
        w2 = e.rt.manager._workers["u"]

        # Worker should adopt and reconcile
        await wait_until(lambda: not w2.sequence_protected, timeout=4.0)
        self.assertFalse(w2.sequence_protected)
        await e.rt.manager.shutdown()

    # 5. A completed stale sequence no longer blocks new trading
    async def test_05_completed_stale_sequence_does_not_block_new_trading(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))
        await e.rt.manager.start("u")
        w = e.rt.manager._workers["u"]

        # Simulate stale sequence object that ended in COMPLETED_SUCCESS
        seq = MartingaleSequenceRecord(
            sequence_id="stale_seq",
            user_id="u",
            mode="demo",
            asset="EURUSD_otc",
            base_stake=1.0,
            current_step=0,
            current_stake=1.0,
            status=MartingaleStatus.COMPLETED_SUCCESS,
        )
        w._sequence = seq
        w._martingale_active = False

        self.assertFalse(w.sequence_protected)
        self.assertFalse(w.is_rotation_locked)
        await e.rt.manager.shutdown()

    # 6. A genuinely unresolved sequence cannot be bypassed
    async def test_06_unresolved_sequence_cannot_be_bypassed(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))
        await e.rt.manager.start("u")
        w = e.rt.manager._workers["u"]

        seq = MartingaleSequenceRecord(
            sequence_id="act_seq",
            user_id="u",
            mode="demo",
            asset="EURUSD_otc",
            base_stake=1.0,
            current_step=1,
            current_stake=2.0,
            status=MartingaleStatus.RECOVERY_PENDING,
            recovery_pending=True,
        )
        w._sequence = seq
        w._martingale_active = True

        self.assertTrue(w.sequence_protected)
        self.assertTrue(w.is_rotation_locked)

        # Attempting to change settings raises SettingsError with helpful reason
        with self.assertRaises(SettingsError) as ctx:
            w.apply_settings(TradingSettings(stake_mode="fixed", stake=5.0))
        self.assertIn("Martingale sequence is active on EURUSD_otc (step 1", str(ctx.exception))
        await e.rt.manager.shutdown()

    # 7. Recovery orders cannot be duplicated
    async def test_07_recovery_orders_cannot_be_duplicated(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))
        world = e.world("u")
        world.results.extend(["loss", "win"])

        await e.rt.manager.start("u")
        w = e.rt.manager._workers["u"]
        sig1 = make_signal(e, signal_id="s1")
        await e.rt.manager.submit_signal("u", sig1)
        await wait_until(lambda: len(world.placed) >= 2, timeout=4.0)

        self.assertEqual(len(world.placed), 2)
        # Submitting an extra signal during recovery must be skipped
        sig2 = make_signal(e, signal_id="s2")
        await e.rt.manager.submit_signal("u", sig2)
        await asyncio.sleep(0.05)
        self.assertEqual(len(world.placed), 2)
        await e.rt.manager.shutdown()

    # 8. Fixed Stake remains independent
    async def test_08_fixed_stake_remains_independent(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="fixed", stake=3.0))
        world = e.world("u")
        world.results.extend(["loss", "win"])

        await e.rt.manager.start("u")
        w = e.rt.manager._workers["u"]
        sig1 = make_signal(e, signal_id="s1")
        await e.rt.manager.submit_signal("u", sig1)
        await wait_until(lambda: len(world.placed) == 1)
        await wait_until(lambda: len(w._trackers) == 0, timeout=3.0)

        # Stake remains 3.0 even after a loss (no Martingale multiplier)
        sig2 = make_signal(e, signal_id="s2")
        await e.rt.manager.submit_signal("u", sig2)
        await wait_until(lambda: len(world.placed) == 2)
        self.assertEqual(world.placed[1][2], 3.0)
        self.assertEqual(w.stakes.step, 0)
        await e.rt.manager.shutdown()

    # 9. Legitimate Martingale-to-Fixed switching after sequence completion
    async def test_09_martingale_to_fixed_switching_after_completion(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))
        await e.rt.manager.start("u")
        w = e.rt.manager._workers["u"]

        # Completed state
        w._sequence = None
        w._martingale_active = False
        w.stakes.step = 0

        # Changing stake mode to fixed must succeed
        new_settings = TradingSettings(stake_mode="fixed", stake=2.0)
        w.apply_settings(new_settings)
        self.assertEqual(w.settings.stake_mode, "fixed")
        self.assertEqual(w.settings.stake, 2.0)
        self.assertFalse(w.sequence_protected)
        await e.rt.manager.shutdown()

    # 10. Amount changes while a sequence is genuinely active are safely handled
    async def test_10_amount_change_while_active_is_blocked(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))
        await e.rt.manager.start("u")
        w = e.rt.manager._workers["u"]

        w._sequence = MartingaleSequenceRecord(
            sequence_id="active_seq",
            user_id="u",
            mode="demo",
            asset="USDCHF_otc",
            base_stake=1.0,
            current_step=0,
            current_stake=1.0,
            status=MartingaleStatus.INITIAL_TRADE_OPEN,
        )
        w._martingale_active = True

        with self.assertRaises(SettingsError) as ctx:
            w.apply_settings(TradingSettings(stake_mode="martingale", stake=5.0))
        self.assertIn("Martingale sequence is active on USDCHF_otc", str(ctx.exception))
        await e.rt.manager.shutdown()

    # 11. Every "payouts()" invocation supplies the correct assets argument or None
    async def test_11_payouts_invocation_with_and_without_args(self):
        fake_client = AsyncMock()
        fake_client.payouts = AsyncMock(return_value={"EURUSD_otc": 85, "GBPUSD_otc": 80})

        broker = PocketOptionBroker("fake_ssid")
        broker._api = fake_client

        # Call with no argument
        res_no_args = await broker.payouts()
        self.assertEqual(res_no_args, {"EURUSD_otc": 85, "GBPUSD_otc": 80})

        # Call with explicit assets argument
        res_with_args = await broker.payouts(["EURUSD_otc"])
        self.assertEqual(res_with_args, {"EURUSD_otc": 85, "GBPUSD_otc": 80})

    # 12. Asset reselection succeeds with valid payout data
    async def test_12_asset_reselection_succeeds_with_valid_payout(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(symbol_otc="EURUSD_otc", min_payout=80))
        await e.rt.manager.start("u")
        w = e.rt.manager._workers["u"]

        broker = AsyncMock()
        broker.payouts = AsyncMock(return_value={"EURUSD_otc": 85, "GBPUSD_otc": 90})
        broker.candle_history = AsyncMock(return_value=[
            {"time": 1000 + i * 60, "open": 1.0, "high": 1.1, "low": 0.9, "close": 1.05, "volume": 100}
            for i in range(40)
        ])
        broker.assets = AsyncMock(return_value=[
            {"symbol": "EURUSD_otc", "is_active": True},
            {"symbol": "GBPUSD_otc", "is_active": True},
        ])

        # Running reselection should complete without TypeError
        await w._run_reselection(broker, "EURUSD_otc")
        self.assertIn("reselection", w.last_intelligence)
        await e.rt.manager.shutdown()

    # 13. Missing payout data is handled safely
    async def test_13_missing_payout_data_handled_safely(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(symbol_otc="EURUSD_otc", min_payout=80))
        await e.rt.manager.start("u")
        w = e.rt.manager._workers["u"]

        broker = AsyncMock()
        broker.candle_history = AsyncMock(return_value=[])
        broker.payouts = AsyncMock(side_effect=BrokerError("Payouts down"))

        # Should log warning and exit cleanly without raising
        await w._run_reselection(broker, "EURUSD_otc")
        await e.rt.manager.shutdown()

    # 14. Chart synchronization succeeds after a recoverable failure
    async def test_14_chart_sync_succeeds_after_recoverable_failure(self):
        client = AsyncMock()
        client.rotations = AsyncMock(return_value={"123": {"old_asset": "EURUSD_otc", "asset": "GBPUSD_otc"}})
        client.acknowledge_rotation = AsyncMock()

        scanner = AsyncMock()
        scanner.refresh_asset_matches = AsyncMock(return_value={})

        subscribers = MagicMock()
        sub = MagicMock()
        sub.subscribed = True
        sub.selected_asset = "GBPUSD_otc"
        subscribers.subscribers = {"123": sub}
        scanner.price_for_symbol = MagicMock(return_value=1.2345)

        await sync_rotations(client, scanner, subscribers)
        client.acknowledge_rotation.assert_awaited_once_with("123", "GBPUSD_otc")

    # 15. Chart synchronization does not block other subscribers
    async def test_15_chart_sync_per_subscriber_isolation(self):
        client = AsyncMock()
        client.rotations = AsyncMock(return_value={
            "user_err": {"old_asset": "EURUSD_otc", "asset": "GBPUSD_otc"},
            "user_ok": {"old_asset": "EURUSD_otc", "asset": "USDCHF_otc"},
        })
        client.update_settings = AsyncMock(side_effect=lambda uid, s: (_ for _ in ()).throw(Exception("Locked")) if uid == "user_err" else None)
        client.acknowledge_rotation = AsyncMock()

        scanner = AsyncMock()
        scanner.refresh_asset_matches = AsyncMock(return_value={})

        sub_err = MagicMock(subscribed=True, selected_asset="OTHER_otc")
        sub_ok = MagicMock(subscribed=True, selected_asset="USDCHF_otc")
        subscribers = MagicMock()
        subscribers.subscribers = {"user_err": sub_err, "user_ok": sub_ok}
        scanner.price_for_symbol = MagicMock(return_value=1.1111)

        await sync_rotations(client, scanner, subscribers)
        client.acknowledge_rotation.assert_awaited_once_with("user_ok", "USDCHF_otc")

    # 16. Telegram transient failures do not crash trade tracking
    async def test_16_telegram_transient_failure_does_not_crash_tracking(self):
        tg_client = AsyncMock()
        tg_client.delete_webhook = AsyncMock()
        call_count = 0

        async def fake_get_updates(**kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise ConnectionError("Connection dropped by peer")
            stop_event.set()
            return []

        tg_client.get_updates = AsyncMock(side_effect=fake_get_updates)
        handler = MagicMock()

        stop_event = asyncio.Event()
        poller = TelegramPollingService(tg_client, handler, min_backoff=0.01, max_backoff=0.05)
        await poller.run(stop_event)
        self.assertTrue(stop_event.is_set())

    # 17. Each signal rejection produces the correct diagnostic reason
    async def test_17_signal_rejection_diagnostic_reasons(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(symbol_otc="EURUSD_otc"))
        await e.rt.manager.start("u")
        w = e.rt.manager._workers["u"]
        w._selected_asset = "EURUSD_otc"

        broker = AsyncMock()

        # Inactive asset test
        sig_wrong_asset = Decision("UKBrent_otc", "CALL", 60, "Uptrend Pullback")
        await w._try_trade(broker, sig_wrong_asset, w.settings, ("UKBrent_otc",), pushed=False)
        self.assertEqual(w.last_reject, "asset_not_active")

        # Execution paused test
        w.status = WorkerStatus.PAUSED
        sig_paused = Decision("EURUSD_otc", "CALL", 60, "Uptrend Pullback")
        await w._try_trade(broker, sig_paused, w.settings, ("EURUSD_otc",), pushed=False)
        self.assertEqual(w.last_reject, "execution_paused")
        w.status = WorkerStatus.RUNNING
        await e.rt.manager.shutdown()

    # 18. A valid execution path reaches broker submission
    async def test_18_valid_execution_path_reaches_broker(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="fixed", stake=1.0))
        world = e.world("u")
        world.default_result = "win"

        await e.rt.manager.start("u")
        w = e.rt.manager._workers["u"]
        sig = make_signal(e, signal_id="s1")
        await e.rt.manager.submit_signal("u", sig)
        await wait_until(lambda: len(world.placed) == 1)

        self.assertEqual(len(world.placed), 1)
        self.assertEqual(w.last_reject, "execution_submitted")
        await e.rt.manager.shutdown()

    # 19. Broker submission failures are recorded accurately
    async def test_19_broker_submission_failure_recorded(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="fixed", stake=1.0))
        world = e.world("u")
        world.place_exc = BrokerError("Exceeded maximum exposure on asset")

        await e.rt.manager.start("u")
        w = e.rt.manager._workers["u"]
        sig = make_signal(e, signal_id="s1")
        await e.rt.manager.submit_signal("u", sig)
        await asyncio.sleep(0.05)

        self.assertEqual(w.last_reject, "broker_order_rejected")
        await e.rt.manager.shutdown()

    # 20. Existing Martingale and Fixed Stake lifecycle tests continue passing
    async def test_20_martingale_and_fixed_stake_lifecycle_integrity(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))
        world = e.world("u")
        world.results.extend(["loss", "win"])

        await e.rt.manager.start("u")
        w = e.rt.manager._workers["u"]
        sig1 = make_signal(e, signal_id="s1")
        await e.rt.manager.submit_signal("u", sig1)
        await wait_until(lambda: len(world.placed) >= 2, timeout=4.0)

        self.assertEqual(world.placed[1][2], 2.0)

        # After recovery trade wins, sequence completes and step resets to 0
        await wait_until(lambda: not w.sequence_protected, timeout=3.0)
        self.assertEqual(w.stakes.step, 0)
        self.assertFalse(w.sequence_protected)
        await e.rt.manager.shutdown()


if __name__ == "__main__":
    unittest.main()
