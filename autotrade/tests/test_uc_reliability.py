"""VPS browser launch, real cabinet capture, cancellation, and vault readback."""
import asyncio
import json
import os
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch
from autotrade.auth.uc_handshake import UndetectedChromeBackend, HandshakeResult, _find_browser_binary
from autotrade.auth.uc_service import execute_auto_login, AutoLoginError
from autotrade.tests.fakes import Env

DEMO = '42["auth",{"session":"demo-test","uid":777,"isDemo":1}]'
REAL = '42["auth",{"session":"real-test","uid":777,"isDemo":0}]'

class BrowserReliabilityTests(unittest.TestCase):
    def test_binary_detection_supports_required_vps_names(self):
        for name in ("google-chrome", "google-chrome-stable", "chromium-browser", "chromium"):
            with self.subTest(name=name), patch("autotrade.auth.uc_handshake.shutil.which",
                side_effect=lambda candidate: "/usr/bin/"+name if candidate == name else None):
                self.assertEqual(_find_browser_binary(), "/usr/bin/"+name)

    def test_explicit_url_and_mirror_cabinet_urls(self):
        with patch.dict(os.environ, {"AUTOTRADE_BROKER_WEB_URL": "https://mirror.test"}):
            backend = UndetectedChromeBackend(login_url="https://explicit.test/login")
            self.assertEqual(backend.login_url, "https://explicit.test/login")
            self.assertEqual(backend.cabinet_urls["real"], "https://mirror.test/en/cabinet/quick-high-low/")

    def test_display_flags_cabinet_capture_and_finally_cleanup(self):
        import sys
        for existing_display in ("", ":99"):
            with self.subTest(display=existing_display), TemporaryDirectory() as tmp:
                driver = MagicMock()
                def logs(kind):
                    return [{"message": json.dumps({"message": {"method": "Network.webSocketFrameSent",
                        "params": {"response": {"payloadData": DEMO if kind == "demo" else REAL}}}})}]
                driver.get_log.side_effect = [logs("demo"), logs("real")]
                driver.get_cookies.return_value = []
                uc = MagicMock(); uc.Chrome.return_value = driver
                display_module = MagicMock()
                profile = Path(tmp)/"profile"; profile.mkdir()
                # Isolate all profile access so test doesn't alter real browser profiles.
                with patch.dict(sys.modules, {"undetected_chromedriver": uc}), \
                     patch("autotrade.auth.uc_handshake._find_browser_binary", return_value="/usr/bin/chromium"), \
                     patch.dict(os.environ, {"DISPLAY": existing_display}), \
                     patch.dict(sys.modules, {"pyvirtualdisplay": display_module}), \
                     patch("autotrade.auth.uc_handshake.time.sleep"), \
                     patch("autotrade.auth.uc_handshake._kill_orphaned_chrome_processes") as cleanup:
                    cancel = MagicMock(); cancel.is_set.return_value = False; cancel.wait.return_value = False
                    result = UndetectedChromeBackend()._sync_capture("10", "user@test.example", "fake", cancel, profile)
                self.assertEqual(result.tokens, {"demo": DEMO, "real": REAL})
                self.assertEqual(uc.Chrome.call_args.kwargs["browser_executable_path"], "/usr/bin/chromium")
                args = [c.args[0] for c in uc.ChromeOptions.return_value.add_argument.call_args_list]
                self.assertIn("--no-sandbox", args); self.assertIn("--disable-dev-shm-usage", args)
                cancel.wait.assert_called_once_with(3.5)
                driver.get.assert_any_call("https://pocketoption.com/en/cabinet/quick-high-low/")
                driver.quit.assert_called_once(); cleanup.assert_called_once_with(profile)
                if existing_display:
                    display_module.Display.assert_not_called()
                else:
                    display_module.Display.assert_called_once_with(visible=0, size=(1366,768))
                    display_module.Display.return_value.stop.assert_called_once()

class VaultReliabilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_derived_slot_metadata_and_encrypted_vault_readback(self):
        env = Env(); backend = AsyncMock()
        backend.capture.return_value = HandshakeResult(True, {"demo": DEMO})
        await execute_auto_login(env.rt.vault, "tg:1", "user@test.example", "fake", backend=backend)
        self.assertEqual(await env.rt.vault.get("tg:1", "demo"), DEMO)
        real = await env.rt.vault.get("tg:1", "real")
        self.assertEqual(json.loads(real[2:])[1]["isDemo"], 0)
        row = await env.rt.repo.get_credential("tg:1", "real")
        self.assertTrue(row.meta["derived"])

    async def test_wrong_account_flags_rejected_before_any_vault_write(self):
        vault = AsyncMock(); backend = AsyncMock()
        backend.capture.return_value = HandshakeResult(True, {"demo": REAL, "real": DEMO})
        with self.assertRaises(AutoLoginError) as exc:
            await execute_auto_login(vault, "tg:1", "user@test.example", "fake", backend=backend)
        self.assertEqual(exc.exception.error, "malformed_tokens")
        vault.store.assert_not_awaited()

    async def test_timeout_cancels_worker_and_cleans_only_owned_profile(self):
        backend = UndetectedChromeBackend(timeout=.02)
        finished = threading.Event()
        def run(uid, email, password, cancel, profile_dir):
            cancel.wait(.5); finished.set()
            return HandshakeResult(False, error="login_timeout")
        with patch.object(backend, "_sync_capture", side_effect=run), \
             patch("autotrade.auth.uc_handshake._kill_orphaned_chrome_processes") as cleanup:
            result = await backend.capture("tg:10", "user@test.example", "fake")
            self.assertEqual(result.error, "login_timeout")
            self.assertTrue(await asyncio.to_thread(finished.wait, .5))
            cleanup.assert_called_once()
            self.assertEqual(cleanup.call_args.args[0].parent, Path("data/chrome_profiles/10"))


class PlaywrightDiscoveryTests(unittest.TestCase):
    def test_falls_back_to_playwright_chromium_when_no_system_browser(self):
        with TemporaryDirectory() as tmp:
            chrome = Path(tmp) / "chromium-1148" / "chrome-linux" / "chrome"
            chrome.parent.mkdir(parents=True)
            chrome.write_text("#!/bin/sh\n")
            chrome.chmod(0o755)
            with patch("autotrade.auth.uc_handshake.shutil.which", return_value=None), \
                 patch.dict(os.environ, {"PLAYWRIGHT_BROWSERS_PATH": tmp}, clear=False):
                os.environ.pop("AUTOTRADE_CHROME_BINARY", None)
                self.assertEqual(_find_browser_binary(), str(chrome))
