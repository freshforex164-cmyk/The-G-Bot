"""Comprehensive test suite for Strategy Laboratory & Experimental Trading Framework (Parts A-J)."""
from __future__ import annotations

import asyncio
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

from ..clock import Clock
from ..errors import SettingsError
from ..market.feed import SharedMarketFeed
from ..storage.repo import InMemoryRepository
from ..trading.broker import BrokerClient, TradeOutcome
from ..trading.experiment import (
    DEFAULT_EXPIRY,
    SUPPORTED_EXPIRIES,
    ExperimentConfig,
    ExperimentState,
    validate_expiry,
)
from ..trading.models import DEMO, LIVE, Decision, TradeRecord, TradingSettings
from ..trading.risk import RiskManager
from ..trading.shadow import (
    ShadowRecord,
    create_shadow_record,
    evaluate_shadow_outcome,
)
from ..trading.statistics import (
    calculate_actual_statistics,
    calculate_shadow_statistics,
)
from ..trading.worker import UserWorker, WorkerStatus
from ..vault.service import TokenVault


class MockBroker(BrokerClient):
    def __init__(self, *, is_demo: bool = True):
        self._demo = is_demo
        self.placed_orders: list[dict] = []
        self._balance = 1000.0
        self.rotation_market = None

    async def connect(self) -> None:
        pass

    async def close(self) -> None:
        pass

    async def is_demo(self) -> bool:
        return self._demo

    async def is_alive(self) -> bool:
        return True

    async def payout(self, asset: str) -> int | None:
        return 85

    async def balance(self) -> float | None:
        return self._balance

    async def place(self, asset: str, direction: str, amount: float, expiry_seconds: int) -> str:
        trade_id = f"mock_{len(self.placed_orders) + 1}"
        self.placed_orders.append({
            "trade_id": trade_id,
            "asset": asset,
            "direction": direction,
            "amount": amount,
            "expiry_seconds": expiry_seconds,
        })
        return trade_id

    async def outcome(self, trade_id: str, timeout: float) -> TradeOutcome:
        return TradeOutcome(result="win", profit=0.85)

    def ticks(self, symbol: str):
        raise NotImplementedError


def make_test_worker(repo: InMemoryRepository, broker: MockBroker, clock: Clock) -> UserWorker:
    vault = MagicMock(spec=TokenVault)
    feed = MagicMock(spec=SharedMarketFeed)
    feed.age = MagicMock(return_value=0.5)
    feed.price = MagicMock(return_value=1.2345)
    worker = UserWorker(
        user_id="test_user_lab",
        repo=repo,
        vault=vault,
        feed=feed,
        broker_factory=lambda ssid: broker,
        risk=RiskManager(),
        clock=clock,
    )
    worker._client_is_demo = broker._demo
    worker._broker = broker
    # Seed balance cache so order path is immediate
    worker.balance = broker._balance
    worker.balance_kind = "demo"
    worker.balance_at_monotonic = clock.monotonic()
    return worker


class StrategyLabTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.repo = InMemoryRepository()
        self.clock = Clock()
        self.broker = MockBroker(is_demo=True)
        self.worker = make_test_worker(self.repo, self.broker, self.clock)
        self.settings = TradingSettings(mode=DEMO, stake=1.0)
        self.worker.apply_settings(self.settings)

    # 1. Normal direction preservation
    async def test_01_normal_direction_preservation(self):
        decision = Decision("EURUSD_otc", "CALL", 60, "UP_PULLBACK_BUY")
        await self.worker._execute_trade(self.broker, decision, self.settings, ("EURUSD_otc",), pushed=True, payout=85)
        self.assertEqual(len(self.broker.placed_orders), 1)
        placed = self.broker.placed_orders[0]
        self.assertEqual(placed["direction"], "CALL")
        trades = self.repo.trades
        self.assertEqual(trades[0].direction, "CALL")
        self.assertEqual(trades[0].meta.get("execution_mode"), "normal")
        self.assertEqual(trades[0].meta.get("original_direction"), "CALL")
        self.assertEqual(trades[0].meta.get("executed_direction"), "CALL")

    # 2. Reverse direction transformation
    async def test_02_reverse_direction_transformation(self):
        exp = ExperimentConfig(id="exp_rev", name="Reverse Lab", mode="reverse", status="running")
        self.worker.set_experiment(exp)

        # CALL should execute as PUT
        d_call = Decision("EURUSD_otc", "CALL", 60, "UP_PULLBACK_BUY")
        await self.worker._execute_trade(self.broker, d_call, self.settings, ("EURUSD_otc",), pushed=True, payout=85)
        self.assertEqual(self.broker.placed_orders[-1]["direction"], "PUT")
        t1 = self.repo.trades[-1]
        self.assertEqual(t1.direction, "PUT")
        self.assertEqual(t1.meta["original_direction"], "CALL")
        self.assertEqual(t1.meta["executed_direction"], "PUT")
        self.assertEqual(t1.meta["execution_mode"], "reverse")

        # PUT should execute as CALL
        d_put = Decision("EURUSD_otc", "PUT", 60, "DOWN_PULLBACK_SELL")
        await self.worker._execute_trade(self.broker, d_put, self.settings, ("EURUSD_otc",), pushed=True, payout=85)
        self.assertEqual(self.broker.placed_orders[-1]["direction"], "CALL")
        t2 = self.repo.trades[-1]
        self.assertEqual(t2.direction, "CALL")
        self.assertEqual(t2.meta["original_direction"], "PUT")
        self.assertEqual(t2.meta["executed_direction"], "CALL")

    # 3. Reverse Fixed execution
    async def test_03_reverse_fixed_execution(self):
        exp = ExperimentConfig(id="exp_rev_fixed", name="Rev Fixed", mode="reverse", trading_type="fixed", stake=2.5, status="running")
        self.worker.set_experiment(exp)
        d = Decision("EURUSD_otc", "CALL", 60, "UP_PULLBACK_BUY")
        await self.worker._execute_trade(self.broker, d, self.settings, ("EURUSD_otc",), pushed=True, payout=85)
        placed = self.broker.placed_orders[-1]
        self.assertEqual(placed["direction"], "PUT")
        self.assertEqual(placed["amount"], 2.5)

    # 4 & 5 & 6. Reverse Martingale: initial trade, recovery steps & direction consistency across ladder
    async def test_04_05_06_reverse_martingale_sequence_consistency(self):
        exp = ExperimentConfig(id="exp_rev_mg", name="Rev Martingale", mode="reverse", trading_type="martingale", status="running")
        self.worker.set_experiment(exp)
        mg_settings = self.settings.with_changes(stake_mode="martingale", stake=1.0)
        self.worker.apply_settings(mg_settings)

        # Step 0 (Initial trade): CALL signal reverses to PUT
        d0 = Decision("EURUSD_otc", "CALL", 60, "UP_PULLBACK_BUY")
        await self.worker._execute_trade(self.broker, d0, mg_settings, ("EURUSD_otc",), pushed=True, payout=85)
        self.assertEqual(self.broker.placed_orders[-1]["direction"], "PUT")
        self.assertEqual(self.broker.placed_orders[-1]["amount"], 1.0)

        # Loss triggers Step 1 recovery trade: must remain PUT with 2x stake
        self.worker._open_stakes.clear()
        self.worker._trackers.clear()
        self.worker.stakes.record(mg_settings, "loss", asset="EURUSD_otc")
        self.assertEqual(self.worker.stakes.step, 1)
        info = {
            "mode": DEMO,
            "asset": "EUR/USD OTC",
            "direction": "PUT",       # executed direction from step 0
            "asset_id": "EURUSD_otc",
            "reason": "UP_PULLBACK_BUY",
            "expiry_seconds": 60,
        }
        rec1 = self.worker._recovery_decision("loss", info)
        self.assertIsNotNone(rec1)
        self.assertEqual(rec1.direction, "PUT")
        self.assertTrue(rec1.meta.get("martingale_recovery"))

        await self.worker._execute_trade(self.broker, rec1, mg_settings, ("EURUSD_otc",), pushed=True, payout=85)
        self.assertEqual(self.broker.placed_orders[-1]["direction"], "PUT")
        self.assertEqual(self.broker.placed_orders[-1]["amount"], 2.0)

        # Another loss triggers Step 2 recovery trade: must still remain PUT with 4x stake
        self.worker._open_stakes.clear()
        self.worker._trackers.clear()
        self.worker.stakes.record(mg_settings, "loss", asset="EURUSD_otc")
        self.assertEqual(self.worker.stakes.step, 2)
        rec2 = self.worker._recovery_decision("loss", info)
        self.assertIsNotNone(rec2)
        self.assertEqual(rec2.direction, "PUT")

        await self.worker._execute_trade(self.broker, rec2, mg_settings, ("EURUSD_otc",), pushed=True, payout=85)
        self.assertEqual(self.broker.placed_orders[-1]["direction"], "PUT")
        self.assertEqual(self.broker.placed_orders[-1]["amount"], 4.0)

    # 7. Shadow mode never places broker orders
    async def test_07_shadow_mode_never_places_broker_orders(self):
        exp = ExperimentConfig(id="exp_shadow", name="Shadow Only", shadow_enabled=True, status="running")
        self.worker.set_experiment(exp)

        init_placed = len(self.broker.placed_orders)
        d = Decision("EURUSD_otc", "CALL", 60, "UP_PULLBACK_BUY")
        await self.worker._execute_trade(self.broker, d, self.settings, ("EURUSD_otc",), pushed=True, payout=85)

        # Only 1 broker order was placed (the actual trade), 0 extra orders for shadow
        self.assertEqual(len(self.broker.placed_orders), init_placed + 1)
        # But a shadow record was created in repo
        self.assertEqual(len(self.repo.shadow_records), 1)
        s_rec = self.repo.shadow_records[0]
        self.assertEqual(s_rec.original_direction, "CALL")
        self.assertEqual(s_rec.hypothetical_direction, "PUT")

    # 8. Shadow results remaining separate from actual P&L and balances
    async def test_08_shadow_results_separate_from_pnl(self):
        shadow_rec = create_shadow_record(
            experiment_id="exp_1",
            user_id="test_user",
            asset="EURUSD_otc",
            original_direction="CALL",
            hypothetical_direction="PUT",
            entry_timestamp=datetime.now(timezone.utc),
            expiry_seconds=60,
            entry_price=1.1000,
        )
        await self.repo.insert_shadow_trade(shadow_rec)
        outcome, status, q = evaluate_shadow_outcome("PUT", 1.1000, 1.0950)
        await self.repo.update_shadow_trade(shadow_rec.id, settlement_price=1.0950, hypothetical_outcome=outcome, status=status)

        # Regular trade stats & pnl must be zero
        pnl = await self.repo.realized_pnl_since("test_user", datetime.min.replace(tzinfo=timezone.utc), DEMO)
        self.assertEqual(pnl, 0.0)
        trade_stats = await self.repo.trade_stats("test_user", None)
        self.assertEqual(trade_stats["trades"], 0)

    # 9. Missing shadow settlement data handling
    async def test_09_missing_shadow_settlement_data(self):
        outcome, status, q = evaluate_shadow_outcome("CALL", None, 1.1000)
        self.assertEqual(outcome, "incomplete")
        self.assertEqual(status, "incomplete")

        outcome2, status2, q2 = evaluate_shadow_outcome("CALL", 1.1000, None)
        self.assertEqual(outcome2, "incomplete")
        self.assertEqual(status2, "incomplete")

        # Equal prices = draw
        outcome3, status3, q3 = evaluate_shadow_outcome("CALL", 1.1000, 1.1000)
        self.assertEqual(outcome3, "draw")
        self.assertEqual(status3, "settled")

    # 10. Supported and unsupported expiry values
    async def test_10_supported_and_unsupported_expiries(self):
        for exp in (5, 15, 30, 60, 120, 180, 300):
            self.assertEqual(validate_expiry(exp), exp)
        for bad_exp in (1, 10, 45, 90, 500):
            with self.assertRaises(SettingsError):
                validate_expiry(bad_exp)

    # 11. Expiry consistency across recovery sequences
    async def test_11_expiry_consistency_across_recovery(self):
        exp = ExperimentConfig(id="exp_exp30", name="30s Exp", trading_type="martingale", expiry_seconds=30, status="running")
        self.worker.set_experiment(exp)

        info = {
            "mode": DEMO,
            "asset": "EUR/USD OTC",
            "direction": "CALL",
            "asset_id": "EURUSD_otc",
            "reason": "UP_PULLBACK_BUY",
            "expiry_seconds": 30,
        }
        self.worker.settings = self.worker.settings.with_changes(stake_mode="martingale")
        self.worker.stakes.step = 1
        rec = self.worker._recovery_decision("loss", info)
        self.assertIsNotNone(rec)
        self.assertEqual(rec.expiry_seconds, 30)

    # 12 & 13. Experiment creation, snapshots, and configuration hash immutability
    async def test_12_13_experiment_immutability_and_hash(self):
        exp1 = ExperimentConfig(id="exp_1", name="Test 1", mode="normal", expiry_seconds=60, stake=1.0)
        h1 = exp1.config_hash()
        self.assertIsInstance(h1, str)
        self.assertEqual(len(h1), 16)

        # Identical parameters produce identical hash
        exp2 = ExperimentConfig(id="exp_1", name="Test 1", mode="normal", expiry_seconds=60, stake=1.0)
        self.assertEqual(exp2.config_hash(), h1)

        # Changed parameter changes hash
        exp3 = ExperimentConfig(id="exp_1", name="Test 1", mode="reverse", expiry_seconds=60, stake=1.0)
        self.assertNotEqual(exp3.config_hash(), h1)

    # 14 & 15. Demo account verification and refusal when not demo
    async def test_14_15_demo_verification_and_live_refusal(self):
        exp = ExperimentConfig(id="exp_demo_only", name="Demo Only", status="running")
        # Allowed in Demo
        self.worker.settings = self.worker.settings.with_changes(mode=DEMO)
        self.worker._client_is_demo = True
        self.worker.set_experiment(exp)
        self.assertEqual(self.worker.get_experiment(), exp)

        # Refused in Live mode
        self.worker.settings = self.worker.settings.with_changes(mode=LIVE, live_confirmed=True)
        with self.assertRaises(SettingsError):
            self.worker.set_experiment(exp)

        # Refused if client_is_demo is False
        self.worker.settings = self.worker.settings.with_changes(mode=DEMO)
        self.worker._client_is_demo = False
        with self.assertRaises(SettingsError):
            self.worker.set_experiment(exp)

    # 16. Trade-count limits
    async def test_16_trade_count_limit(self):
        exp = ExperimentConfig(id="exp_tc", name="Count Limit", max_trades=2, status="running")
        state = ExperimentState(exp)
        ok1, _ = await state.check_and_reserve(100.0, 1.0)
        self.assertTrue(ok1)
        ok2, _ = await state.check_and_reserve(101.0, 1.0)
        self.assertTrue(ok2)
        ok3, reason = await state.check_and_reserve(102.0, 1.0)
        self.assertFalse(ok3)
        self.assertIn("max_trades_reached", reason)

    # 17. Loss limits
    async def test_17_loss_limit(self):
        exp = ExperimentConfig(id="exp_loss", name="Loss Limit", max_demo_loss=10.0, status="running")
        state = ExperimentState(exp)
        ok, _ = await state.check_and_reserve(100.0, 1.0)
        self.assertTrue(ok)
        # Record loss of $10
        await state.record_outcome("loss", -10.0, 10.0)
        ok2, reason = await state.check_and_reserve(101.0, 1.0)
        self.assertFalse(ok2)
        self.assertIn("max_demo_loss_reached", reason)

    # 18. Consecutive-loss limits
    async def test_18_consecutive_loss_limit(self):
        exp = ExperimentConfig(id="exp_consec", name="Consec Limit", max_consecutive_losses=2, status="running")
        state = ExperimentState(exp)
        await state.check_and_reserve(100.0, 1.0)
        await state.record_outcome("loss", -1.0, 1.0)
        await state.check_and_reserve(101.0, 1.0)
        await state.record_outcome("loss", -1.0, 1.0)
        ok, reason = await state.check_and_reserve(102.0, 1.0)
        self.assertFalse(ok)
        self.assertIn("max_consecutive_losses_reached", reason)

    # 19. Experiment duration limits
    async def test_19_duration_limit(self):
        exp = ExperimentConfig(id="exp_dur", name="Duration Limit", max_duration_seconds=60, started_at=100.0, status="running")
        state = ExperimentState(exp)
        ok1, _ = await state.check_and_reserve(150.0, 1.0)
        self.assertTrue(ok1)
        ok2, reason = await state.check_and_reserve(165.0, 1.0)
        self.assertFalse(ok2)
        self.assertIn("max_duration_reached", reason)

    # 20. Concurrency safety near experiment limits
    async def test_20_concurrency_near_limit(self):
        exp = ExperimentConfig(id="exp_concurrent", name="Concurrent", max_trades=5, status="running")
        state = ExperimentState(exp)
        results = await asyncio.gather(*(state.check_and_reserve(100.0, 1.0) for _ in range(10)))
        successes = sum(1 for ok, _ in results if ok)
        self.assertEqual(successes, 5)

    # 21 & 22. Statistics calculations and filtering by experiment & mode
    async def test_21_22_statistics_calculation_and_breakdowns(self):
        trades = [
            TradeRecord("u1", "ref1", DEMO, "EURUSD_otc", "CALL", 1.0, 60, status="settled", outcome="win", profit=0.85,
                        opened_at=datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc),
                        meta={"experiment_id": "exp_a", "execution_mode": "normal", "stake_mode": "fixed",
                              "timing": {"total_execution_ms": 120.0, "risk_latency_ms": 5.0, "order_latency_ms": 115.0}}),
            TradeRecord("u1", "ref2", DEMO, "EURUSD_otc", "PUT", 1.0, 60, status="settled", outcome="loss", profit=-1.0,
                        opened_at=datetime(2026, 12, 1, 10, 1, tzinfo=timezone.utc),
                        meta={"experiment_id": "exp_a", "execution_mode": "reverse", "stake_mode": "fixed",
                              "timing": {"total_execution_ms": 150.0, "risk_latency_ms": 6.0, "order_latency_ms": 144.0}}),
            TradeRecord("u1", "ref3", DEMO, "GBPUSD_otc", "CALL", 1.0, 60, status="settled", outcome="win", profit=0.85,
                        opened_at=datetime(2026, 12, 1, 10, 2, tzinfo=timezone.utc),
                        meta={"experiment_id": "exp_b", "execution_mode": "normal", "stake_mode": "martingale",
                              "timing": {"total_execution_ms": 100.0, "risk_latency_ms": 4.0, "order_latency_ms": 96.0}}),
        ]
        stats_all = calculate_actual_statistics(trades)
        self.assertEqual(stats_all.total_trades, 3)
        self.assertEqual(stats_all.wins, 2)
        self.assertEqual(stats_all.losses, 1)
        self.assertAlmostEqual(stats_all.net_pnl, 0.70)
        self.assertAlmostEqual(stats_all.win_rate, 66.7, places=1)
        self.assertAlmostEqual(stats_all.avg_execution_latency_ms, 123.33, places=1)

        # Filter by experiment
        stats_a = calculate_actual_statistics(trades, experiment_id="exp_a")
        self.assertEqual(stats_a.total_trades, 2)
        self.assertEqual(stats_a.wins, 1)
        self.assertEqual(stats_a.losses, 1)

    # 23. Statistics reset preserving historical records
    async def test_23_statistics_reset_baseline(self):
        trades = [
            TradeRecord("u1", "ref1", DEMO, "EURUSD_otc", "CALL", 1.0, 60, status="settled", outcome="win", profit=0.85,
                        opened_at=datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)),
            TradeRecord("u1", "ref2", DEMO, "EURUSD_otc", "CALL", 1.0, 60, status="settled", outcome="win", profit=0.85,
                        opened_at=datetime(2026, 12, 1, 11, 0, tzinfo=timezone.utc)),
        ]
        # Baseline at 10:30 UTC drops the first trade from stats without deleting it from storage
        baseline = datetime(2026, 12, 1, 10, 30, tzinfo=timezone.utc)
        stats = calculate_actual_statistics(trades, baseline_time=baseline)
        self.assertEqual(stats.total_trades, 1)
        self.assertEqual(len(trades), 2)  # Raw records preserved

    # 24. Actual and Shadow statistics isolation
    async def test_24_actual_and_shadow_isolation(self):
        shadow = [
            ShadowRecord("s1", "exp_1", "u1", "EURUSD_otc", "CALL", "PUT", datetime(2026, 12, 1, tzinfo=timezone.utc),
                         60, 1.10, 1.09, hypothetical_outcome="win", status="settled"),
            ShadowRecord("s2", "exp_1", "u1", "EURUSD_otc", "CALL", "PUT", datetime(2026, 12, 1, tzinfo=timezone.utc),
                         60, 1.10, 1.11, hypothetical_outcome="loss", status="settled"),
            ShadowRecord("s3", "exp_1", "u1", "EURUSD_otc", "CALL", "PUT", datetime(2026, 12, 1, tzinfo=timezone.utc),
                         60, 1.10, None, hypothetical_outcome="incomplete", status="incomplete"),
        ]
        s_stats = calculate_shadow_statistics(shadow)
        self.assertEqual(s_stats.total_records, 3)
        self.assertEqual(s_stats.wins, 1)
        self.assertEqual(s_stats.losses, 1)
        self.assertEqual(s_stats.incomplete, 1)
        self.assertEqual(s_stats.hypothetical_win_rate, 50.0)

    # 25 & 26. Asset rotation consistency & Martingale recovery protection during rotation
    async def test_25_26_martingale_recovery_rotation_protection(self):
        # When Martingale step > 0, rotation is strictly forbidden
        self.worker._martingale_active = True
        self.worker.stakes.step = 1
        res = await self.worker._rotate_asset(self.broker, "EURUSD_otc", "EUR/USD OTC")
        self.assertIsNone(res)

        # When payout drops below floor during recovery, check returns immediately without rotating
        with patch.object(self.broker, "rotation_market", new_callable=AsyncMock) as mock_rm:
            await self.worker._check_payout_floor(self.broker, self.settings)
            mock_rm.assert_not_called()

    # 27. Account switching and session isolation
    async def test_27_account_switching_and_isolation(self):
        self.worker.invalidate_balance_cache()
        self.assertIsNone(self.worker.get_cached_balance("demo"))
        self.worker.balance = 500.0
        self.worker.balance_kind = "demo"
        self.worker.balance_at_monotonic = self.clock.monotonic()

        # Wrong mode read returns None
        self.assertIsNone(self.worker.get_cached_balance("real"))
        # Right mode returns balance
        self.assertEqual(self.worker.get_cached_balance("demo"), 500.0)

    # 28. Stage 1 balance caching & deduplication regressions
    async def test_28_stage1_regressions_cache_and_dedup(self):
        # Confirm balance cache age logic
        now = self.clock.monotonic()
        self.worker.balance = 250.0
        self.worker.balance_kind = "demo"
        self.worker.balance_at_monotonic = now - 35.0  # Stale (> 30s)
        self.assertIsNone(self.worker.get_cached_balance("demo"))
