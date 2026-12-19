"""Broker abstraction. Workers and the feed only talk to ``BrokerClient`` so they can be tested
offline; ``PocketOptionBroker`` is the BinaryOptionsTools-v2 adapter."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import AsyncIterator, Protocol

from ..errors import BrokerError, Disconnected, RateLimited, SessionExpired
from ..logging_utils import redact

log = logging.getLogger("autotrade.broker")


@dataclass(frozen=True)
class TradeOutcome:
    result: str            # win | loss | draw | unknown
    profit: float | None


class BrokerClient(Protocol):
    async def connect(self) -> None: ...
    async def close(self) -> None: ...
    async def is_demo(self) -> bool: ...
    async def is_alive(self) -> bool: ...
    async def payout(self, asset: str) -> int | None: ...
    # Optional: async def payouts(self, assets: list[str]) -> dict[str, int]  (one round trip for many assets)
    async def balance(self) -> float | None: ...
    async def place(self, asset: str, direction: str, amount: float, expiry_seconds: int) -> str: ...
    async def outcome(self, trade_id: str, timeout: float) -> TradeOutcome: ...
    def ticks(self, symbol: str) -> AsyncIterator[float | dict]: ...


_EXPIRED = ("ssid", "session", "unauthor", "auth", "not authenticated", "forbidden", "invalid token")
_RATE = ("rate limit", "too many", "429", "throttl")
_DISCONNECT = ("connection", "websocket", "closed", "channel", "timed out", "timeout", "reset", "broken pipe", "eof")


def map_exception(exc: BaseException) -> Exception:
    """Translate library errors into typed errors. Matching is by message because the library
    raises generic types; verify against real failures before relying on a new branch."""
    if isinstance(exc, (SessionExpired, RateLimited, Disconnected, BrokerError)):
        return exc
    text = redact(f"{type(exc).__name__}: {exc}").lower()
    name = type(exc).__name__
    if any(k in text for k in _RATE):
        return RateLimited(redact(str(exc))[:200])
    if name in {"NotAllowedError", "InvalidParameterError", "TradeNotFoundError"}:
        return BrokerError(redact(str(exc))[:200])
    if any(k in text for k in _EXPIRED) and not any(k in text for k in ("timeout", "timed out")):
        return SessionExpired(redact(str(exc))[:200])
    if isinstance(exc, (TimeoutError, ConnectionError, OSError, asyncio.TimeoutError)) or any(k in text for k in _DISCONNECT):
        return Disconnected(redact(str(exc))[:200])
    return BrokerError(redact(f"{name}: {exc}")[:200])


async def account_is_demo(broker: "BrokerClient", ssid: str) -> bool:
    """Account type of a connected session. The session's own isDemo flag is authoritative: Pocket Option
    picks the account from that flag, and the vault guarantees it matches its Demo/Real slot. The library's
    ``is_demo()`` is only a cross-check (it can lag or misreport Real sessions right after connecting), so a
    valid Real token (isDemo=0) never fails with a mode mismatch."""
    from ..auth.ssid import DEMO_KIND, account_kind

    flag = account_kind(ssid)
    try:
        reported: bool | None = bool(await broker.is_demo())
    except Exception:
        reported = None
    if flag is None:
        if reported is None:
            raise BrokerError("account type is unavailable")
        return reported
    if reported is not None and reported != (flag == DEMO_KIND):
        log.warning("broker library reported a different account type than the session flag; using the session flag")
    return flag == DEMO_KIND


class PocketOptionBroker:
    def __init__(self, ssid: str, *, connect_timeout: float = 30.0):
        self._ssid = ssid
        self._timeout = connect_timeout
        self._api = None

    async def connect(self) -> None:
        from broker.sdk_async import open_pocket_option

        if self._api is not None:
            return
        try:
            async with asyncio.timeout(self._timeout):
                self._api = await open_pocket_option(self._ssid, timeout=self._timeout)
                while True:
                    if self._api.is_ssid_valid():
                        return
                    client = getattr(self._api, "client", None)
                    if client is not None and client.auth_error():
                        raise SessionExpired("broker rejected the session")
                    await asyncio.sleep(0.25)
        except asyncio.CancelledError:
            await self.close()
            raise
        except ValueError:
            await self.close()
            raise SessionExpired("ssid is malformed") from None
        except Exception as exc:
            await self.close()
            raise map_exception(exc) from None

    async def close(self) -> None:
        api, self._api = self._api, None
        if api is not None:
            try:
                await asyncio.wait_for(api.shutdown(), timeout=5)
            except Exception:
                log.debug("shutdown failed", exc_info=False)

    def _need(self):
        if self._api is None:
            raise Disconnected("not connected")
        return self._api

    async def is_demo(self) -> bool:
        try:
            value = self._need().is_demo()          # sync in 0.2.18; tolerate an async version
            if asyncio.iscoroutine(value):
                value = await value
            if value in (0, "0"):
                return False
            if value in (1, "1"):
                return True
            raise BrokerError("broker account mode is unavailable")
        except Exception as exc:
            raise map_exception(exc) from None

    async def is_alive(self) -> bool:
        api = self._api
        return bool(api is not None and api.is_responsive())

    async def balance(self) -> float | None:
        """Balance of the connected account (Demo or Real, whichever this SSID belongs to)."""
        try:
            value = self._need().balance()
            if asyncio.iscoroutine(value):
                value = await value
            return float(value) if value is not None else None
        except Exception as exc:
            raise map_exception(exc) from None

    async def payout(self, asset: str) -> int | None:
        try:
            api = self._need()
            try:
                val = await api.payout(asset, timeout=5.0)
            except TypeError:
                val = await api.payout(asset)
            return int(val) if val is not None else None
        except Exception as exc:
            raise map_exception(exc) from None

    async def payouts(self, assets: list[str] | None = None) -> dict[str, int]:
        """Live payouts for several assets in one call (inactive/unknown assets are omitted).
        When assets is None, queries payouts for all available active assets."""
        try:
            api = self._need()
            if assets is None:
                try:
                    data = await api.payouts(timeout=5.0)
                except TypeError:
                    data = await api.payouts()
            else:
                try:
                    data = await api.payouts(list(assets), timeout=5.0)
                except TypeError:
                    data = await api.payouts(list(assets))
        except Exception as exc:
            raise map_exception(exc) from None
        return {str(k): int(v) for k, v in (data or {}).items() if v is not None}

    async def rotation_market(self) -> tuple[list[dict], dict]:
        """Read open metadata and payouts on this existing authenticated connection."""
        try:
            api = self._need()
            rows = await api.active_assets()
            payouts = await api.payouts(timeout=5.0)
            return rows, payouts
        except Exception as exc:
            raise map_exception(exc) from None

    async def candle_history(self, asset: str, period: int, lookback: int) -> list[dict]:
        """Recent closed candles on this connection, timestamps in UTC (used by rotation scoring)."""
        import time as _time
        from broker.pocket_option import POCKET_OPTION_TIME_OFFSET_SECONDS as off
        try:
            api = self._need()
            adv = getattr(api, "get_candles_advanced", None)
            rows = (await adv(asset, period, lookback, int(_time.time()) + off) if callable(adv)
                    else await api.compile_candles(asset, period, lookback))
        except Exception as exc:
            raise map_exception(exc) from None
        out = []
        for r in rows or []:
            if isinstance(r, dict):
                try:
                    t = int(float(r.get("timestamp", r.get("time")))) - off
                except (TypeError, ValueError):
                    continue
                out.append({**r, "timestamp": t, "time": t})
        return out

    async def place(self, asset: str, direction: str, amount: float, expiry_seconds: int) -> str:
        api = self._need()
        try:
            fn = api.buy if direction == "CALL" else api.sell
            trade_id, _ = await asyncio.wait_for(
                fn(asset=asset, amount=amount, time=expiry_seconds, check_win=False), timeout=20.0)
            return str(trade_id)
        except Exception as exc:
            raise map_exception(exc) from None

    async def outcome(self, trade_id: str, timeout: float) -> TradeOutcome:
        api = self._need()
        # 1. Check if deal is already recorded in closed deals
        try:
            get_deal = getattr(api, "get_closed_deal", None)
            if callable(get_deal):
                deal = get_deal(trade_id)
                if asyncio.iscoroutine(deal):
                    deal = await deal
                if deal is not None:
                    res = str(deal.get("result", "unknown")).lower()
                    if res in {"win", "loss", "draw"}:
                        profit = deal.get("profit")
                        return TradeOutcome(res, float(profit) if profit is not None else None)
        except Exception as exc:
            log.debug("get_closed_deal for %s raised: %s", trade_id, exc)

        # 2. Check via check_win
        try:
            trade = await api.check_win(trade_id, timeout_seconds=int(timeout))
            result = str(trade.get("result", "unknown")).lower()
            profit = trade.get("profit")
            if result in {"win", "loss", "draw"}:
                return TradeOutcome(result, float(profit) if profit is not None else None)
        except Exception as exc:
            log.debug("check_win for %s raised: %s", trade_id, exc)

        # 3. Fallback: check closed_deals list
        try:
            all_closed = getattr(api, "closed_deals", None)
            if callable(all_closed):
                deals = all_closed()
                if asyncio.iscoroutine(deals):
                    deals = await deals
                for d in deals or []:
                    if str(d.get("id")) == str(trade_id):
                        res = str(d.get("result", "unknown")).lower()
                        if res in {"win", "loss", "draw"}:
                            profit = d.get("profit")
                            return TradeOutcome(res, float(profit) if profit is not None else None)
        except Exception as exc:
            log.debug("closed_deals lookup for %s raised: %s", trade_id, exc)

        return TradeOutcome("unknown", None)

    async def ticks(self, symbol: str) -> AsyncIterator[float | dict]:
        try:
            sub = await self._need().subscribe_symbol(symbol)
            async for candle in sub:
                yield {"price": float(candle["close"]), "timestamp": candle.get("timestamp", candle.get("time"))}
        except Exception as exc:
            raise map_exception(exc) from None
