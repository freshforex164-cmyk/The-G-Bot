"""Test suite for G-Bot Referral Tracking, Attribution, and Safe Qualification."""
from __future__ import annotations

import unittest

from referrals.config import ReferralConfig
from referrals.models import ReferralStatus
from referrals.repository import InMemoryReferralRepository
from referrals.service import ReferralService
from tokens.repository import InMemoryTokenRepository
from tokens.service import TokenService


class ReferralsTestSuite(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.token_repo = InMemoryTokenRepository()
        self.token_service = TokenService(self.token_repo)
        self.ref_repo = InMemoryReferralRepository()
        # Default: rewards disabled until admin provides commercial policy
        self.config = ReferralConfig(
            rewards_enabled=False,
            reward_tokens=0,
            min_qualifying_amount=0.0,
            bot_username="Goodness_GBot",
        )
        self.ref_service = ReferralService(self.ref_repo, self.token_service, self.config)

    # -------------------------------------------------------------
    # 1. Secure Random Code Generation
    # -------------------------------------------------------------
    async def test_referral_code_is_secure_random_not_telegram_id(self) -> None:
        """Referral codes must be cryptographically generated random strings, never raw Telegram IDs."""
        uid = "tg:987654321"
        code1 = await self.ref_service.get_or_create_code(uid)
        self.assertNotIn("987654321", code1)
        self.assertGreaterEqual(len(code1), 8)

        # Idempotent retrieval returns same code
        code2 = await self.ref_service.get_or_create_code(uid)
        self.assertEqual(code1, code2)

    async def test_referral_deep_link_format(self) -> None:
        """Deep link uses bot username and start=ref_<code> parameter."""
        link = await self.ref_service.get_referral_link("tg:101")
        self.assertTrue(link.startswith("https://t.me/Goodness_GBot?start=ref_"))

    # -------------------------------------------------------------
    # 2. Attribution Anti-Fraud Controls
    # -------------------------------------------------------------
    async def test_self_referral_prevented(self) -> None:
        """A user cannot attribute a referral to themselves."""
        uid = "tg:111"
        code = await self.ref_service.get_or_create_code(uid)
        ok, reason = await self.ref_service.register_referral(uid, f"ref_{code}")
        self.assertFalse(ok)
        self.assertIn("Self-referral", reason)

    async def test_duplicate_referral_attribution_prevented(self) -> None:
        """A referred user can only be attributed once, preserving the original valid referrer."""
        ref1 = "tg:ref1"
        ref2 = "tg:ref2"
        trader = "tg:trader_user"

        code1 = await self.ref_service.get_or_create_code(ref1)
        code2 = await self.ref_service.get_or_create_code(ref2)

        # First registration succeeds
        ok1, _ = await self.ref_service.register_referral(trader, f"ref_{code1}")
        self.assertTrue(ok1)

        # Second registration with another referrer is rejected
        ok2, reason2 = await self.ref_service.register_referral(trader, f"ref_{code2}")
        self.assertFalse(ok2)
        self.assertIn("established referral", reason2)

        # Confirm original relationship is preserved
        attr = await self.ref_repo.get_attribution_by_referred(trader)
        self.assertEqual(attr.referrer_user_id, ref1)

    # -------------------------------------------------------------
    # 3. Qualification & Reward Engine
    # -------------------------------------------------------------
    async def test_qualification_without_rewards_when_policy_disabled(self) -> None:
        """When referral rewards are disabled (default), qualifying purchase updates status without awarding tokens."""
        ref = "tg:referrer"
        trader = "tg:new_trader"
        code = await self.ref_service.get_or_create_code(ref)
        await self.ref_service.register_referral(trader, code)

        # Trader completes purchase
        qualified = await self.ref_service.qualify_and_reward_referral(trader, "tx_qual_1", 1500.0)
        self.assertTrue(qualified)

        attr = await self.ref_repo.get_attribution_by_referred(trader)
        self.assertEqual(attr.status, ReferralStatus.QUALIFIED)
        self.assertEqual(attr.reward_amount, 0)

        # Referrer did not receive unconfigured tokens
        bal = await self.token_service.get_balance(ref)
        self.assertEqual(bal.referral, 0)

    async def test_qualification_credits_reward_tokens_when_policy_enabled(self) -> None:
        """When commercial policy is enabled with reward tokens, referrer is credited through TokenService."""
        active_config = ReferralConfig(rewards_enabled=True, reward_tokens=50)
        service = ReferralService(self.ref_repo, self.token_service, active_config)

        ref = "tg:referrer_active"
        trader = "tg:trader_active"
        code = await service.get_or_create_code(ref)
        await service.register_referral(trader, code)

        qualified = await service.qualify_and_reward_referral(trader, "tx_qual_2", 2500.0)
        self.assertTrue(qualified)

        attr = await self.ref_repo.get_attribution_by_referred(trader)
        self.assertEqual(attr.status, ReferralStatus.REWARDED)
        self.assertEqual(attr.reward_amount, 50)

        # Referrer token ledger reflects referral credit
        bal = await self.token_service.get_balance(ref)
        self.assertEqual(bal.referral, 50)

        # Duplicate qualification attempt is ignored (idempotent)
        dup = await service.qualify_and_reward_referral(trader, "tx_qual_2", 2500.0)
        self.assertFalse(dup)
        bal_dup = await self.token_service.get_balance(ref)
        self.assertEqual(bal_dup.referral, 50)

    async def test_referral_stats_returns_genuine_counts(self) -> None:
        """Referral statistics display real database counts and zero fabricated data."""
        ref = "tg:stat_user"
        stats = await self.ref_service.get_referral_stats(ref)
        self.assertEqual(stats["total"], 0)
        self.assertEqual(stats["pending"], 0)
        self.assertEqual(stats["qualified"], 0)
        self.assertEqual(stats["rewarded"], 0)
        self.assertEqual(stats["earned_tokens"], 0)
        self.assertFalse(stats["reward_policy_active"])


if __name__ == "__main__":
    unittest.main()
