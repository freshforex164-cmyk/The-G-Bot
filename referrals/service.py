"""Referral Programme service managing attribution, validation, and reward qualification."""
from __future__ import annotations

import logging
import os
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

    def set_bot_username(self, username: str) -> None:
        clean = username.strip().lstrip("@")
        if clean and clean.lower() not in ("goodness_forex1", "goodnessforex1"):
            self.config.bot_username = clean

    def get_bot_username(self) -> str:
        return self.config.bot_username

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

    def get_pocket_option_registration_url(self) -> str:
        """Return runtime administrator-configured Pocket Option registration link."""
        env_po = os.environ.get("POCKET_OPTION_REGISTRATION_URL", "").strip()
        if env_po:
            return env_po
        cfg_po = getattr(self.config, "pocket_option_registration_url", "").strip()
        if cfg_po:
            return cfg_po
        return (
            os.environ.get("REFERRAL_LINK", "").strip()
            or os.environ.get("POCKET_OPTION_AFFILIATE_URL", "").strip()
            or ""
        )

    def build_invitation_message(self, personal_link: str, pocket_option_url: str | None = None) -> str:
        """Format referral invitation message containing personal referral link and Pocket Option registration link."""
        po_url = (
            pocket_option_url
            if pocket_option_url is not None
            else self.get_pocket_option_registration_url()
        ).strip()
        if po_url:
            return (
                "🚀 Join me on G-Bot!\n\n"
                "Use my referral link to join and get started:\n\n"
                f"{personal_link}\n\n"
                "👇 Create a Pocket Option account here:\n\n"
                f"{po_url}"
            )
        return (
            "🚀 Join me on G-Bot!\n\n"
            "Use my referral link to join and get started:\n\n"
            f"{personal_link}"
        )

    async def get_referral_invitation(self, user_id: str, bot_username: str | None = None) -> str:
        """Generate formatted referral invitation message for a user."""
        link = await self.get_referral_link(user_id, bot_username=bot_username)
        return self.build_invitation_message(link)

    async def get_referral_link(self, user_id: str, bot_username: str | None = None) -> str:
        """Generate Telegram deep-link for the user using the actual bot username."""
        code = await self.get_or_create_code(user_id)
        uname = (bot_username or self.config.bot_username).strip().lstrip("@")
        if not uname or uname.lower() in ("goodness_forex1", "goodnessforex1"):
            uname = "Goodness_GBot"
        return f"https://t.me/{uname}?start=ref_{code}"

    async def register_referral(
        self, referred_user_id: str, raw_payload: str, *, is_existing_user: bool = False
    ) -> tuple[bool, str]:
        """Validate and record referral attribution from /start payload."""
        code = raw_payload.strip().lower()
        if code.startswith("ref_"):
            code = code[4:]
        elif code.startswith("ref"):
            code = code[3:]

        if not code:
            return False, "Empty referral code"

        # Anti-fraud constraint: Existing users cannot claim referral attribution
        if is_existing_user:
            logger.info("Rejected referral attribution: %s is an existing user", referred_user_id)
            return False, "Existing users cannot claim a referral link"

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

    async def qualify_and_reward_connection(
        self,
        user_id: str,
        account_kind: str = "demo",
        *,
        balance: float | None = None,
        broker_uid: str | None = None,
    ) -> tuple[bool, str]:
        """Qualify a pending referral upon verified broker connection and credit 100 tokens to both users."""
        norm_user_id = str(user_id)
        if norm_user_id.isdigit():
            norm_user_id = f"tg:{norm_user_id}"

        attr = await self.repo.get_attribution_by_referred(norm_user_id)
        if attr is None:
            return False, "No referral attribution found"

        if attr.status == ReferralStatus.REWARDED:
            return False, "Referral already rewarded"

        # Anti-abuse: check whether this broker account has already been rewarded for another user
        if broker_uid:
            clean_broker_uid = str(broker_uid).strip()
            if clean_broker_uid and await self.repo.is_broker_uid_rewarded(clean_broker_uid, exclude_user_id=norm_user_id):
                logger.warning(
                    "Rejected referral reward: broker account %s already claimed for referral reward",
                    clean_broker_uid,
                )
                attr.status = ReferralStatus.REJECTED
                attr.meta["rejection_reason"] = "duplicate_broker_account"
                attr.meta["rejected_broker_uid"] = clean_broker_uid
                await self.repo.update_attribution(attr)
                return False, "Duplicate broker account not eligible for reward"

        now_dt = datetime.now(timezone.utc)
        attr.qualified_at = now_dt

        # If commercial policy rewards are disabled, mark connected/qualified without minting tokens
        if not self.config.rewards_enabled or self.config.reward_tokens <= 0:
            attr.status = ReferralStatus.QUALIFIED
            attr.reward_amount = 0
            attr.meta.update({
                "broker_kind": account_kind,
                "broker_uid": broker_uid,
                "verified_balance": balance,
            })
            await self.repo.update_attribution(attr)
            return True, "Referral qualified (rewards policy inactive)"

        reward_amt = self.config.reward_tokens  # default 100
        key_referrer = f"ref_reward_referrer_{attr.referrer_user_id}_{attr.referred_user_id}"
        key_referred = f"ref_reward_referred_{attr.referrer_user_id}_{attr.referred_user_id}"

        meta_base = {
            "broker_kind": account_kind,
            "broker_uid": broker_uid,
            "verified_balance": balance,
            "qualifying_event": "broker_connection_verified",
        }

        # Transaction-safe atomic fulfillment: both users or neither
        try:
            # 1. Credit referring user
            await self.token_service.credit_referral_tokens(
                attr.referrer_user_id,
                reward_amt,
                key_referrer,
                meta={**meta_base, "role": "referrer", "referred_user_id": attr.referred_user_id},
            )
        except Exception as exc:
            logger.error("Failed to credit referral tokens to referrer %s: %s", attr.referrer_user_id, exc)
            attr.status = ReferralStatus.QUALIFIED
            await self.repo.update_attribution(attr)
            return False, f"Failed to credit referrer: {exc}"

        try:
            # 2. Credit referred user
            await self.token_service.credit_referral_tokens(
                attr.referred_user_id,
                reward_amt,
                key_referred,
                meta={**meta_base, "role": "referred", "referrer_user_id": attr.referrer_user_id},
            )
        except Exception as exc:
            logger.error("Failed to credit referral tokens to referred %s: %s; reversing referrer credit", attr.referred_user_id, exc)
            # Reversal for atomic safety
            try:
                await self.token_service.adjust_tokens(
                    attr.referrer_user_id,
                    referral_delta=-reward_amt,
                    idempotency_key=f"reversal_{key_referrer}",
                    reason="Atomic rollback of partial referral fulfillment",
                )
            except Exception as rev_exc:
                logger.error("Failed rollback adjustment for %s: %s", attr.referrer_user_id, rev_exc)
            attr.status = ReferralStatus.QUALIFIED
            await self.repo.update_attribution(attr)
            return False, f"Failed to credit referred user: {exc}"

        # 3. Mark attribution as successfully rewarded
        attr.status = ReferralStatus.REWARDED
        attr.reward_amount = reward_amt
        attr.rewarded_at = now_dt
        attr.meta.update({
            **meta_base,
            "reward_amount_each": reward_amt,
            "idempotency_key_referrer": key_referrer,
            "idempotency_key_referred": key_referred,
        })
        await self.repo.update_attribution(attr)
        logger.info(
            "Atomic referral reward fulfilled: %d tokens to %s and %d tokens to %s",
            reward_amt,
            attr.referrer_user_id,
            reward_amt,
            attr.referred_user_id,
        )
        return True, "Referral rewards fulfilled successfully"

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

    async def get_referral_history(self, user_id: str, *, limit: int = 5) -> list[dict[str, Any]]:
        attributions = await self.repo.list_attributions_by_referrer(user_id, limit=limit)
        return [
            {
                "referred_user_id": a.referred_user_id,
                "status": a.status,
                "reward_amount": a.reward_amount,
                "created_at": a.created_at,
                "rewarded_at": a.rewarded_at,
            }
            for a in attributions
        ]

    async def get_referral_stats(self, user_id: str) -> dict[str, Any]:
        """Return genuine user-facing referral statistics."""
        code = await self.get_or_create_code(user_id)
        link = await self.get_referral_link(user_id)
        counts = await self.repo.count_attributions_by_referrer(user_id)
        recent = await self.get_referral_history(user_id, limit=5)
        po_url = self.get_pocket_option_registration_url()
        invitation_message = self.build_invitation_message(link, po_url)
        return {
            "code": code,
            "link": link,
            "pocket_option_registration_url": po_url,
            "pocket_option_url": po_url,
            "invitation_message": invitation_message,
            "share_message": invitation_message,
            "total": counts["total"],
            "pending": counts["pending"],
            "qualified": counts["qualified"],
            "connected": counts.get("connected", counts["qualified"]),
            "rewarded": counts["rewarded"],
            "earned_tokens": counts["earned_tokens"],
            "rewards_enabled": self.config.rewards_enabled,
            "reward_policy_active": self.config.rewards_enabled and self.config.reward_tokens > 0,
            "recent": recent,
        }
