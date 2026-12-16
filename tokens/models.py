"""Domain models and exceptions for the Token Entitlement and Ledger System."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any


class TokenCategory:
    DAILY_FREE = "daily_free"
    PURCHASED = "purchased"
    REFERRAL = "referral"
    MIXED = "mixed"


class ReservationStatus:
    PENDING = "pending"
    FINALIZED = "finalized"
    RELEASED = "released"


class TransactionType:
    DAILY_GRANT = "daily_grant"
    DAILY_EXPIRY = "daily_expiry"
    RESERVATION_CREATED = "reservation_created"
    RESERVATION_FINALIZED = "reservation_finalized"
    RESERVATION_RELEASED = "reservation_released"
    PURCHASE_CREDIT = "purchase_credit"
    REFERRAL_CREDIT = "referral_credit"
    REFUND = "refund"
    REVERSAL = "reversal"
    ADMIN_ADJUSTMENT = "admin_adjustment"


class ReconciliationOutcome:
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    UNCERTAIN = "uncertain"


# Custom Exceptions
class TokenError(Exception):
    """Base exception for token entitlement operations."""


class InsufficientTokensError(TokenError):
    """Raised when available token balance is less than requested amount."""

    def __init__(self, message: str, required: int = 0, available: int = 0):
        super().__init__(message)
        self.required = required
        self.available = available


class ReservationNotFoundError(TokenError):
    """Raised when a reservation does not exist for the given sequence ID."""


class ReservationStateError(TokenError):
    """Raised when an illegal state transition is requested on a reservation."""


class DuplicateReservationError(TokenError):
    """Raised when attempting to create a reservation for an already reserved sequence."""


@dataclass(frozen=True)
class TokenBalance:
    user_id: str
    daily_free: int = 0
    purchased: int = 0
    referral: int = 0
    last_daily_grant_date: date | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None

    def __post_init__(self):
        if self.daily_free < 0 or self.purchased < 0 or self.referral < 0:
            raise ValueError("Token balances cannot be negative")

    @property
    def total_available(self) -> int:
        return self.daily_free + self.purchased + self.referral

    def to_dict(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "daily_free": self.daily_free,
            "purchased": self.purchased,
            "referral": self.referral,
            "total_available": self.total_available,
            "last_daily_grant_date": self.last_daily_grant_date.isoformat() if self.last_daily_grant_date else None,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


@dataclass(frozen=True)
class TokenReservation:
    id: int | None
    user_id: str
    sequence_id: str
    amount: int
    daily_free_amount: int
    purchased_amount: int
    referral_amount: int
    status: str  # 'pending', 'finalized', 'released'
    created_at: datetime
    updated_at: datetime
    finalized_at: datetime | None = None
    released_at: datetime | None = None
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "user_id": self.user_id,
            "sequence_id": self.sequence_id,
            "amount": self.amount,
            "daily_free_amount": self.daily_free_amount,
            "purchased_amount": self.purchased_amount,
            "referral_amount": self.referral_amount,
            "status": self.status,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
            "finalized_at": self.finalized_at.isoformat() if self.finalized_at else None,
            "released_at": self.released_at.isoformat() if self.released_at else None,
            "meta": self.meta,
        }


@dataclass(frozen=True)
class LedgerEntry:
    id: int | None
    user_id: str
    transaction_type: str
    amount: int
    token_source: str
    daily_free_delta: int
    purchased_delta: int
    referral_delta: int
    sequence_id: str | None
    idempotency_key: str
    created_at: datetime
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "user_id": self.user_id,
            "transaction_type": self.transaction_type,
            "amount": self.amount,
            "token_source": self.token_source,
            "daily_free_delta": self.daily_free_delta,
            "purchased_delta": self.purchased_delta,
            "referral_delta": self.referral_delta,
            "sequence_id": self.sequence_id,
            "idempotency_key": self.idempotency_key,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "meta": self.meta,
        }
