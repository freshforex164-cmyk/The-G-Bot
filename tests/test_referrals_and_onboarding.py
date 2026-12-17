"""Comprehensive Test Suite for Referral Link Generation, New-User Onboarding,
Pocket Option Registration, Verified Broker Connection Rewards, and Anti-Abuse Controls."""
from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock

from referrals.config import ReferralConfig
from referrals.models import ReferralStatus
from referrals.repository import InMemoryReferralRepository
from referrals.service import ReferralService
from subscriber_store import SubscriberStore
from telegram_bot import TelegramCommandHandler
from telegram_core import TelegramBotClient
from tests.menu_fakes import FakeScanner, MenuClient, start, tap
from tokens.models import TokenCategory, TransactionType
from tokens.repository import InMemoryTokenRepository
from tokens.service import TokenService


class ReferralAndOnboardingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.store = SubscriberStore(database_url="", file_path=Path(self.tmp.name) / "s.json")
        self.client = MenuClient()
        self.scanner = FakeScanner(available=("eur-usd-otc",))
        self.token_repo = InMemoryTokenRepository()
        self.token_service = TokenService(self.token_repo)
        self.ref_repo = InMemoryReferralRepository()
        self.config = ReferralConfig(
            rewards_enabled=True,
            reward_tokens=100,
            bot_username="GBotOfficial_Bot",
        )
        self.ref_service = ReferralService(self.ref_repo, self.token_service, self.config)
        self.handler = TelegramCommandHandler(
            self.client,
            self.store,
            admin_id=900,
            scanner=self.scanner,
            token_service=self.token_service,
            referral_service=self.ref_service,
            referral_link="https://po.trade/register?aff=gbot100",
        )

    async def asyncTearDown(self) -> None:
        await self.handler.wait_idle()
        self.tmp.cleanup()

    # -------------------------------------------------------------------------
    # 1. Bot Username Resolution & Deep Link Generation
    # -------------------------------------------------------------------------
    async def test_telegram_username_retrieval_and_deep_link_generation(self) -> None:
        """Bot resolves actual username from getMe and formats deep-link without support handle."""
        bot_client = TelegramBotClient("fake-token-123")
        bot_client.call = AsyncMock(return_value={"id": 12345, "username": "ActualGoodnessBot", "is_bot": True})

        me = await bot_client.get_me()
        self.assertEqual(me.get("username"), "ActualGoodnessBot")
        self.assertEqual(bot_client.bot_username, "ActualGoodnessBot")

        # Update service with resolved username
        self.ref_service.set_bot_username(bot_client.bot_username)
        link = await self.ref_service.get_referral_link("tg:555")
        self.assertTrue(link.startswith("https://t.me/ActualGoodnessBot?start=ref_"))
        self.assertNotIn("Goodness_Forex1", link)

        # Rejection of support handle as bot username
        self.ref_service.set_bot_username("Goodness_Forex1")
        self.assertEqual(self.ref_service.get_bot_username(), "ActualGoodnessBot")

    # -------------------------------------------------------------------------
    # 2. Referral Code Parsing & Attribution
    # -------------------------------------------------------------------------
    async def test_referral_code_parsing_and_new_user_attribution(self) -> None:
        """Referral codes parsed with both ref_ and ref prefix; attribution recorded in pending state."""
        referrer_id = "tg:1001"
        code = await self.ref_service.get_or_create_code(referrer_id)

        # Test ref_ prefix
        ok1, msg1 = await self.ref_service.register_referral("tg:2001", f"ref_{code}")
        self.assertTrue(ok1)
        attr1 = await self.ref_repo.get_attribution_by_referred("tg:2001")
        self.assertIsNotNone(attr1)
        self.assertEqual(attr1.referrer_user_id, referrer_id)
        self.assertEqual(attr1.status, ReferralStatus.PENDING)

        # Test bare ref prefix
        ok2, msg2 = await self.ref_service.register_referral("tg:2002", f"ref{code}")
        self.assertTrue(ok2)
        attr2 = await self.ref_repo.get_attribution_by_referred("tg:2002")
        self.assertIsNotNone(attr2)
        self.assertEqual(attr2.referrer_user_id, referrer_id)

    # -------------------------------------------------------------------------
    # 3. Existing User & Self-Referral Protection
    # -------------------------------------------------------------------------
    async def test_existing_user_cannot_claim_referral(self) -> None:
        """An already-registered user opening a referral link cannot be attributed."""
        ref = "tg:100"
        existing_trader = "tg:200"
        code = await self.ref_service.get_or_create_code(ref)

        # Mark as existing user in subscriber store
        self.store.ensure_registered(200)

        start_update = {
            "message": {
                "message_id": 10,
                "chat": {"id": 200},
                "from": {"id": 200},
                "text": f"/start ref_{code}",
            }
        }
        await self.handler.handle_update(start_update)
        await self.handler.wait_idle()

        # No attribution created for existing user
        attr = await self.ref_repo.get_attribution_by_referred(existing_trader)
        self.assertIsNone(attr)

    async def test_self_referral_rejected(self) -> None:
        """A user cannot refer themselves."""
        uid = "tg:333"
        code = await self.ref_service.get_or_create_code(uid)

        ok, reason = await self.ref_service.register_referral(uid, f"ref_{code}")
        self.assertFalse(ok)
        self.assertIn("Self-referral is not permitted", reason)

    async def test_duplicate_referral_attribution_prevented(self) -> None:
        """Referred user cannot be re-attributed to a different referrer."""
        ref1 = "tg:ref1"
        ref2 = "tg:ref2"
        referred = "tg:referred_user"

        code1 = await self.ref_service.get_or_create_code(ref1)
        code2 = await self.ref_service.get_or_create_code(ref2)

        ok1, _ = await self.ref_service.register_referral(referred, f"ref_{code1}")
        self.assertTrue(ok1)

        ok2, reason = await self.ref_service.register_referral(referred, f"ref_{code2}")
        self.assertFalse(ok2)
        self.assertIn("already has an established referral attribution", reason)

        attr = await self.ref_repo.get_attribution_by_referred(referred)
        self.assertEqual(attr.referrer_user_id, ref1)

    # -------------------------------------------------------------------------
    # 4. New-User Onboarding Journey
    # -------------------------------------------------------------------------
    async def test_new_user_referral_start_renders_onboarding_menu(self) -> None:
        """Brand new user opening a referral link receives dedicated onboarding with registration and pairing options."""
        referrer = 8888
        new_user = 9999
        code = await self.ref_service.get_or_create_code(f"tg:{referrer}")

        start_update = {
            "message": {
                "message_id": 1,
                "chat": {"id": new_user},
                "from": {"id": new_user},
                "text": f"/start ref_{code}",
            }
        }
        await self.handler.handle_update(start_update)
        await self.handler.wait_idle()

        menus = self.client.menus(new_user)
        self.assertGreaterEqual(len(menus), 1)
        last_menu = menus[-1]
        text = last_menu.get("text", "")

        # Verify onboarding copy
        self.assertIn("Welcome to G-Bot!", text)
        self.assertIn("100 Token Welcome Reward", text)
        self.assertIn("Pocket Option", text)

        # Verify buttons: Register URL, I Already Have an Account, Main Menu
        markup = last_menu.get("markup", {})
        rows = markup.get("inline_keyboard", [])
        all_buttons = [b for r in rows for b in r]

        reg_btn = next((b for b in all_buttons if "Register on Pocket Option" in b.get("text", "")), None)
        self.assertIsNotNone(reg_btn)
        self.assertEqual(reg_btn.get("url"), "https://po.trade/register?aff=gbot100")

        pair_btn = next((b for b in all_buttons if "I Already Have an Account" in b.get("text", "")), None)
        self.assertIsNotNone(pair_btn)
        self.assertEqual(pair_btn.get("callback_data"), "at:pair")

        main_btn = next((b for b in all_buttons if "Main Menu" in b.get("text", "")), None)
        self.assertIsNotNone(main_btn)
        self.assertEqual(main_btn.get("callback_data"), "menu:main")

    # -------------------------------------------------------------------------
    # 5. Verified Connection Reward Fulfillment (100 tokens to both users)
    # -------------------------------------------------------------------------
    async def test_verified_broker_connection_rewards_both_users(self) -> None:
        """When referred user's broker session is verified, exactly 100 tokens are awarded to both users."""
        ref = "tg:ref_trader"
        referred = "tg:new_trader"
        code = await self.ref_service.get_or_create_code(ref)
        await self.ref_service.register_referral(referred, code)

        # Trigger verified broker connection
        ok, msg = await self.ref_service.qualify_and_reward_connection(
            referred, account_kind="demo", balance=10000.0, broker_uid="po_uid_12345"
        )
        self.assertTrue(ok)
        self.assertIn("fulfilled", msg)

        # Verify attribution status
        attr = await self.ref_repo.get_attribution_by_referred(referred)
        self.assertEqual(attr.status, ReferralStatus.REWARDED)
        self.assertEqual(attr.reward_amount, 100)
        self.assertIsNotNone(attr.rewarded_at)

        # Verify both token balances
        bal_ref = await self.token_service.get_balance(ref)
        bal_referred = await self.token_service.get_balance(referred)

        self.assertEqual(bal_ref.referral, 100)
        self.assertEqual(bal_referred.referral, 100)

        # Verify ledger entries
        history_ref = await self.token_service.get_transaction_history(ref)
        history_referred = await self.token_service.get_transaction_history(referred)

        ref_entry = next((e for e in history_ref if e.transaction_type == TransactionType.REFERRAL_CREDIT), None)
        self.assertIsNotNone(ref_entry)
        self.assertEqual(ref_entry.amount, 100)
        self.assertEqual(ref_entry.token_source, TokenCategory.REFERRAL)

        referred_entry = next((e for e in history_referred if e.transaction_type == TransactionType.REFERRAL_CREDIT), None)
        self.assertIsNotNone(referred_entry)
        self.assertEqual(referred_entry.amount, 100)

    # -------------------------------------------------------------------------
    # 6. Duplicate Callbacks & Reconnect Idempotency
    # -------------------------------------------------------------------------
    async def test_duplicate_pairing_callback_does_not_double_reward(self) -> None:
        """Repeated pairing callbacks or session reconnects cannot credit tokens twice."""
        ref = "tg:ref_trader2"
        referred = "tg:new_trader2"
        code = await self.ref_service.get_or_create_code(ref)
        await self.ref_service.register_referral(referred, code)

        # First verification succeeds
        ok1, _ = await self.ref_service.qualify_and_reward_connection(
            referred, account_kind="real", balance=250.0, broker_uid="po_uid_555"
        )
        self.assertTrue(ok1)

        # Second verification (e.g. reconnect, ping, duplicate callback)
        ok2, msg2 = await self.ref_service.qualify_and_reward_connection(
            referred, account_kind="real", balance=250.0, broker_uid="po_uid_555"
        )
        self.assertFalse(ok2)
        self.assertIn("already rewarded", msg2)

        # Token balances remain exactly 100
        bal_ref = await self.token_service.get_balance(ref)
        bal_referred = await self.token_service.get_balance(referred)
        self.assertEqual(bal_ref.referral, 100)
        self.assertEqual(bal_referred.referral, 100)

    # -------------------------------------------------------------------------
    # 7. Duplicate Broker Account Abuse Prevention
    # -------------------------------------------------------------------------
    async def test_duplicate_broker_account_abuse_prevention(self) -> None:
        """Multiple Telegram accounts cannot exploit the same Pocket Option broker account."""
        ref1 = "tg:ref_one"
        ref2 = "tg:ref_two"
        trader_a = "tg:trader_a"
        trader_b = "tg:trader_b"

        code1 = await self.ref_service.get_or_create_code(ref1)
        code2 = await self.ref_service.get_or_create_code(ref2)

        await self.ref_service.register_referral(trader_a, code1)
        await self.ref_service.register_referral(trader_b, code2)

        shared_broker_uid = "pocket_opt_unique_account_77777"

        # Trader A connects broker account -> succeeds
        ok_a, _ = await self.ref_service.qualify_and_reward_connection(
            trader_a, account_kind="demo", balance=1000.0, broker_uid=shared_broker_uid
        )
        self.assertTrue(ok_a)

        # Trader B connects SAME broker account under different Telegram account -> rejected
        ok_b, msg_b = await self.ref_service.qualify_and_reward_connection(
            trader_b, account_kind="demo", balance=1000.0, broker_uid=shared_broker_uid
        )
        self.assertFalse(ok_b)
        self.assertIn("Duplicate broker account", msg_b)

        # Trader B status marked rejected
        attr_b = await self.ref_repo.get_attribution_by_referred(trader_b)
        self.assertEqual(attr_b.status, ReferralStatus.REJECTED)

        # Ref2 and Trader B receive 0 tokens
        bal_ref2 = await self.token_service.get_balance(ref2)
        bal_trader_b = await self.token_service.get_balance(trader_b)
        self.assertEqual(bal_ref2.referral, 0)
        self.assertEqual(bal_trader_b.referral, 0)

    # -------------------------------------------------------------------------
    # 8. Atomic Reversal on Partial Failure
    # -------------------------------------------------------------------------
    async def test_atomic_rollback_on_partial_failure(self) -> None:
        """If crediting the referred user fails, referrer's credit is reversed atomically."""
        ref = "tg:atomic_ref"
        referred = "tg:atomic_referred"
        code = await self.ref_service.get_or_create_code(ref)
        await self.ref_service.register_referral(referred, code)

        original_credit = self.token_service.credit_referral_tokens

        async def failing_credit(user_id: str, amount: int, key: str, meta: dict | None = None):
            if user_id == referred:
                raise RuntimeError("Simulated database failure on referred credit")
            return await original_credit(user_id, amount, key, meta=meta)

        self.token_service.credit_referral_tokens = failing_credit

        ok, msg = await self.ref_service.qualify_and_reward_connection(
            referred, account_kind="demo", balance=500.0, broker_uid="uid_atomic_999"
        )
        self.assertFalse(ok)
        self.assertIn("Failed to credit referred user", msg)

        # Referrer token balance should be 0 (reversed)
        bal_ref = await self.token_service.get_balance(ref)
        self.assertEqual(bal_ref.referral, 0)

        # Attribution remains qualified/pending, not rewarded
        attr = await self.ref_repo.get_attribution_by_referred(referred)
        self.assertNotEqual(attr.status, ReferralStatus.REWARDED)

    # -------------------------------------------------------------------------
    # 9. Referral Dashboard Accuracy
    # -------------------------------------------------------------------------
    async def test_referral_dashboard_reflects_counts_and_reward_state(self) -> None:
        """Referral dashboard distinguishes pending, connected, rewarded, and shows earned tokens."""
        ref = "tg:dashboard_ref"
        referred_pending = "tg:user_p"
        referred_rewarded = "tg:user_r"

        code = await self.ref_service.get_or_create_code(ref)
        await self.ref_service.register_referral(referred_pending, code)
        await self.ref_service.register_referral(referred_rewarded, code)

        # Qualify and reward one
        await self.ref_service.qualify_and_reward_connection(
            referred_rewarded, account_kind="demo", balance=1000.0, broker_uid="dash_uid_1"
        )

        stats = await self.ref_service.get_referral_stats(ref)
        self.assertEqual(stats["total"], 2)
        self.assertEqual(stats["pending"], 1)
        self.assertEqual(stats["rewarded"], 1)
        self.assertEqual(stats["earned_tokens"], 100)
        self.assertGreaterEqual(len(stats["recent"]), 2)


if __name__ == "__main__":
    unittest.main()
