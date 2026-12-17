"""Async Pocket Option adapter built on BinaryOptionsToolsV2."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from typing import Any, TypeVar

from BinaryOptionsToolsV2.config import Config as LibraryConfig
from BinaryOptionsToolsV2.pocketoption import PocketOptionAsync
from broker.sdk_async import open_pocket_option

from config import (
    CONNECTION_MONITOR_INTERVAL_SECONDS,
    INITIAL_CONNECT_TIMEOUT_SECONDS,
    PAYOUTS_TIMEOUT_SECONDS,
    POCKET_OPTION_TIME_OFFSET_SECONDS,
    RECONNECT_BASE_DELAY_SECONDS,
    RECONNECT_CALL_TIMEOUT_SECONDS,
    RECONNECT_MAX_ATTEMPTS,
    RECONNECT_MAX_DELAY_SECONDS,
)

logger = logging.getLogger("g_bots.broker.pocket_option")

T = TypeVar("T")
BrokerCall = Callable[[PocketOptionAsync], Awaitable[T]]


class ConnectionHealthState:
    API_AVAILABLE = "API_AVAILABLE"
    SESSION_MISSING = "SESSION_MISSING"
    SESSION_CONFIGURED = "SESSION_CONFIGURED"
    SESSION_INVALID = "SESSION_INVALID"
    AUTHENTICATION_FAILED = "AUTHENTICATION_FAILED"
    BROKER_CONNECTING = "BROKER_CONNECTING"
    BROKER_CONNECTED = "BROKER_CONNECTED"
    FEED_SUBSCRIPTION_FAILED = "FEED_SUBSCRIPTION_FAILED"
    FEED_CONNECTED_NO_TICKS = "FEED_CONNECTED_NO_TICKS"
    FEED_HEALTHY = "FEED_HEALTHY"
    PAYOUT_UNAVAILABLE = "PAYOUT_UNAVAILABLE"
    PAYOUT_READY = "PAYOUT_READY"


import re

_SENSITIVE_PATTERNS = [
    re.compile(r'42\["auth",\s*\{[^]]+\}\]', re.IGNORECASE),
    re.compile(r'("session"\s*:\s*")[^"]+(")', re.IGNORECASE),
    re.compile(r'("sessionToken"\s*:\s*")[^"]+(")', re.IGNORECASE),
    re.compile(r'("token"\s*:\s*")[^"]+(")', re.IGNORECASE),
    re.compile(r'(session=)[^;&\s]+', re.IGNORECASE),
]

def sanitize_log_message(text: str) -> str:
    """Sanitize text to remove sensitive session tokens, auth frames and cookies."""
    if not text:
        return ""
    result = str(text)
    for pattern in _SENSITIVE_PATTERNS:
        if '"session"' in pattern.pattern or '"sessionToken"' in pattern.pattern or '"token"' in pattern.pattern:
            result = pattern.sub(r'\g<1>[REDACTED_SESSION]\g<2>', result)
        elif 'session=' in pattern.pattern:
            result = pattern.sub(r'\g<1>[REDACTED_SESSION]', result)
        else:
            result = pattern.sub('[REDACTED_AUTH_FRAME]', result)
    return result


class PocketOptionBrokerError(RuntimeError):
    """Base error for Pocket Option operations."""

    def __init__(self, message: str, cause: BaseException | None = None) -> None:
        safe_msg = sanitize_log_message(message)
        super().__init__(safe_msg)
        self.cause = cause
        if cause is not None:
            self.__cause__ = cause


class PocketOptionAuthenticationError(PocketOptionBrokerError):
    """Raised when the active market-data session is invalid or expired."""


class PocketOptionConnectionError(PocketOptionBrokerError):
    """Raised when Pocket Option cannot be reached after retrying."""


class PocketOptionOperationError(PocketOptionBrokerError):
    """Raised when a broker operation fails while the connection is healthy."""



# Backward compatibility aliases for common misspellings
PocketOptionAuthenticationErro = PocketOptionAuthenticationError
PocketOptionConnectionErro = PocketOptionConnectionError

class CandleHistoryUnavailable(PocketOptionBrokerError):
    """Raised when optional historical candle seeding is unavailable."""


async def _read_all_payouts(client: PocketOptionAsync) -> Any:
    """Read every live payout; handles BinaryOptionsToolsV2 payouts() and mock payout()."""
    read_all = getattr(client, "payouts", None)
    if callable(read_all):
        try:
            res = await read_all(timeout=PAYOUTS_TIMEOUT_SECONDS)
            if isinstance(res, dict):
                return res
        except TypeError:
            res = await read_all()
            if isinstance(res, dict):
                return res
        except Exception:
            pass
    p_fn = getattr(client, "payout", None)
    if callable(p_fn):
        try:
            res = await p_fn()
            if isinstance(res, dict):
                return res
        except TypeError:
            pass
    active = getattr(client, "active_assets", None)
    if callable(active):
        rows = await active()
        if isinstance(rows, list):
            return {
                row["symbol"]: row["payout"]
                for row in rows
                if isinstance(row, dict) and "symbol" in row and "payout" in row
            }
    return {}


class PocketOptionBroker:
    """Small async adapter for the documented BinaryOptionsToolsV2 API."""

    def __init__(self, ssid: str | None = None) -> None:
        import os
        self.secret_name = "PO_SSID" if os.getenv("PO_SSID", "").strip() else "AUTOTRADE_FEED_SSID"
        self._ssid = (ssid or "").strip()
        self._client: PocketOptionAsync | None = None
        self._closed = False
        self._disconnected = False
        self._connection_generation = 0
        self._reconnect_lock = asyncio.Lock()
        self._connect_lock = asyncio.Lock()
        self._health_state = (
            ConnectionHealthState.BROKER_CONNECTING if self._ssid
            else ConnectionHealthState.SESSION_MISSING
        )
        self._last_auth_error: str | None = None

    @property
    def health_state(self) -> str:
        return self._health_state

    @property
    def is_connected(self) -> bool:
        if self._client is None:
            return False
        try:
            return bool(self._client.is_connected())
        except Exception:
            return False

    async def connect(self) -> None:
        """Create a read-only client and wait until market assets are available."""
        if self._closed:
            raise PocketOptionBrokerError("This broker client has already been closed.")

        if not self._ssid:
            self._health_state = ConnectionHealthState.SESSION_MISSING
            raise PocketOptionAuthenticationError(f"Missing {self.secret_name} session configuration.")

        # Upfront SSID format check: malformed sessions must fail immediately
        if not (self._ssid.startswith('42["auth",') or self._ssid.startswith("42")):
            self._health_state = ConnectionHealthState.SESSION_INVALID
            raise PocketOptionAuthenticationError(
                f"{self.secret_name} has an invalid SSID format. Expected auth frame beginning with 42."
            )

        async with self._connect_lock:
            if self._closed:
                raise PocketOptionBrokerError("This broker client has already been closed.")

            if self._client is not None:
                if self.is_connected:
                    is_resp = True
                    if callable(getattr(self._client, "is_responsive", None)):
                        try:
                            is_resp = bool(self._client.is_responsive(max_silence=30.0))
                        except Exception:
                            is_resp = True
                    if is_resp:
                        return
                await self._mark_disconnected("connection was unavailable during connect")
                await self._reconnect_with_backoff()
                return

            self._health_state = ConnectionHealthState.BROKER_CONNECTING
            library_config = LibraryConfig(
                terminal_logging=False,
                connection_initialization_timeout_secs=int(
                    INITIAL_CONNECT_TIMEOUT_SECONDS
                ),
                timeout_secs=int(RECONNECT_CALL_TIMEOUT_SECONDS),
            )
            try:
                client = await open_pocket_option(self._ssid, config=library_config, timeout=INITIAL_CONNECT_TIMEOUT_SECONDS)
            except ValueError as exc:
                self._health_state = ConnectionHealthState.SESSION_INVALID
                raise PocketOptionAuthenticationError(
                    f"{self.secret_name} has an invalid SSID format ({exc})."
                ) from exc
            except (TimeoutError, asyncio.TimeoutError, ConnectionError, OSError) as exc:
                self._health_state = ConnectionHealthState.BROKER_CONNECTING
                raise PocketOptionConnectionError(
                    f"Pocket Option connection timed out or failed during network handshake ({type(exc).__name__})."
                ) from exc
            except Exception as exc:
                self._health_state = ConnectionHealthState.BROKER_CONNECTING
                raise PocketOptionConnectionError(
                    f"Pocket Option could not initialize client connection ({type(exc).__name__})."
                ) from exc

            self._client = client

            # Wait for explicit session confirmation or rejection from broker
            deadline = asyncio.get_running_loop().time() + float(INITIAL_CONNECT_TIMEOUT_SECONDS)
            confirmed = False
            while asyncio.get_running_loop().time() < deadline:
                raw_client = getattr(client, "client", None)
                if raw_client is not None and raw_client.auth_error():
                    self._health_state = ConnectionHealthState.AUTHENTICATION_FAILED
                    self._last_auth_error = "broker rejected the session"
                    await self._shutdown_client()
                    raise PocketOptionAuthenticationError(
                        f"Pocket Option rejected {self.secret_name}. The session is invalid or expired."
                    )
                if client.is_ssid_valid():
                    confirmed = True
                    break
                await asyncio.sleep(0.1)

            raw_client = getattr(client, "client", None)
            if raw_client is not None and raw_client.auth_error():
                self._health_state = ConnectionHealthState.AUTHENTICATION_FAILED
                self._last_auth_error = "broker rejected the session"
                await self._shutdown_client()
                raise PocketOptionAuthenticationError(
                    f"Pocket Option rejected {self.secret_name}. The session is invalid or expired."
                )

            if not confirmed:
                self._health_state = ConnectionHealthState.BROKER_CONNECTING
                await self._shutdown_client()
                raise PocketOptionConnectionError(
                    f"Pocket Option session confirmation timed out for {self.secret_name}."
                )

            # Session confirmed; now load market assets with bounded timeout
            try:
                await asyncio.wait_for(
                    client.wait_for_assets(timeout=INITIAL_CONNECT_TIMEOUT_SECONDS),
                    timeout=INITIAL_CONNECT_TIMEOUT_SECONDS + 2.0,
                )
                raw_client = getattr(client, "client", None)
                if raw_client is not None and raw_client.auth_error():
                    self._health_state = ConnectionHealthState.AUTHENTICATION_FAILED
                    self._last_auth_error = "broker rejected the session"
                    await self._shutdown_client()
                    raise PocketOptionAuthenticationError(
                        f"Pocket Option rejected {self.secret_name}. The session is invalid or expired."
                    )
                if not client.is_connected():
                    self._health_state = ConnectionHealthState.BROKER_CONNECTING
                    await self._shutdown_client()
                    raise PocketOptionConnectionError("Pocket Option did not report a live connection.")

                if callable(getattr(client, "is_responsive", None)):
                    try:
                        if not client.is_responsive(max_silence=30.0):
                            self._health_state = ConnectionHealthState.BROKER_CONNECTING
                            await self._shutdown_client()
                            raise PocketOptionConnectionError("Pocket Option connection became unresponsive after loading assets.")
                    except Exception as resp_exc:
                        if isinstance(resp_exc, PocketOptionConnectionError):
                            raise
            except asyncio.CancelledError:
                await self._shutdown_client()
                raise
            except PocketOptionAuthenticationError:
                await self._shutdown_client()
                raise
            except PocketOptionConnectionError:
                await self._shutdown_client()
                raise
            except (TimeoutError, asyncio.TimeoutError, ConnectionError, OSError) as exc:
                self._health_state = ConnectionHealthState.BROKER_CONNECTING
                await self._shutdown_client()
                raise PocketOptionConnectionError(
                    f"Pocket Option connection timed out while waiting for market assets ({type(exc).__name__})."
                ) from exc
            except Exception as exc:
                raw_client = getattr(client, "client", None)
                if raw_client is not None and raw_client.auth_error():
                    self._health_state = ConnectionHealthState.AUTHENTICATION_FAILED
                    self._last_auth_error = "broker rejected the session"
                    await self._shutdown_client()
                    raise PocketOptionAuthenticationError(
                        f"Pocket Option rejected {self.secret_name} ({type(exc).__name__})."
                    ) from exc
                self._health_state = ConnectionHealthState.FEED_SUBSCRIPTION_FAILED
                await self._shutdown_client()
                raise PocketOptionConnectionError(
                    f"Pocket Option could not finish loading assets ({type(exc).__name__})."
                ) from exc

            self._disconnected = False
            self._health_state = ConnectionHealthState.BROKER_CONNECTED
            logger.info("Connected to Pocket Option market data.")

    def _require_client(self) -> PocketOptionAsync:
        if self._client is None:
            raise PocketOptionBrokerError("Call connect() before using the broker.")
        return self._client

    @property
    def is_demo_account(self) -> bool:
        """Return the provider's account-type flag for information only."""
        client = self._require_client()
        try:
            return bool(client.is_demo())
        except Exception:
            from config import account_type
            return account_type(self._ssid) == "DEMO" 

    async def _mark_disconnected(
        self, reason: str, error: BaseException | None = None
    ) -> None:
        if self._disconnected:
            return
        suffix = f" ({type(error).__name__})" if error is not None else ""
        logger.warning("Pocket Option disconnected: %s%s.", reason, suffix)
        self._disconnected = True

    async def _reconnect_with_backoff(self) -> None:
        client = self._require_client()
        if self._closed:
            raise PocketOptionConnectionError("Broker is shutting down.")

        async with self._reconnect_lock:
            if self.is_connected:
                if self._disconnected:
                    self._disconnected = False
                    self._connection_generation += 1
                    logger.info("Pocket Option connection restored.")
                return

            for attempt in range(1, RECONNECT_MAX_ATTEMPTS + 1):
                delay = min(
                    RECONNECT_BASE_DELAY_SECONDS * (2 ** (attempt - 1)),
                    RECONNECT_MAX_DELAY_SECONDS,
                )
                logger.info(
                    "Pocket Option reconnect attempt %d/%d in %.1f seconds.",
                    attempt,
                    RECONNECT_MAX_ATTEMPTS,
                    delay,
                )
                await asyncio.sleep(delay)

                try:
                    await asyncio.wait_for(
                        client.reconnect(),
                        timeout=RECONNECT_CALL_TIMEOUT_SECONDS,
                    )
                    await asyncio.wait_for(
                        client.wait_for_assets(timeout=RECONNECT_CALL_TIMEOUT_SECONDS),
                        timeout=RECONNECT_CALL_TIMEOUT_SECONDS + 1,
                    )
                    if not self.is_connected:
                        raise TimeoutError("Connection is not ready.")
                except asyncio.CancelledError:
                    raise
                except PocketOptionAuthenticationError:
                    raise
                except Exception as exc:
                    logger.warning(
                        "Pocket Option reconnect attempt %d failed (%s).",
                        attempt,
                        type(exc).__name__,
                    )
                    continue

                self._disconnected = False
                self._connection_generation += 1
                logger.info("Reconnected to Pocket Option.")
                return

        raise PocketOptionConnectionError(
            "Could not reconnect to Pocket Option after several attempts. "
            f"{self.secret_name} may be expired or invalid; refresh the full "
            "Pocket Option session and check the network."
        )

    async def _request(self, operation: str, call: BrokerCall[T]) -> T:
        client = self._require_client()
        for attempt in range(2):
            if not self.is_connected:
                await self._mark_disconnected(f"connection lost before {operation}")
                await self._reconnect_with_backoff()

            try:
                return await call(client)
            except asyncio.CancelledError:
                raise
            except (ValueError, TypeError) as exc:
                raise PocketOptionOperationError(
                    f"Pocket Option could not {operation} ({type(exc).__name__}). "
                    f"If this is an authentication failure, refresh "
                    f"{self.secret_name}; "
                    "otherwise verify the request and Pocket Option service."
                ) from None
            except Exception as exc:
                if self.is_connected and not isinstance(
                    exc, (ConnectionError, TimeoutError, OSError)
                ):
                    raise PocketOptionOperationError(
                        f"Pocket Option could not {operation} "
                        f"({type(exc).__name__}). If this is an authentication "
                        f"failure, refresh {self.secret_name}; otherwise verify the "
                        "request and Pocket Option service."
                    ) from None

                await self._mark_disconnected(f"connection lost during {operation}", exc)
                await self._reconnect_with_backoff()

                if attempt == 1:
                    break

        raise PocketOptionConnectionError(
            f"Pocket Option could not {operation} after reconnecting."
        )

    async def payouts(self) -> dict[str, float]:
        try:
            raw_payouts = await asyncio.wait_for(
                self._request("read payouts", _read_all_payouts),
                timeout=PAYOUTS_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            raise PocketOptionOperationError(
                "Pocket Option did not return payouts before the request timed out."
            ) from None
        if not isinstance(raw_payouts, dict):
            raise PocketOptionOperationError(
                "Pocket Option returned payouts in an unexpected format."
            )

        parsed: dict[str, float] = {}
        for pair, payout in raw_payouts.items():
            if isinstance(pair, str) and isinstance(payout, (int, float)):
                parsed[pair] = float(payout)
        return parsed

    async def payout(self, symbol: str) -> float | None:
        """Read one symbol's payout from the live feed now; None when unknown."""
        async def _read_one(client: PocketOptionAsync) -> Any:
            fn = getattr(client, "payout", None)
            if callable(fn):
                try:
                    res = await fn(symbol, timeout=5.0)
                    if isinstance(res, (int, float)) and not isinstance(res, bool):
                        return float(res)
                    if isinstance(res, dict) and symbol in res:
                        return float(res[symbol])
                except TypeError:
                    try:
                        res = await fn(symbol)
                        if isinstance(res, (int, float)) and not isinstance(res, bool):
                            return float(res)
                        if isinstance(res, dict) and symbol in res:
                            return float(res[symbol])
                    except TypeError:
                        pass
            payouts_fn = getattr(client, "payouts", None)
            if callable(payouts_fn):
                try:
                    all_p = await payouts_fn([symbol], timeout=5.0)
                except TypeError:
                    all_p = await payouts_fn([symbol])
                if isinstance(all_p, dict) and symbol in all_p:
                    return float(all_p[symbol])
            return None

        try:
            val = await asyncio.wait_for(
                self._request(f"read payout for {symbol}", _read_one),
                timeout=5.0,
            )
            if val is not None and isinstance(val, (int, float)) and not isinstance(val, bool) and 0 < float(val) <= 100:
                return float(val)
        except Exception as exc:
            logger.debug("Single-symbol payout read failed for %s (%s); trying catalog.", symbol, type(exc).__name__)

        try:
            payouts = await self.payouts()
            value = payouts.get(symbol)
            if value is not None and isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < float(value) <= 100:
                return float(value)
        except Exception as exc:
            logger.warning("Payout read failed for %s (%s).", symbol, type(exc).__name__)
        return None

    async def active_assets(self) -> list[dict[str, Any]]:
        """Read provider asset names and open flags without printing metadata."""
        try:
            rows = await asyncio.wait_for(
                self._request("read asset metadata", lambda client: client.active_assets()),
                timeout=PAYOUTS_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            raise PocketOptionOperationError(
                "Pocket Option did not return asset metadata before the request timed out."
            ) from None
        if not isinstance(rows, list):
            raise PocketOptionOperationError(
                "Pocket Option returned asset metadata in an unexpected format."
            )
        return [row for row in rows if isinstance(row, dict)]

    async def candle_history(
        self, pair: str, period_seconds: int, lookback_seconds: int
    ) -> list[dict[str, Any]]:
        """Closed history up to now, with timestamps converted to true UTC.

        Pocket Option's history API works in server time (UTC+2). Asking with a
        UTC "now" returns candles that end two hours ago, so the request uses
        server time and every returned timestamp is shifted back to UTC.
        """
        offset = POCKET_OPTION_TIME_OFFSET_SECONDS
        server_now = int(time.time()) + offset

        async def read(client: PocketOptionAsync) -> Any:
            advanced = getattr(client, "get_candles_advanced", None)
            if callable(advanced):
                return await advanced(pair, period_seconds, lookback_seconds, server_now)
            return await client.compile_candles(pair, period_seconds, lookback_seconds)

        try:
            history = await self._request("fetch candle history", read)
        except (PocketOptionAuthenticationError, PocketOptionConnectionError):
            raise
        except PocketOptionOperationError as exc:
            raise CandleHistoryUnavailable(
                f"Historical candle seed is unavailable for {pair} "
                f"({type(exc).__name__}). Live candles will start without a seed."
            ) from None

        if not isinstance(history, list):
            raise CandleHistoryUnavailable(
                f"Historical candle seed for {pair} had an unexpected format."
            )
        converted: list[dict[str, Any]] = []
        for row in history:
            if not isinstance(row, dict):
                continue
            raw = row.get("timestamp", row.get("time"))
            try:
                stamp = int(float(raw))
            except (TypeError, ValueError, OverflowError):
                continue
            if stamp > 10_000_000_000:
                stamp //= 1000
            converted.append({**row, "timestamp": stamp - offset, "time": stamp - offset})
        return converted

    async def subscribe_ticks(self, pair: str) -> AsyncGenerator[dict[str, Any], None]:
        """Yield raw price updates from BinaryOptionsToolsV2.subscribe_symbol()."""
        while not self._closed:
            client = self._require_client()
            if not self.is_connected:
                await self._mark_disconnected(
                    f"connection lost before subscribing to {pair}"
                )
                await self._reconnect_with_backoff()

            subscription: Any | None = None
            next_tick: asyncio.Task[Any] | None = None
            reconnect_needed = False
            try:
                generation = self._connection_generation
                subscription = await asyncio.wait_for(
                    client.subscribe_symbol(pair),
                    timeout=RECONNECT_CALL_TIMEOUT_SECONDS,
                )
                iterator = subscription.__aiter__()
                while not self._closed:
                    if self._connection_generation != generation:
                        reconnect_needed = True
                        break
                    if not self.is_connected:
                        await self._mark_disconnected(
                            f"connection lost while streaming {pair}"
                        )
                        await self._reconnect_with_backoff()
                        reconnect_needed = True
                        break

                    if next_tick is None:
                        next_tick = asyncio.create_task(iterator.__anext__())

                    done, _pending = await asyncio.wait(
                        {next_tick},
                        timeout=CONNECTION_MONITOR_INTERVAL_SECONDS,
                    )
                    if not done:
                        continue

                    try:
                        tick = next_tick.result()
                    except StopAsyncIteration:
                        next_tick = None
                        await self._mark_disconnected(
                            f"tick stream ended for {pair}"
                        )
                        reconnect_needed = True
                        break
                    next_tick = None

                    if not isinstance(tick, dict):
                        raise PocketOptionOperationError(
                            f"Pocket Option returned a non-object tick for {pair}."
                        )
                    yield tick

                if not self._closed and not reconnect_needed:
                    reconnect_needed = True
            except asyncio.CancelledError:
                raise
            except PocketOptionAuthenticationError:
                raise
            except PocketOptionConnectionError:
                raise
            except PocketOptionOperationError:
                raise
            except ValueError as exc:
                raise PocketOptionOperationError(
                    f"Pocket Option rejected the tick subscription for {pair} "
                    f"({type(exc).__name__})."
                ) from None
            except Exception as exc:
                await self._mark_disconnected(
                    f"tick stream failed for {pair}", exc
                )
                reconnect_needed = True
            finally:
                if next_tick is not None and not next_tick.done():
                    next_tick.cancel()
                    await asyncio.gather(next_tick, return_exceptions=True)
                if subscription is not None and not self._closed:
                    try:
                        await asyncio.wait_for(
                            client.unsubscribe(pair),
                            timeout=RECONNECT_CALL_TIMEOUT_SECONDS,
                        )
                    except Exception as exc:
                        logger.warning(
                            "Could not clean up the %s tick subscription (%s).",
                            pair,
                            type(exc).__name__,
                        )
            if reconnect_needed and not self._closed:
                await self._reconnect_with_backoff()

    async def monitor_connection(self, stop_event: asyncio.Event) -> None:
        """Poll connection state so reconnects performed by the library are logged."""
        while not stop_event.is_set() and not self._closed:
            if self._client is not None and not self.is_connected:
                await self._mark_disconnected("connection monitor detected a drop")
                await self._reconnect_with_backoff()

            try:
                await asyncio.wait_for(
                    stop_event.wait(),
                    timeout=CONNECTION_MONITOR_INTERVAL_SECONDS,
                )
            except TimeoutError:
                pass

    async def rebuild_connection(self) -> None:
        """Tear down and recreate a stalled market-data client."""
        self._closed = False
        await asyncio.wait_for(
            self._shutdown_client(),
            timeout=RECONNECT_CALL_TIMEOUT_SECONDS,
        )
        self._disconnected = False
        self._connection_generation += 1
        await asyncio.wait_for(
            self.connect(),
            timeout=RECONNECT_CALL_TIMEOUT_SECONDS,
        )

    async def _shutdown_client(self) -> None:
        if self._client is None:
            return
        client = self._client
        self._client = None
        try:
            await client.shutdown()
        except Exception as exc:
            logger.warning(
                "Pocket Option client shutdown failed (%s).", type(exc).__name__
            )

    async def close(self) -> None:
        self._closed = True
        if self._client is not None:
            logger.info("Closing Pocket Option client.")
            await self._shutdown_client()
