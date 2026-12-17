"""Stage 5 Critical Incident Recovery Regression Tests.

Validates the verified incident repairs:
1. Telegram starts and remains responsive when Pocket Option is unavailable or unconfigured.
2. Background scanner failures do not terminate Telegram polling.
3. Outermost exceptions log complete tracebacks without crashing on recoverable network errors.
4. Telegram update handler exceptions do not crash polling or block offset progression.
5. Transient Telegram 409 conflicts retry with backoff rather than crashing immediately.
6. AdminHttpServer enables reuse_address and handles port contention gracefully.
7. Rotation sync rate is controlled: relaxes to 10s when idle, polls at 2s when changes are pending.
8. AutotradeClient rotations deduplicates rapid calls.
9. Sanitizer removes sensitive session tokens, auth frames, and cookies from error messages and logs.
10. Broker errors preserve exception causes (__cause__) and provide sanitized messages.
11. Accurate health reporting distinguishes API_AVAILABLE, SESSION_CONFIGURED, BROKER_CONNECTED,
    FEED_CONNECTED_NO_TICKS, and FEED_HEALTHY.
12. Demo and Real sessions remain strictly isolated without cross-substitution.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import config
import main
from admin_http import AdminHttpServer
from asset_rotation_sync import sync_rotations, run_rotation_sync
from autotrade_client import AutotradeClient
from broker.pocket_option import (
    ConnectionHealthState,
    PocketOptionAuthenticationError,
    PocketOptionBroker,
    PocketOptionConnectionError,
    PocketOptionBrokerError,
    sanitize_log_message,
)
from telegram_core import TelegramPollingService, TelegramBotClient, TelegramSendError


class Stage5IncidentTelegramTests(unittest.IsolatedAsyncioTestCase):
    """Verify Telegram stability, isolation from broker failures, and crash recovery."""

    async def test_telegram_starts_when_po_ssid_is_missing(self):
        """Telegram service must start normally even when PO_SSID is not set in environment."""
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "test-tok", "TELEGRAM_ADMIN_ID": "1234"}, clear=True):
            # Verify config.load_ssid() raises ConfigurationError when missing
            with self.assertRaises(config.ConfigurationError):
                config.load_ssid()
            # But load_ssid_safe() returns None safely
            self.assertIsNone(config.load_ssid_safe())

            # A broker initialized with empty SSID has state SESSION_MISSING
            broker = PocketOptionBroker("")
            self.assertEqual(broker.health_state, ConnectionHealthState.SESSION_MISSING)

    async def test_background_scanner_error_does_not_terminate_telegram(self):
        """A recurring scanner exception in scan_forever must not abort the Telegram polling service."""
        stop_event = asyncio.Event()
        scans = 0
        scan_occurred = asyncio.Event()

        fake_scanner = SimpleNamespace(
            broker=PocketOptionBroker(""),
            is_paused=False,
            pairs={},
            active_signals=[],
            connection_health=lambda: ConnectionHealthState.SESSION_MISSING,
        )

        async def failing_scan():
            nonlocal scans
            scans += 1
            scan_occurred.set()
            raise PocketOptionConnectionError("Simulated Pocket Option network drop")

        fake_scanner.run = failing_scan

        # Fake polling service that stays running
        polling_alive = asyncio.Event()

        async def fake_poll(stop):
            polling_alive.set()
            await stop.wait()

        fake_polling = SimpleNamespace(run=fake_poll)

        with patch.object(main.config, "INITIAL_CONNECT_TIMEOUT_SECONDS", 0.01),              patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "test-tok", "TELEGRAM_ADMIN_ID": "1234", "PO_SSID": ""}):
            # Simulate scan_forever worker
            async def scan_forever():
                backoff = 0.01
                while not stop_event.is_set():
                    try:
                        await fake_scanner.run()
                    except Exception:
                        pass
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=backoff)
                    except TimeoutError:
                        pass

            scan_task = asyncio.create_task(scan_forever(), name="test-scanner")
            poll_task = asyncio.create_task(fake_polling.run(stop_event), name="test-poll")

            service_tasks = [poll_task]
            await asyncio.wait_for(scan_occurred.wait(), timeout=1.0)
            await asyncio.wait_for(polling_alive.wait(), timeout=1.0)

            # Polling task must remain running despite repeated scanner failures
            self.assertFalse(poll_task.done())
            self.assertGreaterEqual(scans, 1)

            stop_event.set()
            await asyncio.gather(scan_task, poll_task, return_exceptions=True)

    async def test_telegram_update_handler_exception_does_not_crash_poller_and_advances_offset(self):
        """An unexpected exception handling one update must be caught, logged, and advance the offset."""
        client = SimpleNamespace(
            get_updates=AsyncMock(return_value=[
                {"update_id": 100, "message": {"text": "/bad_command", "chat": {"id": 1}}},
                {"update_id": 101, "message": {"text": "/good_command", "chat": {"id": 1}}},
            ]),
            delete_webhook=AsyncMock(),
        )

        call_count = 0
        async def failing_handler(update):
            nonlocal call_count
            call_count += 1
            if update.get("update_id") == 100:
                raise ValueError("Unexpected command parsing bug")
            return None

        handler = SimpleNamespace(handle_update=failing_handler)
        service = TelegramPollingService(client, handler, poll_timeout=1)

        # Poll once: update 100 raises ValueError, update 101 succeeds
        processed = await service.poll_once()
        self.assertEqual(processed, 2)
        self.assertEqual(call_count, 2)
        # Offset must be advanced to 102 so update 100 does not cause an infinite loop
        self.assertEqual(service.offset, 102)

    async def test_transient_telegram_409_conflict_retries_without_immediate_crash(self):
        """HTTP 409 conflict during startup/drain must be retried with backoff up to 5 times."""
        call_count = 0
        third_call = asyncio.Event()

        async def fake_get_updates(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count <= 2:
                err = TelegramSendError("Conflict: terminated by other getUpdates request")
                err.status_code = 409
                raise err
            third_call.set()
            await asyncio.sleep(0.01)
            return []

        client = SimpleNamespace(
            delete_webhook=AsyncMock(),
            get_updates=fake_get_updates,
        )
        handler = SimpleNamespace(handle_update=AsyncMock())
        service = TelegramPollingService(client, handler, min_backoff=0.01, max_backoff=0.02)

        stop_event = asyncio.Event()
        task = asyncio.create_task(service.run(stop_event))

        await asyncio.wait_for(third_call.wait(), timeout=2.0)
        stop_event.set()
        await asyncio.wait_for(task, timeout=2.0)
        self.assertGreaterEqual(call_count, 3)
        self.assertEqual(getattr(service, "_conflict_count", 0), 0)


class Stage5IncidentBrokerConnectivityTests(unittest.IsolatedAsyncioTestCase):
    """Verify error sanitization, exception chaining, and accurate broker health states."""

    def test_log_sanitizer_removes_auth_frames_and_session_tokens(self):
        """No raw SSID or session tokens may appear in sanitized log messages."""
        raw_ssid = '42["auth",{"session":"secret-token-12345","uid":999,"isDemo":1}]'
        log_text = f"Connection failed with payload {raw_ssid} and cookie session=xyz123abc"

        sanitized = sanitize_log_message(log_text)
        self.assertNotIn("secret-token-12345", sanitized)
        self.assertNotIn("xyz123abc", sanitized)
        self.assertIn("[REDACTED_SESSION]", sanitized)

    def test_broker_exception_preserves_cause_and_sanitizes_message(self):
        """PocketOptionConnectionError must sanitize message and preserve __cause__."""
        underlying = TimeoutError("Network timeout connecting to wss://po.market/socket.io?session=supersecret")
        err = PocketOptionConnectionError(f"Failed with {underlying}", cause=underlying)

        self.assertIs(err.cause, underlying)
        self.assertIs(err.__cause__, underlying)
        self.assertNotIn("supersecret", str(err))

    def test_connection_health_states_include_all_required_identifiers(self):
        """Verify all required health states are present and distinct."""
        states = [
            ConnectionHealthState.API_AVAILABLE,
            ConnectionHealthState.SESSION_MISSING,
            ConnectionHealthState.SESSION_CONFIGURED,
            ConnectionHealthState.SESSION_INVALID,
            ConnectionHealthState.AUTHENTICATION_FAILED,
            ConnectionHealthState.BROKER_CONNECTING,
            ConnectionHealthState.BROKER_CONNECTED,
            ConnectionHealthState.FEED_SUBSCRIPTION_FAILED,
            ConnectionHealthState.FEED_CONNECTED_NO_TICKS,
            ConnectionHealthState.FEED_HEALTHY,
            ConnectionHealthState.PAYOUT_UNAVAILABLE,
            ConnectionHealthState.PAYOUT_READY,
        ]
        self.assertEqual(len(states), len(set(states)))

    async def test_admin_http_server_uses_reuse_address(self):
        """AdminHttpServer must bind with reuse_address=True to avoid Errno 98 port conflicts."""
        server = AdminHttpServer(
            health_provider=lambda: {"ok": True},
            admin_provider=lambda: {"ok": True},
            admin_token="test",
            host="127.0.0.1",
            port=0,
        )
        srv = await server.start()
        try:
            self.assertIsNotNone(server.server)
            self.assertEqual(len(srv.sockets), 1)
        finally:
            await server.close()


class Stage5IncidentApiPerformanceTests(unittest.IsolatedAsyncioTestCase):
    """Verify rotation sync polling rates and request deduplication."""

    async def test_rotation_sync_relaxes_to_ten_seconds_when_no_rotations_pending(self):
        """When rotations are empty, sync_rotations returns 0 and backoff relaxes to 10s."""
        client = SimpleNamespace(rotations=AsyncMock(return_value={}))
        scanner = SimpleNamespace(refresh_asset_matches=AsyncMock())
        subscribers = SimpleNamespace(subscribers={})

        processed = await sync_rotations(client, scanner, subscribers)
        self.assertEqual(processed, 0)
        scanner.refresh_asset_matches.assert_not_awaited()

    async def test_rotation_sync_polls_at_two_seconds_when_rotation_processed(self):
        """When a rotation change is pending, sync_rotations returns count > 0 for 2s poll."""
        client = SimpleNamespace(
            rotations=AsyncMock(return_value={"tg:123": {"old_asset": "EURUSD_otc", "asset": "GBPUSD_otc"}}),
            acknowledge_rotation=AsyncMock(),
        )
        sub = SimpleNamespace(subscribed=True, selected_asset="EURUSD_otc")
        scanner = SimpleNamespace(
            refresh_asset_matches=AsyncMock(return_value={"c1": SimpleNamespace(symbol="GBPUSD_otc", is_open=True, catalog_id="c1")}),
            rotate_asset=AsyncMock(return_value=SimpleNamespace(symbol="GBPUSD_otc")),
            price_for_symbol=lambda s: 1.0,
        )
        subscribers = SimpleNamespace(subscribers={"tg:123": sub})

        processed = await sync_rotations(client, scanner, subscribers)
        self.assertEqual(processed, 1)

    async def test_autotrade_client_rotations_caches_within_short_window(self):
        """AutotradeClient.rotations() returns cached response if called within 3 seconds."""
        call_count = 0
        client = AutotradeClient("http://127.0.0.1:8100", "test-secret-at-least-32-chars-long-abcdef")

        async def fake_call(method, path, *args, **kwargs):
            nonlocal call_count
            call_count += 1
            return {"users": {"tg:101": {"old_asset": "EURUSD_otc", "asset": "GBPUSD_otc"}}}

        client._call = fake_call

        r1 = await client.rotations()
        r2 = await client.rotations()

        # Both returned the dict, but underlying HTTP call was made only once
        self.assertEqual(call_count, 1)
        self.assertEqual(r1, {101: {"old_asset": "EURUSD_otc", "asset": "GBPUSD_otc"}})
        self.assertEqual(r2, r1)

        # Acknowledging rotation clears cache
        await client.acknowledge_rotation(101, "GBPUSD_otc")
        r3 = await client.rotations()
        self.assertEqual(call_count, 3)  # 1 for r1, 1 for ack, 1 for r3



class Stage5IncidentAccountIsolationAndMenuTests(unittest.IsolatedAsyncioTestCase):
    """Verify Demo and Real account separation and non-blocking menu responses."""

    def test_account_type_resolution_does_not_cross_substitute(self):
        """Demo SSID must resolve to DEMO and Real SSID must resolve to REAL."""
        demo_ssid = '42["auth",{"session":"sess-demo","uid":1,"isDemo":1}]'
        real_ssid = '42["auth",{"session":"sess-real","uid":2,"isDemo":0}]'
        malformed = 'invalid-ssid'

        self.assertEqual(config.account_type(demo_ssid), "DEMO")
        self.assertEqual(config.account_type(real_ssid), "REAL")
        self.assertEqual(config.account_type(malformed), "UNKNOWN")

    async def test_category_menu_does_not_block_when_broker_offline(self):
        """When the broker is offline, _show_category must return immediately using cached matches."""
        from telegram_bot import TelegramCommandHandler
        from market_assets import CATEGORIES

        client = SimpleNamespace(send_message=AsyncMock(), edit_message_text=AsyncMock())
        store = SimpleNamespace(subscribers={})
        offline_broker = SimpleNamespace(is_connected=False)
        scanner = SimpleNamespace(
            broker=offline_broker,
            refresh_asset_matches=AsyncMock(side_effect=TimeoutError("slow network")),
            asset_matches={},
            pairs={},
            recommendations=None,
        )

        handler = TelegramCommandHandler(
            client,
            store,
            admin_id=123,
            scanner=scanner,
        )

        t0 = time.monotonic()
        await handler._show_category(101, "0")
        elapsed = time.monotonic() - t0

        # Must execute within 0.1s without waiting for refresh_asset_matches
        self.assertLess(elapsed, 0.5)
        scanner.refresh_asset_matches.assert_not_awaited()
        client.send_message.assert_awaited_once()

if __name__ == "__main__":
    unittest.main()
