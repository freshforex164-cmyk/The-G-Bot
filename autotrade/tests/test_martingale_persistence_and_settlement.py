"""Tests for Stage 1: Persistent Martingale State & Settlement Safety.
Verifies all 15 required scenarios offline using FakeBroker and in-memory persistence.
"""
import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from .fakes import Env, FakeBroker, wait_until
from .test_signal_follow import gbot_signal
from ..trading.broker import TradeOutcome
from ..trading.models import Decision, MartingaleSequenceRecord, MartingaleStatus, TradingSettings
from ..trading.worker import StakeTracker


class MartingalePersistenceAndSettlementTests(unittest.IsolatedAsyncioTestCase):
    async def test_01_initial_trade_loss_advances_to_step_1(self):
        """1. Initial trade loss advances sequence to Step 1 in DB and triggers 2x stake."""
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))
        world = e.world("u")
        world.results.extend(["loss", "win"])

        try:
            await e.rt.manager.start("u")
            w = e.rt.manager._workers["u"]
            sig = gbot_signal(e, signal_id="s1", asset="EURUSD_otc")
            await e.rt.manager.submit_signal("u", sig)

            # Wait until initial trade loss settles and recovery step 1 trade is placed
            self.assertTrue(await wait_until(lambda: len(world.placed) >= 2))
            self.assertEqual(world.placed[0][2], 1.0)  # Initial stake
            self.assertEqual(world.placed[1][2], 2.0)  # Step 1 stake (2x base)

            # Verify persistent record in repository
            active_seq = await e.repo.get_active_martingale_sequence("u", mode="demo")
            self.assertIsNotNone(active_seq)
            self.assertEqual(active_seq.current_step, 1)
            self.assertEqual(active_seq.asset, "EURUSD_otc")
        finally:
            await e.rt.manager.shutdown()

    async def test_02_first_recovery_loss_advances_to_step_2(self):
        """2. First recovery loss advances sequence to Step 2 in DB and triggers 4x stake."""
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))
        world = e.world("u")
        world.results.extend(["loss", "loss", "win"])

        try:
            await e.rt.manager.start("u")
            sig = gbot_signal(e, signal_id="s2", asset="EURUSD_otc")
            await e.rt.manager.submit_signal("u", sig)

            # Wait until initial loss, step 1 loss, and step 2 recovery are placed
            self.assertTrue(await wait_until(lambda: len(world.placed) >= 3))
            self.assertEqual(world.placed[0][2], 1.0)
            self.assertEqual(world.placed[1][2], 2.0)
            self.assertEqual(world.placed[2][2], 4.0)

            active_seq = await e.repo.get_active_martingale_sequence("u", mode="demo")
            self.assertIsNotNone(active_seq)
            self.assertEqual(active_seq.current_step, 2)
        finally:
            await e.rt.manager.shutdown()

    async def test_03_second_recovery_loss_terminates_sequence(self):
        """3. Second recovery loss terminates sequence as COMPLETED_LOSS and resets to base."""
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))
        world = e.world("u")
        world.results.extend(["loss", "loss", "loss"])

        try:
            await e.rt.manager.start("u")
            w = e.rt.manager._workers["u"]
            sig = gbot_signal(e, signal_id="s3", asset="EURUSD_otc")
            await e.rt.manager.submit_signal("u", sig)

            # Sequence runs 3 trades (1.0, 2.0, 4.0) and then completes
            self.assertTrue(await wait_until(lambda: len(world.placed) == 3 and not w._martingale_active))
            self.assertEqual([p[2] for p in world.placed], [1.0, 2.0, 4.0])
            self.assertEqual(w.stakes.step, 0)

            # Active sequence should be cleared
            active = await e.repo.get_active_martingale_sequence("u", mode="demo")
            self.assertIsNone(active)

            # Sequence in DB should be marked COMPLETED_LOSS
            all_seqs = list(e.repo.martingale_sequences.values())
            self.assertTrue(any(s.status == MartingaleStatus.COMPLETED_LOSS for s in all_seqs))
        finally:
            await e.rt.manager.shutdown()

    async def test_04_win_resets_sequence_correctly(self):
        """4. A win on any step marks sequence COMPLETED_SUCCESS and resets progression."""
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))
        world = e.world("u")
        world.results.extend(["loss", "win"])

        try:
            await e.rt.manager.start("u")
            w = e.rt.manager._workers["u"]
            sig = gbot_signal(e, signal_id="s4", asset="EURUSD_otc")
            await e.rt.manager.submit_signal("u", sig)

            self.assertTrue(await wait_until(lambda: len(world.placed) == 2 and not w._martingale_active))
            self.assertEqual(w.stakes.step, 0)
            self.assertIsNone(w._sequence)

            all_seqs = list(e.repo.martingale_sequences.values())
            self.assertTrue(any(s.status == MartingaleStatus.COMPLETED_SUCCESS for s in all_seqs))
        finally:
            await e.rt.manager.shutdown()

    async def test_05_unknown_outcome_preserves_current_step(self):
        """5. Unknown outcome preserves current step in StakeTracker and sequence."""
        s = TradingSettings(stake_mode="martingale", stake=1.0)
        t = StakeTracker()
        t.sync(s)

        # Step 0 trade loses -> step becomes 1
        t.record(s, "loss")
        self.assertEqual(t.step, 1)

        # Broker returns unknown / timeout -> step MUST be preserved
        t.record(s, "unknown")
        self.assertEqual(t.step, 1)

        # Confirmed loss on step 1 -> step becomes 2
        t.record(s, "loss")
        self.assertEqual(t.step, 2)

        # Another unknown -> step still 2
        t.record(s, "unknown")
        self.assertEqual(t.step, 2)

    async def test_06_broker_timeout_does_not_create_recovery_order(self):
        """6. Broker timeout does not create a recovery order and holds sequence in SETTLEMENT_UNKNOWN."""
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))
        world = e.world("u")
        # Script outcome to return unknown
        world.default_result = "unknown"
        world.results.append("unknown")

        try:
            await e.rt.manager.start("u")
            w = e.rt.manager._workers["u"]
            sig = gbot_signal(e, signal_id="s6", asset="EURUSD_otc")
            await e.rt.manager.submit_signal("u", sig)

            # Trade is placed
            self.assertTrue(await wait_until(lambda: len(world.placed) == 1))
            # Wait for outcome tracking to complete
            self.assertTrue(await wait_until(lambda: len(w._trackers) == 0))

            # Crucial check: NO recovery order is placed!
            self.assertEqual(len(world.placed), 1)

            # Sequence in DB is SETTLEMENT_UNKNOWN
            seq = await e.repo.get_active_martingale_sequence("u", mode="demo")
            self.assertIsNotNone(seq)
            self.assertEqual(seq.status, MartingaleStatus.SETTLEMENT_UNKNOWN)
            self.assertFalse(seq.recovery_pending)
        finally:
            await e.rt.manager.shutdown()

    async def test_07_confirmed_settlement_resumes_correct_progression(self):
        """7. Confirmed settlement through bounded reconciliation resumes progression."""
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))
        world = e.world("u")

        # Initial call raises timeout, then reconciliation succeeds with loss
        call_count = 0
        async def scripted_outcome(trade_id, timeout):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise TimeoutError("broker timeout")
            return TradeOutcome("loss", -1.0)

        try:
            await e.rt.manager.start("u")
            with patch.object(FakeBroker, "outcome", side_effect=scripted_outcome):
                sig = gbot_signal(e, signal_id="s7", asset="EURUSD_otc")
                await e.rt.manager.submit_signal("u", sig)

                # Reconciled loss advances to Step 1 recovery trade (2.0)
                self.assertTrue(await wait_until(lambda: len(world.placed) >= 2))
                self.assertEqual(world.placed[0][2], 1.0)
                self.assertEqual(world.placed[1][2], 2.0)
        finally:
            await e.rt.manager.shutdown()

    async def test_08_restart_during_step_1_restores_step_1(self):
        """8. Restart during Step 1 restores Step 1 from database."""
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))

        # Seed an active Martingale sequence in DB at Step 1 (RECOVERY_PENDING)
        seq = MartingaleSequenceRecord(
            sequence_id="seq_step1_restart",
            user_id="u",
            mode="demo",
            asset="EURUSD_otc",
            base_stake=1.0,
            current_step=1,
            current_stake=2.0,
            status=MartingaleStatus.RECOVERY_PENDING,
            initial_client_ref="ref_init",
            recovery_pending=True,
            direction="CALL",
        )
        await e.repo.save_martingale_sequence(seq)

        world = e.world("u")
        world.gate = asyncio.Event()
        world.results.append("win")

        try:
            await e.rt.manager.start("u")
            w = e.rt.manager._workers["u"]

            # Wait until recovery trade is placed
            self.assertTrue(await wait_until(lambda: len(world.placed) >= 1))
            self.assertEqual(world.placed[0][2], 2.0)
            self.assertEqual(world.placed[0][0], "EURUSD_otc")
            self.assertEqual(w.stakes.step, 1)
            self.assertEqual(w._selected_asset, "EURUSD_otc")
            self.assertTrue(w._martingale_active)

            world.gate.set()
            self.assertTrue(await wait_until(lambda: not w._martingale_active))
        finally:
            world.gate.set()
            await e.rt.manager.shutdown()

    async def test_09_restart_during_step_2_restores_step_2(self):
        """9. Restart during Step 2 restores Step 2 from database."""
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))

        # Seed an active Martingale sequence in DB at Step 2
        seq = MartingaleSequenceRecord(
            sequence_id="seq_step2_restart",
            user_id="u",
            mode="demo",
            asset="GBPUSD_otc",
            base_stake=1.0,
            current_step=2,
            current_stake=4.0,
            status=MartingaleStatus.RECOVERY_PENDING,
            initial_client_ref="ref_init",
            recovery_client_refs=["ref_rec1"],
            recovery_pending=True,
            direction="PUT",
        )
        await e.repo.save_martingale_sequence(seq)

        world = e.world("u")
        world.gate = asyncio.Event()
        world.results.append("win")

        try:
            await e.rt.manager.start("u")
            w = e.rt.manager._workers["u"]

            self.assertTrue(await wait_until(lambda: len(world.placed) >= 1))
            self.assertEqual(world.placed[0][2], 4.0)
            self.assertEqual(world.placed[0][0], "GBPUSD_otc")
            self.assertEqual(world.placed[0][1], "PUT")
            self.assertEqual(w.stakes.step, 2)
            self.assertEqual(w._selected_asset, "GBPUSD_otc")

            world.gate.set()
            self.assertTrue(await wait_until(lambda: not w._martingale_active))
        finally:
            world.gate.set()
            await e.rt.manager.shutdown()

    async def test_10_restart_with_open_trade_does_not_duplicate_order(self):
        """10. Restart with an open trade adopts it and does not duplicate the order."""
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))

        from ..trading.models import TradeRecord
        rec = TradeRecord(
            user_id="u",
            client_ref="ref_open_crash",
            mode="demo",
            asset="EURUSD_otc",
            direction="CALL",
            stake=1.0,
            expiry_seconds=60,
            status="open",
            broker_trade_id="po_open_1",
            meta={"sequence_id": "seq_open_test", "stake_step": 0},
        )
        await e.repo.insert_trade(rec)

        world = e.world("u")
        world.results.append("win")

        try:
            await e.rt.manager.start("u")
            w = e.rt.manager._workers["u"]

            # Wait for adopted trade to track and settle
            async def trade_settled():
                trades = await e.repo.recent_trades("u", 1)
                return len(trades) > 0 and trades[0].status == "settled"

            self.assertTrue(await wait_until(lambda: len(w._trackers) > 0 or len(world.placed) == 0, timeout=1.0))
            from .fakes import wait_async
            self.assertTrue(await wait_async(trade_settled, timeout=3.0))

            # No new broker.place order should have been called on startup
            self.assertEqual(len(world.placed), 0)

            recent = await e.repo.recent_trades("u", 1)
            self.assertEqual(recent[0].status, "settled")
            self.assertEqual(recent[0].outcome, "win")
        finally:
            await e.rt.manager.shutdown()

    async def test_11_stop_during_recovery_preserves_sequence(self):
        """11. Stop during recovery pauses sequence and preserves it in DB."""
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))
        world = e.world("u")
        world.gate = asyncio.Event()  # Hold first trade open
        world.results.append("loss")

        try:
            await e.rt.manager.start("u")
            w = e.rt.manager._workers["u"]
            sig = gbot_signal(e, signal_id="s11", asset="EURUSD_otc")
            await e.rt.manager.submit_signal("u", sig)

            self.assertTrue(await wait_until(lambda: len(world.placed) == 1))

            # Request stop while trade is still in progress
            w.request_stop(drain=True)

            # Release gate so trade settles as loss
            world.gate.set()

            # Now wait for stop to complete
            await e.rt.manager.stop("u")

            # Sequence should NOT place the next recovery trade because worker is stopping
            await asyncio.sleep(0.1)
            self.assertEqual(len(world.placed), 1)

            # Sequence in DB is preserved as PAUSED or RECOVERY_PENDING
            active = await e.repo.get_active_martingale_sequence("u", mode="demo")
            self.assertIsNotNone(active)
            self.assertIn(active.status, (MartingaleStatus.PAUSED, MartingaleStatus.RECOVERY_PENDING))
            self.assertEqual(active.current_step, 1)
        finally:
            await e.rt.manager.shutdown()

    async def test_12_starting_again_resumes_correctly(self):
        """12. Starting again resumes from the persisted Martingale state and locks asset."""
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))

        # Sequence paused at Step 1
        seq = MartingaleSequenceRecord(
            sequence_id="seq_resume_test",
            user_id="u",
            mode="demo",
            asset="EURUSD_otc",
            base_stake=1.0,
            current_step=1,
            current_stake=2.0,
            status=MartingaleStatus.PAUSED,
            initial_client_ref="ref_prev",
            recovery_pending=True,
            direction="CALL",
        )
        await e.repo.save_martingale_sequence(seq)

        world = e.world("u")
        world.results.append("win")

        try:
            await e.rt.manager.start("u")
            w = e.rt.manager._workers["u"]

            # Resumes with recovery trade at 2x stake
            self.assertTrue(await wait_until(lambda: len(world.placed) >= 1))
            self.assertEqual(world.placed[0][2], 2.0)
            self.assertEqual(world.placed[0][0], "EURUSD_otc")
        finally:
            await e.rt.manager.shutdown()

    async def test_13_concurrent_workers_cannot_submit_same_recovery_step(self):
        """13. Concurrent tasks cannot submit duplicate recovery steps for the same sequence."""
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))
        world = e.world("u")

        try:
            await e.rt.manager.start("u")
            w = e.rt.manager._workers["u"]

            # Create an active sequence that already has RECOVERY_TRADE_OPEN
            w._sequence = MartingaleSequenceRecord(
                sequence_id="seq_dup_guard",
                user_id="u",
                mode="demo",
                asset="EURUSD_otc",
                base_stake=1.0,
                current_step=1,
                current_stake=2.0,
                status=MartingaleStatus.RECOVERY_TRADE_OPEN,
                recovery_pending=False,
                direction="CALL",
            )
            w._recovery_pending = (
                Decision("EURUSD_otc", "CALL", 60, "test", {"martingale_recovery": True, "sequence_id": "seq_dup_guard"}),
                {"ref": "ref_1"},
            )

            # Call _process_recovery; it must refuse duplicate order submission
            broker = w._broker
            await w._process_recovery(broker)
            self.assertEqual(len(world.placed), 0)
        finally:
            await e.rt.manager.shutdown()

    async def test_14_repeated_settlement_events_do_not_double_count(self):
        """14. Repeated settlement callbacks do not double count PnL or advance steps twice."""
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))

        from ..trading.models import TradeRecord
        # Trade already settled as loss in DB
        rec = TradeRecord(
            user_id="u",
            client_ref="ref_settled_test",
            mode="demo",
            asset="EURUSD_otc",
            direction="CALL",
            stake=1.0,
            expiry_seconds=60,
            status="settled",
            outcome="loss",
            profit=-1.0,
            meta={"sequence_id": "seq_double_settle", "stake_step": 0},
        )
        await e.repo.insert_trade(rec)

        try:
            await e.rt.manager.start("u")
            w = e.rt.manager._workers["u"]
            w._sequence = MartingaleSequenceRecord(
                sequence_id="seq_double_settle",
                user_id="u",
                mode="demo",
                asset="EURUSD_otc",
                base_stake=1.0,
                current_step=1,
                accumulated_pnl=-1.0,
            )

            # Trigger duplicate settlement tracking for the same ref
            await w._track(
                w._broker,
                "ref_settled_test",
                "po_123",
                stake=1.0,
                payout=85,
                timeout=10,
                info={"mode": "demo", "asset": "EURUSD_otc", "stake_step": 0},
            )

            # Accumulated PnL must NOT be subtracted again
            self.assertEqual(w._sequence.accumulated_pnl, -1.0)
        finally:
            await e.rt.manager.shutdown()

    async def test_15_fixed_stake_remains_unaffected(self):
        """15. Fixed Stake operates independently without creating or modifying Martingale sequences."""
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="fixed", stake=3.0))
        world = e.world("u")
        world.results.extend(["loss", "win", "loss"])

        try:
            await e.rt.manager.start("u")
            w = e.rt.manager._workers["u"]

            for i in range(3):
                sig = gbot_signal(e, signal_id=f"fixed_{i}", asset="EURUSD_otc")
                await e.rt.manager.submit_signal("u", sig)
                self.assertTrue(await wait_until(lambda: len(world.placed) == i + 1 and not w.open_count))

            # All trades used exactly 3.0 stake
            self.assertEqual([p[2] for p in world.placed], [3.0, 3.0, 3.0])
            self.assertEqual(w.stakes.step, 0)
            self.assertFalse(w._martingale_active)

            # No active Martingale sequences were created
            active = await e.repo.get_active_martingale_sequence("u", mode="demo")
            self.assertIsNone(active)
        finally:
            await e.rt.manager.shutdown()
