"""Automated Pocket Option login and dual-SSID extraction via Undetected ChromeDriver.

Modeled on A11ksa/API-Pocket-Option and hardened for headless Ubuntu 22.04 VPS execution:
- Headed execution inside virtual framebuffer (Xvfb via pyvirtualdisplay) avoiding --headless detection
- Fresh, isolated per-attempt profile directories under data/chrome_profiles/{user_id}
- Sniffing CDP performance logs for 42["auth",{...}] frames with uid > 0 validation
- 3.5s cabinet switch delay to capture both Demo and Real SSIDs in a single session
- Missing account slot derivation follows actual cabinet capture in the service
- Async capture wrapped in asyncio.to_thread with hard 75s timeout and guaranteed process cleanup
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import signal
import shutil
import threading
import uuid
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .ssid import DEMO_KIND, KINDS, REAL_KIND, parse_ssid

logger = logging.getLogger("autotrade.uc_handshake")

CABINET_SWITCH_DELAY = 3.5
DEFAULT_LOGIN_URL = "https://pocketoption.com/en/login/"
CABINET_URLS = {
    DEMO_KIND: "https://pocketoption.com/en/cabinet/demo-quick-high-low/",
    REAL_KIND: "https://pocketoption.com/en/cabinet/quick-high-low/",
}
CAPTURE_TIMEOUT = 75.0
_BROWSER_LOCK = threading.Lock()


def _playwright_chromium() -> str | None:
    """Locate Playwright's standalone (non-Snap) Chromium, e.g. on Ubuntu 22.04 VPS hosts."""
    roots = [os.environ.get("PLAYWRIGHT_BROWSERS_PATH"), str(Path.home() / ".cache" / "ms-playwright")]
    for root in filter(None, roots):
        hits = sorted(Path(root).glob("chromium-*/chrome-linux*/chrome"), reverse=True)
        for hit in hits:
            if hit.is_file() and os.access(hit, os.X_OK):
                return str(hit)
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            path = p.chromium.executable_path
        if path and os.path.isfile(path):
            return path
    except Exception:
        pass
    return None


def _find_browser_binary() -> str | None:
    override = os.environ.get("AUTOTRADE_CHROME_BINARY")
    if override and os.path.isfile(override):
        return override
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
        path = shutil.which(name)
        if path:
            return path
    return _playwright_chromium()


@dataclass
class HandshakeResult:
    """Outcome of an automated browser login attempt."""
    success: bool
    tokens: dict[str, str] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    challenge: str | None = None

    def __post_init__(self):
        # Guarantee dictionary copies
        if not isinstance(self.tokens, dict):
            self.tokens = dict(self.tokens or {})
        if not isinstance(self.meta, dict):
            self.meta = dict(self.meta or {})


def _clean_user_id(user_id: str | int) -> str:
    raw = str(user_id).removeprefix("tg:")
    return re.sub(r"[^a-zA-Z0-9_-]", "_", raw)


def _cleanup_profile_locks(profile_dir: Path) -> None:
    for lock_name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        lock_file = profile_dir / lock_name
        if lock_file.is_symlink() or lock_file.exists():
            try:
                lock_file.unlink()
            except Exception:
                pass


def _kill_orphaned_chrome_processes(profile_dir: Path) -> None:
    """Terminate any lingering chrome or chromedriver processes tied to this profile."""
    profile_str = str(profile_dir.resolve())
    try:
        import psutil
        for proc in psutil.process_iter(["pid", "name", "cmdline"]):
            try:
                cmd = " ".join(proc.info.get("cmdline") or [])
                if profile_str in cmd and proc.pid != os.getpid():
                    for child in proc.children(recursive=True):
                        try:
                            child.kill()
                        except (psutil.NoSuchProcess, psutil.AccessDenied):
                            pass
                    proc.kill()
            except (psutil.NoSuchProcess, psutil.AccessDenied, ProcessLookupError):
                pass
    except ImportError:
        pass


class UndetectedChromeBackend:
    """Synchronous undetected-chromedriver engine wrapped for asyncio."""

    def __init__(
        self,
        *,
        login_url: str | None = None,
        cabinet_urls: dict[str, str] | None = None,
        switch_delay: float = CABINET_SWITCH_DELAY,
        timeout: float = CAPTURE_TIMEOUT,
    ) -> None:
        base = os.environ.get("AUTOTRADE_BROKER_WEB_URL", "").rstrip("/")
        self.login_url = login_url or (base + "/en/login/" if base else DEFAULT_LOGIN_URL)
        self.cabinet_urls = cabinet_urls or {
            kind: url.replace("https://pocketoption.com", base or "https://pocketoption.com", 1)
            for kind, url in CABINET_URLS.items()
        }
        self.switch_delay = switch_delay
        self.timeout = timeout

    async def capture(self, user_id: str | int, email: str, password: str) -> HandshakeResult:
        """Run the automated login in a background worker thread with a hard timeout."""
        cancelled = threading.Event()
        profile_dir = Path("data/chrome_profiles") / _clean_user_id(user_id) / uuid.uuid4().hex
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(self._serialized_capture, str(user_id), str(email), str(password), cancelled, profile_dir),
                timeout=self.timeout,
            )
        except asyncio.TimeoutError:
            cancelled.set()
            _kill_orphaned_chrome_processes(profile_dir)
            logger.warning("Browser capture timed out for user %s", user_id)
            return HandshakeResult(success=False, error="login_timeout")
        except asyncio.CancelledError:
            cancelled.set()
            _kill_orphaned_chrome_processes(profile_dir)
            raise
        except Exception as exc:
            logger.error("Browser capture failed (%s: %s)", type(exc).__name__, exc)
            return HandshakeResult(success=False, error="browser_crashed",
                                   meta={"reason": f"{type(exc).__name__}: {str(exc)[:200]}"})

    def _serialized_capture(self, user_id, email, password, cancelled, profile_dir):
        # Display.start changes process DISPLAY; never overlap display/profile owners.
        while not _BROWSER_LOCK.acquire(timeout=0.1):
            if cancelled.is_set():
                return HandshakeResult(success=False, error="login_timeout")
        try:
            if cancelled.is_set():
                return HandshakeResult(success=False, error="login_timeout")
            try:
                return self._sync_capture(user_id, email, password, cancelled, profile_dir)
            except Exception as exc:
                logger.error("Browser launch/run failed (%s: %s)", type(exc).__name__, exc)
                return HandshakeResult(success=False, error="browser_crashed",
                                       meta={"reason": f"{type(exc).__name__}: {str(exc)[:200]}"})
        finally:
            _BROWSER_LOCK.release()

    def _sync_capture(self, user_id: str, email: str, password: str, cancelled: threading.Event | None = None, profile_dir: Path | None = None) -> HandshakeResult:
        """Synchronous Selenium/UC execution running on a dedicated worker thread."""
        try:
            import undetected_chromedriver as uc
            from selenium.webdriver.common.by import By
            from selenium.webdriver.common.keys import Keys
        except ImportError as exc:
            logger.error("Required browser dependencies not installed: %s", exc)
            return HandshakeResult(
                success=False,
                error="missing_dependencies",
            )

        cancelled = cancelled or threading.Event()
        binary = _find_browser_binary()
        if not binary:
            return HandshakeResult(success=False, error="browser_missing")
        clean_id = _clean_user_id(user_id)
        profile_dir = profile_dir or Path("data/chrome_profiles") / clean_id / uuid.uuid4().hex
        profile_dir.mkdir(parents=True, exist_ok=True)
        _cleanup_profile_locks(profile_dir)

        display = None
        driver = None
        frames: dict[str, str] = {}

        try:
            # Reuse an operator-provided display; otherwise own an isolated Xvfb.
            if not os.environ.get("DISPLAY"):
                try:
                    from pyvirtualdisplay import Display
                    display = Display(visible=0, size=(1366, 768))
                    display.start()
                except Exception as exc:
                    logger.warning("Virtual display unavailable (%s)", type(exc).__name__)
                    return HandshakeResult(success=False, error="display_unavailable")
            if cancelled.is_set():
                return HandshakeResult(success=False, error="login_timeout")

            # 2. Chrome Options & Capabilities
            options = uc.ChromeOptions()
            options.set_capability("goog:loggingPrefs", {"performance": "ALL"})
            options.add_argument(f"--user-data-dir={profile_dir.resolve()}")
            options.add_argument("--profile-directory=Default")
            options.add_argument("--no-sandbox")
            options.add_argument("--disable-dev-shm-usage")
            options.add_argument("--disable-gpu")
            options.add_argument("--window-size=1366,768")
            options.add_argument("--log-level=3")

            proxy = os.environ.get("PO_LOGIN_PROXY") or os.environ.get("AUTOTRADE_BROWSER_PROXY")
            if proxy:
                options.add_argument(f"--proxy-server={proxy}")

            # 3. Launch Chrome Driver
            driver = uc.Chrome(options=options, browser_executable_path=binary)
            if cancelled.is_set():
                return HandshakeResult(success=False, error="login_timeout")
            driver.set_page_load_timeout(35)

            # 4. Navigate to Login Page
            driver.get(self.login_url)
            time.sleep(2.0)

            # 5. Read frames from this fresh attempt; never reuse another account's cookies
            self._extract_frames_from_perf(driver, frames)
            if frames:
                logger.info("Found existing session frames in profile for user %s", user_id)
            else:
                # 6. Check for Cloudflare / Turnstile / reCAPTCHA wall before login
                challenge = self._detect_challenge(driver)
                if challenge:
                    # Give short grace period for Turnstile auto-resolution
                    time.sleep(3.0)
                    challenge = self._detect_challenge(driver)
                    if challenge:
                        logger.warning("Initial page blocked by %s for user %s", challenge, user_id)
                        return HandshakeResult(success=False, error="challenge_blocked", challenge=challenge)

                # 7. Locate Email and Password fields
                email_input = None
                for selector in (
                    'input[name="email"]',
                    'input[type="email"]',
                    'input[name="login"]',
                    'input[name="username"]',
                ):
                    try:
                        elems = driver.find_elements(By.CSS_SELECTOR, selector)
                        for el in elems:
                            if el.is_displayed():
                                email_input = el
                                break
                        if email_input:
                            break
                    except Exception:
                        continue

                pwd_input = None
                try:
                    pwds = driver.find_elements(By.CSS_SELECTOR, 'input[type="password"]')
                    for el in pwds:
                        if el.is_displayed():
                            pwd_input = el
                            break
                except Exception:
                    pass

                if not email_input or not pwd_input:
                    # Maybe already logged in and redirected to cabinet?
                    curr_url = driver.current_url.lower()
                    if "cabinet" in curr_url or "trading" in curr_url:
                        logger.info("Already at cabinet URL: %s", curr_url)
                    else:
                        challenge = self._detect_challenge(driver)
                        if challenge:
                            return HandshakeResult(success=False, error="challenge_blocked", challenge=challenge)
                        return HandshakeResult(success=False, error="form_not_found")
                else:
                    # Fill credentials smoothly
                    email_input.clear()
                    email_input.send_keys(email)
                    time.sleep(0.15)
                    pwd_input.clear()
                    pwd_input.send_keys(password)
                    time.sleep(0.2)

                    # Submit form
                    try:
                        submit_btn = driver.find_element(
                            By.CSS_SELECTOR,
                            'button[type="submit"], input[type="submit"], button.btn-primary'
                        )
                        submit_btn.click()
                    except Exception:
                        pwd_input.send_keys(Keys.RETURN)

                    # 8. Post-submit wait and error detection
                    deadline = time.time() + 25.0
                    while time.time() < deadline and not cancelled.is_set():
                        time.sleep(1.0)
                        self._extract_frames_from_perf(driver, frames)
                        if frames:
                            break

                        # Check for visible error feedback
                        err_text = self._check_form_errors(driver, By)
                        if err_text:
                            logger.info("Broker rejected login credentials.")
                            return HandshakeResult(success=False, error="invalid_credentials")

                        # Check for challenges appearing post-submit
                        challenge = self._detect_challenge(driver)
                        if challenge:
                            # Wait up to 5 seconds to see if it clears
                            time.sleep(4.0)
                            challenge = self._detect_challenge(driver)
                            if challenge:
                                return HandshakeResult(success=False, error="challenge_blocked", challenge=challenge)

            # 9. Dual-SSID Extraction (Cabinet Switch)
            if frames:
                have_kind = next(iter(frames))
                other_kind = REAL_KIND if have_kind == DEMO_KIND else DEMO_KIND
                if other_kind not in frames and other_kind in self.cabinet_urls:
                    try:
                        if cancelled.is_set():
                            return HandshakeResult(success=False, error="login_timeout")
                        driver.get(self.cabinet_urls[other_kind])
                        # Let the switched cabinet initialize its own account socket first.
                        if cancelled.wait(self.switch_delay):
                            return HandshakeResult(success=False, error="login_timeout")
                        switch_deadline = time.time() + 15.0
                        while time.time() < switch_deadline and not cancelled.is_set():
                            time.sleep(0.5)
                            self._extract_frames_from_perf(driver, frames)
                            if other_kind in frames:
                                break
                    except Exception as exc:
                        logger.warning("Could not switch to %s cabinet: %s", other_kind, exc)

            # 10. Keep browser cookies encrypted with captured tokens, never invent uid=0 tokens
            cookies = []
            try:
                cookies = driver.get_cookies()
            except Exception:
                pass

            if not frames:
                challenge = self._detect_challenge(driver)
                if challenge:
                    return HandshakeResult(success=False, error="challenge_blocked", challenge=challenge)
                return HandshakeResult(success=False, error="capture_failed")

            if cancelled.is_set():
                return HandshakeResult(success=False, error="login_timeout")
            # Derivation is explicit service fallback, never mislabeled as broker capture.
            method = "websocket"
            meta = {
                "method": method,
                "derived": False,
                "_browser_session": {"cookies": cookies},
            }
            return HandshakeResult(success=True, tokens=frames, meta=meta)

        finally:
            # Resource & Loop Safety cleanup
            if driver is not None:
                try:
                    driver.quit()
                except Exception:
                    pass
            if display is not None:
                try:
                    display.stop()
                except Exception:
                    pass
            _kill_orphaned_chrome_processes(profile_dir)
            _cleanup_profile_locks(profile_dir)
            shutil.rmtree(profile_dir, ignore_errors=True)

    def _extract_frames_from_perf(self, driver, frames: dict[str, str]) -> None:
        """Parse Chrome DevTools Protocol performance logs for 42['auth',{...}] packets."""
        try:
            logs = driver.get_log("performance")
        except Exception:
            return

        for entry in logs:
            try:
                msg_str = entry.get("message")
                if not msg_str:
                    continue
                msg = json.loads(msg_str).get("message", {})
                method = msg.get("method")
                if method in ("Network.webSocketFrameSent", "Network.webSocketFrameReceived"):
                    params = msg.get("params", {})
                    payload = params.get("response", {}).get("payloadData") or params.get("payloadData")
                    if payload and '42["auth"' in payload:
                        match = re.search(r'42\["auth",\s*\{.*\}\]', payload)
                        if match:
                            raw = match.group(0).strip()
                            body = parse_ssid(raw)
                            if body and body.get("session"):
                                uid = body.get("uid")
                                try:
                                    uid_val = int(uid)
                                except (TypeError, ValueError):
                                    uid_val = 0
                                if uid_val > 0:
                                    flag = body.get("isDemo")
                                    if flag in (1, "1"):
                                        frames[DEMO_KIND] = raw
                                    elif flag in (0, "0"):
                                        frames[REAL_KIND] = raw
            except Exception:
                continue

    def _detect_challenge(self, driver) -> str | None:
        """Identify Cloudflare Turnstile, reCAPTCHA, or Cloudflare challenge pages."""
        try:
            title = (driver.title or "").lower()
            if "just a moment" in title or "attention required" in title or "security check" in title:
                return "cloudflare_turnstile"

            page_src = (driver.page_source or "").lower()
            if "cf-turnstile" in page_src or "challenges.cloudflare.com" in page_src:
                return "cloudflare_turnstile"
            if "g-recaptcha" in page_src or "recaptcha.net" in page_src:
                return "recaptcha"
        except Exception:
            pass
        return None

    def _check_form_errors(self, driver, By) -> str | None:
        """Check for visible error banners indicating wrong login/password."""
        try:
            selectors = (
                '.alert', '.error', '.errors', '.invalid-feedback',
                '.help-block', '.form-error', '[role=alert]',
            )
            for sel in selectors:
                elements = driver.find_elements(By.CSS_SELECTOR, sel)
                for el in elements:
                    if el.is_displayed():
                        text = el.text.strip()
                        if text and ("login" in text.lower() or "password" in text.lower() or "invalid" in text.lower() or "incorrect" in text.lower()):
                            return text
        except Exception:
            pass
        return None
