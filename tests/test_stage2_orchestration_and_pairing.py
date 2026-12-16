"""Tests for Stage 2 Pairing fallback and Asset Orchestration / Inactivity retention."""
import asyncio
import unittest
from dataclasses import asdict
from unittest.mock import AsyncMock, MagicMock, patch

from autotrade.trading.rotation import scan_and_select_best_asset
from tests.test_asset_selector import chop, trend


class Broker:
    def __init__(self, good):
        self.good, self.seen = good, []

    async def candle_history(self, sym, *_):
        self.seen.append(sym)
        return [asdict(c) for c in (trend() if sym == self.good else chop())]


class Stage2PairingAndOrchestrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_rotation_idle_allows_current_asset_retention(self):
        """When allow_current is True (e.g. idle re-evaluation), current symbol is not filtered out."""
        rows = [{"symbol": s, "is_open": True} for s in ("EURUSD_otc", "XAUUSD_otc")]
        payouts = {"EURUSD_otc": 92, "XAUUSD_otc": 85}

        # Broker has EURUSD_otc as the good trend asset
        b1 = Broker("EURUSD_otc")
        # With allow_current=False, EURUSD_otc is excluded because it is old
        res_no_current = await scan_and_select_best_asset(
            b1, rows, payouts, "EURUSD_otc", 80, allow_current=False
        )
        self.assertEqual(res_no_current[0], "XAUUSD_otc")
        self.assertNotIn("EURUSD_otc", b1.seen)

        # With allow_current=True, EURUSD_otc is evaluated and selected as best
        b2 = Broker("EURUSD_otc")
        res_allow_current = await scan_and_select_best_asset(
            b2, rows, payouts, "EURUSD_otc", 80, allow_current=True
        )
        self.assertEqual(res_allow_current[0], "EURUSD_otc")
        self.assertIn("EURUSD_otc", b2.seen)

    async def test_worker_idle_rotation_retains_asset_logic(self):
        """When _rotate_asset(reason='idle') picks the same asset, it clears idle timer and alerts nothing."""
        from autotrade.tests.fakes import Env, wait_until

        e = Env()
        await e.add_user("u")
        try:
            await e.rt.manager.start("u")
            worker = e.rt.manager._workers["u"]
            await wait_until(lambda: worker.balance_kind == "demo")

            old_sym = "EURUSD_otc"
            worker._idle_since = 12345.0
            worker._rotation_pending = True

            with patch("autotrade.trading.worker.scan_and_select_best_asset", new_callable=AsyncMock) as mock_scan:
                mock_scan.return_value = (old_sym, 92, 85)
                with patch.object(worker, "_alert", new_callable=AsyncMock) as mock_alert:
                    fake_broker = MagicMock()
                    fake_broker.rotation_market = AsyncMock(return_value=([{"symbol": old_sym, "is_open": True}], {old_sym: 92}))
                    result = await worker._rotate_asset(fake_broker, old_sym, "EUR/USD OTC", reason="idle")
                    self.assertEqual(result, old_sym)
                    self.assertIsNotNone(worker._idle_since)  # reset to current monotonic time
                    self.assertFalse(worker._rotation_pending)
                    mock_alert.assert_not_called()
        finally:
            await e.rt.manager.shutdown()

    async def test_pairing_fallback_on_telegram_rejection(self):
        """at_pair retries without copy_text buttons when Telegram raises an error."""
        from autotrade_commands import AutotradeCommands
        from telegram_core import TelegramSendError

        mock_client = MagicMock()
        mock_client.pair_link.return_value = "https://example.com/pair#t=sample_token"
        
        call_args = []
        async def fake_send(uid, text, *, reply_markup=None, parse_mode="HTML"):
            call_args.append((text, reply_markup))
            if len(call_args) == 1:
                raise TelegramSendError("BUTTON_TYPE_INVALID")
            return {"message_id": 99}

        commands = AutotradeCommands(client=mock_client, roster=None, send=fake_send)
        await commands.handle("at_pair", 12345, 12345, "")

        self.assertEqual(len(call_args), 2)
        second_markup = call_args[1][1]
        buttons = [b for row in second_markup["inline_keyboard"] for b in row]
        self.assertFalse(any("copy_text" in b for b in buttons))
        self.assertTrue(any(b.get("callback_data") == "menu:account" for b in buttons))


if __name__ == "__main__":
    unittest.main()
