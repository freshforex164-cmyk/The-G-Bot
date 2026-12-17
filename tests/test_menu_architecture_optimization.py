"""Comprehensive test suite for Phase 6 — Telegram Bot Menu Architecture Optimization."""
import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock

from subscriber_store import SubscriberStore
from telegram_bot import TelegramCommandHandler

USER_ID = 555001
ADMIN_ID = 888001
ADMIN_CHAT_ID = 888001


class FakeTelegramClient:
    def __init__(self):
        self.sent_messages = []
        self.edited_texts = []
        self.edited_captions = []
        self.deleted_messages = []
        self.answered_callbacks = []
        self._id = 200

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
        self.client.auth_status = AsyncMock(return_value={"demo": {"status": "active"}, "real": {"status": "active"}})
        self.client.settings = AsyncMock(return_value={"mode": "demo", "stake": 2.5, "stake_mode": "fixed"})
        self.client.update_settings = AsyncMock(return_value={"mode": "demo", "stake": 2.5, "stake_mode": "fixed"})
        self.client.balance = AsyncMock(return_value={"balance": 250.0, "account": "demo", "fresh": True})
        self.client.pair_link = MagicMock(return_value="https://test.gbot.io/pair#t=jwt-auth-test")
        self.client.stats = AsyncMock(return_value={
            "today": {"trades": 12, "wins": 9, "losses": 3, "pnl": 45.5, "win_streak": 4},
            "settings": {"mode": "demo", "stake": 2.5, "stake_mode": "martingale"},
            "bot": {"running": True, "execution_connected": True, "market_data_connected": True}
        })
        self.sessions = {"demo": {"status": "active"}}

    def connected_text(self, sessions):
        return "Demo"

    async def setup_state(self, uid: int):
        return {
            "kind": "demo",
            "connected": True,
            "balance": 250.0,
            "worker_running": True,
            "order_execution_connected": True,
            "market_data_connected": True,
            "settings": {"mode": "demo", "stake": 2.5, "stake_mode": "martingale"},
            "last_execution_attempt": "2026-12-17 08:30 UTC",
            "last_broker_response": "Order placed successfully",
        }

    def login_markup(self, uid: int, is_admin: bool = False):
        rows = [
            [{"text": "🌐 Pair in Browser", "callback_data": "at:pair"}],
            [{"text": "🏠 Main Menu", "callback_data": "menu:main"}]
        ]
        if is_admin:
            rows.insert(1, [{"text": "🔑 Connect with SSID", "callback_data": "at:session"}])
        return {"inline_keyboard": rows}

    async def set_stake(self, uid: int, val: float):
        return {"stake": val}, ""

    async def handle(self, *args, **kwargs):
        pass


class MenuArchitectureOptimizationTests(unittest.IsolatedAsyncioTestCase):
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
                "id": f"cb_{msg_id}_{data.replace(':', '_')}",
                "from": {"id": sender_id},
                "message": {"message_id": msg_id, "chat": {"id": chat_id}},
                "data": data,
            }
        }

    async def _get_last_markup_and_text(self, chat_id: int = USER_ID):
        all_edits = [m for m in (self.client.edited_texts + self.client.edited_captions) if m.get("chat_id") == chat_id]
        if all_edits:
            last = all_edits[-1]
            return last.get("reply_markup", {}), last.get("text") or last.get("caption") or ""
        sent = [m for m in self.client.sent_messages if m.get("chat_id") == chat_id]
        if sent:
            last = sent[-1]
            return last.get("reply_markup", {}), last.get("text") or last.get("caption") or ""
        return {}, ""

    # -------------------------------------------------------------
    # PHASE 2 — MAIN MENU & SUBMENUS
    # -------------------------------------------------------------
    async def test_main_menu_five_categories_for_user_and_admin_lab_for_admin(self):
        """Standard user sees exactly 5 categories; administrator sees Strategy Laboratory entry."""
        user_kb = self.handler._main_keyboard(USER_ID, USER_ID)
        user_cbs = [b["callback_data"] for row in user_kb["inline_keyboard"] for b in row]
        user_texts = [b["text"] for row in user_kb["inline_keyboard"] for b in row]

        self.assertEqual(len(user_texts), 5)
        self.assertIn("menu:account", user_cbs)
        self.assertIn("menu:trading", user_cbs)
        self.assertIn("menu:assets_signals", user_cbs)
        self.assertIn("menu:wallet", user_cbs)
        self.assertIn("menu:settings_help", user_cbs)
        self.assertNotIn("admin:menu", user_cbs)
        self.assertNotIn("lab:menu", user_cbs)

        admin_kb = self.handler._main_keyboard(ADMIN_CHAT_ID, ADMIN_ID)
        admin_cbs = [b["callback_data"] for row in admin_kb["inline_keyboard"] for b in row]
        self.assertIn("admin:menu", admin_cbs)

    async def test_account_submenu_no_ssid_for_ordinary_user(self):
        """menu:account renders the 5 required actions and does NOT expose Connect with SSID."""
        await self.handler.handle_update(self._msg_update("/start"))
        await self.handler.wait_idle()
        msg_id = self.client.sent_messages[-1]["message_id"]

        await self.handler.handle_update(self._callback_update("menu:account", msg_id=msg_id))
        await self.handler.wait_idle()

        markup, text = await self._get_last_markup_and_text()
        cbs = [b["callback_data"] for row in markup.get("inline_keyboard", []) for b in row]

        self.assertIn("at:pair", cbs)
        self.assertIn("at:pair_status", cbs)
        self.assertIn("at:set_kind:demo", cbs)
        self.assertIn("at:set_kind:live", cbs)
        self.assertIn("at:balance", cbs)
        self.assertIn("menu:main", cbs)
        self.assertNotIn("at:session", cbs)

    async def test_assets_submenu_structure_and_current_asset_display(self):
        """menu:assets_signals provides auto-select, manual select, view current asset, and main menu."""
        await self.handler.handle_update(self._msg_update("/start"))
        await self.handler.wait_idle()
        msg_id = self.client.sent_messages[-1]["message_id"]

        await self.handler.handle_update(self._callback_update("menu:assets_signals", msg_id=msg_id))
        await self.handler.wait_idle()

        markup, _ = await self._get_last_markup_and_text()
        cbs = [b["callback_data"] for row in markup.get("inline_keyboard", []) for b in row]

        self.assertIn("menu:autoselect", cbs)
        self.assertIn("menu:assets", cbs)
        self.assertIn("menu:assets:current", cbs)
        self.assertIn("menu:main", cbs)

        # Inspect current asset screen
        await self.handler.handle_update(self._callback_update("menu:assets:current", msg_id=msg_id))
        await self.handler.wait_idle()

        markup2, text2 = await self._get_last_markup_and_text()
        cbs2 = [b["callback_data"] for row in markup2.get("inline_keyboard", []) for b in row]
        self.assertIn("Current Selected Asset", text2)
        self.assertIn("Selection Mode", text2)
        self.assertIn("Lock Status", text2)
        self.assertIn("Trading Eligibility", text2)
        self.assertIn("menu:autoselect", cbs2)
        self.assertIn("menu:assets", cbs2)
        self.assertIn("menu:assets_signals", cbs2)

    async def test_trading_submenu_contains_all_core_modes_stats_and_prefs(self):
        """menu:trading renders Signals Mode, Auto-Trade Mode, Trading Stats & Balance, Diagnostics, and Prefs."""
        await self.handler.handle_update(self._msg_update("/start"))
        await self.handler.wait_idle()
        msg_id = self.client.sent_messages[-1]["message_id"]

        await self.handler.handle_update(self._callback_update("menu:trading", msg_id=msg_id))
        await self.handler.wait_idle()

        markup, text = await self._get_last_markup_and_text()
        cbs = [b["callback_data"] for row in markup.get("inline_keyboard", []) for b in row]

        self.assertIn("menu:signals", cbs)
        self.assertIn("menu:autotrade", cbs)
        self.assertIn("menu:trading:stats", cbs)
        self.assertIn("menu:trading:status", cbs)
        self.assertIn("menu:signals:prefs", cbs)
        self.assertIn("signals:stop", cbs)
        self.assertIn("menu:main", cbs)

    async def test_trading_stats_and_balance_screen(self):
        """menu:trading:stats displays authoritative stats, win rate, P/L, and back button to trading."""
        await self.handler.handle_update(self._msg_update("/start"))
        await self.handler.wait_idle()
        msg_id = self.client.sent_messages[-1]["message_id"]

        await self.handler.handle_update(self._callback_update("menu:trading:stats", msg_id=msg_id))
        await self.handler.wait_idle()

        markup, text = await self._get_last_markup_and_text()
        cbs = [b["callback_data"] for row in markup.get("inline_keyboard", []) for b in row]

        self.assertIn("Trading Stats", text)
        self.assertIn("Today's Trades", text)
        self.assertIn("Win Rate", text)
        self.assertIn("Realized P/L", text)
        self.assertIn("menu:trading", cbs)
        self.assertIn("menu:main", cbs)

    async def test_signal_preferences_screen(self):
        """menu:signals:prefs renders signal controls and navigation without duplicating backend settings."""
        await self.handler.handle_update(self._msg_update("/start"))
        await self.handler.wait_idle()
        msg_id = self.client.sent_messages[-1]["message_id"]

        await self.handler.handle_update(self._callback_update("menu:signals:prefs", msg_id=msg_id))
        await self.handler.wait_idle()

        markup, text = await self._get_last_markup_and_text()
        cbs = [b["callback_data"] for row in markup.get("inline_keyboard", []) for b in row]

        self.assertIn("Signal Preferences", text)
        self.assertIn("menu:trading", cbs)
        self.assertIn("menu:main", cbs)

    async def test_settings_and_help_submenu_removes_duplicate_account_settings(self):
        """menu:settings_help renders Trading Preferences, Help Centre, Support, and NO duplicate Account Settings."""
        await self.handler.handle_update(self._msg_update("/start"))
        await self.handler.wait_idle()
        msg_id = self.client.sent_messages[-1]["message_id"]

        await self.handler.handle_update(self._callback_update("menu:settings_help", msg_id=msg_id))
        await self.handler.wait_idle()

        markup, _ = await self._get_last_markup_and_text()
        cbs = [b.get("callback_data") for row in markup.get("inline_keyboard", []) for b in row if "callback_data" in b]
        urls = [b.get("url") for row in markup.get("inline_keyboard", []) for b in row if "url" in b]

        self.assertIn("menu:settings", cbs)
        self.assertIn("menu:help", cbs)
        self.assertIn("menu:main", cbs)
        self.assertNotIn("menu:account", cbs)
        self.assertTrue(any("t.me/Goodness_Forex1" in u for u in urls))

    # -------------------------------------------------------------
    # PHASE 3 — ADMIN-ONLY INTERFACE
    # -------------------------------------------------------------
    async def test_admin_control_centre_accessible_only_by_admin(self):
        """admin:menu is displayed and accessible for admin, and strictly blocked for ordinary users."""
        await self.handler.handle_update(self._msg_update("/start", chat_id=ADMIN_CHAT_ID, sender_id=ADMIN_ID))
        await self.handler.wait_idle()
        admin_mid = self.client.sent_messages[-1]["message_id"]

        # Admin accesses admin:menu
        await self.handler.handle_update(self._callback_update("admin:menu", chat_id=ADMIN_CHAT_ID, sender_id=ADMIN_ID, msg_id=admin_mid))
        await self.handler.wait_idle()

        markup, text = await self._get_last_markup_and_text(chat_id=ADMIN_CHAT_ID)
        cbs = [b["callback_data"] for row in markup.get("inline_keyboard", []) for b in row]
        self.assertIn("Administrator Control Centre", text)
        self.assertIn("lab:menu", cbs)
        self.assertIn("admin:ssid", cbs)
        self.assertIn("admin:controls", cbs)

        # Ordinary user attempts to tap admin:menu callback
        await self.handler.handle_update(self._msg_update("/start", chat_id=USER_ID, sender_id=USER_ID))
        await self.handler.wait_idle()
        user_mid = self.client.sent_messages[-1]["message_id"]

        await self.handler.handle_update(self._callback_update("admin:menu", chat_id=USER_ID, sender_id=USER_ID, msg_id=user_mid))
        await self.handler.wait_idle()

        # Menu should NOT have navigated to Administrator Control Centre for ordinary user
        _, user_text = await self._get_last_markup_and_text(chat_id=USER_ID)
        self.assertNotIn("Administrator Control Centre", user_text)

    async def test_admin_ssid_and_controls_submenus(self):
        """admin:ssid and admin:controls render correct tools for authorized administrator."""
        await self.handler.handle_update(self._msg_update("/start", chat_id=ADMIN_CHAT_ID, sender_id=ADMIN_ID))
        await self.handler.wait_idle()
        admin_mid = self.client.sent_messages[-1]["message_id"]

        # SSID Submenu
        await self.handler.handle_update(self._callback_update("admin:ssid", chat_id=ADMIN_CHAT_ID, sender_id=ADMIN_ID, msg_id=admin_mid))
        await self.handler.wait_idle()
        markup, text = await self._get_last_markup_and_text(chat_id=ADMIN_CHAT_ID)
        cbs = [b["callback_data"] for row in markup.get("inline_keyboard", []) for b in row]
        self.assertIn("Manual Session / SSID Tools", text)
        self.assertIn("at:session:demo", cbs)
        self.assertIn("at:session:real", cbs)
        self.assertIn("admin:menu", cbs)

        # Controls Submenu
        await self.handler.handle_update(self._callback_update("admin:controls", chat_id=ADMIN_CHAT_ID, sender_id=ADMIN_ID, msg_id=admin_mid))
        await self.handler.wait_idle()
        markup2, text2 = await self._get_last_markup_and_text(chat_id=ADMIN_CHAT_ID)
        cbs2 = [b["callback_data"] for row in markup2.get("inline_keyboard", []) for b in row]
        self.assertIn("Bot Health", text2)
        self.assertIn("admin:health", cbs2)
        self.assertIn("admin:subscribers", cbs2)
        self.assertIn("admin:pause", cbs2)
        self.assertIn("admin:resume", cbs2)
        self.assertIn("admin:testsignal", cbs2)
        self.assertIn("admin:halt", cbs2)
        self.assertIn("admin:resume_at", cbs2)

    # -------------------------------------------------------------
    # PHASE 4 — NAVIGATION & STAKE BUILDER
    # -------------------------------------------------------------
    async def test_navigation_back_destinations_are_predictable(self):
        """All submenus have predictable, non-circular Back destinations."""
        self.store.set_asset(USER_ID, "EURUSD_otc")
        await self.handler.handle_update(self._msg_update("/start"))
        await self.handler.wait_idle()
        mid = self.client.sent_messages[-1]["message_id"]

        # Back from signals -> trading
        self.handler._menu_context[USER_ID] = "signals"
        await self.handler.handle_update(self._callback_update("nav:back", msg_id=mid))
        await self.handler.wait_idle()
        self.assertEqual(self.handler._menu_context[USER_ID], "trading")

        # Back from trading -> main
        await self.handler.handle_update(self._callback_update("nav:back", msg_id=mid))
        await self.handler.wait_idle()
        self.assertEqual(self.handler._menu_context[USER_ID], "main")

        # Back from assets -> assets_signals
        self.handler._menu_context[USER_ID] = "assets"
        await self.handler.handle_update(self._callback_update("nav:back", msg_id=mid))
        await self.handler.wait_idle()
        self.assertEqual(self.handler._menu_context[USER_ID], "assets_signals")

    async def test_stake_selection_step_offers_canonical_nine_amounts(self):
        """Auto-trade stake step provides exactly the 9 canonical amounts ($1 - $100)."""
        self.store.set_asset(USER_ID, "EURUSD_otc")
        await self.handler.handle_update(self._msg_update("/start"))
        await self.handler.wait_idle()
        mid = self.client.sent_messages[-1]["message_id"]

        await self.handler.handle_update(self._callback_update("at_step:stake", msg_id=mid))
        await self.handler.wait_idle()

        markup, text = await self._get_last_markup_and_text()
        cbs = [b["callback_data"] for row in markup.get("inline_keyboard", []) for b in row]

        expected_stakes = ["at:step_stake:1", "at:step_stake:1.5", "at:step_stake:2", "at:step_stake:2.5",
                           "at:step_stake:5", "at:step_stake:10", "at:step_stake:25", "at:step_stake:50", "at:step_stake:100"]
        for s in expected_stakes:
            self.assertIn(s, cbs)

    # -------------------------------------------------------------
    # PHASE 5 — RESPONSIVENESS & STALE BUTTONS
    # -------------------------------------------------------------
    async def test_stale_callback_from_old_message_is_ignored(self):
        """Callbacks from outdated menu messages are ignored to prevent race conditions."""
        await self.handler.handle_update(self._msg_update("/start"))
        await self.handler.wait_idle()
        active_mid = self.client.sent_messages[-1]["message_id"]

        # Stale callback with message_id = 9999
        await self.handler.handle_update(self._callback_update("menu:wallet", msg_id=9999))
        await self.handler.wait_idle()

        # The active menu context should remain "main"
        self.assertEqual(self.handler._menu_context.get(USER_ID, "main"), "main")


if __name__ == "__main__":
    unittest.main()
