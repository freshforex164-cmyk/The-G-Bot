"""Test suite for G-Bot Feature-Based Entitlements and Auto-Trade Access Control."""
from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from entitlements.config import EntitlementConfig
from entitlements.models import EntitlementStatus, Feature, UserEntitlement
from entitlements.repository import InMemoryEntitlementRepository
from entitlements.service import EntitlementService
from tokens.repository import InMemoryTokenRepository
from tokens.service import TokenService


class EntitlementsTestSuite(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.token_repo = InMemoryTokenRepository()
        self.token_service = TokenService(self.token_repo)
        self.ent_repo = InMemoryEntitlementRepository()
        self.config = EntitlementConfig(demo_free=True, signals_free=True, real_min_tokens=10)
        self.ent_service = EntitlementService(self.ent_repo, self.token_service, self.config)

    # -------------------------------------------------------------
    # 1. Feature Access Defaults (Demo & Signals)
    # -------------------------------------------------------------
    async def test_demo_and_signals_free_by_default(self) -> None:
        """Demo auto-trade and signal mode are accessible without tokens or paywalls."""
        res_demo = await self.ent_service.check_access("tg:101", Feature.AUTO_TRADE_DEMO)
        self.assertTrue(res_demo.allowed)

        res_sig = await self.ent_service.check_access("tg:101", Feature.SIGNALS)
        self.assertTrue(res_sig.allowed)

    # -------------------------------------------------------------
    # 2. Real Auto-Trade Access & Token Requirements
    # -------------------------------------------------------------
    async def test_real_autotrade_allowed_when_tokens_sufficient(self) -> None:
        """Real Auto-Trade is permitted when user has at least the required token balance (10 tokens)."""
        uid = "tg:funded_user"
        # Initial grant gives 100 free tokens
        await self.token_service.get_balance(uid)
        res = await self.ent_service.check_access(uid, Feature.AUTO_TRADE_REAL)
        self.assertTrue(res.allowed)

    async def test_real_autotrade_denied_with_replenishment_when_tokens_exhausted(self) -> None:
        """When tokens are below the minimum threshold, access is denied with a replenishment prompt."""
        uid = "tg:empty_user"
        await self.token_service.grant_daily_tokens(uid)
        bal = await self.token_service.get_balance(uid)
        await self.token_service.adjust_tokens(uid, daily_delta=-bal.daily_free, idempotency_key="drain_test")

        res = await self.ent_service.check_access(uid, Feature.AUTO_TRADE_REAL)
        self.assertFalse(res.allowed)
        self.assertTrue(res.requires_replenishment)
        self.assertEqual(res.suggested_package_id, "starter")

    # -------------------------------------------------------------
    # 3. Explicit Subscriptions, Expiry, and Suspensions
    # -------------------------------------------------------------
    async def test_active_and_expired_entitlements(self) -> None:
        """Time-limited feature entitlement grants access until expired_at passes."""
        uid = "tg:sub_user"
        # Drain tokens
        await self.token_service.grant_daily_tokens(uid)
        bal = await self.token_service.get_balance(uid)
        await self.token_service.adjust_tokens(uid, daily_delta=-bal.daily_free, idempotency_key="drain_sub")

        # Active grant allows access despite 0 tokens
        active_ent = UserEntitlement(
            id=None,
            user_id=uid,
            feature=Feature.AUTO_TRADE_REAL,
            status=EntitlementStatus.ACTIVE,
            expires_at=datetime.now(timezone.utc) + timedelta(days=7),
        )
        await self.ent_repo.save_entitlement(active_ent)
        res_active = await self.ent_service.check_access(uid, Feature.AUTO_TRADE_REAL)
        self.assertTrue(res_active.allowed)

        # Expired grant falls back to token balance check (which is 0)
        expired_ent = UserEntitlement(
            id=None,
            user_id=uid,
            feature=Feature.AUTO_TRADE_REAL,
            status=EntitlementStatus.ACTIVE,
            expires_at=datetime.now(timezone.utc) - timedelta(minutes=5),
        )
        await self.ent_repo.save_entitlement(expired_ent)
        res_expired = await self.ent_service.check_access(uid, Feature.AUTO_TRADE_REAL)
        self.assertFalse(res_expired.allowed)

    async def test_suspended_user_is_denied_all_features(self) -> None:
        """Suspended accounts are blocked from feature access."""
        uid = "tg:suspended_user"
        await self.ent_repo.set_user_suspended(uid, True)
        res = await self.ent_service.check_access(uid, Feature.AUTO_TRADE_REAL)
        self.assertFalse(res.allowed)
        self.assertIn("suspended", res.reason.lower())


if __name__ == "__main__":
    unittest.main()
