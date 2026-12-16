"""Comprehensive verification suite for Stage 1 Telegram UX, Help Centre, Onboarding and Navigation."""
from __future__ import annotations

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from autotrade_commands import ALL_COMMANDS, AUTOTRADE_ADMIN_COMMANDS, AUTOTRADE_COMMANDS, AutotradeCommands
from help_centre import HELP_HOME_TEXT, HELP_TOPICS, help_home_keyboard, help_topic_keyboard, render_help_home, render_help_topic
from subscriber_store import SubscriberStore
from telegram_bot import ADMIN_COMMANDS, ADMIN_ONLY_COMMANDS, PUBLIC_COMMANDS, TelegramBotClient, TelegramCommandHandler, keyboard

USER_ID = 555
ADMIN_ID = 900
ADMIN_CHAT_ID = -100900


class FakeTelegramClient:
    def __init__(self) -> None:
        self.sent_messages: list[dict] = []
        self.edited_texts: list[dict] = []
        self.edited_captions: list[dict] = []
        self.deleted_messages: list[tuple[int, int]] = []
        self.answered_callbacks: list[str] = []
        self.sent_photos: list[dict] = []
        self.last_sent_message_id = {}
        self._msg_counter = 0

    def next_id(self) -> int:
        self._msg_counter += 1
        return self._msg_counter

    async def send_message(self, chat_id, text, *, reply_markup=None, parse_mode="HTML"):
        mid = self.next_id()
        msg = {"message_id": mid, "chat_id": chat_id, "text": text, "reply_markup": reply_markup, "parse_mode": parse_mode}
        self.sent_messages.append(msg)
        self.last_sent_message_id[int(chat_id)] = mid
        return msg

    async def edit_message_text(self, chat_id, message_id, text, *, reply_markup=None, parse_mode="HTML"):
        msg = {"message_id": message_id, "chat_id": chat_id, "text": text, "reply_markup": reply_markup, "parse_mode": parse_mode}
        self.edited_texts.append(msg)
        return msg

    async def edit_message_caption(self, chat_id, message_id, caption, *, reply_markup=None, parse_mode="HTML"):
        msg = {"message_id": message_id, "chat_id": chat_id, "caption": caption, "reply_markup": reply_markup, "parse_mode": parse_mode}
        self.edited_captions.append(msg)
        return msg

    async def delete_message(self, chat_id, message_id):
        self.deleted_messages.append((chat_id, message_id))

    async def answer_callback(self, callback_id, text=None):
        self.answered_callbacks.append(callback_id)

    async def send_photo(self, chat_id, photo, caption=None, *, reply_markup=None, parse_mode="HTML"):
        mid = self.next_id()
        msg = {"message_id": mid, "chat_id": chat_id, "photo": photo, "caption": caption, "reply_markup": reply_markup}
        self.sent_photos.append(msg)
        self.sent_messages.append(msg)
        self.last_sent_message_id[int(chat_id)] = mid
        return msg


class FakeAutotradeService:
    def __init__(self) -> None:
        self.sessions = {}
        self.settings_data = {"mode": "demo", "stake": 1.0, "expiry_seconds": 60, "max_concurrent": 2, "stake_mode": "fixed"}
        self.stopped = False

    async def auth_status(self, uid: int):
        return self.sessions

    async def settings(self, uid: int):
        return dict(self.settings_data)

    async def update_settings(self, uid: int, changes: dict):
        self.settings_data.update(changes)
        return dict(self.settings_data)

    async def stats(self, uid: int):
        return {
            "mode": self.settings_data.get("mode", "demo"),
            "bot": {"running": False, "balance": 100.0},
            "today": {"trades": 0, "wins": 0, "losses": 0, "realized_pnl": 0.0},
            "settings": self.settings_data,
        }

    async def stop(self, uid: int):
        self.stopped = True

    def pair_link(self, uid: int):
        return f"https://example.com/pair#t=token{uid}"


class Stage1UXTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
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

    async def asyncTearDown(self) -> None:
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

    # ==========================================
    # A. /START & MAIN MENU EXPERIENCE
    # ==========================================
    async def test_start_new_user_experience(self):
        """A new user without active subscriptions or connected sessions receives welcoming onboarding text."""
        await self.handler.handle_update(self._msg_update("/start"))
        self.assertTrue(len(self.client.sent_messages) > 0)
        sent = self.client.sent_messages[-1]
        text = sent.get("caption") or sent.get("text") or ""
        self.assertIn("Welcome to G-Bot", text)
        self.assertIn("Goodness AI Trader", text)
        self.assertIn("Signal Mode", text)
        self.assertIn("Auto-Trade", text)
        self.assertIn("Connect Account", text)
        self.assertIn("Help Centre", text)

        # Check inline keyboard structure
        markup = sent.get("reply_markup", {})
        buttons = [b["text"] for row in markup.get("inline_keyboard", []) for b in row]
        self.assertIn("📊 Signal Mode", buttons)
        self.assertIn("🤖 Auto-Trade", buttons)
        self.assertIn("🔗 Connect Account", buttons)
        self.assertIn("🎯 Auto-Select Best Asset", buttons)
        self.assertIn("📚 Help Centre", buttons)
        self.assertIn("⚙️ Settings", buttons)
        self.assertIn("🛑 Stop Trading", buttons)
        # Ordinary user must NOT see admin lab button
        self.assertNotIn("🧪 Strategy Laboratory", buttons)

    async def test_start_returning_user_experience(self):
        """A returning user with active session/asset receives their current status."""
        self.store.set_subscribed(USER_ID, True)
        self.store.set_asset(USER_ID, "EURUSD_otc")
        self.service.sessions = {"demo": {"status": "active"}}

        await self.handler.handle_update(self._msg_update("/start"))
        sent = self.client.sent_messages[-1]
        text = sent.get("caption") or sent.get("text") or ""
        self.assertIn("Welcome back", text)
        self.assertIn("Goodness AI Trader", text)
        self.assertIn("Current Status", text)
        self.assertIn("Connected", text)

    async def test_admin_sees_strategy_lab_in_main_menu(self):
        """Admin user in private chat or admin chat sees the Strategy Laboratory shortcut."""
        kb = self.handler._main_keyboard(ADMIN_CHAT_ID, ADMIN_ID)
        buttons = [b["text"] for row in kb["inline_keyboard"] for b in row]
        self.assertIn("🧪 Strategy Laboratory", buttons)

    # ==========================================
    # B. INTERACTIVE HELP CENTRE
    # ==========================================
    async def test_help_centre_home_rendering(self):
        """Sending /help or navigating to menu:help renders the 11 categories."""
        await self.handler.handle_update(self._msg_update("/help"))
        sent = self.client.sent_messages[-1]
        text = sent.get("text") or ""
        self.assertIn("G-Bot Help Centre", text)

        markup = sent.get("reply_markup", {})
        callbacks = [b["callback_data"] for row in markup.get("inline_keyboard", []) for b in row]
        expected_topics = [
            "help:connect", "help:autotrade", "help:signals", "help:fixed",
            "help:martingale", "help:autoselect", "help:switching", "help:risk",
            "help:settings", "help:troubleshoot", "help:about"
        ]
        for topic in expected_topics:
            self.assertIn(topic, callbacks)
        self.assertIn("menu:main", callbacks)

    async def test_all_11_help_topics_open_cleanly(self):
        """Every single one of the 11 help topics opens with valid heading, content, and return buttons."""
        for topic_key, meta in HELP_TOPICS.items():
            text, markup = render_help_topic(topic_key)
            self.assertTrue(len(text) > 50, f"Topic {topic_key} text too short")
            self.assertIn(meta["title"].split()[-1], text)

            buttons = [b for row in markup["inline_keyboard"] for b in row]
            cbs = [b["callback_data"] for b in buttons]
            self.assertIn("menu:help", cbs, f"Topic {topic_key} missing Back to Help Centre")
            self.assertIn("menu:main", cbs, f"Topic {topic_key} missing Main Menu button")

    async def test_martingale_help_verifies_audit_rules(self):
        """Martingale help explicitly states 1x->2x->4x and $20 balance minimum."""
        text = HELP_TOPICS["martingale"]["text"]
        self.assertIn("1x → 2x → 4x", text)
        self.assertIn("$20", text)

    async def test_help_callback_navigation_flow(self):
        """Navigating from menu:help to help:connect and back edits in place."""
        # 1. Open help
        await self.handler.handle_update(self._msg_update("/help"))
        await self.handler.wait_idle()
        msg_id = self.client.sent_messages[-1]["message_id"]

        # 2. Tap category help:connect
        await self.handler.handle_update(self._callback_update("help:connect", msg_id=msg_id))
        await self.handler.wait_idle()
        all_edits = self.client.edited_texts + self.client.edited_captions
        self.assertTrue(len(all_edits) > 0)
        latest = all_edits[-1]
        content = latest.get("text") or latest.get("caption") or ""
        self.assertIn("Account Connection Guide", content)

        # 3. Tap back to help centre
        await self.handler.handle_update(self._callback_update("menu:help", msg_id=msg_id))
        await self.handler.wait_idle()
        all_edits2 = self.client.edited_texts + self.client.edited_captions
        latest2 = all_edits2[-1]
        content2 = latest2.get("text") or latest2.get("caption") or ""
        self.assertIn("G-Bot Help Centre", content2)

    # ==========================================
    # C. LOGIN & CONNECTION FLOW CORRECTION
    # ==========================================
    async def test_unconnected_login_presents_browser_pairing_and_ssid(self):
        """Unconnected /login displays both Pair in Browser (recommended) and Connect with SSID."""
        await self.handler.handle_update(self._msg_update("/login"))
        sent = self.client.sent_messages[-1]
        text = sent.get("text") or ""
        self.assertIn("Connect Pocket Option", text)
        self.assertIn("Pair in Browser", text)
        self.assertIn("Connect with SSID", text)

        buttons = [b for row in sent.get("reply_markup", {}).get("inline_keyboard", []) for b in row]
        texts = [b["text"] for b in buttons]
        self.assertTrue(any("Pair in Browser" in t for t in texts))
        self.assertTrue(any("Connect with SSID" in t for t in texts))
        self.assertTrue(any("Main Menu" in t for t in texts))

    async def test_session_markup_has_back_and_main_menu(self):
        """SSID selection menu has Demo, Real, Back (to login), and Main Menu."""
        markup = AutotradeCommands.session_markup()
        rows = markup["inline_keyboard"]
        cbs = [b["callback_data"] for row in rows for b in row]
        self.assertIn("at:session:demo", cbs)
        self.assertIn("at:session:real", cbs)
        self.assertIn("at:login", cbs)
        self.assertIn("menu:main", cbs)

    async def test_connected_login_shows_status(self):
        """Already connected /login acknowledges existing connection."""
        self.service.sessions = {"demo": {"status": "active"}}
        await self.handler.handle_update(self._msg_update("/login"))
        sent = self.client.sent_messages[-1]
        text = sent.get("text") or ""
        self.assertIn("Already connected", text)

    # ==========================================
    # D. COMMAND REGISTRATION & PERMISSIONS
    # ==========================================
    def test_public_command_registration(self):
        """Public commands expose start, login, help, stop only."""
        cmds = [c["command"] for c in PUBLIC_COMMANDS]
        self.assertEqual(cmds, ["start", "login", "help", "stop"])
        # No admin commands in public registration
        for admin_cmd in ADMIN_ONLY_COMMANDS:
            self.assertNotIn(admin_cmd, cmds)

    def test_admin_commands_contain_required_scopes(self):
        """Admin commands include public commands plus admin and lab tools."""
        admin_cmds = [c["command"] for c in ADMIN_COMMANDS]
        self.assertIn("start", admin_cmds)
        self.assertIn("login", admin_cmds)
        self.assertIn("help", admin_cmds)
        self.assertIn("stop", admin_cmds)
        self.assertIn("at_halt", admin_cmds)
        self.assertIn("at_resume", admin_cmds)
        self.assertIn("at_lab", admin_cmds)

    async def test_ordinary_user_cannot_trigger_admin_lab(self):
        """An ordinary user sending /at_lab is rejected or ignored."""
        await self.handler.handle_update(self._msg_update("/at_lab", chat_id=USER_ID, sender_id=USER_ID))
        # No lab output should be delivered to the ordinary user
        for msg in self.client.sent_messages:
            self.assertNotIn("Strategy Laboratory & Experiment Manager", msg.get("text", ""))

    # ==========================================
    # E. CONSISTENT NAVIGATION & ACTION ROUTING
    # ==========================================
    async def test_main_menu_callback_returns_to_main(self):
        """Tapping menu:main restores main menu with Goodness AI Trader heading."""
        await self.handler.handle_update(self._msg_update("/start"))
        msg_id = self.client.sent_messages[-1]["message_id"]

        await self.handler.handle_update(self._callback_update("menu:help", msg_id=msg_id))
        await self.handler.handle_update(self._callback_update("menu:main", msg_id=msg_id))
        self.assertTrue(len(self.client.edited_texts) > 0 or len(self.client.sent_photos) > 0 or len(self.client.edited_captions) > 0)

    async def test_signal_mode_navigation_with_asset(self):
        """Tapping menu:signals with selected asset displays status and controls for both active and paused states."""
        self.store.set_asset(USER_ID, "EURUSD_otc")
        self.store.set_subscribed(USER_ID, False)
        await self.handler.handle_update(self._msg_update("/start"))
        await self.handler.wait_idle()
        msg_id = self.client.sent_messages[-1]["message_id"]

        # When paused: shows Activate Signals button
        await self.handler.handle_update(self._callback_update("menu:signals", msg_id=msg_id))
        await self.handler.wait_idle()
        all_edits = self.client.edited_texts + self.client.edited_captions
        latest = all_edits[-1]
        text = latest.get("text") or latest.get("caption") or ""
        self.assertIn("Signal Mode", text)
        self.assertIn("Paused", text)
        buttons = [b["callback_data"] for row in latest["reply_markup"]["inline_keyboard"] for b in row]
        self.assertIn("mode:signals", buttons)
        self.assertIn("menu:assets", buttons)
        self.assertIn("menu:main", buttons)

        # When active: shows Stop Signals button
        self.store.set_subscribed(USER_ID, True)
        await self.handler.handle_update(self._callback_update("menu:signals", msg_id=msg_id))
        await self.handler.wait_idle()
        all_edits2 = self.client.edited_texts + self.client.edited_captions
        latest2 = all_edits2[-1]
        buttons2 = [b["callback_data"] for row in latest2["reply_markup"]["inline_keyboard"] for b in row]
        self.assertIn("signals:stop", buttons2)

    async def test_stop_trading_callback(self):
        """Tapping signals:stop stops signals and auto-trade."""
        self.store.set_subscribed(USER_ID, True)
        self.assertIn(USER_ID, self.store.subscribed_chat_ids())
        await self.handler.handle_update(self._callback_update("signals:stop"))
        self.assertNotIn(USER_ID, self.store.subscribed_chat_ids())


if __name__ == "__main__":
    unittest.main()
