"""Paystack Payment Provider implementation."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
import uuid
from typing import Any, Callable

import httpx

from .config import PaymentConfig
from .models import CheckoutRequest, CheckoutResponse, PaymentStatus, TransactionVerification
from .provider import InvalidWebhookSignatureError, PaymentProvider, ProviderUnavailableError

logger = logging.getLogger("gbot.payments.paystack")


class PaystackPaymentProvider(PaymentProvider):
    """Paystack provider supporting hosted checkout, webhook validation, and transaction verification."""

    BASE_URL = "https://api.paystack.co"

    def __init__(
        self,
        config: PaymentConfig,
        *,
        http_client: httpx.AsyncClient | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.config = config
        self._http_client = http_client
        self._clock = clock or time.time

    @property
    def name(self) -> str:
        return "paystack"

    @property
    def is_available(self) -> bool:
        return self.config.is_paystack_configured

    async def _client(self) -> httpx.AsyncClient:
        if self._http_client is not None:
            return self._http_client
        return httpx.AsyncClient(timeout=20.0)

    async def create_checkout(self, req: CheckoutRequest) -> CheckoutResponse:
        if not self.is_available:
            raise ProviderUnavailableError("Paystack secret key is not configured")

        reference = f"gbot_ps_{uuid.uuid4().hex[:16]}_{int(self._clock())}"

        # Clean customer email: Paystack strictly validates RFC 5322 TLDs and rejects .local
        domain = getattr(self.config, "default_email_domain", "gbot.app") or "gbot.app"
        clean_uid = req.user_id.removeprefix("tg:").replace(":", "_")
        if req.email and "@" in req.email and "." in req.email.split("@")[-1]:
            email = req.email.strip()
        else:
            email = f"user_{clean_uid}@{domain}"

        amount_subunit = int(round(req.amount * 100))
        if amount_subunit <= 0:
            raise ValueError(f"Invalid transaction amount: {req.amount}")

        callback_url = req.callback_url or self.config.get_effective_callback_url()

        payload: dict[str, Any] = {
            "email": email,
            "amount": amount_subunit,
            "reference": reference,
            "currency": req.currency,
            "metadata": {
                "user_id": req.user_id,
                "package_id": req.package_id,
                "custom_fields": [
                    {"display_name": "G-Bot User", "variable_name": "user_id", "value": req.user_id},
                    {"display_name": "Package ID", "variable_name": "package_id", "value": req.package_id},
                ],
                **req.metadata,
            },
        }

        # Only pass callback_url if valid HTTP/HTTPS and not local in live mode
        if callback_url and callback_url.startswith(("http://", "https://")):
            is_live = "live" in self.config.paystack_secret_key.lower()
            if is_live and any(h in callback_url.lower() for h in ("localhost", "127.0.0.1")):
                logger.warning(
                    "Omitted localhost callback_url (%s) from live Paystack payload; dashboard default will be used",
                    callback_url,
                )
            else:
                payload["callback_url"] = callback_url

        headers = {
            "Authorization": f"Bearer {self.config.paystack_secret_key}",
            "Content-Type": "application/json",
            "User-Agent": "GBot-Payment/1.0",
        }

        client = await self._client()
        try:
            resp = await client.post(f"{self.BASE_URL}/transaction/initialize", json=payload, headers=headers)
            try:
                body = resp.json()
            except Exception:
                body = {}

            paystack_status = body.get("status")
            paystack_msg = body.get("message") or resp.text

            if resp.status_code >= 400 or paystack_status is False:
                # Sanitize error message to prevent secret leaking
                sanitized_msg = str(paystack_msg).replace(self.config.paystack_secret_key, "[REDACTED]")
                logger.error("Paystack checkout creation failed (%s): %s", resp.status_code, sanitized_msg)
                raise ProviderUnavailableError(f"Paystack error ({resp.status_code}): {sanitized_msg}")

            data = body.get("data", {})
            auth_url = data.get("authorization_url", "")
            access_code = data.get("access_code")
            if not auth_url:
                raise ProviderUnavailableError(f"Paystack did not return an authorization URL: {paystack_msg}")

            return CheckoutResponse(
                checkout_url=auth_url,
                reference=reference,
                access_code=access_code,
                provider="paystack",
                metadata={"email": email, "amount": req.amount, "currency": req.currency},
            )
        except (httpx.TimeoutException, httpx.ConnectError, httpx.RequestError) as net_exc:
            logger.error("Paystack connection error during checkout: %s", net_exc)
            raise ProviderUnavailableError(f"Paystack connection error: {type(net_exc).__name__}") from net_exc
        finally:
            if self._http_client is None:
                await client.aclose()

    async def verify_transaction(self, reference: str) -> TransactionVerification:
        if not self.is_available:
            raise ProviderUnavailableError("Paystack secret key is not configured")

        headers = {
            "Authorization": f"Bearer {self.config.paystack_secret_key}",
            "User-Agent": "GBot-Payment/1.0",
        }
        client = await self._client()
        try:
            resp = await client.get(f"{self.BASE_URL}/transaction/verify/{reference}", headers=headers)
            if resp.status_code == 404:
                return TransactionVerification(
                    reference=reference,
                    status=PaymentStatus.FAILED,
                    amount=0.0,
                    currency=self.config.currency,
                    provider="paystack",
                    raw_data={"error": "not_found"},
                )
            if resp.status_code >= 400:
                logger.error("Paystack verification failed: %s %s", resp.status_code, resp.text)
                raise ProviderUnavailableError(f"Paystack verify error ({resp.status_code})")

            body = resp.json()
            data = body.get("data", {})
            raw_status = str(data.get("status", "")).lower()

            status_map = {
                "success": PaymentStatus.SUCCESSFUL,
                "failed": PaymentStatus.FAILED,
                "abandoned": PaymentStatus.CANCELLED,
                "reversed": PaymentStatus.REFUNDED,
                "processing": PaymentStatus.PROCESSING,
                "queued": PaymentStatus.PROCESSING,
            }
            status = status_map.get(raw_status, PaymentStatus.PENDING)
            amount = float(data.get("amount", 0)) / 100.0
            currency = str(data.get("currency", self.config.currency)).upper()

            return TransactionVerification(
                reference=reference,
                status=status,
                amount=amount,
                currency=currency,
                provider="paystack",
                raw_data=data,
            )
        except (httpx.TimeoutException, httpx.ConnectError, httpx.RequestError) as net_exc:
            logger.error("Paystack connection error during verification: %s", net_exc)
            raise ProviderUnavailableError(f"Paystack connection error: {type(net_exc).__name__}") from net_exc
        finally:
            if self._http_client is None:
                await client.aclose()

    def verify_webhook_signature(self, raw_body: bytes, headers: dict[str, str]) -> dict[str, Any]:
        """Verify webhook signature supporting both modern Paystack-Signature and legacy X-Paystack-Signature."""
        norm_headers = {k.lower(): v for k, v in headers.items()}
        sig_header = (
            norm_headers.get("paystack-signature")
            or norm_headers.get("x-paystack-signature")
            or ""
        ).strip()

        if not sig_header:
            raise InvalidWebhookSignatureError("Missing Paystack signature header")

        secret = (self.config.paystack_webhook_secret or self.config.paystack_secret_key or "").strip()
        if not secret:
            raise ProviderUnavailableError("No Paystack signing secret configured to verify webhooks")

        is_valid = False
        if "t=" in sig_header and ("v1=" in sig_header or "signature=" in sig_header):
            items = [item.strip().split("=", 1) for item in sig_header.split(",") if "=" in item]
            ts_str = next((val for k, val in items if k == "t"), "")
            target_sigs = [val for k, val in items if k in ("v1", "signature")]
            if ts_str and target_sigs:
                try:
                    ts = float(ts_str)
                    now = self._clock()
                    if abs(now - ts) > 300:
                        raise InvalidWebhookSignatureError(f"Webhook timestamp expired or skewed (diff: {now - ts:.1f}s)")
                except ValueError:
                    raise InvalidWebhookSignatureError("Invalid webhook timestamp format")

                signed_payload = f"{ts_str}.".encode("utf-8") + raw_body
                expected_sig = hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha512).hexdigest()
                is_valid = any(hmac.compare_digest(expected_sig, target) for target in target_sigs)
                if not is_valid:
                    raw_expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha512).hexdigest()
                    is_valid = any(hmac.compare_digest(raw_expected, target) for target in target_sigs)
        else:
            expected_sig = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha512).hexdigest()
            is_valid = hmac.compare_digest(expected_sig, sig_header)

        if not is_valid:
            raise InvalidWebhookSignatureError("Paystack webhook signature verification failed")

        try:
            return json.loads(raw_body.decode("utf-8"))
        except Exception as exc:
            raise InvalidWebhookSignatureError(f"Webhook body is not valid JSON: {exc}") from exc
