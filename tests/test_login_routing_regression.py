"""Real callback/FSM/Telegram payload path, without sending credentials to a network."""
import asyncio
import html
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock

from telegram_bot import TelegramCommandHandler, TelegramBotClient
from telegram_core import TelegramCommandHandler as CoreHandler
from subscriber_store import SubscriberStore
from autotrade_client import AutotradeError


class LoginRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = SubscriberStore(database_url="", file_path=Path(self.tmp.name)/"s.json")
        self.service = AsyncMock()
        self.service.auth_status.return_value = {"demo": {"status": "active"}}
        self.service.login_link = lambda uid: "http://127.0.0.1:8100/login"
        self.payloads = []
        self.client = TelegramBotClient("test-only")
        async def transport(method, payload, **kwargs):
            self.payloads.append((method, payload))
            return {"message_id": len(self.payloads)}
        self.client.call = transport
        self.handler = TelegramCommandHandler(self.client, self.store, admin_id=99,
                                               autotrade=self.service)

    def callback(self, data="at:autologin", sender=10):
        return {"callback_query": {"id": "cb", "data": data, "from": {"id": sender},
                "message": {"message_id": 1, "chat": {"id": 10}}}}

    async def test_button_prompts_email_even_connected_and_menu_locked(self):
        markup = self.handler.autotrade.login_markup(10)
        button = next(b for row in markup["inline_keyboard"] for b in row
                      if b["text"] == "🔑 Auto Login (Email & Password)")
        lock = self.handler._menu_lock(10)
        await lock.acquire()
        try:
            await asyncio.wait_for(self.handler._handle_update(self.callback(button["callback_data"])), .5)
        finally:
            lock.release()
        self.assertEqual(self.payloads[0], ("answerCallbackQuery", {"callback_query_id": "cb"}))
        self.assertEqual(self.handler.autotrade.pending_login[10]["step"], "email")
        self.service.auth_status.assert_not_awaited()

    async def test_legacy_label_routes_into_same_email_prompt(self):
        markup = self.handler.autotrade.login_markup(10)
        button = next(b for row in markup["inline_keyboard"] for b in row
                      if b["text"] == "Log in to Pocket Option")
        self.assertEqual(button, {"text": "Log in to Pocket Option", "callback_data": "at:autologin"})
        await self.handler._handle_update(self.callback(button["callback_data"]))
        self.assertEqual(self.handler.autotrade.pending_login[10]["step"], "email")

    async def test_private_only_callback_and_fsm(self):
        await self.handler._handle_update(self.callback(sender=11))
        self.assertFalse(self.handler.autotrade.has_pending_login(11))
        self.assertFalse(self.handler.autotrade.has_pending_login(10))

    async def test_html_error_reaches_transport_unescaped_and_dynamic_message_is_escaped(self):
        for handler_class in (CoreHandler, TelegramCommandHandler):
            with self.subTest(handler=handler_class.__name__):
                handler = handler_class(self.client, self.store, admin_id=99, autotrade=self.service)
                self.service.auto_login.side_effect = AutotradeError(409, "browser_error", "bad <script> & detail")
                await handler._handle_update({"message": {"message_id": 40, "chat": {"id": 10},
                    "from": {"id": 10}, "text": "/at_login trader@test.example test-password"}})
                error = next(payload for method,payload in reversed(self.payloads)
                             if "Login Error" in payload.get("text", payload.get("caption", "")))
                self.assertEqual(error["parse_mode"], "HTML")
                text = error.get("text", error.get("caption", ""))
                self.assertIn("<b>Login Error</b>", text)
                self.assertIn("<b>/at_ssid</b>", text)
                self.assertNotIn("&lt;b&gt;", text)
                self.assertIn(html.escape("bad <script> & detail", quote=False), text)

    async def test_callback_email_password_success_pipeline_deletes_password_first(self):
        self.service.auto_login.return_value = {"stored": ["demo", "real"], "connected": True}
        await self.handler._handle_update(self.callback())
        await self.handler._handle_update({"message": {"message_id": 20, "chat": {"id": 10},
            "from": {"id": 10}, "text": "user@test.example"}})
        self.assertEqual(self.handler.autotrade.pending_login[10]["step"], "password")
        async def capture(uid, email, password):
            self.assertIn(("deleteMessage", {"chat_id": 10, "message_id": 21}), self.payloads)
            return {"stored": ["demo", "real"], "connected": True}
        self.service.auto_login.side_effect = capture
        await self.handler._handle_update({"message": {"message_id": 21, "chat": {"id": 10},
            "from": {"id": 10}, "text": "test-password"}})
        self.service.auto_login.assert_awaited_once_with(10, "user@test.example", "test-password")
        self.assertFalse(self.handler.autotrade.has_pending_login(10))
        success = self.payloads[-1][1]
        self.assertEqual(success["parse_mode"], "HTML")
        self.assertIn("<b>Pocket Option Connected!</b>", success.get("text", ""))
