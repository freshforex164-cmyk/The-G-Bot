"""Tests for Stage 2: Intelligent Asset Inactivity, Suitability Evaluation, and Rotation Protection."""
import asyncio
import math
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from data.asset_selector import AssetScore, score_candles
from data.candles import Candle
from strategy.price_action import average_true_range, classify_regime
from strategy.settings import STRATEGY_SETTINGS

from ..notify import asset_switched_text
from ..trading.models import Decision, MartingaleSequenceRecord, MartingaleStatus, TradingSettings
from ..trading.reselection import SCORE_HYSTERESIS, evaluate_assets
from ..trading.rotation import scan_and_select_best_asset, select_open_asset
from ..trading.router import select_next_asset
from ..trading.worker import (
    INACTIVITY_SECONDS,
    ROTATION_COOLDOWN_SECONDS,
    ROTATION_NOTIFICATION_THROTTLE_SECONDS,
    StakeTracker,
    UserWorker,
)
from .fakes import Env, FakeBroker, wait_until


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


def generate_choppy_candles(start_time: int, count: int = 45) -> list[Candle]:
    candles = []
    base = 1.1000
    for i in range(count):
        t = start_time + i * 60
        flip = 0.0002 if i % 2 == 0 else -0.0002
        o = base + flip
        c = base - flip
        h = max(o, c) + 0.0010
        l = min(o, c) - 0.0010
        candles.append(make_candle(t, o, h, l, c))
    return candles


class IntelligentInactivityAndRotationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = 1000000.0
        self.start = int(self.now) - 45 * 60

    # 1. Healthy asset remains selected after five minutes without a signal
    async def test_1_healthy_asset_remains_selected_after_five_minutes_without_signal(self):
        good_candles = generate_candles(self.start, count=45)
        mock_broker = MagicMock()
        mock_broker.payout = AsyncMock(return_value=90)
        mock_broker.payouts = AsyncMock(return_value={"EURUSD_otc": 90, "GBPUSD_otc": 88})
        mock_broker.rotation_market = AsyncMock(return_value=(
            [{"symbol": "EURUSD_otc", "is_active": True}, {"symbol": "GBPUSD_otc", "is_active": True}],
            {"EURUSD_otc": 90, "GBPUSD_otc": 88}
        ))
        mock_broker.candle_history = AsyncMock(return_value=good_candles)

        rows, payouts = await mock_broker.rotation_market()
        picked = await scan_and_select_best_asset(
            mock_broker, rows, payouts, old="EURUSD_otc", minimum=80,
            cooling=frozenset(), allow_payout_fallback=True, allow_current=True
        )
        self.assertIsNotNone(picked)
        self.assertEqual(picked[0], "EURUSD_otc")
        self.assertGreaterEqual(picked[1], 80)
        self.assertGreaterEqual(picked[2], 45)

    # 2. Suitable payout and market structure prevent unnecessary rotation
    async def test_2_suitable_payout_and_market_structure_prevent_unnecessary_rotation(self):
        good_candles = generate_candles(self.start, count=45)
        mock_broker = MagicMock()
        mock_broker.candle_history = AsyncMock(return_value=good_candles)
        rows = [{"symbol": "EURUSD_otc", "is_active": True}, {"symbol": "USDJPY_otc", "is_active": True}]
        payouts = {"EURUSD_otc": 85, "USDJPY_otc": 82}

        picked = await scan_and_select_best_asset(
            mock_broker, rows, payouts, old="EURUSD_otc", minimum=80,
            cooling=frozenset(), allow_payout_fallback=True, allow_current=True
        )
        self.assertEqual(picked[0], "EURUSD_otc")

    # 3. Genuinely unsuitable asset can be replaced
    async def test_3_genuinely_unsuitable_asset_can_be_replaced(self):
        choppy_candles = generate_choppy_candles(self.start, count=45)
        good_candles = generate_candles(self.start, count=45)

        async def history_fn(sym, tf, period):
            return choppy_candles if sym == "EURUSD_otc" else good_candles

        mock_broker = MagicMock()
        mock_broker.candle_history = AsyncMock(side_effect=history_fn)
        rows = [{"symbol": "EURUSD_otc", "is_active": True}, {"symbol": "XAUUSD_otc", "is_active": True}]
        payouts = {"EURUSD_otc": 85, "XAUUSD_otc": 92}

        picked = await scan_and_select_best_asset(
            mock_broker, rows, payouts, old="EURUSD_otc", minimum=80,
            cooling=frozenset(), allow_payout_fallback=True, allow_current=True
        )
        self.assertIsNotNone(picked)
        self.assertEqual(picked[0], "XAUUSD_otc")

    # 4. A better-qualified asset can be selected when appropriate
    async def test_4_better_qualified_asset_can_be_selected_when_appropriate(self):
        weak_candles = generate_candles(self.start, count=45, trend=0.0001)
        strong_candles = generate_candles(self.start, count=45, trend=0.0010)

        async def history_fn(sym, tf, period):
            return weak_candles if sym == "EURUSD_otc" else strong_candles

        mock_broker = MagicMock()
        mock_broker.candle_history = AsyncMock(side_effect=history_fn)
        rows = [{"symbol": "EURUSD_otc", "is_active": True}, {"symbol": "XAUUSD_otc", "is_active": True}]
        payouts = {"EURUSD_otc": 80, "XAUUSD_otc": 92}

        picked = await scan_and_select_best_asset(
            mock_broker, rows, payouts, old="EURUSD_otc", minimum=80,
            cooling=frozenset(), allow_payout_fallback=True, allow_current=True
        )
        self.assertIsNotNone(picked)
        self.assertEqual(picked[0], "XAUUSD_otc")

    # 5. Insignificant scoring differences do not trigger rotation
    async def test_5_insignificant_scoring_differences_do_not_trigger_rotation(self):
        candles = generate_candles(self.start, count=45)
        mock_broker = MagicMock()
        mock_broker.candle_history = AsyncMock(return_value=candles)
        rows = [{"symbol": "EURUSD_otc", "is_active": True}, {"symbol": "GBPUSD_otc", "is_active": True}]
        payouts = {"EURUSD_otc": 88, "GBPUSD_otc": 89}

        picked = await scan_and_select_best_asset(
            mock_broker, rows, payouts, old="EURUSD_otc", minimum=80,
            cooling=frozenset(), allow_payout_fallback=True, allow_current=True
        )
        self.assertEqual(picked[0], "EURUSD_otc")

    # 6. Open trades prevent asset switching
    async def test_6_open_trades_prevent_asset_switching(self):
        e = Env()
        await e.add_user("u", kinds=("demo",))
        await e.repo.save_settings("u", TradingSettings(symbol_otc="EURUSD_otc"))
        await e.rt.manager.start("u")
        w = e.rt.manager._workers["u"]
        try:
            w._trackers["dummy_ref"] = MagicMock()
            self.assertTrue(w.is_rotation_locked)

            mock_broker = MagicMock()
            res = await w._rotate_asset(mock_broker, "EURUSD_otc", "EUR/USD OTC")
            self.assertIsNone(res)
        finally:
            await e.rt.manager.stop("u", drain=False)

    # 7. Active Martingale sequence prevents asset switching
    async def test_7_active_martingale_sequence_prevents_asset_switching(self):
        e = Env()
        await e.add_user("u", kinds=("demo",))
        await e.repo.save_settings("u", TradingSettings(symbol_otc="EURUSD_otc"))
        await e.rt.manager.start("u")
        w = e.rt.manager._workers["u"]
        try:
            w._martingale_active = True
            w.stakes.step = 1
            self.assertTrue(w.sequence_protected)
            self.assertTrue(w.is_rotation_locked)

            mock_broker = MagicMock()
            res = await w._rotate_asset(mock_broker, "EURUSD_otc", "EUR/USD OTC")
            self.assertIsNone(res)
        finally:
            await e.rt.manager.stop("u", drain=False)

    # 8. Pending recovery prevents asset switching
    async def test_8_pending_recovery_prevents_asset_switching(self):
        e = Env()
        await e.add_user("u", kinds=("demo",))
        await e.repo.save_settings("u", TradingSettings(symbol_otc="EURUSD_otc"))
        await e.rt.manager.start("u")
        w = e.rt.manager._workers["u"]
        try:
            d = Decision("EURUSD_otc", "CALL", 60, "Uptrend Pullback", {})
            w._recovery_pending = (d, {"stake_step": 1})
            self.assertTrue(w.sequence_protected)
            self.assertTrue(w.is_rotation_locked)

            mock_broker = MagicMock()
            res = await w._rotate_asset(mock_broker, "EURUSD_otc", "EUR/USD OTC")
            self.assertIsNone(res)
        finally:
            await e.rt.manager.stop("u", drain=False)

    # 9. Unknown settlement prevents asset switching
    async def test_9_unknown_settlement_prevents_asset_switching(self):
        e = Env()
        await e.add_user("u", kinds=("demo",))
        await e.repo.save_settings("u", TradingSettings(symbol_otc="EURUSD_otc"))
        await e.rt.manager.start("u")
        w = e.rt.manager._workers["u"]
        try:
            w._sequence = MartingaleSequenceRecord(
                sequence_id="seq-1",
                user_id="u",
                mode="demo",
                asset="EURUSD_otc",
                direction="CALL",
                base_stake=1.0,
                current_step=1,
                current_stake=2.0,
                status=MartingaleStatus.SETTLEMENT_UNKNOWN,
            )
            self.assertTrue(w.is_rotation_locked)

            mock_broker = MagicMock()
            res = await w._rotate_asset(mock_broker, "EURUSD_otc", "EUR/USD OTC")
            self.assertIsNone(res)
        finally:
            await e.rt.manager.stop("u", drain=False)

    # 10. Asset lock is retained until sequence completion
    async def test_10_asset_lock_is_retained_until_sequence_completion(self):
        e = Env()
        await e.add_user("u", kinds=("demo",))
        await e.repo.save_settings("u", TradingSettings(symbol_otc="EURUSD_otc"))
        await e.rt.manager.start("u")
        w = e.rt.manager._workers["u"]
        try:
            seq = MartingaleSequenceRecord(
                sequence_id="seq-2",
                user_id="u",
                mode="demo",
                asset="EURUSD_otc",
                direction="PUT",
                base_stake=1.0,
                current_step=1,
                current_stake=2.0,
                status=MartingaleStatus.RECOVERY_TRADE_OPEN,
            )
            w._sequence = seq
            self.assertTrue(w.is_rotation_locked)

            # Sequence completes with success
            seq.status = MartingaleStatus.COMPLETED_SUCCESS
            w._sequence = None
            w._martingale_active = False
            w.stakes.step = 0
            self.assertFalse(w.is_rotation_locked)
        finally:
            await e.rt.manager.stop("u", drain=False)

    # 11. Repeated unchanged conditions do not produce notification spam
    async def test_11_repeated_unchanged_conditions_do_not_produce_notification_spam(self):
        e = Env()
        await e.add_user("u", kinds=("demo",))
        await e.repo.save_settings("u", TradingSettings(symbol_otc="EURUSD_otc"))
        await e.rt.manager.start("u")
        w = e.rt.manager._workers["u"]
        try:
            text = asset_switched_text(old_asset="EUR/USD OTC", new_asset="Brent Oil OTC", payout=92)

            # First alert sent
            sent1 = w._alert_rotation(text, asset="UKBrent_otc", reason="idle")
            self.assertTrue(sent1)
            self.assertEqual(len(e.alerts.sent), 1)

            # 10 minutes later, same asset and reason -> suppressed
            e.clock.advance(600)
            sent2 = w._alert_rotation(text, asset="UKBrent_otc", reason="idle")
            self.assertFalse(sent2)
            self.assertEqual(len(e.alerts.sent), 1)

            # 31 minutes after initial alert -> allowed
            e.clock.advance(1201)
            sent3 = w._alert_rotation(text, asset="UKBrent_otc", reason="idle")
            self.assertTrue(sent3)
            self.assertEqual(len(e.alerts.sent), 2)
        finally:
            await e.rt.manager.stop("u", drain=False)

    # 12. A meaningful new condition can generate a new notification
    async def test_12_meaningful_new_condition_generates_new_notification(self):
        e = Env()
        await e.add_user("u", kinds=("demo",))
        await e.repo.save_settings("u", TradingSettings(symbol_otc="EURUSD_otc"))
        await e.rt.manager.start("u")
        w = e.rt.manager._workers["u"]
        try:
            text1 = asset_switched_text(old_asset="EUR/USD OTC", new_asset="Brent Oil OTC", payout=92)
            text2 = asset_switched_text(old_asset="Brent Oil OTC", new_asset="Gold OTC", payout=92)

            # Initial alert for UKBrent_otc
            sent1 = w._alert_rotation(text1, asset="UKBrent_otc", reason="idle")
            self.assertTrue(sent1)

            # 1 minute later, a switch to Gold OTC (different asset) is allowed immediately
            e.clock.advance(60)
            sent2 = w._alert_rotation(text2, asset="XAUUSD_otc", reason="idle")
            self.assertTrue(sent2)

            # 1 minute later, a switch with reason "loss" (different reason) is allowed immediately
            e.clock.advance(60)
            sent3 = w._alert_rotation(text2, asset="XAUUSD_otc", reason="loss")
            self.assertTrue(sent3)
            self.assertEqual(len(e.alerts.sent), 3)
        finally:
            await e.rt.manager.stop("u", drain=False)

    # 13. Fixed Stake behaviour remains intact
    def test_13_fixed_stake_behaviour_remains_intact(self):
        s = TradingSettings(stake_mode="fixed", stake=2.0)
        t = StakeTracker()
        self.assertFalse(t.record(s, "loss", asset="EURUSD_otc"))
        self.assertEqual(t.asset_losses["EURUSD_otc"], 1)
        self.assertFalse(t.record(s, "win", asset="EURUSD_otc"))
        self.assertEqual(t.asset_losses["EURUSD_otc"], 0)
        # 3 consecutive losses on the asset trigger rotation
        self.assertFalse(t.record(s, "loss", asset="EURUSD_otc"))
        self.assertFalse(t.record(s, "loss", asset="EURUSD_otc"))
        self.assertTrue(t.record(s, "loss", asset="EURUSD_otc"))

    # 14. Existing asset-selection tests remain valid
    def test_14_existing_asset_selection_tests_remain_valid(self):
        payouts = {
            "EURUSD_otc": 92,
            "GBPUSD_otc": 75,
            "USDJPY_otc": 88,
            "XAUUSD_otc": 92,
            "UKBrent_otc": 92,
        }
        picked = select_next_asset(payouts, exclude="EURUSD_otc", min_payout=80)
        self.assertEqual(picked, ("UKBrent_otc", 92))

    # 15. Existing price-action strategy behaviour remains unchanged
    def test_15_existing_price_action_strategy_behaviour_remains_unchanged(self):
        candles = generate_candles(self.start, count=45, trend=0.0005)
        atr = average_true_range(candles[-STRATEGY_SETTINGS.regime_lookback:], STRATEGY_SETTINGS.atr_period)
        self.assertIsNotNone(atr)
        self.assertGreater(atr, 0.0)

        regime = classify_regime(candles)
        self.assertEqual(regime.name, "UPTREND")

    # 16. Integration: Worker session retains healthy asset without alert
    async def test_16_worker_session_retains_healthy_asset_without_alert(self):
        e = Env()
        await e.add_user("u", kinds=("demo",))
        world = e.world("u")
        world.balance = 100.0
        world.payout = 90
        world.payouts = {
            "EURUSD_otc": 90,
            "UKBrent_otc": 92,
        }
        good_candles = generate_candles(self.start, count=45)
        world.candles = {"EURUSD_otc": good_candles, "UKBrent_otc": good_candles}

        async def candle_history(sym, tf, lookback):
            return world.candles.get(sym, [])

        await e.repo.save_settings("u", TradingSettings(symbol_otc="EURUSD_otc"))

        try:
            await e.rt.manager.start("u")
            w = e.rt.manager._workers["u"]
            self.assertTrue(await wait_until(lambda: w.status.value == "running"))
            w._broker.candle_history = candle_history

            # Advance clock past 300s inactivity threshold
            e.clock.advance(305)
            if w._wake:
                w._wake.set()
            self.assertTrue(await wait_until(lambda: e.clock.monotonic() - w._idle_since <= 2.0))

            # Asset must NOT have rotated to UKBrent_otc because EURUSD_otc was healthy
            self.assertEqual(w.settings.symbol_otc, "EURUSD_otc")
            # No rotation alerts sent
            rotation_alerts = [msg for _, msg in e.alerts.sent if "Switched automatically" in msg or "Asset Rotated" in msg]
            self.assertEqual(rotation_alerts, [])
        finally:
            await e.rt.manager.stop("u", drain=False)
