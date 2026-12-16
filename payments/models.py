"""Domain models and value objects for G-Bot Payment Operations."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any


class PaymentStatus:
    PENDING = "pending"
    PROCESSING = "processing"
    SUCCESSFUL = "successful"
    FAILED = "failed"
    CANCELLED = "cancelled"
    EXPIRED = "expired"
    REFUNDED = "refunded"
    DISPUTED = "disputed"


@dataclass(frozen=True)
class CheckoutRequest:
    user_id: str
    package_id: str
    amount: float
    currency: str
    email: str | None = None
    callback_url: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CheckoutResponse:
    checkout_url: str
    reference: str
    access_code: str | None = None
    provider: str = "paystack"
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class TransactionVerification:
    reference: str
    status: str
    amount: float
    currency: str
    provider: str
    raw_data: dict[str, Any] = field(default_factory=dict)

    @property
    def is_successful(self) -> bool:
        return self.status == PaymentStatus.SUCCESSFUL


@dataclass
class PaymentTransaction:
    id: int | None
    reference: str
    provider: str
    user_id: str
    package_id: str
    amount: float
    currency: str
    status: str = PaymentStatus.PENDING
    token_amount: int = 0
    token_fulfilled: bool = False
    checkout_url: str = ""
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    verified_at: datetime | None = None
    fulfilled_at: datetime | None = None
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "reference": self.reference,
            "provider": self.provider,
            "user_id": self.user_id,
            "package_id": self.package_id,
            "amount": self.amount,
            "currency": self.currency,
            "status": self.status,
            "token_amount": self.token_amount,
            "token_fulfilled": self.token_fulfilled,
            "checkout_url": self.checkout_url,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "verified_at": self.verified_at.isoformat() if self.verified_at else None,
            "fulfilled_at": self.fulfilled_at.isoformat() if self.fulfilled_at else None,
            "meta": self.meta,
        }


@dataclass
class WebhookEventLog:
    id: int | None
    event_id: str
    provider: str
    event_type: str
    reference: str
    raw_payload: dict[str, Any] = field(default_factory=dict)
    processed: bool = False
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
