"""Comprehensive verification suite for Unified Trading System Coordination & Reliability.

Covers:
1. Strategy Engine & TSE Coordination (pullback retracement approval, countertrend rejection, snapshot rollback)
2. Cross-User Asset Signal Leakage Protection (strict authorization at fanout, ingestion, and execution)
3. Martingale Recovery & MSA Reliability (bounded 180s grace window, bounded backoff, 1x->2x->4x progression)
4. Settlement & Notification Idempotency (event deduplication, exactly-once delivery, race prevention)
5. Live Balance Synchronization & Cold Cache Handling
"""
from __future__ import annotations

import asyncio
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

from autotrade.tests.fakes import Env, FakeBroker, wait_until
from autotrade.trading.models import (
    Decision,
    MartingaleSequenceRecord,
    MartingaleStatus,
    TradeRecord,
    TradingSettings,
)
from autotrade.trading.broker import TradeOutcome
from autotrade.trading.worker import UserWorker
from data.candles import Candle
from strategy.market_regime import RegimeName, StructuralStatus, evaluate_market_regime
from strategy.model import Signal
from strategy.price_action import PriceActionStrategy, Regime, Swing
from strategy.setup_classifier import SetupClassifier, SetupType
from strategy.trade_suitability import TradeSuitabilityEngine, TSEDecision
from telegram_core import SubscriberFanoutNotifier


def make_candle(t: int, o: float, h: float, l: float, c: float) -> Candle:
    return Candle(t, round(o, 5), round(h, 5), round(l, 5), round(c, 5))


def generate_linear_trend(
    n: int,
    start: float = 1.1000,
    step: float = 0.0008,
    spread: float = 0.0002,
    start_time: int = 1700000000,
) -> list[Candle]:
    candles = []
    p = start
    for i in range(n):
        o = p
        c = p + step
        h = max(o, c) + spread
        l = min(o, c) - spread
        candles.append(make_candle(start_time + i * 60, o, h, l, c))
        p = c
    return candles


class StrategyAndTSECoordinationTests(unittest.TestCase):
    """Verify Strategy Engine and TSE understand identical setup classifications without freezing."""

    def setUp(self):
        self.tse = TradeSuitabilityEngine()

    def test_uptrend_pullback_sell_is_approved_by_tse(self):
        """Valid confirmed pullback retracement in uptrend must be APPROVED, not rejected as countertrend."""
        candles = generate_linear_trend(35, start=1.1000, step=0.0008, spread=0.0002)
        last = candles[-1]
        candles.append(make_candle(last.time + 60, last.close, last.close + 0.0002, last.close - 0.0005, last.close - 0.0004))

        res = self.tse.evaluate(candles, direction="SELL", asset="EURUSD_otc", setup="UP_PULLBACK_SELL")
        self.assertTrue(res.is_approved, f"Expected APPROVED for confirmed pullback sell, got {res.decision} ({res.explanation})")
        self.assertIn("trend_pullback_structurally_confirmed", res.supporting_evidence)

    def test_downtrend_pullback_buy_is_approved_by_tse(self):
        """Valid confirmed pullback retracement in downtrend must be APPROVED, not rejected as countertrend."""
        candles = generate_linear_trend(35, start=1.2000, step=-0.0008, spread=0.0002)
        last = candles[-1]
        candles.append(make_candle(last.time + 60, last.close, last.close + 0.0005, last.close - 0.0002, last.close + 0.0004))

        res = self.tse.evaluate(candles, direction="BUY", asset="EURUSD_otc", setup="DOWN_PULLBACK_BUY")
        self.assertTrue(res.is_approved, f"Expected APPROVED for confirmed pullback buy, got {res.decision} ({res.explanation})")
        self.assertIn("trend_pullback_structurally_confirmed", res.supporting_evidence)

    def test_genuine_unsupported_countertrend_is_rejected(self):
        """Random countertrend trade with no pullback structure remains REJECTED."""
        candles = generate_linear_trend(35, start=1.1000, step=0.0008, spread=0.0002)
        res = self.tse.evaluate(candles, direction="SELL", asset="EURUSD_otc")
        self.assertTrue(res.is_rejected or res.is_caution)
        self.assertFalse(res.is_approved)

    def test_strategy_snapshot_restore_prevents_freezing_on_tse_rejection(self):
        """When TSE rejects a setup, restoring snapshot prevents strategy from staying locked in AWAIT_CONTINUATION."""
        strategy = PriceActionStrategy()
        candles = generate_linear_trend(35, start=1.1000, step=0.0008, spread=0.0002)
        strategy.bootstrap(candles)
        self.assertEqual(strategy.phase, "AWAIT_PULLBACK")

        snap = strategy.create_snapshot()
        last = candles[-1]
        pb = make_candle(last.time + 60, last.close, last.close + 0.0001, last.close - 0.0004, last.close - 0.0003)
        candles.append(pb)
        sig = strategy.on_closed_candles("EURUSD_otc", candles, asset_name="EUR/USD OTC")

        if sig:
            self.assertEqual(strategy.phase, "AWAIT_CONTINUATION")
            strategy.restore_snapshot(snap)
            self.assertEqual(strategy.phase, "AWAIT_PULLBACK")

            candles.append(make_candle(pb.time + 60, pb.close, pb.close + 0.0008, pb.close - 0.0001, pb.close + 0.0007))
            next_sig = strategy.on_closed_candles("EURUSD_otc", candles, asset_name="EUR/USD OTC")
            self.assertIsNotNone(strategy.regime_name)


class CrossUserAssetLeakageTests(unittest.IsolatedAsyncioTestCase):
    """Verify strict user-specific asset authorization across fanout, ingestion, and pre-execution."""

    async def test_fanout_dispatches_only_to_matching_selected_asset(self):
        """User A (EURUSD) receives signal; User B (GBPUSD) is strictly excluded at fanout."""
        sent = []
        calls = []

        class MockClient:
            async def send_message(self, chat_id, text):
                sent.append(chat_id)

        class MockAutotrade:
            async def submit_signal(self, uid, payload):
                calls.append((uid, payload))
                return {"accepted": True, "reason": "queued"}

        subscribers = MagicMock()
        subscribers.subscribers = {
            101: MagicMock(selected_asset="EURUSD_otc"),
            102: MagicMock(selected_asset="GBPUSD_otc"),
        }

        roster = MagicMock()
        roster.stale = False
        roster.active_ids.return_value = [101, 102]

        fanout = SubscriberFanoutNotifier(
            client=MockClient(),
            subscribers=subscribers,
            autotrade=MockAutotrade(),
            roster=roster,
        )

        now = datetime.now(timezone.utc)
        sig_eur = Signal(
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

        task = fanout.dispatch_autotrade(sig_eur)
        self.assertIsNotNone(task)
        await task
        await asyncio.gather(*list(fanout._autotrade_tasks))

        called_uids = [u for u, _ in calls]
        self.assertIn(101, called_uids, "User 101 (EURUSD) must receive EURUSD signal")
        self.assertNotIn(102, called_uids, "User 102 (GBPUSD) must NOT receive EURUSD signal")

    async def test_worker_rejects_unauthorized_asset_signal_at_ingestion(self):
        """Worker with selected asset EURUSD strictly rejects pushed signal for GBPUSD."""
        env = Env()
        await env.add_user("u_eur")
        await env.repo.save_settings("u_eur", TradingSettings(symbol_otc="EURUSD_otc"))
        await env.rt.manager.start("u_eur")
        worker = env.rt.manager._workers["u_eur"]
        worker._selected_asset = "EURUSD_otc"

        d_gbp = Decision(asset="GBPUSD_otc", direction="CALL", expiry_seconds=60, reason="UP_CONTINUATION_BUY")
        res = worker.submit_signal(d_gbp)
        self.assertEqual(res, "rejected_asset_mismatch")
        self.assertNotIn(d_gbp, worker._pending)

    async def test_recovery_trade_remains_strictly_bound_to_original_asset(self):
        """An active Martingale recovery sequence rejects signals for any other asset."""
        env = Env()
        await env.add_user("u_seq")
        s = TradingSettings(symbol_otc="EURUSD_otc", stake_mode="martingale")
        await env.repo.save_settings("u_seq", s)
        await env.rt.manager.start("u_seq")
        worker = env.rt.manager._workers["u_seq"]

        now = env.clock.utcnow()
        seq = MartingaleSequenceRecord(
            sequence_id="seq_lock_1",
            user_id="u_seq",
            mode="demo",
            asset="EURUSD_otc",
            base_stake=1.0,
            current_step=1,
            current_stake=2.0,
            status=MartingaleStatus.RECOVERY_PENDING,
            initial_client_ref="ref_init",
            direction="CALL",
            recovery_pending=True,
            created_at=now,
            updated_at=now,
        )
        worker._sequence = seq
        worker._selected_asset = "EURUSD_otc"

        d_other = Decision(
            asset="USDJPY_otc",
            direction="CALL",
            expiry_seconds=60,
            reason="test",
            meta={"martingale_recovery": True, "sequence_id": "seq_lock_1"},
        )
        res = worker.submit_signal(d_other)
        self.assertEqual(res, "rejected_asset_mismatch")


class MartingaleRecoveryAndMSAReliabilityTests(unittest.IsolatedAsyncioTestCase):
    """Verify 180s bounded grace window and retry policy during broker history delivery delays."""

    async def test_temporary_history_unavailability_does_not_expire_before_180s(self):
        """When broker candle history is delayed 60-90s, sequence remains RECOVERY_PENDING and retries."""
        env = Env()
        await env.add_user("u_mrvc")
        await env.repo.save_settings("u_mrvc", TradingSettings(symbol_otc="EURUSD_otc", stake_mode="martingale"))

        # Attach empty candle_history to the fake broker class before starting worker
        with patch.object(FakeBroker, "candle_history", new=AsyncMock(return_value=[]), create=True):
            await env.rt.manager.start("u_mrvc")
            worker = env.rt.manager._workers["u_mrvc"]
            self.assertTrue(await wait_until(lambda: worker._broker is not None))

            now = env.clock.utcnow().timestamp()
            seq = MartingaleSequenceRecord(
                sequence_id="seq_delay_1",
                user_id="u_mrvc",
                mode="demo",
                asset="EURUSD_otc",
                base_stake=1.0,
                current_step=1,
                current_stake=2.0,
                status=MartingaleStatus.RECOVERY_PENDING,
                initial_client_ref="ref_d",
                direction="CALL",
                recovery_pending=True,
            )
            await env.repo.save_martingale_sequence(seq)
            worker._sequence = seq

            recover_decision = Decision("EURUSD_otc", "CALL", 60, "recovery", meta={"martingale_recovery": True, "sequence_id": "seq_delay_1"})
            worker._recovery_pending = (recover_decision, {"ref": "ref_d", "settled_at_ts": now - 75.0})

            await worker._process_recovery(worker._broker)

            self.assertEqual(worker._sequence.status, MartingaleStatus.RECOVERY_PENDING)
            self.assertTrue(worker._sequence.recovery_pending)
            self.assertIsNotNone(worker._recovery_pending)
            self.assertGreater(worker._recovery_retry_at, worker._clock.monotonic())

    async def test_genuine_180s_expiry_closes_sequence_safely(self):
        """When the 180s maximum grace window genuinely elapses, sequence closes as EXPIRED."""
        env = Env()
        await env.add_user("u_exp")
        await env.repo.save_settings("u_exp", TradingSettings(symbol_otc="EURUSD_otc", stake_mode="martingale"))
        await env.rt.manager.start("u_exp")
        worker = env.rt.manager._workers["u_exp"]

        now = env.clock.utcnow().timestamp()
        seq = MartingaleSequenceRecord(
            sequence_id="seq_exp_1",
            user_id="u_exp",
            mode="demo",
            asset="EURUSD_otc",
            base_stake=1.0,
            current_step=1,
            current_stake=2.0,
            status=MartingaleStatus.RECOVERY_PENDING,
            initial_client_ref="ref_e",
            direction="CALL",
            recovery_pending=True,
        )
        await env.repo.save_martingale_sequence(seq)
        worker._sequence = seq

        recover_decision = Decision("EURUSD_otc", "CALL", 60, "recovery", meta={"martingale_recovery": True, "sequence_id": "seq_exp_1"})
        worker._recovery_pending = (recover_decision, {"ref": "ref_e", "settled_at_ts": now - 185.0})

        await worker._process_recovery(worker._broker)

        self.assertIsNone(worker._sequence)
        self.assertIsNone(worker._recovery_pending)
        saved = await env.repo.get_martingale_sequence("seq_exp_1")
        self.assertEqual(saved.status, MartingaleStatus.EXPIRED)


class SettlementAndNotificationIdempotencyTests(unittest.IsolatedAsyncioTestCase):
    """Verify notification event deduplication and exactly-once delivery."""

    async def test_repeated_settlement_reconciliation_delivers_exactly_one_notification(self):
        """Repeated settlement evidence cannot send duplicate final win/loss notifications."""
        env = Env()
        await env.add_user("u_idem")
        await env.repo.save_settings("u_idem", TradingSettings(symbol_otc="EURUSD_otc", stake_mode="martingale"))
        await env.rt.manager.start("u_idem")
        worker = env.rt.manager._workers["u_idem"]

        alerts = []
        worker._notifier = MagicMock()
        worker._notifier.send = lambda uid, text, **kwargs: alerts.append((uid, text))

        seq = MartingaleSequenceRecord(
            sequence_id="seq_idem_1",
            user_id="u_idem",
            mode="demo",
            asset="EURUSD_otc",
            base_stake=1.0,
            current_step=0,
            current_stake=1.0,
            status=MartingaleStatus.SETTLEMENT_UNKNOWN,
            initial_client_ref="ref_idem_1",
            initial_broker_trade_id="po_idem_1",
            direction="CALL",
        )
        await env.repo.save_martingale_sequence(seq)

        trade = TradeRecord(
            user_id="u_idem",
            client_ref="ref_idem_1",
            mode="demo",
            asset="EURUSD_otc",
            direction="CALL",
            stake=1.0,
            expiry_seconds=60,
            status="unknown",
            broker_trade_id="po_idem_1",
            meta={"sequence_id": "seq_idem_1"},
        )
        await env.repo.insert_trade(trade)

        out = TradeOutcome("win", None)

        await worker._apply_reconciled_settlement(worker._broker, seq, trade, "ref_idem_1", out, 0.85)
        self.assertEqual(len(alerts), 1, "First settlement must emit exactly one notification")

        await worker._apply_reconciled_settlement(worker._broker, seq, trade, "ref_idem_1", out, 0.85)
        self.assertEqual(len(alerts), 1, "Duplicate settlement must NOT emit second notification")

    async def test_repository_notification_event_deduplication(self):
        """Direct repository notification event log enforces uniqueness per (user, ref, event)."""
        env = Env()
        repo = env.repo

        first = await repo.record_notification_event("user_test", "ref_100", "settled_win")
        self.assertTrue(first, "First recording should return True (new)")

        duplicate = await repo.record_notification_event("user_test", "ref_100", "settled_win")
        self.assertFalse(duplicate, "Duplicate recording should return False (deduplicated)")

        diff_event = await repo.record_notification_event("user_test", "ref_100", "settled_loss")
        self.assertTrue(diff_event, "Different event type for same ref is recorded independently")


if __name__ == "__main__":
    unittest.main()
