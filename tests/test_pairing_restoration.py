"""Behavioral pairing regressions; no broker accounts or credentials required."""
import unittest
from unittest.mock import AsyncMock, MagicMock

from autotrade_commands import AutotradeCommands, PRIVATE_ONLY


class PairingRestorationTests(unittest.IsolatedAsyncioTestCase):
    def commands(self, link="https://example.org/pair#t=private-test-token"):
        client = MagicMock()
        client.pair_link.return_value = link
        client.balance = AsyncMock()
        send = AsyncMock()
        return AutotradeCommands(client, send), client, send

    async def test_pair_displays_same_selectable_open_and_copy_url(self):
        commands, client, send = self.commands()
        await commands.handle("at_pair", 123, 123)
        text = send.call_args.args[1]
        buttons = [b for row in send.call_args.kwargs["reply_markup"]["inline_keyboard"] for b in row]
        link = client.pair_link.return_value
        self.assertIn(f"<code>{link}</code>", text)
        self.assertEqual(next(b["url"] for b in buttons if "url" in b), link)
        self.assertEqual(next(b["copy_text"]["text"] for b in buttons if "copy_text" in b), link)
        self.assertIn("at:pair_status", [b.get("callback_data") for b in buttons])
        self.assertIn("not verified", text)
        self.assertFalse(client.balance.called)

    async def test_long_link_keeps_selectable_fallback_without_invalid_copy_button(self):
        link = "https://example.org/pair#t=" + "x" * 300
        commands, _, send = self.commands(link)
        await commands.handle("at_pair", 123, 123)
        self.assertIn(link, send.call_args.args[1])
        buttons = [b for row in send.call_args.kwargs["reply_markup"]["inline_keyboard"] for b in row]
        self.assertFalse(any("copy_text" in b for b in buttons))

    async def test_private_commands_reject_group_chat_before_link_generation(self):
        for command in ("at_pair", "at_pair_status", "at_pair_help"):
            commands, client, send = self.commands()
            await commands.handle(command, -100, 123)
            self.assertEqual(send.call_args.args[1], PRIVATE_ONLY)
            client.pair_link.assert_not_called()
            client.balance.assert_not_called()

    async def test_verified_demo_and_real_require_fresh_successful_balance(self):
        for kind in ("demo", "real"):
            commands, client, send = self.commands()
            client.balance.return_value = {"account": kind, "balance": 100.0, "fresh": True}
            await commands.handle("at_pair_status", 123, 123)
            client.balance.assert_awaited_once_with(123, fresh=True)
            self.assertIn(f"{kind.title()} connection verified", send.call_args.args[1])

    async def test_cached_missing_error_and_nonfinite_balances_do_not_verify(self):
        cases = [
            {"balance": 100, "fresh": False}, {"balance": None, "fresh": True},
            {"balance": 100, "fresh": True, "error": "SessionExpired"},
            {"balance": float("nan"), "fresh": True}, {"balance": True, "fresh": True},
        ]
        for data in cases:
            commands, client, send = self.commands()
            client.balance.return_value = data
            await commands.handle("at_pair_status", 123, 123)
            self.assertIn("connection is not verified", send.call_args.args[1])
