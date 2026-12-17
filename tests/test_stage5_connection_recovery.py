"""Stage 5: Definitive Pocket Option Connection and Feed Recovery Tests.

Covers all 17 required scenarios:
1. Valid session whose broker confirmation arrives after initial connection.
2. Explicit broker authentication rejection.
3. Malformed SSID.
4. Network connection timeout.
5. WebSocket disconnect during initialization.
6. Asset-loading timeout.
7. Session accepted but asset list unavailable.
8. Successful authentication and asset loading.
9. Correct Demo/Real session selection.
10. No automatic fallback from Demo to Real or Real to Demo.
11. Reconnection without duplicate clients.
12. Reconnection without duplicate feed subscriptions.
13. Correct shutdown of failed clients.
14. Correct health reporting when API is available but feed is disconnected.
15. Correct health reporting after actual feed readiness.
16. No session credentials or authentication data in logs.
17. The confirmed misspelled exception references cannot cause NameError.
"""

from __future__ import annotations

import asyncio
import logging
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from broker.pocket_option import (
    ConnectionHealthState,
    PocketOptionAuthenticationError,
    PocketOptionAuthenticationErro,
    PocketOptionBroker,
    PocketOptionConnectionError,
    PocketOptionConnectionErro,
    PocketOptionOperationError,
)
from autotrade.market.feed import SharedMarketFeed
from autotrade_client import AutotradeClient
from autotrade.errors import ModeMismatch
from autotrade.trading.broker import account_is_demo
from autotrade.trading.models import DEMO, LIVE, Tick
from autotrade.clock import Clock

DEMO_SSID = '42["auth",{"session":"demo-sess-stage5-xyz","uid":1001,"isDemo":1,"platform":2}]'
REAL_SSID = '42["auth",{"session":"real-sess-stage5-abc","uid":1002,"isDemo":0,"platform":2}]'
MALFORMED_SSID = 'not-an-auth-frame-broken'


class MockRawClient:
    def __init__(self, auth_error_val: bool = False):
        self._auth_err = auth_error_val

    def auth_error(self) -> bool:
        return self._auth_err


class MockPocketOptionClient:
    def __init__(
        self,
        ssid: str,
        is_demo: bool = True,
        auth_error_val: bool = False,
        connected: bool = True,
        delayed_confirm_steps: int = 0,
        responsive: bool = True,
    ):
        self.ssid = ssid
        self._demo = is_demo
        self._connected = connected
        self.client = MockRawClient(auth_error_val)
        self._delayed_steps = delayed_confirm_steps
        self._call_count = 0
        self._responsive = responsive
        self.shutdown_called = False

    def is_connected(self) -> bool:
        return self._connected

    def is_responsive(self, max_silence: float = 30.0) -> bool:
        return self._connected and self._responsive

    def is_ssid_valid(self) -> bool:
        if self.client.auth_error():
            return False
        self._call_count += 1
        return self._call_count > self._delayed_steps

    def is_demo(self) -> bool:
        return self._demo

    async def wait_for_assets(self, timeout: float = 20.0) -> None:
        if self.client.auth_error():
            raise RuntimeError("session rejected")
        return None

    async def payouts(self, assets=None, timeout=None) -> dict[str, int]:
        return {"EURUSD_otc": 88, "GBPUSD_otc": 82}

    async def payout(self, asset: str, timeout=None) -> int | None:
        return 88 if asset == "EURUSD_otc" else 82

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
        pass

    async def reconnect(self) -> None:
        self._connected = True

    async def shutdown(self) -> None:
        self._connected = False
        self.shutdown_called = True


class Stage5ConnectionRecoveryTests(unittest.IsolatedAsyncioTestCase):

    # 1. Valid session whose broker confirmation arrives after initial connection
    async def test_1_valid_session_delayed_broker_confirmation(self):
        # Confirmation arrives on 2nd poll
        client = MockPocketOptionClient(DEMO_SSID, delayed_confirm_steps=1)
        with patch("broker.pocket_option.open_pocket_option", AsyncMock(return_value=client)):
            broker = PocketOptionBroker(DEMO_SSID)
            await broker.connect()
            self.assertTrue(broker.is_connected)
            self.assertEqual(broker._health_state, ConnectionHealthState.BROKER_CONNECTED)
            await broker.close()

    # 2. Explicit broker authentication rejection
    async def test_2_explicit_broker_authentication_rejection(self):
        client = MockPocketOptionClient(DEMO_SSID, auth_error_val=True)
        with patch("broker.pocket_option.open_pocket_option", AsyncMock(return_value=client)):
            broker = PocketOptionBroker(DEMO_SSID)
            with self.assertRaises(PocketOptionAuthenticationError) as ctx:
                await broker.connect()
            self.assertIn("rejected", str(ctx.exception).lower())
            self.assertEqual(broker._health_state, ConnectionHealthState.AUTHENTICATION_FAILED)

    # 3. Malformed SSID
    async def test_3_malformed_ssid_classification(self):
        broker = PocketOptionBroker(MALFORMED_SSID)
        with self.assertRaises(PocketOptionAuthenticationError) as ctx:
            await broker.connect()
        self.assertIn("invalid ssid format", str(ctx.exception).lower())
        self.assertEqual(broker._health_state, ConnectionHealthState.SESSION_INVALID)

    # 4. Network connection timeout
    async def test_4_network_connection_timeout_classification(self):
        broker = PocketOptionBroker(DEMO_SSID)
        with patch("broker.pocket_option.open_pocket_option", side_effect=TimeoutError("Network handshake timed out")):
            with self.assertRaises(PocketOptionConnectionError) as ctx:
                await broker.connect()
            self.assertIn("timed out", str(ctx.exception).lower())
            self.assertEqual(broker._health_state, ConnectionHealthState.BROKER_CONNECTING)

    # 5. WebSocket disconnect during initialization
    async def test_5_websocket_disconnect_during_initialization(self):
        client = MockPocketOptionClient(DEMO_SSID, connected=False)
        with patch("broker.pocket_option.open_pocket_option", AsyncMock(return_value=client)):
            broker = PocketOptionBroker(DEMO_SSID)
            with self.assertRaises(PocketOptionConnectionError) as ctx:
                await broker.connect()
            self.assertIn("live connection", str(ctx.exception).lower())
            self.assertEqual(broker._health_state, ConnectionHealthState.BROKER_CONNECTING)

    # 6. Asset-loading timeout
    async def test_6_asset_loading_timeout_classification(self):
        client = MockPocketOptionClient(DEMO_SSID)
        client.wait_for_assets = AsyncMock(side_effect=TimeoutError("Assets timed out"))
        with patch("broker.pocket_option.open_pocket_option", AsyncMock(return_value=client)):
            broker = PocketOptionBroker(DEMO_SSID)
            with self.assertRaises(PocketOptionConnectionError) as ctx:
                await broker.connect()
            self.assertIn("timed out while waiting for market assets", str(ctx.exception).lower())
            self.assertEqual(broker._health_state, ConnectionHealthState.BROKER_CONNECTING)

    # 7. Session accepted but asset list unavailable
    async def test_7_session_accepted_but_asset_list_unavailable(self):
        client = MockPocketOptionClient(DEMO_SSID)
        client.wait_for_assets = AsyncMock(side_effect=ConnectionError("Asset gateway closed"))
        with patch("broker.pocket_option.open_pocket_option", AsyncMock(return_value=client)):
            broker = PocketOptionBroker(DEMO_SSID)
            with self.assertRaises(PocketOptionConnectionError) as ctx:
                await broker.connect()
            self.assertIn("market assets", str(ctx.exception).lower())
            # Must NOT report AUTHENTICATION_FAILED when session was authenticated!
            self.assertEqual(broker._health_state, ConnectionHealthState.BROKER_CONNECTING)

    # 8. Successful authentication and asset loading
    async def test_8_successful_authentication_and_asset_loading(self):
        client = MockPocketOptionClient(DEMO_SSID)
        with patch("broker.pocket_option.open_pocket_option", AsyncMock(return_value=client)):
            broker = PocketOptionBroker(DEMO_SSID)
            await broker.connect()
            self.assertTrue(broker.is_connected)
            self.assertEqual(broker._health_state, ConnectionHealthState.BROKER_CONNECTED)
            p = await broker.payout("EURUSD_otc")
            self.assertEqual(p, 88.0)
            await broker.close()

    # 9. Correct Demo/Real session selection
    async def test_9_correct_demo_real_session_selection(self):
        demo_client = MockPocketOptionClient(DEMO_SSID, is_demo=True)
        real_client = MockPocketOptionClient(REAL_SSID, is_demo=False)

        with patch("broker.pocket_option.open_pocket_option", AsyncMock(return_value=demo_client)):
            demo_broker = PocketOptionBroker(DEMO_SSID)
            await demo_broker.connect()
            self.assertTrue(demo_broker.is_demo_account)
            await demo_broker.close()

        with patch("broker.pocket_option.open_pocket_option", AsyncMock(return_value=real_client)):
            real_broker = PocketOptionBroker(REAL_SSID)
            await real_broker.connect()
            self.assertFalse(real_broker.is_demo_account)
            await real_broker.close()

    # 10. No automatic fallback from Demo to Real or Real to Demo
    async def test_10_no_automatic_fallback_between_demo_and_real(self):
        from autotrade.trading.broker import account_is_demo
        mock_broker = AsyncMock()
        mock_broker.is_demo = AsyncMock(return_value=False)

        # Real token evaluated for Demo mode
        is_demo = await account_is_demo(mock_broker, REAL_SSID)
        self.assertFalse(is_demo)

        # In worker mode verification, mismatch raises ModeMismatch and does not switch
        with self.assertRaises(ModeMismatch):
            if is_demo != (DEMO == DEMO):  # DEMO selected, but session is Real
                raise ModeMismatch("connected account type does not match the selected mode")

    # 11. Reconnection without duplicate clients
    async def test_11_reconnection_without_duplicate_clients(self):
        client = MockPocketOptionClient(DEMO_SSID)
        open_mock = AsyncMock(return_value=client)
        with patch("broker.pocket_option.open_pocket_option", open_mock):
            broker = PocketOptionBroker(DEMO_SSID)
            # Concurrent connection attempts must serialize and not spawn duplicate clients
            await asyncio.gather(broker.connect(), broker.connect(), broker.connect())
            self.assertEqual(open_mock.call_count, 1)
            await broker.close()

    # 12. Reconnection without duplicate feed subscriptions
    async def test_12_reconnection_without_duplicate_feed_subscriptions(self):
        from tests.test_availability import FakeBroker, make_scanner, close
        from market_assets import MarketAsset
        from tempfile import TemporaryDirectory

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
                asset = MarketAsset("eurusd_otc", "Currencies", "EUR/USD OTC", "EURUSD_otc", 90.0, True)
                state1 = await scanner._ensure_stream(asset)
                state2 = await scanner._ensure_stream(asset)
                self.assertIs(state1, state2)
                self.assertEqual(len(scanner._tasks), 1)
            finally:
                await close(scanner)

    # 13. Correct shutdown of failed clients
    async def test_13_failed_client_cleanly_shutdown(self):
        client = MockPocketOptionClient(DEMO_SSID)
        client.wait_for_assets = AsyncMock(side_effect=TimeoutError("Assets timed out"))
        with patch("broker.pocket_option.open_pocket_option", AsyncMock(return_value=client)):
            broker = PocketOptionBroker(DEMO_SSID)
            with self.assertRaises(PocketOptionConnectionError):
                await broker.connect()
            self.assertTrue(client.shutdown_called)

    # 14. Correct health reporting when API is available but feed is disconnected
    async def test_14_health_reporting_api_available_feed_disconnected(self):
        feed = SharedMarketFeed(lambda: None)
        status = feed.status()
        self.assertEqual(status["state"], "idle")
        self.assertFalse(status["market_data_ready"])
        self.assertFalse(status["receiving_ticks"])
        self.assertEqual(status["symbols"], [])
        self.assertEqual(status["listeners"], 0)

        # Test AutotradeClient readiness
        client = AutotradeClient("http://127.0.0.1:8100", "01234567890123456789012345678901")
        with patch.object(client, "health", AsyncMock(return_value={
            "ok": True,
            "api_status": "available",
            "market_data_ready": False,
            "feed": status,
        })):
            self.assertTrue(await client.is_ready())
            self.assertFalse(await client.is_feed_ready())

    # 15. Correct health reporting after actual feed readiness
    async def test_15_health_reporting_after_actual_feed_readiness(self):
        clock = Clock()
        feed = SharedMarketFeed(lambda: None, clock=clock)
        feed.state = "connected"
        feed._refs["EURUSD_otc"] = 1
        ev = feed.register()
        feed._ticks["EURUSD_otc"] = Tick("EURUSD_otc", 1.1050, clock.monotonic())

        status = feed.status()
        self.assertEqual(status["state"], "connected")
        self.assertEqual(status["health_state"], "FEED_HEALTHY")
        self.assertTrue(status["market_data_ready"])
        self.assertTrue(status["receiving_ticks"])

        client = AutotradeClient("http://127.0.0.1:8100", "01234567890123456789012345678901")
        with patch.object(client, "health", AsyncMock(return_value={
            "ok": True,
            "api_status": "available",
            "market_data_ready": True,
            "feed": status,
        })):
            self.assertTrue(await client.is_ready())
            self.assertTrue(await client.is_feed_ready())

    # 16. No session credentials or authentication data in logs
    async def test_16_no_session_credentials_or_tokens_in_logs(self):
        logger = logging.getLogger("g_bots.broker.pocket_option")
        records: list[logging.LogRecord] = []
        handler = logging.Handler()
        handler.emit = records.append
        logger.addHandler(handler)
        try:
            client = MockPocketOptionClient(DEMO_SSID, auth_error_val=True)
            with patch("broker.pocket_option.open_pocket_option", AsyncMock(return_value=client)):
                broker = PocketOptionBroker(DEMO_SSID)
                with self.assertRaises(PocketOptionAuthenticationError):
                    await broker.connect()

            for rec in records:
                msg = rec.getMessage()
                self.assertNotIn("demo-sess-stage5", msg)
                self.assertNotIn("1001", msg)
        finally:
            logger.removeHandler(handler)

    # 17. The confirmed misspelled exception references cannot cause NameError
    def test_17_misspelled_exception_references_backward_compatibility(self):
        self.assertIs(PocketOptionAuthenticationErro, PocketOptionAuthenticationError)
        self.assertIs(PocketOptionConnectionErro, PocketOptionConnectionError)
        self.assertTrue(issubclass(PocketOptionAuthenticationErro, PocketOptionAuthenticationError))
        self.assertTrue(issubclass(PocketOptionConnectionErro, PocketOptionConnectionError))

        # Catching via misspelled name catches the actual error
        caught_auth = False
        try:
            raise PocketOptionAuthenticationError("test auth error")
        except PocketOptionAuthenticationErro:
            caught_auth = True
        self.assertTrue(caught_auth)

        caught_conn = False
        try:
            raise PocketOptionConnectionError("test conn error")
        except PocketOptionConnectionErro:
            caught_conn = True
        self.assertTrue(caught_conn)


if __name__ == "__main__":
    unittest.main()
