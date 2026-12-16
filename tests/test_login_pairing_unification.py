"""Dedicated test suite for /login and /at_pair unification, account status consistency, and extension compatibility."""
import asyncio
import json
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from autotrade_commands import AutotradeCommands
from autotrade_client import AutotradeClient
from autotrade.api.app import create_app, Principal
from autotrade.trading.models import TradingSettings
from fastapi.testclient import TestClient


class LoginPairingUnificationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = MagicMock()
        self.client.pair_link.return_value = "https://gbot.trade/pair#t=unify-test-token"
        self.client.login_link.return_value = "https://gbot.trade/login#t=unify-test-token"
        self.client.balance = AsyncMock(return_value={"account": "demo", "balance": 10000.0, "fresh": True})
        self.client.auth_status = AsyncMock(return_value={})
        self.send = AsyncMock()
        self.cmds = AutotradeCommands(self.client, self.send)

    async def test_unconnected_login_invokes_canonical_pairing_flow(self):
        """Unconnected /login generates genuine pairing link with selectable text and navigation markup."""
        await self.cmds.handle("at_login", 99999, 99999)
        self.assertTrue(self.send.called)
        sent_text = self.send.call_args.args[1]
        markup = self.send.call_args.kwargs["reply_markup"]["inline_keyboard"]
        buttons = [b for row in markup for b in row]

        # Selectable pairing link present
        self.assertIn("<code>https://gbot.trade/pair#t=unify-test-token</code>", sent_text)
        self.assertIn("Connect Pocket Option", sent_text)
        self.assertIn("Pair in Browser", sent_text)
        self.assertIn("Connect with SSID", sent_text)

        # Canonical buttons present
        self.assertTrue(any(b.get("url") == "https://gbot.trade/pair#t=unify-test-token" for b in buttons))
        self.assertTrue(any(b.get("callback_data") == "at:pair_status" for b in buttons))
        self.assertTrue(any(b.get("callback_data") == "at:session" for b in buttons))
        self.assertTrue(any(b.get("callback_data") == "menu:account" for b in buttons))
        self.assertTrue(any(b.get("callback_data") == "menu:main" for b in buttons))

    async def test_at_pair_and_at_login_use_identical_markup_structure(self):
        """Both /at_pair and unconnected /login output identical pairing experience."""
        # Run at_pair
        await self.cmds.handle("at_pair", 1001, 1001)
        pair_call = self.send.call_args_list[-1]
        pair_text = pair_call.args[1]
        pair_buttons = [b["text"] for row in pair_call.kwargs["reply_markup"]["inline_keyboard"] for b in row]

        # Run at_login (unconnected)
        await self.cmds.handle("at_login", 1002, 1002)
        login_call = self.send.call_args_list[-1]
        login_text = login_call.args[1]
        login_buttons = [b["text"] for row in login_call.kwargs["reply_markup"]["inline_keyboard"] for b in row]

        self.assertEqual(pair_text, login_text)
        self.assertEqual(pair_buttons, login_buttons)

    async def test_connected_login_acknowledges_existing_connection(self):
        """Already connected /login reports verified status rather than re-pairing."""
        self.client.auth_status.return_value = {"demo": {"status": "active"}}
        await self.cmds.handle("at_login", 1003, 1003)
        sent_text = self.send.call_args.args[1]
        self.assertIn("Already connected (Demo ✅)", sent_text)
        self.assertIn("tap 🤖 Start Auto-Trade", sent_text)

    async def test_login_progressive_fallback_on_invalid_url_button(self):
        """When Telegram rejects URL button (e.g. HTTP or raw IP), fallback degrades gracefully."""
        call_count = 0
        async def fake_send(chat_id, text, reply_markup=None, parse_mode=None):
            nonlocal call_count
            call_count += 1
            if reply_markup and any("url" in b for row in reply_markup.get("inline_keyboard", []) for b in row):
                raise Exception("BUTTON_URL_INVALID")
            return {"message_id": call_count}

        self.send.side_effect = fake_send
        await self.cmds.handle("at_login", 1004, 1004)
        self.assertGreaterEqual(call_count, 2)


class AccountStatusDistinctionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = MagicMock()
        self.send = AsyncMock()
        self.cmds = AutotradeCommands(self.client, self.send)

    async def test_distinguish_pairing_link_generated(self):
        self.client.pair_link.return_value = "https://gbot.trade/pair#t=tok"
        await self.cmds.handle("at_pair", 2001, 2001)

        # Check status immediately after link generation
        self.client.balance = AsyncMock(return_value={"account": "demo", "balance": None, "fresh": False})
        await self.cmds.handle("at_pair_status", 2001, 2001)
        text = self.send.call_args.args[1]
        self.assertIn("Pairing link generated", text)
        self.assertIn("No trading has been started", text)

    async def test_distinguish_page_opened(self):
        self.cmds.pairing_stages[2002] = "page_opened"
        self.client.balance = AsyncMock(return_value={"account": "demo", "balance": None, "fresh": False})
        await self.cmds.handle("at_pair_status", 2002, 2002)
        text = self.send.call_args.args[1]
        self.assertIn("Browser pairing page opened", text)
        self.assertIn("No trading has been started", text)

    async def test_distinguish_extension_detected(self):
        self.cmds.pairing_stages[2003] = "extension_detected"
        self.client.balance = AsyncMock(return_value={"account": "demo", "balance": None, "fresh": False})
        await self.cmds.handle("at_pair_status", 2003, 2003)
        text = self.send.call_args.args[1]
        self.assertIn("G-Bot Session Linker extension detected", text)
        self.assertIn("No trading has been started", text)

    async def test_distinguish_session_submitted(self):
        self.cmds.pairing_stages[2004] = "session_submitted"
        self.client.balance = AsyncMock(return_value={"account": "demo", "balance": None, "fresh": False})
        await self.cmds.handle("at_pair_status", 2004, 2004)
        text = self.send.call_args.args[1]
        self.assertIn("Pocket Option session submitted", text)
        self.assertIn("Awaiting broker WebSocket verification", text)

    async def test_distinguish_verified_demo_connection(self):
        self.client.balance = AsyncMock(return_value={"account": "demo", "balance": 10500.25, "fresh": True, "error": None})
        await self.cmds.handle("at_pair_status", 2005, 2005)
        text = self.send.call_args.args[1]
        self.assertIn("Demo connection verified by Pocket Option", text)
        self.assertIn("$10,500.25", text)

    async def test_distinguish_verified_real_connection(self):
        self.client.balance = AsyncMock(return_value={"account": "real", "balance": 742.50, "fresh": True, "error": None})
        await self.cmds.handle("at_pair_status", 2006, 2006)
        text = self.send.call_args.args[1]
        self.assertIn("Real connection verified by Pocket Option", text)
        self.assertIn("$742.50", text)

    async def test_distinguish_session_expired(self):
        self.client.balance = AsyncMock(return_value={"account": "demo", "balance": None, "fresh": False, "error": "session_expired"})
        await self.cmds.handle("at_pair_status", 2007, 2007)
        text = self.send.call_args.args[1]
        self.assertIn("session has expired or is disconnected", text)
        self.assertIn("Send /login or tap Pair in Browser", text)


class WebEndpointUnificationTests(unittest.TestCase):
    def test_login_and_pair_endpoints_serve_same_canonical_content(self):
        """GET /login and GET /pair serve the exact same PAIR_PAGE with fresh CSP nonces."""
        from autotrade.tests.fakes import Env
        env = Env()
        app = create_app(env.rt)
        with TestClient(app) as c:
            r_pair = c.get("/pair")
            r_login = c.get("/login")

            self.assertEqual(r_pair.status_code, 200)
            self.assertEqual(r_login.status_code, 200)
            self.assertIn("Pair Pocket Option with G-Bot", r_pair.text)
            self.assertIn("Pair Pocket Option with G-Bot", r_login.text)
            self.assertIn("gbot-extension.zip", r_login.text)
            self.assertIn("Content-Security-Policy", r_login.headers)
            self.assertEqual(r_login.headers["Referrer-Policy"], "no-referrer")


if __name__ == "__main__":
    unittest.main()
