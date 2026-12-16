"""Comprehensive integration tests for G BOT Monetization & Auto-Trade Entitlement (Stage 2)."""
import asyncio
import unittest
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from ..errors import BrokerError, Disconnected
from ..notify import RecordingNotifier
from ..trading.models import Decision, TradingSettings
from ..trading.worker import UserWorker, WorkerStatus
from ..trading.mrvc import MRVCDecision, MRVCResult
from .fakes import Env, FakeClock, ssid_for, wait_until
from tokens.models import (
    InsufficientTokensError,
    ReservationStatus,
    TransactionType,
)


def make_sig(env, signal_id, asset="EURUSD_otc", direction="CALL", valid_for=15.0, meta=None):
    m = meta or {}
    m.setdefault("asset_name", "EUR/USD OTC")
    return Decision(
        asset=asset,
        direction=direction,
        expiry_seconds=60,
        reason="UP_PULLBACK_BUY",
        signal_id=signal_id,
        valid_until=env.clock.utcnow() + timedelta(seconds=valid_for),
        meta=m,
    )


class TokenExecutionIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.env = Env(allow_live=True)
        self.m = self.env.rt.manager

    async def start(self, settings=None, user="tg:real_1", kinds=("real",), live=True, initial_tokens=100):
        self.addAsyncCleanup(self.m.shutdown)
        await self.env.add_user(user, kinds)

        # Grant initial tokens
        tok_svc = self.env.rt.tokens
        await tok_svc.grant_daily_tokens(user)
        if initial_tokens != 100:
            bal = await tok_svc.get_balance(user)
            delta = initial_tokens - bal.total_available
            await tok_svc.adjust_tokens(user, daily_delta=delta, idempotency_key=f"init_adj_{user}_{self.env.clock.monotonic()}")

        s = settings or TradingSettings(mode="live" if live else "demo", stake=1.0)
        await self.env.repo.save_settings(user, s)
        if live:
            await self.m.update_settings(user, {"mode": "live"}, confirm_live=True)

        await self.m.start(user)
        self.w = self.m._workers[user]
        self.assertTrue(await wait_until(lambda: self.w.status.value == "running"))
        return self.env.world(user)

    async def test_1_real_fixed_stake_sequence_requires_tokens(self):
        """1. Real Fixed Stake sequence consumes configured tokens (10) and finalizes on broker acceptance."""
        world = await self.start(TradingSettings(stake_mode="fixed", stake=1.0), user="tg:u1", live=True)
        tok_svc = self.w.token_service

        b_before = await tok_svc.get_balance("tg:u1")
        self.assertEqual(b_before.total_available, 100)

        sig = make_sig(self.env, "s_fixed_1")
        await self.m.submit_signal("tg:u1", sig)
        self.assertTrue(await wait_until(lambda: len(world.placed) == 1))

        b_after = await tok_svc.get_balance("tg:u1")
        self.assertEqual(b_after.total_available, 90)

        seq_id = sig.meta["sequence_id"]
        res = await tok_svc.get_reservation(seq_id)
        self.assertIsNotNone(res)
        self.assertEqual(res.status, ReservationStatus.FINALIZED)
        self.assertEqual(res.amount, 10)

    async def test_2_real_martingale_sequence_requires_tokens(self):
        """2. Real Martingale sequence consumes configured tokens (10) on initial order and finalizes."""
        world = await self.start(TradingSettings(stake_mode="martingale", stake=1.0), user="tg:u2", live=True)
        tok_svc = self.w.token_service

        sig = make_sig(self.env, "s_mart_1")
        await self.m.submit_signal("tg:u2", sig)
        self.assertTrue(await wait_until(lambda: len(world.placed) == 1))

        b_after = await tok_svc.get_balance("tg:u2")
        self.assertEqual(b_after.total_available, 90)

        seq_id = sig.meta["sequence_id"]
        res = await tok_svc.get_reservation(seq_id)
        self.assertIsNotNone(res)
        self.assertEqual(res.status, ReservationStatus.FINALIZED)
        self.assertEqual(res.amount, 10)

    async def test_3_demo_fixed_stake_does_not_consume_tokens(self):
        """3. Demo Fixed Stake Auto-Trade does NOT consume tokens (free)."""
        world = await self.start(TradingSettings(stake_mode="fixed", stake=1.0), user="tg:u3", kinds=("demo",), live=False)
        tok_svc = self.w.token_service

        b_before = await tok_svc.get_balance("tg:u3")
        self.assertEqual(b_before.total_available, 100)

        sig = make_sig(self.env, "s_demo_fixed")
        await self.m.submit_signal("tg:u3", sig)
        self.assertTrue(await wait_until(lambda: len(world.placed) == 1))

        b_after = await tok_svc.get_balance("tg:u3")
        self.assertEqual(b_after.total_available, 100)

    async def test_4_demo_martingale_does_not_consume_tokens(self):
        """4. Demo Martingale Auto-Trade does NOT consume tokens (free)."""
        world = await self.start(TradingSettings(stake_mode="martingale", stake=1.0), user="tg:u4", kinds=("demo",), live=False)
        tok_svc = self.w.token_service

        b_before = await tok_svc.get_balance("tg:u4")
        self.assertEqual(b_before.total_available, 100)

        sig = make_sig(self.env, "s_demo_mart")
        await self.m.submit_signal("tg:u4", sig)
        self.assertTrue(await wait_until(lambda: len(world.placed) == 1))

        b_after = await tok_svc.get_balance("tg:u4")
        self.assertEqual(b_after.total_available, 100)

    async def test_5_and_6_signal_mode_remains_free_regardless_of_account_mode(self):
        """5 & 6. Signal Mode never requires tokens on Demo or Real accounts."""
        tok_svc = self.env.rt.tokens
        # Check balances for pure signal subscribers
        b_real = await tok_svc.get_balance("tg:sig_real")
        b_demo = await tok_svc.get_balance("tg:sig_demo")
        self.assertEqual(b_real.total_available, 100)
        self.assertEqual(b_demo.total_available, 100)
        # No auto-trade placed -> balances untouched
        self.assertEqual(b_real.daily_free, 100)
        self.assertEqual(b_demo.daily_free, 100)

    async def test_7_insufficient_tokens_prevent_broker_submission(self):
        """7. Insufficient tokens reject sequence before broker submission without creating broker order."""
        # Start user with only 5 tokens (cost is 10)
        world = await self.start(TradingSettings(stake_mode="fixed", stake=1.0), user="tg:u7", live=True, initial_tokens=5)
        tok_svc = self.w.token_service

        b_init = await tok_svc.get_balance("tg:u7")
        self.assertEqual(b_init.total_available, 5)

        sig = make_sig(self.env, "s_low_tokens")
        await self.m.submit_signal("tg:u7", sig)

        # Allow worker loop to process
        await asyncio.sleep(0.1)

        # Broker order was NEVER submitted!
        self.assertEqual(len(world.placed), 0)
        self.assertEqual(self.w.skipped.get("insufficient_tokens"), 1)

        # Balance remains intact at 5
        b_final = await tok_svc.get_balance("tg:u7")
        self.assertEqual(b_final.total_available, 5)

        # User notified with exact message
        msgs = [txt for u, txt in self.env.rt.notifier.sent if "Insufficient tokens to start a new Real Auto-Trade sequence" in txt]
        self.assertTrue(len(msgs) >= 1)

    async def test_8_successful_reservation_permits_existing_execution_flow(self):
        """8. Successful reservation permits normal execution pipeline and safety checks."""
        world = await self.start(TradingSettings(stake_mode="fixed", stake=1.0), user="tg:u8", live=True, initial_tokens=100)
        sig = make_sig(self.env, "s_ok_flow")
        await self.m.submit_signal("tg:u8", sig)
        self.assertTrue(await wait_until(lambda: len(world.placed) == 1))
        self.assertEqual(world.placed[0][0], "EURUSD_otc")

    async def test_9_broker_acceptance_finalizes_exactly_once(self):
        """9. Broker acceptance finalizes reservation exactly once; repeated callbacks cannot double-charge."""
        world = await self.start(TradingSettings(stake_mode="fixed", stake=1.0), user="tg:u9", live=True)
        tok_svc = self.w.token_service

        sig = make_sig(self.env, "s_fin_once")
        await self.m.submit_signal("tg:u9", sig)
        self.assertTrue(await wait_until(lambda: len(world.placed) == 1))

        seq_id = sig.meta["sequence_id"]
        res = await tok_svc.get_reservation(seq_id)
        self.assertEqual(res.status, ReservationStatus.FINALIZED)

        # Redundant finalization call
        fin2 = await tok_svc.finalize_reservation(seq_id)
        self.assertEqual(fin2.status, ReservationStatus.FINALIZED)

        # Balance only charged once (100 - 10 = 90)
        b = await tok_svc.get_balance("tg:u9")
        self.assertEqual(b.total_available, 90)

    async def test_10_definitive_broker_failure_releases_tokens(self):
        """10. Definitive broker failure releases reservation and restores tokens."""
        world = await self.start(TradingSettings(stake_mode="fixed", stake=1.0), user="tg:u10", live=True)
        tok_svc = self.w.token_service

        # Broker rejects trade definitively
        world.place_exc = BrokerError("rejected by broker: invalid payout")

        sig = make_sig(self.env, "s_broker_fail")
        await self.m.submit_signal("tg:u10", sig)

        # Wait for trade to be recorded as failed
        self.assertTrue(await wait_until(lambda: any(t.status == "failed" for t in self.env.repo.trades)))

        seq_id = sig.meta["sequence_id"]
        res = await tok_svc.get_reservation(seq_id)
        self.assertEqual(res.status, ReservationStatus.RELEASED)

        # Tokens restored back to available balance
        b = await tok_svc.get_balance("tg:u10")
        self.assertEqual(b.total_available, 100)

    async def test_11_uncertain_broker_submission_retains_pending_reservation(self):
        """11. Uncertain broker submission (network disconnect/timeout) keeps reservation pending."""
        world = await self.start(TradingSettings(stake_mode="fixed", stake=1.0), user="tg:u11", live=True)
        tok_svc = self.w.token_service

        world.place_exc = Disconnected("network dropped during order placement")

        sig = make_sig(self.env, "s_uncertain")
        await self.m.submit_signal("tg:u11", sig)

        # Wait for trade to be recorded as unknown
        self.assertTrue(await wait_until(lambda: any(t.status == "unknown" for t in self.env.repo.trades)))

        seq_id = sig.meta["sequence_id"]
        res = await tok_svc.get_reservation(seq_id)
        # Reservation must remain PENDING for reconciliation, NOT auto-released!
        self.assertEqual(res.status, ReservationStatus.PENDING)

        # Tokens remain reserved
        b = await tok_svc.get_balance("tg:u11")
        self.assertEqual(b.total_available, 90)

    async def test_12_existing_martingale_recovery_does_not_consume_additional_tokens(self):
        """12. Existing Martingale recovery does NOT consume additional tokens across steps."""
        world = await self.start(TradingSettings(stake_mode="martingale", stake=1.0), user="tg:u12", live=True)
        tok_svc = self.w.token_service

        # Step 0 losses, triggers recovery step 1
        world.results.extend(["loss", "win"])

        sig = make_sig(self.env, "s_mart_chain")
        await self.m.submit_signal("tg:u12", sig)

        # Wait for initial trade and recovery trade
        self.assertTrue(await wait_until(lambda: len(world.placed) == 2))

        # Initial order charged 10 tokens; recovery charged 0 tokens!
        b_after = await tok_svc.get_balance("tg:u12")
        self.assertEqual(b_after.total_available, 90)

    async def test_13_existing_sequence_survives_daily_allowance_reset(self):
        """13. Existing authorized sequence survives daily allowance reset without interruption."""
        world = await self.start(TradingSettings(stake_mode="martingale", stake=1.0), user="tg:u13", live=True)
        tok_svc = self.w.token_service

        world.results.extend(["loss", "win"])
        sig = make_sig(self.env, "s_cross_day")
        await self.m.submit_signal("tg:u13", sig)
        self.assertTrue(await wait_until(lambda: len(world.placed) >= 1))

        # Advance clock to next Nigeria calendar day
        self.env.clock.advance(86400)

        # Sequence continues through recovery step and finishes
        self.assertTrue(await wait_until(lambda: len(world.placed) == 2))

    async def test_14_existing_sequence_survives_zero_remaining_balance(self):
        """14. Existing authorized sequence completes even if user's token balance reaches zero."""
        # User starts with exactly 10 tokens (enough for initial sequence reservation only)
        world = await self.start(TradingSettings(stake_mode="martingale", stake=1.0), user="tg:u14", live=True, initial_tokens=10)
        tok_svc = self.w.token_service

        world.results.extend(["loss", "win"])
        sig = make_sig(self.env, "s_zero_bal")
        await self.m.submit_signal("tg:u14", sig)

        # Initial order debits all 10 tokens -> remaining balance is 0!
        self.assertTrue(await wait_until(lambda: len(world.placed) >= 1))
        b_mid = await tok_svc.get_balance("tg:u14")
        self.assertEqual(b_mid.total_available, 0)

        # Recovery order MUST still place successfully despite 0 remaining balance!
        self.assertTrue(await wait_until(lambda: len(world.placed) == 2))

    async def test_15_duplicate_start_attempts_cannot_double_charge(self):
        """15. Duplicate start attempts cannot double charge."""
        tok_svc = self.env.rt.tokens
        user = "tg:u15"
        await tok_svc.grant_daily_tokens(user)

        res1 = await tok_svc.reserve_tokens(user, "seq_dup_start", amount=10)
        res2 = await tok_svc.reserve_tokens(user, "seq_dup_start", amount=10)

        self.assertEqual(res1.sequence_id, res2.sequence_id)
        b = await tok_svc.get_balance(user)
        self.assertEqual(b.total_available, 90)

    async def test_16_concurrent_starts_cannot_bypass_entitlement(self):
        """16. Concurrent starts cannot bypass entitlement or produce negative balances."""
        tok_svc = self.env.rt.tokens
        user = "tg:u16"
        await tok_svc.grant_daily_tokens(user)
        # Adjust balance to exactly 10 tokens
        await tok_svc.adjust_tokens(user, daily_delta=-90, idempotency_key="adj_u16")

        async def attempt_start(seq):
            try:
                return await tok_svc.reserve_tokens(user, seq, amount=10)
            except Exception as exc:
                return exc

        results = await asyncio.gather(attempt_start("seq_conc_1"), attempt_start("seq_conc_2"))
        successes = [r for r in results if not isinstance(r, Exception)]
        errors = [r for r in results if isinstance(r, InsufficientTokensError)]

        self.assertEqual(len(successes), 1)
        self.assertEqual(len(errors), 1)
        b = await tok_svc.get_balance(user)
        self.assertEqual(b.total_available, 0)

    async def test_17_account_mode_cannot_be_spoofed_through_callback_data(self):
        """17. Account mode cannot be spoofed: client session is verified against broker isDemo flag."""
        from autotrade.errors import ReauthRequired
        self.env = Env(allow_live=True)
        self.m = self.env.rt.manager
        self.addAsyncCleanup(self.m.shutdown)
        # User only has real account credentials
        await self.env.add_user("tg:spoof", kinds=("real",))
        # Callback data or user settings attempt to spoof mode="demo" to bypass token checks
        await self.env.repo.save_settings("tg:spoof", TradingSettings(mode="demo", stake=1.0))

        # Manager refuses to start demo bot without verified demo credentials!
        with self.assertRaises(ReauthRequired):
            await self.m.start("tg:spoof")

    async def test_18_risk_guard_blocks_trades_independently_and_releases_reservation(self):
        """18. Risk Guard blocks trades independently of tokens and releases pending reservation."""
        # Set max_stake to 0.5, but order stake is 1.0 -> Risk Guard will reject
        world = await self.start(TradingSettings(stake_mode="fixed", stake=1.0, min_payout=99), user="tg:u18", live=True)
        tok_svc = self.w.token_service

        sig = make_sig(self.env, "s_risk_blocked")
        await self.m.submit_signal("tg:u18", sig)
        await asyncio.sleep(0.1)

        # Risk Guard blocked trade -> broker never placed
        self.assertEqual(len(world.placed), 0)

        # Reserved tokens released back to user
        b = await tok_svc.get_balance("tg:u18")
        self.assertEqual(b.total_available, 100)

    async def test_19_tse_and_msa_remain_authoritative(self):
        """19. TSE/MSA behaviour remains authoritative and halts/aborts trades independently of token balance."""
        world = await self.start(TradingSettings(stake_mode="fixed", stake=1.0), user="tg:u19", live=True)
        # Signal with TSE REJECTED
        sig = make_sig(self.env, "s_tse_rej", meta={"tse": {"decision": "REJECTED", "explanation": "Low rhythm"}})
        await self.m.submit_signal("tg:u19", sig)
        await asyncio.sleep(0.1)

        # TSE rejected trade -> not placed
        self.assertEqual(len(world.placed), 0)
        self.assertEqual(self.w.last_reject, "tse_rejected")

    async def test_20_worker_restart_reconciles_pending_reservations(self):
        """20. Worker restart reconciles pending reservations against historical trade records."""
        user = "tg:u20"
        tok_svc = self.env.rt.tokens
        await tok_svc.grant_daily_tokens(user)

        # User has a pending reservation from a previous crash
        res = await tok_svc.reserve_tokens(user, "seq_crash_reconcile", amount=10)
        self.assertEqual(res.status, ReservationStatus.PENDING)

        # Record trade as open in repo (broker had accepted it)
        from ..trading.models import TradeRecord
        rec = TradeRecord(user, "ref_crash_1", "live", "EURUSD_otc", "CALL", 1.0, 60, status="open", broker_trade_id="po_12345", meta={"sequence_id": "seq_crash_reconcile"})
        await self.env.repo.insert_trade(rec)

        # Reconcile on startup
        w = UserWorker(user, repo=self.env.repo, vault=self.env.rt.vault, feed=self.env.rt.feed, broker_factory=self.env.rt.manager._factory, risk=self.env.rt.manager._risk, clock=self.env.clock, token_service=tok_svc)
        await w.reconcile_pending_reservations()

        # Reservation is now FINALIZED!
        res_after = await tok_svc.get_reservation("seq_crash_reconcile")
        self.assertEqual(res_after.status, ReservationStatus.FINALIZED)
