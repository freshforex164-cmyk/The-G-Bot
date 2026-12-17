"""GBot -> autotrade service client (standard library only).

GBot itself still never places trades. These calls only ask the separate autotrade service
(see autotrade/README.md) to start, stop or configure a user's bot. Each Telegram user maps to the
service user id ``tg:<telegram user id>``. Tokens are short-lived HS256 JWTs signed with the shared
AUTOTRADE_JWT_SECRET and are never logged.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import time
import urllib.error
import socket
import urllib.parse
import urllib.request
from typing import Any, Callable

from runtime_env import load_environment

load_environment()

API_TOKEN_TTL_SECONDS = 120
LOGIN_LINK_TTL_SECONDS = 900          # the /at_login link works for 15 minutes
SIGNAL_TOKEN_TTL_SECONDS = 30         # a signal hand-off token only places that one signal
SERVICE_SUBJECT = "service:gbot"      # GBot itself, for the "who is auto-trading" list
ROSTER_MAX_AGE_SECONDS = 20.0
STARTING_GRACE_SECONDS = 90.0


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def make_jwt(secret: str, claims: dict[str, Any]) -> str:
    header = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    payload = _b64(json.dumps(claims, separators=(",", ":")).encode())
    signing_input = f"{header}.{payload}".encode("ascii")
    signature = hmac.new(secret.encode(), signing_input, hashlib.sha256).digest()
    return f"{header}.{payload}.{_b64(signature)}"



def is_loopback_url(url: str | None) -> bool:
    """Return True if url is empty or points to a loopback address (127.x, localhost, 0.0.0.0, ::1)."""
    if not url:
        return True
    from urllib.parse import urlsplit
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").strip().lower()
        if not host:
            return True
        return host in {"127.0.0.1", "localhost", "::1", "0.0.0.0"} or host.startswith("127.")
    except Exception:
        return True

def service_user_id(telegram_user_id: int | str) -> str:
    return f"tg:{int(telegram_user_id)}"


class AutotradeError(Exception):
    """A non-2xx answer (status > 0) or no answer at all (status == 0)."""

    def __init__(self, status: int, code: str, message: str = "", kind: str | None = None) -> None:
        super().__init__(f"{status} {code}")
        self.status, self.code, self.message, self.kind = status, code, message, kind


class AutotradeClient:
    def __init__(
        self,
        base_url: str,
        jwt_secret: str,
        *,
        public_url: str | None = None,
        timeout: float = 20.0,
        opener: Callable[..., Any] | None = None,
        clock: Callable[[], float] = time.time,
        dns_checker: Callable[[str], tuple[bool, str]] | None = None,
    ) -> None:
        if len(jwt_secret) < 32:
            raise ValueError("AUTOTRADE_JWT_SECRET must be at least 32 characters")
        self.base_url = base_url.rstrip("/")
        # public_url must be externally reachable by end-user mobile devices.
        # Never silently fall back to loopback base_url in production.
        self.raw_public_url = public_url or (base_url if not is_loopback_url(base_url) else None)
        candidate = self.raw_public_url
        allow_loopback = os.getenv("ALLOW_LOOPBACK_PAIRING", "").strip().lower() in {"1", "true", "yes"}
        if candidate and (not is_loopback_url(candidate) or allow_loopback):
            self.public_url = candidate.rstrip("/")
        else:
            self.public_url = None
        self._secret = jwt_secret
        self._timeout = timeout
        self._open = opener or urllib.request.urlopen
        self._clock = clock
        self._dns_checker = dns_checker
        self._reachability_cache: tuple[float, bool, str] | None = None

    def is_public_reachable(self) -> tuple[bool, str]:
        """Check if public_url host is resolvable via DNS and reachable."""
        target = self.public_url or self.raw_public_url
        if not target:
            return False, "AUTOTRADE_PUBLIC_URL not configured"
        now = self._clock()
        cached = self._reachability_cache
        if cached and (now - cached[0]) < 30.0:
            return cached[1], cached[2]
        if self._dns_checker is not None:
            res = self._dns_checker(target)
            self._reachability_cache = (now, res[0], res[1])
            return res
        try:
            parsed = urllib.parse.urlparse(target)
            host = parsed.hostname
            if not host:
                res = (False, "invalid URL format")
            else:
                port = parsed.port or (443 if parsed.scheme == "https" else 80)
                socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
                res = (True, "DNS OK")
        except socket.gaierror as exc:
            res = (False, f"DNS resolution failed ({exc})")
        except Exception as exc:
            res = (False, f"Reachability check failed ({type(exc).__name__})")
        self._reachability_cache = (now, res[0], res[1])
        return res

    @classmethod
    def from_env(cls) -> "AutotradeClient | None":
        """Use the local service by default; no trading commands without a JWT secret."""
        url = os.getenv("AUTOTRADE_API_URL", "").strip() or "http://127.0.0.1:8100"
        secret = os.environ.get("AUTOTRADE_JWT_SECRET", "").strip()
        if not url or not secret:
            return None
        public_candidate = (
            os.getenv("AUTOTRADE_PUBLIC_URL", "").strip()
            or os.getenv("AUTOTRADE_PAIR_URL", "").strip()
            or os.getenv("RENDER_EXTERNAL_URL", "").strip()
            or os.getenv("PUBLIC_URL", "").strip()
        )
        if not public_candidate and os.getenv("AUTOTRADE_PUBLIC_HOST", "").strip():
            host = os.getenv("AUTOTRADE_PUBLIC_HOST", "").strip()
            port = os.getenv("AUTOTRADE_PORT", "8100").strip()
            public_candidate = f"http://{host}:{port}"
        return cls(url, secret, public_url=public_candidate or None)

    def token(self, telegram_user_id: int | str | None, *, scope: str = "full", admin: bool = False) -> str:
        now = int(self._clock())
        ttl = {"login": LOGIN_LINK_TTL_SECONDS, "signal": SIGNAL_TOKEN_TTL_SECONDS}.get(scope, API_TOKEN_TTL_SECONDS)
        sub = SERVICE_SUBJECT if scope == "service" else service_user_id(telegram_user_id)  # type: ignore[arg-type]
        claims: dict[str, Any] = {"sub": sub, "iat": now, "exp": now + ttl}
        if scope != "full":
            claims["scope"] = scope
        if admin and scope == "full":
            claims["role"] = "admin"
        return make_jwt(self._secret, claims)

    def login_link(self, telegram_user_id: int | str) -> str:
        # The token goes in the fragment so it is never sent to the server or its logs.
        base = self.public_url or self.base_url
        return f"{base}/login#t={self.token(telegram_user_id, scope='login')}"

    def pair_link(self, telegram_user_id: int | str) -> str | None:
        """15-minute browser pairing link; returns None if no external public URL is configured
        or if an ephemeral tunnel (e.g. trycloudflare.com) fails DNS resolution."""
        if not self.public_url:
            return None
        parsed = urllib.parse.urlparse(self.public_url)
        host = parsed.hostname or ""
        if host.endswith(".trycloudflare.com") or self._dns_checker is not None:
            reachable, _ = self.is_public_reachable()
            if not reachable:
                return None
        return f"{self.public_url}/pair#t={self.token(telegram_user_id, scope='login')}"

    # -- HTTP ---------------------------------------------------------------------------------
    def _request_sync(self, method: str, path: str, token: str, body: Any, timeout: float) -> Any:
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(f"{self.base_url}{path}", data=data, method=method)
        request.add_header("Authorization", f"Bearer {token}")
        request.add_header("Accept", "application/json")
        lab_request = path.startswith("/admin/lab/")
        if lab_request:
            from lab_diagnostics import context, event
            current = context.get()
            if current:
                request.add_header("X-Lab-Correlation-ID", current[0])
        if data is not None:
            request.add_header("Content-Type", "application/json")
        attempts = 3 if method in ("GET", "HEAD") else 1
        last_exc = None
        for attempt in range(attempts):
            try:
                with self._open(request, timeout=timeout) as response:
                    raw = response.read()
                    if lab_request:
                        event("LAB_API_RESPONSE_RECEIVED", http_status=getattr(response, "status", 200))
                    return json.loads(raw) if raw else None
            except urllib.error.HTTPError as exc:
                if lab_request:
                    event("LAB_API_RESPONSE_RECEIVED", http_status=exc.code)
                raise self._error(exc.code, exc.read()) from None
            except (urllib.error.URLError, OSError, TimeoutError) as exc:
                last_exc = exc
                if attempt + 1 < attempts:
                    time.sleep(0.3 * (2 ** attempt))
                    continue
                raise AutotradeError(0, "unreachable", str(exc)) from None
        raise AutotradeError(0, "unreachable", str(last_exc)) from None

    @staticmethod
    def _error(status: int, raw: bytes) -> AutotradeError:
        try:
            detail = json.loads(raw or b"{}").get("detail")
        except (ValueError, AttributeError):
            detail = None
        if isinstance(detail, dict):
            return AutotradeError(status, str(detail.get("error", status)), str(detail.get("message") or
                                  detail.get("reason") or ""), detail.get("kind"))
        if isinstance(detail, list):   # pydantic validation errors
            text = "; ".join(str(item.get("msg", "")) for item in detail if isinstance(item, dict))
            return AutotradeError(status, "invalid_settings", text)
        return AutotradeError(status, {401: "unauthorized", 403: "forbidden", 404: "not_found"}.get(status, "error"),
                              str(detail or ""))

    async def _call(self, method: str, path: str, telegram_user_id: int | str | None, body: Any = None, *,
                    admin: bool = False, timeout: float | None = None, scope: str = "full") -> Any:
        token = self.token(telegram_user_id, admin=admin, scope=scope)
        return await asyncio.to_thread(self._request_sync, method, path, token, body, timeout or self._timeout)

    async def health(self, timeout: float = 3.0) -> dict[str, Any] | None:
        """Check the autotrade service health without authentication."""
        try:
            return await self._call("GET", "/healthz", None, timeout=timeout, scope="service")
        except Exception:
            return None

    async def is_ready(self, timeout: float = 3.0) -> bool:
        h = await self.health(timeout=timeout)
        return bool(h and h.get("ok"))

    async def is_feed_ready(self, timeout: float = 3.0) -> bool:
        """True only when API is reachable AND market data feed is confirmed ready."""
        h = await self.health(timeout=timeout)
        if not h or not h.get("ok"):
            return False
        if "market_data_ready" in h:
            return bool(h["market_data_ready"])
        feed = h.get("feed") or {}
        return (
            feed.get("health_state") == "FEED_HEALTHY"
            or (feed.get("state") == "connected" and len(feed.get("symbols", [])) > 0 and feed.get("listeners", 0) > 0)
        )

    async def wait_until_ready(self, timeout: float = 15.0) -> bool:
        start = time.monotonic()
        while time.monotonic() - start < timeout:
            if await self.is_ready(timeout=2.0):
                return True
            await asyncio.sleep(0.5)
        return False

    async def start(self, uid: int | str) -> dict[str, Any]:
        return await self._call("POST", "/trading/start", uid)

    async def stop(self, uid: int | str) -> dict[str, Any]:
        # Waits for open trades to settle (up to ~3 minutes on the service side).
        return await self._call("POST", "/trading/stop", uid, {"drain": True}, timeout=200)

    async def settings(self, uid: int | str) -> dict[str, Any]:
        return await self._call("GET", "/trading/settings", uid)

    async def update_settings(self, uid: int | str, patch: dict[str, Any]) -> dict[str, Any]:
        return await self._call("PATCH", "/trading/settings", uid, patch)

    async def stats(self, uid: int | str) -> dict[str, Any]:
        return await self._call("GET", "/trading/stats", uid)

    async def submit_signal(self, uid: int | str, signal: dict[str, Any]) -> dict[str, Any]:
        """Hand a signal to this user's running auto-trading bot. Uses a short-lived signal-only token."""
        return await self._call("POST", "/trading/signal", uid, signal, timeout=6, scope="signal")

    async def auth_status(self, uid: int | str) -> dict[str, Any]:
        """Saved session state per account type (no broker connection)."""
        return await self._call("GET", "/auth/status", uid)

    async def balance(self, uid: int | str, fresh: bool = True) -> dict[str, Any]:
        return await self._call("GET", f"/trading/balance?fresh={'true' if fresh else 'false'}", uid, timeout=45)

    async def active_users(self) -> set[int]:
        """Telegram ids of users who are auto-trading GBot signals right now."""
        data = await self._call("GET", "/trading/active", None, timeout=5, scope="service")
        ids: set[int] = set()
        for user in (data or {}).get("users", []):
            if isinstance(user, str) and user.startswith("tg:"):
                try:
                    ids.add(int(user[3:]))
                except ValueError:
                    pass
        return ids

    async def rotations(self) -> dict[int, dict]:
        now = time.monotonic()
        last_at, cached = getattr(self, "_rotations_cache", (0.0, None))
        if cached is not None and (now - last_at) < 3.0:
            return dict(cached)
        data = await self._call("GET", "/trading/rotations", None, timeout=5, scope="service")
        result = {}
        for uid, change in (data or {}).get("users", {}).items():
            if isinstance(uid, str) and uid.startswith("tg:") and isinstance(change, dict):
                try:
                    result[int(uid[3:])] = change
                except ValueError:
                    pass
        self._rotations_cache = (now, dict(result))
        return result

    async def acknowledge_rotation(self, uid: int, asset: str) -> None:
        self._rotations_cache = (0.0, None)
        await self._call("POST", "/trading/rotations/ack", None,
                         {"user_id": service_user_id(uid), "asset": asset}, scope="service", timeout=5)

    async def start_handshake(self, uid: int | str, *, force: bool = False) -> dict[str, Any]:
        return await self._call("POST", "/auth/handshake", uid, {"force": force}, scope="login", timeout=30)

    async def get_handshake(self, uid: int | str, session_id: str) -> dict[str, Any]:
        return await self._call("GET", f"/auth/handshake/{session_id}", uid, scope="login", timeout=15)

    async def submit_manual_session(self, uid: int | str, kind: str, ssid: str) -> dict[str, Any]:
        """Store a pasted SSID in the user's encrypted vault slot. The value is never logged."""
        return await self._call("POST", "/auth/manual-session", uid, {"kind": kind, "ssid": ssid}, timeout=45)

    async def revoke(self, uid: int | str) -> None:
        await self._call("DELETE", "/auth/sessions", uid)

    async def halt(self, admin_uid: int | str) -> None:
        await self._call("POST", "/admin/halt", admin_uid, admin=True)

    async def resume(self, admin_uid: int | str) -> None:
        await self._call("POST", "/admin/resume", admin_uid, admin=True)


    async def _lab_call(self, method, path, admin_uid, body=None, *, action, experiment_id=None, expected=dict):
        if admin_uid is None:
            raise AutotradeError(403, "forbidden")
        from lab_diagnostics import scope, event, category
        with scope(action):
            start = time.monotonic()
            event("LAB_API_REQUEST_STARTED", experiment_id=experiment_id)
            try:
                result = await self._call(method, path, admin_uid, body, admin=True)
                if not isinstance(result, expected):
                    raise AutotradeError(502, "invalid_response")
                if action in ("stats", "shadow") and not (isinstance(result.get("actual"), dict) and isinstance(result.get("shadow"), dict) and (result.get("experiment") is None or isinstance(result.get("experiment"), dict))):
                    raise AutotradeError(502, "invalid_response")
                if action == "experiments" and any(not isinstance(e, dict) or not isinstance(e.get("id"), str) or not isinstance(e.get("name"), str) for e in result):
                    raise AutotradeError(502, "invalid_response")
                if action in ("start", "pause", "stop", "save") and not (isinstance(result.get("id"), str) and isinstance(result.get("name"), str) and result.get("status") in ("running", "paused", "stopped", "draft")):
                    raise AutotradeError(502, "invalid_response")
                if action == "reset" and not isinstance(result.get("stats_baseline_at"), (int, float)):
                    raise AutotradeError(502, "invalid_response")
            except (ValueError, TypeError, AttributeError) as exc:
                event("LAB_OPERATION_FAILED", stage="api_client", exception_class=type(exc).__name__, error_category="invalid_response")
                raise AutotradeError(502, "invalid_response") from None
            except AutotradeError as exc:
                event("LAB_OPERATION_FAILED", stage="api_client", http_status=exc.status, exception_class=type(exc).__name__, error_category=category(exc), duration_ms=round((time.monotonic()-start)*1000, 2))
                raise
            return result

    @staticmethod
    def _lab_id(exp_id):
        if not isinstance(exp_id, str) or not exp_id.strip():
            raise AutotradeError(422, "invalid_settings")
        return urllib.parse.quote(exp_id, safe="")

    async def save_lab_experiment(self, exp_data, *, admin_uid=None):
        return await self._lab_call("POST", "/admin/lab/experiment", admin_uid, exp_data, action="save")

    async def list_lab_experiments(self, *, admin_uid=None):
        return await self._lab_call("GET", "/admin/lab/experiments", admin_uid, action="experiments", expected=list)

    async def start_lab_experiment(self, exp_id, *, admin_uid=None):
        return await self._lab_call("POST", f"/admin/lab/experiment/{self._lab_id(exp_id)}/start", admin_uid, action="start", experiment_id=exp_id)

    async def pause_lab_experiment(self, exp_id, *, admin_uid=None):
        return await self._lab_call("POST", f"/admin/lab/experiment/{self._lab_id(exp_id)}/pause", admin_uid, action="pause", experiment_id=exp_id)

    async def stop_lab_experiment(self, exp_id, *, admin_uid=None):
        return await self._lab_call("POST", f"/admin/lab/experiment/{self._lab_id(exp_id)}/stop", admin_uid, action="stop", experiment_id=exp_id)

    async def get_lab_stats(self, experiment_id=None, *, admin_uid=None):
        query = "?" + urllib.parse.urlencode({"experiment_id": experiment_id}) if experiment_id else ""
        return await self._lab_call("GET", "/admin/lab/stats" + query, admin_uid, action="stats", experiment_id=experiment_id)

    async def reset_lab_stats(self, experiment_id=None, *, admin_uid=None):
        query = "?" + urllib.parse.urlencode({"experiment_id": experiment_id}) if experiment_id else ""
        return await self._lab_call("POST", "/admin/lab/stats/reset" + query, admin_uid, action="reset", experiment_id=experiment_id)


class AutotradeRoster:
    """GBot's cached copy of the service's "who is auto-trading" list.

    Signals for chats on this list are handed to the auto-trade service (and their raw cards are not
    sent); everyone else gets the normal card. Local start/stop updates apply at once; the list is
    re-read from the service when older than ``max_age`` seconds. If the service cannot be reached,
    the last known list is kept, so nobody is switched by a network hiccup."""

    def __init__(self, client: AutotradeClient | None, *, max_age: float = ROSTER_MAX_AGE_SECONDS,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.client, self.max_age, self._clock = client, max_age, clock
        self._ids: set[int] = set()
        self._added_at: dict[int, float] = {}
        self._fetched_at: float | None = None
        self._lock = asyncio.Lock()

    def active_ids(self) -> set[int]:
        return set(self._ids)

    def is_active(self, chat_id: int) -> bool:
        return int(chat_id) in self._ids

    def add(self, chat_id: int) -> None:
        self._ids.add(int(chat_id))
        self._added_at[int(chat_id)] = self._clock()

    def release(self, chat_id: int, grace: float = STARTING_GRACE_SECONDS) -> None:
        """Discard unless the chat started auto-trading within ``grace`` seconds (worker still starting)."""
        started = self._added_at.get(int(chat_id))
        if started is not None and self._clock() - started < grace:
            return
        self.discard(chat_id)

    def discard(self, chat_id: int) -> None:
        self._ids.discard(int(chat_id))
        self._added_at.pop(int(chat_id), None)   # an explicit stop ends the starting grace at once

    @property
    def stale(self) -> bool:
        return self._fetched_at is None or self._clock() - self._fetched_at > self.max_age

    async def refresh(self, timeout: float = 3.0) -> bool:
        if self.client is None:
            return False
        async with self._lock:
            if not self.stale:
                return True
            try:
                ids = await asyncio.wait_for(self.client.active_users(), timeout=timeout)
            except Exception:
                self._fetched_at = self._clock() - self.max_age / 2    # retry soon, keep the old list
                return False
            now = self._clock()
            # Keep chats whose worker is still starting (not yet on the service list): no drop to Signal Mode.
            starting = {uid for uid, t in self._added_at.items() if now - t < STARTING_GRACE_SECONDS}
            self._ids, self._fetched_at = set(ids) | (self._ids & starting), now
            return True
