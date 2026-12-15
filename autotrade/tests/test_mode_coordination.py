import asyncio
import unittest
from unittest.mock import MagicMock
from autotrade.clock import Clock
from autotrade.errors import SettingsError
from autotrade.storage.repo import InMemoryRepository
from autotrade.trading.experiment import ExperimentConfig
from autotrade.trading.models import Decision, TradingSettings, DEMO
from autotrade.trading.worker import UserWorker
from autotrade.trading.broker import TradeOutcome
from autotrade.vault.service import TokenVault
from autotrade.market.feed import SharedMarketFeed
from autotrade.trading.risk import RiskManager
from data.candles import Candle


def make_candle(t: int, o: float, h: float, l: float, c: float) -> Candle:
    return Candle(t, o, h, l, c)


class MockCoordinationBroker:
    def __init__(self):
        self._demo = True
        self._balance = 100.0
        self.placed_orders = []

    async def is_demo(self):
        return True

    async def is_alive(self):
        return True

    async def payout(self, asset: str):
        return 85

    async def payouts(self):
        return {"EURUSD_otc": 85, "GBPUSD_otc": 90}

    async def balance(self):
        return self._balance

    async def place(self, asset: str, direction: str, amount: float, expiry_seconds: int):
        trade_id = f"mock_{len(self.placed_orders) + 1}"
        self.placed_orders.append({
            "trade_id": trade_id,
            "asset": asset,
            "direction": direction,
            "amount": amount,
        })
        return trade_id

    async def outcome(self, trade_id: str, timeout: float):
        return TradeOutcome(result="win", profit=0.85)

    async def candle_history(self, symbol: str, timeframe: int, period: int):
        now = 1000000
        candles = []
        for i in range(35):
            t = now - (35 - i) * 60
            candles.append(make_candle(t, 1.1 + i * 0.001, 1.1 + i * 0.001 + 0.0005, 1.1 + i * 0.001 - 0.0005, 1.1 + i * 0.001 + 0.0003))
        return candles


class ModeCoordinationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.repo = InMemoryRepository()
        self.clock = Clock()
        self.broker = MockCoordinationBroker()
        vault = MagicMock(spec=TokenVault)
        feed = MagicMock(spec=SharedMarketFeed)
        feed.age = MagicMock(return_value=0.5)
        self.worker = UserWorker(
            user_id="test_user_coord",
            repo=self.repo,
            vault=vault,
            feed=feed,
            broker_factory=lambda ssid: self.broker,
            risk=RiskManager(),
            clock=self.clock,
        )
        self.worker._client_is_demo = True
        self.worker._broker = self.broker
        self.worker.balance = 100.0
        self.worker.balance_kind = "demo"
        self.worker.balance_at_monotonic = self.clock.monotonic()
        self.settings = TradingSettings(mode=DEMO, stake=1.0, stake_mode="martingale")
        self.worker.apply_settings(self.settings)

    async def test_martingale_sequence_protects_settings_changes(self):
        # When sequence is active, changing settings must raise SettingsError
        self.worker._martingale_active = True
        self.worker._sequence = {"id": "seq_1", "asset": "EURUSD_otc", "status": "active", "step": 1}
        self.assertTrue(self.worker.sequence_protected)

        new_settings = TradingSettings(mode=DEMO, stake=5.0, stake_mode="fixed")
        with self.assertRaises(SettingsError):
            self.worker.assert_configuration_change(new_settings)

    async def test_experiment_change_blocked_during_active_sequence(self):
        self.worker._martingale_active = True
        self.worker._sequence = {"id": "seq_1", "asset": "EURUSD_otc", "status": "active", "step": 1}
        exp = ExperimentConfig(id="exp_new", name="New Lab", status="running")
        with self.assertRaises(SettingsError):
            self.worker.set_experiment(exp)

    async def test_fixed_mode_allows_settings_changes(self):
        self.worker._martingale_active = False
        self.worker._sequence = None
        self.worker.stakes.step = 0
        self.assertFalse(self.worker.sequence_protected)

        new_settings = TradingSettings(mode=DEMO, stake=2.0, stake_mode="fixed")
        # Should not raise
        self.worker.assert_configuration_change(new_settings)
