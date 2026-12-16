"""Entitlement Service for centralized feature-based access authorization."""
from __future__ import annotations

import logging
from typing import Any

from tokens.admin import is_admin_user

from .config import EntitlementConfig
from .models import AccessResult, Feature
from .repository import EntitlementRepository

logger = logging.getLogger("gbot.entitlements.service")


class EntitlementService:
    def __init__(
        self,
        repo: EntitlementRepository,
        token_service: Any,
        config: EntitlementConfig,
    ) -> None:
        self.repo = repo
        self.token_service = token_service
        self.config = config

    async def check_access(
        self, user_id: str, feature: str, context: dict[str, Any] | None = None
    ) -> AccessResult:
        """Evaluate server-side whether a user has permission to access a specific G-Bot feature."""
        # Check administrative override
        if self.config.allow_admin_bypass and is_admin_user(user_id):
            return AccessResult(allowed=True, reason="Administrator access granted", feature=feature)

        # Check account suspension
        if await self.repo.is_user_suspended(user_id):
            return AccessResult(allowed=False, reason="Account is currently suspended", feature=feature)

        # Demo Auto-Trade rule
        if feature == Feature.AUTO_TRADE_DEMO:
            if self.config.demo_free:
                return AccessResult(allowed=True, reason="Demo auto-trade is free", feature=feature)

        # Signals rule
        if feature == Feature.SIGNALS:
            if self.config.signals_free:
                return AccessResult(allowed=True, reason="Signals access is currently enabled", feature=feature)

        # Real Auto-Trade rule
        if feature == Feature.AUTO_TRADE_REAL:
            # First check explicit time-limited or permanent feature entitlement
            ent = await self.repo.get_entitlement(user_id, feature)
            if ent is not None and ent.is_active:
                return AccessResult(allowed=True, reason="Active entitlement subscription", feature=feature)

            # Check token balance requirement
            min_tokens = self.config.real_min_tokens
            bal = await self.token_service.get_balance(user_id)
            if bal.total_available >= min_tokens:
                return AccessResult(
                    allowed=True,
                    reason=f"Sufficient token balance ({bal.total_available} available)",
                    feature=feature,
                )

            return AccessResult(
                allowed=False,
                reason=f"Real Auto-Trade requires at least {min_tokens} tokens ({bal.total_available} currently available).",
                feature=feature,
                requires_replenishment=True,
                suggested_package_id="starter",
            )

        # Default: allow if not explicitly restricted
        return AccessResult(allowed=True, reason="Default feature access", feature=feature)
