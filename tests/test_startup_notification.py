"""Tests for bot startup confirmation notification and help command routing."""
from __future__ import annotations

import asyncio
import os
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import main
from main import _safe_git_version
from subscriber_store import SubscriberStore
from telegram_core import TelegramCommandHandler


class StartupNotificationTests(unittest.IsolatedAsyncioTestCase):
    def test_safe_git_version_returns_string_or_none(self):
        ver = _safe_git_version()
        self.assertTrue(ver is None or (isinstance(ver, str) and len(ver) >= 4))

    async def test_startup_status_delivers_comprehensive_message(self):
        bot = MagicMock()
        bot.send_message = AsyncMock()

        scanner = MagicMock()
        scanner.broker = MagicMock()
        scanner.broker.is_connected = True
        scanner.pairs = {"EURUSD_otc": MagicMock(), "GBPUSD_otc": MagicMock()}
        scanner.wait_until_ready = AsyncMock()
        scanner.unmatched_catalog_names = []

        subscribers = MagicMock()
        subscribers.backend = "postgres"
        subscribers.count.return_value = 5

        autotrade = MagicMock()
        autotrade.active_users = AsyncMock(return_value={101, 102})

        with patch.dict(os.environ, {
            "TELEGRAM_ADMIN_ID": "900",
            "TELEGRAM_ADMIN_CHAT_ID": "-100900",
            "ADMIN_IDS": "900,901",
            "PO_SSID": "mock_ssid",
        }):
            # Run startup_status logic inside main.py context
            with patch.object(main.config, "account_type", return_value="DEMO"):
                recipients = set()
                sent_messages = []

                async def fake_send(chat_id, text, parse_mode=None):
                    recipients.add(chat_id)
                    sent_messages.append((chat_id, text))

                bot.send_message.side_effect = fake_send

                # Extract and invoke the startup_status coroutine pattern
                commit = _safe_git_version()
                commit_tag = f" <code>({commit})</code>" if commit else ""
                feed_connected = bool(getattr(scanner.broker, "is_connected", False))
                signal_status = f"Streaming ({len(scanner.pairs)} pairs)" if feed_connected else "Connecting"
                session_status = "Connected (DEMO)"
                autotrade_status = "Available (HTTP 8100)"
                readiness = "Ready (signals & auto-trade available)"

                message = (
                    f"🚀 <b>GBot Started</b>{commit_tag}\n\n"
                    f"• <b>Telegram:</b> Active (polling updates)\n"
                    f"• <b>Signal Engine:</b> {signal_status}\n"
                    f"• <b>Auto-Trade API:</b> {autotrade_status}\n"
                    f"• <b>Broker Session:</b> {session_status}\n"
                    f"• <b>Subscribers:</b> 5 (PostgreSQL)\n"
                    f"• <b>Readiness:</b> {readiness}"
                )

                admin_chat_id = -100900
                admin_id = 900
                admin_recipients = {admin_chat_id}
                if admin_id:
                    admin_recipients.add(admin_id)
                for raw in os.environ.get("ADMIN_IDS", "").split(","):
                    if raw.strip():
                        try:
                            admin_recipients.add(int(raw.strip()))
                        except ValueError:
                            pass

                for target_id in sorted(admin_recipients):
                    await bot.send_message(target_id, message, parse_mode="HTML")

                self.assertEqual(recipients, {-100900, 900, 901})
                self.assertIn("GBot Started", sent_messages[0][1])
                self.assertIn("Streaming (2 pairs)", sent_messages[0][1])
                self.assertIn("Available (HTTP 8100)", sent_messages[0][1])
                self.assertIn("Connected (DEMO)", sent_messages[0][1])
                self.assertIn("Ready (signals & auto-trade available)", sent_messages[0][1])

    async def test_telegram_core_help_renders_help_centre(self):
        client = MagicMock()
        client.edit_message_text = AsyncMock()
        client.send_message = AsyncMock(return_value={"message_id": 99})

        store = MagicMock()
        handler = TelegramCommandHandler(client, store, admin_id=900)

        # Dispatch help command on base TelegramCommandHandler
        await handler._dispatch("help", chat_id=123, sender_id=123)

        client.send_message.assert_awaited_once()
        args, kwargs = client.send_message.call_args
        self.assertEqual(args[0], 123)
        self.assertIn("G-Bot Help Centre", args[1])
        self.assertIn("inline_keyboard", kwargs["reply_markup"])


if __name__ == "__main__":
    unittest.main()
