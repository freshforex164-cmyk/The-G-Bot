"""Broker abstraction. Workers and the feed only talk to ``BrokerClient`` so they can be tested
offline; ``PocketOptionBroker`` will be backed by the pure-Python async engine in Stage 2."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import AsyncIterator, Protocol

from ..errors import BrokerError, Disconnected, RateLimited, SessionExpired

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
    # Optional: async def payouts(self, assets: list[str]) -> dict[str, int]
    async def balance(self) -> float | None: ...
    async def place(self, asset: str, direction: str, amount: float, expiry_seconds: int) -> str: ...
    async def outcome(self, trade_id: str, timeout: float) -> TradeOutcome: ...
    def ticks(self, symbol: str) -> AsyncIterator[float | dict]: ...


async def account_is_demo(broker: "BrokerClient", ssid: str) -> bool:
    """Account type of a connected session. The session's own isDemo flag is authoritative."""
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
        log.warning("broker reported a different account type than the session flag; using the session flag")
    return flag == DEMO_KIND


class PocketOptionBroker:
    """Placeholder adapter after Stage 1 purge; Stage 2 wires AsyncPocketOptionClient here."""

    def __init__(self, ssid: str, *, connect_timeout: float = 30.0):
        self._ssid = ssid
        self._timeout = connect_timeout

    async def connect(self) -> None:
        raise Disconnected("PocketOptionBroker transport pending Stage 2 async engine")

    async def close(self) -> None:
        return None

    async def is_demo(self) -> bool:
        from ..auth.ssid import DEMO_KIND, account_kind
        return account_kind(self._ssid) != "real"

    async def is_alive(self) -> bool:
        return False

    async def payout(self, asset: str) -> int | None:
        raise Disconnected("not connected")

    async def payouts(self, assets: list[str]) -> dict[str, int]:
        raise Disconnected("not connected")

    async def balance(self) -> float | None:
        raise Disconnected("not connected")

    async def place(self, asset: str, direction: str, amount: float, expiry_seconds: int) -> str:
        raise Disconnected("not connected")

    async def outcome(self, trade_id: str, timeout: float) -> TradeOutcome:
        raise Disconnected("not connected")

    async def ticks(self, symbol: str) -> AsyncIterator[float | dict]:
        raise Disconnected("not connected")
        yield 0.0  # pragma: no cover
