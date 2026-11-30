import asyncio
import unittest

import autotrade_commands
from autotrade_client import AutotradeRoster, STARTING_GRACE_SECONDS


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class EmptyService:
    async def active_users(self):
        return set()


class RosterGraceTests(unittest.IsolatedAsyncioTestCase):
    async def test_refresh_keeps_a_starting_chat_in_autotrade(self):
        clock = Clock()
        roster = AutotradeRoster(EmptyService(), max_age=20.0, clock=clock)
        roster.add(7)
        clock.t += 25.0
        self.assertTrue(await roster.refresh())
        self.assertTrue(roster.is_active(7))

    async def test_refresh_drops_the_chat_after_the_grace(self):
        clock = Clock()
        roster = AutotradeRoster(EmptyService(), max_age=20.0, clock=clock)
        roster.add(7)
        clock.t += STARTING_GRACE_SECONDS + 1
        await roster.refresh()
        self.assertFalse(roster.is_active(7))

    async def test_stop_removes_the_chat_at_once(self):
        clock = Clock()
        roster = AutotradeRoster(EmptyService(), max_age=20.0, clock=clock)
        roster.add(7)
        roster.discard(7)
        clock.t += 25.0
        await roster.refresh()
        self.assertFalse(roster.is_active(7))


class SlowClient:
    async def settings(self, uid):
        return {"mode": "demo"}

    async def auth_status(self, uid):
        return {"demo": {"status": "active"}}

    async def balance(self, uid, fresh=False):
        await asyncio.sleep(30)
        return {"balance": 50.0, "account": "demo"}


class SetupTimeoutTests(unittest.IsolatedAsyncioTestCase):
    async def test_slow_balance_does_not_freeze_setup(self):
        old = autotrade_commands.SETUP_BALANCE_TIMEOUT
        autotrade_commands.SETUP_BALANCE_TIMEOUT = 0.05
        try:
            cmds = autotrade_commands.AutotradeCommands.__new__(autotrade_commands.AutotradeCommands)
            cmds.client = SlowClient()
            state = await asyncio.wait_for(cmds.setup_state(1), timeout=2)
        finally:
            autotrade_commands.SETUP_BALANCE_TIMEOUT = old
        self.assertTrue(state["connected"])
        self.assertIsNone(state["balance"])


if __name__ == "__main__":
    unittest.main()
