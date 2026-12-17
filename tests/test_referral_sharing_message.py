"""Comprehensive Test Suite for G-Bot Referral-Sharing Message Enhancement.

Tests verification of:
1. User receives their own personal G-Bot referral link.
2. The Pocket Option registration link appears underneath it.
3. Both links are clickable and valid URLs.
4. Different users receive different personal G-Bot referral links.
5. The Pocket Option link remains the same administrator-configured URL.
6. Missing or empty environment configuration does not break referral sharing.
7. Telegram message formatting and share-button URL display both links correctly.
8. Existing referral attribution, anti-abuse, and reward qualification functionality remains intact.
"""
from __future__ import annotations

import os
import unittest
import urllib.parse
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from referrals.config import ReferralConfig, get_pocket_option_registration_url, load_referral_config
from referrals.models import ReferralStatus
from referrals.repository import InMemoryReferralRepository
from referrals.service import ReferralService
from subscriber_store import SubscriberStore
from telegram_bot import TelegramCommandHandler
from tests.menu_fakes import FakeScanner, MenuClient, start, tap
from tokens.repository import InMemoryTokenRepository
from tokens.service import TokenService

TEST_PO_URL = "https://u3.shortink.io/smart/mdeGpXpjbQIahN"


class ReferralSharingMessageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.store = SubscriberStore(database_url="", file_path=Path(self.tmp.name) / "subscribers.json")
        self.client = MenuClient()
        self.scanner = FakeScanner(available=("eur-usd-otc",))
        self.token_repo = InMemoryTokenRepository()
        self.token_service = TokenService(self.token_repo)
        self.ref_repo = InMemoryReferralRepository()
        self.config = ReferralConfig(
            rewards_enabled=True,
            reward_tokens=100,
            bot_username="Goodness_GBot",
            pocket_option_registration_url=TEST_PO_URL,
        )
        self.ref_service = ReferralService(self.ref_repo, self.token_service, self.config)
        self.handler = TelegramCommandHandler(
            self.client,
            self.store,
            admin_id=900,
            referral_link=TEST_PO_URL,
            scanner=self.scanner,
            token_service=self.token_service,
            referral_service=self.ref_service,
        )

    async def asyncTearDown(self) -> None:
        await self.handler.wait_idle()
        self.tmp.cleanup()

    def menu_id(self, chat_id: int = 12345) -> int:
        return self.handler.menu_message_ids[chat_id]

    async def press(self, data: str, chat_id: int = 12345, callback_id: str = "cb") -> None:
        await self.handler.handle_update(tap(data, self.menu_id(chat_id), chat_id=chat_id, callback_id=callback_id))
        await self.handler.wait_idle()

    # -------------------------------------------------------------------------
    # 1. Message Structure & Exact Format
    # -------------------------------------------------------------------------
    async def test_referral_sharing_message_exact_format_with_po_url(self) -> None:
        """When PO registration URL is configured, invitation message contains exact format with both links."""
        user_id = "tg:1001"
        link = await self.ref_service.get_referral_link(user_id)
        msg = self.ref_service.build_invitation_message(link, TEST_PO_URL)

        expected = (
            "🚀 Join me on G-Bot!\n\n"
            "Use my referral link to join and get started:\n\n"
            f"{link}\n\n"
            "👇 Create a Pocket Option account here:\n\n"
            f"{TEST_PO_URL}"
        )
        self.assertEqual(msg, expected)

    # -------------------------------------------------------------------------
    # 2. Personal Referral Link Generation Preserved
    # -------------------------------------------------------------------------
    async def test_user_receives_own_personal_referral_link(self) -> None:
        """Each user receives their personal referral link with their unique referral code."""
        user_id = "tg:777"
        stats = await self.ref_service.get_referral_stats(user_id)
        personal_link = stats["link"]
        code = stats["code"]

        self.assertTrue(personal_link.startswith("https://t.me/Goodness_GBot?start=ref_"))
        self.assertIn(code, personal_link)
        self.assertIn(personal_link, stats["invitation_message"])

    async def test_different_users_receive_different_personal_referral_links(self) -> None:
        """Different users generate distinct referral codes and links."""
        link_a = await self.ref_service.get_referral_link("tg:user_alpha")
        link_b = await self.ref_service.get_referral_link("tg:user_beta")

        self.assertNotEqual(link_a, link_b)
        self.assertIn("start=ref_", link_a)
        self.assertIn("start=ref_", link_b)

    # -------------------------------------------------------------------------
    # 3. Pocket Option Link Placed Underneath & Identical Across Users
    # -------------------------------------------------------------------------
    async def test_pocket_option_link_underneath_and_identical_across_users(self) -> None:
        """The Pocket Option registration link appears underneath the personal link and stays identical for all users."""
        stats_a = await self.ref_service.get_referral_stats("tg:user_a")
        stats_b = await self.ref_service.get_referral_stats("tg:user_b")

        msg_a = stats_a["invitation_message"]
        msg_b = stats_b["invitation_message"]

        # Check order: personal link appears before Pocket Option link
        idx_link_a = msg_a.index(stats_a["link"])
        idx_po_a = msg_a.index(TEST_PO_URL)
        self.assertLess(idx_link_a, idx_po_a)

        idx_link_b = msg_b.index(stats_b["link"])
        idx_po_b = msg_b.index(TEST_PO_URL)
        self.assertLess(idx_link_b, idx_po_b)

        # Pocket Option link is identical
        self.assertEqual(stats_a["pocket_option_registration_url"], TEST_PO_URL)
        self.assertEqual(stats_b["pocket_option_registration_url"], TEST_PO_URL)

    # -------------------------------------------------------------------------
    # 4. Clickable Links
    # -------------------------------------------------------------------------
    async def test_both_links_are_clickable_valid_urls(self) -> None:
        """Both personal and Pocket Option links have valid scheme and netloc for Telegram clickable hyperlinks."""
        stats = await self.ref_service.get_referral_stats("tg:link_tester")
        msg = stats["invitation_message"]

        parsed_ref = urllib.parse.urlsplit(stats["link"])
        self.assertEqual(parsed_ref.scheme, "https")
        self.assertEqual(parsed_ref.netloc, "t.me")

        parsed_po = urllib.parse.urlsplit(stats["pocket_option_registration_url"])
        self.assertEqual(parsed_po.scheme, "https")
        self.assertEqual(parsed_po.netloc, "u3.shortink.io")

        # In Telegram plain text messages, valid http/https URLs are rendered as clickable links
        self.assertIn(f"https://{parsed_ref.netloc}", msg)
        self.assertIn(f"https://{parsed_po.netloc}", msg)

    # -------------------------------------------------------------------------
    # 5. Runtime Environment Variable Reading
    # -------------------------------------------------------------------------
    def test_reads_pocket_option_registration_url_from_environment(self) -> None:
        """POCKET_OPTION_REGISTRATION_URL is read dynamically from runtime os.environ."""
        with patch.dict(os.environ, {"POCKET_OPTION_REGISTRATION_URL": TEST_PO_URL}):
            url = get_pocket_option_registration_url()
            self.assertEqual(url, TEST_PO_URL)

            cfg = load_referral_config()
            self.assertEqual(cfg.pocket_option_registration_url, TEST_PO_URL)

    # -------------------------------------------------------------------------
    # 6. Graceful Handling When Environment Variable is Missing or Empty
    # -------------------------------------------------------------------------
    async def test_missing_or_empty_env_var_does_not_crash_or_create_broken_links(self) -> None:
        """When POCKET_OPTION_REGISTRATION_URL is absent/empty, message omits PO block gracefully without crashing."""
        with patch.dict(os.environ, {"POCKET_OPTION_REGISTRATION_URL": "", "REFERRAL_LINK": "", "POCKET_OPTION_AFFILIATE_URL": ""}, clear=False):
            empty_cfg = ReferralConfig(bot_username="Goodness_GBot", pocket_option_registration_url="")
            srv = ReferralService(self.ref_repo, self.token_service, empty_cfg)

            stats = await srv.get_referral_stats("tg:no_env_user")
            msg = stats["invitation_message"]

            # Must contain personal referral link
            self.assertIn(stats["link"], msg)
            self.assertIn("🚀 Join me on G-Bot!", msg)
            self.assertIn("Use my referral link to join and get started:", msg)

            # Must NOT contain empty/broken link sections
            self.assertNotIn("👇 Create a Pocket Option account here:", msg)
            self.assertNotIn("None", msg)
            self.assertNotIn("http://", msg)

    # -------------------------------------------------------------------------
    # 7. Telegram Menu Interaction & Share Button
    # -------------------------------------------------------------------------
    async def test_telegram_referral_menu_renders_share_button_with_both_links(self) -> None:
        """Tapping menu:referrals produces an inline share button with pre-filled message containing both links."""
        chat_id = 9999
        await self.handler.handle_update(start(chat_id))
        await self.handler.wait_idle()

        with patch.dict(os.environ, {"POCKET_OPTION_REGISTRATION_URL": TEST_PO_URL}):
            await self.press("menu:referrals", chat_id=chat_id)
            menu = self.client.menus(chat_id)[-1]
            text = menu.get("text", "")

            # Personal link and PO link both present in menu text
            self.assertIn("https://t.me/Goodness_GBot?start=ref_", text)
            self.assertIn(TEST_PO_URL, text)

            # Check share button
            markup = menu.get("markup", {})
            rows = markup.get("inline_keyboard", [])
            share_btn = None
            for row in rows:
                for btn in row:
                    if "Share Referral Link" in btn.get("text", ""):
                        share_btn = btn
                        break

            self.assertIsNotNone(share_btn)
            share_url = share_btn["url"]
            self.assertTrue(share_url.startswith("https://t.me/share/url?text="))

            # Unquote and verify message text in share URL
            query = urllib.parse.urlsplit(share_url).query
            params = urllib.parse.parse_qs(query)
            shared_text = params["text"][0]

            self.assertIn("🚀 Join me on G-Bot!", shared_text)
            self.assertIn("Use my referral link to join and get started:", shared_text)
            self.assertIn("https://t.me/Goodness_GBot?start=ref_", shared_text)
            self.assertIn("👇 Create a Pocket Option account here:", shared_text)
            self.assertIn(TEST_PO_URL, shared_text)

    # -------------------------------------------------------------------------
    # 8. Preservation of Existing Referral Attribution & Anti-Abuse
    # -------------------------------------------------------------------------
    async def test_referral_attribution_and_connection_rewards_continue_working(self) -> None:
        """Existing referral registration, attribution, anti-self-referral, and reward crediting operate as before."""
        referrer_id = "tg:ref_master"
        referred_id = "tg:ref_student"

        code = await self.ref_service.get_or_create_code(referrer_id)

        # Self-referral rejected
        ok_self, reason_self = await self.ref_service.register_referral(referrer_id, code)
        self.assertFalse(ok_self)
        self.assertIn("Self-referral is not permitted", reason_self)

        # Legitimate registration succeeds
        ok_reg, reason_reg = await self.ref_service.register_referral(referred_id, f"ref_{code}")
        self.assertTrue(ok_reg)

        # Duplicate attribution rejected
        ok_dup, reason_dup = await self.ref_service.register_referral(referred_id, f"ref_{code}")
        self.assertFalse(ok_dup)

        # Qualification awards 100 tokens to both users
        ok_reward, _ = await self.ref_service.qualify_and_reward_connection(
            referred_id, account_kind="real", balance=500.0, broker_uid="po_acc_888"
        )
        self.assertTrue(ok_reward)

        bal_referrer = await self.token_service.get_balance(referrer_id)
        bal_referred = await self.token_service.get_balance(referred_id)

        self.assertEqual(bal_referrer.referral, 100)
        self.assertEqual(bal_referred.referral, 100)


if __name__ == "__main__":
    unittest.main()
