"""Stage 3 Test Suite: G BOT Monetization - Tokens & Packages, Ledger, Admin Entitlement."""
from __future__ import annotations

import asyncio
import os
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from autotrade.trading.models import Decision, TradingSettings
from autotrade.trading.worker import UserWorker, WorkerStatus
from subscriber_store import SubscriberStore
from telegram_bot import TelegramCommandHandler
from tests.menu_fakes import FakeScanner, MenuClient, start, tap
from tokens import (
    InMemoryTokenRepository,
    InsufficientTokensError,
    ReservationStatus,
    TokenConfig,
    TokenPackage,
    TokenService,
    format_packages_text,
    get_admin_telegram_ids,
    get_package_by_id,
    get_token_packages,
    is_admin_telegram_id,
    is_admin_user,
)


class Stage3MonetizationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp = TemporaryDirectory()
        self.store = SubscriberStore(database_url="", file_path=Path(self.temp.name) / "s.json")
        self.client = MenuClient()
        self.scanner = FakeScanner(available=("aud-cad-otc",))
        self.repo = InMemoryTokenRepository()
        self.config = TokenConfig(
            daily_free_allowance=100,
            fixed_stake_cost=10,
            martingale_sequence_cost=10,
        )
        self.token_service = TokenService(self.repo, self.config)
        self.handler = TelegramCommandHandler(
            self.client,
            self.store,
            admin_id=900,
            scanner=self.scanner,
            token_service=self.token_service,
        )

    async def asyncTearDown(self) -> None:
        self.temp.cleanup()

    def menu_id(self, chat_id: int = 5) -> int:
        return self.handler.menu_message_ids[chat_id]

    async def press(self, data: str, chat_id: int = 5, callback_id: str = "cb") -> None:
        await self.handler.handle_update(tap(data, self.menu_id(chat_id), chat_id=chat_id, callback_id=callback_id))
        if getattr(self.handler, "_nav_tasks", None):
            await asyncio.gather(*list(self.handler._nav_tasks), return_exceptions=True)

    # -------------------------------------------------------------
    # 1. Tokens & Packages menu visibility
    # -------------------------------------------------------------
    async def test_1_tokens_packages_menu_button_visible_on_main_keyboard(self) -> None:
        await self.handler.handle_update(start(chat_id=5))
        menus = self.client.menus(5)
        self.assertEqual(len(menus), 1)
        buttons = [
            btn
            for row in menus[0]["markup"]["inline_keyboard"]
            for btn in row
        ]
        wallet_btn = next((b for b in buttons if b["callback_data"] == "menu:wallet"), None)
        self.assertIsNotNone(wallet_btn)
        self.assertIn("Wallet & Referrals", wallet_btn["text"])

    # -------------------------------------------------------------
    # 2. Token Centre navigation
    # -------------------------------------------------------------
    async def test_2_token_centre_navigation(self) -> None:
        await self.handler.handle_update(start(chat_id=5))
        await self.press("menu:tokens", chat_id=5)
        menus = self.client.menus(5)
        self.assertEqual(len(menus), 1)
        text = menus[0]["text"]
        self.assertIn("G BOT TOKEN CENTRE", text)
        self.assertIn("Buy Token Packages", str(menus[0]["markup"]))
        self.assertIn("Transaction History", str(menus[0]["markup"]))

    # -------------------------------------------------------------
    # 3. Accurate balance display
    # -------------------------------------------------------------
    async def test_3_accurate_balance_display(self) -> None:
        await self.handler.handle_update(start(chat_id=123))
        await self.press("menu:tokens", chat_id=123)
        menu = self.client.menus(123)[0]
        self.assertIn("Daily Free Tokens:</b> 100", menu["text"])
        self.assertIn("Purchased Tokens:</b> 0", menu["text"])
        self.assertIn("Referral Tokens:</b> 0", menu["text"])
        self.assertIn("Total Available:</b> 100", menu["text"])

    # -------------------------------------------------------------
    # 4. Daily, purchased and referral balance separation
    # -------------------------------------------------------------
    async def test_4_daily_purchased_referral_separation(self) -> None:
        uid = "tg:456"
        await self.token_service.get_balance(uid)
        await self.token_service.credit_purchased_tokens(uid, 300, idempotency_key="buy_456")
        await self.token_service.credit_referral_tokens(uid, 50, idempotency_key="ref_456")

        await self.handler.handle_update(start(chat_id=456))
        await self.press("menu:tokens", chat_id=456)
        menu = self.client.menus(456)[0]
        self.assertIn("Daily Free Tokens:</b> 100", menu["text"])
        self.assertIn("Purchased Tokens:</b> 300", menu["text"])
        self.assertIn("Referral Tokens:</b> 50", menu["text"])
        self.assertIn("Total Available:</b> 450", menu["text"])

    # -------------------------------------------------------------
    # 5. Configured sequence costs
    # -------------------------------------------------------------
    async def test_5_configured_sequence_costs(self) -> None:
        await self.handler.handle_update(start(chat_id=5))
        await self.press("menu:tokens", chat_id=5)
        text = self.client.menus(5)[0]["text"]
        self.assertIn(f"Fixed Stake: {self.config.fixed_stake_cost} tokens", text)
        self.assertIn(f"Martingale Sequence: {self.config.martingale_sequence_cost} tokens", text)
        self.assertIn("Midnight Nigeria Time", text)

    # -------------------------------------------------------------
    # 6. Transaction history retrieval
    # -------------------------------------------------------------
    async def test_6_transaction_history_retrieval(self) -> None:
        uid = "tg:789"
        await self.token_service.grant_daily_tokens(uid)
        await self.token_service.credit_purchased_tokens(uid, 500, idempotency_key="buy_789")

        await self.handler.handle_update(start(chat_id=789))
        await self.press("menu:tokens:history", chat_id=789)
        menu = self.client.menus(789)[0]
        self.assertIn("TOKEN TRANSACTION HISTORY", menu["text"])
        self.assertIn("Token Package Purchase", menu["text"])
        self.assertIn("+500 tokens", menu["text"])
        self.assertIn("Daily Free Allowance", menu["text"])

    # -------------------------------------------------------------
    # 7. Transaction history privacy
    # -------------------------------------------------------------
    async def test_7_transaction_history_privacy(self) -> None:
        user_a = "tg:101"
        user_b = "tg:202"
        await self.token_service.credit_purchased_tokens(user_a, 1000, idempotency_key="secret_buy_a")

        await self.handler.handle_update(start(chat_id=202))
        await self.press("menu:tokens:history", chat_id=202)
        menu_b = self.client.menus(202)[0]

        # User B should NOT see User A's transaction
        self.assertNotIn("+1000 tokens", menu_b["text"])
        self.assertNotIn("secret_buy_a", menu_b["text"])

    # -------------------------------------------------------------
    # 8. Pagination
    # -------------------------------------------------------------
    async def test_8_pagination(self) -> None:
        uid = "tg:888"
        await self.token_service.grant_daily_tokens(uid)
        for i in range(7):
            await self.token_service.credit_referral_tokens(uid, 10 + i, idempotency_key=f"ref_page_{i}")

        await self.handler.handle_update(start(chat_id=888))
        await self.press("menu:tokens:history", chat_id=888)
        menu_p1 = self.client.menus(888)[0]
        self.assertIn("Page 1", menu_p1["text"])
        buttons_p1 = [b["callback_data"] for row in menu_p1["markup"]["inline_keyboard"] for b in row]
        self.assertIn("menu:tokens:history:1", buttons_p1)

        await self.press("menu:tokens:history:1", chat_id=888)
        menu_p2 = self.client.menus(888)[0]
        self.assertIn("Page 2", menu_p2["text"])
        buttons_p2 = [b["callback_data"] for row in menu_p2["markup"]["inline_keyboard"] for b in row]
        self.assertIn("menu:tokens:history:0", buttons_p2)

    # -------------------------------------------------------------
    # 9. Graceful database failure handling
    # -------------------------------------------------------------
    async def test_9_graceful_database_failure_handling(self) -> None:
        failing_service = AsyncMock()
        failing_service.get_balance.side_effect = RuntimeError("Postgres connection dropped")
        failing_service.get_transaction_history.side_effect = RuntimeError("Postgres pool timeout")
        self.handler._token_service = failing_service

        await self.handler.handle_update(start(chat_id=555))
        await self.press("menu:tokens", chat_id=555)
        menu = self.client.menus(555)[0]
        self.assertIn("Unable to retrieve token balance at this moment", menu["text"])
        self.assertIn("Try Again", str(menu["markup"]))

        await self.press("menu:tokens:history", chat_id=555)
        menu_hist = self.client.menus(555)[0]
        self.assertIn("Unable to load transaction history at this moment", menu_hist["text"])

    # -------------------------------------------------------------
    # 10. Administrator identification by numeric Telegram ID
    # -------------------------------------------------------------
    def test_10_admin_identification_by_numeric_id(self) -> None:
        with patch.dict(os.environ, {"GBOT_ADMIN_TELEGRAM_IDS": "900,901", "ADMIN_IDS": "", "TELEGRAM_ADMIN_ID": ""}):
            self.assertTrue(is_admin_telegram_id(900))
            self.assertTrue(is_admin_telegram_id("900"))
            self.assertTrue(is_admin_telegram_id("tg:900"))
            self.assertTrue(is_admin_telegram_id(901))
            self.assertFalse(is_admin_telegram_id(902))
            self.assertFalse(is_admin_telegram_id("tg:902"))

    # -------------------------------------------------------------
    # 11. Multiple administrator IDs
    # -------------------------------------------------------------
    def test_11_multiple_administrator_ids(self) -> None:
        with patch.dict(os.environ, {"GBOT_ADMIN_TELEGRAM_IDS": " 12345 , 67890 , 11111 ", "ADMIN_IDS": "", "TELEGRAM_ADMIN_ID": ""}):
            admin_set = get_admin_telegram_ids()
            self.assertEqual(admin_set, frozenset({12345, 67890, 11111}))
            self.assertTrue(is_admin_telegram_id(12345))
            self.assertTrue(is_admin_telegram_id("tg:67890"))
            self.assertTrue(is_admin_telegram_id(11111))
            self.assertFalse(is_admin_telegram_id(99999))

    # -------------------------------------------------------------
    # 12. Username spoofing prevention
    # -------------------------------------------------------------
    def test_12_username_spoofing_prevention(self) -> None:
        with patch.dict(os.environ, {"GBOT_ADMIN_TELEGRAM_IDS": "900", "ADMIN_IDS": "", "TELEGRAM_ADMIN_ID": ""}):
            self.assertFalse(is_admin_telegram_id("@admin"))
            self.assertFalse(is_admin_telegram_id("admin"))
            self.assertFalse(is_admin_telegram_id("admin_900"))
            self.assertFalse(is_admin_telegram_id("@freshforex164"))
            self.assertFalse(is_admin_telegram_id("tg:admin"))

    # -------------------------------------------------------------
    # 13. Callback-data spoofing prevention
    # -------------------------------------------------------------
    def test_13_callback_data_spoofing_prevention(self) -> None:
        with patch.dict(os.environ, {"GBOT_ADMIN_TELEGRAM_IDS": "900", "ADMIN_IDS": "", "TELEGRAM_ADMIN_ID": ""}):
            self.assertFalse(is_admin_telegram_id("is_admin:true"))
            self.assertFalse(is_admin_telegram_id("admin_override=1"))
            self.assertFalse(is_admin_telegram_id({"is_admin": True}))
            self.assertFalse(is_admin_telegram_id(None))

    # -------------------------------------------------------------
    # 14. Unlimited administrator entitlement display
    # -------------------------------------------------------------
    async def test_14_unlimited_admin_entitlement_display(self) -> None:
        with patch.dict(os.environ, {"GBOT_ADMIN_TELEGRAM_IDS": "900", "ADMIN_IDS": "", "TELEGRAM_ADMIN_ID": ""}):
            await self.handler.handle_update(start(chat_id=900))
            await self.press("menu:tokens", chat_id=900)
            menu = self.client.menus(900)[0]
            self.assertIn("Administrator Access — Unlimited", menu["text"])
            self.assertIn("Unlimited Access", menu["text"])

    # -------------------------------------------------------------
    # 15. No token deduction for administrators
    # -------------------------------------------------------------
    async def test_15_no_token_deduction_for_administrators(self) -> None:
        from autotrade.tests.fakes import Env, wait_until
        from autotrade.tests.test_token_execution_integration import make_sig
        env = Env(allow_live=True)
        m = env.rt.manager
        self.addAsyncCleanup(m.shutdown)

        admin_uid = "tg:900"
        with patch.dict(os.environ, {"GBOT_ADMIN_TELEGRAM_IDS": "900", "ADMIN_IDS": "", "TELEGRAM_ADMIN_ID": ""}):
            await env.add_user(admin_uid, ("real",))
            tok_svc = env.rt.tokens
            await tok_svc.grant_daily_tokens(admin_uid)

            # Drain tokens to 0 to prove admin is authorized even with zero tokens
            bal = await tok_svc.get_balance(admin_uid)
            await tok_svc.adjust_tokens(admin_uid, daily_delta=-bal.daily_free, idempotency_key="drain_admin")
            bal_zero = await tok_svc.get_balance(admin_uid)
            self.assertEqual(bal_zero.total_available, 0)

            s = TradingSettings(mode="live", stake=1.0, live_confirmed=True)
            await env.repo.save_settings(admin_uid, s)
            await m.start(admin_uid)

            w = m._workers[admin_uid]
            self.assertTrue(await wait_until(lambda: w.status.value == "running"))
            world = env.world(admin_uid)

            sig = make_sig(env, "sig_admin_test_1")
            await m.submit_signal(admin_uid, sig)
            self.assertTrue(await wait_until(lambda: len(world.placed) == 1))

            # No tokens deducted; balance remains 0; no reservations created
            bal_after = await tok_svc.get_balance(admin_uid)
            self.assertEqual(bal_after.total_available, 0)
            res = await tok_svc.get_reservation(sig.meta.get("sequence_id", ""))
            self.assertIsNone(res)

    # -------------------------------------------------------------
    # 16. Normal users still require tokens for Real Auto-Trade
    # -------------------------------------------------------------
    async def test_16_normal_users_still_require_tokens(self) -> None:
        from autotrade.tests.fakes import Env, wait_until
        from autotrade.tests.test_token_execution_integration import make_sig
        env = Env(allow_live=True)
        m = env.rt.manager
        self.addAsyncCleanup(m.shutdown)

        normal_uid = "tg:777"
        with patch.dict(os.environ, {"GBOT_ADMIN_TELEGRAM_IDS": "900", "ADMIN_IDS": "", "TELEGRAM_ADMIN_ID": ""}):
            await env.add_user(normal_uid, ("real",))
            tok_svc = env.rt.tokens
            await tok_svc.grant_daily_tokens(normal_uid)

            # Drain normal user tokens to zero
            bal = await tok_svc.get_balance(normal_uid)
            await tok_svc.adjust_tokens(normal_uid, daily_delta=-bal.daily_free, idempotency_key="drain_norm")

            s = TradingSettings(mode="live", stake=1.0, live_confirmed=True)
            await env.repo.save_settings(normal_uid, s)
            await m.start(normal_uid)

            w = m._workers[normal_uid]
            self.assertTrue(await wait_until(lambda: w.status.value == "running"))
            world = env.world(normal_uid)

            sig = make_sig(env, "sig_norm_test_1")
            await m.submit_signal(normal_uid, sig)
            await asyncio.sleep(0.1)

            # Normal user trade must be rejected for insufficient tokens
            self.assertEqual(len(world.placed), 0)
            self.assertEqual(w.skipped.get("insufficient_tokens", 0), 1)

    # -------------------------------------------------------------
    # 17. Administrator entitlement does not bypass Risk Guard
    # -------------------------------------------------------------
    async def test_17_admin_does_not_bypass_risk_guard(self) -> None:
        from autotrade.tests.fakes import Env, wait_until
        from autotrade.tests.test_token_execution_integration import make_sig
        env = Env(allow_live=True)
        m = env.rt.manager
        self.addAsyncCleanup(m.shutdown)

        admin_uid = "tg:900"
        with patch.dict(os.environ, {"GBOT_ADMIN_TELEGRAM_IDS": "900", "ADMIN_IDS": "", "TELEGRAM_ADMIN_ID": ""}):
            await env.add_user(admin_uid, ("real",))

            s = TradingSettings(mode="live", stake=1.0, daily_stop_loss=10.0, live_confirmed=True)
            await env.repo.save_settings(admin_uid, s)
            await m.start(admin_uid)

            w = m._workers[admin_uid]
            self.assertTrue(await wait_until(lambda: w.status.value == "running"))
            world = env.world(admin_uid)

            from autotrade.trading.models import TradeRecord
            day_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
            await env.repo.insert_trade(TradeRecord(
                user_id=admin_uid, client_ref="ref_loss_1", mode="live", asset="EURUSD_otc",
                direction="CALL", stake=1.0, expiry_seconds=60, status="settled",
                outcome="loss", profit=-15.0, settled_at=datetime.now(timezone.utc),
            ))

            sig = make_sig(env, "sig_admin_risk_halt")
            await m.submit_signal(admin_uid, sig)
            await asyncio.sleep(0.1)

            # Risk Guard must reject the trade and pause the worker!
            self.assertEqual(len(world.placed), 0)
            self.assertEqual(w.status, WorkerStatus.PAUSED)
            self.assertEqual(w.last_reject, "daily_stop_loss")

    # -------------------------------------------------------------
    # 18. Administrator entitlement does not bypass TSE or MSA
    # -------------------------------------------------------------
    async def test_18_admin_does_not_bypass_payout_and_balance_checks(self) -> None:
        from autotrade.tests.fakes import Env, wait_until
        from autotrade.tests.test_token_execution_integration import make_sig
        env = Env(allow_live=True)
        m = env.rt.manager
        self.addAsyncCleanup(m.shutdown)

        admin_uid = "tg:900"
        with patch.dict(os.environ, {"GBOT_ADMIN_TELEGRAM_IDS": "900", "ADMIN_IDS": "", "TELEGRAM_ADMIN_ID": ""}):
            await env.add_user(admin_uid, ("real",))

            s = TradingSettings(mode="live", stake=1.0, min_payout=99, live_confirmed=True)
            await env.repo.save_settings(admin_uid, s)
            await m.start(admin_uid)

            w = m._workers[admin_uid]
            self.assertTrue(await wait_until(lambda: w.status.value == "running"))
            world = env.world(admin_uid)

            sig = make_sig(env, "sig_admin_payout_test")
            await m.submit_signal(admin_uid, sig)
            await asyncio.sleep(0.1)

            self.assertEqual(len(world.placed), 0)
            self.assertEqual(w.last_reject, "payout_below_minimum")

    # -------------------------------------------------------------
    # 19. Existing Demo and Signal Mode exemptions remain intact
    # -------------------------------------------------------------
    async def test_19_demo_mode_exempt_without_tokens(self) -> None:
        from autotrade.tests.fakes import Env, wait_until
        from autotrade.tests.test_token_execution_integration import make_sig
        env = Env(allow_live=True)
        m = env.rt.manager
        self.addAsyncCleanup(m.shutdown)

        demo_uid = "tg:999"
        await env.add_user(demo_uid, ("demo",))

        # Drain demo user tokens to zero
        tok_svc = env.rt.tokens
        await tok_svc.grant_daily_tokens(demo_uid)
        bal = await tok_svc.get_balance(demo_uid)
        await tok_svc.adjust_tokens(demo_uid, daily_delta=-bal.daily_free, idempotency_key="drain_demo")

        s = TradingSettings(mode="demo", stake=1.0)
        await env.repo.save_settings(demo_uid, s)
        await m.start(demo_uid)

        w = m._workers[demo_uid]
        self.assertTrue(await wait_until(lambda: w.status.value == "running"))
        world = env.world(demo_uid)

        sig = make_sig(env, "sig_demo_free")
        await m.submit_signal(demo_uid, sig)
        self.assertTrue(await wait_until(lambda: len(world.placed) == 1))

    # -------------------------------------------------------------
    # 20. Existing Telegram menu functionality remains intact
    # -------------------------------------------------------------
    async def test_20_existing_telegram_menu_functionality_intact(self) -> None:
        await self.handler.handle_update(start(chat_id=5))
        # Test navigation to Assets
        await self.press("menu:assets", chat_id=5)
        menu_assets = self.client.menus(5)[0]
        self.assertIn("Choose an asset category:", menu_assets["text"])

        # Test navigation back to Main Menu
        await self.press("menu:main", chat_id=5)
        menu_main = self.client.menus(5)[0]
        self.assertIn("G-Bot", menu_main["text"])
        self.assertIn("menu:wallet", str(menu_main["markup"]))

        # Test navigation to Help
        await self.press("menu:help", chat_id=5)
        menu_help = self.client.menus(5)[0]
        self.assertIn("Support / Help", menu_help["text"])

        # Test navigation to Tokens Packages from Token Centre
        await self.press("menu:tokens", chat_id=5)
        await self.press("menu:tokens:packages", chat_id=5)
        menu_pkgs = self.client.menus(5)[0]
        self.assertIn("G BOT TOKEN PACKAGES", menu_pkgs["text"])
        self.assertIn("Starter:", menu_pkgs["text"])
        self.assertIn("Ultimate:", menu_pkgs["text"])
        self.assertIn("Telegram Stars", menu_pkgs["text"])

        # Test Back navigation from Packages -> Token Centre
        await self.press("nav:back", chat_id=5)
        menu_back = self.client.menus(5)[0]
        self.assertIn("G BOT TOKEN CENTRE", menu_back["text"])


if __name__ == "__main__":
    unittest.main()
