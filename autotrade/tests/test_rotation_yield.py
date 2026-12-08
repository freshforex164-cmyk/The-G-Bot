"""A pending asset switch must not freeze the event loop (Telegram buttons stay responsive)."""
import asyncio
import unittest

from ..trading.models import TradingSettings
from .fakes import Env, wait_until


class RotationYieldTests(unittest.IsolatedAsyncioTestCase):
    async def test_pending_rotation_keeps_loop_responsive(self):
        e = Env()
        await e.add_user("u", kinds=("demo",))
        e.world("u").balance = 100.0
        await e.repo.save_settings("u", TradingSettings(stake_mode="fixed", stake=1.0))
        try:
            await e.rt.manager.start("u")
            w = e.rt.manager._workers["u"]
            self.assertTrue(await wait_until(lambda: w.status.value == "running"))
            w._rotation_pending = ("EURUSD_otc", "EUR/USD OTC", "idle")
            w._rotation_retry_at = float("inf")
            ticks = 0
            async def other():
                nonlocal ticks
                for _ in range(5):
                    await asyncio.sleep(0.01)
                    ticks += 1
            await asyncio.wait_for(other(), timeout=2)
            self.assertEqual(ticks, 5)
        finally:
            w._rotation_pending = None
            await asyncio.wait_for(e.rt.manager.stop("u", drain=False), timeout=15)
