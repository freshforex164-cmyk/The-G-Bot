"""Test suite for G-Bot Telegram Wallet, Package Checkout, and Payment Status User Experience."""
from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from subscriber_store import SubscriberStore
from telegram_bot import TelegramCommandHandler
from tests.menu_fakes import FakeScanner, MenuClient, start, tap
from tokens.repository import InMemoryTokenRepository
from tokens.service import TokenService


class MonetizationTelegramTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.store = SubscriberStore(database_url="", file_path=Path(self.tmp.name) / "s.json")
        self.client = MenuClient()
        self.scanner = FakeScanner(available=("eur-usd-otc",))
        self.token_repo = InMemoryTokenRepository()
        self.token_service = TokenService(self.token_repo)
        self.handler = TelegramCommandHandler(
            self.client,
            self.store,
            admin_id=900,
            scanner=self.scanner,
            token_service=self.token_service,
        )

    async def asyncTearDown(self) -> None:
        await self.handler.wait_idle()
        self.tmp.cleanup()

    def menu_id(self, chat_id: int = 12345) -> int:
        return self.handler.menu_message_ids[chat_id]

    async def press(self, data: str, chat_id: int = 12345, callback_id: str = "cb") -> None:
        await self.handler.handle_update(tap(data, self.menu_id(chat_id), chat_id=chat_id, callback_id=callback_id))
        await self.handler.wait_idle()

    async def test_package_catalog_contains_purchase_buttons(self) -> None:
        """menu:tokens:packages renders purchase buttons for Starter, Basic, Standard, Premium, Ultimate."""
        chat_id = 12345
        await self.handler.handle_update(start(chat_id))
        await self.handler.wait_idle()

        await self.press("menu:tokens:packages", chat_id=chat_id)
        menu = self.client.menus(chat_id)[-1]
        markup = menu.get("markup", {})
        cbs = [b["callback_data"] for row in markup.get("inline_keyboard", []) for b in row if "callback_data" in b]

        for pkg_id in ("pkg:starter", "pkg:basic", "pkg:standard", "pkg:premium", "pkg:ultimate"):
            self.assertIn(pkg_id, cbs)

    async def test_checkout_when_provider_unconfigured_shows_honest_support_notice(self) -> None:
        """When Paystack credentials are unconfigured, tapping a package displays honest setup status and support link without crashing."""
        chat_id = 12345
        await self.handler.handle_update(start(chat_id))
        await self.handler.wait_idle()

        await self.press("pkg:starter", chat_id=chat_id)
        menu = self.client.menus(chat_id)[-1]
        text = menu.get("text", "")
        self.assertIn("Paystack Online Checkout", text)
        self.assertIn("merchant account review", text)

        markup = menu.get("markup", {})
        urls = [b["url"] for row in markup.get("inline_keyboard", []) for b in row if "url" in b]
        self.assertTrue(any("t.me/Goodness_Forex1" in u for u in urls))

    async def test_referrals_menu_renders_live_statistics_and_link(self) -> None:
        """menu:referrals displays the user's deep link and genuine database statistics."""
        chat_id = 12345
        await self.handler.handle_update(start(chat_id))
        await self.handler.wait_idle()

        await self.press("menu:referrals", chat_id=chat_id)
        menu = self.client.menus(chat_id)[-1]
        text = menu.get("text", "")
        self.assertIn("G-Bot Referral Programme", text)
        self.assertIn("https://t.me/Goodness_GBot?start=ref_", text)
        self.assertIn("Total Referrals: <b>0</b>", text)
        self.assertIn("Earned Tokens: <b>0 tokens</b>", text)

    async def test_deep_link_start_registers_referral(self) -> None:
        """Starting the bot with /start ref_<code> successfully attributes the referral."""
        referrer_id = 1111
        referred_id = 2222

        ref_code = await self.handler.referral_service.get_or_create_code(f"tg:{referrer_id}")

        start_msg = {
            "message": {
                "message_id": 1,
                "chat": {"id": referred_id},
                "from": {"id": referred_id},
                "text": f"/start ref_{ref_code}",
            }
        }
        await self.handler.handle_update(start_msg)
        await self.handler.wait_idle()

        # Check attribution recorded
        attr = await self.handler.referral_service.repo.get_attribution_by_referred(f"tg:{referred_id}")
        self.assertIsNotNone(attr)
        self.assertEqual(attr.referrer_user_id, f"tg:{referrer_id}")


if __name__ == "__main__":
    unittest.main()
