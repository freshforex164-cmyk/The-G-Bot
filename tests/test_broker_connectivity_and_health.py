"""Tests for broker connectivity, authentication, payouts, and structured connection health."""

from __future__ import annotations

import asyncio
import os
import time
import unittest
from datetime import datetime, timezone
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import config
from broker.pocket_option import (
    ConnectionHealthState,
    PocketOptionAuthenticationError,
    PocketOptionBroker,
    PocketOptionConnectionError,
    PocketOptionOperationError,
)
from data.candles import Candle, CandleBuilder
from market_assets import MarketAsset
from scanner import SignalScanner
from strategy.model import Signal
from subscriber_store import SubscriberStore

DEMO_SSID = '42["auth",{"session":"demo-sess-12345","uid":101,"isDemo":1}]'
REAL_SSID = '42["auth",{"session":"real-sess-12345","uid":102,"isDemo":0}]'
MALFORMED_SSID = 'not-an-auth-frame'


class MockRawClient:
    def __init__(self, auth_error_val: bool = False):
        self._auth_err = auth_error_val

    def auth_error(self) -> bool:
        return self._auth_err


class MockPocketOptionClient:
    def __init__(self, ssid: str, is_demo: bool = True, auth_error_val: bool = False, connected: bool = True):
        self.ssid = ssid
        self._demo = is_demo
        self._connected = connected
        self._confirmed = True
        self.client = MockRawClient(auth_error_val)
        self.unsubscribed: list[str] = []

    def is_connected(self) -> bool:
        return self._connected

    def is_ssid_valid(self) -> bool:
        return not self.client.auth_error() and self._confirmed

    def is_demo(self) -> bool:
        return self._demo

    async def wait_for_assets(self, timeout: float = 20.0) -> None:
        if self.client.auth_error():
            raise RuntimeError("session rejected")
        return None

    async def payouts(self, assets=None, timeout=None) -> dict[str, int]:
        return {"EURUSD_otc": 88, "GBPUSD_otc": 82, "USDJPY_otc": 85}

    async def payout(self, asset: str, timeout=None) -> int | None:
        payouts = {"EURUSD_otc": 88, "GBPUSD_otc": 82, "USDJPY_otc": 85}
        return payouts.get(asset)

    async def active_assets(self) -> list[dict]:
        return [
            {"symbol": "EURUSD_otc", "name": "EUR/USD OTC", "is_active": True, "payout": 88},
            {"symbol": "GBPUSD_otc", "name": "GBP/USD OTC", "is_active": True, "payout": 82},
        ]

    async def subscribe_symbol(self, pair: str):
        class Sub:
            def __init__(self):
                self.count = 0
            def __aiter__(self):
                return self
            async def __anext__(self):
                if self.count >= 1:
                    await asyncio.sleep(3600)
                self.count += 1
                return {"timestamp": time.time(), "close": 1.1050}
        return Sub()

    async def unsubscribe(self, pair: str) -> None:
        self.unsubscribed.append(pair)

    async def reconnect(self) -> None:
        self._connected = True

    async def shutdown(self) -> None:
        self._connected = False


class BrokerConnectivityAndHealthTests(unittest.IsolatedAsyncioTestCase):

    # 1. Valid Demo session authentication
    async def test_1_valid_demo_session_authentication(self):
        client = MockPocketOptionClient(DEMO_SSID, is_demo=True)
        with patch("broker.pocket_option.open_pocket_option", AsyncMock(return_value=client)):
            broker = PocketOptionBroker(DEMO_SSID)
            await broker.connect()
            self.assertTrue(broker.is_connected)
            self.assertTrue(broker.is_demo_account)
            self.assertEqual(broker._health_state, ConnectionHealthState.BROKER_CONNECTED)
            await broker.close()

    # 2. Valid Real session authentication
    async def test_2_valid_real_session_authentication(self):
        client = MockPocketOptionClient(REAL_SSID, is_demo=False)
        with patch("broker.pocket_option.open_pocket_option", AsyncMock(return_value=client)):
            broker = PocketOptionBroker(REAL_SSID)
            await broker.connect()
            self.assertTrue(broker.is_connected)
            self.assertFalse(broker.is_demo_account)
            self.assertEqual(broker._health_state, ConnectionHealthState.BROKER_CONNECTED)
            await broker.close()

    # 3. Demo/Real session isolation
    async def test_3_demo_real_session_isolation(self):
        demo_client = MockPocketOptionClient(DEMO_SSID, is_demo=True)
        real_client = MockPocketOptionClient(REAL_SSID, is_demo=False)
        with patch("broker.pocket_option.open_pocket_option", AsyncMock(return_value=demo_client)):
            demo_broker = PocketOptionBroker(DEMO_SSID)
            await demo_broker.connect()
            self.assertEqual(config.account_type(DEMO_SSID), "DEMO")
            self.assertTrue(demo_broker.is_demo_account)
            await demo_broker.close()

        with patch("broker.pocket_option.open_pocket_option", AsyncMock(return_value=real_client)):
            real_broker = PocketOptionBroker(REAL_SSID)
            await real_broker.connect()
            self.assertEqual(config.account_type(REAL_SSID), "REAL")
            self.assertFalse(real_broker.is_demo_account)
            await real_broker.close()

    # 4. Missing SSID
    async def test_4_missing_ssid(self):
        broker = PocketOptionBroker("")
        with self.assertRaises(PocketOptionAuthenticationError):
            await broker.connect()
        self.assertEqual(broker._health_state, ConnectionHealthState.SESSION_MISSING)

    # 5. Expired or rejected SSID
    async def test_5_expired_or_rejected_ssid(self):
        client = MockPocketOptionClient(DEMO_SSID, auth_error_val=True)
        with patch("broker.pocket_option.open_pocket_option", AsyncMock(return_value=client)):
            broker = PocketOptionBroker(DEMO_SSID)
            with self.assertRaises(PocketOptionAuthenticationError) as ctx:
                await broker.connect()
            self.assertIn("rejected", str(ctx.exception).lower())
            self.assertEqual(broker._health_state, ConnectionHealthState.AUTHENTICATION_FAILED)

    # 6. Authentication failure and recovery
    async def test_6_authentication_failure_and_recovery(self):
        rejected_client = MockPocketOptionClient(DEMO_SSID, auth_error_val=True)
        accepted_client = MockPocketOptionClient(DEMO_SSID, auth_error_val=False)
        with patch("broker.pocket_option.open_pocket_option", AsyncMock(return_value=rejected_client)):
            broker = PocketOptionBroker(DEMO_SSID)
            with self.assertRaises(PocketOptionAuthenticationError):
                await broker.connect()
            self.assertEqual(broker._health_state, ConnectionHealthState.AUTHENTICATION_FAILED)

        # Recovery with valid session
        with patch("broker.pocket_option.open_pocket_option", AsyncMock(return_value=accepted_client)):
            fresh_broker = PocketOptionBroker(DEMO_SSID)
            await fresh_broker.connect()
            self.assertTrue(fresh_broker.is_connected)
            self.assertEqual(fresh_broker._health_state, ConnectionHealthState.BROKER_CONNECTED)
            await fresh_broker.close()

    # 7. Broker WebSocket connection failure (not false auth failure)
    async def test_7_broker_websocket_connection_failure(self):
        client = MockPocketOptionClient(DEMO_SSID)
        client.wait_for_assets = AsyncMock(side_effect=TimeoutError("network stalled"))
        with patch("broker.pocket_option.open_pocket_option", AsyncMock(return_value=client)):
            broker = PocketOptionBroker(DEMO_SSID)
            with self.assertRaises(PocketOptionConnectionError) as ctx:
                await broker.connect()
            self.assertIn("connection timed out", str(ctx.exception).lower())
            self.assertEqual(broker._health_state, ConnectionHealthState.BROKER_CONNECTING)

    # 8. Successful WebSocket reconnection
    async def test_8_successful_websocket_reconnection(self):
        client = MockPocketOptionClient(DEMO_SSID)
        with patch("broker.pocket_option.open_pocket_option", AsyncMock(return_value=client)):
            broker = PocketOptionBroker(DEMO_SSID)
            await broker.connect()
            self.assertTrue(broker.is_connected)
            client._connected = False
            self.assertFalse(broker.is_connected)
            with patch.object(broker, "_reconnect_lock", asyncio.Lock()):
                with patch("broker.pocket_option.RECONNECT_BASE_DELAY_SECONDS", 0):
                    await broker.connect()
            self.assertTrue(broker.is_connected)
            await broker.close()

    # 9. Subscription failure
    async def test_9_subscription_failure(self):
        client = MockPocketOptionClient(DEMO_SSID)
        client.subscribe_symbol = AsyncMock(side_effect=ValueError("bad symbol"))
        with patch("broker.pocket_option.open_pocket_option", AsyncMock(return_value=client)):
            broker = PocketOptionBroker(DEMO_SSID)
            await broker.connect()
            ticks = broker.subscribe_ticks("BAD_SYMBOL")
            with self.assertRaises(PocketOptionOperationError):
                await anext(ticks)
            await broker.close()

    # 10. Incoming tick processing
    async def test_10_incoming_tick_processing(self):
        client = MockPocketOptionClient(DEMO_SSID)
        with patch("broker.pocket_option.open_pocket_option", AsyncMock(return_value=client)):
            broker = PocketOptionBroker(DEMO_SSID)
            await broker.connect()
            ticks = broker.subscribe_ticks("EURUSD_otc")
            tick = await anext(ticks)
            self.assertIn("timestamp", tick)
            self.assertIn("close", tick)
            self.assertEqual(tick["close"], 1.1050)
            await ticks.aclose()
            await broker.close()

    # 11. Stale tick detection
    async def test_11_stale_tick_detection(self):
        scanner = SignalScanner(MockPocketOptionClient(DEMO_SSID), SimpleNamespace(subscribers={}))
        state = SimpleNamespace(
            candles=CandleBuilder(period_seconds=60),
            latest_price=None,
            latest_tick_at=None,
            first_tick=asyncio.Event(),
        )
        old_time = time.time() - 100.0  # 100 seconds stale
        stale_tick = {"timestamp": old_time, "close": 1.25}
        scanner._handle_tick("EURUSD_otc", state, stale_tick)
        self.assertIsNone(state.latest_price)
        self.assertFalse(state.first_tick.is_set())

    # 12. Payout retrieval success
    async def test_12_payout_retrieval_success(self):
        client = MockPocketOptionClient(DEMO_SSID)
        with patch("broker.pocket_option.open_pocket_option", AsyncMock(return_value=client)):
            broker = PocketOptionBroker(DEMO_SSID)
            await broker.connect()
            p = await broker.payout("EURUSD_otc")
            self.assertEqual(p, 88.0)
            all_p = await broker.payouts()
            self.assertEqual(all_p.get("EURUSD_otc"), 88.0)
            await broker.close()

    # 13. Payout retrieval failure
    async def test_13_payout_retrieval_failure(self):
        client = MockPocketOptionClient(DEMO_SSID)
        client.payout = AsyncMock(side_effect=TimeoutError("payout timed out"))
        client.payouts = AsyncMock(side_effect=TimeoutError("payouts timed out"))
        with patch("broker.pocket_option.open_pocket_option", AsyncMock(return_value=client)):
            broker = PocketOptionBroker(DEMO_SSID)
            await broker.connect()
            val = await broker.payout("EURUSD_otc")
            self.assertIsNone(val)
            await broker.close()

    # 14. Payout response parsing
    async def test_14_payout_response_parsing(self):
        client = MockPocketOptionClient(DEMO_SSID)
        client.payouts = AsyncMock(return_value={"EURUSD_otc": 92, "USDJPY_otc": "80", "BAD": None, "ZERO": 0})
        with patch("broker.pocket_option.open_pocket_option", AsyncMock(return_value=client)):
            broker = PocketOptionBroker(DEMO_SSID)
            await broker.connect()
            payouts = await broker.payouts()
            self.assertEqual(payouts.get("EURUSD_otc"), 92.0)
            self.assertEqual(payouts.get("ZERO"), 0.0)
            self.assertNotIn("BAD", payouts)
            await broker.close()

    # 15. Invalid asset symbols
    async def test_15_invalid_asset_symbols(self):
        client = MockPocketOptionClient(DEMO_SSID)
        with patch("broker.pocket_option.open_pocket_option", AsyncMock(return_value=client)):
            broker = PocketOptionBroker(DEMO_SSID)
            await broker.connect()
            p = await broker.payout("NONEXISTENT_SYMBOL_XYZ")
            self.assertIsNone(p)
            await broker.close()

    # 16. Asset selection with valid market data
    async def test_16_asset_selection_with_valid_market_data(self):
        from tests.test_availability import FakeBroker, make_scanner, close
        from tests.test_asset_selector import trend
        from dataclasses import asdict

        rows = [{"symbol": "EURUSD_otc", "name": "EUR/USD OTC", "is_active": True, "payout": 90}]
        class GoodBroker(FakeBroker):
            is_connected = True
            async def active_assets(self):
                return rows
            async def payouts(self):
                return {"EURUSD_otc": 90}
            async def candle_history(self, symbol, *_args):
                return [asdict(c) for c in trend()]

        with TemporaryDirectory() as folder:
            scanner, store = make_scanner(GoodBroker({"EURUSD_otc": 1}), folder)
            try:
                res = await scanner.auto_select_best(1)
                self.assertIsNotNone(res)
                self.assertEqual(scanner.last_auto_select_reason, "SUCCESS")
                self.assertEqual(res[0].symbol, "EURUSD_otc")
            finally:
                await close(scanner)

    # 17. Asset selection when authentication fails
    async def test_17_asset_selection_when_authentication_fails(self):
        class AuthFailedBroker:
            is_connected = False
            _health_state = ConnectionHealthState.AUTHENTICATION_FAILED
            _last_auth_error = "broker rejected the session"

        scanner = SignalScanner(AuthFailedBroker(), SimpleNamespace(subscribers={}))
        res = await scanner.auto_select_best(1)
        self.assertIsNone(res)
        self.assertEqual(scanner.last_auto_select_reason, "AUTHENTICATION_FAILED")

    # 18. Asset selection when payouts are unavailable
    async def test_18_asset_selection_when_payouts_are_unavailable(self):
        from tests.test_availability import FakeBroker, make_scanner, close

        rows = [{"symbol": "EURUSD_otc", "name": "EUR/USD OTC", "is_active": True, "payout": 0}]
        class NoPayoutBroker(FakeBroker):
            is_connected = True
            async def active_assets(self):
                return rows
            async def payouts(self):
                return {}

        with TemporaryDirectory() as folder:
            scanner, store = make_scanner(NoPayoutBroker(), folder)
            try:
                res = await scanner.auto_select_best(1)
                self.assertIsNone(res)
                self.assertEqual(scanner.last_auto_select_reason, "PAYOUT_UNAVAILABLE")
            finally:
                await close(scanner)

    # 19. Prevention of duplicate subscriptions
    async def test_19_prevention_of_duplicate_subscriptions(self):
        from tests.test_availability import FakeBroker, make_scanner, close

        rows = [{"symbol": "EURUSD_otc", "name": "EUR/USD OTC", "is_active": True, "payout": 90}]
        class SubBroker(FakeBroker):
            is_connected = True
            async def active_assets(self):
                return rows
            async def payouts(self):
                return {"EURUSD_otc": 90}

        with TemporaryDirectory() as folder:
            scanner, store = make_scanner(SubBroker({"EURUSD_otc": 1}), folder)
            try:
                asset = MarketAsset(
                    catalog_id="eurusd_otc",
                    category="Currencies",
                    display_name="EUR/USD OTC",
                    symbol="EURUSD_otc",
                    payout=90.0,
                    is_open=True,
                )
                state1 = await scanner._ensure_stream(asset)
                self.assertIsNotNone(state1)
                # Second call reuses existing state without duplicate task
                state2 = await scanner._ensure_stream(asset)
                self.assertIs(state1, state2)
                self.assertEqual(len(scanner._tasks), 1)
            finally:
                await close(scanner)

    # 20. Preservation of existing trading-state protections
    async def test_20_preservation_of_existing_trading_state_protections(self):
        from autotrade.tests.fakes import Env
        e = Env()
        await e.add_user("u")
        await e.rt.manager.start("u")
        worker = e.rt.manager._workers["u"]
        self.assertEqual(worker.settings.stake, 1.0)
        self.assertFalse(worker.is_rotation_locked)
        await e.rt.manager.stop("u")
        # Verify Martingale safeguards remain intact
        from autotrade.trading.models import MARTINGALE_MAX_STEPS, MARTINGALE_MIN_BALANCE
        self.assertEqual(MARTINGALE_MAX_STEPS, 2)
        self.assertEqual(MARTINGALE_MIN_BALANCE, 20.0)


if __name__ == "__main__":
    unittest.main()
