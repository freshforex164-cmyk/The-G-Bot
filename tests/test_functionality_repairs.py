"""Comprehensive regression and functional verification tests for G-Bot repairs:
1. Browser pairing button & URL construction
2. Martingale base stake configuration (1 -> 2 -> 1 -> 3 -> 5)
3. Dynamic step calculation ($3->$6->$12, $5->$10->$20)
4. Safe decimal validation & negative/zero rejection
5. Menu routing & navigation
6. Unconnected account keyboard rendering
"""

import asyncio
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch

from autotrade.config import Config
from autotrade.trading.models import TradingSettings, MARTINGALE, FIXED, DEMO, LIVE
from autotrade.errors import SettingsError
from autotrade_client import AutotradeClient, AutotradeError
from autotrade_commands import AutotradeCommands
from subscriber_store import SubscriberStore
from telegram_bot import TelegramCommandHandler, MENU_PARENTS
from tests.menu_fakes import MenuClient, FakeScanner, tap, start


class MartingaleStakeConfigurationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cfg = Config(jwt_secret="x" * 40, max_stake=100.0, live_max_stake=10.0)

    def test_martingale_progression_calculations(self):
        """Verify dynamic progression for all base amounts: $1, $2, $3, $5."""
        cases = [
            (1.0, [1.0, 2.0, 4.0]),
            (2.0, [2.0, 4.0, 8.0]),
            (3.0, [3.0, 6.0, 12.0]),
            (5.0, [5.0, 10.0, 20.0]),
            (10.0, [10.0, 20.0, 40.0]),
        ]
        for base, expected in cases:
            s = TradingSettings(
                mode=DEMO, stake_mode=MARTINGALE, stake=base, base_stake=base
            ).validate(self.cfg)
            actual = [s.ladder_stake(step) for step in range(3)]
            self.assertEqual(actual, expected, f"Failed for base stake ${base}")

    def test_martingale_stake_change_progression_and_reversibility(self):
        """Test setting $1 -> $2 -> back to $1 -> $3 without validation or persistence errors."""
        # Step 1: Set base stake to $1
        s = TradingSettings(mode=DEMO, stake_mode=MARTINGALE, stake=1.0, base_stake=1.0).validate(self.cfg)
        self.assertEqual(s.effective_base_stake, 1.0)
        self.assertEqual([s.ladder_stake(i) for i in range(3)], [1.0, 2.0, 4.0])

        # Step 2: Change to $2
        s = s.with_changes(stake=2.0, base_stake=2.0).validate(self.cfg)
        self.assertEqual(s.effective_base_stake, 2.0)
        self.assertEqual([s.ladder_stake(i) for i in range(3)], [2.0, 4.0, 8.0])

        # Step 3: Change back to $1 (must succeed without error)
        s = s.with_changes(stake=1.0, base_stake=1.0).validate(self.cfg)
        self.assertEqual(s.effective_base_stake, 1.0)
        self.assertEqual([s.ladder_stake(i) for i in range(3)], [1.0, 2.0, 4.0])

        # Step 4: Set to $3
        s = s.with_changes(stake=3.0, base_stake=3.0).validate(self.cfg)
        self.assertEqual(s.effective_base_stake, 3.0)
        # Step 5: Confirm progression is $3, $6, $12
        self.assertEqual([s.ladder_stake(i) for i in range(3)], [3.0, 6.0, 12.0])

    def test_invalid_zero_negative_amounts_rejected(self):
        """Confirm zero, negative, and sub-dollar amounts raise SettingsError."""
        for bad_val in [0.0, -1.0, -5.0, 0.5]:
            with self.assertRaises(SettingsError):
                TradingSettings(mode=DEMO, stake_mode=MARTINGALE, stake=bad_val).validate(self.cfg)

    def test_live_mode_ladder_cap_allows_supported_base_stakes(self):
        """In Live mode, base stakes $1, $2, $3, $5 up to $10 are valid and allowed."""
        for base in [1.0, 2.0, 3.0, 5.0, 10.0]:
            s = TradingSettings(
                mode=LIVE, live_confirmed=True, stake_mode=MARTINGALE, stake=base, base_stake=base
            ).validate(self.cfg)
            self.assertEqual(s.effective_base_stake, base)

        # But base stake > live_max_stake (10.0) is rejected
        with self.assertRaises(SettingsError):
            TradingSettings(
                mode=LIVE, live_confirmed=True, stake_mode=MARTINGALE, stake=11.0, base_stake=11.0
            ).validate(self.cfg)

    async def test_autotrade_commands_set_stake_persistence(self):
        """Test set_stake in AutotradeCommands synchronizes stake & base_stake and handles changes."""
        mock_client = MagicMock()
        saved = {"stake": 1.0, "base_stake": 1.0, "stake_mode": "martingale", "daily_stop_loss": None}

        async def get_settings(uid):
            return dict(saved)

        async def update_settings(uid, patch):
            saved.update(patch)
            return dict(saved)

        mock_client.settings = AsyncMock(side_effect=get_settings)
        mock_client.update_settings = AsyncMock(side_effect=update_settings)

        cmds = AutotradeCommands(mock_client, AsyncMock())

        # Change 1 -> 2
        res, note = await cmds.set_stake(123, 2.0)
        self.assertEqual(res["stake"], 2.0)
        self.assertEqual(res["base_stake"], 2.0)

        # Change 2 -> 1
        res, note = await cmds.set_stake(123, 1.0)
        self.assertEqual(res["stake"], 1.0)
        self.assertEqual(res["base_stake"], 1.0)

        # Change via _set for custom amount $3
        await cmds._set(123, 123, "stake 3.0")
        self.assertEqual(saved["stake"], 3.0)

        # Invalid amount rejected
        with self.assertRaises(AutotradeError):
            await cmds.set_stake(123, 0.0)
        with self.assertRaises(AutotradeError):
            await cmds.set_stake(123, -2.0)


class BrowserPairingAndNavigationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = TemporaryDirectory()
        self.store = SubscriberStore(database_url="", file_path=Path(self.temp.name) / "s.json")
        self.client = MenuClient()
        self.scanner = FakeScanner(available=("aud-cad-otc",))
        self.handler = TelegramCommandHandler(
            self.client, self.store, admin_id=123, admin_chat_id=123, scanner=self.scanner
        )

    async def asyncTearDown(self):
        self.temp.cleanup()

    def test_browser_pairing_url_construction_and_render_env(self):
        """AutotradeClient detects public URL from RENDER_EXTERNAL_URL and builds pair link."""
        with patch.dict(os.environ, {"AUTOTRADE_JWT_SECRET": "x" * 32, "RENDER_EXTERNAL_URL": "https://gbot.onrender.com"}):
            c = AutotradeClient.from_env()
            self.assertIsNotNone(c)
            self.assertEqual(c.public_url, "https://gbot.onrender.com")
            link = c.pair_link(12345)
            self.assertIsNotNone(link)
            self.assertTrue(link.startswith("https://gbot.onrender.com/pair#t="))

    def test_login_markup_url_button(self):
        """When pair_link is available, login_markup creates an inline URL button."""
        mock_client = MagicMock()
        mock_client.pair_link = MagicMock(return_value="https://bot.example.com/pair#t=secret123")
        cmds = AutotradeCommands(mock_client, AsyncMock())
        markup = cmds.login_markup(12345)

        buttons = [b for row in markup["inline_keyboard"] for b in row]
        pair_btn = next(b for b in buttons if "Pair in Browser" in b["text"])
        self.assertEqual(pair_btn.get("url"), "https://bot.example.com/pair#t=secret123")
        self.assertNotIn("callback_data", pair_btn)

    async def test_unconnected_account_step_renders_valid_dict_buttons(self):
        """Unconnected setup step renders properly formatted inline keyboard dicts, avoiding tuple crashes."""
        mock_service = MagicMock()
        mock_service.auth_status = AsyncMock(return_value={})
        mock_service.pair_link = MagicMock(return_value="https://example.com/pair#t=123")
        mock_service.settings = AsyncMock(return_value={"mode": "demo", "stake": 1.0, "stake_mode": "fixed"})
        mock_service.stats = AsyncMock(return_value={})
        mock_service.balance = AsyncMock(return_value={"balance": 100.0})

        self.handler.autotrade = AutotradeCommands(mock_service, self.handler._autotrade_send)
        self.handler.autotrade_enabled = True

        chat_id = 5
        await self.handler.handle_update(start(chat_id=chat_id))
        menu_id = self.handler.menu_message_ids[chat_id]

        # Render account step
        await self.handler._render_autotrade_step(chat_id, "account", 5)

        menu = self.client.menus(chat_id)[-1]
        self.assertIn("Pocket Option Account Not Connected", menu["text"])
        for row in menu["markup"]["inline_keyboard"]:
            for btn in row:
                self.assertIsInstance(btn, dict, f"Button {btn} must be a dict, not a tuple")
                self.assertTrue("text" in btn)
                self.assertTrue("callback_data" in btn or "url" in btn)

    async def test_settings_menu_stake_change_via_callbacks(self):
        """Test changing stake via at:step_stake:2 and at:step_stake:1 in Auto-Trade setup."""
        mock_service = MagicMock()
        saved = {"mode": "demo", "stake": 1.0, "base_stake": 1.0, "stake_mode": "martingale"}
        mock_service.settings = AsyncMock(side_effect=lambda uid: dict(saved))

        async def update_settings(uid, patch):
            saved.update(patch)
            return dict(saved)

        mock_service.update_settings = AsyncMock(side_effect=update_settings)
        mock_service.auth_status = AsyncMock(return_value={"demo": {"status": "active"}})
        mock_service.balance = AsyncMock(return_value={"balance": 100.0, "account": "demo"})

        self.handler.autotrade = AutotradeCommands(mock_service, self.handler._autotrade_send)
        self.handler.autotrade_enabled = True

        chat_id = 5
        await self.handler.handle_update(start(chat_id=chat_id))
        menu_id = self.handler.menu_message_ids[chat_id]

        # Tap stake $2
        await self.handler.handle_update(tap("at:step_stake:2", menu_id, chat_id=chat_id))
        if getattr(self.handler, "_nav_tasks", None):
            await asyncio.gather(*self.handler._nav_tasks)
        self.assertEqual(saved["stake"], 2.0)
        self.assertEqual(saved["base_stake"], 2.0)

        # Tap stake $1
        await self.handler.handle_update(tap("at:step_stake:1", menu_id, chat_id=chat_id))
        if getattr(self.handler, "_nav_tasks", None):
            await asyncio.gather(*self.handler._nav_tasks)
        self.assertEqual(saved["stake"], 1.0)
        self.assertEqual(saved["base_stake"], 1.0)

        menu = self.client.menus(chat_id)[-1]
        self.assertIn("Trade amount set to $1.00", menu["text"])


if __name__ == "__main__":
    unittest.main()
