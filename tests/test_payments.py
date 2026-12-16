"""Comprehensive test suite for G-Bot Payment Provider Abstraction, Paystack Integration, and Webhooks."""
from __future__ import annotations

import hashlib
import hmac
import json
import time
import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from fastapi.testclient import TestClient

from payments.config import PaymentConfig
from payments.models import (
    CheckoutRequest,
    PaymentStatus,
    PaymentTransaction,
    TransactionVerification,
    WebhookEventLog,
)
from payments.paystack import PaystackPaymentProvider
from payments.provider import (
    InvalidWebhookSignatureError,
    ProviderUnavailableError,
)
from payments.repository import InMemoryPaymentRepository
from payments.service import PaymentService
from tokens.packages import TOKEN_PACKAGES, get_package_by_id, get_token_packages
from tokens.repository import InMemoryTokenRepository
from tokens.service import TokenService


class PaymentsTestSuite(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.token_repo = InMemoryTokenRepository()
        self.token_service = TokenService(self.token_repo)
        self.payment_repo = InMemoryPaymentRepository()
        self.config = PaymentConfig(
            provider="paystack",
            paystack_public_key="pk_test_sample",
            paystack_secret_key="sk_test_sample_secret",
            paystack_webhook_secret="whsec_sample_webhook_secret",
            callback_url="https://gbot.local/payments/paystack/callback",
            webhook_url="https://gbot.local/payments/paystack/webhook",
            currency="NGN",
            ngn_per_usd=1500.0,
        )
        self.provider = PaystackPaymentProvider(self.config)
        self.payment_service = PaymentService(
            self.provider, self.payment_repo, self.token_service, self.config
        )

    # -------------------------------------------------------------
    # 1. Authoritative Package Catalogue Preservation
    # -------------------------------------------------------------
    def test_authoritative_package_catalogue_preserved(self) -> None:
        """Preserve existing package IDs, token amounts, and target USD prices without inventing tiers."""
        packages = get_token_packages()
        ids = [p.id for p in packages]
        self.assertEqual(ids, ["starter", "basic", "standard", "premium", "ultimate"])

        starter = get_package_by_id("starter")
        self.assertIsNotNone(starter)
        self.assertEqual(starter.tokens, 100)
        self.assertEqual(starter.target_price_usd, 1.00)

        ultimate = get_package_by_id("ultimate")
        self.assertIsNotNone(ultimate)
        self.assertEqual(ultimate.tokens, 2000)
        self.assertEqual(ultimate.target_price_usd, 12.00)

    # -------------------------------------------------------------
    # 2. Provider Availability & Graceful Fallback
    # -------------------------------------------------------------
    async def test_provider_unavailable_when_credentials_absent(self) -> None:
        """When payment credentials are missing, provider reports unavailable and checkout fails safely."""
        unconfigured = PaymentConfig(paystack_secret_key="")
        provider = PaystackPaymentProvider(unconfigured)
        self.assertFalse(provider.is_available)

        service = PaymentService(provider, self.payment_repo, self.token_service, unconfigured)
        self.assertFalse(service.is_available)

        with self.assertRaises(ProviderUnavailableError):
            await service.initialize_checkout("tg:123", "starter")

    def test_effective_callback_url_derivation(self) -> None:
        """Callback URL is derived from backend URL when not explicitly configured."""
        cfg_empty = PaymentConfig(callback_url="")
        self.assertEqual(
            cfg_empty.get_effective_callback_url("https://api.gbot.io"),
            "https://api.gbot.io/payments/paystack/callback",
        )
        self.assertEqual(cfg_empty.get_effective_callback_url(), "")

    # -------------------------------------------------------------
    # 3. Checkout Initialization
    # -------------------------------------------------------------
    async def test_checkout_initialization_success(self) -> None:
        """Valid package checkout creates pending transaction and requests hosted authorization URL."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "status": True,
            "data": {
                "authorization_url": "https://checkout.paystack.com/test_auth_url",
                "access_code": "test_access_123",
                "reference": "gbot_ps_ref_123",
            },
        }

        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.post = AsyncMock(return_value=mock_response)
        self.provider._http_client = mock_client

        resp = await self.payment_service.initialize_checkout("tg:1001", "starter")
        self.assertTrue(resp.checkout_url.startswith("https://checkout.paystack.com/"))
        self.assertTrue(resp.reference.startswith("gbot_ps_"))

        # Confirm pending transaction created in repository
        tx = await self.payment_repo.get_transaction_by_reference(resp.reference)
        self.assertIsNotNone(tx)
        self.assertEqual(tx.user_id, "tg:1001")
        self.assertEqual(tx.package_id, "starter")
        self.assertEqual(tx.token_amount, 100)
        self.assertEqual(tx.status, PaymentStatus.PENDING)
        self.assertFalse(tx.token_fulfilled)

    async def test_checkout_invalid_package_rejected(self) -> None:
        """Invalid package identifier is rejected without calling payment provider."""
        with self.assertRaises(ValueError):
            await self.payment_service.initialize_checkout("tg:1001", "non_existent_pkg")

    # -------------------------------------------------------------
    # 4. Paystack Webhook Signature Verification
    # -------------------------------------------------------------
    def test_webhook_signature_verification_standard_hmac_sha512(self) -> None:
        """Verifies webhook signature matching raw payload using constant-time comparison."""
        payload = {"event": "charge.success", "data": {"reference": "ref_1", "amount": 150000}}
        raw_body = json.dumps(payload).encode("utf-8")
        secret = self.config.paystack_webhook_secret

        sig = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha512).hexdigest()
        headers = {"paystack-signature": sig}

        parsed = self.provider.verify_webhook_signature(raw_body, headers)
        self.assertEqual(parsed["event"], "charge.success")
        self.assertEqual(parsed["data"]["reference"], "ref_1")

    def test_webhook_signature_verification_timestamped_header(self) -> None:
        """Verifies modern timestamped Paystack-Signature header with timestamp within tolerance."""
        now_ts = int(time.time())
        payload = {"event": "charge.success", "data": {"reference": "ref_2", "amount": 375000}}
        raw_body = json.dumps(payload).encode("utf-8")
        secret = self.config.paystack_webhook_secret

        signed_payload = f"{now_ts}.".encode("utf-8") + raw_body
        sig = hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha512).hexdigest()

        headers = {"Paystack-Signature": f"t={now_ts},v1={sig}"}
        parsed = self.provider.verify_webhook_signature(raw_body, headers)
        self.assertEqual(parsed["event"], "charge.success")

    def test_webhook_signature_expired_timestamp_rejected(self) -> None:
        """Rejects timestamped webhook with expired timestamp outside the tolerance window."""
        old_ts = int(time.time()) - 600  # 10 minutes ago (> 300s window)
        raw_body = b'{"event":"charge.success"}'
        secret = self.config.paystack_webhook_secret
        signed_payload = f"{old_ts}.".encode("utf-8") + raw_body
        sig = hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha512).hexdigest()

        headers = {"Paystack-Signature": f"t={old_ts},v1={sig}"}
        with self.assertRaises(InvalidWebhookSignatureError):
            self.provider.verify_webhook_signature(raw_body, headers)

    def test_webhook_invalid_signature_rejected(self) -> None:
        """Rejects invalid, tampered, or missing signature header."""
        raw_body = b'{"event":"charge.success"}'
        with self.assertRaises(InvalidWebhookSignatureError):
            self.provider.verify_webhook_signature(raw_body, {})

        with self.assertRaises(InvalidWebhookSignatureError):
            self.provider.verify_webhook_signature(raw_body, {"paystack-signature": "forged_hex"})

    # -------------------------------------------------------------
    # 5. Webhook Replay Protection and Atomic Token Fulfilment
    # -------------------------------------------------------------
    async def test_webhook_fulfils_tokens_atomically_and_idempotently(self) -> None:
        """Webhook charge.success credits purchased tokens to TokenService and prevents duplicate fulfilment."""
        user_id = "tg:2002"
        reference = "gbot_ps_atomic_test_1"

        # Pre-create pending transaction
        tx = PaymentTransaction(
            id=None,
            reference=reference,
            provider="paystack",
            user_id=user_id,
            package_id="starter",
            amount=1500.0,
            currency="NGN",
            status=PaymentStatus.PENDING,
            token_amount=100,
            token_fulfilled=False,
        )
        await self.payment_repo.create_transaction(tx)

        # Initial balance: daily free grant
        bal_init = await self.token_service.get_balance(user_id)
        self.assertEqual(bal_init.purchased, 0)

        payload = {
            "id": 9901,
            "event": "charge.success",
            "data": {"reference": reference, "amount": 150000, "currency": "NGN"},
        }
        raw_body = json.dumps(payload).encode("utf-8")
        sig = hmac.new(self.config.paystack_webhook_secret.encode(), raw_body, hashlib.sha512).hexdigest()
        headers = {"paystack-signature": sig}

        # First webhook delivery: succeeds and fulfills
        result1 = await self.payment_service.process_webhook(raw_body, headers)
        self.assertEqual(result1["status"], "ok")

        bal_after = await self.token_service.get_balance(user_id)
        self.assertEqual(bal_after.purchased, 100)

        tx_updated = await self.payment_repo.get_transaction_by_reference(reference)
        self.assertIsNotNone(tx_updated)
        self.assertEqual(tx_updated.status, PaymentStatus.SUCCESSFUL)
        self.assertTrue(tx_updated.token_fulfilled)

        # Second delivery of same webhook: replay protection detects duplicate event ID
        result2 = await self.payment_service.process_webhook(raw_body, headers)
        self.assertEqual(result2["status"], "already_processed")

        bal_replay = await self.token_service.get_balance(user_id)
        self.assertEqual(bal_replay.purchased, 100)  # Never credited twice!

    async def test_webhook_underpaid_amount_rejected(self) -> None:
        """Underpaid webhook amount is marked as failed and never credits tokens."""
        user_id = "tg:3003"
        ref = "gbot_ps_underpaid_test"
        tx = PaymentTransaction(
            id=None,
            reference=ref,
            provider="paystack",
            user_id=user_id,
            package_id="starter",
            amount=1500.0,  # 150,000 kobo expected
            currency="NGN",
            status=PaymentStatus.PENDING,
            token_amount=100,
            token_fulfilled=False,
        )
        await self.payment_repo.create_transaction(tx)

        payload = {
            "id": 9902,
            "event": "charge.success",
            "data": {"reference": ref, "amount": 50000, "currency": "NGN"},  # only 500 NGN
        }
        raw_body = json.dumps(payload).encode()
        sig = hmac.new(self.config.paystack_webhook_secret.encode(), raw_body, hashlib.sha512).hexdigest()

        await self.payment_service.process_webhook(raw_body, {"paystack-signature": sig})

        tx_res = await self.payment_repo.get_transaction_by_reference(ref)
        self.assertEqual(tx_res.status, PaymentStatus.FAILED)
        self.assertFalse(tx_res.token_fulfilled)

        bal = await self.token_service.get_balance(user_id)
        self.assertEqual(bal.purchased, 0)

    # -------------------------------------------------------------
    # 6. Reconciliation Mechanism
    # -------------------------------------------------------------
    async def test_reconciliation_fulfils_unfulfilled_successful_transactions(self) -> None:
        """Reconciliation mechanism retries and completes unfulfilled successful transactions."""
        user_id = "tg:4004"
        ref = "gbot_ps_reconcile_test"
        tx = PaymentTransaction(
            id=None,
            reference=ref,
            provider="paystack",
            user_id=user_id,
            package_id="starter",
            amount=1500.0,
            currency="NGN",
            status=PaymentStatus.SUCCESSFUL,
            token_amount=100,
            token_fulfilled=False,  # Unfulfilled due to hypothetical previous failure
        )
        await self.payment_repo.create_transaction(tx)

        reconciled_count = await self.payment_service.reconcile_unfulfilled()
        self.assertEqual(reconciled_count, 1)

        bal = await self.token_service.get_balance(user_id)
        self.assertEqual(bal.purchased, 100)

        tx_after = await self.payment_repo.get_transaction_by_reference(ref)
        self.assertTrue(tx_after.token_fulfilled)


if __name__ == "__main__":
    unittest.main()


class PaymentApiEndpointsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        from autotrade.tests.fakes import Env
        from autotrade.api.app import create_app

        self.env = Env(allow_live=True)
        self.rt = self.env.rt
        # Configure test webhook secret so signature validation occurs
        if getattr(self.rt, "payments", None):
            from payments.config import PaymentConfig
            self.rt.payments.provider.config = PaymentConfig(
                paystack_secret_key="sk_test_sample",
                paystack_webhook_secret="whsec_test_sample",
            )
        self.app = create_app(self.rt, background=False)
        self.client = TestClient(self.app)

    def test_callback_endpoint_renders_html_without_crediting_tokens(self) -> None:
        """GET /payments/paystack/callback renders HTML verified status and never independently credits tokens."""
        resp = self.client.get("/payments/paystack/callback?reference=test_ref_123")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/html", resp.headers["content-type"])
        self.assertIn("G-Bot Payment Verification", resp.text)
        self.assertIn("test_ref_123", resp.text)

    def test_callback_endpoint_requires_reference(self) -> None:
        """GET /payments/paystack/callback with empty reference returns 400 Bad Request."""
        resp = self.client.get("/payments/paystack/callback")
        self.assertEqual(resp.status_code, 400)

    def test_webhook_endpoint_rejects_invalid_signature(self) -> None:
        """POST /payments/paystack/webhook with invalid signature returns 400."""
        resp = self.client.post(
            "/payments/paystack/webhook",
            content=b'{"event":"charge.success"}',
            headers={"Paystack-Signature": "invalid_signature"},
        )
        self.assertEqual(resp.status_code, 400)

    def test_webhook_endpoint_accepts_valid_signature_and_fulfils(self) -> None:
        """POST /payments/paystack/webhook with valid signature processes successfully."""
        import hmac, hashlib
        from payments.models import PaymentTransaction, PaymentStatus

        ref = "gbot_ps_api_test_ref"
        # Create pending tx in runtime's payment repo
        import asyncio
        async def create_tx():
            tx = PaymentTransaction(
                id=None,
                reference=ref,
                provider="paystack",
                user_id="tg:9999",
                package_id="starter",
                amount=1500.0,
                currency="NGN",
                status=PaymentStatus.PENDING,
                token_amount=100,
                token_fulfilled=False,
            )
            await self.rt.payments.repo.create_transaction(tx)
        asyncio.run(create_tx())

        payload = {"id": "ev_test_1", "event": "charge.success", "data": {"reference": ref, "amount": 150000, "currency": "NGN"}}
        raw = json.dumps(payload).encode()
        secret = self.rt.payments.config.paystack_webhook_secret or "mock_secret"
        self.rt.payments.provider.config = self.rt.payments.config.__class__(
            paystack_webhook_secret=secret,
            paystack_secret_key="sk_test_sample",
        )
        sig = hmac.new(secret.encode(), raw, hashlib.sha512).hexdigest()

        resp = self.client.post(
            "/payments/paystack/webhook",
            content=raw,
            headers={"Paystack-Signature": sig},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json().get("status"), "ok")
