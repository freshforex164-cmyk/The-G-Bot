"""Configuration for G-Bot Referral Programme."""
from __future__ import annotations

import os
from dataclasses import dataclass
from runtime_env import load_environment

load_environment()


def _bool_env(name: str, default: bool = False) -> bool:
    val = os.environ.get(name, "").strip().lower()
    if not val:
        return default
    return val in ("1", "true", "yes", "on")


def _int_env(name: str, default: int = 0) -> int:
    val = os.environ.get(name, "").strip()
    if not val:
        return default
    try:
        return int(val)
    except ValueError:
        return default


def _clean_bot_username(raw: str | None) -> str:
    username = (raw or "").strip().lstrip("@")
    if not username or username.lower() in ("goodness_forex1", "goodnessforex1"):
        return "Goodness_GBot"
    return username


@dataclass
class ReferralConfig:
    rewards_enabled: bool = True
    reward_tokens: int = 100
    min_qualifying_amount: float = 0.0
    bot_username: str = "Goodness_GBot"


def load_referral_config(bot_username: str | None = None) -> ReferralConfig:
    enabled = _bool_env("REFERRAL_REWARDS_ENABLED", True)
    tokens = _int_env("REFERRAL_REWARD_TOKENS", 100)
    try:
        min_amt = float(os.environ.get("REFERRAL_MIN_QUALIFYING_AMOUNT", "0.0").strip() or "0.0")
    except ValueError:
        min_amt = 0.0
    username = _clean_bot_username(bot_username or os.environ.get("TELEGRAM_BOT_USERNAME"))

    return ReferralConfig(
        rewards_enabled=enabled,
        reward_tokens=tokens,
        min_qualifying_amount=min_amt,
        bot_username=username,
    )
