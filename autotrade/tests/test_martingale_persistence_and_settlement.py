"""Tests for Original Stage 2: Martingale and Fixed Stake Lifecycle Verification.

Covers:
1. Initial Martingale trade.
2. First recovery (step 1 = 2x).
3. Second recovery (step 2 = 4x).
4. Final loss termination (step 2 loss -> COMPLETED_LOSS, reset to base).
5. Successful win termination (win -> COMPLETED_SUCCESS, reset to base).
6. Draw handling (step 0 draw completes break-even; step > 0 draw keeps step).
7. Unknown settlement preservation (timeout/unknown -> SETTLEMENT_UNKNOWN, step preserved).
8. Concurrent recovery prevention.
9. Recovery idempotency.
10. Restart during each Martingale state.
11. Stop during an open Martingale trade.
12. Start after unresolved settlement.
13. Fixed Stake after a loss.
14. Fixed Stake after a win.
15. Fixed Stake after a draw.
16. Fixed Stake restart.
17. Fixed Stake isolation from Martingale state.
18. Concurrent workers attempting the same sequence.
19. Repeated settlement callbacks.
20. Token reservation and settlement consistency.
"""
import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from ..trading.models import (
    DEMO,
    LIVE,
    Decision,
    MartingaleSequenceRecord,
    MartingaleStatus,
    TradeRecord,
    TradingSettings,
)
from ..trading.worker import StakeTracker, UserWorker
from datetime import timedelta
from .fakes import Env, wait_until

def gbot_signal(env, signal_id="sig1", asset="EURUSD_otc", direction="CALL", valid_for=10.0):
    return Decision(asset=asset, direction=direction, expiry_seconds=60, reason="UP_CONTINUATION_BUY",
                    signal_id=signal_id, valid_until=env.clock.utcnow() + timedelta(seconds=valid_for))


class MartingaleAndFixedStakeLifecycleTests(unittest.IsolatedAsyncioTestCase):

    # 1. Initial Martingale trade
    async def test_01_initial_martingale_trade(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))
        world = e.world("u")
        world.gate = asyncio.Event()  # keep open

        try:
            await e.rt.manager.start("u")
            w = e.rt.manager._workers["u"]
            sig = gbot_signal(e, signal_id="s1", asset="EURUSD_otc")
            await e.rt.manager.submit_signal("u", sig)
            self.assertTrue(await wait_until(lambda: len(world.placed) == 1))

            # Sequence must be saved in DB with INITIAL_TRADE_OPEN and step 0
            active_seq = await e.repo.get_active_martingale_sequence("u", "demo")
            self.assertIsNotNone(active_seq)
            self.assertEqual(active_seq.current_step, 0)
            self.assertEqual(active_seq.current_stake, 1.0)
            self.assertEqual(active_seq.status, MartingaleStatus.INITIAL_TRADE_OPEN)
            self.assertEqual(active_seq.asset, "EURUSD_otc")
            world.gate.set()
        finally:
            await e.rt.manager.shutdown()

    # 2. First recovery
    async def test_02_first_recovery_loss_advances_to_step_1(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))
        world = e.world("u")
        world.results.extend(["loss", "win"])

        try:
            await e.rt.manager.start("u")
            w = e.rt.manager._workers["u"]
            sig = gbot_signal(e, signal_id="s2", asset="EURUSD_otc")
            await e.rt.manager.submit_signal("u", sig)

            # First trade loses, step advances to 1, triggers 2x recovery trade
            self.assertTrue(await wait_until(lambda: len(world.placed) >= 2))
            self.assertEqual(world.placed[0][2], 1.0)
            self.assertEqual(world.placed[1][2], 2.0)
            self.assertEqual(world.placed[1][1], world.placed[0][1])

            seq = await e.repo.get_martingale_sequence(w._sequence.sequence_id if w._sequence else "dummy")
            # After recovery placed and won, sequence completes
            self.assertTrue(await wait_until(lambda: w.stakes.step == 0))
        finally:
            await e.rt.manager.shutdown()

    # 3. Second recovery
    async def test_03_second_recovery_loss_advances_to_step_2(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))
        world = e.world("u")
        world.results.extend(["loss", "loss", "win"])

        try:
            await e.rt.manager.start("u")
            sig = gbot_signal(e, signal_id="s3", asset="EURUSD_otc")
            await e.rt.manager.submit_signal("u", sig)

            # Wait for 3 trades: 1x (loss) -> 2x (loss) -> 4x (win)
            self.assertTrue(await wait_until(lambda: len(world.placed) == 3))
            self.assertEqual(world.placed[0][2], 1.0)
            self.assertEqual(world.placed[1][2], 2.0)
            self.assertEqual(world.placed[2][2], 4.0)
            self.assertEqual(world.placed[2][1], world.placed[0][1])
        finally:
            await e.rt.manager.shutdown()

    # 4. Final loss termination
    async def test_04_final_loss_termination_completes_sequence(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))
        world = e.world("u")
        world.results.extend(["loss", "loss", "loss"])

        try:
            await e.rt.manager.start("u")
            w = e.rt.manager._workers["u"]
            sig = gbot_signal(e, signal_id="s4", asset="EURUSD_otc")
            await e.rt.manager.submit_signal("u", sig)

            # Wait for all 3 steps to settle
            self.assertTrue(await wait_until(lambda: len(world.placed) == 3))
            self.assertTrue(await wait_until(lambda: w._sequence is None))

            # Sequence terminated as COMPLETED_LOSS in DB
            all_seqs = list(e.repo.martingale_sequences.values())
            self.assertEqual(len(all_seqs), 1)
            final_seq = all_seqs[0]
            self.assertEqual(final_seq.status, MartingaleStatus.COMPLETED_LOSS)
            self.assertEqual(final_seq.accumulated_pnl, -7.0)
            self.assertEqual(w.stakes.step, 0)
        finally:
            await e.rt.manager.shutdown()

    # 5. Successful win termination
    async def test_05_successful_win_terminates_sequence(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))
        world = e.world("u")
        world.results.extend(["loss", "win"])

        try:
            await e.rt.manager.start("u")
            w = e.rt.manager._workers["u"]
            sig = gbot_signal(e, signal_id="s5", asset="EURUSD_otc")
            await e.rt.manager.submit_signal("u", sig)

            self.assertTrue(await wait_until(lambda: len(world.placed) == 2))
            self.assertTrue(await wait_until(lambda: w._sequence is None))

            all_seqs = list(e.repo.martingale_sequences.values())
            self.assertEqual(len(all_seqs), 1)
            final_seq = all_seqs[0]
            self.assertEqual(final_seq.status, MartingaleStatus.COMPLETED_SUCCESS)
            self.assertGreater(final_seq.accumulated_pnl, -1.0)
            self.assertEqual(w.stakes.step, 0)
        finally:
            await e.rt.manager.shutdown()

    # 6. Draw handling
    async def test_06_draw_handling_preserves_step_and_break_even_settlement(self):
        # Case A: Step 0 draw completes sequence break-even and stays at step 0
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))
        world = e.world("u")
        world.results.append("draw")

        try:
            await e.rt.manager.start("u")
            w = e.rt.manager._workers["u"]
            sig = gbot_signal(e, signal_id="s6a", asset="EURUSD_otc")
            await e.rt.manager.submit_signal("u", sig)

            self.assertTrue(await wait_until(lambda: len(world.placed) == 1))
            self.assertTrue(await wait_until(lambda: w._sequence is None))
            self.assertEqual(w.stakes.step, 0)

            all_seqs = list(e.repo.martingale_sequences.values())
            self.assertEqual(len(all_seqs), 1)
            self.assertEqual(all_seqs[0].status, MartingaleStatus.COMPLETED_SUCCESS)
            self.assertEqual(all_seqs[0].accumulated_pnl, 0.0)
            self.assertEqual(all_seqs[0].last_confirmed_outcome, "draw")
        finally:
            await e.rt.manager.shutdown()

        # Case B: Step 1 draw keeps step 1 and places recovery at step 1
        e2 = Env()
        await e2.add_user("u2")
        await e2.repo.save_settings("u2", TradingSettings(stake_mode="martingale", stake=1.0))
        world2 = e2.world("u2")
        world2.results.extend(["loss", "draw", "win"])

        try:
            await e2.rt.manager.start("u2")
            w2 = e2.rt.manager._workers["u2"]
            sig2 = gbot_signal(e2, signal_id="s6b", asset="EURUSD_otc")
            await e2.rt.manager.submit_signal("u2", sig2)

            # Wait for 3 trades: 1x (loss) -> 2x (draw, keeps step 1) -> 2x (win)
            self.assertTrue(await wait_until(lambda: len(world2.placed) == 3))
            self.assertEqual(world2.placed[0][2], 1.0)
            self.assertEqual(world2.placed[1][2], 2.0)
            self.assertEqual(world2.placed[2][2], 2.0)
            self.assertTrue(await wait_until(lambda: w2._sequence is None))
            self.assertEqual(w2.stakes.step, 0)
        finally:
            await e2.rt.manager.shutdown()

    # 7. Unknown settlement preservation
    async def test_07_unknown_settlement_preserves_sequence_without_escalation(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))
        world = e.world("u")
        world.default_result = "unknown"
        world.results.append("unknown")

        try:
            await e.rt.manager.start("u")
            w = e.rt.manager._workers["u"]
            sig = gbot_signal(e, signal_id="s7", asset="EURUSD_otc")
            await e.rt.manager.submit_signal("u", sig)

            self.assertTrue(await wait_until(lambda: len(world.placed) == 1))
            self.assertTrue(await wait_until(lambda: len(w._trackers) == 0))

            # Sequence must be held in SETTLEMENT_UNKNOWN, step preserved at 0
            self.assertIsNotNone(w._sequence)
            self.assertEqual(w._sequence.status, MartingaleStatus.SETTLEMENT_UNKNOWN)
            self.assertEqual(w.stakes.step, 0)

            # No recovery order placed
            self.assertEqual(len(world.placed), 1)
        finally:
            await e.rt.manager.shutdown()

    # 8. Concurrent recovery prevention
    async def test_08_concurrent_recovery_prevention(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))
        world = e.world("u")

        try:
            await e.rt.manager.start("u")
            w = e.rt.manager._workers["u"]

            # Sequence is already in RECOVERY_TRADE_OPEN
            w._sequence = MartingaleSequenceRecord(
                sequence_id="seq_conc_prev",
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
                Decision("EURUSD_otc", "CALL", 60, "test", {"martingale_recovery": True, "sequence_id": "seq_conc_prev"}),
                {"ref": "ref_conc"},
            )

            await w._process_recovery(w._broker)
            self.assertEqual(len(world.placed), 0)
        finally:
            await e.rt.manager.shutdown()

    # 9. Recovery idempotency
    async def test_09_recovery_idempotency_prevents_duplicate_orders(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))
        world = e.world("u")
        world.gate = asyncio.Event()

        try:
            await e.rt.manager.start("u")
            w = e.rt.manager._workers["u"]

            seq = MartingaleSequenceRecord(
                sequence_id="seq_idemp",
                user_id="u",
                mode="demo",
                asset="EURUSD_otc",
                base_stake=1.0,
                current_step=1,
                current_stake=2.0,
                status=MartingaleStatus.RECOVERY_PENDING,
                recovery_pending=True,
                direction="CALL",
            )
            await e.repo.save_martingale_sequence(seq)
            w._sequence = seq

            dec = Decision("EURUSD_otc", "CALL", 60, "test", {
                "martingale_recovery": True,
                "sequence_id": "seq_idemp",
                "mrvc_approved_at": e.clock.utcnow().timestamp(),
            })
            w._recovery_pending = (dec, {"ref": "ref_idemp", "asset_id": "EURUSD_otc", "direction": "CALL"})

            self.assertTrue(await wait_until(lambda: w._broker is not None))
            # First recovery process submits the order
            await w._process_recovery(w._broker)
            self.assertEqual(len(world.placed), 1)

            # Second recovery process invocation while trade is open must NOT place another order
            w._recovery_pending = (dec, {"ref": "ref_idemp2", "asset_id": "EURUSD_otc", "direction": "CALL"})
            await w._process_recovery(w._broker)
            self.assertEqual(len(world.placed), 1)
            world.gate.set()
        finally:
            await e.rt.manager.shutdown()

    # 10. Restart during each Martingale state
    async def test_10_restart_during_each_martingale_state(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))
        world = e.world("u")

        # State A: Step 1 RECOVERY_PENDING restores step 1 and places recovery at 2x stake
        seq1 = MartingaleSequenceRecord(
            sequence_id="seq_state_a",
            user_id="u",
            mode="demo",
            asset="EURUSD_otc",
            base_stake=1.0,
            current_step=1,
            current_stake=2.0,
            status=MartingaleStatus.RECOVERY_PENDING,
            recovery_pending=True,
            direction="CALL",
        )
        await e.repo.save_martingale_sequence(seq1)

        await e.rt.manager.start("u")
        w = e.rt.manager._workers["u"]
        self.assertTrue(await wait_until(lambda: w.stakes.step == 1))
        self.assertEqual(w._selected_asset, "EURUSD_otc")
        self.assertTrue(await wait_until(lambda: len(world.placed) >= 1))
        self.assertEqual(world.placed[0][2], 2.0)
        await e.rt.manager.stop("u", drain=False)

        # State B: Step 2 RECOVERY_PENDING restores step 2 and places recovery at 4x stake
        seq2 = MartingaleSequenceRecord(
            sequence_id="seq_state_b",
            user_id="u",
            mode="demo",
            asset="GBPUSD_otc",
            base_stake=1.0,
            current_step=2,
            current_stake=4.0,
            status=MartingaleStatus.RECOVERY_PENDING,
            recovery_pending=True,
            direction="PUT",
        )
        await e.repo.save_martingale_sequence(seq2)

        await e.rt.manager.start("u")
        w2 = e.rt.manager._workers["u"]
        self.assertTrue(await wait_until(lambda: w2.stakes.step == 2))
        self.assertEqual(w2._selected_asset, "GBPUSD_otc")
        self.assertTrue(await wait_until(lambda: len(world.placed) >= 2))
        self.assertEqual(world.placed[1][2], 4.0)
        await e.rt.manager.stop("u", drain=False)

    # 11. Stop during an open Martingale trade
    async def test_11_stop_during_open_martingale_trade_pauses_safely(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))
        world = e.world("u")
        world.gate = asyncio.Event()
        world.results.append("loss")

        try:
            await e.rt.manager.start("u")
            w = e.rt.manager._workers["u"]
            sig = gbot_signal(e, signal_id="s11", asset="EURUSD_otc")
            await e.rt.manager.submit_signal("u", sig)
            self.assertTrue(await wait_until(lambda: len(world.placed) == 1))

            # Stop worker while trade is open
            w.request_stop(drain=True)
            world.gate.set()  # Allow trade to settle

            self.assertTrue(await wait_until(lambda: len(w._trackers) == 0))

            # Sequence must be PAUSED in DB, recovery_pending=True
            seq = await e.repo.get_martingale_sequence(w._sequence.sequence_id)
            self.assertEqual(seq.status, MartingaleStatus.PAUSED)
            self.assertTrue(seq.recovery_pending)
            self.assertEqual(seq.current_step, 1)

            # No recovery order submitted while stopped
            self.assertEqual(len(world.placed), 1)
        finally:
            await e.rt.manager.shutdown()

    # 12. Start after unresolved settlement
    async def test_12_start_after_unresolved_settlement(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))
        world = e.world("u")

        # Trade left in DB as unknown
        rec = TradeRecord(
            user_id="u",
            client_ref="ref_unres",
            mode="demo",
            asset="EURUSD_otc",
            direction="CALL",
            stake=1.0,
            expiry_seconds=60,
            status="unknown",
            broker_trade_id="po_unres_1",
            meta={"sequence_id": "seq_unres"},
        )
        await e.repo.insert_trade(rec)

        seq = MartingaleSequenceRecord(
            sequence_id="seq_unres",
            user_id="u",
            mode="demo",
            asset="EURUSD_otc",
            base_stake=1.0,
            current_step=0,
            current_stake=1.0,
            status=MartingaleStatus.SETTLEMENT_UNKNOWN,
            initial_client_ref="ref_unres",
            direction="CALL",
        )
        await e.repo.save_martingale_sequence(seq)

        # Broker outcome reconciliation confirms loss
        world.results.append("loss")

        await e.rt.manager.start("u")
        w = e.rt.manager._workers["u"]

        # Worker reconciled the loss, advanced sequence to step 1, and scheduled recovery
        self.assertTrue(await wait_until(lambda: w.stakes.step == 1))
        self.assertTrue(await wait_until(lambda: len(world.placed) >= 1))
        self.assertEqual(world.placed[0][2], 2.0)
        await e.rt.manager.shutdown()

    # 13. Fixed Stake after a loss
    async def test_13_fixed_stake_after_loss(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="fixed", stake=5.0))
        world = e.world("u")
        world.results.extend(["loss", "loss"])

        try:
            await e.rt.manager.start("u")
            w = e.rt.manager._workers["u"]

            sig1 = gbot_signal(e, signal_id="f1", asset="EURUSD_otc")
            await e.rt.manager.submit_signal("u", sig1)
            self.assertTrue(await wait_until(lambda: len(world.placed) == 1))
            self.assertTrue(await wait_until(lambda: len(w._trackers) == 0))

            # After loss, step must remain 0 and no sequence created
            self.assertEqual(w.stakes.step, 0)
            self.assertIsNone(w._sequence)
            self.assertEqual(len(e.repo.martingale_sequences), 0)

            # Second signal placed at fixed stake $5.0
            sig2 = gbot_signal(e, signal_id="f2", asset="EURUSD_otc")
            await e.rt.manager.submit_signal("u", sig2)
            self.assertTrue(await wait_until(lambda: len(world.placed) == 2))
            self.assertEqual(world.placed[1][2], 5.0)
        finally:
            await e.rt.manager.shutdown()

    # 14. Fixed Stake after a win
    async def test_14_fixed_stake_after_win(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="fixed", stake=4.0))
        world = e.world("u")
        world.results.extend(["win", "win"])

        try:
            await e.rt.manager.start("u")
            w = e.rt.manager._workers["u"]

            sig = gbot_signal(e, signal_id="fw1", asset="EURUSD_otc")
            await e.rt.manager.submit_signal("u", sig)
            self.assertTrue(await wait_until(lambda: len(world.placed) == 1))
            self.assertTrue(await wait_until(lambda: len(w._trackers) == 0))

            self.assertEqual(w.stakes.step, 0)
            self.assertEqual(world.placed[0][2], 4.0)

            sig2 = gbot_signal(e, signal_id="fw2", asset="EURUSD_otc")
            await e.rt.manager.submit_signal("u", sig2)
            self.assertTrue(await wait_until(lambda: len(world.placed) == 2))
            self.assertEqual(world.placed[1][2], 4.0)
        finally:
            await e.rt.manager.shutdown()

    # 15. Fixed Stake after a draw
    async def test_15_fixed_stake_after_draw(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="fixed", stake=3.5))
        world = e.world("u")
        world.results.extend(["draw", "win"])

        try:
            await e.rt.manager.start("u")
            w = e.rt.manager._workers["u"]

            sig = gbot_signal(e, signal_id="fd1", asset="EURUSD_otc")
            await e.rt.manager.submit_signal("u", sig)
            self.assertTrue(await wait_until(lambda: len(world.placed) == 1))
            self.assertTrue(await wait_until(lambda: len(w._trackers) == 0))

            # Draw leaves step at 0, profit 0.0
            self.assertEqual(w.stakes.step, 0)
            self.assertIsNone(w._sequence)

            sig2 = gbot_signal(e, signal_id="fd2", asset="EURUSD_otc")
            await e.rt.manager.submit_signal("u", sig2)
            self.assertTrue(await wait_until(lambda: len(world.placed) == 2))
            self.assertEqual(world.placed[1][2], 3.5)
        finally:
            await e.rt.manager.shutdown()

    # 16. Fixed Stake restart
    async def test_16_fixed_stake_restart(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="fixed", stake=2.5))

        await e.rt.manager.start("u")
        w = e.rt.manager._workers["u"]
        self.assertEqual(w.settings.stake_mode, "fixed")
        self.assertEqual(w.settings.stake, 2.5)
        self.assertEqual(w.stakes.step, 0)
        self.assertIsNone(w._sequence)

        await e.rt.manager.stop("u", drain=False)

        # Restart
        await e.rt.manager.start("u")
        w2 = e.rt.manager._workers["u"]
        self.assertEqual(w2.settings.stake_mode, "fixed")
        self.assertEqual(w2.settings.stake, 2.5)
        self.assertEqual(w2.stakes.step, 0)
        self.assertIsNone(w2._sequence)
        await e.rt.manager.shutdown()

    # 17. Fixed Stake isolation from Martingale state
    async def test_17_fixed_stake_isolation_from_martingale_state(self):
        e = Env()
        await e.add_user("u")
        # Current settings: Fixed Stake
        await e.repo.save_settings("u", TradingSettings(stake_mode="fixed", stake=2.0))

        # Seed an old Martingale sequence in DB from a previous session
        old_seq = MartingaleSequenceRecord(
            sequence_id="old_martingale_seq",
            user_id="u",
            mode="demo",
            asset="EURUSD_otc",
            base_stake=1.0,
            current_step=1,
            current_stake=2.0,
            status=MartingaleStatus.RECOVERY_PENDING,
            recovery_pending=True,
            direction="CALL",
        )
        await e.repo.save_martingale_sequence(old_seq)

        world = e.world("u")
        world.results.append("loss")

        await e.rt.manager.start("u")
        w = e.rt.manager._workers["u"]

        # Worker must NOT adopt or restore the Martingale sequence
        self.assertIsNone(w._sequence)
        self.assertFalse(w._martingale_active)
        self.assertEqual(w.stakes.step, 0)

        # Signal trades at configured fixed stake $2.0
        sig = gbot_signal(e, signal_id="iso1", asset="GBPUSD_otc")
        await e.rt.manager.submit_signal("u", sig)
        self.assertTrue(await wait_until(lambda: len(world.placed) == 1))
        self.assertEqual(world.placed[0][2], 2.0)
        await e.rt.manager.shutdown()

    # 18. Concurrent workers attempting the same sequence
    async def test_18_concurrent_workers_attempting_same_sequence(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))
        world = e.world("u")

        try:
            await e.rt.manager.start("u")
            w = e.rt.manager._workers["u"]

            seq = MartingaleSequenceRecord(
                sequence_id="seq_conc_workers",
                user_id="u",
                mode="demo",
                asset="EURUSD_otc",
                base_stake=1.0,
                current_step=1,
                current_stake=2.0,
                status=MartingaleStatus.RECOVERY_PENDING,
                recovery_pending=True,
                direction="CALL",
            )
            await e.repo.save_martingale_sequence(seq)
            w._sequence = seq

            dec = Decision("EURUSD_otc", "CALL", 60, "test", {
                "martingale_recovery": True,
                "sequence_id": "seq_conc_workers",
                "mrvc_approved_at": e.clock.utcnow().timestamp(),
            })

            self.assertTrue(await wait_until(lambda: w._broker is not None))
            # Run two concurrent recovery attempts
            w._recovery_pending = (dec, {"ref": "ref_c1", "asset_id": "EURUSD_otc", "direction": "CALL"})
            t1 = asyncio.create_task(w._process_recovery(w._broker))
            t2 = asyncio.create_task(w._process_recovery(w._broker))
            await asyncio.gather(t1, t2)

            # Exactly ONE trade must be submitted
            self.assertEqual(len(world.placed), 1)
        finally:
            await e.rt.manager.shutdown()

    # 19. Repeated settlement callbacks
    async def test_19_repeated_settlement_callbacks_do_not_double_count(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))

        rec = TradeRecord(
            user_id="u",
            client_ref="ref_double_cb",
            mode="demo",
            asset="EURUSD_otc",
            direction="CALL",
            stake=1.0,
            expiry_seconds=60,
            status="settled",
            outcome="loss",
            profit=-1.0,
            meta={"sequence_id": "seq_double_cb", "stake_step": 0},
        )
        await e.repo.insert_trade(rec)

        try:
            await e.rt.manager.start("u")
            w = e.rt.manager._workers["u"]
            w._sequence = MartingaleSequenceRecord(
                sequence_id="seq_double_cb",
                user_id="u",
                mode="demo",
                asset="EURUSD_otc",
                base_stake=1.0,
                current_step=1,
                accumulated_pnl=-1.0,
            )

            # Duplicate tracking call
            await w._track(
                w._broker,
                "ref_double_cb",
                "po_123",
                stake=1.0,
                payout=85,
                timeout=10,
                info={"mode": "demo", "asset": "EURUSD_otc", "stake_step": 0},
            )

            # Accumulated PnL must remain -1.0, not -2.0
            self.assertEqual(w._sequence.accumulated_pnl, -1.0)
        finally:
            await e.rt.manager.shutdown()

    # 20. Token reservation and settlement consistency
    async def test_20_token_reservation_and_settlement_consistency(self):
        e = Env(allow_live=True)
        user = "tg:tok_user"
        await e.add_user(user, kinds=("real",))
        await e.repo.save_settings(user, TradingSettings(stake_mode="martingale", stake=1.0, mode=LIVE, live_confirmed=True))
        await e.rt.manager.update_settings(user, {"mode": "live"}, confirm_live=True)

        tok_svc = e.rt.tokens
        await tok_svc.grant_daily_tokens(user)
        bal_before = await tok_svc.get_balance(user)
        self.assertEqual(bal_before.total_available, 100)

        world = e.world(user)
        world.results.extend(["loss", "win"])

        try:
            await e.rt.manager.start(user)
            sig = gbot_signal(e, signal_id="tok_sig", asset="EURUSD_otc")
            await e.rt.manager.submit_signal(user, sig)

            # Wait for 2 trades: 1x (initial) -> 2x (recovery)
            self.assertTrue(await wait_until(lambda: len(world.placed) == 2))

            # Exactly ONE token reservation (10 tokens for martingale sequence) deducted; recovery does not charge again
            bal_after = await tok_svc.get_balance(user)
            self.assertEqual(bal_after.total_available, 90)
        finally:
            await e.rt.manager.shutdown()
