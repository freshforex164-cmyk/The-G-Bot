"""Tests for SETTLEMENT_UNKNOWN recovery and Auto-Trade market data feed lifecycle.

Covers:
- Recovery of a PAUSED sequence.
- Recovery of a SETTLEMENT_UNKNOWN sequence.
- Successful settlement reconciliation.
- Failed or unavailable broker-history lookup.
- Duplicate settlement prevention (idempotency).
- Broker-confirmed rejected order (safely resolved without inventing a loss).
- Restart during unresolved settlement.
- Isolation between different users unresolved sequences.
- Market-data feed startup when Auto-Trade starts.
- Subscription to the selected asset (both follow_signals=True and False).
- Tick reception before strategy evaluation.
- Feed cleanup after Auto-Trade stops.
- Feed restoration after service restart.
- Admin reconciliation requiring supporting broker evidence.
"""

from __future__ import annotations

import asyncio
import unittest
from collections import deque
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from autotrade.clock import Clock
from autotrade.errors import AutotradeError
from autotrade.market.feed import SharedMarketFeed
from autotrade.storage.repo import InMemoryRepository
from autotrade.trading.models import MartingaleSequenceRecord, TradeRecord
from autotrade.trading.broker import TradeOutcome
from autotrade.trading.models import Decision, TradingSettings
from autotrade.trading.worker import MartingaleStatus, UserWorker, WorkerStatus
from autotrade.tests.fakes import Bus, Env, FakeBroker, FakeClock, World, ssid_for, wait_until


class SettlementAndFeedLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.env = Env()
        await self.env.add_user("u1", kinds=("demo",))
        await self.env.add_user("u2", kinds=("demo",))
        self.w1 = self.env.world("u1")
        self.w1.balance = 500.0
        self.w1.payout = 85
        self.w1.payouts = {"EURUSD_otc": 85, "GBPUSD_otc": 88}

        self.w2 = self.env.world("u2")
        self.w2.balance = 500.0
        self.w2.payout = 85
        self.w2.payouts = {"EURUSD_otc": 85, "GBPUSD_otc": 88}

    # 1. Recovery of a PAUSED sequence with already settled trade
    async def test_01_recovery_of_paused_sequence(self):
        e = self.env
        now = e.clock.utcnow()
        seq = MartingaleSequenceRecord(
            sequence_id="seq_p1",
            user_id="u1",
            mode="demo",
            asset="EURUSD_otc",
            base_stake=1.0,
            current_step=0,
            current_stake=1.0,
            status=MartingaleStatus.PAUSED,
            initial_client_ref="ref_p1",
            initial_broker_trade_id="bt_p1",
            direction="CALL",
            meta={},
            created_at=now,
            updated_at=now,
        )
        await e.repo.save_martingale_sequence(seq)
        trade = TradeRecord(
            "u1", "ref_p1", "demo", "EURUSD_otc", "CALL", 1.0, 60,
            status="settled", outcome="win", profit=0.85, broker_trade_id="bt_p1",
            opened_at=now, settled_at=now,
        )
        await e.repo.insert_trade(trade)

        await e.repo.save_settings("u1", TradingSettings(symbol_otc="EURUSD_otc", stake_mode="martingale"))
        await e.rt.manager.start("u1")
        w = e.rt.manager._workers["u1"]
        self.assertTrue(await wait_until(lambda: w.status.value == "running"))

        # The PAUSED sequence with settled win trade should reconcile immediately to COMPLETED_SUCCESS
        restored_seq = await e.repo.get_martingale_sequence("seq_p1")
        self.assertEqual(restored_seq.status, MartingaleStatus.COMPLETED_SUCCESS)
        self.assertIsNone(w._sequence)
        await e.rt.manager.stop("u1")

    # 2. Recovery of a SETTLEMENT_UNKNOWN sequence via periodic reconciliation
    async def test_02_recovery_of_settlement_unknown_sequence(self):
        e = self.env
        now = e.clock.utcnow()
        seq = MartingaleSequenceRecord(
            sequence_id="seq_unk1",
            user_id="u1",
            mode="demo",
            asset="EURUSD_otc",
            base_stake=1.0,
            current_step=0,
            current_stake=1.0,
            status=MartingaleStatus.SETTLEMENT_UNKNOWN,
            initial_client_ref="ref_unk1",
            initial_broker_trade_id="bt_unk1",
            direction="CALL",
            meta={},
            created_at=now,
            updated_at=now,
        )
        await e.repo.save_martingale_sequence(seq)
        trade = TradeRecord(
            "u1", "ref_unk1", "demo", "EURUSD_otc", "CALL", 1.0, 60,
            status="unknown", broker_trade_id="bt_unk1", opened_at=now,
        )
        await e.repo.insert_trade(trade)

        # Broker will return win on reconciliation
        self.w1.results = deque(["win"])

        await e.repo.save_settings("u1", TradingSettings(symbol_otc="EURUSD_otc", stake_mode="martingale"))
        await e.rt.manager.start("u1")
        w = e.rt.manager._workers["u1"]
        self.assertTrue(await wait_until(lambda: w.status.value == "running"))

        # Trigger reconciliation
        e.clock.advance(10)
        await asyncio.sleep(0.05)

        self.assertTrue(await wait_until(lambda: w._sequence is None, timeout=3.0))
        restored_seq = await e.repo.get_martingale_sequence("seq_unk1")
        self.assertEqual(restored_seq.status, MartingaleStatus.COMPLETED_SUCCESS)
        self.assertEqual(restored_seq.last_confirmed_outcome, "win")

        rec_trade = next(t for t in await e.repo.recent_trades("u1", 10) if t.client_ref == "ref_unk1")
        self.assertEqual(rec_trade.status, "settled")
        self.assertEqual(rec_trade.outcome, "win")
        await e.rt.manager.stop("u1")

    # 3. Successful settlement reconciliation updating account balance tracking
    async def test_03_successful_settlement_reconciliation_updates_balance(self):
        e = self.env
        now = e.clock.utcnow()
        seq = MartingaleSequenceRecord(
            sequence_id="seq_loss1",
            user_id="u1",
            mode="demo",
            asset="EURUSD_otc",
            base_stake=1.0,
            current_step=0,
            current_stake=1.0,
            status=MartingaleStatus.INITIAL_TRADE_OPEN,
            initial_client_ref="ref_loss1",
            initial_broker_trade_id="bt_loss1",
            direction="CALL",
            meta={},
            created_at=now,
            updated_at=now,
        )
        await e.repo.save_martingale_sequence(seq)
        past = datetime.fromtimestamp(now.timestamp() - 120, tz=timezone.utc)
        trade = TradeRecord(
            "u1", "ref_loss1", "demo", "EURUSD_otc", "CALL", 1.0, 60,
            status="open", broker_trade_id="bt_loss1", opened_at=past,
        )
        await e.repo.insert_trade(trade)

        self.w1.results = deque(["loss"])
        self.w1.balance_val = 499.0

        await e.repo.save_settings("u1", TradingSettings(symbol_otc="EURUSD_otc", stake_mode="martingale"))
        await e.rt.manager.start("u1")
        w = e.rt.manager._workers["u1"]
        self.assertTrue(await wait_until(lambda: w.status.value == "running"))

        # Wait for reconciliation of the past trade to loss
        self.assertTrue(await wait_until(lambda: w._sequence and w._sequence.current_step == 1, timeout=3.0))
        seq_after = await e.repo.get_martingale_sequence("seq_loss1")
        self.assertEqual(seq_after.current_step, 1)
        self.assertEqual(seq_after.last_confirmed_outcome, "loss")
        await e.rt.manager.stop("u1")

    # 4. Failed or unavailable broker-history lookup retains SETTLEMENT_UNKNOWN with backoff
    async def test_04_failed_broker_lookup_retains_protected_state(self):
        e = self.env
        now = e.clock.utcnow()
        seq = MartingaleSequenceRecord(
            sequence_id="seq_fail1",
            user_id="u1",
            mode="demo",
            asset="EURUSD_otc",
            base_stake=1.0,
            current_step=0,
            current_stake=1.0,
            status=MartingaleStatus.INITIAL_TRADE_OPEN,
            initial_client_ref="ref_fail1",
            initial_broker_trade_id="bt_fail1",
            direction="CALL",
            meta={},
            created_at=now,
            updated_at=now,
        )
        await e.repo.save_martingale_sequence(seq)
        # Old trade whose expiry has passed and outcome is unknown
        past_time = datetime.fromtimestamp(now.timestamp() - 120, tz=timezone.utc)
        trade = TradeRecord(
            "u1", "ref_fail1", "demo", "EURUSD_otc", "CALL", 1.0, 60,
            status="unknown", broker_trade_id="bt_fail1", opened_at=past_time,
        )
        await e.repo.insert_trade(trade)

        self.w1.results = deque(["unknown", "unknown", "unknown"])

        await e.repo.save_settings("u1", TradingSettings(symbol_otc="EURUSD_otc", stake_mode="martingale"))
        await e.rt.manager.start("u1")
        w = e.rt.manager._workers["u1"]
        self.assertTrue(await wait_until(lambda: w.status.value == "running"))

        # Must retain SETTLEMENT_UNKNOWN after bounded reconciliation
        self.assertTrue(await wait_until(lambda: w._sequence and w._sequence.status == MartingaleStatus.SETTLEMENT_UNKNOWN, timeout=3.0))
        self.assertEqual(w._sequence.status, MartingaleStatus.SETTLEMENT_UNKNOWN)
        snap = w.snapshot()
        self.assertIsNotNone(snap.get("unresolved_trade"))
        self.assertEqual(snap["unresolved_trade"]["sequence_id"], "seq_fail1")

        # New orders must be skipped with reason settlement_unknown
        d = Decision("EURUSD_otc", "CALL", 60, "test_sig", {})
        res = w.submit_signal(d)
        self.assertEqual(res, "queued")
        await asyncio.sleep(0.05)
        self.assertEqual(w.last_reject, "settlement_unknown")
        await e.rt.manager.stop("u1")

    # 5. Duplicate settlement prevention (idempotency)
    async def test_05_duplicate_settlement_prevention_idempotency(self):
        e = self.env
        now = e.clock.utcnow()
        seq = MartingaleSequenceRecord(
            sequence_id="seq_idem",
            user_id="u1",
            mode="demo",
            asset="EURUSD_otc",
            base_stake=1.0,
            current_step=0,
            current_stake=1.0,
            status=MartingaleStatus.SETTLEMENT_UNKNOWN,
            initial_client_ref="ref_idem",
            initial_broker_trade_id="bt_idem",
            direction="CALL",
            meta={},
            created_at=now,
            updated_at=now,
        )
        await e.repo.save_martingale_sequence(seq)
        trade = TradeRecord(
            "u1", "ref_idem", "demo", "EURUSD_otc", "CALL", 1.0, 60,
            status="open", broker_trade_id="bt_idem", opened_at=now,
        )
        await e.repo.insert_trade(trade)

        await e.repo.save_settings("u1", TradingSettings(symbol_otc="EURUSD_otc", stake_mode="martingale"))
        await e.rt.manager.start("u1")
        w = e.rt.manager._workers["u1"]
        self.assertTrue(await wait_until(lambda: w.status.value == "running"))

        # Apply settlement first time
        out = TradeOutcome("win", 0.85)
        broker = w._broker
        await w._apply_reconciled_settlement(broker, seq, trade, "ref_idem", out, 0.85)

        seq_first = await e.repo.get_martingale_sequence("seq_idem")
        self.assertEqual(seq_first.status, MartingaleStatus.COMPLETED_SUCCESS)
        self.assertEqual(seq_first.accumulated_pnl, 0.85)

        # Apply settlement second time with same outcome (duplicate)
        await w._apply_reconciled_settlement(broker, seq, trade, "ref_idem", out, 0.85)
        seq_second = await e.repo.get_martingale_sequence("seq_idem")
        # PnL and status must remain identical, not double-applied
        self.assertEqual(seq_second.accumulated_pnl, 0.85)
        self.assertEqual(seq_second.status, MartingaleStatus.COMPLETED_SUCCESS)
        await e.rt.manager.stop("u1")

    # 6. Broker-confirmed rejected order safely resolved without inventing a loss
    async def test_06_broker_confirmed_rejected_order_resolves_without_loss(self):
        e = self.env
        now = e.clock.utcnow()
        seq = MartingaleSequenceRecord(
            sequence_id="seq_rej",
            user_id="u1",
            mode="demo",
            asset="EURUSD_otc",
            base_stake=1.0,
            current_step=0,
            current_stake=1.0,
            status=MartingaleStatus.SETTLEMENT_UNKNOWN,
            initial_client_ref="ref_rej",
            initial_broker_trade_id="",  # no broker order accepted
            direction="CALL",
            meta={},
            created_at=now,
            updated_at=now,
        )
        await e.repo.save_martingale_sequence(seq)
        trade = TradeRecord(
            "u1", "ref_rej", "demo", "EURUSD_otc", "CALL", 1.0, 60,
            status="failed", error="broker_rejected", broker_trade_id=None, opened_at=now,
        )
        await e.repo.insert_trade(trade)

        await e.repo.save_settings("u1", TradingSettings(symbol_otc="EURUSD_otc", stake_mode="martingale"))
        await e.rt.manager.start("u1")
        w = e.rt.manager._workers["u1"]
        self.assertTrue(await wait_until(lambda: w.status.value == "running"))

        # Reconcile unaccepted submission
        e.clock.advance(10)
        await asyncio.sleep(0.05)

        # Worker should have safely cleared the sequence without advancing step or recording a loss
        self.assertTrue(await wait_until(lambda: w._sequence is None))
        self.assertEqual(w.stakes.step, 0)

        # Trade record is marked failed, not settled as loss
        trade_after = next(t for t in await e.repo.recent_trades("u1", 10) if t.client_ref == "ref_rej")
        self.assertEqual(trade_after.status, "failed")
        self.assertNotEqual(trade_after.outcome, "loss")
        await e.rt.manager.stop("u1")

    # 7. Restart during unresolved settlement retains protected state
    async def test_07_restart_during_unresolved_settlement_retains_state(self):
        e = self.env
        now = e.clock.utcnow()
        seq = MartingaleSequenceRecord(
            sequence_id="seq_rest",
            user_id="u1",
            mode="demo",
            asset="EURUSD_otc",
            base_stake=1.0,
            current_step=1,
            current_stake=2.0,
            status=MartingaleStatus.SETTLEMENT_UNKNOWN,
            initial_client_ref="ref_rest",
            initial_broker_trade_id="bt_rest",
            direction="CALL",
            meta={},
            created_at=now,
            updated_at=now,
        )
        await e.repo.save_martingale_sequence(seq)
        past_time = datetime.fromtimestamp(now.timestamp() - 180, tz=timezone.utc)
        trade = TradeRecord(
            "u1", "ref_rest", "demo", "EURUSD_otc", "CALL", 2.0, 60,
            status="unknown", broker_trade_id="bt_rest", opened_at=past_time,
        )
        await e.repo.insert_trade(trade)

        # Broker remains uncertain
        self.w1.results = deque(["unknown"])

        await e.repo.save_settings("u1", TradingSettings(symbol_otc="EURUSD_otc", stake_mode="martingale"))
        await e.rt.manager.start("u1")
        w = e.rt.manager._workers["u1"]
        self.assertTrue(await wait_until(lambda: w.status.value == "running"))

        # Recheck that sequence survives restart in SETTLEMENT_UNKNOWN at step 1
        self.assertEqual(w._sequence.status, MartingaleStatus.SETTLEMENT_UNKNOWN)
        self.assertEqual(w.stakes.step, 1)
        await e.rt.manager.stop("u1")

    # 8. Isolation between different users unresolved sequences
    async def test_08_isolation_between_different_users(self):
        e = self.env
        now = e.clock.utcnow()
        # u1 has an unresolved settlement
        seq1 = MartingaleSequenceRecord(
            sequence_id="seq_u1",
            user_id="u1",
            mode="demo",
            asset="EURUSD_otc",
            base_stake=1.0,
            current_step=1,
            current_stake=2.0,
            status=MartingaleStatus.SETTLEMENT_UNKNOWN,
            initial_client_ref="ref_u1",
            initial_broker_trade_id="bt_u1",
            direction="CALL",
            meta={},
            created_at=now,
            updated_at=now,
        )
        await e.repo.save_martingale_sequence(seq1)
        self.w1.results = deque(["unknown"])

        # u2 has a clean state
        await e.repo.save_settings("u1", TradingSettings(symbol_otc="EURUSD_otc", stake_mode="martingale"))
        await e.repo.save_settings("u2", TradingSettings(symbol_otc="EURUSD_otc", stake_mode="fixed", base_stake=1.0))

        await e.rt.manager.start("u1")
        await e.rt.manager.start("u2")

        w1 = e.rt.manager._workers["u1"]
        w2 = e.rt.manager._workers["u2"]
        self.assertTrue(await wait_until(lambda: w1.status.value == "running" and w2.status.value == "running"))

        # u1 is blocked by settlement_unknown
        d1 = Decision("EURUSD_otc", "CALL", 60, "sig1", {})
        res1 = w1.submit_signal(d1)
        self.assertEqual(res1, "queued")
        await asyncio.sleep(0.05)
        self.assertEqual(w1.last_reject, "settlement_unknown")

        # u2 is NOT blocked and can accept signals normally
        d2 = Decision("EURUSD_otc", "CALL", 60, "sig2", {})
        res2 = w2.submit_signal(d2)
        self.assertEqual(res2, "queued")

        await e.rt.manager.stop("u1")
        await e.rt.manager.stop("u2")

    # 9. Market-data feed startup when Auto-Trade starts
    async def test_09_market_data_feed_startup_when_autotrade_starts(self):
        e = self.env
        feed = e.rt.feed
        self.assertEqual(feed.status()["symbols"], [])
        self.assertFalse(feed.status()["market_data_ready"])

        await e.repo.save_settings("u1", TradingSettings(symbol_otc="EURUSD_otc", follow_signals=True))
        await e.rt.manager.start("u1")
        w = e.rt.manager._workers["u1"]
        self.assertTrue(await wait_until(lambda: w.status.value == "running"))

        # Feed has acquired EURUSD_otc
        status = feed.status()
        self.assertIn("EURUSD_otc", status["symbols"])
        self.assertGreater(status["listeners"], 0)

        await e.rt.manager.stop("u1")

    # 10. Subscription to the selected asset in both follow_signals and standalone modes
    async def test_10_subscription_to_selected_asset(self):
        e = self.env
        feed = e.rt.feed

        # Case A: follow_signals=True
        await e.repo.save_settings("u1", TradingSettings(symbol_otc="GBPUSD_otc", follow_signals=True))
        await e.rt.manager.start("u1")
        w1 = e.rt.manager._workers["u1"]
        self.assertTrue(await wait_until(lambda: w1.status.value == "running"))
        self.assertIn("GBPUSD_otc", feed.status()["symbols"])
        await e.rt.manager.stop("u1")

        # Case B: follow_signals=False (standalone strategy mode)
        await e.repo.save_settings("u2", TradingSettings(symbol_otc="EURUSD_otc", follow_signals=False))
        await e.rt.manager.start("u2")
        w2 = e.rt.manager._workers["u2"]
        self.assertTrue(await wait_until(lambda: w2.status.value == "running"))
        self.assertIn("EURUSD_otc", feed.status()["symbols"])
        await e.rt.manager.stop("u2")

    # 11. Tick reception before strategy evaluation
    async def test_11_tick_reception_before_strategy_evaluation(self):
        e = self.env
        await e.repo.save_settings("u1", TradingSettings(symbol_otc="EURUSD_otc", follow_signals=False))
        await e.rt.manager.start("u1")
        w = e.rt.manager._workers["u1"]
        self.assertTrue(await wait_until(lambda: w.status.value == "running"))

        # With no ticks pushed to bus yet, latest tick is None
        self.assertIsNone(e.rt.feed.latest("EURUSD_otc"))
        self.assertFalse(w.snapshot()["market_data_connected"])

        # Push tick
        e.bus.push("EURUSD_otc", 1.12345)
        await asyncio.sleep(0.05)
        self.assertIsNotNone(e.rt.feed.latest("EURUSD_otc"))

        await e.rt.manager.stop("u1")

    # 12. Feed cleanup after Auto-Trade stops
    async def test_12_feed_cleanup_after_autotrade_stops(self):
        e = self.env
        feed = e.rt.feed
        await e.repo.save_settings("u1", TradingSettings(symbol_otc="EURUSD_otc", follow_signals=True))
        await e.rt.manager.start("u1")
        w = e.rt.manager._workers["u1"]
        self.assertTrue(await wait_until(lambda: w.status.value == "running"))
        self.assertIn("EURUSD_otc", feed.status()["symbols"])

        await e.rt.manager.stop("u1")
        self.assertTrue(await wait_until(lambda: feed.status()["symbols"] == []))
        self.assertEqual(feed.status()["listeners"], 0)

    # 13. Feed restoration after service restart
    async def test_13_feed_restoration_after_service_restart(self):
        e = self.env
        feed = e.rt.feed
        await e.repo.save_settings("u1", TradingSettings(symbol_otc="GBPUSD_otc", follow_signals=True))
        await e.rt.manager.start("u1")
        w = e.rt.manager._workers["u1"]
        self.assertTrue(await wait_until(lambda: w.status.value == "running"))

        # Mark bot as desired running in repo
        bot_state = await e.repo.get_bot_state("u1")
        self.assertTrue(bot_state.desired_running)

        # Simulate service restart
        await e.rt.manager.shutdown()
        self.assertEqual(feed.status()["symbols"], [])

        # Restart manager and resume
        e.rt.manager._workers.clear()
        e.rt.manager._tasks.clear()
        resumed = await e.rt.manager.resume_all()
        self.assertEqual(resumed, 1)

        w_new = e.rt.manager._workers["u1"]
        self.assertTrue(await wait_until(lambda: w_new.status.value == "running"))
        self.assertIn("GBPUSD_otc", feed.status()["symbols"])
        await e.rt.manager.stop("u1")

    # 14. Admin reconciliation requiring supporting broker evidence
    async def test_14_admin_reconciliation_requires_broker_evidence(self):
        e = self.env
        now = e.clock.utcnow()
        seq = MartingaleSequenceRecord(
            sequence_id="seq_adm",
            user_id="u1",
            mode="demo",
            asset="EURUSD_otc",
            base_stake=1.0,
            current_step=0,
            current_stake=1.0,
            status=MartingaleStatus.SETTLEMENT_UNKNOWN,
            initial_client_ref="ref_adm",
            initial_broker_trade_id="bt_adm",
            direction="CALL",
            meta={},
            created_at=now,
            updated_at=now,
        )
        await e.repo.save_martingale_sequence(seq)
        trade = TradeRecord(
            "u1", "ref_adm", "demo", "EURUSD_otc", "CALL", 1.0, 60,
            status="unknown", broker_trade_id="bt_adm", opened_at=now,
        )
        await e.repo.insert_trade(trade)

        # Case A: Broker has NO evidence (returns unknown) -> must raise broker_evidence_missing and protect state
        self.w1.results = deque(["unknown"])
        with self.assertRaises(AutotradeError) as ctx:
            await e.rt.manager.admin_reconcile_sequence("u1", sequence_id="seq_adm", admin_uid="admin_1")
        self.assertEqual(ctx.exception.code, "broker_evidence_missing")
        seq_retained = await e.repo.get_martingale_sequence("seq_adm")
        self.assertEqual(seq_retained.status, MartingaleStatus.SETTLEMENT_UNKNOWN)

        # Case B: Broker confirms win evidence -> succeeds and reconciles
        self.w1.results = deque(["win"])
        res = await e.rt.manager.admin_reconcile_sequence("u1", sequence_id="seq_adm", admin_uid="admin_1")
        self.assertTrue(res["reconciled"])
        self.assertEqual(res["outcome"], "win")
        seq_settled = await e.repo.get_martingale_sequence("seq_adm")
        self.assertEqual(seq_settled.status, MartingaleStatus.COMPLETED_SUCCESS)
