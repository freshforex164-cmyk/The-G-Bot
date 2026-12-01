import asyncio
import unittest

from autotrade_commands import AutotradeCommands


class FakeClient:
    def __init__(self, states, challenge=None):
        self.states, self.challenge, self.submitted = list(states), challenge, None

    async def start_handshake(self, uid, force=False):
        return {"session_id": "s1"}

    async def get_handshake(self, uid, sid):
        st = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        return {"state": st, "kinds": ["demo", "real"], "message": "Blocked.", "challenge": self.challenge}

    async def submit_handshake_credentials(self, uid, sid, email, password):
        self.submitted = (email, password)


def make(client):
    cmd = AutotradeCommands.__new__(AutotradeCommands)
    cmd.client, cmd.sent = client, []

    async def reply(chat_id, text, markup=None):
        cmd.sent.append(text)
    cmd.reply = reply
    return cmd


class AutoLoginTests(unittest.TestCase):
    def test_success_submits_credentials_and_reports_connected(self):
        c = FakeClient(["starting", "waiting_for_login", "capturing", "done"])
        cmd = make(c)
        asyncio.run(cmd._run_auto_login(1, 1, "a@b.co", "pw", poll=0))
        self.assertEqual(c.submitted, ("a@b.co", "pw"))
        self.assertIn("connected", cmd.sent[-1])

    def test_block_points_to_at_session(self):
        cmd = make(FakeClient(["waiting_for_login", "failed"]))
        asyncio.run(cmd._run_auto_login(1, 1, "a@b.co", "pw", poll=0))
        self.assertIn("/at_session", cmd.sent[-1])

    def test_security_check_stops_and_points_to_at_session(self):
        cmd = make(FakeClient(["waiting_for_login", "waiting_for_login"], challenge="turnstile"))
        asyncio.run(cmd._run_auto_login(1, 1, "a@b.co", "pw", poll=0))
        self.assertIn("/at_session", cmd.sent[-1])


if __name__ == "__main__":
    unittest.main()
