"""Only the private hosted form or manual session may authenticate a user."""
import unittest
from unittest.mock import AsyncMock
from autotrade_commands import AutotradeCommands


class LoginMethodTests(unittest.IsolatedAsyncioTestCase):
    async def test_plaintext_command_never_starts_browser_or_submits_password(self):
        client = AsyncMock()
        command = AutotradeCommands.__new__(AutotradeCommands)
        command.client = client
        command.reply = AsyncMock()
        command.login_markup = lambda uid: {}
        await command._run('at_login', 5, 5, 'user@example.invalid example-password')
        client.start_handshake.assert_not_awaited()
        client.submit_handshake_credentials.assert_not_awaited()
        client.auth_status.assert_not_awaited()

    async def test_bare_login_reuses_existing_status_without_starting_browser(self):
        client = AsyncMock()
        client.auth_status.return_value = {'demo': {'status': 'active'}}
        command = AutotradeCommands.__new__(AutotradeCommands)
        command.client = client
        command.reply = AsyncMock()
        command.login_markup = lambda uid: {}
        await command._run('at_login', 5, 5, '')
        client.auth_status.assert_awaited_once_with(5)
        client.start_handshake.assert_not_awaited()
