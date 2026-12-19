from __future__ import annotations

import asyncio
import json
import os
import contextlib
import io
import zipfile
import logging
import time
import secrets
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Literal

import jwt
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

from ..auth.browser_memory import container_memory, install_quiet_playwright_handler
from ..auth.handshake import LoginCooldown
from ..errors import ReauthRequired, SettingsError
from .ratelimit import RateLimiter, parse_rate, wait_text
from ..auth.ssid import is_well_formed
from ..runtime import Runtime
from ..trading.manager import CapacityError, LiveDisabled, ServiceUnavailable, TradingHalted
from ..trading.models import Decision

from lab_diagnostics import scope as lab_scope, event as lab_event, category as lab_category

log = logging.getLogger("autotrade.api")


@dataclass(frozen=True)
class Principal:
    user_id: str
    is_admin: bool = False
    # "full" = normal API token. "login" = short-lived link token (e.g. sent by the Telegram bot)
    # that may only drive /auth/handshake*. "signal" = GBot's signal hand-off token: only
    # POST /trading/signal. "service" = GBot itself (sub "service:gbot"): only GET /trading/active.
    # Every route rejects the scopes it was not made for.
    scope: str = "full"


SCOPES = ("full", "login", "signal", "service")
SERVICE_SUBJECT = "service:gbot"
TOO_MANY_LOGINS = "Another sign-in is in progress on the server. Try again in a minute."
SUBMIT_FAILED = "The sign-in could not be submitted. Use the Pocket Option page to continue."
SAFE_SUBMIT_MESSAGES = frozenset({
    "The broker login page is not ready.",
    "Use the broker page to complete this login.",
    "Could not submit the broker login. Use the broker page to continue.",
    "Enter a valid email address.",
    "Enter a valid password.",
})
LOGIN_PAGE = Path(__file__).with_name("login_page.html")
PAIR_PAGE = Path(__file__).with_name("pair_page.html")
bearer_scheme = HTTPBearer(auto_error=False)
EXTENSION_DIR = Path(__file__).resolve().parents[2] / "extension"


class PairSessionPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")
    token: str | None = None
    kind: Literal["demo", "real"] | None = None
    ssid: SecretStr = Field(min_length=20, max_length=4096)



def jwt_principal(secret: str, audience: str | None = None) -> Callable[..., Principal]:
    """Default auth: your existing system issues an HS256 JWT with ``sub`` = internal user id.
    Replace with your own dependency via ``create_app(auth=...)`` if you already have sessions."""
    if len(secret) < 32:
        raise RuntimeError("AUTOTRADE_JWT_SECRET must be at least 32 characters")
    bearer = HTTPBearer(auto_error=False)

    def dep(creds: HTTPAuthorizationCredentials | None = Depends(bearer_scheme)) -> Principal:
        if creds is None:
            raise HTTPException(401, "missing bearer token")
        try:
            claims = jwt.decode(creds.credentials, secret, algorithms=["HS256"], audience=audience,
                                options={"require": ["exp", "sub"], "verify_aud": audience is not None})
        except jwt.PyJWTError:
            raise HTTPException(401, "invalid or expired token") from None
        sub = str(claims["sub"])
        if not (0 < len(sub) <= 128):
            raise HTTPException(401, "invalid token")
        scope = str(claims.get("scope", "full"))
        if scope not in SCOPES:
            raise HTTPException(401, "invalid token")
        return Principal(sub, scope == "full" and claims.get("role") == "admin", scope)

    return dep


class CheckoutBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    package_id: str = Field(min_length=1, max_length=64)
    email: str | None = Field(None, max_length=256)
    callback_url: str | None = Field(None, max_length=1024)


class SettingsPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["demo", "live"] | None = None
    confirm_live: bool = False
    strategy: str | None = Field(None, max_length=32)
    symbol_real: str | None = Field(None, max_length=32)
    symbol_otc: str | None = Field(None, max_length=32)
    stake: float | None = None
    expiry_seconds: int | None = None
    max_concurrent: int | None = None
    daily_stop_loss: float | None = None
    daily_take_profit: float | None = None
    stop_balance: float | None = None
    cooldown_seconds: int | None = None
    min_payout: int | None = None
    max_tick_age_seconds: float | None = None
    follow_signals: bool | None = None
    stake_mode: Literal["fixed", "martingale"] | None = None
    martingale_multiplier: float | None = None
    martingale_max_steps: int | None = None
    base_stake: float | None = None
    route_assets: list[str] | None = Field(None, max_length=4)


class OriginalSignalContext(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    setup: Literal["UP_CONTINUATION_BUY", "UP_PULLBACK_SELL", "DOWN_CONTINUATION_SELL", "DOWN_PULLBACK_BUY"]
    direction: Literal["BUY", "SELL"]
    regime: Literal["UPTREND", "DOWNTREND"]
    candle_time: int = Field(ge=0)
    asset: str = Field(min_length=3, max_length=32, pattern=r"^[A-Za-z0-9_#-]+$")
    swing_level: float | None = None
    pullback_extreme: float | None = None


class SignalIn(BaseModel):
    """A signal GBot just delivered to this user in Telegram."""
    model_config = ConfigDict(extra="forbid")
    signal_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    asset: str = Field(min_length=3, max_length=32, pattern=r"^[A-Za-z0-9_#-]+$")
    direction: Literal["BUY", "SELL", "CALL", "PUT"]
    expiry_seconds: Literal[60] = 60
    setup: str = Field("", max_length=48)
    original_context: OriginalSignalContext | None = None
    asset_name: str = Field("", max_length=48)       # display name for trade alerts, e.g. "EUR/USD OTC"
    valid_until: datetime | None = None


class HandshakeStart(BaseModel):
    """The phone's own screen size (CSS px), so the site is rendered to fit it."""
    model_config = ConfigDict(extra="forbid")
    # Any size is accepted and clamped to a phone layout by the browser relay: a Telegram window that is
    # still half-open (small height) must not turn into an error page.
    width: int | None = Field(None, ge=0, le=10000)
    height: int | None = Field(None, ge=0, le=10000)
    full_view: bool = False     # the user will sign in on the broker page itself (styles and pictures load)
    force: bool = False         # sign in again even though a saved session still works


class ManualSession(BaseModel):
    """A Pocket Option SSID the user pasted in Telegram (deleted from the chat by GBot)."""
    model_config = ConfigDict(extra="forbid")
    kind: Literal["demo", "real"]
    ssid: SecretStr = Field(min_length=20, max_length=4096)


class RotationAck(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_id: str = Field(min_length=1, max_length=128, pattern=r"^tg:[0-9]+$")
    asset: str = Field(min_length=3, max_length=32, pattern=r"^[A-Za-z0-9_#-]+$")


class StopBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    drain: bool = True


class BrokerCredentials(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(min_length=3, max_length=254, pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
    password: SecretStr = Field(min_length=1, max_length=256)

    @field_validator("email", mode="before")
    @classmethod
    def trim_email(cls, value):
        return value.strip() if isinstance(value, str) else value


class InputEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["click", "value", "text", "key", "scroll"]
    x: int | None = Field(None, ge=0, le=4000)
    y: int | None = Field(None, ge=0, le=4000)
    text: str | None = Field(None, max_length=256)
    value: str | None = Field(None, max_length=256)   # "value": whole text of the focused field (may be "")
    key: str | None = Field(None, max_length=16)
    dy: int | None = Field(None, ge=-5000, le=5000)


def is_secure_request(request: Request, trust_proxy: bool) -> bool:
    """True for HTTPS, including TLS terminated by the configured local TLS proxy."""
    if request.url.scheme == "https":
        return True
    if trust_proxy:
        h = request.headers
        proto = h.get("x-forwarded-proto", "").split(",")[0].strip().lower()
        forwarded = h.get("forwarded", "").split(",")[0].lower().replace(" ", "")
        if proto == "https" or "proto=https" in forwarded or h.get("x-forwarded-ssl", "").lower() == "on" \
                or '"scheme":"https"' in h.get("cf-visitor", "").replace(" ", ""):
            return True
    return request.client is not None and request.client.host in {"127.0.0.1", "::1", "testclient"}


def _http(exc: Exception) -> HTTPException:
    if isinstance(exc, ReauthRequired):
        return HTTPException(409, {"error": "reauth_required", "kind": exc.kind, "reason": exc.reason,
                                   "action": "POST /auth/handshake"})
    if isinstance(exc, LiveDisabled):
        return HTTPException(403, {"error": "live_disabled", "message": str(exc)})
    if isinstance(exc, SettingsError):
        return HTTPException(422, {"error": "invalid_settings", "message": str(exc)})
    if isinstance(exc, (TradingHalted, CapacityError, ServiceUnavailable)):
        return HTTPException(503, {"error": type(exc).__name__, "message": str(exc)})
    raise exc


def create_app(rt: Runtime, auth: Callable[..., Principal] | None = None, *,
               before_start: Callable[[], Any] | None = None, after_stop: Callable[[], Any] | None = None,
               background: bool = True) -> FastAPI:
    auth = auth or jwt_principal(rt.cfg.jwt_secret, rt.cfg.jwt_audience)

    def full(p: Principal = Depends(auth)) -> Principal:
        if getattr(p, "scope", "full") != "full":
            raise HTTPException(403, "this token cannot be used here")
        return p

    def login(p: Principal = Depends(auth)) -> Principal:
        if getattr(p, "scope", "full") not in ("full", "login"):
            raise HTTPException(403, "this token cannot be used here")
        return p

    def signal_token(p: Principal = Depends(auth)) -> Principal:
        if getattr(p, "scope", "full") != "signal":
            raise HTTPException(403, "signal hand-offs need a signal token")
        return p

    def service_token(p: Principal = Depends(auth)) -> Principal:
        if getattr(p, "scope", "full") != "service" or p.user_id != SERVICE_SUBJECT:
            raise HTTPException(403, "service token required")
        return p

    handshake_limit = RateLimiter(*parse_rate(rt.cfg.handshake_rate, (6, 600)))
    credentials_limit = RateLimiter(*parse_rate(rt.cfg.credentials_rate, (5, 900)))

    def limited(limiter: RateLimiter, user_id: str) -> None:
        wait = limiter.hit(user_id)
        if wait:
            raise HTTPException(429, {"error": "rate_limited", "message": wait_text(wait),
                                      "retry_after": int(wait)}, headers={"Retry-After": str(int(wait))})

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        install_quiet_playwright_handler()
        if before_start:
            await before_start()
        if not background:
            try:
                yield
            finally:
                await rt.handshakes.shutdown()
                await rt.manager.shutdown()
                if after_stop:
                    await after_stop()
            return
        health_task = asyncio.create_task(rt.health.run_forever(
            600, rt.cfg.recheck_seconds, skip=rt.manager.is_running))
        await rt.manager.resume_all()
        try:
            yield
        finally:
            health_task.cancel()
            await rt.handshakes.shutdown()      # close login browsers before anything else
            await rt.manager.shutdown()
            if after_stop:
                await after_stop()

    app = FastAPI(title="Autotrade service", lifespan=lifespan, docs_url=None, redoc_url=None)
    @app.exception_handler(RequestValidationError)
    async def validation_error(_request, exc):
        # FastAPI's default errors include the rejected input, which may contain a password/token.
        return JSONResponse(status_code=422, content={"detail": [
            {"type": error["type"], "loc": list(error["loc"]), "msg": "Invalid input."}
            for error in exc.errors()
        ]})
    cors_origins = list(rt.cfg.cors_origins) + ["https://pocketoption.com"]
    app.add_middleware(CORSMiddleware, allow_origins=cors_origins, allow_credentials=False,
                       allow_origin_regex=r"https://([a-z0-9-]+\.)+pocketoption\.com|chrome-extension://[a-p]{32}",
                       allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
                       allow_headers=["Authorization", "Content-Type"])

    @app.middleware("http")
    async def lab_diagnostics(request: Request, call_next):
        if not request.url.path.startswith("/admin/lab/"):
            return await call_next(request)
        part = request.url.path.rsplit("/", 1)[-1]
        action = {"experiment": "save", "stats": "stats"}.get(part, part)
        with lab_scope(action, request.headers.get("X-Lab-Correlation-ID")) as cid:
            lab_event("LAB_API_REQUEST_STARTED", stage="backend")
            try:
                response = await call_next(request)
            except Exception as exc:
                code = lab_category(exc)
                lab_event("LAB_OPERATION_FAILED", stage="backend", exception_class=type(exc).__name__, error_category=code)
                response = JSONResponse(status_code=503 if code.startswith("database_") else 500, content={"detail": {"error": code, "message": "Laboratory service operation failed."}})
            lab_event("LAB_API_RESPONSE_RECEIVED", stage="backend", http_status=response.status_code)
            if response.status_code >= 400:
                lab_event("LAB_OPERATION_FAILED", stage="backend_response", http_status=response.status_code, error_category={401: "api_authentication", 403: "authorization", 404: "not_found"}.get(response.status_code, "operation_failure"))
            response.headers["X-Lab-Correlation-ID"] = cid
            return response

    @app.middleware("http")
    async def no_store(request: Request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        if request.url.path.startswith(("/login", "/auth/handshake")):
            response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        feed_st = rt.feed.status()
        is_ready = bool(feed_st.get("market_data_ready", False))
        active_count = rt.manager.active_count()
        execution_ready = is_ready and not rt.manager.halted and active_count > 0
        return {
            "ok": True,
            "api_status": "available",
            "market_data_ready": is_ready,
            "feed_healthy": feed_st.get("health_state") == "FEED_HEALTHY",
            "connection_health": feed_st.get("health_state", "UNKNOWN"),
            "feed": feed_st,
            "halted": rt.manager.halted,
            "active_workers": active_count,
            "execution_ready": execution_ready,
            "memory": container_memory(),
        }

    @app.get("/login", response_class=HTMLResponse)
    async def login_page() -> HTMLResponse:
        """Canonical Session Linker browser pairing interface for /login.
        Serves the authoritative PAIR_PAGE so that users navigating to /login#t=... get
        the exact same working Session Linker browser pairing experience as /pair."""
        nonce = secrets.token_urlsafe(16)
        html = PAIR_PAGE.read_text(encoding="utf-8").replace("{{NONCE}}", nonce)
        return HTMLResponse(html, headers={
            "Content-Security-Policy": (f"default-src 'none'; script-src 'nonce-{nonce}'; connect-src 'self'; "
                                        "style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"),
            "Referrer-Policy": "no-referrer",
        })

    # ---- trading -------------------------------------------------------------------------
    @app.post("/trading/start")
    async def start(p: Principal = Depends(full)):
        try:
            return await rt.manager.start(p.user_id)
        except Exception as exc:
            raise _http(exc) from None

    @app.post("/trading/stop")
    async def stop(body: StopBody | None = None, p: Principal = Depends(full)):
        return await rt.manager.stop(p.user_id, drain=(body.drain if body else True))

    @app.get("/trading/settings")
    async def get_settings(p: Principal = Depends(full)):
        return (await rt.repo.get_settings(p.user_id)).to_dict()

    @app.patch("/trading/settings")
    async def patch_settings(body: SettingsPatch, p: Principal = Depends(full)):
        patch = body.model_dump(exclude_unset=True, exclude={"confirm_live"})
        try:
            return (await rt.manager.update_settings(p.user_id, patch, confirm_live=body.confirm_live)).to_dict()
        except Exception as exc:
            raise _http(exc) from None

    @app.get("/trading/stats")
    async def stats(p: Principal = Depends(full)):
        return await rt.manager.stats(p.user_id)

    @app.post("/trading/signal")
    async def signal(body: SignalIn, p: Principal = Depends(signal_token)):
        """GBot hands each signal for an auto-trading user to their running bot (risk rules apply)."""
        direction = "CALL" if body.direction in ("BUY", "CALL") else "PUT"
        meta = {"asset_name": body.asset_name} if body.asset_name else {}
        if body.original_context is not None:
            meta["original_context"] = body.original_context.model_dump()
        decision = Decision(asset=body.asset, direction=direction, expiry_seconds=60,
                            reason=body.setup or "gbot_signal", signal_id=body.signal_id,
                            valid_until=body.valid_until, meta=meta)
        return await rt.manager.submit_signal(p.user_id, decision)

    @app.get("/trading/active")
    async def active(p: Principal = Depends(service_token)):
        """Who is auto-trading right now (running bots that place GBot signals)."""
        return {"users": rt.manager.active_users()}

    @app.get("/trading/rotations")
    async def rotations(p: Principal = Depends(service_token)):
        return {"users": rt.manager.rotations()}

    @app.post("/trading/rotations/ack")
    async def rotation_ack(body: RotationAck, p: Principal = Depends(service_token)):
        return {"accepted": rt.manager.acknowledge_rotation(body.user_id, body.asset)}

    @app.get("/trading/balance")
    async def balance(fresh: bool = True, p: Principal = Depends(full)):
        """Account balance for the selected mode; works while the bot is stopped (last value is saved)."""
        return await rt.manager.balance(p.user_id, fresh=fresh)

    # ---- session handshake ---------------------------------------------------------------
    @app.get("/auth/status")
    async def auth_status(p: Principal = Depends(full)):
        return await rt.vault.status(p.user_id)

    @app.post("/auth/handshake", status_code=201)
    async def handshake_start(body: HandshakeStart | None = None, p: Principal = Depends(login)):
        limited(handshake_limit, p.user_id)
        if not (body and body.force):
            # Reuse the saved session: every extra browser login from the server's IP risks a broker block.
            try:
                reused = await rt.manager.reusable_session(p.user_id)
            except Exception as exc:
                log.warning("saved-session check failed: %s", type(exc).__name__)
                reused = None
            if reused:
                return JSONResponse({"reused": True, "state": "done", **reused}, status_code=200)
        vp = (body.width, body.height) if body and body.width and body.height else None
        try:
            s = await rt.handshakes.start(p.user_id, vp, full_view=bool(body and body.full_view),
                                          replace=bool(body and body.force))
        except LoginCooldown as exc:
            raise HTTPException(429, {"error": "broker_cooldown", "message": exc.message,
                                      "retry_after": int(exc.wait) + 1},
                                headers={"Retry-After": str(int(exc.wait) + 1)}) from None
        except RuntimeError:
            raise HTTPException(503, {"error": "busy", "message": TOO_MANY_LOGINS}) from None
        except Exception as exc:     # never a blank 500 page
            log.warning("could not start the sign-in browser: %s", type(exc).__name__)
            raise HTTPException(503, {"error": "browser_unavailable",
                                      "message": "The secure sign-in browser could not start. Try again in a minute."}) from None
        return {"session_id": s.id, "state": s.state}

    def _get(session_id: str, p: Principal):
        try:
            return rt.handshakes.get(session_id, p.user_id)
        except KeyError:
            raise HTTPException(404, "unknown login session") from None

    @app.get("/auth/handshake/{session_id}")
    async def handshake_status(session_id: str, p: Principal = Depends(login)):
        s = _get(session_id, p)
        return {"session_id": s.id, "state": s.state, "error": s.error, "message": s.message, "kinds": s.kinds,
                "challenge": s.challenge, "hint": s.hint}

    @app.get("/auth/handshake/{session_id}/screen")
    async def handshake_screen(session_id: str, p: Principal = Depends(login)):
        if _get(session_id, p).state == "starting":
            return Response(status_code=204)      # browser still opening: the page keeps its loading panel
        try:
            return Response(await rt.handshakes.screenshot(session_id, p.user_id), media_type="image/jpeg")
        except Exception:       # not active, navigating or the browser just closed
            raise HTTPException(409, "login session is not active") from None

    @app.get("/auth/handshake/{session_id}/view")
    async def handshake_view(session_id: str, p: Principal = Depends(login)):
        """Phone viewport size + the focused input's position/type, so the page can place a native
        input over it. Password values are never returned."""
        if _get(session_id, p).state == "starting":
            return Response(status_code=204)
        try:
            return await rt.handshakes.view(session_id, p.user_id)
        except Exception:
            raise HTTPException(409, "login session is not active") from None

    @app.post("/auth/handshake/{session_id}/input", status_code=204)
    async def handshake_input(session_id: str, ev: InputEvent, p: Principal = Depends(login)):
        _get(session_id, p)
        if (ev.type == "click" and (ev.x is None or ev.y is None)) or (ev.type == "text" and not ev.text) \
                or (ev.type == "key" and not ev.key) or (ev.type == "value" and ev.value is None):
            raise HTTPException(422, "missing fields for this input type")
        try:
            await rt.handshakes.interact(session_id, p.user_id, ev.model_dump(exclude_none=True))
        except Exception:
            raise HTTPException(409, "login session is not active") from None
        return Response(status_code=204)

    @app.post("/auth/handshake/{session_id}/credentials", status_code=204)
    async def handshake_credentials(session_id: str, body: BrokerCredentials, request: Request,
                                    p: Principal = Depends(login)):
        _get(session_id, p)
        try:
            limited(credentials_limit, p.user_id)
        except HTTPException:
            body.password = SecretStr("")
            raise
        # TLS is mandatory outside local tests. Uvicorn accepts forwarded protocol only
        # from configured proxy IPs; raw forwarded headers are not trusted by default.
        if not is_secure_request(request, rt.cfg.trust_proxy):
            body.password = SecretStr("")
            raise HTTPException(400, {"error": "https_required", "message": "A secure HTTPS connection is required."})
        try:
            await rt.handshakes.submit_credentials(session_id, p.user_id, body.email, body.password.get_secret_value())
        except RuntimeError as exc:
            # Only our own fixed texts are shown; anything else could echo user input.
            text = str(exc) if str(exc) in SAFE_SUBMIT_MESSAGES else SUBMIT_FAILED
            raise HTTPException(409, {"error": "submit_failed", "message": text}) from None
        except Exception as exc:   # browser crashed/navigated: never a bare 500 page
            log.warning("credential submission failed: %s", type(exc).__name__)
            raise HTTPException(409, {"error": "submit_failed", "message": SUBMIT_FAILED}) from None
        finally:
            body.password = SecretStr("")
        return Response(status_code=204)

    @app.delete("/auth/handshake/{session_id}", status_code=204)
    async def handshake_cancel(session_id: str, p: Principal = Depends(login)):
        _get(session_id, p)
        await rt.handshakes.cancel(session_id, p.user_id)
        return Response(status_code=204)

    @app.get("/pair", response_class=HTMLResponse)
    async def pair_page() -> HTMLResponse:
        """Browser pairing page from the DM link: the user signs in to Pocket Option in their own browser,
        then pastes the session here; it is tied to the Telegram account in the pairing token."""
        nonce = secrets.token_urlsafe(16)
        html = PAIR_PAGE.read_text(encoding="utf-8").replace("{{NONCE}}", nonce)
        return HTMLResponse(html, headers={
            "Content-Security-Policy": (f"default-src 'none'; script-src 'nonce-{nonce}'; connect-src 'self'; "
                                        "style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"),
            "Referrer-Policy": "no-referrer"})

    @app.get("/extension.zip")
    async def download_extension() -> Response:
        """Download the G-Bot pairing browser extension as a zip file for Kiwi Browser / Chrome."""
        if not EXTENSION_DIR.is_dir():
            raise HTTPException(404, "Extension directory not found")
        public_url = os.getenv("AUTOTRADE_PUBLIC_URL", "").strip()
        custom_origin = None
        if public_url:
            from urllib.parse import urlparse
            p = urlparse(public_url)
            if p.scheme in ("http", "https") and p.netloc:
                host = p.netloc.split(":")[0].lower()
                if not (host.endswith(".trycloudflare.com") or host in ("localhost", "127.0.0.1")):
                    custom_origin = f"{p.scheme}://{p.netloc}/*"

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for file_path in sorted(EXTENSION_DIR.rglob("*")):
                if file_path.is_file() and not file_path.name.startswith("."):
                    arcname = file_path.relative_to(EXTENSION_DIR)
                    if arcname.name == "manifest.json" and custom_origin:
                        manifest_data = json.loads(file_path.read_text(encoding="utf-8"))
                        hp = manifest_data.setdefault("host_permissions", [])
                        if custom_origin not in hp:
                            hp.append(custom_origin)
                        cs = manifest_data.get("content_scripts", [])
                        if cs and "matches" in cs[0] and custom_origin not in cs[0]["matches"]:
                            cs[0]["matches"].append(custom_origin)
                        zf.writestr("manifest.json", json.dumps(manifest_data, indent=2))
                    else:
                        zf.write(file_path, arcname=str(arcname))
        buf.seek(0)
        return Response(
            content=buf.getvalue(),
            media_type="application/zip",
            headers={
                "Content-Disposition": 'attachment; filename="gbot-extension.zip"',
                "Cache-Control": "no-cache",
            },
        )

    def _resolve_pair_user(body_token: str | None, creds: HTTPAuthorizationCredentials | None) -> str:
        token = creds.credentials if creds else body_token
        if not token:
            raise HTTPException(401, "missing bearer token")
        try:
            claims = jwt.decode(
                token,
                rt.cfg.jwt_secret,
                algorithms=["HS256"],
                audience=rt.cfg.jwt_audience,
                options={"require": ["exp", "sub"], "verify_aud": rt.cfg.jwt_audience is not None},
            )
        except jwt.PyJWTError:
            raise HTTPException(401, "invalid or expired token") from None
        sub = str(claims["sub"])
        if not (0 < len(sub) <= 128):
            raise HTTPException(401, "invalid token")
        scope = str(claims.get("scope", "full"))
        if scope not in ("full", "login"):
            raise HTTPException(403, "this token cannot be used here")
        return sub

    @app.post("/api/pair/ping", status_code=204)
    async def pair_ping(
        body: PairSessionPayload | None = None,
        creds: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    ):
        try:
            tok = creds.credentials if creds else (body.token if body else None)
            if tok:
                user_id = _resolve_pair_user(tok, creds)
                await rt.repo.audit(user_id, "pairing_page_opened", {"path": "/pair"})
        except Exception:
            pass
        return Response(status_code=204)

    @app.post("/api/pair/extension-detected", status_code=204)
    async def pair_extension_detected(
        body: PairSessionPayload | None = None,
        creds: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    ):
        try:
            tok = creds.credentials if creds else (body.token if body else None)
            if tok:
                user_id = _resolve_pair_user(tok, creds)
                await rt.repo.audit(user_id, "extension_detected", {})
        except Exception:
            pass
        return Response(status_code=204)

    @app.post("/api/pair")
    @app.post("/auth/pair")
    async def pair_session(
        body: PairSessionPayload,
        creds: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    ):
        """Pairing endpoint for browser extension and /pair page (supports token in header or body)."""
        import re
        from ..auth.ssid import account_kind

        user_id = _resolve_pair_user(body.token, creds)
        limited(handshake_limit, user_id)
        raw = body.ssid.get_secret_value().strip()
        body.ssid = SecretStr("")
        m = re.search(r'42\["auth",\s*\{.*\}\]', raw, re.S)
        if m:
            raw = m.group(0).strip()
        detected = account_kind(raw)
        if detected is None:
            raise HTTPException(
                422,
                {
                    "error": "invalid_ssid",
                    "message": 'That is not a complete Pocket Option session line. Copy the full line starting with 42["auth",{...}].',
                },
            )
        target_kind = body.kind or detected
        if body.kind and detected != body.kind:
            raise HTTPException(
                422,
                {
                    "error": "kind_mismatch",
                    "message": f"That session is for a {detected.title()} account, but {body.kind.title()} was selected. Switch to {detected.title()} and try again.",
                },
            )
        from ..auth.ssid import parse_ssid
        body_dict = parse_ssid(raw) if raw else None
        if body_dict is not None and "uid" not in body_dict:
            body_dict["uid"] = 0
            raw = "42" + json.dumps(["auth", body_dict], separators=(",", ":"))
        broker_uid = str(body_dict.get("uid")) if body_dict and body_dict.get("uid") not in (None, 0, "0") else None
        from ..auth.ssid import DEMO_KIND, REAL_KIND, with_kind
        companion_kind = DEMO_KIND if target_kind == REAL_KIND else REAL_KIND
        companion_raw = with_kind(raw, companion_kind)

        await rt.vault.store(user_id, target_kind, raw, {"method": "pair", "derived": False})
        saved_kinds = [target_kind]

        # Automatically populate companion slot (e.g. Demo when Real is paired) ONLY if slot is completely empty
        existing_comp = await rt.repo.get_credential(user_id, companion_kind)
        if existing_comp is None and companion_raw:
            try:
                await rt.vault.store(user_id, companion_kind, companion_raw, {"method": "pair", "derived": True})
                saved_kinds.append(companion_kind)
            except Exception as comp_err:
                log.warning("could not store derived companion session %s: %s", companion_kind, comp_err)

        raw = ""
        await rt.repo.save_settings(user_id, await rt.repo.get_settings(user_id))
        await rt.repo.audit(user_id, "tokens_captured", {"kinds": sorted(saved_kinds), "method": "pair"})
        connected = None
        balance = None
        error_msg = None
        try:
            results = await rt.manager.connect_new_sessions(user_id, sorted(saved_kinds))
            target_info = results.get(target_kind) or {}
            balance = target_info.get("balance")
            error_msg = target_info.get("error")
            connected = error_msg is None and balance is not None
        except Exception as exc:
            log.warning("paired session connection check failed: %s", type(exc).__name__)
            connected = False
            error_msg = type(exc).__name__
        if connected:
            await rt.vault.mark_valid(user_id, target_kind)
            await rt.repo.audit(user_id, "session_verified", {"kind": target_kind, "balance": balance})
            if getattr(rt, "referrals", None) is not None:
                try:
                    await rt.referrals.qualify_and_reward_connection(
                        user_id, target_kind, balance=balance, broker_uid=broker_uid
                    )
                except Exception as ref_exc:
                    log.error("Referral connection qualification error: %s", ref_exc)
        else:
            if error_msg in ("session_expired", "session_unreadable"):
                await rt.vault.mark_expired(user_id, target_kind, error_msg)
            await rt.repo.audit(user_id, "session_verification_failed", {"kind": target_kind, "error": error_msg})
        # A derived companion session must not be treated as authenticated until the broker independently confirms it
        if companion_kind in saved_kinds:
            comp_info = results.get(companion_kind) or {}
            comp_balance = comp_info.get("balance")
            comp_err = comp_info.get("error")
            if comp_err is None and comp_balance is not None:
                await rt.vault.mark_valid(user_id, companion_kind)
                await rt.repo.audit(user_id, "session_verified", {"kind": companion_kind, "balance": comp_balance})
            else:
                await rt.vault.mark_expired(user_id, companion_kind, comp_err or "companion_unverified")
        return {"ok": True, "stored": target_kind, "connected": connected, "balance": balance, "error": error_msg}

    @app.post("/auth/manual-session")
    async def manual_session(body: ManualSession, p: Principal = Depends(full)):
        """Save a pasted SSID into the encrypted vault slot it belongs to (Demo and Real never mix)."""
        import re
        from ..auth.ssid import account_kind
        limited(handshake_limit, p.user_id)
        raw = body.ssid.get_secret_value().strip()
        body.ssid = SecretStr("")
        m = re.search(r'42\["auth",\s*\{.*\}\]', raw, re.S)
        if m:
            raw = m.group(0).strip()
        detected = account_kind(raw)
        if detected is None:
            raise HTTPException(422, {"error": "invalid_ssid",
                                      "message": "That is not a complete Pocket Option session line. Copy the full line starting with 42[\"auth\",{...}]."})
        if detected != body.kind:
            raise HTTPException(422, {"error": "kind_mismatch",
                                      "message": f"That session is for a {detected.title()} account, but {body.kind.title()} was selected. Switch to {detected.title()} and try again."})
        from ..auth.ssid import parse_ssid
        body_dict = parse_ssid(raw) if raw else None
        if body_dict is not None and "uid" not in body_dict:
            body_dict["uid"] = 0
            raw = "42" + json.dumps(["auth", body_dict], separators=(",", ":"))
        broker_uid = str(body_dict.get("uid")) if body_dict and body_dict.get("uid") not in (None, 0, "0") else None
        await rt.vault.store(p.user_id, body.kind, raw, {"method": "manual", "derived": False})
        raw = ""
        await rt.repo.save_settings(p.user_id, await rt.repo.get_settings(p.user_id))
        await rt.repo.audit(p.user_id, "tokens_captured", {"kinds": [body.kind], "method": "manual"})
        connected = None
        try:
            results = await rt.manager.connect_new_sessions(p.user_id, [body.kind])
            info = results.get(body.kind) or {}
            connected = info.get("error") is None and info.get("balance") is not None
        except Exception as exc:
            log.warning("manual session connection check failed: %s", type(exc).__name__)
            connected = False
        if connected and getattr(rt, "referrals", None) is not None:
            try:
                await rt.referrals.qualify_and_reward_connection(
                    p.user_id, body.kind, balance=info.get("balance"), broker_uid=broker_uid
                )
            except Exception as ref_exc:
                log.error("Referral manual connection qualification error: %s", ref_exc)
        return {"stored": body.kind, "connected": connected}

    @app.delete("/auth/sessions", status_code=204)
    async def disconnect(p: Principal = Depends(full)):
        """User-initiated revoke: stop the bot and erase stored tokens."""
        await rt.manager.stop(p.user_id, drain=False)
        await rt.vault.delete_all(p.user_id)
        await rt.manager.reset_to_demo(p.user_id, "tokens deleted")
        await rt.repo.audit(p.user_id, "tokens_deleted", {})
        return Response(status_code=204)

    # ---- operator kill switch ------------------------------------------------------------
    @app.post("/admin/reconcile")
    async def admin_reconcile(
        req: Request,
        p: Principal = Depends(full),
    ) -> dict[str, Any]:
        if not p.is_admin:
            raise HTTPException(403, "admin only")
        body = await req.json()
        user_id = str(body.get("user_id", "")).strip()
        sequence_id = body.get("sequence_id")
        if not user_id:
            raise HTTPException(status_code=400, detail="user_id is required")
        try:
            return await rt.manager.admin_reconcile_sequence(
                user_id, sequence_id=sequence_id, admin_uid=p.user_id
            )
        except AutotradeError as exc:
            status_code = 409 if exc.code == "broker_evidence_missing" else 400
            raise HTTPException(status_code=status_code, detail=exc.reason)

    @app.post("/admin/halt", status_code=204)
    async def halt(p: Principal = Depends(full)):
        if not p.is_admin:
            raise HTTPException(403, "admin only")
        rt.manager.halted = True
        await rt.repo.audit(p.user_id, "operator_halt", {})
        return Response(status_code=204)

    @app.post("/admin/resume", status_code=204)
    async def resume(p: Principal = Depends(full)):
        if not p.is_admin:
            raise HTTPException(403, "admin only")
        rt.manager.halted = False
        await rt.repo.audit(p.user_id, "operator_resume", {})
        return Response(status_code=204)

    # Strategy Laboratory endpoints --------------------------------------------------------
    @app.post("/admin/lab/experiment")
    async def save_lab_experiment(body: dict[str, Any], p: Principal = Depends(full)):
        if not p.is_admin:
            raise HTTPException(403, "admin only")
        lab_event("LAB_AUTHORIZATION_SUCCESS", stage="backend")
        from ..trading.experiment import ExperimentConfig
        try:
            exp = ExperimentConfig.from_dict(body)
        except Exception as exc:
            raise HTTPException(422, "Invalid experiment configuration.") from None
        await rt.repo.save_experiment(exp)
        return exp.to_snapshot()

    @app.get("/admin/lab/experiments")
    async def list_lab_experiments(p: Principal = Depends(full)):
        if not p.is_admin:
            raise HTTPException(403, "admin only")
        lab_event("LAB_AUTHORIZATION_SUCCESS", stage="backend")
        exps = await rt.repo.list_experiments()
        return [e.to_snapshot() for e in exps]

    @app.post("/admin/lab/experiment/{exp_id}/start")
    async def start_lab_experiment(exp_id: str, p: Principal = Depends(full)):
        if not p.is_admin:
            raise HTTPException(403, "admin only")
        lab_event("LAB_AUTHORIZATION_SUCCESS", stage="backend")
        exp = await rt.repo.get_experiment(exp_id)
        if not exp:
            raise HTTPException(404, f"Experiment {exp_id} not found")
        from dataclasses import replace
        now_mono = time.monotonic()
        updated = replace(exp, status="running", started_at=exp.started_at if exp.status == "paused" and exp.started_at is not None else now_mono, stopped_at=None)
        try:
            rt.manager.set_experiment(p.user_id, updated)
        except Exception as exc:
            raise HTTPException(400, "Experiment requires an active verified Demo account and valid state.") from None
        await rt.repo.save_experiment(updated)
        await rt.repo.audit(p.user_id, "lab_experiment_started", {"experiment_id": exp_id})
        return updated.to_snapshot()

    @app.post("/admin/lab/experiment/{exp_id}/pause")
    async def pause_lab_experiment(exp_id: str, p: Principal = Depends(full)):
        if not p.is_admin:
            raise HTTPException(403, "admin only")
        lab_event("LAB_AUTHORIZATION_SUCCESS", stage="backend")
        exp = await rt.repo.get_experiment(exp_id)
        if not exp:
            raise HTTPException(404, f"Experiment {exp_id} not found")
        from dataclasses import replace
        updated = replace(exp, status="paused")
        rt.manager.set_experiment(p.user_id, updated)
        await rt.repo.save_experiment(updated)
        await rt.repo.audit(p.user_id, "lab_experiment_paused", {"experiment_id": exp_id})
        return updated.to_snapshot()

    @app.post("/admin/lab/experiment/{exp_id}/stop")
    async def stop_lab_experiment(exp_id: str, p: Principal = Depends(full)):
        if not p.is_admin:
            raise HTTPException(403, "admin only")
        lab_event("LAB_AUTHORIZATION_SUCCESS", stage="backend")
        exp = await rt.repo.get_experiment(exp_id)
        if not exp:
            raise HTTPException(404, f"Experiment {exp_id} not found")
        from dataclasses import replace
        updated = replace(exp, status="stopped", stopped_at=time.monotonic())
        rt.manager.set_experiment(p.user_id, updated)
        await rt.repo.save_experiment(updated)
        await rt.repo.audit(p.user_id, "lab_experiment_stopped", {"experiment_id": exp_id})
        return updated.to_snapshot()

    @app.get("/admin/lab/stats")
    async def get_lab_stats(experiment_id: str | None = None, p: Principal = Depends(full)):
        if not p.is_admin:
            raise HTTPException(403, "admin only")
        lab_event("LAB_AUTHORIZATION_SUCCESS", stage="backend")
        from dataclasses import asdict
        data = await rt.manager.lab_stats(p.user_id, experiment_id=experiment_id)
        return {
            "actual": asdict(data["actual"]),
            "shadow": asdict(data["shadow"]),
            "experiment": data["experiment"],
        }

    @app.post("/admin/lab/stats/reset")
    async def reset_lab_stats(experiment_id: str | None = None, p: Principal = Depends(full)):
        if not p.is_admin:
            raise HTTPException(403, "admin only")
        lab_event("LAB_AUTHORIZATION_SUCCESS", stage="backend")
        ts = await rt.manager.reset_lab_stats(p.user_id, experiment_id=experiment_id)
        return {"ok": True, "stats_baseline_at": ts}

    # ---- payments & webhooks -------------------------------------------------------------
    @app.post("/payments/paystack/webhook")
    async def paystack_webhook(request: Request):
        payments = getattr(rt, "payments", None)
        if not payments:
            raise HTTPException(503, "payment service is not available")
        raw_body = await request.body()
        headers = dict(request.headers)
        from payments.provider import InvalidWebhookSignatureError, ProviderUnavailableError
        try:
            result = await payments.process_webhook(raw_body, headers)
            return JSONResponse(status_code=200, content=result)
        except InvalidWebhookSignatureError as exc:
            log.warning("Invalid Paystack webhook signature: %s", exc)
            raise HTTPException(400, "invalid signature") from None
        except ProviderUnavailableError as exc:
            raise HTTPException(503, str(exc)) from None
        except Exception as exc:
            log.error("Paystack webhook processing error: %s", exc)
            raise HTTPException(500, "webhook processing error") from None

    @app.get("/payments/paystack/callback", response_class=HTMLResponse)
    async def paystack_callback(reference: str | None = None, trxref: str | None = None) -> HTMLResponse:
        ref = (reference or trxref or "").strip()
        if not ref:
            return HTMLResponse("<h3>Invalid payment reference</h3>", status_code=400)

        status_text = "Processing"
        badge_color = "#f59e0b"
        icon = "⏳"
        detail = "Your payment is currently being verified. Once confirmed, tokens will be credited automatically."
        tokens = 0
        amount_str = ""

        payments = getattr(rt, "payments", None)
        if payments:
            try:
                tx = await payments.verify_and_sync_transaction(ref)
                if tx and tx.status == "successful":
                    status_text = "Payment Verified & Fulfilled"
                    badge_color = "#10b981"
                    icon = "✅"
                    tokens = tx.token_amount
                    amount_str = f"{tx.currency} {tx.amount:,.2f}"
                    detail = f"Successfully credited {tokens:,} tokens to your G-Bot account. You may now return to Telegram to trade."
                elif tx and tx.status in ("failed", "cancelled"):
                    status_text = "Payment Unsuccessful"
                    badge_color = "#ef4444"
                    icon = "❌"
                    detail = "The payment was not successful. Please try again or contact support."
            except Exception as exc:
                log.error("Payment callback verification error for %s: %s", ref, exc)

        html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>G-Bot · Payment Status</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif; background: #0f172a; color: #f8fafc; display: flex; justify-content: center; align-items: center; min-height: 100vh; margin: 0; padding: 1rem; }}
    .card {{ background: #1e293b; border-radius: 12px; padding: 2rem; max-width: 440px; width: 100%; box-shadow: 0 10px 25px -5px rgba(0,0,0,0.5); text-align: center; border: 1px solid #334155; }}
    .badge {{ display: inline-flex; align-items: center; gap: 0.5rem; background: {badge_color}22; color: {badge_color}; border: 1px solid {badge_color}; padding: 0.5rem 1rem; border-radius: 9999px; font-weight: 600; font-size: 0.95rem; margin-bottom: 1.5rem; }}
    h1 {{ font-size: 1.4rem; margin: 0 0 1rem; color: #fff; }}
    p {{ color: #94a3b8; line-height: 1.5; margin: 0 0 1.5rem; font-size: 0.95rem; }}
    .ref {{ font-family: monospace; background: #0f172a; padding: 0.5rem; border-radius: 6px; font-size: 0.85rem; color: #cbd5e1; word-break: break-all; margin-bottom: 1.5rem; }}
    .btn {{ display: inline-block; background: #3b82f6; color: #fff; text-decoration: none; padding: 0.75rem 1.5rem; border-radius: 8px; font-weight: 600; font-size: 0.95rem; transition: background 0.2s; }}
    .btn:hover {{ background: #2563eb; }}
  </style>
</head>
<body>
  <div class="card">
    <div class="badge">{icon} {status_text}</div>
    <h1>G-Bot Payment Verification</h1>
    <p>{detail}</p>
    <div class="ref">Reference: {ref}</div>
    <a href="https://t.me" class="btn">Return to Telegram</a>
  </div>
</body>
</html>"""
        return HTMLResponse(html)

    @app.post("/payments/checkout")
    async def create_checkout(body: CheckoutBody, p: Principal = Depends(full)):
        payments = getattr(rt, "payments", None)
        if not payments:
            raise HTTPException(503, "payment service is not available")
        from payments.provider import ProviderUnavailableError
        try:
            resp = await payments.initialize_checkout(
                p.user_id, body.package_id, email=body.email, callback_url=body.callback_url
            )
            return {"checkout_url": resp.checkout_url, "reference": resp.reference, "provider": resp.provider}
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        except ProviderUnavailableError as exc:
            raise HTTPException(503, str(exc)) from None

    @app.get("/payments/status/{reference}")
    async def payment_status(reference: str, p: Principal = Depends(full)):
        payments = getattr(rt, "payments", None)
        if not payments:
            raise HTTPException(503, "payment service is not available")
        return await payments.get_transaction_status(reference)

    @app.get("/payments/admin/transactions")
    async def admin_list_transactions(limit: int = 100, offset: int = 0, p: Principal = Depends(full)):
        if not p.is_admin:
            raise HTTPException(403, "admin only")
        payments = getattr(rt, "payments", None)
        if not payments:
            return {"transactions": []}
        txs = await payments.repo.list_all_transactions(limit=limit, offset=offset)
        return {"transactions": [t.to_dict() for t in txs]}

    return app
