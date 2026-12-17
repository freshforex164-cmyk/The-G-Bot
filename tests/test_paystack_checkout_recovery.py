"""Comprehensive tests for Paystack Checkout Repair, Error Diagnostics, Recovery, and Telegram Navigation."""
from __future__ import annotations

import hashlib
import hmac
import json
import time
import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

from payments.config import PaymentConfig, load_payment_config
from payments.models import (
    CheckoutRequest,
    PaymentStatus,
    PaymentTransaction,
    TransactionVerification,
)
from payments.paystack import PaystackPaymentProvider
from payments.provider import (
    InvalidWebhookSignatureError,
    ProviderUnavailableError,
)
from payments.repository import InMemoryPaymentRepository
from payments.service import PaymentService
from tokens.packages import get_package_by_id
from tokens.repository import InMemoryTokenRepository
from tokens.service import TokenService
import telegram_core as core
from telegram_bot import TelegramCommandHandler, keyboard, configured_admin_ids


class FakeTelegramBotClient:
    def __init__(self) -> None:
        self.sent_messages: list[dict] = []
        self.edited_messages: list[dict] = []
        self.deleted_messages: list[tuple[int, int]] = []
        self.callback_answers: list[dict] = []
        self._next_id = 100
        self.fail_url_buttons = False

    async def send_message(self, chat_id, text, reply_markup=None, parse_mode="HTML"):
        if self.fail_url_buttons and reply_markup:
            inline = reply_markup.get("inline_keyboard", [])
            for row in inline:
                for btn in row:
                    if "url" in btn:
                        raise core.TelegramSendError("BUTTON_URL_INVALID: url format rejected")
        mid = self._next_id
        self._next_id += 1
        msg = {"chat_id": chat_id, "message_id": mid, "text": text, "reply_markup": reply_markup}
        self.sent_messages.append(msg)
        return {"message_id": mid, "chat": {"id": chat_id}, "text": text}

    async def edit_message_text(self, chat_id, message_id, text, reply_markup=None, parse_mode="HTML"):
        if self.fail_url_buttons and reply_markup:
            inline = reply_markup.get("inline_keyboard", [])
            for row in inline:
                for btn in row:
                    if "url" in btn:
                        raise core.TelegramSendError("BUTTON_URL_INVALID: url format rejected")
        msg = {"chat_id": chat_id, "message_id": message_id, "text": text, "reply_markup": reply_markup}
        self.edited_messages.append(msg)
        return {"message_id": message_id, "chat": {"id": chat_id}, "text": text}

    async def delete_message(self, chat_id, message_id):
        self.deleted_messages.append((chat_id, message_id))
        return True

    async def answer_callback_query(self, callback_query_id, text=None, show_alert=False):
        self.callback_answers.append({"callback_query_id": callback_query_id, "text": text, "show_alert": show_alert})
        return True

    async def call(self, method, params=None):
        return {}


class FakeSubscriberStore:
    def __init__(self) -> None:
        self.subscribers = {}

    def get(self, chat_id):
        return None

    def save_selected_asset(self, chat_id, asset):
        pass


class PaystackCheckoutRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.token_repo = InMemoryTokenRepository()
        self.token_service = TokenService(self.token_repo)
        self.payment_repo = InMemoryPaymentRepository()
        self.config = PaymentConfig(
            provider="paystack",
            paystack_public_key="pk_test_valid_key",
            paystack_secret_key="sk_test_valid_secret",
            paystack_webhook_secret="whsec_valid_webhook",
            callback_url="https://app.gbot.trade/payments/paystack/callback",
            webhook_url="https://app.gbot.trade/payments/paystack/webhook",
            currency="NGN",
            ngn_per_usd=1500.0,
            default_email_domain="gbot.app",
        )
        self.provider = PaystackPaymentProvider(self.config)
        self.payment_service = PaymentService(
            self.provider, self.payment_repo, self.token_service, self.config
        )

    # 1. Customer Email Formatting & Validation
    async def test_email_uses_valid_tld_and_no_double_prefix(self) -> None:
        """Paystack requires RFC 5322 TLD and rejects .local. Verify clean user email without .local."""
        captured_payload = {}

        async def mock_post(url, json=None, headers=None):
            nonlocal captured_payload
            captured_payload = json or {}
            res = MagicMock()
            res.status_code = 200
            res.json.return_value = {
                "status": True,
                "data": {"authorization_url": "https://checkout.paystack.com/auth_test_123", "reference": "ref_1"},
            }
            return res

        client = AsyncMock(spec=httpx.AsyncClient)
        client.post = AsyncMock(side_effect=mock_post)
        self.provider._http_client = client

        resp = await self.payment_service.initialize_checkout("tg:789456123", "starter")
        email = captured_payload.get("email", "")

        self.assertFalse(email.endswith(".local"), "Paystack rejects .local email domains")
        self.assertTrue(email.endswith("@gbot.app"))
        self.assertEqual(email, "user_789456123@gbot.app")
        self.assertNotIn("tg_tg", email)

    async def test_custom_valid_email_is_preserved(self) -> None:
        """Custom email provided by customer is used when valid."""
        captured_payload = {}

        async def mock_post(url, json=None, headers=None):
            nonlocal captured_payload
            captured_payload = json or {}
            res = MagicMock()
            res.status_code = 200
            res.json.return_value = {
                "status": True,
                "data": {"authorization_url": "https://checkout.paystack.com/auth_test_custom", "reference": "ref_2"},
            }
            return res

        client = AsyncMock(spec=httpx.AsyncClient)
        client.post = AsyncMock(side_effect=mock_post)
        self.provider._http_client = client

        await self.payment_service.initialize_checkout("tg:1010", "starter", email="trader@forex.com")
        self.assertEqual(captured_payload.get("email"), "trader@forex.com")

    # 2. Currency and Subunit Amount Calculation
    async def test_amount_calculation_in_kobo(self) -> None:
        """Paystack NGN transactions must be sent in kobo (100 kobo = 1 NGN)."""
        captured_payload = {}

        async def mock_post(url, json=None, headers=None):
            nonlocal captured_payload
            captured_payload = json or {}
            res = MagicMock()
            res.status_code = 200
            res.json.return_value = {
                "status": True,
                "data": {"authorization_url": "https://checkout.paystack.com/auth_amount_test", "reference": "ref_3"},
            }
            return res

        client = AsyncMock(spec=httpx.AsyncClient)
        client.post = AsyncMock(side_effect=mock_post)
        self.provider._http_client = client

        # starter package is $1.00 USD * 1500 NGN/USD = 1,500 NGN = 150,000 kobo
        await self.payment_service.initialize_checkout("tg:2020", "starter")
        self.assertEqual(captured_payload.get("amount"), 150000)
        self.assertEqual(captured_payload.get("currency"), "NGN")

    # 3. Network Timeout Handling
    async def test_network_timeout_raises_sanitized_provider_error(self) -> None:
        """HTTP connection or timeout errors raise ProviderUnavailableError with clean diagnostics."""
        client = AsyncMock(spec=httpx.AsyncClient)
        client.post = AsyncMock(side_effect=httpx.ConnectTimeout("Connection timed out to api.paystack.co"))
        self.provider._http_client = client

        with self.assertRaises(ProviderUnavailableError) as ctx:
            await self.payment_service.initialize_checkout("tg:3030", "starter")
        self.assertIn("connection error", str(ctx.exception).lower())

    # 4. Invalid Paystack Responses (HTTP 400+, status=False, or missing auth URL)
    async def test_paystack_http_error_response_parsed_and_sanitized(self) -> None:
        """HTTP 400 Bad Request from Paystack produces a sanitized error message."""
        mock_res = MagicMock()
        mock_res.status_code = 400
        mock_res.text = json.dumps({"status": False, "message": "Merchant has not enabled card checkout"})
        mock_res.json.return_value = {"status": False, "message": "Merchant has not enabled card checkout"}

        client = AsyncMock(spec=httpx.AsyncClient)
        client.post = AsyncMock(return_value=mock_res)
        self.provider._http_client = client

        with self.assertRaises(ProviderUnavailableError) as ctx:
            await self.payment_service.initialize_checkout("tg:4040", "starter")
        self.assertIn("Merchant has not enabled card checkout", str(ctx.exception))
        self.assertNotIn(self.config.paystack_secret_key, str(ctx.exception))

    async def test_paystack_status_false_on_200_handled(self) -> None:
        """HTTP 200 with status=false produces a descriptive diagnostic."""
        mock_res = MagicMock()
        mock_res.status_code = 200
        mock_res.json.return_value = {"status": False, "message": "Invalid currency specified"}

        client = AsyncMock(spec=httpx.AsyncClient)
        client.post = AsyncMock(return_value=mock_res)
        self.provider._http_client = client

        with self.assertRaises(ProviderUnavailableError) as ctx:
            await self.payment_service.initialize_checkout("tg:5050", "starter")
        self.assertIn("Invalid currency specified", str(ctx.exception))

    # 5. Key Configuration, Quotation Stripping, and Auto-Healing
    def test_configuration_loading_and_quote_stripping(self) -> None:
        """Environment variables with surrounding quotes or whitespace are stripped properly."""
        with patch.dict("os.environ", {
            "PAYSTACK_SECRET_KEY": "\'sk_test_quoted_secret\'",
            "PAYSTACK_PUBLIC_KEY": '\"pk_test_quoted_public\"',
            "PAYMENT_CALLBACK_URL": "https://api.gbot.trade",
        }):
            cfg = load_payment_config()
            self.assertEqual(cfg.paystack_secret_key, "sk_test_quoted_secret")
            self.assertEqual(cfg.paystack_public_key, "pk_test_quoted_public")
            self.assertEqual(cfg.get_effective_callback_url(), "https://api.gbot.trade/payments/paystack/callback")

    def test_key_inversion_auto_healing(self) -> None:
        """Accidental inversion of public and secret keys in environment variables is automatically healed."""
        with patch.dict("os.environ", {
            "PAYSTACK_SECRET_KEY": "pk_test_accidentally_public",
            "PAYSTACK_PUBLIC_KEY": "sk_test_accidentally_secret",
        }):
            cfg = load_payment_config()
            self.assertTrue(cfg.paystack_secret_key.startswith("sk_test_"))
            self.assertTrue(cfg.paystack_public_key.startswith("pk_test_"))

    # 6. Cross-Process Recovery on Server-Side Verification
    async def test_cross_process_recovery_fulfils_unrecorded_successful_payment(self) -> None:
        """When a successful payment reference was initiated in another process, verify_and_sync recovers and credits tokens."""
        ref = "gbot_ps_cross_process_ref_99"

        # Paystack reports it as verified and successful
        async def mock_get(url, headers=None):
            res = MagicMock()
            res.status_code = 200
            res.json.return_value = {
                "status": True,
                "data": {
                    "status": "success",
                    "amount": 150000,
                    "currency": "NGN",
                    "reference": ref,
                    "metadata": {"user_id": "tg:987654", "package_id": "starter", "token_amount": 100},
                },
            }
            return res

        client = AsyncMock(spec=httpx.AsyncClient)
        client.get = AsyncMock(side_effect=mock_get)
        self.provider._http_client = client

        # Reference is not in payment_repo initially
        tx_before = await self.payment_repo.get_transaction_by_reference(ref)
        self.assertIsNone(tx_before)

        # verify_and_sync_transaction discovers it, recovers it, and credits tokens
        tx_synced = await self.payment_service.verify_and_sync_transaction(ref)
        self.assertIsNotNone(tx_synced)
        self.assertEqual(tx_synced.status, PaymentStatus.SUCCESSFUL)
        self.assertTrue(tx_synced.token_fulfilled)

        bal = await self.token_service.get_balance("tg:987654")
        self.assertEqual(bal.purchased, 100)

    # 7. Telegram Checkout Navigation and Keyboard Fallback
    async def test_telegram_checkout_navigation_renders_selectable_link_and_button(self) -> None:
        """Selecting a package renders selectable link, Pay Online button, and Check Status button."""
        bot = FakeTelegramBotClient()
        subs = FakeSubscriberStore()
        handler = TelegramCommandHandler(
            bot,
            subs,
            admin_id=12345,
            token_service=self.token_service,
            payment_service=self.payment_service,
        )

        mock_res = MagicMock()
        mock_res.status_code = 200
        mock_res.json.return_value = {
            "status": True,
            "data": {"authorization_url": "https://checkout.paystack.com/tg_test_checkout", "reference": "ref_tg_1"},
        }
        client = AsyncMock(spec=httpx.AsyncClient)
        client.post = AsyncMock(return_value=mock_res)
        self.provider._http_client = client

        await handler._handle_package_checkout(chat_id=1001, sender_id=1001, package_id="starter")

        self.assertTrue(len(bot.sent_messages) > 0)
        last_msg = bot.sent_messages[-1]
        self.assertIn("Paystack Checkout · Starter Package", last_msg["text"])
        self.assertIn("<code>https://checkout.paystack.com/tg_test_checkout</code>", last_msg["text"])

        # Check buttons
        markup = last_msg["reply_markup"]
        btn_labels = [btn["text"] for row in markup["inline_keyboard"] for btn in row]
        self.assertIn("💳 Pay Online Now", btn_labels)
        self.assertIn("🔄 Check Payment Status", btn_labels)

    async def test_telegram_checkout_progressive_fallback_on_invalid_url_button(self) -> None:
        """When Telegram rejects URL inline buttons, progressive fallback renders without failing the screen."""
        bot = FakeTelegramBotClient()
        bot.fail_url_buttons = True  # Simulates Telegram BUTTON_URL_INVALID
        subs = FakeSubscriberStore()
        handler = TelegramCommandHandler(
            bot,
            subs,
            admin_id=12345,
            token_service=self.token_service,
            payment_service=self.payment_service,
        )

        mock_res = MagicMock()
        mock_res.status_code = 200
        mock_res.json.return_value = {
            "status": True,
            "data": {"authorization_url": "https://checkout.paystack.com/tg_fallback_test", "reference": "ref_tg_2"},
        }
        client = AsyncMock(spec=httpx.AsyncClient)
        client.post = AsyncMock(return_value=mock_res)
        self.provider._http_client = client

        await handler._handle_package_checkout(chat_id=2002, sender_id=2002, package_id="starter")

        # Fallback rendered cleanly
        self.assertTrue(len(bot.sent_messages) > 0)
        last_msg = bot.sent_messages[-1]
        self.assertIn("<code>https://checkout.paystack.com/tg_fallback_test</code>", last_msg["text"])
        btn_labels = [btn["text"] for row in last_msg["reply_markup"]["inline_keyboard"] for btn in row]
        self.assertIn("🔄 Check Payment Status", btn_labels)

    async def test_telegram_checkout_error_renders_retry_and_support_buttons(self) -> None:
        """When checkout initialization fails, Telegram displays sanitized notice with Try Again and Support buttons."""
        bot = FakeTelegramBotClient()
        subs = FakeSubscriberStore()
        handler = TelegramCommandHandler(
            bot,
            subs,
            admin_id=12345,
            token_service=self.token_service,
            payment_service=self.payment_service,
        )

        client = AsyncMock(spec=httpx.AsyncClient)
        client.post = AsyncMock(side_effect=httpx.ConnectError("Gateway unreachable"))
        self.provider._http_client = client

        await handler._handle_package_checkout(chat_id=3003, sender_id=3003, package_id="starter")

        last_msg = bot.sent_messages[-1]
        self.assertIn("Checkout Unavailable", last_msg["text"])
        btn_labels = [btn["text"] for row in last_msg["reply_markup"]["inline_keyboard"] for btn in row]
        self.assertIn("🔄 Try Again", btn_labels)
        self.assertIn("💬 Contact Support", btn_labels)


if __name__ == "__main__":
    unittest.main()
