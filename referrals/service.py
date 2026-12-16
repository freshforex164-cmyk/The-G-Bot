"""Referral Programme service managing attribution, validation, and reward qualification."""
from __future__ import annotations

import logging
import secrets
from datetime import datetime, timezone
from typing import Any

from .config import ReferralConfig
from .models import ReferralAttribution, ReferralCode, ReferralStatus
from .repository import ReferralRepository

logger = logging.getLogger("gbot.referrals.service")


class ReferralService:
    def __init__(
        self,
        repo: ReferralRepository,
        token_service: Any,
        config: ReferralConfig,
    ) -> None:
        self.repo = repo
        self.token_service = token_service
        self.config = config

    async def get_or_create_code(self, user_id: str) -> str:
        """Retrieve existing referral code or generate a secure random code (never raw Telegram IDs)."""
        existing = await self.repo.get_code_by_user_id(user_id)
        if existing is not None:
            return existing.code

        # Generate 8-character cryptographically secure hex code
        code = secrets.token_hex(4).lower()
        ref_code = ReferralCode(user_id=user_id, code=code, created_at=datetime.now(timezone.utc))
        await self.repo.save_code(ref_code)
        return code

    async def get_referral_link(self, user_id: str) -> str:
        """Generate Telegram deep-link for the user."""
        code = await self.get_or_create_code(user_id)
        return f"https://t.me/{self.config.bot_username}?start=ref_{code}"

    async def register_referral(self, referred_user_id: str, raw_payload: str) -> tuple[bool, str]:
        """Validate and record referral attribution from /start payload."""
        code = raw_payload.strip().lower()
        if code.startswith("ref_"):
            code = code[4:]
        elif code.startswith("ref"):
            code = code[3:]

        if not code:
            return False, "Empty referral code"

        referrer_id = await self.repo.get_user_id_by_code(code)
        if referrer_id is None:
            return False, "Invalid referral code"

        # Anti-fraud constraint 1: Prevent self-referral
        if referrer_id == referred_user_id:
            logger.warning("Rejected self-referral attempt by %s", referred_user_id)
            return False, "Self-referral is not permitted"

        # Anti-fraud constraint 2: Preserve original referral relationship, reject duplicate attribution
        existing = await self.repo.get_attribution_by_referred(referred_user_id)
        if existing is not None:
            logger.info("User %s already has referral attribution to %s", referred_user_id, existing.referrer_user_id)
            return False, "User already has an established referral attribution"

        attr = ReferralAttribution(
            id=None,
            referrer_user_id=referrer_id,
            referred_user_id=referred_user_id,
            referral_code=code,
            status=ReferralStatus.PENDING,
            created_at=datetime.now(timezone.utc),
        )
        await self.repo.create_attribution(attr)
        logger.info("Recorded referral attribution: %s -> %s (code: %s)", referrer_id, referred_user_id, code)
        return True, "Referral attributed successfully"

    async def qualify_and_reward_referral(
        self, referred_user_id: str, transaction_ref: str, package_amount: float
    ) -> bool:
        """Qualify a pending referral upon verified payment and credit reward tokens if configured."""
        attr = await self.repo.get_attribution_by_referred(referred_user_id)
        if attr is None:
            return False

        if attr.status in (ReferralStatus.QUALIFIED, ReferralStatus.REWARDED):
            return False  # Already qualified/rewarded, idempotent guard

        now_dt = datetime.now(timezone.utc)
        attr.qualifying_transaction_ref = transaction_ref
        attr.qualified_at = now_dt

        # Only distribute rewards if commercial policy is explicitly enabled and configured
        if self.config.rewards_enabled and self.config.reward_tokens > 0:
            reward_amt = self.config.reward_tokens
            idempotency_key = f"ref_reward_{attr.referrer_user_id}_{attr.referred_user_id}_{transaction_ref}"
            try:
                meta = {
                    "referred_user_id": referred_user_id,
                    "qualifying_transaction_ref": transaction_ref,
                    "package_amount": package_amount,
                }
                await self.token_service.credit_referral_tokens(
                    attr.referrer_user_id, reward_amt, idempotency_key, meta=meta
                )
                attr.status = ReferralStatus.REWARDED
                attr.reward_amount = reward_amt
                attr.rewarded_at = now_dt
                logger.info(
                    "Credited %d referral tokens to %s for referral of %s",
                    reward_amt,
                    attr.referrer_user_id,
                    referred_user_id,
                )
            except Exception as exc:
                logger.error("Failed to credit referral tokens for %s: %s", attr.referrer_user_id, exc)
                attr.status = ReferralStatus.QUALIFIED
                attr.reward_amount = 0
        else:
            # Policy not yet enabled: mark qualified without manufacturing token rewards
            attr.status = ReferralStatus.QUALIFIED
            attr.reward_amount = 0

        await self.repo.update_attribution(attr)
        return True

    async def get_referral_stats(self, user_id: str) -> dict[str, Any]:
        """Return genuine user-facing referral statistics."""
        code = await self.get_or_create_code(user_id)
        link = await self.get_referral_link(user_id)
        counts = await self.repo.count_attributions_by_referrer(user_id)
        return {
            "code": code,
            "link": link,
            "total": counts["total"],
            "pending": counts["pending"],
            "qualified": counts["qualified"],
            "rewarded": counts["rewarded"],
            "earned_tokens": counts["earned_tokens"],
            "rewards_enabled": self.config.rewards_enabled,
            "reward_policy_active": self.config.rewards_enabled and self.config.reward_tokens > 0,
        }
