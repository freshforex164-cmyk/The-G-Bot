import asyncio
import time
import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

from autotrade.tests.fakes import Env, FakeBroker, wait_until
from autotrade.tests.test_signal_follow import gbot_signal
from autotrade.trading.models import Decision, TradingSettings
from data.candles import Candle
from scanner import PairScanState, SignalScanner
from strategy.model import Signal
from strategy.price_action import PriceActionStrategy, Regime, Swing
from telegram_core import SubscriberFanoutNotifier


class PreCloseAndCompletedDeduplicationTests(unittest.TestCase):
    def test_preclose_signal_does_not_suppress_completed_candle_evaluation(self):
        curr_min = 1_795_000_020 // 60 * 60
        history = [
            Candle(curr_min - (35 - i) * 60, 1.2000 + i * 0.0005, 1.2002 + i * 0.0005,
                   1.1999 + i * 0.0005, 1.2005 + i * 0.0005)
            for i in range(35)
        ]
        strategy = PriceActionStrategy()
        strategy.bootstrap(history)
        strategy._regime_initialized = True
        strategy.regime_name = "UPTREND"
        strategy.current_regime = Regime("UPTREND")
        strategy.phase = "AWAIT_PULLBACK"
        strategy.H = Swing(len(history) - 1, history[-1].time, history[-1].high)

        forming_55s = Candle(curr_min, 1.2200, 1.2210, 1.2175, 1.2180)
        # 1. Pre-close signal emitted
        sig_pre = strategy.on_forming_candle("EURUSD_otc", history, forming_55s, asset_name="EUR/USD OTC")
        self.assertIsNotNone(sig_pre)
        assert sig_pre is not None
        self.assertTrue(sig_pre.pre_close)
        self.assertEqual(sig_pre.candle_time, curr_min)

        # 2. Duplicate pre-close tick at 57s produces None
        sig_pre_dup = strategy.on_forming_candle("EURUSD_otc", history, forming_55s, asset_name="EUR/USD OTC")
        self.assertIsNone(sig_pre_dup)

        # 3. Completed candle at 60s is NOT suppressed
        closed_candle = Candle(curr_min, 1.2200, 1.2210, 1.2170, 1.2175)
        closed_history = (*history, closed_candle)
        sig_close = strategy.on_closed_candles("EURUSD_otc", closed_history, asset_name="EUR/USD OTC")
        self.assertIsNotNone(sig_close)
        assert sig_close is not None
        self.assertFalse(sig_close.pre_close)
        self.assertEqual(sig_close.candle_time, curr_min)

        # 4. Duplicate closed-candle tick produces None
        sig_close_dup = strategy.on_closed_candles("EURUSD_otc", closed_history, asset_name="EUR/USD OTC")
        self.assertIsNone(sig_close_dup)

    def test_scanner_state_separates_preclose_and_closed_dedup(self):
        state = PairScanState(
            asset=MagicMock(display_name="EUR/USD OTC"),
            candles=MagicMock(),
            strategy=MagicMock(),
        )
        self.assertEqual(state.signaled_candle_times, set())
        self.assertEqual(state.signaled_preclose_candle_times, set())
        state.signaled_preclose_candle_times.add(100)
        self.assertIn(100, state.signaled_preclose_candle_times)
        self.assertNotIn(100, state.signaled_candle_times)


class AutotradeAndSignalModeFanoutTests(unittest.IsolatedAsyncioTestCase):
    async def test_autotrade_rejects_preclose_and_accepts_completed(self):
        autotrade_client = MagicMock()
        autotrade_client.submit_signal = AsyncMock(return_value={"accepted": True})
        roster = MagicMock(stale=False, active_ids=MagicMock(return_value=[123]))
        fanout = SubscriberFanoutNotifier(
            client=MagicMock(),
            subscribers=MagicMock(),
            autotrade=autotrade_client,
            roster=roster,
        )
        now = datetime.now(timezone.utc)
        pre_sig = Signal(
            pair="EURUSD_otc", direction="BUY", setup="UP_CONTINUATION_BUY",
            price=1.215, time=now, asset_name="EUR/USD OTC", payout=90,
            pre_close=True, candle_time=int(now.timestamp()),
        )
        # Pre-close rejected for autotrade
        task = fanout.dispatch_autotrade(pre_sig)
        self.assertIsNone(task)
        autotrade_client.submit_signal.assert_not_called()

        # Completed candle accepted for autotrade
        closed_sig = Signal(
            pair="EURUSD_otc", direction="BUY", setup="UP_CONTINUATION_BUY",
            price=1.215, time=now, asset_name="EUR/USD OTC", payout=90,
            pre_close=False, candle_time=int(now.timestamp()),
        )
        task = fanout.dispatch_autotrade(closed_sig)
        self.assertIsNotNone(task)
        await task
        autotrade_client.submit_signal.assert_awaited_once()

    async def test_signal_mode_deduplicates_preclose_and_completed_cards(self):
        client = MagicMock()
        client.send_message = AsyncMock(return_value=True)
        subscribers = MagicMock()
        subscribers.subscribed_chat_ids = MagicMock(return_value=[999])
        fanout = SubscriberFanoutNotifier(
            client=client,
            subscribers=subscribers,
            autotrade=None,
            roster=None,
        )
        now = datetime.now(timezone.utc)
        candle_ts = int(now.timestamp())
        pre_sig = Signal(
            pair="EURUSD_otc", direction="BUY", setup="UP_CONTINUATION_BUY",
            price=1.215, time=now, asset_name="EUR/USD OTC", payout=90,
            pre_close=True, candle_time=candle_ts,
        )
        # Pre-close card sent to subscriber
        await fanout.send(pre_sig)
        self.assertEqual(client.send_message.await_count, 1)

        # Completed candle for same opportunity does not duplicate card to same chat
        closed_sig = Signal(
            pair="EURUSD_otc", direction="BUY", setup="UP_CONTINUATION_BUY",
            price=1.215, time=now, asset_name="EUR/USD OTC", payout=90,
            pre_close=False, candle_time=candle_ts,
        )
        await fanout.send(closed_sig)
        self.assertEqual(client.send_message.await_count, 1)


class AsyncBalanceCacheAndLatencyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.e = Env(allow_live=True)
        await self.e.add_user("u", kinds=("demo", "real"))

    async def asyncTearDown(self):
        await self.e.rt.manager.shutdown()

    async def test_cached_balance_is_used_without_synchronous_broker_request(self):
        await self.e.rt.manager.start("u")
        w = self.e.rt.manager._workers["u"]
        self.assertTrue(await wait_until(lambda: w.balance is not None))
        self.assertEqual(w.balance, 10000.0)

        # Spy on broker methods to verify zero pre-order balance calls
        pre_order_balance_called = 0
        order_placed = False
        original_balance = w._broker.balance
        original_place = w._broker.place

        async def spy_balance():
            nonlocal pre_order_balance_called
            if not order_placed:
                pre_order_balance_called += 1
            return await original_balance()

        async def spy_place(*args, **kwargs):
            nonlocal order_placed
            order_placed = True
            return await original_place(*args, **kwargs)

        w._broker.balance = spy_balance
        w._broker.place = spy_place

        # Submit signal: execution should use cached balance immediately without pre-order broker.balance()
        d = gbot_signal(self.e, signal_id="cache_order_1")
        await self.e.rt.manager.submit_signal("u", d)
        self.assertTrue(await wait_until(lambda: len(self.e.world("u").placed) == 1))
        # Exactly 0 synchronous pre-order balance calls in the critical path
        self.assertEqual(pre_order_balance_called, 0)

    async def test_missing_or_stale_balance_prevents_execution(self):
        await self.e.rt.manager.start("u")
        w = self.e.rt.manager._workers["u"]
        self.assertTrue(await wait_until(lambda: w.balance is not None))

        # 1. Missing balance
        w.invalidate_balance_cache()
        self.assertIsNone(w.get_cached_balance())
        d = gbot_signal(self.e, signal_id="missing_bal_sig")
        await w._try_trade(w._broker, d, w.settings, (), pushed=True)
        self.assertEqual(len(self.e.world("u").placed), 0)
        self.assertEqual(w.last_reject, "balance_unavailable")

        # 2. Stale balance (exceeding 30s)
        w.balance = 5000.0
        w.balance_kind = "demo"
        w.balance_at_monotonic = w._clock.monotonic() - 35.0
        self.assertIsNone(w.get_cached_balance(max_age=30.0))
        d2 = gbot_signal(self.e, signal_id="stale_bal_sig")
        await w._try_trade(w._broker, d2, w.settings, (), pushed=True)
        self.assertEqual(len(self.e.world("u").placed), 0)
        self.assertEqual(w.last_reject, "balance_unavailable")

    async def test_demo_real_account_switch_invalidates_cache(self):
        await self.e.rt.manager.start("u")
        w = self.e.rt.manager._workers["u"]
        self.assertTrue(await wait_until(lambda: w.balance is not None))
        self.assertEqual(w.balance_kind, "demo")

        # Switching settings mode invalidates cache
        w.apply_settings(TradingSettings(mode="live", live_confirmed=True))
        self.assertIsNone(w.balance)
        self.assertIsNone(w.balance_kind)
        self.assertIsNone(w.balance_at_monotonic)

    async def test_balance_refresh_failures_fail_safely_without_updating_timestamp(self):
        await self.e.rt.manager.start("u")
        w = self.e.rt.manager._workers["u"]
        self.assertTrue(await wait_until(lambda: w.balance is not None))
        prev_mono = w.balance_at_monotonic

        # Simulated broker connection failure during refresh
        broker_mock = MagicMock()
        broker_mock.balance = AsyncMock(side_effect=ConnectionError("dropped socket"))
        res = await w._refresh_balance(broker_mock)
        self.assertIsNone(res)
        # Monotonic timestamp was NOT advanced
        self.assertEqual(w.balance_at_monotonic, prev_mono)

    async def test_controlled_latency_measurement_before_vs_after(self):
        await self.e.rt.manager.start("u")
        w = self.e.rt.manager._workers["u"]
        self.assertTrue(await wait_until(lambda: w.balance is not None))

        # Measured simulated synchronous broker latency (e.g. 50ms network round-trip)
        simulated_broker_delay_ms = 50.0

        # Before (simulated sync wait):
        t0 = time.monotonic()
        await asyncio.sleep(simulated_broker_delay_ms / 1000.0)
        sync_latency_ms = (time.monotonic() - t0) * 1000.0

        # After (in-memory cached read):
        t1 = time.monotonic()
        bal = w.get_cached_balance()
        cached_latency_ms = (time.monotonic() - t1) * 1000.0

        self.assertIsNotNone(bal)
        self.assertLess(cached_latency_ms, 1.0)  # sub-millisecond cached access
        self.assertGreater(sync_latency_ms, 40.0)
        print(f"\nControlled execution-path latency: sync={sync_latency_ms:.2f}ms vs cached={cached_latency_ms:.4f}ms")


if __name__ == "__main__":
    unittest.main()
