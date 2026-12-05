"""Automated email/password login flow and Telegram security tests."""
import unittest
from unittest.mock import AsyncMock, patch, MagicMock
from autotrade_commands import AutotradeCommands, AutotradeError
from telegram_core import TelegramCommandHandler


class AutoLoginTelegramFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_at_ssid_is_direct_alias_for_at_session(self):
        client = AsyncMock()
        client.login_link = lambda uid: f"https://po.test/login#{uid}"
        command = AutotradeCommands(client, AsyncMock())
        await command._run("at_ssid", 100, 100, "demo")
        self.assertIn(100, command.pending_session)
        self.assertEqual(command.pending_session[100][0], "demo")

    async def test_at_login_fsm_prompt_and_credentials_deletion(self):
        client = AsyncMock()
        client.login_link = lambda uid: f"https://po.test/login#{uid}"
        client.auth_status.return_value = {}
        client.auto_login.return_value = {"stored": ["demo", "real"], "connected": True, "uid": 999}
        bot_client = AsyncMock()

        handler = TelegramCommandHandler.__new__(TelegramCommandHandler)
        handler.client = bot_client
        handler.autotrade_enabled = True
        handler.background_selection = False
        handler._background_tasks = set()
        handler.menu_message_ids = {}
        handler.admin_id = None
        handler.admin_chat_id = None

        at_cmd = AutotradeCommands(client, bot_client.send_message)
        handler.autotrade = at_cmd

        # Step 1: User sends /at_login
        await handler._handle_update({
            "message": {
                "message_id": 1,
                "chat": {"id": 10},
                "from": {"id": 10},
                "text": "/at_login",
            }
        })
        self.assertTrue(at_cmd.has_pending_login(10))
        self.assertEqual(at_cmd.pending_login[10]["step"], "email")

        # Step 2: User sends email
        await handler._handle_update({
            "message": {
                "message_id": 2,
                "chat": {"id": 10},
                "from": {"id": 10},
                "text": "trader@pocketoption.test",
            }
        })
        self.assertTrue(at_cmd.has_pending_login(10))
        self.assertEqual(at_cmd.pending_login[10]["step"], "password")
        self.assertEqual(at_cmd.pending_login[10]["email"], "trader@pocketoption.test")

        # Step 3: User sends password -> MUST BE DELETED IMMEDIATELY
        await handler._handle_update({
            "message": {
                "message_id": 42,
                "chat": {"id": 10},
                "from": {"id": 10},
                "text": "my_super_secret_password",
            }
        })

        # Verify password message was deleted immediately!
        bot_client.delete_message.assert_any_await(10, 42)
        # Verify pending login cleared
        self.assertFalse(at_cmd.has_pending_login(10))
        # Verify auto_login client was invoked with email and password
        client.auto_login.assert_awaited_once_with(10, "trader@pocketoption.test", "my_super_secret_password")

    async def test_at_login_command_with_args_deletes_message_immediately(self):
        client = AsyncMock()
        client.login_link = lambda uid: f"https://po.test/login#{uid}"
        client.auto_login.return_value = {"stored": ["demo", "real"], "connected": True, "uid": 555}
        bot_client = AsyncMock()

        handler = TelegramCommandHandler.__new__(TelegramCommandHandler)
        handler.client = bot_client
        handler.autotrade_enabled = True
        handler.background_selection = False
        handler._background_tasks = set()
        handler.menu_message_ids = {}
        handler.admin_id = None
        handler.admin_chat_id = None

        at_cmd = AutotradeCommands(client, bot_client.send_message)
        handler.autotrade = at_cmd

        # Send command /at_login email password with message_id=88
        await handler._handle_update({
            "message": {
                "message_id": 88,
                "chat": {"id": 20},
                "from": {"id": 20},
                "text": "/at_login user@po.test secret123",
            }
        })

        # Message 88 must be deleted immediately before execution
        bot_client.delete_message.assert_any_await(20, 88)
        client.auto_login.assert_awaited_once_with(20, "user@po.test", "secret123")

    async def test_challenge_blocked_notifies_user_to_use_at_ssid(self):
        client = AsyncMock()
        client.login_link = lambda uid: f"https://po.test/login#{uid}"
        client.auto_login.side_effect = AutotradeError(409, "challenge_blocked", "Cloudflare Turnstile challenge detected")
        bot_client = AsyncMock()

        at_cmd = AutotradeCommands(client, bot_client.send_message)
        await at_cmd.execute_auto_login(30, 30, "user@test.org", "pwd")

        # Reply should inform user about challenge and point to /at_ssid
        sent_texts = [call.args[1] for call in bot_client.send_message.call_args_list]
        self.assertTrue(any("/at_ssid" in text for text in sent_texts))


if __name__ == "__main__":
    unittest.main()
