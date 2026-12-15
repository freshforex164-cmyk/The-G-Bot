from __future__ import annotations

import asyncio
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

from autotrade.trading.models import Decision, Tick, TradingSettings
from autotrade.trading.strategy import PriceActionExecution
from autotrade.trading.worker import StakeTracker
from data.candles import Candle, CandleBuilder
from market_assets import MarketAsset
from scanner import PairScanState, SignalScanner
from strategy.model import Signal
from strategy.price_action import PriceActionStrategy, Regime, Swing
from subscriber_store import SubscriberStore
from telegram_core import SubscriberFanoutNotifier


class CandleBoundaryAndBleedSyncTests(unittest.TestCase):
    def test_candle_boundaries_align_strictly_to_epoch_floor(self):
        curr_min = int(time.time()) // 60 * 60
        builder = CandleBuilder(period_seconds=60)
        # Ticks at 12:00:15, 12:00:45, 12:00:55
        builder.update({"timestamp": curr_min + 15, "price": 1.1000})
        builder.update({"timestamp": curr_min + 45, "price": 1.1050})
        builder.update({"timestamp": curr_min + 55, "price": 1.0950})
        forming = builder.forming_candle
        self.assertIsNotNone(forming)
        expected_bucket = curr_min
        self.assertEqual(forming.time, expected_bucket)
        self.assertEqual(forming.time % 60, 0)
        self.assertEqual(forming.open, 1.1000)
        self.assertEqual(forming.high, 1.1050)
        self.assertEqual(forming.low, 1.0950)
        self.assertEqual(forming.close, 1.0950)

    def test_switching_symbol_prevents_stale_tick_bleed_into_active_candle(self):
        curr_min = int(time.time()) // 60 * 60
        execution = PriceActionExecution()
        s_eur = TradingSettings(symbol_otc="EURUSD_otc")
        s_brent = TradingSettings(symbol_otc="UKBrent_otc")

        # Ingest ticks for EURUSD_otc
        tick1 = Tick("EURUSD_otc", 1.0850, 1.0, broker_time=curr_min + 10)
        execution.on_tick({"EURUSD_otc": tick1}, s_eur)
        self.assertEqual(execution._symbol, "EURUSD_otc")
        self.assertIsNotNone(execution.candles.forming_candle)
        self.assertEqual(execution.candles.forming_candle.open, 1.0850)

        # Switch to UKBrent_otc: candles and strategy must reset immediately with zero bleed
        tick2 = Tick("UKBrent_otc", 82.50, 2.0, broker_time=curr_min + 20)
        execution.on_tick({"UKBrent_otc": tick2}, s_brent)
        self.assertEqual(execution._symbol, "UKBrent_otc")
        forming = execution.candles.forming_candle
        self.assertIsNotNone(forming)
        # New candle has only UKBrent price, not EURUSD price
        self.assertEqual(forming.open, 82.50)
        self.assertEqual(forming.high, 82.50)
        self.assertEqual(forming.low, 82.50)
        self.assertEqual(forming.close, 82.50)
        self.assertEqual(len(execution.candles.closed), 0)


class PreCloseSignalModeTests(unittest.IsolatedAsyncioTestCase):
    def make_uptrend_history(self, base_time: int) -> list[Candle]:
        candles = []
        price = 1.2000
        for i in range(35):
            o = price
            c = price + 0.0005
            h = c + 0.0002
            l = o - 0.0001
            candles.append(Candle(base_time + i * 60, o, h, l, c))
            price = c
        return candles

    async def test_signal_mode_triggers_at_55s_mark_and_deduplicates_at_60s(self):
        curr_min = 1_795_000_020 // 60 * 60
        base_time = curr_min - 35 * 60
        history = self.make_uptrend_history(base_time)

        strategy = PriceActionStrategy()
        strategy.bootstrap(history)
        strategy._regime_initialized = True
        strategy.regime_name = "UPTREND"
        strategy.current_regime = Regime("UPTREND")
        strategy.phase = "AWAIT_PULLBACK"
        strategy.H = Swing(len(history) - 1, history[-1].time, history[-1].high)

        # Forming candle at 55s: open=1.2200, close=1.2180 (red pullback candle)
        forming_55s = Candle(curr_min, 1.2200, 1.2210, 1.2175, 1.2180)

        with patch("strategy.price_action.classify_regime", return_value=Regime("UPTREND")):
            # 1. Pre-close evaluation produces signal with pre_close=True and candle_time=curr_min
            sig = strategy.on_forming_candle("EURUSD_otc", history, forming_55s, asset_name="EUR/USD OTC")
            self.assertIsNotNone(sig)
            assert sig is not None
            self.assertTrue(sig.pre_close)
            self.assertEqual(sig.candle_time, curr_min)
            self.assertEqual(sig.setup, "UP_PULLBACK_SELL")
            self.assertEqual(sig.direction, "SELL")

            # 2. Duplicate tick at 57s: on_forming_candle returns None because already signaled
            sig_dup = strategy.on_forming_candle("EURUSD_otc", history, forming_55s, asset_name="EUR/USD OTC")
            self.assertIsNone(sig_dup)

            # 3. Candle closes at 60s: pre-close does NOT suppress completed-candle evaluation
            closed_candle = Candle(curr_min, 1.2200, 1.2210, 1.2170, 1.2175)
            closed_history = (*history, closed_candle)
            sig_close = strategy.on_closed_candles("EURUSD_otc", closed_history, asset_name="EUR/USD OTC")
            self.assertIsNotNone(sig_close)
            assert sig_close is not None
            self.assertFalse(sig_close.pre_close)
            self.assertEqual(sig_close.setup, "UP_PULLBACK_SELL")
            self.assertEqual(sig_close.direction, "SELL")

            # 4. Repeated closed-candle processing cannot generate duplicate closed-candle signals
            sig_close_dup = strategy.on_closed_candles("EURUSD_otc", closed_history, asset_name="EUR/USD OTC")
            self.assertIsNone(sig_close_dup)

    async def test_autotrade_ignores_preclose_signal_and_triggers_strictly_at_close(self):
        autotrade_client = MagicMock()
        autotrade_client.submit_signal = AsyncMock(return_value={"accepted": True})
        roster = MagicMock()
        roster.stale = False
        roster.active_ids.return_value = [12345]

        fanout = SubscriberFanoutNotifier(
            client=MagicMock(),
            subscribers=MagicMock(),
            autotrade=autotrade_client,
            roster=roster,
        )

        now = datetime.now(timezone.utc)
        # Pre-close signal: must NOT be dispatched to autotrade
        pre_sig = Signal(
            pair="EURUSD_otc",
            direction="BUY",
            setup="UP_CONTINUATION_BUY",
            price=1.2150,
            time=now + timedelta(seconds=5),
            asset_name="EUR/USD OTC",
            payout=90,
            pre_close=True,
            candle_time=int(now.timestamp()),
        )
        task = fanout.dispatch_autotrade(pre_sig)
        self.assertIsNone(task)
        autotrade_client.submit_signal.assert_not_called()

        # Confirmed closed-candle signal: triggers autotrade immediately
        closed_sig = Signal(
            pair="EURUSD_otc",
            direction="BUY",
            setup="UP_CONTINUATION_BUY",
            price=1.2150,
            time=now,
            asset_name="EUR/USD OTC",
            payout=90,
            pre_close=False,
            candle_time=int(now.timestamp()),
        )
        task = fanout.dispatch_autotrade(closed_sig)
        self.assertIsNotNone(task)
        await task
        autotrade_client.submit_signal.assert_awaited_once()


class AssetSwitchingGenuineConditionsTests(unittest.TestCase):
    def test_martingale_and_fixed_genuine_switch_conditions(self):
        s_fixed = TradingSettings(stake_mode="fixed")
        tracker_fixed = StakeTracker()

        # Fixed mode requires 3 consecutive losses
        self.assertFalse(tracker_fixed.record(s_fixed, "loss", asset="EURUSD_otc"))
        self.assertFalse(tracker_fixed.record(s_fixed, "loss", asset="EURUSD_otc"))
        # 3rd loss triggers rotation
        self.assertTrue(tracker_fixed.record(s_fixed, "loss", asset="EURUSD_otc"))

        s_martingale = TradingSettings(stake_mode="martingale")
        tracker_mg = StakeTracker()

        # Step 0 loss -> step 1, no rotation
        self.assertFalse(tracker_mg.record(s_martingale, "loss", asset="EURUSD_otc"))
        self.assertEqual(tracker_mg.step, 1)

        # Step 1 loss -> step 2, no rotation
        self.assertFalse(tracker_mg.record(s_martingale, "loss", asset="EURUSD_otc"))
        self.assertEqual(tracker_mg.step, 2)

        # Step 2 loss -> full 2-step martingale cycle exhaustion -> triggers rotation
        self.assertTrue(tracker_mg.record(s_martingale, "loss", asset="EURUSD_otc"))
        self.assertEqual(tracker_mg.step, 0)


if __name__ == "__main__":
    unittest.main()
