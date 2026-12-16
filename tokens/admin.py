"""Administrator identification and entitlement for G BOT Monetization System."""
from __future__ import annotations

import os
from typing import Any

from runtime_env import load_environment

load_environment()


def get_admin_telegram_ids() -> frozenset[int]:
    """Parse configured numeric Telegram administrator user IDs from backend environment.

    Supported environment variables (checked in priority order):
    1. GBOT_ADMIN_TELEGRAM_IDS (comma-separated numeric IDs)
    2. ADMIN_IDS (comma-separated numeric IDs)
    3. TELEGRAM_ADMIN_ID (single numeric ID)
    """
    admin_ids: set[int] = set()

    # 1. Dedicated GBOT_ADMIN_TELEGRAM_IDS
    raw_gbot = os.environ.get("GBOT_ADMIN_TELEGRAM_IDS", "")
    for part in raw_gbot.split(","):
        cleaned = part.strip()
        if cleaned.isdigit():
            admin_ids.add(int(cleaned))

    # 2. Shared ADMIN_IDS
    raw_admin_ids = os.environ.get("ADMIN_IDS", "")
    for part in raw_admin_ids.split(","):
        cleaned = part.strip()
        if cleaned.isdigit():
            admin_ids.add(int(cleaned))

    # 3. Single TELEGRAM_ADMIN_ID
    raw_single = os.environ.get("TELEGRAM_ADMIN_ID", "").strip()
    if raw_single.isdigit():
        admin_ids.add(int(raw_single))

    return frozenset(admin_ids)


def is_admin_telegram_id(user_id: Any) -> bool:
    """Securely verify whether a given user identifier belongs to an authorized administrator.

    Rules:
    - Only numeric Telegram user IDs are authorized.
    - Accepts numeric int or string with optional 'tg:' prefix (e.g. 900 or 'tg:900').
    - Usernames, display names, callback data strings, and non-numeric identifiers are ALWAYS rejected.
    - User-supplied flags are NEVER trusted.
    """
    if user_id is None:
        return False

    numeric_id: int | None = None

    if isinstance(user_id, int):
        numeric_id = user_id
    elif isinstance(user_id, str):
        cleaned = user_id.strip()
        if cleaned.startswith("tg:"):
            cleaned = cleaned[3:].strip()
        if cleaned.isdigit():
            numeric_id = int(cleaned)
        else:
            return False
    else:
        return False

    if numeric_id is None:
        return False

    configured = get_admin_telegram_ids()
    return numeric_id in configured


# Convenient alias
is_admin_user = is_admin_telegram_id
