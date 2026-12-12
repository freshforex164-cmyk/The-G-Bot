import os
import unittest
from unittest.mock import AsyncMock, MagicMock

from autotrade_client import AutotradeClient, is_loopback_url
from autotrade_commands import AutotradeCommands


class PairingUrlAndConnectionTests(unittest.IsolatedAsyncioTestCase):
    def test_loopback_detection(self):
        self.assertTrue(is_loopback_url(None))
        self.assertTrue(is_loopback_url(""))
        self.assertTrue(is_loopback_url("http://127.0.0.1:8100"))
        self.assertTrue(is_loopback_url("http://localhost:8100"))
        self.assertTrue(is_loopback_url("http://0.0.0.0:8100"))
        self.assertTrue(is_loopback_url("http://[::1]:8100"))
        self.assertTrue(is_loopback_url("http://127.0.1.1:8100"))
        self.assertFalse(is_loopback_url("http://129.151.10.20:8100"))
        self.assertFalse(is_loopback_url("https://bot.example.com"))
        self.assertFalse(is_loopback_url("https://my-tunnel.trycloudflare.com"))

    def test_autotrade_client_pair_link_loopback_safety(self):
        secret = "x" * 32
        # Case A: Public URL configured externally
        client_public = AutotradeClient("http://127.0.0.1:8100", secret, public_url="https://bot.example.com")
        self.assertIsNotNone(client_public.public_url)
        pair = client_public.pair_link(12345)
        self.assertIsNotNone(pair)
        self.assertTrue(pair.startswith("https://bot.example.com/pair#t="))

        # Case B: No public URL or loopback public URL provided
        client_loopback = AutotradeClient("http://127.0.0.1:8100", secret, public_url="http://127.0.0.1:8100")
        self.assertIsNone(client_loopback.public_url)
        self.assertIsNone(client_loopback.pair_link(12345))

        client_none = AutotradeClient("http://127.0.0.1:8100", secret, public_url=None)
        self.assertIsNone(client_none.public_url)
        self.assertIsNone(client_none.pair_link(12345))

    def test_login_markup_routes_to_pair_help_when_public_url_unset(self):
        secret = "x" * 32
        # Without public URL -> callback button to prevent ERR_CONNECTION_REFUSED on mobile
        client_no_public = AutotradeClient("http://127.0.0.1:8100", secret, public_url=None)
        cmds = AutotradeCommands(client_no_public, AsyncMock())
        markup = cmds.login_markup(12345)
        buttons = [b for row in markup["inline_keyboard"] for b in row]
        pair_btn = next((b for b in buttons if "Pair in Browser" in b.get("text", "")), None)
        self.assertIsNotNone(pair_btn)
        self.assertEqual(pair_btn.get("callback_data"), "at:pair_help")
        self.assertNotIn("url", pair_btn)

        # With public URL -> direct URL button
        client_public = AutotradeClient("http://127.0.0.1:8100", secret, public_url="https://bot.example.com")
        cmds_public = AutotradeCommands(client_public, AsyncMock())
        markup_public = cmds_public.login_markup(12345)
        buttons_public = [b for row in markup_public["inline_keyboard"] for b in row]
        pair_btn_public = next((b for b in buttons_public if "Pair in Browser" in b.get("text", "")), None)
        self.assertIsNotNone(pair_btn_public)
        self.assertTrue(pair_btn_public.get("url", "").startswith("https://bot.example.com/pair#t="))

    async def test_pair_help_command_renders_clear_explanation(self):
        send_mock = AsyncMock()
        secret = "x" * 32
        client = AutotradeClient("http://127.0.0.1:8100", secret, public_url=None)
        cmds = AutotradeCommands(client, send_mock)
        await cmds.handle("at_pair_help", 12345, 12345)
        self.assertTrue(send_mock.called)
        sent_text = send_mock.call_args[0][1]
        self.assertIn("Browser Pairing Setup", sent_text)
        self.assertIn("AUTOTRADE_PUBLIC_URL", sent_text)
        self.assertIn("Connect with SSID", sent_text)


    def test_unreachable_trycloudflare_tunnel_falls_back_to_pair_help(self):
        secret = "x" * 32
        # Mock DNS checker reporting unresolvable tunnel
        def mock_dns_checker(url: str):
            if "dead-tunnel.trycloudflare.com" in url:
                return False, "NXDOMAIN: host not found"
            return True, "DNS OK"

        client = AutotradeClient(
            "http://127.0.0.1:8100",
            secret,
            public_url="https://dead-tunnel.trycloudflare.com",
            dns_checker=mock_dns_checker,
        )
        self.assertIsNone(client.pair_link(12345))

        cmds = AutotradeCommands(client, AsyncMock())
        markup = cmds.login_markup(12345)
        buttons = [b for row in markup["inline_keyboard"] for b in row]
        pair_btn = next((b for b in buttons if "Pair in Browser" in b.get("text", "")), None)
        self.assertIsNotNone(pair_btn)
        self.assertEqual(pair_btn.get("callback_data"), "at:pair_help")
        self.assertNotIn("url", pair_btn)

    async def test_pair_help_diagnostic_for_dead_tunnel(self):
        send_mock = AsyncMock()
        secret = "x" * 32
        client = AutotradeClient(
            "http://127.0.0.1:8100",
            secret,
            public_url="https://dead-tunnel.trycloudflare.com",
            dns_checker=lambda u: (False, "NXDOMAIN"),
        )
        cmds = AutotradeCommands(client, send_mock)
        await cmds.handle("at_pair_help", 12345, 12345)
        self.assertTrue(send_mock.called)
        sent_text = send_mock.call_args[0][1]
        self.assertIn("Tunnel Reachability Notice", sent_text)
        self.assertIn("dead-tunnel.trycloudflare.com", sent_text)
        self.assertIn("NXDOMAIN", sent_text)
        self.assertIn("Connect with SSID", sent_text)


if __name__ == "__main__":
    unittest.main()
