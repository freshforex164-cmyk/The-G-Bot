"""Configuration for G-Bot Entitlements and Feature Access Control."""
from __future__ import annotations

import os
from dataclasses import dataclass
from runtime_env import load_environment

load_environment()


def _bool_env(name: str, default: bool = True) -> bool:
    val = os.environ.get(name, "").strip().lower()
    if not val:
        return default
    return val in ("1", "true", "yes", "on")


def _int_env(name: str, default: int = 10) -> int:
    val = os.environ.get(name, "").strip()
    if not val:
        return default
    try:
        return int(val)
    except ValueError:
        return default


@dataclass(frozen=True)
class EntitlementConfig:
    demo_free: bool = True
    signals_free: bool = True
    real_min_tokens: int = 0
    allow_admin_bypass: bool = True


def load_entitlement_config() -> EntitlementConfig:
    return EntitlementConfig(
        demo_free=_bool_env("ENTITLEMENT_DEMO_FREE", True),
        signals_free=_bool_env("ENTITLEMENT_SIGNALS_FREE", True),
        real_min_tokens=_int_env("ENTITLEMENT_REAL_MIN_TOKENS", 0),
        allow_admin_bypass=_bool_env("ENTITLEMENT_ALLOW_ADMIN_BYPASS", True),
    )
