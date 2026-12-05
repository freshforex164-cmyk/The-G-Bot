"""Unit tests for POST /auth/auto-login endpoint and uc_service validation."""
import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from autotrade.api.app import create_app, Principal
from autotrade.auth.uc_handshake import HandshakeResult
from autotrade.auth.uc_service import execute_auto_login, AutoLoginError
from autotrade.tests.fakes import Env

DEMO_TOKEN = '42["auth",{"session":"demo_sess_123","isDemo":1,"uid":777,"platform":2}]'
REAL_TOKEN = '42["auth",{"session":"real_sess_456","isDemo":0,"uid":777,"platform":2}]'
MISMATCH_REAL = '42["auth",{"session":"real_sess_456","isDemo":0,"uid":888,"platform":2}]'
ZERO_UID_DEMO = '42["auth",{"session":"demo_sess_123","isDemo":1,"uid":0,"platform":2}]'


class AutoLoginApiTests(unittest.TestCase):
    def setUp(self):
        self.env = Env()
        app = create_app(self.env.rt, auth=lambda: Principal("tg:1", False, "full"), background=False)
        self.http = TestClient(app, base_url="https://testserver")

    def test_payload_validation_rejects_bad_email(self):
        r = self.http.post("/auth/auto-login", json={"email": "not-an-email", "password": "pwd"})
        self.assertEqual(r.status_code, 422)

    def test_payload_validation_rejects_missing_password(self):
        r = self.http.post("/auth/auto-login", json={"email": "user@test.org", "password": ""})
        self.assertEqual(r.status_code, 422)

    def test_successful_auto_login_stores_dual_sessions(self):
        fake_backend = AsyncMock()
        fake_backend.capture.return_value = HandshakeResult(
            success=True,
            tokens={"demo": DEMO_TOKEN, "real": REAL_TOKEN},
            meta={"method": "websocket", "derived": False},
        )

        with patch("autotrade.auth.uc_service.UndetectedChromeBackend", return_value=fake_backend):
            r = self.http.post("/auth/auto-login", json={"email": "trader@po.test", "password": "secret_password"})
            self.assertEqual(r.status_code, 200, r.text)
            data = r.json()
            self.assertEqual(data["stored"], ["demo", "real"])
            self.assertEqual(data["uid"], 777)

            # Verify dual storage in TokenVault
            stored_demo = asyncio.run(self.env.rt.vault.get("tg:1", "demo"))
            stored_real = asyncio.run(self.env.rt.vault.get("tg:1", "real"))
            self.assertEqual(stored_demo, DEMO_TOKEN)
            self.assertEqual(stored_real, REAL_TOKEN)

    def test_challenge_blocked_returns_409_with_ssid_guidance(self):
        fake_backend = AsyncMock()
        fake_backend.capture.return_value = HandshakeResult(
            success=False,
            error="challenge_blocked",
            challenge="Cloudflare Turnstile",
        )

        with patch("autotrade.auth.uc_service.UndetectedChromeBackend", return_value=fake_backend):
            r = self.http.post("/auth/auto-login", json={"email": "trader@po.test", "password": "secret_password"})
            self.assertEqual(r.status_code, 409, r.text)
            err = r.json().get("detail", r.json())
            self.assertEqual(err["error"], "challenge_blocked")
            self.assertIn("/at_ssid", err["message"])

    def test_timeout_returns_409(self):
        fake_backend = AsyncMock()
        fake_backend.capture.side_effect = asyncio.TimeoutError()

        with patch("autotrade.auth.uc_service.UndetectedChromeBackend", return_value=fake_backend):
            r = self.http.post("/auth/auto-login", json={"email": "trader@po.test", "password": "secret_password"})
            self.assertEqual(r.status_code, 409)
            err = r.json().get("detail", r.json())
            self.assertEqual(err["error"], "login_timeout")

    def test_uid_mismatch_rejected_with_422(self):
        fake_backend = AsyncMock()
        fake_backend.capture.return_value = HandshakeResult(
            success=True,
            tokens={"demo": DEMO_TOKEN, "real": MISMATCH_REAL},
        )

        with patch("autotrade.auth.uc_service.UndetectedChromeBackend", return_value=fake_backend):
            r = self.http.post("/auth/auto-login", json={"email": "trader@po.test", "password": "secret_password"})
            self.assertEqual(r.status_code, 422)
            err = r.json().get("detail", r.json())
            self.assertEqual(err["error"], "uid_mismatch")

    def test_zero_uid_rejected_with_422(self):
        fake_backend = AsyncMock()
        fake_backend.capture.return_value = HandshakeResult(
            success=True,
            tokens={"demo": ZERO_UID_DEMO, "real": REAL_TOKEN},
        )

        with patch("autotrade.auth.uc_service.UndetectedChromeBackend", return_value=fake_backend):
            r = self.http.post("/auth/auto-login", json={"email": "trader@po.test", "password": "secret_password"})
            self.assertEqual(r.status_code, 422)
            err = r.json().get("detail", r.json())
            self.assertEqual(err["error"], "uid_mismatch")


if __name__ == "__main__":
    unittest.main()
