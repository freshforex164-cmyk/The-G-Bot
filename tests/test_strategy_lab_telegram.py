"""Tests for Strategy Laboratory Telegram HTML formatting, callback routing, and security.

Covers all 16 requirements of Strategy Laboratory Telegram interface:
1. /at_lab command output formatting.
2. Correct HTML parse mode (no raw HTML tags displayed to users).
3. Every inline keyboard callback.
4. Callback pattern matching (lab:*).
5. Callback acknowledgement (answerCallbackQuery).
6. Actual statistics API invocation.
7. Shadow statistics API invocation.
8. Statistics reset 2-step confirmation prompt and execution.
9. Experiment start.
10. Experiment pause.
11. Experiment stop 2-step confirmation prompt and execution.
12. Invalid experiment ID (404 error handling).
13. API timeout handling.
14. Backend error handling (sanitization and no credential leaks).
15. Unauthorized callback execution (non-administrator protection).
16. Callback navigation and Back functionality (lab:menu, menu:main).
"""

from __future__ import annotations

import asyncio
import html
import unittest
from typing import Any, Mapping
from unittest.mock import AsyncMock, patch

from autotrade_client import AutotradeError
from autotrade_commands import AutotradeCommands
from subscriber_store import SubscriberStore
from telegram_bot import TelegramCommandHandler


class FakeTelegramClient:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.edited: list[dict[str, Any]] = []
        self.answered_callbacks: list[str] = []
        self.deleted: list[tuple[int, int]] = []
        self.last_sent_message_id: dict[int, int] = {}

    async def send_message(
        self, chat_id: int | str, text: str, *, reply_markup: Mapping[str, Any] | None = None,
        parse_mode: str | None = "HTML"
    ) -> dict[str, Any]:
        msg_id = len(self.sent) + len(self.edited) + 1
        entry = {
            "message_id": msg_id,
            "chat_id": int(chat_id),
            "text": text,
            "reply_markup": reply_markup,
            "parse_mode": parse_mode,
        }
        self.sent.append(entry)
        self.last_sent_message_id[int(chat_id)] = msg_id
        return entry

    async def edit_message_text(
        self, chat_id: int | str, message_id: int, text: str, *,
        reply_markup: Mapping[str, Any] | None = None, parse_mode: str | None = "HTML"
    ) -> dict[str, Any]:
        entry = {
            "message_id": message_id,
            "chat_id": int(chat_id),
            "text": text,
            "reply_markup": reply_markup,
            "parse_mode": parse_mode,
        }
        self.edited.append(entry)
        self.last_sent_message_id[int(chat_id)] = message_id
        return entry

    async def edit_message_caption(
        self, chat_id: int | str, message_id: int, caption: str, *,
        reply_markup: Mapping[str, Any] | None = None, parse_mode: str | None = "HTML"
    ) -> dict[str, Any]:
        return await self.edit_message_text(chat_id, message_id, caption, reply_markup=reply_markup, parse_mode=parse_mode)

    async def answer_callback(self, callback_id: str) -> None:
        self.answered_callbacks.append(callback_id)

    async def delete_message(self, chat_id: int | str, message_id: int) -> None:
        self.deleted.append((int(chat_id), message_id))

    def last_message(self) -> dict[str, Any] | None:
        if self.edited:
            return self.edited[-1]
        if self.sent:
            return self.sent[-1]
        return None


class FakeLabClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.fail_error: AutotradeError | None = None
        self.experiments: list[dict[str, Any]] = [
            {
                "id": "exp_alpha",
                "name": "Alpha Trend 1m",
                "status": "running",
                "mode": "normal",
                "trading_type": "fixed",
                "expiry_seconds": 60,
                "shadow_enabled": True,
            },
            {
                "id": "exp_beta",
                "name": "Beta Reverse 30s",
                "status": "paused",
                "mode": "reverse",
                "trading_type": "martingale",
                "expiry_seconds": 30,
                "shadow_enabled": False,
            },
            {
                "id": "exp_gamma",
                "name": "Gamma Shadow 120s",
                "status": "stopped",
                "mode": "shadow",
                "trading_type": "fixed",
                "expiry_seconds": 120,
                "shadow_enabled": True,
            },
        ]
        self.stats_data: dict[str, Any] = {
            "actual": {
                "total_trades": 42,
                "settled_trades": 40,
                "open_trades": 1,
                "failed_trades": 1,
                "wins": 26,
                "losses": 14,
                "draws": 0,
                "win_rate": 65.0,
                "net_pnl": 128.50,
                "max_drawdown": 15.00,
                "longest_win_streak": 6,
                "longest_loss_streak": 2,
                "avg_execution_latency_ms": 14.2,
                "timing": {"count": 40, "avg_risk_latency_ms": 1.8, "avg_order_latency_ms": 12.4},
                "by_mode": {
                    "normal": {"trades": 25, "wins": 18, "losses": 7, "win_rate": 72.0, "net_profit": 95.0},
                    "reverse": {"trades": 15, "wins": 8, "losses": 7, "win_rate": 53.3, "net_profit": 33.5},
                },
                "by_trading_type": {
                    "fixed": {"trades": 30, "wins": 20, "losses": 10, "win_rate": 66.7, "net_profit": 80.0},
                    "martingale": {"trades": 10, "wins": 6, "losses": 4, "win_rate": 60.0, "net_profit": 48.5},
                },
            },
            "shadow": {
                "total_records": 42,
                "settled_records": 40,
                "wins": 14,
                "losses": 26,
                "draws": 0,
                "incomplete": 0,
                "hypothetical_win_rate": 35.0,
            },
            "experiment": {
                "id": "exp_alpha",
                "name": "Alpha Trend 1m",
            },
        }

    async def get_lab_stats(self, experiment_id: str | None = None, *, admin_uid=None) -> dict[str, Any]:
        self.calls.append(("get_lab_stats", experiment_id))
        if self.fail_error:
            raise self.fail_error
        return self.stats_data

    async def reset_lab_stats(self, experiment_id: str | None = None, *, admin_uid=None) -> dict[str, Any]:
        self.calls.append(("reset_lab_stats", experiment_id))
        if self.fail_error:
            raise self.fail_error
        return {"stats_baseline_at": "2026-12-15T09:00:00+00:00"}

    async def list_lab_experiments(self, *, admin_uid=None) -> list[dict[str, Any]]:
        self.calls.append(("list_lab_experiments", None))
        if self.fail_error:
            raise self.fail_error
        return self.experiments

    async def start_lab_experiment(self, exp_id: str, *, admin_uid=None) -> dict[str, Any]:
        self.calls.append(("start_lab_experiment", exp_id))
        if self.fail_error:
            raise self.fail_error
        for e in self.experiments:
            if e["id"] == exp_id:
                return {**e, "status": "running"}
        raise AutotradeError(404, "not_found", f"Experiment {exp_id} not found")

    async def pause_lab_experiment(self, exp_id: str, *, admin_uid=None) -> dict[str, Any]:
        self.calls.append(("pause_lab_experiment", exp_id))
        if self.fail_error:
            raise self.fail_error
        for e in self.experiments:
            if e["id"] == exp_id:
                return {**e, "status": "paused"}
        raise AutotradeError(404, "not_found", f"Experiment {exp_id} not found")

    async def stop_lab_experiment(self, exp_id: str, *, admin_uid=None) -> dict[str, Any]:
        self.calls.append(("stop_lab_experiment", exp_id))
        if self.fail_error:
            raise self.fail_error
        for e in self.experiments:
            if e["id"] == exp_id:
                return {**e, "status": "stopped"}
        raise AutotradeError(404, "not_found", f"Experiment {exp_id} not found")


class StrategyLabTelegramTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.admin_id = 9999
        self.user_id = 1111
        self.chat_id = 9999
        self.store = SubscriberStore(":memory:")
        self.tg_client = FakeTelegramClient()
        self.lab_client = FakeLabClient()

        self.handler = TelegramCommandHandler(
            self.tg_client,
            self.store,
            admin_id=self.admin_id,
            admin_chat_id=self.admin_id,
        )
        self.handler.autotrade = AutotradeCommands(
            client=self.lab_client,
            send=self.handler._autotrade_send,
        )

    async def _send_callback(self, data: str, sender_id: int, callback_id: str = "cb_123") -> None:
        last = self.tg_client.last_message()
        msg_id = last["message_id"] if last else 100
        update = {
            "update_id": 1,
            "callback_query": {
                "id": callback_id,
                "from": {"id": sender_id, "is_bot": False, "first_name": "Tester"},
                "message": {
                    "message_id": msg_id,
                    "chat": {"id": sender_id, "type": "private"},
                    "text": "Menu",
                },
                "data": data,
            },
        }
        await self.handler._handle_update(update)
        nav_tasks = getattr(self.handler, "_nav_tasks", set())
        if nav_tasks:
            await asyncio.gather(*list(nav_tasks), return_exceptions=True)
        await asyncio.sleep(0.01)

    def _make_callback_update(self, data: str, sender_id: int, callback_id: str = "cb_123") -> dict[str, Any]:
        return {
            "update_id": 1,
            "callback_query": {
                "id": callback_id,
                "from": {"id": sender_id, "is_bot": False, "first_name": "Tester"},
                "message": {
                    "message_id": 100,
                    "chat": {"id": sender_id, "type": "private"},
                    "text": "Menu",
                },
                "data": data,
            },
        }

    def _make_command_update(self, text: str, sender_id: int) -> dict[str, Any]:
        return {
            "update_id": 2,
            "message": {
                "message_id": 200,
                "from": {"id": sender_id, "is_bot": False, "first_name": "Tester"},
                "chat": {"id": sender_id, "type": "private"},
                "text": text,
            },
        }

    # -------------------------------------------------------------
    # 1. /at_lab command output formatting
    # -------------------------------------------------------------
    async def test_01_at_lab_command_output_formatting(self) -> None:
        update = self._make_command_update("/at_lab", self.admin_id)
        await self.handler._handle_update(update)

        msg = self.tg_client.last_message()
        self.assertIsNotNone(msg)
        text = msg["text"]
        self.assertIn("Strategy Laboratory &amp; Experiment Manager", text)
        self.assertIn("/at_lab stats", text)
        self.assertIn("/at_lab shadow", text)
        self.assertIn("/at_lab reset", text)
        self.assertIn("/at_lab experiments", text)
        self.assertIn("/at_lab start", text)

    # -------------------------------------------------------------
    # 2. Correct HTML parse mode (no raw HTML tags displayed)
    # -------------------------------------------------------------
    async def test_02_correct_html_parse_mode_no_raw_tags(self) -> None:
        update = self._make_command_update("/at_lab", self.admin_id)
        await self.handler._handle_update(update)

        msg = self.tg_client.last_message()
        self.assertEqual(msg["parse_mode"], "HTML")
        # Ensure tags are real HTML tags, not escaped entities &lt;b&gt;
        self.assertIn("<b>Strategy Laboratory &amp; Experiment Manager</b>", msg["text"])
        self.assertNotIn("&lt;b&gt;", msg["text"])
        self.assertNotIn("&lt;code&gt;/at_lab", msg["text"])

    # -------------------------------------------------------------
    # 3. Every inline keyboard callback construction
    # -------------------------------------------------------------
    async def test_03_every_inline_keyboard_callback_present(self) -> None:
        update = self._make_command_update("/at_lab", self.admin_id)
        await self.handler._handle_update(update)

        msg = self.tg_client.last_message()
        markup = msg["reply_markup"]
        self.assertIsNotNone(markup)
        callbacks = [btn["callback_data"] for row in markup["inline_keyboard"] for btn in row]
        self.assertIn("lab:stats", callbacks)
        self.assertIn("lab:shadow", callbacks)
        self.assertIn("lab:experiments", callbacks)
        self.assertIn("lab:reset", callbacks)
        self.assertIn("lab:refresh", callbacks)
        self.assertIn("menu:main", callbacks)

    # -------------------------------------------------------------
    # 4. Callback pattern matching (lab:*)
    # -------------------------------------------------------------
    async def test_04_callback_pattern_matching_lab_prefix(self) -> None:
        await self._send_callback("lab:stats", self.admin_id)

        self.assertIn(("get_lab_stats", None), self.lab_client.calls)

    # -------------------------------------------------------------
    # 5. Callback acknowledgement (answerCallbackQuery)
    # -------------------------------------------------------------
    async def test_05_callback_acknowledgement_promptly_called(self) -> None:
        update = self._make_callback_update("lab:stats", self.admin_id, callback_id="test_ack_999")
        await self.handler._handle_update(update)

        self.assertIn("test_ack_999", self.tg_client.answered_callbacks)

    # -------------------------------------------------------------
    # 6. Actual statistics API invocation
    # -------------------------------------------------------------
    async def test_06_actual_statistics_api_invocation(self) -> None:
        await self._send_callback("lab:stats", self.admin_id)

        msg = self.tg_client.last_message()
        self.assertIn("Strategy Laboratory · Statistics", msg["text"])
        self.assertIn("Total Actual Trades:</b> 42", msg["text"])
        self.assertIn("Win Rate:</b> 65.0%", msg["text"])
        self.assertIn("Net P&amp;L:</b> $+128.50", msg["text"])
        self.assertIn("NORMAL:", msg["text"])
        self.assertIn("REVERSE:", msg["text"])

    # -------------------------------------------------------------
    # 7. Shadow statistics API invocation
    # -------------------------------------------------------------
    async def test_07_shadow_statistics_api_invocation(self) -> None:
        await self._send_callback("lab:shadow", self.admin_id)

        msg = self.tg_client.last_message()
        self.assertIn("Strategy Laboratory · Shadow Tracking", msg["text"])
        self.assertIn("Total Shadow Records:</b> 42", msg["text"])
        self.assertIn("Hypothetical Win Rate:</b> 35.0%", msg["text"])

    # -------------------------------------------------------------
    # 8. Statistics reset 2-step confirmation prompt and execution
    # -------------------------------------------------------------
    async def test_08_statistics_reset_confirmation_and_execution(self) -> None:
        # Step 1: Initial tap displays confirmation prompt
        await self._send_callback("lab:reset", self.admin_id)

        msg1 = self.tg_client.last_message()
        self.assertIn("Reset Statistics Reporting Baseline?", msg1["text"])
        self.assertIn("Historical trade records will NOT be deleted", msg1["text"])

        markup1 = msg1["reply_markup"]
        confirm_btn = [btn for row in markup1["inline_keyboard"] for btn in row if btn["callback_data"] == "lab:reset:confirm"]
        self.assertTrue(len(confirm_btn) == 1)

        # Ensure reset endpoint was NOT called yet
        self.assertNotIn(("reset_lab_stats", None), self.lab_client.calls)

        # Step 2: Confirm reset
        await self._send_callback("lab:reset:confirm", self.admin_id)

        self.assertIn(("reset_lab_stats", None), self.lab_client.calls)
        msg2 = self.tg_client.last_message()
        self.assertIn("Statistics Baseline Reset", msg2["text"])
        self.assertIn("Historical trade records are permanently preserved", msg2["text"])

    # -------------------------------------------------------------
    # 9. Experiment start
    # -------------------------------------------------------------
    async def test_09_experiment_start_execution(self) -> None:
        await self._send_callback("lab:start:exp_alpha", self.admin_id)

        self.assertIn(("start_lab_experiment", "exp_alpha"), self.lab_client.calls)
        msg = self.tg_client.last_message()
        self.assertIn("Experiment Started:", msg["text"])
        self.assertIn("Alpha Trend 1m", msg["text"])
        self.assertIn("Running (Demo-only)", msg["text"])

    # -------------------------------------------------------------
    # 10. Experiment pause
    # -------------------------------------------------------------
    async def test_10_experiment_pause_execution(self) -> None:
        await self._send_callback("lab:pause:exp_alpha", self.admin_id)

        self.assertIn(("pause_lab_experiment", "exp_alpha"), self.lab_client.calls)
        msg = self.tg_client.last_message()
        self.assertIn("Experiment Paused:", msg["text"])
        self.assertIn("exp_alpha", msg["text"])

    # -------------------------------------------------------------
    # 11. Experiment stop 2-step confirmation prompt and execution
    # -------------------------------------------------------------
    async def test_11_experiment_stop_confirmation_and_execution(self) -> None:
        # Step 1: Prompt
        await self._send_callback("lab:stop:exp_alpha", self.admin_id)

        msg1 = self.tg_client.last_message()
        self.assertIn("Stop Experiment:", msg1["text"])
        self.assertIn("exp_alpha", msg1["text"])

        # Not called yet
        self.assertNotIn(("stop_lab_experiment", "exp_alpha"), self.lab_client.calls)

        # Step 2: Confirm
        await self._send_callback("lab:stop:confirm:exp_alpha", self.admin_id)

        self.assertIn(("stop_lab_experiment", "exp_alpha"), self.lab_client.calls)
        msg2 = self.tg_client.last_message()
        self.assertIn("Experiment Stopped:", msg2["text"])

    # -------------------------------------------------------------
    # 12. Invalid experiment ID (404 error handling)
    # -------------------------------------------------------------
    async def test_12_invalid_experiment_id_not_found(self) -> None:
        await self._send_callback("lab:start:nonexistent_exp", self.admin_id)

        msg = self.tg_client.last_message()
        self.assertIn("Experiment Not Found", msg["text"])

    # -------------------------------------------------------------
    # 13. API timeout handling
    # -------------------------------------------------------------
    async def test_13_api_timeout_handling(self) -> None:
        self.lab_client.fail_error = AutotradeError(0, "timeout", "Connection timed out")
        await self._send_callback("lab:stats", self.admin_id)

        msg = self.tg_client.last_message()
        self.assertIn("Service Timeout", msg["text"])

    # -------------------------------------------------------------
    # 14. Backend error handling (sanitization, no credential leaks)
    # -------------------------------------------------------------
    async def test_14_backend_error_sanitization_no_sensitive_leaks(self) -> None:
        # Simulate an internal DB error with connection string
        self.lab_client.fail_error = AutotradeError(500, "internal_error", "postgresql://admin:secretPass@db.internal:5432/live")
        await self._send_callback("lab:stats", self.admin_id)

        msg = self.tg_client.last_message()
        self.assertIn("Laboratory Operation Failed", msg["text"])
        self.assertNotIn("secretPass", msg["text"])
        self.assertNotIn("postgresql://", msg["text"])

    # -------------------------------------------------------------
    # 15. Unauthorized callback execution (non-admin blocked)
    # -------------------------------------------------------------
    async def test_15_unauthorized_callback_execution_blocked(self) -> None:
        # Non-admin user tries to trigger reset
        await self._send_callback("lab:reset:confirm", self.user_id)

        # Reset must NOT have been called
        self.assertNotIn(("reset_lab_stats", None), self.lab_client.calls)

        # Non-admin tries /at_lab command
        cmd_update = self._make_command_update("/at_lab", self.user_id)
        initial_sent_count = len(self.tg_client.sent)
        await self.handler._handle_update(cmd_update)
        # Should be silently dropped (admin-only security)
        self.assertEqual(len(self.tg_client.sent), initial_sent_count)

    # -------------------------------------------------------------
    # 16. Callback navigation and Back functionality
    # -------------------------------------------------------------
    async def test_16_callback_navigation_and_back_functionality(self) -> None:
        # 1. From stats, tap lab:menu -> returns to lab overview
        await self._send_callback("lab:menu", self.admin_id)
        msg_menu = self.tg_client.last_message()
        self.assertIn("Strategy Laboratory &amp; Experiment Manager", msg_menu["text"])

        # 2. Tap menu:main -> returns to main menu
        await self._send_callback("menu:main", self.admin_id)
        msg_main = self.tg_client.last_message()
        self.assertIn("Goodness AI Trader", msg_main["text"])


if __name__ == "__main__":
    unittest.main()
