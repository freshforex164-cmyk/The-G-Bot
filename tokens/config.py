"""Central configuration for the G BOT Monetization and Entitlement System."""
from __future__ import annotations

import os
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from runtime_env import load_environment

load_environment()


def _int_env(name: str, default: int) -> int:
    val = os.environ.get(name)
    if val is None or not val.strip():
        return default
    try:
        return int(val.strip())
    except ValueError:
        return default


@dataclass(frozen=True)
class TokenConfig:
    daily_free_allowance: int = 100
    fixed_stake_cost: int = 10
    martingale_sequence_cost: int = 10
    reset_timezone: str = "Africa/Lagos"

    @property
    def tz(self) -> ZoneInfo:
        try:
            return ZoneInfo(self.reset_timezone)
        except Exception:
            return ZoneInfo("Africa/Lagos")


def load_token_config() -> TokenConfig:
    tz_str = os.environ.get("TOKEN_RESET_TIMEZONE", "Africa/Lagos").strip() or "Africa/Lagos"
    return TokenConfig(
        daily_free_allowance=_int_env("TOKEN_DAILY_FREE_ALLOWANCE", 100),
        fixed_stake_cost=_int_env("TOKEN_FIXED_STAKE_COST", 10),
        martingale_sequence_cost=_int_env("TOKEN_MARTINGALE_SEQUENCE_COST", 10),
        reset_timezone=tz_str,
    )
