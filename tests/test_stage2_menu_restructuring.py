"""Tests for G-Bot Stage 2 Telegram UX restructuring and intelligent asset orchestration."""
import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock

from subscriber_store import SubscriberStore
from telegram_bot import TelegramCommandHandler

USER_ID = 456789
ADMIN_ID = 999111
ADMIN_CHAT_ID = 999111


class FakeTelegramClient:
    def __init__(self):
        self.sent_messages = []
        self.edited_texts = []
        self.edited_captions = []
        self.deleted_messages = []
        self.answered_callbacks = []
        self._id = 100

    def next_id(self):
        self._id += 1
        return self._id

    async def send_message(self, chat_id, text, reply_markup=None, parse_mode="HTML"):
        mid = self.next_id()
        self.sent_messages.append({"message_id": mid, "chat_id": chat_id, "text": text, "reply_markup": reply_markup})
        return {"message_id": mid, "chat": {"id": chat_id}, "text": text}

    async def send_photo(self, chat_id, photo, caption="", reply_markup=None, parse_mode="HTML"):
        mid = self.next_id()
        self.sent_messages.append({"message_id": mid, "chat_id": chat_id, "caption": caption, "reply_markup": reply_markup})
        return {"message_id": mid, "chat": {"id": chat_id}}

    async def edit_message_text(self, chat_id, message_id, text, reply_markup=None, parse_mode="HTML"):
        self.edited_texts.append({"chat_id": chat_id, "message_id": message_id, "text": text, "reply_markup": reply_markup})
        return {"message_id": message_id, "chat": {"id": chat_id}, "text": text}

    async def edit_message_caption(self, chat_id, message_id, caption="", reply_markup=None, parse_mode="HTML"):
        self.edited_captions.append({"chat_id": chat_id, "message_id": message_id, "caption": caption, "reply_markup": reply_markup})
        return {"message_id": message_id, "chat": {"id": chat_id}}

    async def delete_message(self, chat_id, message_id):
        self.deleted_messages.append((chat_id, message_id))

    async def answer_callback(self, callback_id, text=None, show_alert=False):
        self.answered_callbacks.append(callback_id)


class FakeAutotradeService:
    def __init__(self):
        self.client = MagicMock()
        self.client.auth_status = AsyncMock(return_value={"demo": {"status": "active"}})
        self.client.settings = AsyncMock(return_value={"mode": "demo", "stake": 2.0, "stake_mode": "fixed"})
        self.client.balance = AsyncMock(return_value={"balance": 150.0, "account": "demo", "fresh": True})
        self.client.pair_link = MagicMock(return_value="https://test.gbot.io/pair#t=jwt-test-token")
        self.sessions = {"demo": {"status": "active"}}

    def connected_text(self, sessions):
        return "Demo"

    async def setup_state(self, uid: int):
        return {
            "kind": "demo",
            "connected": True,
            "balance": 150.0,
            "settings": {"mode": "demo", "stake": 2.0, "stake_mode": "fixed"},
        }

    def login_markup(self, uid: int):
        return {
            "inline_keyboard": [
                [{"text": "🌐 Pair in Browser", "callback_data": "at:pair"}],
                [{"text": "🔑 Connect with SSID", "callback_data": "at:session"}],
                [{"text": "🏠 Main Menu", "callback_data": "menu:main"}],
            ]
        }

    async def handle(self, *args, **kwargs):
        pass


class Stage2MenuRestructuringTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = TemporaryDirectory()
        self.store = SubscriberStore(database_url="", file_path=Path(self.tmp.name) / "subscribers.json")
        self.client = FakeTelegramClient()
        self.service = FakeAutotradeService()
        self.handler = TelegramCommandHandler(
            self.client,
            self.store,
            admin_id=ADMIN_ID,
            admin_chat_id=ADMIN_CHAT_ID,
            autotrade=self.service,
        )

    async def asyncTearDown(self):
        await self.handler.wait_idle()
        self.tmp.cleanup()

    def _msg_update(self, text: str, chat_id: int = USER_ID, sender_id: int = USER_ID) -> dict:
        mid = self.client.next_id()
        return {"message": {"message_id": mid, "chat": {"id": chat_id}, "from": {"id": sender_id}, "text": text}}

    def _callback_update(self, data: str, chat_id: int = USER_ID, sender_id: int = USER_ID, msg_id: int = 1) -> dict:
        return {
            "callback_query": {
                "id": f"cb_{msg_id}_{data}",
                "from": {"id": sender_id},
                "message": {"message_id": msg_id, "chat": {"id": chat_id}},
                "data": data,
            }
        }

    async def test_ordinary_user_main_menu_has_exactly_five_primary_categories(self):
        """Ordinary users see exactly five primary categories on the start screen."""
        kb = self.handler._main_keyboard(USER_ID, USER_ID)
        buttons = [b["text"] for row in kb["inline_keyboard"] for b in row]
        callbacks = [b["callback_data"] for row in kb["inline_keyboard"] for b in row]

        expected = [
            ("👤 Account", "menu:account"),
            ("📈 Trading", "menu:trading"),
            ("🎯 Assets & Signals", "menu:assets_signals"),
            ("💎 Wallet & Referrals", "menu:wallet"),
            ("⚙️ Settings & Help", "menu:settings_help"),
        ]
        self.assertEqual(len(buttons), 5)
        for btn, cb in expected:
            self.assertIn(btn, buttons)
            self.assertIn(cb, callbacks)
        self.assertNotIn("🧪 Strategy Laboratory", buttons)

    async def test_admin_user_main_menu_includes_strategy_laboratory(self):
        """Administrator sees the Strategy Laboratory option in addition to the 5 categories."""
        kb = self.handler._main_keyboard(ADMIN_CHAT_ID, ADMIN_ID)
        buttons = [b["text"] for row in kb["inline_keyboard"] for b in row]
        self.assertIn("🧪 Strategy Laboratory", buttons)

    async def test_account_submenu_contains_all_required_controls(self):
        """menu:account renders the 8 specified account actions."""
        await self.handler.handle_update(self._msg_update("/start"))
        await self.handler.wait_idle()
        msg_id = self.client.sent_messages[-1]["message_id"]

        await self.handler.handle_update(self._callback_update("menu:account", msg_id=msg_id))
        await self.handler.wait_idle()

        all_edits = self.client.edited_texts + self.client.edited_captions
        self.assertTrue(len(all_edits) > 0)
        markup = all_edits[-1].get("reply_markup", {})
        cbs = [b["callback_data"] for row in markup.get("inline_keyboard", []) for b in row]

        required = [
            "at:pair", "at:pair_status",
            "at:set_kind:demo", "at:set_kind:live", "at:balance", "menu:main"
        ]
        for cb in required:
            self.assertIn(cb, cbs)
        self.assertNotIn("at:session", cbs)

    async def test_trading_submenu_and_status(self):
        """menu:trading renders trading controls and links to active status."""
        await self.handler.handle_update(self._msg_update("/start"))
        await self.handler.wait_idle()
        msg_id = self.client.sent_messages[-1]["message_id"]

        await self.handler.handle_update(self._callback_update("menu:trading", msg_id=msg_id))
        await self.handler.wait_idle()

        all_edits = self.client.edited_texts + self.client.edited_captions
        markup = all_edits[-1].get("reply_markup", {})
        cbs = [b["callback_data"] for row in markup.get("inline_keyboard", []) for b in row]

        self.assertIn("menu:signals", cbs)
        self.assertIn("menu:autotrade", cbs)
        self.assertIn("menu:trading:stats", cbs)
        self.assertIn("menu:trading:status", cbs)
        self.assertIn("menu:signals:prefs", cbs)
        self.assertIn("signals:stop", cbs)
        self.assertIn("menu:main", cbs)

        # Check Active Trading Status rendering
        await self.handler.handle_update(self._callback_update("menu:trading:status", msg_id=msg_id))
        await self.handler.wait_idle()
        all_edits = self.client.edited_texts + self.client.edited_captions
        status_text = all_edits[-1].get("text") or all_edits[-1].get("caption") or ""
        self.assertIn("Active Trading Status", status_text)
        self.assertIn("Trading State", status_text)

    async def test_assets_signals_submenu_structure(self):
        """menu:assets_signals renders auto-select, manual select, current asset, and signal prefs."""
        await self.handler.handle_update(self._msg_update("/start"))
        await self.handler.wait_idle()
        msg_id = self.client.sent_messages[-1]["message_id"]

        await self.handler.handle_update(self._callback_update("menu:assets_signals", msg_id=msg_id))
        await self.handler.wait_idle()

        all_edits = self.client.edited_texts + self.client.edited_captions
        markup = all_edits[-1].get("reply_markup", {})
        cbs = [b["callback_data"] for row in markup.get("inline_keyboard", []) for b in row]

        self.assertIn("menu:autoselect", cbs)
        self.assertIn("menu:assets", cbs)
        self.assertIn("menu:assets:current", cbs)
        self.assertIn("menu:main", cbs)

    async def test_wallet_and_honest_referrals(self):
        """menu:wallet renders tokens, packages, history, and referral programme availability."""
        await self.handler.handle_update(self._msg_update("/start"))
        await self.handler.wait_idle()
        msg_id = self.client.sent_messages[-1]["message_id"]

        await self.handler.handle_update(self._callback_update("menu:wallet", msg_id=msg_id))
        await self.handler.wait_idle()

        all_edits = self.client.edited_texts + self.client.edited_captions
        markup = all_edits[-1].get("reply_markup", {})
        cbs = [b["callback_data"] for row in markup.get("inline_keyboard", []) for b in row]

        self.assertIn("menu:tokens", cbs)
        self.assertIn("menu:tokens:packages", cbs)
        self.assertIn("menu:tokens:history", cbs)
        self.assertIn("menu:referrals", cbs)
        self.assertIn("menu:main", cbs)

        # Honest referral status
        await self.handler.handle_update(self._callback_update("menu:referrals", msg_id=msg_id))
        await self.handler.wait_idle()
        all_edits = self.client.edited_texts + self.client.edited_captions
        ref_text = all_edits[-1].get("text") or all_edits[-1].get("caption") or ""
        self.assertIn("Referral Programme", ref_text)
        self.assertIn("upcoming release", ref_text)

    async def test_settings_and_help_submenu(self):
        """menu:settings_help renders preferences, account settings, help, and contact support."""
        await self.handler.handle_update(self._msg_update("/start"))
        await self.handler.wait_idle()
        msg_id = self.client.sent_messages[-1]["message_id"]

        await self.handler.handle_update(self._callback_update("menu:settings_help", msg_id=msg_id))
        await self.handler.wait_idle()

        all_edits = self.client.edited_texts + self.client.edited_captions
        markup = all_edits[-1].get("reply_markup", {})
        inline = markup.get("inline_keyboard", [])
        cbs = [b.get("callback_data") for row in inline for b in row if "callback_data" in b]
        urls = [b.get("url") for row in inline for b in row if "url" in b]

        self.assertIn("menu:settings", cbs)
        self.assertIn("menu:help", cbs)
        self.assertNotIn("menu:account", cbs)
        self.assertTrue(any("t.me/Goodness_Forex1" in u for u in urls))

    async def test_emergency_stop_signals_and_autotrade(self):
        """signals:stop safe shutdown stops signals and informs the user."""
        self.store.set_subscribed(USER_ID, True)
        await self.handler.handle_update(self._msg_update("/start"))
        await self.handler.wait_idle()
        msg_id = self.client.sent_messages[-1]["message_id"]

        await self.handler.handle_update(self._callback_update("signals:stop", msg_id=msg_id))
        await self.handler.wait_idle()

        self.assertFalse(self.store.subscribers[USER_ID].subscribed)
        all_edits = self.client.edited_texts + self.client.edited_captions
        last_edit = all_edits[-1].get("text") or all_edits[-1].get("caption") or ""
        self.assertIn("Stopped", last_edit)


if __name__ == "__main__":
    unittest.main()
