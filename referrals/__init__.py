"""G-Bot Referral Programme Package."""
from __future__ import annotations

from .config import ReferralConfig, load_referral_config
from .models import ReferralAttribution, ReferralCode, ReferralStatus
from .repository import (
    InMemoryReferralRepository,
    PostgresReferralRepository,
    ReferralRepository,
)
from .service import ReferralService

__all__ = [
    "InMemoryReferralRepository",
    "PostgresReferralRepository",
    "ReferralAttribution",
    "ReferralCode",
    "ReferralConfig",
    "ReferralRepository",
    "ReferralService",
    "ReferralStatus",
    "load_referral_config",
]
