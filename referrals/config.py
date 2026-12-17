"""Configuration for G-Bot Referral Programme."""
from __future__ import annotations

import os
from dataclasses import dataclass
from urllib.parse import urlsplit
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


def get_pocket_option_registration_url() -> str:
    """Read administrator-configured Pocket Option registration or affiliate URL.

    Reads dynamically from environment (POCKET_OPTION_REGISTRATION_URL,
    with fallback to REFERRAL_LINK or POCKET_OPTION_AFFILIATE_URL).
    Gracefully returns an empty string if missing or invalid.
    """
    raw = (
        os.environ.get("POCKET_OPTION_REGISTRATION_URL")
        or os.environ.get("REFERRAL_LINK")
        or os.environ.get("POCKET_OPTION_AFFILIATE_URL")
        or ""
    ).strip()
    if not raw:
        return ""
    try:
        parsed = urlsplit(raw)
        if parsed.scheme in ("http", "https") and parsed.netloc:
            return raw
    except Exception:
        pass
    return ""


@dataclass
class ReferralConfig:
    rewards_enabled: bool = True
    reward_tokens: int = 100
    min_qualifying_amount: float = 0.0
    bot_username: str = "Goodness_GBot"
    pocket_option_registration_url: str = ""


def load_referral_config(bot_username: str | None = None) -> ReferralConfig:
    enabled = _bool_env("REFERRAL_REWARDS_ENABLED", True)
    tokens = _int_env("REFERRAL_REWARD_TOKENS", 100)
    try:
        min_amt = float(os.environ.get("REFERRAL_MIN_QUALIFYING_AMOUNT", "0.0").strip() or "0.0")
    except ValueError:
        min_amt = 0.0
    username = _clean_bot_username(bot_username or os.environ.get("TELEGRAM_BOT_USERNAME"))
    po_url = get_pocket_option_registration_url()

    return ReferralConfig(
        rewards_enabled=enabled,
        reward_tokens=tokens,
        min_qualifying_amount=min_amt,
        bot_username=username,
        pocket_option_registration_url=po_url,
    )
