"""Offline regressions: navigation retries never submit credentials or bypass challenges."""
import asyncio
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from ..auth.handshake import (BrokerRateLimited, ChallengeBlocked, ERROR_MESSAGES,
                              HandshakeManager, LOGIN_URL, PlaywrightBackend)
from .fakes import Env
from .test_handshake_api import FakeBackend


class MirrorNavigationTests(unittest.IsolatedAsyncioTestCase):
    def backend(self, **kwargs):
        backend = PlaywrightBackend(**kwargs)
        backend.detect_challenge = AsyncMock(return_value=None)
        return backend

    def page(self, results):
        return SimpleNamespace(goto=AsyncMock(side_effect=results),
                               wait_for_load_state=AsyncMock())

    async def test_primary_navigation_uses_exact_twenty_second_timeout(self):
        backend = self.backend()
        page = self.page([None])
        await backend._open_login_page(page)
        page.goto.assert_awaited_once_with(LOGIN_URL, wait_until="commit", timeout=20000)

    async def test_timeout_rotates_to_cash_and_updates_both_cabinets(self):
        backend = self.backend()
        page = self.page([TimeoutError(), None])
        await backend._open_login_page(page)
        self.assertEqual([c.args[0] for c in page.goto.await_args_list],
                         [LOGIN_URL, "https://po.cash/en/login/"])
        self.assertEqual(backend._login_url, "https://po.cash/en/login/")
        self.assertEqual(backend._cabinet_urls, {
            "demo": "https://po.cash/en/cabinet/demo-quick-high-low/",
            "real": "https://po.cash/en/cabinet/quick-high-low/"})

    async def test_network_blocks_rotate_through_trade_once_then_stop(self):
        backend = self.backend()
        page = self.page([RuntimeError("net::ERR_CONNECTION_RESET")] * 3)
        with self.assertRaises(RuntimeError):
            await backend._open_login_page(page)
        self.assertEqual([c.args[0] for c in page.goto.await_args_list],
                         [LOGIN_URL, "https://po.cash/en/login/", "https://po.trade/en/login/"])
        self.assertEqual([c.kwargs["timeout"] for c in page.goto.await_args_list], [20000] * 3)

    async def test_configured_mirror_is_first_and_not_repeated(self):
        backend = self.backend(login_url="https://po.cash/en/login/")
        page = self.page([TimeoutError(), None])
        await backend._open_login_page(page)
        self.assertEqual([c.args[0] for c in page.goto.await_args_list],
                         ["https://po.cash/en/login/", "https://po.trade/en/login/"])

    async def test_unrelated_errors_and_rate_limits_never_rotate(self):
        for error in (ValueError("bad page"), BrokerRateLimited(20), asyncio.CancelledError()):
            with self.subTest(error=type(error).__name__):
                backend = self.backend()
                page = self.page([error])
                with self.assertRaises(type(error)):
                    await backend._open_login_page(page)
                self.assertEqual(page.goto.await_count, 1)

    async def test_http_network_block_rotates_but_429_does_not(self):
        backend = self.backend()
        page = self.page([SimpleNamespace(status=403), None])
        await backend._open_login_page(page)
        self.assertEqual(page.goto.await_count, 2)
        backend = self.backend()
        page = self.page([SimpleNamespace(status=429)])
        with self.assertRaises(BrokerRateLimited):
            await backend._open_login_page(page)
        self.assertEqual(page.goto.await_count, 1)

    async def test_direct_cloudflare_stops_before_load_wait_or_mirror_retry(self):
        backend = self.backend()
        async def detect():
            backend.challenge = "turnstile"
            return backend.challenge
        backend.detect_challenge = AsyncMock(side_effect=detect)
        page = self.page([None])
        with self.assertRaises(ChallengeBlocked) as caught:
            await backend._open_login_page(page)
        self.assertEqual(caught.exception.challenge, "cloudflare_no_proxy")
        page.wait_for_load_state.assert_not_awaited()
        self.assertEqual(page.goto.await_count, 1)

    async def test_proxy_challenge_remains_interactive(self):
        backend = self.backend(proxy={"server": "http://proxy.invalid:8080"})
        backend.challenge = "turnstile"
        page = self.page([None])
        await backend._open_login_page(page)
        page.wait_for_load_state.assert_awaited_once()

    async def test_proxy_http_challenge_does_not_rotate_around_verification(self):
        backend = self.backend(proxy={"server": "http://proxy.invalid:8080"})
        backend.challenge = "turnstile"
        page = self.page([SimpleNamespace(status=403)])
        await backend._open_login_page(page)
        self.assertEqual(page.goto.await_count, 1)
        page.wait_for_load_state.assert_awaited_once()

    async def test_cloudflare_appearing_during_capture_stops_immediately(self):
        backend = self.backend()
        async def detect():
            backend.challenge = "turnstile"
        backend.detect_challenge = AsyncMock(side_effect=detect)
        with self.assertRaises(ChallengeBlocked):
            await asyncio.wait_for(backend.capture_tokens(90, lambda _: None), timeout=1)

    async def test_open_challenge_propagates_clean_error_and_closes_browser(self):
        env = Env()
        backend = FakeBackend()
        backend.open = AsyncMock(side_effect=ChallengeBlocked("cloudflare_no_proxy"))
        sink = AsyncMock()
        manager = HandshakeManager(env.cfg, lambda: backend, sink, env.clock)
        session = await manager.start("u1")
        await session.task
        self.assertEqual((session.state, session.error, session.challenge),
                         ("failed", "cloudflare_no_proxy", "turnstile"))
        self.assertTrue(backend.closed)
        sink.assert_not_awaited()
        self.assertIn("/at_session", ERROR_MESSAGES[session.error])


class CredentialSubmissionBrowserTests(unittest.IsolatedAsyncioTestCase):
    async def test_submitted_credentials_force_new_handshake_not_cached_session(self):
        from playwright.async_api import async_playwright
        html = (Path(__file__).parents[1] / "api" / "login_page.html").read_text()
        handshake_bodies, credentials = [], []
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True)
            try:
                page = await browser.new_page()
                async def route(request):
                    url = request.request.url
                    if url.endswith("/login"):
                        return await request.fulfill(body=html, content_type="text/html")
                    if url.endswith("/auth/handshake"):
                        body = request.request.post_data_json
                        handshake_bodies.append(body)
                        return await request.fulfill(json={"session_id": "fresh"} if body.get("force")
                                                     else {"reused": True, "kinds": ["demo"]})
                    if url.endswith("/credentials"):
                        credentials.append(request.request.post_data_json)
                        return await request.fulfill(status=204)
                    if url.endswith("/screen") or url.endswith("/view"):
                        return await request.fulfill(status=204)
                    if url.endswith("/fresh"):
                        return await request.fulfill(json={"state": "waiting_for_login"})
                    await request.abort()
                await page.route("**/*", route)
                await page.goto("https://login.invalid/login#t=test-login-token")
                # Simulate an old connected panel before a new credential submission.
                await page.evaluate("document.getElementById('resultText').textContent='old cached session'")
                await page.locator("#email").fill("user@example.invalid")
                await page.locator("#password").fill("test-password")
                await page.get_by_role("button", name="Connect account", exact=True).click()
                await page.wait_for_function("document.getElementById('msg').textContent.includes('Sign-in submitted')")
                self.assertEqual(len(handshake_bodies), 1)
                self.assertIs(handshake_bodies[0]["force"], True)
                self.assertEqual(credentials, [{"email": "user@example.invalid", "password": "test-password"}])
                self.assertEqual(await page.locator("#password").input_value(), "")
                self.assertEqual(await page.locator("#resultText").text_content(), "")
                self.assertTrue(await page.locator("#result").is_hidden())
            finally:
                await browser.close()
