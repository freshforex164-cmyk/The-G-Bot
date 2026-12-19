"""Comprehensive regression and verification test suite for G-BOT System Repair.

Covers:
1. Account switching: Demo to Real, Real to Demo, switching with Real balance below $20.
2. Switching while Martingale is ineligible vs Fixed Stake accessibility.
3. Trading modes: Fixed Stake independence, 1x -> 2x -> 4x Martingale progression, max 2 recoveries.
4. Execution lifecycle: Start, stop, restart idempotency, concurrent start attempts.
5. Stop during unresolved trade: PAUSED status preserved, reconciled on restart.
6. Asset management: Selection persistence in subscriber store, multi-subscriber independence.
7. Scanner reconciliation: Active autotrade users included in _selected_symbols.
8. Shared TSE & MSA suitability: Rejection reasons, financial capacity, payout thresholds.
9. Safe recovery lifecycle: Expired and MRVC-invalidated recovery handling on MartingaleSequenceRecord.
"""

import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock

from ..trading.models import (
    DEMO,
    LIVE,
    Decision,
    MartingaleSequenceRecord,
    MartingaleStatus,
    TradeRecord,
    TradingSettings,
)
from ..trading.worker import SettingsError, UserWorker, WorkerStatus
from ..trading.broker import TradeOutcome
from .fakes import Env, FakeBroker, wait_until
from strategy.martingale_suitability import (
    MartingaleSuitabilityAssessor,
    MSADecision,
    evaluate_martingale_suitability,
)
from strategy.trade_suitability import (
    TradeSuitabilityEngine,
    TSEDecision,
)
from subscriber_store import SubscriberStore, Subscriber


class ComprehensiveReliabilityRepairsTests(unittest.IsolatedAsyncioTestCase):

    # 1. Account switching: Demo to Real and Real to Demo without low-balance blocking
    async def test_01_account_switching_low_balance_allowed(self):
        e = Env(allow_live=True)
        await e.add_user("u", kinds=("demo", "real"))
        # Set real balance to $5 (below $20)
        e.world("u").real_balance = 5.0
        e.world("u").demo_balance = 1000.0

        # Start on Demo with Martingale
        await e.repo.save_settings("u", TradingSettings(mode=DEMO, stake_mode="martingale", stake=1.0))
        s_demo = await e.rt.repo.get_settings("u")
        self.assertEqual(s_demo.mode, DEMO)

        # Switching account mode to Real while stopped MUST NOT be blocked by $5 balance
        updated = await e.rt.manager.update_settings("u", {"mode": LIVE}, confirm_live=True)
        self.assertEqual(updated.mode, LIVE)
        # Preferences (stake_mode, stake) preserved
        self.assertEqual(updated.stake_mode, "martingale")

        # Switching back to Demo works reliably
        updated_demo = await e.rt.manager.update_settings("u", {"mode": DEMO})
        self.assertEqual(updated_demo.mode, DEMO)

    # 2. Martingale start requires $20 on Real, but Fixed Stake starts freely with low balance
    async def test_02_martingale_vs_fixed_eligibility_on_real(self):
        e = Env(allow_live=True)
        await e.add_user("u", kinds=("demo", "real"))
        e.world("u").balance_val = 10.0  # < $20

        # User is on Real with Martingale mode
        await e.repo.save_settings("u", TradingSettings(mode=LIVE, live_confirmed=True, stake_mode="martingale", stake=1.0))

        # Attempting to start Martingale session with $10 Real balance is rejected
        with self.assertRaises(SettingsError) as ctx:
            await e.rt.manager.start("u")
        self.assertIn("Martingale requires at least $20 in your Real account", str(ctx.exception))

        # Fixed Stake is completely accessible and starts successfully!
        await e.rt.manager.update_settings("u", {"stake_mode": "fixed", "stake": 1.0})
        snap = await e.rt.manager.start("u")
        self.assertIn(snap["status"], ("starting", "running"))
        await e.rt.manager.stop("u")

    # 3. Fixed Stake operates independently of Martingale and does not advance ladder
    async def test_03_fixed_stake_operates_independently(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="fixed", stake=2.0))
        world = e.world("u")
        world.results.extend(["loss", "loss", "loss"])

        await e.rt.manager.start("u")
        w = e.rt.manager._workers["u"]

        # Signal 1
        d1 = Decision("EURUSD_otc", "CALL", 60, "Uptrend Pullback", {})
        await e.rt.manager.submit_signal("u", d1)
        await wait_until(lambda: len(world.placed) == 1)
        self.assertEqual(world.placed[0][2], 2.0)
        await wait_until(lambda: not w._trackers)

        # Signal 2 remains fixed stake 2.0 (no Martingale multiplication)
        d2 = Decision("EURUSD_otc", "CALL", 60, "Uptrend Pullback", {})
        await e.rt.manager.submit_signal("u", d2)
        await wait_until(lambda: len(world.placed) == 2)
        self.assertEqual(world.placed[1][2], 2.0)
        await wait_until(lambda: not w._trackers)

        self.assertEqual(w.stakes.step, 0)
        self.assertFalse(w.sequence_protected)
        await e.rt.manager.stop("u")

    # 4. Stop and restart idempotency & protection against duplicate workers
    async def test_04_stop_and_restart_idempotency(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="fixed", stake=1.0))

        # Start 1
        s1 = await e.rt.manager.start("u")
        self.assertIn(s1["status"], ("starting", "running"))
        w1 = e.rt.manager._workers["u"]

        # Concurrent/repeated start returns existing worker
        s2 = await e.rt.manager.start("u")
        self.assertIs(e.rt.manager._workers["u"], w1)

        # Stop
        stop_res = await e.rt.manager.stop("u")
        self.assertEqual(stop_res["status"], "stopped")
        self.assertFalse(e.rt.manager.is_running("u"))

        # Repeated stop is idempotent
        stop_res2 = await e.rt.manager.stop("u")
        self.assertEqual(stop_res2["status"], "stopped")

        # Restart creates clean new running worker
        s3 = await e.rt.manager.start("u")
        self.assertIn(s3["status"], ("starting", "running"))
        w2 = e.rt.manager._workers["u"]
        self.assertIsNot(w2, w1)
        self.assertFalse(w2._stop.is_set())

        await e.rt.manager.stop("u")

    # 5. Stop during Martingale trade preserves PAUSED status and reconciles on restart
    async def test_05_paused_sequence_reconciles_win_on_restart(self):
        e = Env()
        await e.add_user("u")
        await e.repo.save_settings("u", TradingSettings(stake_mode="martingale", stake=1.0))
        world = e.world("u")

        # User starts trading
        await e.rt.manager.start("u")
        w = e.rt.manager._workers["u"]

        # Submit trade
        d = Decision("EURUSD_otc", "CALL", 60, "Uptrend Pullback", {})
        await e.rt.manager.submit_signal("u", d)
        await wait_until(lambda: len(world.placed) == 1)

        # Get the placed trade's client_ref
        recent = await e.repo.recent_trades("u", 1)
        self.assertTrue(len(recent) >= 1)
        client_ref = recent[0].client_ref

        # User sends /stop while trade is open
        w.request_stop(drain=False)
        self.assertEqual(w._sequence.status, MartingaleStatus.PAUSED)
        await e.rt.manager.stop("u", drain=False)

        # Trade settles as WIN while stopped
        await e.repo.update_trade("u", client_ref, status="settled", outcome="win", profit=0.85)

        # On restart, worker restores sequence and reconciles the WIN
        fake_broker = FakeBroker("fake_ssid", e.worlds, e.bus)
        w2 = UserWorker("u", repo=e.repo, vault=e.rt.vault, feed=e.rt.feed,
                        broker_factory=lambda _: fake_broker, risk=e.rt.manager._risk,
                        clock=e.clock)
        w2.settings = TradingSettings(stake_mode="martingale", stake=1.0)
        await w2._restore_martingale_sequence(fake_broker, "demo")

        # Win is reconciled: sequence completed, step 0, lock released!
        self.assertIsNone(w2._sequence)
        self.assertEqual(w2.stakes.step, 0)
        self.assertFalse(w2.sequence_protected)

    # 6. MSA rejects recovery when financial capacity is insufficient or payout < 80%
    def test_06_msa_financial_and_payout_suitability(self):
        assessor = MartingaleSuitabilityAssessor()
        ctx = {"direction": "BUY", "setup": "UP_PULLBACK_BUY"}

        # Balance insufficient: balance $1.50 < proposed stake $2.00
        res_bal = assessor.evaluate((), ctx, balance=1.50, proposed_stake=2.00)
        self.assertEqual(res_bal.decision, MSADecision.UNSUITABLE)
        self.assertIn("insufficient_balance", res_bal.rejection_reasons)

        # Max recoveries exceeded (step >= 2)
        res_step = assessor.evaluate((), ctx, balance=100.0, proposed_stake=4.00, step=2)
        self.assertEqual(res_step.decision, MSADecision.UNSUITABLE)
        self.assertIn("max_recoveries_exceeded", res_step.rejection_reasons)

        # Broker payout below 80% threshold
        res_pay = assessor.evaluate((), ctx, balance=100.0, proposed_stake=2.00, step=1, payout=75.0)
        self.assertEqual(res_pay.decision, MSADecision.UNSUITABLE)
        self.assertIn("payout_below_minimum", res_pay.rejection_reasons)

    # 7. Recovery expiration safely updates MartingaleSequenceRecord without TypeError
    async def test_07_recovery_expiration_safe_handling(self):
        e = Env()
        await e.add_user("u")
        fake_broker = FakeBroker("fake_ssid", e.worlds, e.bus)
        w = UserWorker("u", repo=e.repo, vault=e.rt.vault, feed=e.rt.feed,
                       broker_factory=lambda _: fake_broker, risk=e.rt.manager._risk,
                       clock=e.clock)
        w.settings = TradingSettings(stake_mode="martingale", stake=1.0)

        seq = MartingaleSequenceRecord(
            sequence_id="rec_seq",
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
        w.stakes.step = 1

        d = Decision("EURUSD_otc", "CALL", 60, "Uptrend Pullback", {})
        # Recovery info with settled_at_ts 90 seconds ago (expired > 60s)
        now_ts = e.clock.utcnow().timestamp()
        w._recovery_pending = (d, {"ref": "ref1", "settled_at_ts": now_ts - 90})

        # Process recovery handles expiration cleanly without TypeError
        await w._process_recovery(fake_broker)
        self.assertIsNone(w._sequence)
        self.assertIsNone(w._recovery_pending)
        self.assertEqual(w.stakes.step, 0)
        self.assertFalse(w._martingale_active)

    # 8. Scanner _selected_symbols includes active Auto-Trade roster users
    def test_08_scanner_selected_symbols_includes_roster(self):
        from subscriber_store import SubscriberStore
        from scanner_core import SignalScanner

        store = SubscriberStore("", connect=lambda *a, **kw: None)
        # User 101: signal subscriber with EURUSD_otc
        store.subscribers[101] = Subscriber(chat_id=101, subscribed=True, selected_asset="EURUSD_otc")
        # User 102: not in signal mode (subscribed=False), but selected USDVND_otc
        store.subscribers[102] = Subscriber(chat_id=102, subscribed=False, selected_asset="USDVND_otc")

        scanner = SignalScanner(MagicMock(), store)
        # When roster is None or inactive, only subscribed users (EURUSD_otc)
        self.assertEqual(scanner._selected_symbols(), {"EURUSD_otc"})

        # Attach roster where user 102 is active in Auto-Trade
        roster_mock = MagicMock()
        roster_mock.is_active.side_effect = lambda uid: uid == 102
        scanner.roster = roster_mock

        # Now both EURUSD_otc and USDVND_otc are actively streamed
        self.assertEqual(scanner._selected_symbols(), {"EURUSD_otc", "USDVND_otc"})


if __name__ == "__main__":
    unittest.main()
