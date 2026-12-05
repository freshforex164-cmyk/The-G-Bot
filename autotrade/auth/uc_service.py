"""Automated login service invoking UndetectedChromeBackend and storing validated dual sessions."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from .ssid import DEMO_KIND, REAL_KIND, parse_ssid, with_kind, account_kind
from .uc_handshake import UndetectedChromeBackend, HandshakeResult

logger = logging.getLogger("autotrade.uc_service")


class AutoLoginError(Exception):
    def __init__(self, status_code: int, error: str, message: str, challenge: str | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error = error
        self.message = message
        self.challenge = challenge


async def execute_auto_login(
    vault: Any,
    user_id: str,
    email: str,
    password: str,
    *,
    backend: Any | None = None,
    timeout: float = 75.0,
) -> dict[str, Any]:
    """Execute automated login, validate dual-SSID with positive matching UID, and store in vault."""
    if backend is None:
        backend = UndetectedChromeBackend(timeout=timeout)

    try:
        result: HandshakeResult = await asyncio.wait_for(
            backend.capture(user_id=user_id, email=email, password=password),
            timeout=timeout,
        )
    except asyncio.TimeoutError:
        logger.warning("Auto-login timed out (~%ss) for user %s", timeout, user_id)
        raise AutoLoginError(
            409,
            "login_timeout",
            "Pocket Option login timed out (~75s). Please try manual SSID fallback with /at_ssid or /at_session.",
        )
    except Exception as exc:
        logger.error("Auto-login unhandled error for user %s: %s", user_id, exc)
        raise AutoLoginError(
            409,
            "browser_error",
            f"Automated browser error ({type(exc).__name__}: {str(exc)[:160]}). Please try /at_ssid or /at_session.",
        )

    if not result.success:
        if result.error == "challenge_blocked" or result.challenge:
            raise AutoLoginError(
                409,
                "challenge_blocked",
                f"Login page blocked by {result.challenge or 'a security check'} (Cloudflare/reCAPTCHA). "
                "Please use manual session connection with /at_ssid (or /at_session).",
                challenge=result.challenge,
            )
        if result.error == "invalid_credentials":
            raise AutoLoginError(
                401,
                "invalid_credentials",
                "Invalid Pocket Option email or password. Please verify your login credentials.",
            )
        if result.error == "missing_dependencies":
            raise AutoLoginError(
                503,
                "missing_dependencies",
                "Automated browser dependencies (undetected-chromedriver/selenium/setuptools) are missing on VPS. "
                "Run scripts/setup_vps_browser.sh or use /at_ssid.",
            )
        reasons = {
            "browser_missing": "Chrome/Chromium binary not found on server - run scripts/setup_vps_browser.sh",
            "display_unavailable": "virtual display (Xvfb) unavailable - run scripts/setup_vps_browser.sh",
            "login_timeout": "login page timed out",
            "form_not_found": "login form not found on the page",
            "capture_failed": "no session token captured after login",
        }
        reason = reasons.get(result.error or "", result.error or "failed")
        extra = (result.meta or {}).get("reason")
        if extra:
            reason = f"{reason}: {extra}"
        status = 500 if result.error in ("browser_missing", "display_unavailable", "browser_crashed") else 409
        raise AutoLoginError(
            status,
            result.error or "capture_failed",
            f"Login capture could not complete ({reason}). Please use /at_ssid or /at_session.",
        )

    tokens = dict(result.tokens or {})
    captured = set(tokens)
    for kind, raw in tokens.items():
        if kind not in (DEMO_KIND, REAL_KIND) or account_kind(raw) != kind:
            raise AutoLoginError(422, "malformed_tokens", "Captured session does not match its account slot. Please use /at_ssid.")
    # If one slot was captured with uid > 0, derive the other slot if missing
    if DEMO_KIND in tokens and REAL_KIND not in tokens:
        derived = with_kind(tokens[DEMO_KIND], REAL_KIND)
        if derived:
            tokens[REAL_KIND] = derived
    elif REAL_KIND in tokens and DEMO_KIND not in tokens:
        derived = with_kind(tokens[REAL_KIND], DEMO_KIND)
        if derived:
            tokens[DEMO_KIND] = derived

    demo_raw = tokens.get(DEMO_KIND)
    real_raw = tokens.get(REAL_KIND)
    if not demo_raw or not real_raw:
        raise AutoLoginError(
            409,
            "incomplete_tokens",
            "Could not capture both Demo and Real session tokens. Please use /at_ssid or /at_session.",
        )

    demo_payload = parse_ssid(demo_raw)
    real_payload = parse_ssid(real_raw)
    if not demo_payload or not real_payload:
        raise AutoLoginError(
            422,
            "malformed_tokens",
            "Captured session tokens were malformed. Please use /at_ssid.",
        )

    try:
        demo_uid = int(demo_payload.get("uid", 0))
        real_uid = int(real_payload.get("uid", 0))
    except (TypeError, ValueError):
        demo_uid = real_uid = 0

    if demo_uid <= 0 or real_uid <= 0 or demo_uid != real_uid:
        raise AutoLoginError(
            422,
            "uid_mismatch",
            f"Session UID validation failed (demo={demo_uid}, real={real_uid}). "
            "Tokens must have matching positive UID. Please connect manually with /at_ssid.",
        )

    # Store into TokenVault using existing schema without migrations
    browser_session = (result.meta or {}).get("_browser_session")
    meta_demo = {"method": "auto_login", "derived": DEMO_KIND not in captured or result.meta.get("derived", False)}
    meta_real = {"method": "auto_login", "derived": REAL_KIND not in captured or result.meta.get("derived", False)}

    await vault.store(user_id, DEMO_KIND, demo_raw, meta_demo, browser_session=browser_session)
    await vault.store(user_id, REAL_KIND, real_raw, meta_real, browser_session=browser_session)

    return {
        "stored": [DEMO_KIND, REAL_KIND],
        "uid": demo_uid,
        "method": result.meta.get("method", "websocket"),
    }
