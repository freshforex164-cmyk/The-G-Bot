"""Abstract Payment Provider interface and exceptions."""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from .models import CheckoutRequest, CheckoutResponse, TransactionVerification


class PaymentProviderError(Exception):
    """Base exception for payment provider operations."""


class InvalidWebhookSignatureError(PaymentProviderError):
    """Raised when an incoming webhook request has an invalid or forged signature."""


class ProviderUnavailableError(PaymentProviderError):
    """Raised when payment operations are attempted without active provider credentials."""


class PaymentProvider(ABC):
    """Provider-independent interface for G-Bot payment processing."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Return the lowercase name of the provider (e.g. 'paystack', 'stripe')."""

    @property
    @abstractmethod
    def is_available(self) -> bool:
        """Return True if credentials are configured and the provider is operational."""

    @abstractmethod
    async def create_checkout(self, req: CheckoutRequest) -> CheckoutResponse:
        """Create a hosted checkout session and return checkout URL and unique reference."""

    @abstractmethod
    async def verify_transaction(self, reference: str) -> TransactionVerification:
        """Verify transaction status directly with the payment provider."""

    @abstractmethod
    def verify_webhook_signature(self, raw_body: bytes, headers: dict[str, str]) -> dict[str, Any]:
        """Verify webhook authenticity using constant-time comparison and return event payload."""
