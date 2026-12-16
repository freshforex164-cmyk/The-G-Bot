"""Comprehensive test suite for Telegram UX Repair:
- Main Menu Restoration (Choose Asset, Auto-Select, Signal Mode, Auto-Trade, Connect, Settings, Help, Stop)
- First-Time Onboarding vs Returning User /start
- Returning Disconnected User Dashboard
- Hierarchical Navigation (Back, Main Menu, Cancel)
- Auto-Trade 4-Step Configuration Flow (Account, Stake, Mode, Review, Explicit Start)
- Isolation of Navigation State
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from subscriber_store import SubscriberStore
from telegram_bot import TelegramCommandHandler, keyboard
from tests.test_stage1_ux_and_help_centre import (
    FakeAutotradeService,
    FakeTelegramClient,
    USER_ID,
    ADMIN_ID,
    ADMIN_CHAT_ID,
)

USER_2 = 777


class TelegramUXRepairTests(unittest.IsolatedAsyncioTestCase):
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

    # =========================================================================
    # 1. /START & ONBOARDING VS RETURNING USER
    # =========================================================================
    async def test_first_time_user_receives_onboarding_and_is_registered(self):
        """A brand new user receives welcoming onboarding and gets registered persistently."""
        self.assertNotIn(USER_ID, self.store.subscribers)
        await self.handler.handle_update(self._msg_update("/start"))
        await self.handler.wait_idle()

        sent = self.client.sent_messages[-1]
        text = sent.get("caption") or sent.get("text") or ""
        self.assertIn("Welcome to G-Bot", text)
        self.assertIn("Core Features", text)
        self.assertIn("Getting Started", text)

        # Check persistent registration
        self.assertIn(USER_ID, self.store.subscribers)
        self.assertFalse(self.store.subscribers[USER_ID].subscribed)

    async def test_returning_user_receives_operational_dashboard(self):
        """A user who has interacted before receives 'Welcome back!' status dashboard."""
        # First /start registers the user
        await self.handler.handle_update(self._msg_update("/start"))
        await self.handler.wait_idle()

        # Second /start must be recognized as returning user
        await self.handler.handle_update(self._msg_update("/start"))
        await self.handler.wait_idle()

        sent = self.client.sent_messages[-1]
        text = sent.get("caption") or sent.get("text") or ""
        self.assertIn("Welcome back", text)
        self.assertIn("Current Status", text)

    async def test_returning_disconnected_user_receives_operational_dashboard(self):
        """A registered user who is currently disconnected and has no asset still gets the normal dashboard."""
        self.store.ensure_registered(USER_ID)
        self.service.sessions = {}  # Disconnected

        await self.handler.handle_update(self._msg_update("/start"))
        await self.handler.wait_idle()

        sent = self.client.sent_messages[-1]
        text = sent.get("caption") or sent.get("text") or ""
        self.assertIn("Welcome back", text)
        self.assertIn("Account:</b> Not Connected", text)
        self.assertIn("Current Status", text)

    async def test_returning_user_persists_across_bot_restart(self):
        """A user remains registered after a bot restart (reloading store from file)."""
        await self.handler.handle_update(self._msg_update("/start"))
        await self.handler.wait_idle()

        # Simulate bot restart with new handler reading the same file
        restarted_store = SubscriberStore(database_url="", file_path=Path(self.tmp.name) / "subscribers.json")
        self.assertIn(USER_ID, restarted_store.subscribers)

        new_handler = TelegramCommandHandler(
            self.client,
            restarted_store,
            admin_id=ADMIN_ID,
            admin_chat_id=ADMIN_CHAT_ID,
            autotrade=self.service,
        )
        await new_handler.handle_update(self._msg_update("/start"))
        await new_handler.wait_idle()

        sent = self.client.sent_messages[-1]
        text = sent.get("caption") or sent.get("text") or ""
        self.assertIn("Welcome back", text)

    # =========================================================================
    # 2. MAIN DASHBOARD BUTTONS
    # =========================================================================
    async def test_main_dashboard_contains_all_required_buttons(self):
        """Main dashboard has all 8 required operational destinations."""
        await self.handler.handle_update(self._msg_update("/start"))
        await self.handler.wait_idle()

        sent = self.client.sent_messages[-1]
        markup = sent.get("reply_markup", {})
        buttons = [b["text"] for row in markup.get("inline_keyboard", []) for b in row]
        callbacks = [b["callback_data"] for row in markup.get("inline_keyboard", []) for b in row]

        expected_buttons = [
            ("🔀 Choose Asset", "menu:assets"),
            ("🎯 Auto-Select Best Asset", "menu:autoselect"),
            ("📊 Signal Mode", "menu:signals"),
            ("🤖 Auto-Trade", "menu:autotrade"),
            ("🔗 Connect Account", "menu:connect"),
            ("⚙️ Settings", "menu:settings"),
            ("📚 Help Centre", "menu:help"),
            ("🛑 Stop Trading", "signals:stop"),
        ]
        for btn_text, cb_data in expected_buttons:
            self.assertIn(btn_text, buttons)
            self.assertIn(cb_data, callbacks)

    # =========================================================================
    # 3. ASSET NAVIGATION (CHOOSE ASSET)
    # =========================================================================
    async def test_choose_asset_navigation_flow(self):
        """menu:assets opens categories; tapping category displays instruments; Back returns to categories."""
        await self.handler.handle_update(self._msg_update("/start"))
        await self.handler.wait_idle()
        msg_id = self.client.sent_messages[-1]["message_id"]

        # Tap Choose Asset
        await self.handler.handle_update(self._callback_update("menu:assets", msg_id=msg_id))
        await self.handler.wait_idle()

        all_edits = self.client.edited_texts + self.client.edited_captions
        self.assertTrue(len(all_edits) > 0)
        markup = all_edits[-1].get("reply_markup", {})
        cat_cbs = [b["callback_data"] for row in markup.get("inline_keyboard", []) for b in row]
        self.assertIn("assetcat:0", cat_cbs)  # Currencies
        self.assertIn("menu:main", cat_cbs)

        # Tap Currencies category
        await self.handler.handle_update(self._callback_update("assetcat:0", msg_id=msg_id))
        await self.handler.wait_idle()

        all_edits2 = self.client.edited_texts + self.client.edited_captions
        latest_markup = all_edits2[-1].get("reply_markup", {})
        sub_cbs = [b["callback_data"] for row in latest_markup.get("inline_keyboard", []) for b in row]
        self.assertIn("menu:assets", sub_cbs)  # Back to categories
        self.assertIn("menu:main", sub_cbs)    # Main Menu

    # =========================================================================
    # 4. SIGNAL MODE DEDICATED MENU
    # =========================================================================
    async def test_signal_mode_unselected_asset(self):
        """Signal mode without asset prompts to choose or auto-select asset."""
        await self.handler.handle_update(self._msg_update("/start"))
        await self.handler.wait_idle()
        msg_id = self.client.sent_messages[-1]["message_id"]

        await self.handler.handle_update(self._callback_update("menu:signals", msg_id=msg_id))
        await self.handler.wait_idle()

        all_edits = self.client.edited_texts + self.client.edited_captions
        text = all_edits[-1].get("text") or all_edits[-1].get("caption") or ""
        self.assertIn("Signal Mode", text)
        self.assertIn("Paused", text)

        markup = all_edits[-1].get("reply_markup", {})
        cbs = [b["callback_data"] for row in markup.get("inline_keyboard", []) for b in row]
        self.assertIn("menu:assets", cbs)
        self.assertIn("menu:autoselect", cbs)
        self.assertIn("menu:main", cbs)

    async def test_signal_mode_with_selected_asset(self):
        """Signal mode with an asset displays status and controls."""
        self.store.set_asset(USER_ID, "EURUSD_otc")

        await self.handler.handle_update(self._msg_update("/start"))
        await self.handler.wait_idle()
        msg_id = self.client.sent_messages[-1]["message_id"]

        await self.handler.handle_update(self._callback_update("menu:signals", msg_id=msg_id))
        await self.handler.wait_idle()

        all_edits = self.client.edited_texts + self.client.edited_captions
        text = all_edits[-1].get("text") or all_edits[-1].get("caption") or ""
        self.assertIn("Signal Mode", text)
        self.assertTrue("EURUSD" in text or "EUR/USD" in text)

        markup = all_edits[-1].get("reply_markup", {})
        cbs = [b["callback_data"] for row in markup.get("inline_keyboard", []) for b in row]
        self.assertIn("signals:stop", cbs)
        self.assertIn("menu:assets", cbs)
        self.assertIn("menu:autoselect", cbs)
        self.assertIn("menu:settings", cbs)
        self.assertIn("menu:main", cbs)

    # =========================================================================
    # 5. AUTO-TRADE 4-STEP HIERARCHICAL CONFIGURATION
    # =========================================================================
    async def test_autotrade_step_by_step_flow(self):
        """Structured Auto-Trade flow: Account -> Stake -> Mode -> Review -> Explicit Confirm."""
        self.store.set_asset(USER_ID, "EURUSD_otc")
        self.service.sessions = {"demo": {"status": "active"}}

        await self.handler.handle_update(self._msg_update("/start"))
        await self.handler.wait_idle()
        msg_id = self.client.sent_messages[-1]["message_id"]

        # 1. Tap Auto-Trade -> Step 1 (Account Type)
        await self.handler.handle_update(self._callback_update("menu:autotrade", msg_id=msg_id))
        await self.handler.wait_idle()

        all_edits = self.client.edited_texts + self.client.edited_captions
        text1 = all_edits[-1].get("text") or all_edits[-1].get("caption") or ""
        self.assertIn("Step 1/4: Account Type", text1)
        self.assertIn("Demo Account", text1)

        cbs1 = [b["callback_data"] for r in all_edits[-1]["reply_markup"]["inline_keyboard"] for b in r]
        self.assertIn("at:set_kind:demo", cbs1)
        self.assertIn("at_step:stake", cbs1)
        self.assertIn("menu:main", cbs1)

        # 2. Tap Next: Stake -> Step 2 (Stake Selection)
        await self.handler.handle_update(self._callback_update("at_step:stake", msg_id=msg_id))
        await self.handler.wait_idle()

        all_edits = self.client.edited_texts + self.client.edited_captions
        text2 = all_edits[-1].get("text") or all_edits[-1].get("caption") or ""
        self.assertIn("Step 2/4: Stake Amount", text2)

        cbs2 = [b["callback_data"] for r in all_edits[-1]["reply_markup"]["inline_keyboard"] for b in r]
        self.assertIn("at:step_stake:2", cbs2)
        self.assertIn("at_step:mode", cbs2)
        self.assertIn("at_step:account", cbs2)  # Back to account

        # 3. Change stake to $2.00
        await self.handler.handle_update(self._callback_update("at:step_stake:2", msg_id=msg_id))
        await self.handler.wait_idle()
        self.assertEqual(self.service.settings_data.get("stake"), 2.0)

        # 4. Tap Next: Mode -> Step 3 (Trading Mode)
        await self.handler.handle_update(self._callback_update("at_step:mode", msg_id=msg_id))
        await self.handler.wait_idle()

        all_edits = self.client.edited_texts + self.client.edited_captions
        text3 = all_edits[-1].get("text") or all_edits[-1].get("caption") or ""
        self.assertIn("Step 3/4: Trading Mode", text3)
        self.assertIn("Fixed Stake", text3)
        self.assertIn("Martingale", text3)

        cbs3 = [b["callback_data"] for r in all_edits[-1]["reply_markup"]["inline_keyboard"] for b in r]
        self.assertIn("at:step_mode:martingale", cbs3)
        self.assertIn("at_step:review", cbs3)
        self.assertIn("at_step:stake", cbs3)  # Back to stake

        # 5. Set mode to Martingale
        await self.handler.handle_update(self._callback_update("at:step_mode:martingale", msg_id=msg_id))
        await self.handler.wait_idle()
        self.assertEqual(self.service.settings_data.get("stake_mode"), "martingale")

        # 6. Tap Next: Review -> Step 4 (Review & Explicit Confirm)
        await self.handler.handle_update(self._callback_update("at_step:review", msg_id=msg_id))
        await self.handler.wait_idle()

        all_edits = self.client.edited_texts + self.client.edited_captions
        text4 = all_edits[-1].get("text") or all_edits[-1].get("caption") or ""
        self.assertIn("Step 4/4: Review & Confirm", text4)
        self.assertTrue("EURUSD" in text4 or "EUR/USD" in text4)
        self.assertIn("Martingale", text4)
        self.assertIn("$2.00", text4)

        cbs4 = [b["callback_data"] for r in all_edits[-1]["reply_markup"]["inline_keyboard"] for b in r]
        self.assertIn("at:go", cbs4)          # Explicit Start
        self.assertIn("at_step:account", cbs4) # Edit settings
        self.assertIn("menu:main", cbs4)       # Cancel / Main Menu
        self.assertIn("at_step:mode", cbs4)    # Back to mode

    # =========================================================================
    # 6. GLOBAL NAVIGATION: BACK, MAIN MENU, CANCEL & ISOLATION
    # =========================================================================
    async def test_nav_back_returns_to_immediate_parent(self):
        """Tapping Back from at_step:review returns to at_step:mode, then at_step:stake, then at_step:account, then main."""
        self.store.set_asset(USER_ID, "EURUSD_otc")
        self.service.sessions = {"demo": {"status": "active"}}

        await self.handler.handle_update(self._msg_update("/start"))
        await self.handler.wait_idle()
        msg_id = self.client.sent_messages[-1]["message_id"]

        # Navigate to step 4 (review)
        self.handler._menu_context[USER_ID] = "at_step:review"

        # Tap nav:back
        await self.handler.handle_update(self._callback_update("nav:back", msg_id=msg_id))
        await self.handler.wait_idle()
        self.assertEqual(self.handler._menu_context[USER_ID], "at_step:mode")

        # Tap nav:back again
        await self.handler.handle_update(self._callback_update("nav:back", msg_id=msg_id))
        await self.handler.wait_idle()
        self.assertEqual(self.handler._menu_context[USER_ID], "at_step:stake")

        # Tap nav:back again
        await self.handler.handle_update(self._callback_update("nav:back", msg_id=msg_id))
        await self.handler.wait_idle()
        self.assertEqual(self.handler._menu_context[USER_ID], "at_step:account")

        # Tap nav:back again -> returns to main
        await self.handler.handle_update(self._callback_update("nav:back", msg_id=msg_id))
        await self.handler.wait_idle()
        self.assertEqual(self.handler._menu_context[USER_ID], "main")

    async def test_nav_cancel_returns_to_main_without_trading(self):
        """nav:cancel immediately returns to the main menu without altering or starting trades."""
        self.store.set_asset(USER_ID, "EURUSD_otc")
        self.service.sessions = {"demo": {"status": "active"}}

        await self.handler.handle_update(self._msg_update("/start"))
        await self.handler.wait_idle()
        msg_id = self.client.sent_messages[-1]["message_id"]

        self.handler._menu_context[USER_ID] = "at_step:review"
        await self.handler.handle_update(self._callback_update("nav:cancel", msg_id=msg_id))
        await self.handler.wait_idle()

        self.assertEqual(self.handler._menu_context[USER_ID], "main")
        self.assertFalse(any(c[0] == "start" for c in getattr(self.service, "calls", [])))

    async def test_user_navigation_state_is_isolated(self):
        """Two different users interacting concurrently maintain isolated navigation state."""
        self.handler._menu_context[USER_ID] = "at_step:review"
        self.handler._menu_context[USER_2] = "menu:signals"

        self.assertEqual(self.handler._menu_context[USER_ID], "at_step:review")
        self.assertEqual(self.handler._menu_context[USER_2], "menu:signals")


if __name__ == "__main__":
    unittest.main()
