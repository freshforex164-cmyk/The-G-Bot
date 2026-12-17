"""Orchestration service for G-Bot Payment Processing and Token Fulfilment."""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from tokens.packages import get_package_by_id

from .config import PaymentConfig
from .models import (
    CheckoutRequest,
    CheckoutResponse,
    PaymentStatus,
    PaymentTransaction,
    WebhookEventLog,
)
from .provider import PaymentProvider, ProviderUnavailableError
from .repository import PaymentRepository

logger = logging.getLogger("gbot.payments.service")


class PaymentService:
    """Central service managing checkout creation, webhook ingestion, transaction verification, and token fulfilment."""

    def __init__(
        self,
        provider: PaymentProvider,
        repo: PaymentRepository,
        token_service: Any,
        config: PaymentConfig,
        *,
        referral_service: Any | None = None,
    ) -> None:
        self.provider = provider
        self.repo = repo
        self.token_service = token_service
        self.config = config
        self.referral_service = referral_service

    @property
    def is_available(self) -> bool:
        return self.provider.is_available

    async def initialize_checkout(
        self,
        user_id: str,
        package_id: str,
        *,
        email: str | None = None,
        callback_url: str | None = None,
    ) -> CheckoutResponse:
        """Validate package from authoritative catalog, create transaction record, and request checkout URL."""
        package = get_package_by_id(package_id)
        if package is None:
            raise ValueError(f"Package '{package_id}' not found in authoritative catalog")

        if not self.is_available:
            raise ProviderUnavailableError("Payment provider is not configured")

        # Determine price based on configured currency
        currency = self.config.currency
        if currency == "NGN":
            amount = round(package.target_price_usd * self.config.ngn_per_usd, 2)
        else:
            amount = package.target_price_usd

        req = CheckoutRequest(
            user_id=user_id,
            package_id=package_id,
            amount=amount,
            currency=currency,
            email=email,
            callback_url=callback_url,
            metadata={"token_amount": package.tokens, "package_name": package.name},
        )

        resp = await self.provider.create_checkout(req)

        # Store pending transaction in repository
        tx = PaymentTransaction(
            id=None,
            reference=resp.reference,
            provider=self.provider.name,
            user_id=user_id,
            package_id=package_id,
            amount=amount,
            currency=currency,
            status=PaymentStatus.PENDING,
            token_amount=package.tokens,
            token_fulfilled=False,
            checkout_url=resp.checkout_url,
            created_at=datetime.now(timezone.utc),
            meta={"package_name": package.name},
        )
        await self.repo.create_transaction(tx)
        return resp

    async def process_webhook(self, raw_body: bytes, headers: dict[str, str]) -> dict[str, Any]:
        """Ingest, verify, and idempotently process incoming payment webhook."""
        event_payload = self.provider.verify_webhook_signature(raw_body, headers)
        event_type = str(event_payload.get("event", "")).lower()
        data = event_payload.get("data", {})
        reference = str(data.get("reference", "")).strip()

        event_id = str(event_payload.get("id") or f"{event_type}:{reference}")

        # Replay protection: if already processed, return immediately
        if await self.repo.is_event_processed(event_id):
            logger.info("Webhook event %s already processed, skipping", event_id)
            return {"status": "already_processed", "event_id": event_id, "reference": reference}

        event_log = WebhookEventLog(
            id=None,
            event_id=event_id,
            provider=self.provider.name,
            event_type=event_type,
            reference=reference,
            raw_payload=event_payload,
            processed=False,
            created_at=datetime.now(timezone.utc),
        )
        await self.repo.record_webhook_event(event_log)

        if event_type in ("charge.success", "payment.success"):
            await self._handle_successful_charge(reference, data)

        await self.repo.mark_event_processed(event_id)
        return {"status": "ok", "event_id": event_id, "reference": reference}

    async def _handle_successful_charge(self, reference: str, provider_data: dict[str, Any]) -> None:
        """Validate transaction parameters and credit tokens atomically via existing TokenService."""
        tx = await self.repo.get_transaction_by_reference(reference)
        if tx is None:
            logger.warning("Received charge.success for unknown reference: %s", reference)
            return

        # Currency validation
        paid_currency = str(provider_data.get("currency") or "").upper()
        if paid_currency and tx.currency and paid_currency != tx.currency.upper():
            logger.error("Currency mismatch for %s: expected %s, got %s", reference, tx.currency, paid_currency)
            tx.status = PaymentStatus.FAILED
            tx.meta["failure_reason"] = "currency_mismatch"
            await self.repo.update_transaction(tx)
            return

        # Amount validation: compare in subunits or float
        paid_amount_kobo = provider_data.get("amount")
        if paid_amount_kobo is not None:
            expected_kobo = int(round(tx.amount * 100))
            if int(paid_amount_kobo) < expected_kobo:
                logger.error(
                    "Amount mismatch for %s: expected %d kobo, got %d",
                    reference,
                    expected_kobo,
                    paid_amount_kobo,
                )
                tx.status = PaymentStatus.FAILED
                tx.meta["failure_reason"] = "amount_underpaid"
                await self.repo.update_transaction(tx)
                return

        now_dt = datetime.now(timezone.utc)
        tx.status = PaymentStatus.SUCCESSFUL
        tx.verified_at = now_dt

        # Atomic token fulfilment through existing TokenService
        if not tx.token_fulfilled:
            try:
                idempotency_key = f"pay_{tx.reference}"
                meta = {
                    "reference": tx.reference,
                    "provider": tx.provider,
                    "package_id": tx.package_id,
                    "amount": tx.amount,
                    "currency": tx.currency,
                }
                await self.token_service.credit_purchased_tokens(
                    tx.user_id, tx.token_amount, idempotency_key, meta=meta
                )
                tx.token_fulfilled = True
                tx.fulfilled_at = now_dt

                # Referral qualification
                if self.referral_service is not None:
                    try:
                        await self.referral_service.qualify_and_reward_referral(
                            tx.user_id, tx.reference, tx.amount
                        )
                    except Exception as ref_exc:
                        logger.error("Referral qualification error for %s: %s", tx.user_id, ref_exc)

            except Exception as exc:
                logger.error("Token fulfilment failed for transaction %s: %s", reference, exc)
                # Keep token_fulfilled = False so reconciliation can retry safely

        await self.repo.update_transaction(tx)

    async def verify_and_sync_transaction(self, reference: str) -> PaymentTransaction | None:
        """Verify transaction status with payment provider and fulfill tokens if newly successful."""
        tx = await self.repo.get_transaction_by_reference(reference)

        # If already fulfilled, no need to query provider
        if tx is not None and tx.status == PaymentStatus.SUCCESSFUL and tx.token_fulfilled:
            return tx

        verification = await self.provider.verify_transaction(reference)

        # Cross-process recovery: if transaction was initiated in another process or in-memory before restart,
        # recover record from verified Paystack data so user tokens are never lost.
        if tx is None and verification.is_successful:
            meta_raw = verification.raw_data.get("metadata", {}) or {}
            user_id = meta_raw.get("user_id") or ""
            package_id = meta_raw.get("package_id") or "starter"
            pkg = get_package_by_id(package_id)
            token_amount = pkg.tokens if pkg else meta_raw.get("token_amount", 100)
            if user_id:
                tx = PaymentTransaction(
                    id=None,
                    reference=reference,
                    provider=self.provider.name,
                    user_id=user_id,
                    package_id=package_id,
                    amount=verification.amount,
                    currency=verification.currency,
                    status=PaymentStatus.PENDING,
                    token_amount=token_amount,
                    token_fulfilled=False,
                    created_at=datetime.now(timezone.utc),
                    meta={"recovered": True},
                )
                await self.repo.create_transaction(tx)

        if tx is None:
            return None

        if verification.is_successful and tx.status != PaymentStatus.SUCCESSFUL:
            await self._handle_successful_charge(reference, verification.raw_data)
            return await self.repo.get_transaction_by_reference(reference)
        elif verification.status != tx.status:
            tx.status = verification.status
            await self.repo.update_transaction(tx)

        return tx

    async def get_transaction_status(self, reference: str) -> dict[str, Any]:
        """Return user-facing status of a transaction."""
        tx = await self.repo.get_transaction_by_reference(reference)
        if tx is None:
            return {"found": False, "reference": reference}
        return {
            "found": True,
            "reference": tx.reference,
            "status": tx.status,
            "token_fulfilled": tx.token_fulfilled,
            "package_id": tx.package_id,
            "token_amount": tx.token_amount,
            "amount": tx.amount,
            "currency": tx.currency,
            "created_at": tx.created_at.isoformat() if tx.created_at else None,
        }

    async def list_user_transactions(self, user_id: str, limit: int = 50) -> list[PaymentTransaction]:
        return await self.repo.list_user_transactions(user_id, limit=limit)

    async def reconcile_unfulfilled(self) -> int:
        """Find successful transactions where token credit failed or was interrupted, and complete fulfilment."""
        unfulfilled = await self.repo.list_unfulfilled_successful_transactions()
        count = 0
        now_dt = datetime.now(timezone.utc)
        for tx in unfulfilled:
            try:
                idempotency_key = f"pay_{tx.reference}"
                meta = {
                    "reference": tx.reference,
                    "provider": tx.provider,
                    "package_id": tx.package_id,
                    "amount": tx.amount,
                    "currency": tx.currency,
                    "reconciled": True,
                }
                await self.token_service.credit_purchased_tokens(
                    tx.user_id, tx.token_amount, idempotency_key, meta=meta
                )
                tx.token_fulfilled = True
                tx.fulfilled_at = now_dt
                await self.repo.update_transaction(tx)
                count += 1
            except Exception as exc:
                logger.error("Reconciliation failed for %s: %s", tx.reference, exc)
        return count
