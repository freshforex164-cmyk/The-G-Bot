"""Comprehensive verification of persistent Martingale settlement reconciliation.

Covers all 11 required scenarios:
1. Unknown settlement subsequently becomes a win.
2. Unknown settlement subsequently becomes a loss.
3. Broker temporarily disconnects and reconnects.
4. Reconciliation continues without restarting the worker.
5. Reconciliation resumes after a service restart.
6. Multiple reconciliation attempts cannot advance a sequence twice.
7. Unknown settlement never triggers a recovery.
8. Confirmed loss triggers the existing recovery assessment once.
9. Confirmed win completes the sequence once.
10. Existing draw behaviour is preserved.
11. Fixed Stake behaviour is unchanged.
"""
from __future__ import annotations

import asyncio
import unittest
from datetime import timedelta
from unittest.mock import patch

from ..clock import Clock
from ..errors import Disconnected, BrokerError
from ..trading.broker import TradeOutcome
from ..trading.models import (
    Decision,
    MartingaleSequenceRecord,
    MartingaleStatus,
    TradeRecord,
    TradingSettings,
)
from .fakes import Env, wait_until, wait_async


def gbot_signal(env, signal_id="sig1", asset="EURUSD_otc", direction="CALL", valid_for=10.0):
    return Decision(
        asset=asset,
        direction=direction,
        expiry_seconds=60,
        reason="UP_CONTINUATION_BUY",
        signal_id=signal_id,
        valid_until=env.clock.utcnow() + timedelta(seconds=valid_for),
    )


class MartingalePersistentReconciliationTests(unittest.IsolatedAsyncioTestCase):

    # 1. Unknown settlement subsequently becomes a win
    async def test_01_unknown_settlement_subsequently_becomes_win(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))
        world = e.world("u")
        world.default_result = "unknown"
        world.results.append("unknown")

        try:
            await e.rt.manager.start("u")
            w = e.rt.manager._workers["u"]
            w._settlement_reconcile_base = 0.05

            sig = gbot_signal(e, signal_id="s1", asset="EURUSD_otc")
            await e.rt.manager.submit_signal("u", sig)

            self.assertTrue(await wait_until(lambda: len(world.placed) == 1))
            self.assertTrue(await wait_until(lambda: len(w._trackers) == 0))

            # Sequence is preserved in SETTLEMENT_UNKNOWN
            self.assertIsNotNone(w._sequence)
            self.assertEqual(w._sequence.status, MartingaleStatus.SETTLEMENT_UNKNOWN)
            self.assertEqual(w.stakes.step, 0)

            # Broker outcome now confirms trade won
            world.default_result = "win"
            world.results.append("win")
            e.clock.advance(1.0)
            if w._wake:
                w._wake.set()

            # Sequence must complete successfully without restart
            self.assertTrue(await wait_until(lambda: w._sequence is None, timeout=5.0))
            self.assertEqual(w.stakes.step, 0)
            self.assertFalse(w._martingale_active)

            # Trade record in repository is settled as win
            recent = await e.repo.recent_trades("u", 10)
            self.assertEqual(recent[0].status, "settled")
            self.assertEqual(recent[0].outcome, "win")
            self.assertGreater(recent[0].profit, 0)
            # No recovery order submitted
            self.assertEqual(len(world.placed), 1)
        finally:
            await e.rt.manager.shutdown()

    # 2. Unknown settlement subsequently becomes a loss
    async def test_02_unknown_settlement_subsequently_becomes_loss(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))
        world = e.world("u")
        world.default_result = "unknown"
        world.results.append("unknown")

        try:
            await e.rt.manager.start("u")
            w = e.rt.manager._workers["u"]
            w._settlement_reconcile_base = 0.05

            sig = gbot_signal(e, signal_id="s2", asset="EURUSD_otc")
            await e.rt.manager.submit_signal("u", sig)

            self.assertTrue(await wait_until(lambda: len(world.placed) == 1))
            self.assertTrue(await wait_until(lambda: len(w._trackers) == 0))
            self.assertEqual(w._sequence.status, MartingaleStatus.SETTLEMENT_UNKNOWN)

            # Broker now confirms loss; next recovery trade wins
            world.default_result = "loss"
            world.results.extend(["loss", "win"])
            e.clock.advance(1.0)
            if w._wake:
                w._wake.set()

            # Periodic reconciliation detects loss, advances to step 1, submits 2x recovery
            self.assertTrue(await wait_until(lambda: len(world.placed) >= 2, timeout=5.0))
            self.assertEqual(world.placed[1][2], 2.0)
            self.assertEqual(world.placed[1][0], "EURUSD_otc")
            self.assertEqual(world.placed[1][1], world.placed[0][1])  # same direction
        finally:
            await e.rt.manager.shutdown()

    # 3. Broker temporarily disconnects and reconnects
    async def test_03_broker_temporarily_disconnects_and_reconnects(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))
        world = e.world("u")
        world.default_result = "unknown"
        world.results.append("unknown")

        try:
            await e.rt.manager.start("u")
            w = e.rt.manager._workers["u"]
            w._settlement_reconcile_base = 0.05

            sig = gbot_signal(e, signal_id="s3", asset="EURUSD_otc")
            await e.rt.manager.submit_signal("u", sig)
            self.assertTrue(await wait_until(lambda: len(world.placed) == 1))
            self.assertTrue(await wait_until(lambda: len(w._trackers) == 0))
            self.assertEqual(w._sequence.status, MartingaleStatus.SETTLEMENT_UNKNOWN)

            # Broker raises Disconnected during next reconciliation attempt
            call_count = 0

            async def failing_outcome(trade_id, timeout):
                nonlocal call_count
                call_count += 1
                if call_count <= 2:
                    raise Disconnected("Temporary broker network drop")
                return TradeOutcome("win", None)

            with patch.object(w._broker, "outcome", side_effect=failing_outcome):
                e.clock.advance(1.0)
                await w._reconcile_settlement_unknown(w._broker)
                # Sequence remains safely in SETTLEMENT_UNKNOWN, no crash, no reset
                self.assertEqual(w._sequence.status, MartingaleStatus.SETTLEMENT_UNKNOWN)
                self.assertEqual(w.stakes.step, 0)
                self.assertEqual(len(world.placed), 1)

            # Broker reconnects (call_count > 2 returns win)
            with patch.object(w._broker, "outcome", side_effect=failing_outcome):
                e.clock.advance(1.0)
                await w._reconcile_settlement_unknown(w._broker)

            # Reconciliation succeeded after reconnection
            self.assertIsNone(w._sequence)
            self.assertEqual(w.stakes.step, 0)
        finally:
            await e.rt.manager.shutdown()

    # 4. Reconciliation continues without restarting the worker
    async def test_04_reconciliation_continues_without_restarting_worker(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))
        world = e.world("u")
        world.default_result = "unknown"
        world.results.append("unknown")

        try:
            await e.rt.manager.start("u")
            w = e.rt.manager._workers["u"]
            w._settlement_reconcile_base = 0.05

            sig = gbot_signal(e, signal_id="s4", asset="EURUSD_otc")
            await e.rt.manager.submit_signal("u", sig)
            self.assertTrue(await wait_until(lambda: len(world.placed) == 1))
            self.assertTrue(await wait_until(lambda: len(w._trackers) == 0))
            self.assertEqual(w._sequence.status, MartingaleStatus.SETTLEMENT_UNKNOWN)

            # Let worker loop run multiple periodic reconciliation cycles
            e.clock.advance(1.0)
            if w._wake:
                w._wake.set()
            await asyncio.sleep(0.1)
            self.assertEqual(w._sequence.status, MartingaleStatus.SETTLEMENT_UNKNOWN)

            # Finally, broker confirms win
            world.default_result = "win"
            world.results.append("win")
            e.clock.advance(1.0)
            if w._wake:
                w._wake.set()

            self.assertTrue(await wait_until(lambda: w._sequence is None, timeout=5.0))
            self.assertEqual(w.stakes.step, 0)
            # Worker never stopped or restarted
            self.assertTrue(w.status.value in ("running", "starting"))
        finally:
            await e.rt.manager.shutdown()

    # 5. Reconciliation resumes after a service restart
    async def test_05_reconciliation_resumes_after_service_restart(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))
        world = e.world("u")
        world.default_result = "unknown"

        # Unresolved trade and sequence saved in repository from previous session
        rec = TradeRecord(
            user_id="u",
            client_ref="ref_prev",
            mode="demo",
            asset="EURUSD_otc",
            direction="CALL",
            stake=1.0,
            expiry_seconds=60,
            status="unknown",
            broker_trade_id="po_prev_1",
            meta={"sequence_id": "seq_prev"},
        )
        await e.repo.insert_trade(rec)

        seq = MartingaleSequenceRecord(
            sequence_id="seq_prev",
            user_id="u",
            mode="demo",
            asset="EURUSD_otc",
            base_stake=1.0,
            current_step=0,
            current_stake=1.0,
            status=MartingaleStatus.SETTLEMENT_UNKNOWN,
            initial_client_ref="ref_prev",
            initial_broker_trade_id="po_prev_1",
            direction="CALL",
        )
        await e.repo.save_martingale_sequence(seq)

        world.results.append("unknown")

        await e.rt.manager.start("u")
        w = e.rt.manager._workers["u"]
        w._settlement_reconcile_base = 0.05

        self.assertTrue(await wait_until(lambda: w._broker is not None))
        self.assertTrue(await wait_until(lambda: w._sequence is not None))
        self.assertEqual(w._sequence.status, MartingaleStatus.SETTLEMENT_UNKNOWN)

        # Broker outcome subsequently confirms win
        world.default_result = "win"
        world.results.append("win")
        e.clock.advance(1.0)
        if w._wake:
            w._wake.set()

        # Periodic reconciliation in running session picks it up and completes it
        self.assertTrue(await wait_until(lambda: w._sequence is None, timeout=5.0))
        self.assertEqual(w.stakes.step, 0)
        await e.rt.manager.shutdown()

    # 6. Multiple reconciliation attempts cannot advance a sequence twice
    async def test_06_multiple_reconciliation_attempts_cannot_advance_sequence_twice(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))
        world = e.world("u")

        seq = MartingaleSequenceRecord(
            sequence_id="seq_double_adv",
            user_id="u",
            mode="demo",
            asset="EURUSD_otc",
            base_stake=1.0,
            current_step=0,
            current_stake=1.0,
            status=MartingaleStatus.SETTLEMENT_UNKNOWN,
            initial_client_ref="ref_d1",
            initial_broker_trade_id="po_d1",
            direction="CALL",
        )
        await e.repo.save_martingale_sequence(seq)

        trade = TradeRecord(
            user_id="u",
            client_ref="ref_d1",
            mode="demo",
            asset="EURUSD_otc",
            direction="CALL",
            stake=1.0,
            expiry_seconds=60,
            status="unknown",
            broker_trade_id="po_d1",
            meta={"sequence_id": "seq_double_adv"},
        )
        await e.repo.insert_trade(trade)

        await e.rt.manager.start("u")
        w = e.rt.manager._workers["u"]

        out = TradeOutcome("loss", None)

        # Call settlement application twice consecutively
        await w._apply_reconciled_settlement(w._broker, seq, trade, "ref_d1", out, -1.0)
        self.assertEqual(w.stakes.step, 1)

        # Second call for the same trade MUST be ignored idempotently
        await w._apply_reconciled_settlement(w._broker, seq, trade, "ref_d1", out, -1.0)
        self.assertEqual(w.stakes.step, 1)

        # Sequence in DB remains at step 1
        fresh_seq = await e.repo.get_martingale_sequence("seq_double_adv")
        self.assertEqual(fresh_seq.current_step, 1)
        self.assertEqual(fresh_seq.status, MartingaleStatus.RECOVERY_PENDING)
        await e.rt.manager.shutdown()

    # 7. Unknown settlement never triggers a recovery
    async def test_07_unknown_settlement_never_triggers_recovery(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))
        world = e.world("u")
        world.default_result = "unknown"
        world.results.append("unknown")

        try:
            await e.rt.manager.start("u")
            w = e.rt.manager._workers["u"]
            w._settlement_reconcile_base = 0.05

            sig = gbot_signal(e, signal_id="s7", asset="EURUSD_otc")
            await e.rt.manager.submit_signal("u", sig)
            self.assertTrue(await wait_until(lambda: len(world.placed) == 1))
            self.assertTrue(await wait_until(lambda: len(w._trackers) == 0))

            # Sequence must be SETTLEMENT_UNKNOWN, step 0
            self.assertEqual(w._sequence.status, MartingaleStatus.SETTLEMENT_UNKNOWN)
            self.assertEqual(w.stakes.step, 0)
            self.assertFalse(w._sequence.recovery_pending)
            self.assertIsNone(w._recovery_pending)

            # Advance clock and trigger reconciliation multiple times while broker returns unknown
            for _ in range(3):
                e.clock.advance(1.0)
                await w._reconcile_settlement_unknown(w._broker)
                self.assertEqual(w._sequence.status, MartingaleStatus.SETTLEMENT_UNKNOWN)
                self.assertFalse(w._sequence.recovery_pending)
                self.assertIsNone(w._recovery_pending)

            # Never placed a recovery order
            self.assertEqual(len(world.placed), 1)
        finally:
            await e.rt.manager.shutdown()

    # 8. Confirmed loss triggers the existing recovery assessment once
    async def test_08_confirmed_loss_triggers_recovery_assessment_once(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))
        world = e.world("u")
        world.default_result = "unknown"
        world.results.append("unknown")

        try:
            await e.rt.manager.start("u")
            w = e.rt.manager._workers["u"]
            w._settlement_reconcile_base = 0.05

            sig = gbot_signal(e, signal_id="s8", asset="EURUSD_otc")
            await e.rt.manager.submit_signal("u", sig)
            self.assertTrue(await wait_until(lambda: len(world.placed) == 1))
            self.assertTrue(await wait_until(lambda: len(w._trackers) == 0))

            # Outcome confirmed loss, followed by win on recovery
            world.default_result = "loss"
            world.results.extend(["loss", "win"])
            e.clock.advance(1.0)
            if w._wake:
                w._wake.set()

            # Exactly one recovery trade placed at 2x stake
            self.assertTrue(await wait_until(lambda: len(world.placed) == 2, timeout=5.0))
            self.assertEqual(world.placed[1][2], 2.0)
        finally:
            await e.rt.manager.shutdown()

    # 9. Confirmed win completes the sequence once
    async def test_09_confirmed_win_completes_sequence_once(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))
        world = e.world("u")

        # Sequence is at step 1 in SETTLEMENT_UNKNOWN
        seq = MartingaleSequenceRecord(
            sequence_id="seq_win_comp",
            user_id="u",
            mode="demo",
            asset="EURUSD_otc",
            base_stake=1.0,
            current_step=1,
            current_stake=2.0,
            status=MartingaleStatus.SETTLEMENT_UNKNOWN,
            initial_client_ref="ref_init",
            recovery_client_refs=["ref_rec1"],
            initial_broker_trade_id="po_init",
            recovery_broker_trade_ids=["po_rec1"],
            direction="CALL",
        )
        await e.repo.save_martingale_sequence(seq)

        trade = TradeRecord(
            user_id="u",
            client_ref="ref_rec1",
            mode="demo",
            asset="EURUSD_otc",
            direction="CALL",
            stake=2.0,
            payout=85,
            expiry_seconds=60,
            status="unknown",
            broker_trade_id="po_rec1",
            meta={"sequence_id": "seq_win_comp"},
        )
        await e.repo.insert_trade(trade)

        world.results.append("win")

        await e.rt.manager.start("u")
        w = e.rt.manager._workers["u"]
        self.assertTrue(await wait_until(lambda: w._broker is not None))

        async def check_seq():
            s = await e.repo.get_martingale_sequence("seq_win_comp")
            return s and s.status == MartingaleStatus.COMPLETED_SUCCESS

        self.assertTrue(await wait_async(check_seq, timeout=5.0))
        self.assertEqual(w.stakes.step, 0)
        self.assertEqual(len(world.placed), 0)
        await e.rt.manager.shutdown()

    # 10. Existing draw behaviour is preserved
    async def test_10_existing_draw_behaviour_is_preserved(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))
        world = e.world("u")

        # Part A: Step 0 draw completes sequence break-even
        seq0 = MartingaleSequenceRecord(
            sequence_id="seq_draw_0",
            user_id="u",
            mode="demo",
            asset="EURUSD_otc",
            base_stake=1.0,
            current_step=0,
            current_stake=1.0,
            status=MartingaleStatus.SETTLEMENT_UNKNOWN,
            initial_client_ref="ref_d0",
            initial_broker_trade_id="po_d0",
            direction="CALL",
        )
        await e.repo.save_martingale_sequence(seq0)
        trade0 = TradeRecord(
            user_id="u",
            client_ref="ref_d0",
            mode="demo",
            asset="EURUSD_otc",
            direction="CALL",
            stake=1.0,
            expiry_seconds=60,
            status="unknown",
            broker_trade_id="po_d0",
            meta={"sequence_id": "seq_draw_0"},
        )
        await e.repo.insert_trade(trade0)

        world.results.append("draw")

        await e.rt.manager.start("u")
        w = e.rt.manager._workers["u"]
        self.assertTrue(await wait_until(lambda: w._broker is not None))

        async def check_seq0():
            s = await e.repo.get_martingale_sequence("seq_draw_0")
            return s and s.status == MartingaleStatus.COMPLETED_SUCCESS

        self.assertTrue(await wait_async(check_seq0, timeout=5.0))
        self.assertEqual(w.stakes.step, 0)
        await e.rt.manager.stop("u", drain=False)

        # Part B: Step 1 draw preserves step at 1 and keeps recovery at same stake (2x)
        e2 = Env()
        await e2.add_user("u2")
        await e2.repo.save_settings("u2", TradingSettings(stake_mode="martingale", stake=1.0))
        world2 = e2.world("u2")

        seq1 = MartingaleSequenceRecord(
            sequence_id="seq_draw_1",
            user_id="u2",
            mode="demo",
            asset="EURUSD_otc",
            base_stake=1.0,
            current_step=1,
            current_stake=2.0,
            status=MartingaleStatus.SETTLEMENT_UNKNOWN,
            initial_client_ref="ref_init1",
            recovery_client_refs=["ref_d1"],
            initial_broker_trade_id="po_init1",
            recovery_broker_trade_ids=["po_d1"],
            direction="CALL",
        )
        await e2.repo.save_martingale_sequence(seq1)
        trade1 = TradeRecord(
            user_id="u2",
            client_ref="ref_d1",
            mode="demo",
            asset="EURUSD_otc",
            direction="CALL",
            stake=2.0,
            expiry_seconds=60,
            status="unknown",
            broker_trade_id="po_d1",
            meta={"sequence_id": "seq_draw_1"},
        )
        await e2.repo.insert_trade(trade1)

        world2.results.extend(["draw", "win"])

        await e2.rt.manager.start("u2")
        w2 = e2.rt.manager._workers["u2"]
        self.assertTrue(await wait_until(lambda: w2._broker is not None))

        # Wait until step 1 recovery trade is placed
        self.assertTrue(await wait_until(lambda: len(world2.placed) >= 1, timeout=5.0))
        self.assertEqual(world2.placed[0][2], 2.0)  # preserved at 2.0 stake (step 1)
        self.assertEqual(world2.placed[0][0], "EURUSD_otc")
        self.assertEqual(world2.placed[0][1], "CALL")
        await e2.rt.manager.shutdown()

    # 11. Fixed Stake behaviour is unchanged
    async def test_11_fixed_stake_behaviour_is_unchanged(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="fixed", stake=5.0))
        world = e.world("u")
        world.results.extend(["unknown", "win"])

        try:
            await e.rt.manager.start("u")
            w = e.rt.manager._workers["u"]

            sig = gbot_signal(e, signal_id="s11", asset="EURUSD_otc")
            await e.rt.manager.submit_signal("u", sig)
            self.assertTrue(await wait_until(lambda: len(world.placed) == 1))
            self.assertTrue(await wait_until(lambda: len(w._trackers) == 0))

            # Fixed Stake: no sequence is created
            self.assertIsNone(w._sequence)
            self.assertEqual(w.stakes.step, 0)
            self.assertFalse(w._martingale_active)

            # Next signal is traded with base fixed stake
            sig2 = gbot_signal(e, signal_id="s11_b", asset="EURUSD_otc")
            await e.rt.manager.submit_signal("u", sig2)
            self.assertTrue(await wait_until(lambda: len(world.placed) == 2))
            self.assertEqual(world.placed[1][2], 5.0)  # still base fixed stake $5.0
            self.assertIsNone(w._sequence)
        finally:
            await e.rt.manager.shutdown()
