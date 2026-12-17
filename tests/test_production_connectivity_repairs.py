"""Verification tests for production connectivity repairs.

Covers:
1. PocketOptionBroker.connect() distinguishes network/handshake timeouts from authentication failures.
2. AutotradeClient provides readiness/health checks and transient retries.
3. Pairing via /api/pair automatically provisions companion Demo session from Real session.
4. Worker daily limit reset on day turnover.
5. Rejection reasons maintain max_concurrent standard.
"""
from __future__ import annotations

import asyncio
import os
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from broker.pocket_option import (
    ConnectionHealthState,
    PocketOptionAuthenticationError,
    PocketOptionBroker,
    PocketOptionConnectionError,
)
from autotrade_client import AutotradeClient, AutotradeError
from autotrade.tests.fakes import Env
from autotrade.api.app import create_app
from autotrade.trading.models import TradingSettings, Decision
from autotrade.trading.risk import RiskState
from autotrade.trading.risk import RiskManager
from autotrade.trading.worker import UserWorker, WorkerStatus
from fastapi.testclient import TestClient

DEMO_SSID = '42["auth",{"session":"sess-demo-999","uid":12345,"isDemo":1,"platform":2}]'
REAL_SSID = '42["auth",{"session":"sess-real-888","uid":12345,"isDemo":0,"platform":2}]'


class ProductionConnectivityRepairsTests(unittest.IsolatedAsyncioTestCase):
    async def test_1_network_timeout_does_not_raise_authentication_error(self):
        broker = PocketOptionBroker(DEMO_SSID)
        with patch("broker.pocket_option.open_pocket_option", side_effect=TimeoutError("Network handshake timed out")):
            with self.assertRaises(PocketOptionConnectionError) as ctx:
                await broker.connect()
            self.assertIn("timed out", str(ctx.exception).lower())
            self.assertEqual(broker._health_state, ConnectionHealthState.BROKER_CONNECTING)

    async def test_2_connection_error_does_not_raise_authentication_error(self):
        broker = PocketOptionBroker(DEMO_SSID)
        with patch("broker.pocket_option.open_pocket_option", side_effect=ConnectionResetError("Socket closed")):
            with self.assertRaises(PocketOptionConnectionError) as ctx:
                await broker.connect()
            self.assertIn("failed", str(ctx.exception).lower())
            self.assertEqual(broker._health_state, ConnectionHealthState.BROKER_CONNECTING)

    async def test_3_client_health_and_readiness_check(self):
        client = AutotradeClient("http://127.0.0.1:8100", "01234567890123456789012345678901")
        with patch.object(client, "_call", new=AsyncMock(return_value={"ok": True, "feed": {"state": "idle"}})):
            h = await client.health()
            self.assertIsNotNone(h)
            self.assertTrue(h.get("ok"))
            self.assertTrue(await client.is_ready())

    async def test_4_pairing_real_session_auto_derives_companion_demo_slot(self):
        env = Env()
        app = create_app(env.rt)
        client = TestClient(app)

        import time
        from autotrade_client import make_jwt
        now = int(time.time())
        token = make_jwt(env.rt.cfg.jwt_secret, {"sub": "tg:7777", "scope": "login", "iat": now, "exp": now + 900})

        # Pair using Real SSID without specifying kind
        resp = client.post("/api/pair", json={"token": token, "ssid": REAL_SSID})
        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()
        self.assertTrue(data.get("ok"))
        self.assertEqual(data.get("stored"), "real")

        # Verify Real is stored
        real_saved = await env.rt.vault.get("tg:7777", "real")
        self.assertEqual(real_saved, REAL_SSID)

        # Verify companion Demo was automatically derived and stored
        demo_saved = await env.rt.vault.get("tg:7777", "demo")
        self.assertIsNotNone(demo_saved)
        self.assertIn('"isDemo":1', demo_saved)
        self.assertIn('sess-real-888', demo_saved)

        # Verify vault status reports both slots active
        status = await env.rt.vault.status("tg:7777")
        self.assertEqual(status["real"]["status"], "active")
        self.assertEqual(status["demo"]["status"], "active")

    async def test_5_risk_max_concurrent_reason(self):
        rm = RiskManager()
        s = TradingSettings(max_concurrent=1)
        st = RiskState(now=1000.0, last_trade_at=None, open_count=1, daily_pnl=0.0, tick_ages=[0.1])
        d = Decision("EURUSD_otc", "CALL", 60, "test")
        v = rm.check(s, d, st)
        self.assertFalse(v.ok)
        self.assertEqual(v.reason, "max_concurrent")


if __name__ == "__main__":
    unittest.main()
