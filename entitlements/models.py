"""Domain models and feature definitions for G-Bot Entitlements."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any


class Feature:
    AUTO_TRADE_REAL = "auto_trade_real"
    AUTO_TRADE_DEMO = "auto_trade_demo"
    SIGNALS = "signals"
    LABORATORY = "laboratory"


class EntitlementStatus:
    ACTIVE = "active"
    EXPIRED = "expired"
    REVOKED = "revoked"
    SUSPENDED = "suspended"


@dataclass
class UserEntitlement:
    id: int | None
    user_id: str
    feature: str
    status: str = EntitlementStatus.ACTIVE
    expires_at: datetime | None = None
    package_id: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @property
    def is_active(self) -> bool:
        if self.status != EntitlementStatus.ACTIVE:
            return False
        if self.expires_at is not None:
            return datetime.now(timezone.utc) <= self.expires_at
        return True


@dataclass(frozen=True)
class AccessResult:
    allowed: bool
    reason: str
    feature: str
    requires_replenishment: bool = False
    suggested_package_id: str | None = None
