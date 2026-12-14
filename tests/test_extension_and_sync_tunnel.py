import asyncio
import io
import json
import os
import stat
import subprocess
import unittest
import zipfile
from pathlib import Path

from fastapi.testclient import TestClient

from autotrade.api.app import create_app, Principal
from autotrade_client import make_jwt
from autotrade.tests.fakes import Env

DEMO_SSID = '42["auth",{"session":"demo_token_secret_123","isDemo":1,"uid":999,"platform":2}]'
REAL_SSID = '42["auth",{"session":"real_token_secret_456","isDemo":0,"uid":999,"platform":2}]'


class ExtensionManifestAndFilesTests(unittest.TestCase):
    def setUp(self):
        self.repo_dir = Path(__file__).resolve().parent.parent
        self.ext_dir = self.repo_dir / "extension"

    def test_manifest_v3_structure_and_permissions(self):
        manifest_file = self.ext_dir / "manifest.json"
        self.assertTrue(manifest_file.is_file(), "manifest.json must exist in extension/")

        data = json.loads(manifest_file.read_text(encoding="utf-8"))
        self.assertEqual(data.get("manifest_version"), 3)
        self.assertIn("storage", data.get("permissions", []))
        self.assertIn("tabs", data.get("permissions", []))

        hosts = data.get("host_permissions", [])
        # Pocket Option mirrors supported
        for mirror in ["pocketoption.com", "po.trade", "po.market", "po.cash"]:
            self.assertTrue(any(mirror in h for h in hosts), f"Host permission missing for {mirror}")
        self.assertTrue(any("trycloudflare.com" in h for h in hosts))

        # Check background service worker
        bg = data.get("background", {})
        self.assertEqual(bg.get("service_worker"), "background.js")
        self.assertTrue((self.ext_dir / "background.js").is_file())

        # Check content scripts
        cs = data.get("content_scripts", [])
        self.assertGreaterEqual(len(cs), 3)

        # Declarative MAIN world script for WebSocket interception at document_start
        injected_cs = next((item for item in cs if "injected.js" in item.get("js", [])), None)
        self.assertIsNotNone(injected_cs, "injected.js must be declared in content_scripts")
        self.assertEqual(injected_cs.get("world"), "MAIN")
        self.assertEqual(injected_cs.get("run_at"), "document_start")

        # Isolated world content script
        content_po_cs = next((item for item in cs if "content_po.js" in item.get("js", [])), None)
        self.assertIsNotNone(content_po_cs, "content_po.js must be declared in content_scripts")
        self.assertEqual(content_po_cs.get("run_at"), "document_start")

        # Pair page content script
        content_pair_cs = next((item for item in cs if "content_pair.js" in item.get("js", [])), None)
        self.assertIsNotNone(content_pair_cs, "content_pair.js must be declared in content_scripts")

        # Check web accessible resources
        war = data.get("web_accessible_resources", [])
        war_files = [f for item in war for f in item.get("resources", [])]
        self.assertIn("injected.js", war_files)

    def test_extension_scripts_content(self):
        content_pair = (self.ext_dir / "content_pair.js").read_text(encoding="utf-8")
        self.assertIn("extractToken", content_pair)
        self.assertIn("chrome.storage.local.set", content_pair)
        self.assertIn("sessionStorage.getItem('gbot_pair_token')", content_pair)

        injected = (self.ext_dir / "injected.js").read_text(encoding="utf-8")
        self.assertIn("WebSocket.prototype.send", injected)
        self.assertIn('42["auth",', injected)
        self.assertIn("safeParseAuth", injected)
        self.assertIn("isDemo === 1", injected)
        self.assertIn("isDemo === 0", injected)

        content_po = (self.ext_dir / "content_po.js").read_text(encoding="utf-8")
        self.assertIn("injected.js", content_po)
        self.assertIn("CAPTURED_AUTH_FRAME", content_po)

        bg = (self.ext_dir / "background.js").read_text(encoding="utf-8")
        self.assertIn("/api/pair", bg)
        self.assertIn("chrome.storage.local.get", bg)
        self.assertIn("lastDemoFrame", bg)
        self.assertIn("lastRealFrame", bg)
        self.assertIn("ALLOWED_BROKER_DOMAINS", bg)
        self.assertIn("po.trade", bg)
        self.assertIn("po.market", bg)
        self.assertIn("po.cash", bg)


class ExtensionZipEndpointTests(unittest.TestCase):
    def setUp(self):
        self.env = Env()
        self.app = create_app(self.env.rt)
        self.client = TestClient(self.app)

    def test_get_extension_zip_standard(self):
        resp = self.client.get("/extension.zip")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers.get("content-type"), "application/zip")
        self.assertIn("gbot-extension.zip", resp.headers.get("content-disposition", ""))

        zf = zipfile.ZipFile(io.BytesIO(resp.content))
        names = zf.namelist()
        self.assertIn("manifest.json", names)
        self.assertIn("background.js", names)
        self.assertIn("content_pair.js", names)
        self.assertIn("content_po.js", names)
        self.assertIn("injected.js", names)

        manifest_data = json.loads(zf.read("manifest.json").decode("utf-8"))
        self.assertEqual(manifest_data.get("manifest_version"), 3)

    def test_get_extension_zip_with_custom_public_url(self):
        old_val = os.environ.get("AUTOTRADE_PUBLIC_URL")
        try:
            os.environ["AUTOTRADE_PUBLIC_URL"] = "https://bot.mycustomdomain.com:8443"
            resp = self.client.get("/extension.zip")
            self.assertEqual(resp.status_code, 200)

            zf = zipfile.ZipFile(io.BytesIO(resp.content))
            manifest_data = json.loads(zf.read("manifest.json").decode("utf-8"))
            host_perms = manifest_data.get("host_permissions", [])
            self.assertIn("https://bot.mycustomdomain.com:8443/*", host_perms)

            cs_pair = manifest_data.get("content_scripts", [])[0]
            self.assertIn("https://bot.mycustomdomain.com:8443/*", cs_pair.get("matches", []))
        finally:
            if old_val is not None:
                os.environ["AUTOTRADE_PUBLIC_URL"] = old_val
            else:
                os.environ.pop("AUTOTRADE_PUBLIC_URL", None)


class ApiPairEndpointTests(unittest.TestCase):
    def setUp(self):
        self.env = Env()
        self.app = create_app(self.env.rt)
        self.client = TestClient(self.app)
        self.jwt_secret = self.env.rt.cfg.jwt_secret
        import time
        now = int(time.time())
        self.valid_login_token = make_jwt(
            self.jwt_secret,
            {"sub": "tg:4242", "scope": "login", "iat": now, "exp": now + 900}
        )
        self.expired_token = make_jwt(
            self.jwt_secret,
            {"sub": "tg:4242", "scope": "login", "iat": now - 1000, "exp": now - 100}
        )

    def test_post_api_pair_with_token_in_body_demo(self):
        payload = {
            "token": self.valid_login_token,
            "ssid": DEMO_SSID
        }
        resp = self.client.post("/api/pair", json=payload)
        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()
        self.assertTrue(data.get("ok"))
        self.assertEqual(data.get("stored"), "demo")
        self.assertIn("connected", data)
        self.assertNotIn("secret", resp.text)

        # Verify stored in TokenVault
        saved = asyncio.run(self.env.rt.vault.get("tg:4242", "demo"))
        self.assertEqual(saved, DEMO_SSID)

    def test_post_api_pair_with_token_in_body_real(self):
        payload = {
            "token": self.valid_login_token,
            "ssid": REAL_SSID
        }
        resp = self.client.post("/api/pair", json=payload)
        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()
        self.assertTrue(data.get("ok"))
        self.assertEqual(data.get("stored"), "real")
        self.assertIn("connected", data)

        saved = asyncio.run(self.env.rt.vault.get("tg:4242", "real"))
        self.assertEqual(saved, REAL_SSID)

    def test_post_api_pair_with_bearer_header(self):
        payload = {"ssid": DEMO_SSID}
        headers = {"Authorization": f"Bearer {self.valid_login_token}"}
        resp = self.client.post("/api/pair", json=payload, headers=headers)
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json().get("stored"), "demo")

    def test_post_auth_pair_backward_compatibility(self):
        payload = {"kind": "demo", "ssid": DEMO_SSID}
        headers = {"Authorization": f"Bearer {self.valid_login_token}"}
        resp = self.client.post("/auth/pair", json=payload, headers=headers)
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json().get("stored"), "demo")

    def test_post_api_pair_rejects_missing_or_expired_token(self):
        # Missing token
        resp = self.client.post("/api/pair", json={"ssid": DEMO_SSID})
        self.assertEqual(resp.status_code, 401)

        # Expired token
        resp_exp = self.client.post("/api/pair", json={"token": self.expired_token, "ssid": DEMO_SSID})
        self.assertEqual(resp_exp.status_code, 401)

    def test_post_api_pair_rejects_malformed_ssid(self):
        payload = {
            "token": self.valid_login_token,
            "ssid": "not-a-valid-frame-at-all"
        }
        resp = self.client.post("/api/pair", json=payload)
        self.assertEqual(resp.status_code, 422)
        self.assertEqual(resp.json()["detail"]["error"], "invalid_ssid")

    def test_post_api_pair_rejects_kind_mismatch(self):
        payload = {
            "token": self.valid_login_token,
            "ssid": DEMO_SSID,
            "kind": "real"
        }
        resp = self.client.post("/api/pair", json=payload)
        self.assertEqual(resp.status_code, 422)
        self.assertEqual(resp.json()["detail"]["error"], "kind_mismatch")

    def test_cors_options_preflight(self):
        resp = self.client.options(
            "/api/pair",
            headers={
                "Origin": "https://pocketoption.com",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "Authorization, Content-Type"
            }
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("access-control-allow-origin", resp.headers)


class PairPageHtmlTests(unittest.TestCase):
    def test_pair_page_preserves_token_in_session_storage(self):
        repo_dir = Path(__file__).resolve().parent.parent
        pair_html = (repo_dir / "autotrade" / "api" / "pair_page.html").read_text(encoding="utf-8")
        self.assertIn("getPreservedToken", pair_html)
        self.assertIn("sessionStorage.setItem(SESSION_KEY, urlToken)", pair_html)
        self.assertIn("history.replaceState", pair_html)
        self.assertIn("clearPreservedToken", pair_html)
        self.assertIn("/extension.zip", pair_html)


class SyncTunnelScriptTests(unittest.TestCase):
    def test_script_is_executable_and_syntax_valid(self):
        repo_dir = Path(__file__).resolve().parent.parent
        script = repo_dir / "scripts" / "sync_tunnel.sh"
        self.assertTrue(script.is_file(), "scripts/sync_tunnel.sh must exist")
        st = script.stat()
        self.assertTrue(bool(st.st_mode & stat.S_IXUSR))

        res = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, f"Syntax error in sync_tunnel.sh: {res.stderr}")


if __name__ == "__main__":
    unittest.main()
