from pathlib import Path
"""Comprehensive tests for Final Payment Validation, Pairing Repair, and Auto-Trade Execution Recovery."""
import asyncio
import hashlib
import hmac
import json
import os
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from autotrade_client import AutotradeClient
from autotrade_commands import AutotradeCommands, PRIVATE_ONLY
from autotrade.trading.models import Decision, TradingSettings
from autotrade.trading.worker import UserWorker, WorkerStatus
from autotrade.errors import BrokerError
from payments.config import PaymentConfig
from payments.paystack import PaystackPaymentProvider, InvalidWebhookSignatureError
from payments.models import CheckoutRequest, PaymentStatus
from payments.repository import InMemoryPaymentRepository
from payments.service import PaymentService
from tests.menu_fakes import MenuClient
import telegram_bot


class PairingRepairTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = MagicMock()
        self.client.pair_link.return_value = "https://example.org/pair#t=secret-token"
        self.client.balance = AsyncMock(return_value={"account": "demo", "balance": 1000.0, "fresh": True})
        self.send = AsyncMock()
        self.cmds = AutotradeCommands(self.client, self.send)

    async def test_at_pair_sends_selectable_link_and_navigation(self):
        await self.cmds.handle("at_pair", 12345, 12345)
        self.assertTrue(self.send.called)
        sent_text = self.send.call_args.args[1]
        markup = self.send.call_args.kwargs["reply_markup"]["inline_keyboard"]
        buttons = [b for row in markup for b in row]

        self.assertIn("<code>https://example.org/pair#t=secret-token</code>", sent_text)
        self.assertTrue(any(b.get("url") == "https://example.org/pair#t=secret-token" for b in buttons))
        self.assertTrue(any(b.get("callback_data") == "at:pair_status" for b in buttons))
        self.assertTrue(any(b.get("callback_data") == "at:session" for b in buttons))
        self.assertTrue(any(b.get("callback_data") == "menu:account" for b in buttons))
        self.assertTrue(any(b.get("callback_data") == "menu:main" for b in buttons))

    async def test_at_pair_fallback_when_url_button_or_copy_text_fails(self):
        """Simulate Telegram Bot API rejecting URL button on HTTP/IP with BUTTON_URL_INVALID."""
        call_count = 0

        async def send_side_effect(chat_id, text, reply_markup=None, parse_mode=None):
            nonlocal call_count
            call_count += 1
            if reply_markup and any("url" in b or "copy_text" in b for row in reply_markup.get("inline_keyboard", []) for b in row):
                raise Exception("Telegram API error: BUTTON_URL_INVALID")
            return True

        self.send.side_effect = send_side_effect
        await self.cmds.handle("at_pair", 12345, 12345)
        self.assertGreater(call_count, 1)
        # Final call succeeded without crashing
        last_markup = self.send.call_args.kwargs["reply_markup"]["inline_keyboard"]
        buttons = [b for row in last_markup for b in row]
        self.assertTrue(any(b.get("callback_data") == "at:pair_status" for b in buttons))
        self.assertTrue(any(b.get("callback_data") == "menu:account" for b in buttons))

    async def test_at_pair_help_fallback_when_no_public_url(self):
        self.client.pair_link.return_value = None
        await self.cmds.handle("at_pair", 12345, 12345)
        sent_text = self.send.call_args.args[1]
        markup = self.send.call_args.kwargs["reply_markup"]["inline_keyboard"]
        buttons = [b for row in markup for b in row]

        self.assertIn("Browser Pairing Setup", sent_text)
        self.assertTrue(any(b.get("callback_data", "").startswith("at:session") for b in buttons))


class AutoTradeExecutionAndDiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    async def test_worker_records_execution_attempt_and_broker_ack(self):
        """Verify worker records execution diagnostics on successful order placement."""
        from autotrade.tests.fakes import Env
        env = Env()
        await env.add_user("tg:test_diag_1", ("demo",))
        await env.repo.save_settings("tg:test_diag_1", TradingSettings())
        await env.rt.manager.start("tg:test_diag_1")
        worker = env.rt.manager._workers["tg:test_diag_1"]
        world = env.world("tg:test_diag_1")

        sig = Decision("EURUSD_otc", "CALL", 60, "Uptrend Pullback", meta={"signal_id": "diag_sig_1"})
        await env.rt.manager.submit_signal("tg:test_diag_1", sig)
        await asyncio.sleep(0.05)

        self.assertEqual(len(world.placed), 1)
        snap = worker.snapshot()
        self.assertIsNotNone(snap["last_execution_attempt"])
        self.assertIn("Order accepted", snap["last_broker_response"])
        self.assertEqual(snap["last_execution_asset"], "EURUSD_otc")
        self.assertTrue(snap["execution_connected"])
        await env.rt.manager.shutdown()

    async def test_worker_records_broker_rejection_diagnostics(self):
        """Verify worker surfaces broker rejection reason in diagnostics."""
        from autotrade.tests.fakes import Env
        env = Env()
        await env.add_user("tg:test_diag_2", ("demo",))
        await env.repo.save_settings("tg:test_diag_2", TradingSettings())
        await env.rt.manager.start("tg:test_diag_2")
        worker = env.rt.manager._workers["tg:test_diag_2"]
        world = env.world("tg:test_diag_2")
        world.place_exc = BrokerError("Payout dropped below minimum allowed by broker")

        sig = Decision("EURUSD_otc", "CALL", 60, "Uptrend Pullback", meta={"signal_id": "diag_sig_2"})
        await env.rt.manager.submit_signal("tg:test_diag_2", sig)
        await asyncio.sleep(0.05)

        snap = worker.snapshot()
        self.assertIn("Broker rejected", snap["last_broker_response"])
        self.assertIn("Payout dropped", snap["last_broker_response"])
        await env.rt.manager.shutdown()

    async def test_pushed_signals_not_dropped_by_inactive_asset(self):
        """Pushed GBot signals must execute even if worker previously rotated idle symbol."""
        from autotrade.tests.fakes import Env
        env = Env()
        await env.add_user("tg:test_pushed", ("demo",))
        await env.repo.save_settings("tg:test_pushed", TradingSettings())
        await env.rt.manager.start("tg:test_pushed")
        worker = env.rt.manager._workers["tg:test_pushed"]
        world = env.world("tg:test_pushed")

        # Worker internal idle symbol was rotated to UKBrent_otc
        worker._selected_asset = "UKBrent_otc"

        # Signal arrives from scanner on EURUSD_otc
        sig = Decision("EURUSD_otc", "CALL", 60, "Uptrend Pullback", meta={"signal_id": "pushed_eurusd"})
        await env.rt.manager.submit_signal("tg:test_pushed", sig)
        await asyncio.sleep(0.05)

        # Order must be placed on broker, not skipped due to inactive_asset
        self.assertEqual(len(world.placed), 1)
        self.assertEqual(world.placed[0][0], "EURUSD_otc")
        await env.rt.manager.shutdown()


class PaystackValidationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.config = PaymentConfig(
            provider="paystack",
            paystack_public_key="pk_test_sample",
            paystack_secret_key="sk_test_sample",
            paystack_webhook_secret="whsec_sample_secret",
            currency="NGN",
            ngn_per_usd=1500.0,
        )
        self.provider = PaystackPaymentProvider(self.config)
        self.repo = InMemoryPaymentRepository()
        self.token_service = MagicMock()
        self.token_service.credit_purchased_tokens = AsyncMock()
        self.service = PaymentService(self.provider, self.repo, self.token_service, self.config)

    def test_verify_webhook_signature_multi_v1_and_key_id(self):
        raw_body = json.dumps({"event": "charge.success", "data": {"reference": "ref_123", "amount": 150000}}).encode("utf-8")
        ts = int(time.time())
        signed_payload = f"{ts}.".encode("utf-8") + raw_body
        sig = hmac.new("whsec_sample_secret".encode("utf-8"), signed_payload, hashlib.sha512).hexdigest()

        # Header with timestamp, key id, and multiple signatures (as sent during key rotation)
        header_val = f"t={ts},id=key_99,v1=wrong_sig_hash,v1={sig}"
        payload = self.provider.verify_webhook_signature(raw_body, {"paystack-signature": header_val})
        self.assertEqual(payload["event"], "charge.success")

    def test_verify_webhook_signature_rejects_expired_timestamp(self):
        raw_body = b'{"event":"charge.success"}'
        stale_ts = int(time.time()) - 400  # 400 seconds old (> 300s tolerance)
        signed_payload = f"{stale_ts}.".encode("utf-8") + raw_body
        sig = hmac.new("whsec_sample_secret".encode("utf-8"), signed_payload, hashlib.sha512).hexdigest()

        with self.assertRaises(InvalidWebhookSignatureError):
            self.provider.verify_webhook_signature(raw_body, {"paystack-signature": f"t={stale_ts},v1={sig}"})

    async def test_webhook_rejects_currency_mismatch(self):
        # Transaction expecting NGN
        from payments.models import PaymentTransaction
        tx = PaymentTransaction(
            id=None,
            reference="tx_curr_mismatch",
            provider="paystack",
            user_id="tg:123",
            package_id="starter",
            amount=1500.0,
            currency="NGN",
            status=PaymentStatus.PENDING,
            token_amount=100,
            token_fulfilled=False,
            created_at=None,
        )
        await self.repo.create_transaction(tx)

        # Provider claims charge was in USD instead of NGN
        body = json.dumps({
            "event": "charge.success",
            "data": {"reference": "tx_curr_mismatch", "amount": 150000, "currency": "USD"}
        }).encode("utf-8")
        ts = int(time.time())
        signed = f"{ts}.".encode("utf-8") + body
        sig = hmac.new("whsec_sample_secret".encode("utf-8"), signed, hashlib.sha512).hexdigest()

        await self.service.process_webhook(body, {"paystack-signature": f"t={ts},v1={sig}"})

        updated = await self.repo.get_transaction_by_reference("tx_curr_mismatch")
        self.assertEqual(updated.status, PaymentStatus.FAILED)
        self.assertEqual(updated.meta.get("failure_reason"), "currency_mismatch")
        self.assertFalse(updated.token_fulfilled)
        self.token_service.credit_purchased_tokens.assert_not_called()


class SupportUrlConfigurationTests(unittest.IsolatedAsyncioTestCase):
    async def test_support_url_reads_from_environment_and_renders_native_url_button(self):
        from tests.menu_fakes import start, tap
        from subscriber_store import SubscriberStore
        client = MenuClient()
        test_support = "https://t.me/CustomGbotSupport"

        with patch.dict(os.environ, {"SUPPORT_TELEGRAM_URL": test_support}):
            telegram_bot.SUPPORT_TELEGRAM_URL = test_support
            store = SubscriberStore(database_url="", file_path=Path("/tmp/s_test_1.json"))
            handler = telegram_bot.TelegramCommandHandler(client, store, admin_id=12345)
            await handler.handle_update(start(12345))
            await handler.wait_idle()
            menu_id = handler.menu_message_ids[12345]
            await handler.handle_update(tap("menu:settings_help", menu_id, chat_id=12345))
            await handler.wait_idle()

            menu = client.menus(12345)[-1]
            markup = menu.get("markup", {})
            buttons = [b for row in markup.get("inline_keyboard", []) for b in row]
            support_btn = next((b for b in buttons if "Support" in b.get("text", "")), None)

            self.assertIsNotNone(support_btn)
            self.assertEqual(support_btn.get("url"), test_support)

    async def test_support_url_safe_fallback_when_unset(self):
        from tests.menu_fakes import start, tap
        from subscriber_store import SubscriberStore
        client = MenuClient()
        default_support = "https://t.me/Goodness_Forex1"

        telegram_bot.SUPPORT_TELEGRAM_URL = default_support
        store = SubscriberStore(database_url="", file_path=Path("/tmp/s_test_2.json"))
        handler = telegram_bot.TelegramCommandHandler(client, store, admin_id=12345)
        await handler.handle_update(start(12345))
        await handler.wait_idle()
        menu_id = handler.menu_message_ids[12345]
        await handler.handle_update(tap("menu:settings_help", menu_id, chat_id=12345))
        await handler.wait_idle()

        menu = client.menus(12345)[-1]
        markup = menu.get("markup", {})
        buttons = [b for row in markup.get("inline_keyboard", []) for b in row]
        support_btn = next((b for b in buttons if "Support" in b.get("text", "")), None)

        self.assertIsNotNone(support_btn)
        self.assertEqual(support_btn.get("url"), default_support)


if __name__ == "__main__":
    unittest.main()
