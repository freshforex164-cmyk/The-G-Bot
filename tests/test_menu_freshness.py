"""Menus stay anchored at the bottom of the chat instead of being edited out of sight."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

import telegram_bot
from tests.menu_fakes import MenuClient

CHAT = 999


class TrackingClient(MenuClient):
    def __init__(self):
        super().__init__()
        self.last_sent_message_id = {}

    async def send_message(self, chat_id, text, **kwargs):
        result = await super().send_message(chat_id, text, **kwargs)
        self.last_sent_message_id[chat_id] = result["message_id"]
        return result


class MenuFreshnessTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = TrackingClient()
        self.handler = telegram_bot.TelegramCommandHandler(
            self.client, SimpleNamespace(subscribers={}), admin_id=123,
            scanner=SimpleNamespace(pairs={}, refresh_asset_matches=AsyncMock(return_value={})),
            background_selection=False, autotrade=None)
        await self.handler._send_menu(CHAT, "Welcome", telegram_bot.keyboard([("Choose Assets", "menu:assets")]))
        self.menu = self.handler.menu_message_ids[CHAT]

    def newest(self):
        return list(self.client.visible[CHAT].values())[-1]

    async def test_menu_still_at_bottom_is_edited_in_place(self):
        await self.handler._render_menu(CHAT, "Categories", telegram_bot.keyboard([("Back", "menu:main")]))
        self.assertEqual(self.handler.menu_message_ids[CHAT], self.menu)
        self.assertEqual(self.client.deletes, [])
        self.assertEqual(self.newest()["text"], "Categories")

    async def test_menu_pushed_up_by_signals_moves_to_the_bottom(self):
        for i in range(5):
            await self.client.send_message(CHAT, f"Signal {i}")
        await self.handler._render_menu(CHAT, "Categories", telegram_bot.keyboard([("Back", "menu:main")]))
        self.assertIn(self.menu, self.client.deletes)
        self.assertEqual(self.newest()["text"], "Categories")
        self.assertEqual(self.newest()["id"], self.handler.menu_message_ids[CHAT])

    async def test_typed_command_below_menu_gets_a_fresh_menu(self):
        update = {"message": {"message_id": self.menu + 1, "chat": {"id": CHAT}, "from": {"id": CHAT}, "text": "/help"}}
        await self.handler.handle_update(update)
        self.assertIn(self.menu, self.client.deletes)
        self.assertIn("Support / Help", self.newest()["text"])


if __name__ == "__main__":
    unittest.main()
