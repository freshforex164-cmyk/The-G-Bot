"""Wires the components together. ``build_runtime`` is the one place to change when integrating."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable

from .auth.health import SessionHealth
from .clock import Clock
from .config import Config
from .market.feed import SharedMarketFeed
from .notify import NullNotifier, TelegramNotifier
from .storage.repo import InMemoryRepository, Repository
from .trading.broker import BrokerClient, PocketOptionBroker
from .trading.manager import TradingManager
from .vault.crypto import KeyRing
from .vault.service import TokenVault

log = logging.getLogger(__name__)


@dataclass
class Runtime:
    cfg: Config
    repo: Repository
    vault: TokenVault
    health: SessionHealth
    feed: SharedMarketFeed
    manager: TradingManager
    notifier: Any = None


def build_runtime(cfg: Config, *, repo: Repository | None = None, keyring: KeyRing | None = None,
                  broker_factory: Callable[[str], BrokerClient] = PocketOptionBroker,
                  clock: Clock | None = None, reconnect_base: float = 2.0, notifier: Any = None) -> Runtime:
    clock = clock or Clock()
    repo = repo or InMemoryRepository()
    vault = TokenVault(repo, keyring or KeyRing.from_env(), clock)
    health = SessionHealth(vault, repo, broker_factory, clock)

    def feed_broker() -> BrokerClient | None:
        ssid = cfg.feed_ssid()
        return broker_factory(ssid) if ssid else None

    feed = SharedMarketFeed(feed_broker, clock)
    if notifier is None:
        notifier = TelegramNotifier(cfg.telegram_bot_token) if cfg.telegram_bot_token else NullNotifier()
    manager = TradingManager(cfg=cfg, repo=repo, vault=vault, health=health, feed=feed,
                             broker_factory=broker_factory, clock=clock, reconnect_base=reconnect_base,
                             notifier=notifier)
    return Runtime(cfg, repo, vault, health, feed, manager, notifier)
