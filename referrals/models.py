"""Domain models and status definitions for the G-Bot Referral System."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any


class ReferralStatus:
    PENDING = "pending"
    QUALIFIED = "qualified"
    CONNECTED = "connected"
    REWARDED = "rewarded"
    REJECTED = "rejected"


@dataclass
class ReferralCode:
    user_id: str
    code: str
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


@dataclass
class ReferralAttribution:
    id: int | None
    referrer_user_id: str
    referred_user_id: str
    referral_code: str
    status: str = ReferralStatus.PENDING
    qualifying_transaction_ref: str | None = None
    reward_amount: int = 0
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    qualified_at: datetime | None = None
    rewarded_at: datetime | None = None
    meta: dict[str, Any] = field(default_factory=dict)
