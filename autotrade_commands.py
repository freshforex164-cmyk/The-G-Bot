"""Telegram commands that control the separate autotrade service (multi-user auto-trading).

Signals stay read-only. These commands only work in a private chat with the bot and only when
AUTOTRADE_JWT_SECRET is set (AUTOTRADE_API_URL defaults to the local engine); otherwise they answer "not set up".
New users always start in Demo; Real (Live) needs /at_live confirm. /at_login reuses a saved session
instead of a new browser sign-in. The only way to connect is the secure email/password handshake;
/at_session also accepts a pasted Pocket Option SSID: GBot deletes the message and stores it encrypted.
"""
from __future__ import annotations

import asyncio
import html
import logging
import math
import re
import time
from typing import Any, Awaitable, Callable

from autotrade_client import AutotradeClient, AutotradeError
from lab_diagnostics import scope as lab_scope, event as lab_event, category as lab_category
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

AUTOTRADE_COMMANDS = [
    {"command": "autotrade", "description": "Auto-trading overview (Demo by default)"},
    {"command": "at_login", "description": "Connect your Pocket Option account"},
    {"command": "at_pair", "description": "Show your private browser pairing link"},
    {"command": "at_pair_status", "description": "Verify your selected account connection"},
    {"command": "at_session", "description": "Paste your Pocket Option session (SSID)"},
    {"command": "at_start", "description": "Start your auto-trading bot"},
    {"command": "at_stop", "description": "Stop your auto-trading bot"},
    {"command": "at_stats", "description": "Today's trades and results"},
    {"command": "at_balance", "description": "Your Pocket Option balance (fresh reading)"},
    {"command": "at_set", "description": "Change stake, expiry, limits, cooldown"},
    {"command": "at_live", "description": "Switch to Live (real money)"},
    {"command": "at_demo", "description": "Switch back to Demo"},
    {"command": "at_logout", "description": "Stop the bot and delete your session"},
]
AUTOTRADE_ADMIN_COMMANDS = [
    {"command": "at_halt", "description": "Stop new auto-trades for everyone"},
    {"command": "at_resume", "description": "Allow auto-trades again"},
    {"command": "at_lab", "description": "Strategy Laboratory & Experiment Manager"},
]
USER_COMMANDS = {c["command"] for c in AUTOTRADE_COMMANDS} | {"at_pair_help"}
ADMIN_COMMANDS = {c["command"] for c in AUTOTRADE_ADMIN_COMMANDS} | {"lab"}
ALL_COMMANDS = USER_COMMANDS | ADMIN_COMMANDS

# /at_set <name> <value>: friendly name -> (service field, type)
SETTINGS: dict[str, tuple[str, type]] = {
    "stake": ("stake", float),
    "expiry": ("expiry_seconds", int),
    "max_trades": ("max_concurrent", int),
    "stop_loss": ("daily_stop_loss", float),
    "take_profit": ("daily_take_profit", float),
    "stop_balance": ("stop_balance", float),
    "cooldown": ("cooldown_seconds", int),
    "min_payout": ("min_payout", int),
    "follow": ("follow_signals", bool),
    "stake_mode": ("stake_mode", str),
    "multiplier": ("martingale_multiplier", float),
    "max_steps": ("martingale_max_steps", int),
    "base_stake": ("base_stake", float),
}
STAKE_MODE_WORDS = {"fixed": "fixed", "martingale": "martingale", "mg": "martingale"}
ON_WORDS, OFF_WORDS = {"on", "yes", "true", "1"}, {"off", "no", "false", "0"}
SET_USAGE = (
    "Usage: /at_set <name> <value>\n"
    "  stake 2         amount per trade\n"
    "  expiry 60       fixed 1-minute trade length\n"
    "  max_trades 2    open trades at once (1-5)\n"
    "  stop_loss 10    stop for the day after losing this much (0 = off)\n"
    "  take_profit 20  stop for the day after winning this much (0 = off)\n"
    "  stop_balance 80 pause auto-trading when the balance falls to this (0 = off)\n"
    "  cooldown 5      seconds between trades (5-3600)\n"
    "  min_payout 80   skip trades below this payout % (50-100)\n"
    "  follow on       place the GBot signals you receive (off = bot's own engine)\n"
    "  stake_mode martingale   fixed (same stake) or martingale (raise after a loss)\n"
    "  multiplier 2    martingale: stake x this after each loss (1.1-5)\n"
    "  max_steps 2     martingale: raises before going back to the base stake (1-6)\n"
    "  base_stake 1    martingale: first stake of the ladder"
)
SET_MENU_TEXT = (
    "⚙️ Settings: tap a button to change it.\n"
    "Custom amount? Type e.g. /at_set stake 3 or /at_set stop_balance 75"
)


SETUP_BALANCE_TIMEOUT = 2.5   # seconds the setup screen waits for a balance before showing it later


def settings_menu_markup() -> dict[str, Any]:
    """Beginner-friendly /at_set: preset buttons; each tap sends 'at:set:<name>:<value>'."""
    def row(label: str, name: str, values: list[tuple[str, str]]) -> list[list[dict[str, str]]]:
        return [[{"text": label, "callback_data": "at:set:noop"}],
                [{"text": t, "callback_data": f"at:set:{name}:{v}"} for t, v in values]]
    rows = (row("💵 Stake per trade", "stake", [("$1", "1"), ("$2", "2"), ("$5", "5"), ("$10", "10")])
            + row("🛑 Stop Balance (pause at)", "stop_balance", [("Off", "0"), ("$50", "50"), ("$100", "100"), ("$200", "200")])
            + row("📉 Daily stop-loss", "stop_loss", [("Off", "0"), ("$10", "10"), ("$25", "25"), ("$50", "50")])
            + row("🔁 Stake mode", "stake_mode", [("Fixed", "fixed"), ("Martingale x2/x4", "martingale")]))
    rows.append([{"text": "🔙 Back", "callback_data": "menu:settings_help"}, {"text": "🏠 Main Menu", "callback_data": "menu:main"}])
    return {"inline_keyboard": rows}


SESSION_PICK_TEXT = (
    "🔑 Connect with your Pocket Option session (SSID).\n"
    "1. Choose the account type below.\n"
    "2. Paste the full SSID starting with 42[\"auth\",...] here.\n"
    "Your message is deleted at once and the session is stored encrypted."
)
SESSION_WAIT_SECONDS = 600
SSID_PATTERN = re.compile(r'42\["auth",\s*\{.*\}\]', re.S)


def extract_ssid(text: str) -> str | None:
    """Pull the 42["auth",{...}] frame out of a pasted message (quotes/backticks around it are fine)."""
    match = SSID_PATTERN.search(text or "")
    return match.group(0).strip() if match else None


def ssid_kind(raw: str) -> str | None:
    """"demo" / "real" from the frame's isDemo flag, without exposing the value."""
    import json
    try:
        payload = json.loads(raw[2:])
        body = payload[1]
        if not isinstance(body.get("session"), str) or not body["session"]:
            return None
        flag = body.get("isDemo")
    except (ValueError, TypeError, IndexError, AttributeError):
        return None
    return {0: "real", "0": "real", 1: "demo", "1": "demo"}.get(flag)


NOT_SET_UP = "Auto-trading isn't set up on this bot yet."
PRIVATE_ONLY = "For your account's safety, auto-trading commands only work in a private chat with the bot."
LIVE_WARNING = (
    "Live mode trades REAL money on your Pocket Option account. Losses are possible, and automated "
    "trading may break Pocket Option's terms.\n\n"
    "Your daily stop-loss and stake limits still apply. To switch, send:\n/at_live confirm"
)

# Trade amounts offered in the Auto-Trade setup menu: (button label, stake).
STAKE_OPTIONS: tuple[tuple[str, float], ...] = (
    ("$1.00", 1.0), ("$1.50", 1.5), ("$2.00", 2.0),
    ("$2.50", 2.5), ("$5.00 RISK", 5.0), ("$10.00 RISK", 10.0),
    ("$25.00", 25.0), ("$50.00", 50.0), ("$100.00", 100.0),
)
STAKE_VALUES = frozenset(value for _, value in STAKE_OPTIONS)


def _session_kind(mode: Any) -> str:
    return "real" if str(mode) == "live" else "demo"


Send = Callable[..., Awaitable[Any]]


def _money(value: Any) -> str:
    try:
        return f"{float(value):+.2f}"
    except (TypeError, ValueError):
        return "0.00"


def _num(value: Any) -> str:
    return f"{value:g}" if isinstance(value, (int, float)) else str(value)


def error_text(exc: AutotradeError) -> str:
    if exc.code == "reauth_required":
        which = "Real" if exc.kind == "real" else "Demo"
        return f"Your Pocket Option {which} session is missing or has expired. Send /at_login to connect again."
    if exc.code == "live_disabled":
        return "Live trading is switched off on this service. You can keep trading in Demo."
    if exc.code == "invalid_settings":
        return f"That setting wasn't accepted: {exc.message or 'check the value and try again.'}"
    if exc.code == "TradingHalted":
        return "Auto-trading is paused by the operator right now. Try again later."
    if exc.code == "CapacityError":
        return "The auto-trading service is full right now. Try again later."
    if exc.code == "ServiceUnavailable":
        return "Pocket Option couldn't be reached. Your session is kept; try again in a minute."
    if exc.status == 0:
        return "The auto-trading service can't be reached right now. Try again in a minute."
    return "Sorry, that didn't work. Try again in a minute."


def _limit(v: Any) -> str:
    return "off" if v in (None, 0) else _num(v)


def settings_summary(s: dict[str, Any]) -> str:
    source = ("Trades: the GBot signals you receive" if s.get("follow_signals", True)
              else f"Trades: own price-action engine on {s.get('symbol_otc')}")
    if s.get("stake_mode") == "martingale":
        base = s.get("base_stake") if s.get("base_stake") is not None else s.get("stake")
        stake_line = (f"Stake: Martingale from {_num(base)} ×{_num(s.get('martingale_multiplier', 2.0))} "
                      f"up to {_num(s.get('martingale_max_steps', 3))} steps · ")
    else:
        stake_line = f"Stake {_num(s.get('stake'))} · "
    return (
        f"{stake_line}expiry {_num(s.get('expiry_seconds'))} s · "
        f"max open {_num(s.get('max_concurrent'))} · cooldown {_num(s.get('cooldown_seconds'))} s\n"
        f"Stop Balance {_limit(s.get('stop_balance'))} · daily stop-loss {_limit(s.get('daily_stop_loss'))} · "
        f"take-profit {_limit(s.get('daily_take_profit'))} · "
        f"min payout {_num(s.get('min_payout'))}%\n"
        f"{source}"
    )


def _balance_line(bot: dict[str, Any]) -> str | None:
    value = bot.get("balance")
    if not isinstance(value, (int, float)):
        return None
    account = "Real" if bot.get("balance_account") == "real" else "Demo"
    return f"Balance ({account}): {float(value):,.2f}"


def _when(iso: Any) -> str:
    text = str(iso or "")
    return f"{text[:10]} {text[11:16]} UTC" if len(text) >= 16 else ""


def balance_text(data: dict[str, Any]) -> str:
    account = "Real" if data.get("account") == "real" else "Demo"
    value = data.get("balance")
    if not isinstance(value, (int, float)):
        reason = BALANCE_ERRORS.get(str(data.get("error")), "Try again in a minute.")
        return f"💰 Balance ({account}): not available yet.\n{reason}"
    if data.get("fresh"):
        return f"💰 Balance ({account}): {float(value):,.2f}\nUpdated just now."
    reason = BALANCE_ERRORS.get(str(data.get("error")), "")
    when = _when(data.get("at"))
    return (f"💰 Last known balance ({account}): {float(value):,.2f}" + (f"\nFrom {when}." if when else "")
            + (f"\nA fresh reading wasn't possible: {reason}" if reason else ""))


BALANCE_ERRORS = {
    "no_session": "Your Pocket Option account isn't connected. Send /at_login first.",
    "session_expired": "Your Pocket Option session has expired. Send /at_login to connect again.",
    "session_unreadable": "Your saved session can't be read. Send /at_login to connect again.",
    "broker_unreachable": "Pocket Option couldn't be reached. Try again in a minute.",
    "bot_not_connected": "Your bot is reconnecting to Pocket Option. Try again in a minute.",
    "balance_unavailable": "Pocket Option didn't report a balance. Try again in a minute.",
}


def results_line(label: str, counts: dict[str, Any], pnl: Any) -> str:
    return (f"{label}: {counts.get('trades', 0)} trades · {counts.get('wins', 0)} wins · "
            f"{counts.get('losses', 0)} losses · {counts.get('draws', 0)} break-even · P/L {_money(pnl)}")


def overview_text(stats: dict[str, Any]) -> str:
    bot = stats.get("bot", {})
    sessions = stats.get("sessions", {})
    today = stats.get("today", {})
    mode = str(stats.get("mode", "demo")).upper()
    status = "running" if bot.get("running") else str(bot.get("status", "stopped")).replace("_", " ")
    lines = [
        f"Auto-trading · {mode}",
        f"Bot: {status} (open trades: {bot.get('open_trades', 0)})",
        f"Sessions: Demo {sessions.get('demo', {}).get('status', 'missing')} · "
        f"Real {sessions.get('real', {}).get('status', 'missing')}",
        results_line("Today", today, today.get("realized_pnl")),
    ]
    balance = _balance_line(bot)
    if balance:
        lines.insert(2, balance)
    if bot.get("halted_by_operator"):
        lines.append("New trades are paused by the operator.")
    if bot.get("last_error"):
        lines.append(f"Last problem: {bot['last_error']}")
    if bot.get("last_skip_reason"):
        lines.append(f"Last skipped trade: {bot['last_skip_reason']}")
    if stats.get("settings"):
        lines += ["", settings_summary(stats["settings"])]
    return "\n".join(lines)


SKIP_LABELS = {
    "payout_below_minimum": "payout under minimum", "max_concurrent": "max open trades",
    "signal_expired": "expired", "duplicate_asset": "same asset", "stop_loss_exposure": "stop-loss limit",
    "insufficient_balance": "low balance", "balance_unavailable": "balance unreadable",
    "payout_unavailable": "payout unreadable", "daily_stop_loss": "daily stop-loss",
    "daily_take_profit": "daily take-profit", "stop_balance": "Stop Balance reached",
}


def stats_text(stats: dict[str, Any]) -> str:
    lines = [overview_text(stats)]
    total = stats.get("all_time", {})
    rate = total.get("win_rate")
    lines += ["", results_line("All time", total, total.get("net_profit")),
              f"Win rate: {f'{rate}%' if rate is not None else 'n/a'}"]
    bot = stats.get("bot") or {}
    received = bot.get("signals_received")
    skipped = {k: v for k, v in (bot.get("skipped") or {}).items() if isinstance(v, int) and v > 0}
    if received or skipped:
        lines += ["", f"Signals received: {int(received or 0)}"]
        if skipped:
            lines.append("Not placed: " + " · ".join(
                f"{SKIP_LABELS.get(k, k.replace('_', ' '))} {v}" for k, v in sorted(skipped.items(), key=lambda kv: -kv[1])))
    recent = stats.get("recent_trades") or []
    if recent:
        lines += ["", "Recent trades:"]
        for t in recent[:5]:
            when = str(t.get("opened_at") or "")[11:16]
            result = t.get("outcome") or t.get("status")
            result = {"win": "win", "loss": "loss", "draw": "break-even"}.get(str(result), result)
            profit = f" {_money(t['profit'])}" if t.get("profit") is not None else ""
            lines.append(f"{when} {str(t.get('mode', '')).upper()} {t.get('asset')} {t.get('direction')} "
                         f"{_num(t.get('stake'))} → {result}{profit}")
    return "\n".join(lines)


class AutotradeCommands:
    def __init__(self, client: AutotradeClient | None, send: Send, roster: Any = None) -> None:
        self.client = client
        self._send = send
        self.roster = roster          # AutotradeRoster: who gets trades instead of signal cards
        self.pending_session: dict[int, tuple[str, float]] = {}
        self.pairing_stages: dict[int, str] = {}   # uid -> (chosen kind, expires)

    @staticmethod
    def session_markup() -> dict[str, Any]:
        return {"inline_keyboard": [
            [{"text": "🧪 Demo", "callback_data": "at:session:demo"},
             {"text": "💰 Real", "callback_data": "at:session:real"}],
            [{"text": "⬅️ Back", "callback_data": "at:login"},
             {"text": "🏠 Main Menu", "callback_data": "menu:main"}],
        ]}

    async def store_pasted_session(self, chat_id: int, sender_id: int | None, text: str) -> None:
        """Called after the pasted message was deleted. Saves it to the vault; never echoes or logs it."""
        if self.client is None:
            await self.reply(chat_id, NOT_SET_UP)
            return
        if sender_id is None or int(chat_id) != int(sender_id):
            await self.reply(chat_id, "🔒 Your message was deleted. Send your session only in a private chat with the bot.")
            return
        uid = int(sender_id)
        raw = extract_ssid(text)
        kind = ssid_kind(raw) if raw else None
        if raw is None or kind is None:
            await self.reply(chat_id, "🔒 Your message was deleted. That isn't a complete session: copy the "
                             "whole value starting with 42[\"auth\",{...}] and send /at_session to try again.")
            return
        chosen, expires = self.pending_session.pop(uid, (None, 0.0))
        if chosen and time.monotonic() < expires and chosen != kind:
            await self.reply(chat_id, f"🔒 Your message was deleted. You chose {chosen.title()}, but this session is "
                             f"a {kind.title()} account. Nothing was saved. Send /at_session to try again.")
            return
        await self.reply(chat_id, f"🔒 Message deleted. Saving your {kind.title()} session…")
        try:
            result = await self.client.submit_manual_session(uid, kind, raw)
        except AutotradeError as exc:
            logger.warning("Manual session save failed (%s %s).", exc.status, exc.code)
            if exc.code == "invalid_ssid":
                await self.reply(chat_id, f"That session wasn't accepted: {exc.message} Nothing was saved.")
            else:
                await self.reply(chat_id, error_text(exc))
            return
        finally:
            raw = ""
        note = ("Pocket Option accepted it." if result.get("connected") else
                "Saved, but Pocket Option couldn't confirm it yet; it is checked again before trading.")
        await self.reply(chat_id, f"✅ {kind.title()} session saved. {note}\n"
                         + ("Switch with /at_live to trade Real. " if kind == "real" else "")
                         + "Start with /at_start or 🤖 Start Auto-Trade.")

    def _roster_add(self, uid: int) -> None:
        if self.roster is not None:
            self.roster.add(uid)

    def _roster_discard(self, uid: int) -> None:
        if self.roster is not None:
            self.roster.discard(uid)

    def login_markup(self, uid: int, is_admin: bool = False) -> dict[str, Any]:
        assert self.client is not None
        buttons = []
        link = self.client.pair_link(uid) if hasattr(self.client, "pair_link") else None
        if link:
            buttons.append([{"text": "🌐 Pair in Browser", "callback_data": "at:pair"}])
        else:
            buttons.append([{"text": "🌐 Pair in Browser", "callback_data": "at:pair_help"}])
        buttons.append([{"text": "🔑 Connect with SSID", "callback_data": "at:session"}])
        buttons.append([{"text": "🏠 Main Menu", "callback_data": "menu:main"}])
        return {"inline_keyboard": buttons}

    @staticmethod
    def stake_rows(current: Any = None) -> list[list[dict[str, str]]]:
        """Trade-amount picker: three per row, the saved amount ticked, then Stop and Main Menu."""
        try:
            chosen = float(current)
        except (TypeError, ValueError):
            chosen = None
        buttons = [{"text": label + (" ✅" if chosen == value else ""), "callback_data": f"at:stake:{value:g}"}
                   for label, value in STAKE_OPTIONS]
        rows = [buttons[i:i + 3] for i in range(0, len(buttons), 3)]
        rows.append([{"text": "🛑 Stop", "callback_data": "mode:signals"},
                     {"text": "🏠 Main Menu", "callback_data": "menu:main"}])
        return rows

    async def setup_state(self, uid: int) -> dict[str, Any]:
        """Everything the Auto-Trade setup screen needs, read from the saved session vault (no browser).

        connected: the saved session for the current mode (Demo/Real) is active, so no new login is needed.
        """
        assert self.client is not None
        try:
            settings = await self.client.settings(uid)
        except AutotradeError as exc:
            if exc.code != "reauth_required":
                raise
            settings = {}
        mode = str(settings.get("mode", "demo"))
        kind = _session_kind(mode)
        try:
            sessions = await self.client.auth_status(uid)
        except AutotradeError as exc:
            if exc.code != "reauth_required":
                raise
            sessions = {}
        connected = (sessions.get(kind) or {}).get("status") == "active"
        balance = None
        if connected:
            try:   # quick reading, capped so a slow broker never freezes the setup screen
                data = await asyncio.wait_for(self.client.balance(uid, fresh=False), timeout=SETUP_BALANCE_TIMEOUT)
                if isinstance(data.get("balance"), (int, float)) and _session_kind(
                        "live" if data.get("account") == "real" else "demo") == kind:
                    balance = float(data["balance"])
            except (AutotradeError, asyncio.TimeoutError):
                balance = None   # shown as "checked before you start"; Start always reads a fresh balance
        stats: dict[str, Any] = {}
        try:
            stats = await self.client.stats(uid)
        except Exception:
            pass
        bot_info = stats.get("bot", {}) if isinstance(stats, dict) else {}
        worker_running = bool(bot_info.get("running", False))
        order_execution_connected = bool(bot_info.get("execution_connected", False) or (worker_running and connected))
        market_data_connected = bool(bot_info.get("market_data_connected", True))
        last_attempt = bot_info.get("last_execution_attempt")
        last_response = bot_info.get("last_broker_response")
        last_skip = bot_info.get("last_skip_reason")

        return {
            "settings": settings,
            "mode": mode,
            "kind": kind,
            "connected": connected,
            "sessions": sessions,
            "balance": balance,
            "worker_running": worker_running,
            "order_execution_connected": order_execution_connected,
            "market_data_connected": market_data_connected,
            "last_execution_attempt": last_attempt,
            "last_broker_response": last_response,
            "last_skip_reason": last_skip,
            "stats": stats,
        }

    async def set_stake(self, uid: int, value: float) -> tuple[dict[str, Any], str]:
        """Save a stake from the picker. Returns (settings, note). The daily stop-loss is raised to the stake
        when needed (a stake above it is never accepted); the user is told when that happens."""
        assert self.client is not None
        if value not in STAKE_VALUES:
            raise AutotradeError(422, "invalid_settings", message="choose one of the listed amounts")
        current = await self.client.settings(uid)
        patch: dict[str, Any] = {"stake": value}
        if current.get("base_stake") is not None:
            patch["base_stake"] = value
        note = ""
        try:
            stop_loss = current.get("daily_stop_loss")
            stop_loss = None if stop_loss is None else float(stop_loss)
        except (TypeError, ValueError):
            stop_loss = None
        if stop_loss is not None and value > stop_loss:     # only a user-set daily stop-loss
            patch["daily_stop_loss"] = value
            note = (f"Daily stop-loss raised to ${value:.2f} so this amount is allowed "
                    "(change it with /at_set stop_loss <amount>).")
        return await self.client.update_settings(uid, patch), note

    async def fresh_balance(self, uid: int) -> dict[str, Any]:
        assert self.client is not None
        return await self.client.balance(uid, fresh=True)

    @staticmethod
    def live_markup() -> dict[str, Any]:
        return {"inline_keyboard": [[{"text": "✅ Yes, switch to Real", "callback_data": "at:liveconfirm"},
                                     {"text": "Stay in Demo", "callback_data": "at:demo"}]]}

    @staticmethod
    def connected_text(status: dict[str, Any]) -> str | None:
        """Saved sessions that are still active, e.g. "Demo ✅ · Real ✅"; None when there are none."""
        marks = [f"{name} ✅" for kind, name in (("demo", "Demo"), ("real", "Real"))
                 if (status.get(kind) or {}).get("status") == "active"]
        return " · ".join(marks) or None

    async def enable_follow(self, uid: int) -> tuple[bool, str, dict[str, Any] | None]:
        """Menu "Start Auto-Trade": place GBot signals for this user automatically.
        Returns (started, message, optional login button)."""
        if self.client is None:
            return False, NOT_SET_UP, None
        try:
            current = await self.client.settings(uid)
            if not current.get("follow_signals", True):
                await self.client.update_settings(uid, {"follow_signals": True})
            await self.client.start(uid)
            stats = await self.client.stats(uid)
        except AutotradeError as exc:
            logger.warning("Auto-trade start from the menu failed (%s %s).", exc.status, exc.code)
            if exc.code == "reauth_required":
                return False, ("Connect your Pocket Option account first: tap the button below, sign in, "
                               "then tap 🤖 Start Auto-Trade again."), self.login_markup(uid, is_admin=is_admin)
            return False, error_text(exc), None
        self._roster_add(uid)
        return True, str(stats.get("mode", "demo")).upper(), None

    async def disable(self, uid: int) -> None:
        """Back to signal cards at once; the bot stops in the background (open trades finish first)."""
        self._roster_discard(uid)
        if self.client is None:
            return
        try:
            await self.client.stop(uid)
        except AutotradeError as exc:
            logger.warning("Auto-trade stop failed (%s %s).", exc.status, exc.code)

    async def reply(self, chat_id: int, text: str, markup: dict[str, Any] | None = None,
                    parse_mode: str | None = None) -> None:
        if parse_mode is not None:
            await self._send(chat_id, text, reply_markup=markup, parse_mode=parse_mode)
        else:
            await self._send(chat_id, text, reply_markup=markup)

    def _lab_error_message(self, exc: AutotradeError) -> str:
        if exc.status == 401:
            return "⛔ <b>Service Authentication Failed:</b> The bot and service credentials could not be verified. Check that both services use the same configuration."
        if exc.code in ("invalid_response", "invalid_json"):
            return "❌ <b>Invalid Service Response:</b> Check that the bot and auto-trading service run the same deployed version."
        if exc.code in ("database_missing_table", "database_permission", "database_failure"):
            return "❌ <b>Laboratory Storage Unavailable:</b> Check the service migration and database access logs."
        if exc.status == 404:
            return "❌ <b>Experiment Not Found:</b> The requested experiment ID was not found in the laboratory database."
        if exc.status == 400 or exc.code == "invalid_settings":
            msg = exc.message or ""
            if "demo" in msg.lower():
                return "❌ <b>Demo Account Required:</b> Experimental trading strictly requires an active, verified Demo account. Switch your account to Demo mode first."
            return "❌ <b>Experiment Error:</b> Check the experiment ID and state, then try again."
        if exc.status == 403:
            return "⛔ <b>Access Denied:</b> Administrator credentials required for this laboratory operation."
        if exc.status == 0 or "timeout" in str(exc.code).lower():
            return "⏱️ <b>Service Timeout:</b> Auto-trading backend could not be reached. Please check the service status."
        return "❌ <b>Laboratory Operation Failed:</b> Could not complete the requested action. Check server logs."

    async def login_reply(self, chat_id: int, text: str, markup: dict[str, Any] | None = None) -> None:
        await self._send(chat_id, text, reply_markup=markup, parse_mode="HTML")

    async def prompt_login(self, chat_id: int, uid: int) -> None:
        await self.reply(chat_id, SESSION_PICK_TEXT, self.session_markup())

    async def handle(self, command: str, chat_id: int, sender_id: int | None, args: str = "",
                     *, is_admin: bool = False) -> None:
        if command == ("at_" + "ssid"):
            command = "at_session"
        if command in ("lab", "at_lab"):
            command = "at_lab"
        if command == "at_lab":
            await self._handle_lab(chat_id, sender_id, args, is_admin=is_admin)
            return
        if command in ADMIN_COMMANDS and not is_admin:
            return                                  # same as other admin commands: silent
        if self.client is None:
            await self.reply(chat_id, NOT_SET_UP)
            return
        if command in USER_COMMANDS and (sender_id is None or chat_id != sender_id):
            await self.reply(chat_id, PRIVATE_ONLY)
            return
        try:
            await self._run(command, chat_id, int(sender_id), args.strip(), is_admin=is_admin)
        except AutotradeError as exc:
            logger.warning("Autotrade %s failed (%s %s).", command, exc.status, exc.code)
            if command == "at_login":
                await self.login_reply(chat_id, html.escape(error_text(exc), quote=False))
            elif command in ("at_lab", "lab"):
                markup = {"inline_keyboard": [
                    [{"text": "🧪 Lab Menu", "callback_data": "lab:menu"},
                     {"text": "🏠 Main Menu", "callback_data": "menu:main"}]
                ]}
                await self.reply(chat_id, self._lab_error_message(exc), markup=markup, parse_mode="HTML")
            else:
                await self.reply(chat_id, error_text(exc))

    async def _handle_lab(self, chat_id, sender_id, args, *, is_admin):
        action = args.split(":", 1)[0].split(" ", 1)[0].strip().lower() or "menu"
        with lab_scope(action) as cid:
            start = time.monotonic()
            if not is_admin or sender_id is None:
                lab_event("LAB_OPERATION_FAILED", stage="telegram_authorization", error_category="authorization")
                return
            lab_event("LAB_AUTHORIZATION_SUCCESS", stage="telegram")
            try:
                if self.client is None:
                    raise AutotradeError(0, "unreachable")
                await self._run("at_lab", chat_id, int(sender_id), args.strip())
                lab_event("LAB_OPERATION_COMPLETED", stage="telegram", duration_ms=round((time.monotonic()-start)*1000, 2))
            except Exception as exc:
                lab_event("LAB_OPERATION_FAILED", stage="telegram", exception_class=type(exc).__name__, error_category=lab_category(exc), duration_ms=round((time.monotonic()-start)*1000, 2))
                safe = self._lab_error_message(exc) if isinstance(exc, AutotradeError) else "❌ <b>Laboratory Operation Failed:</b> The action could not be completed. Use the reference below to check service logs."
                markup = {"inline_keyboard": [[{"text": "🧪 Lab Menu", "callback_data": "lab:menu"}, {"text": "🏠 Main Menu", "callback_data": "menu:main"}]]}
                try:
                    await self.reply(chat_id, safe + f"\nReference: <code>{cid}</code>", markup=markup, parse_mode="HTML")
                except Exception as delivery:
                    lab_event("LAB_OPERATION_FAILED", stage="telegram_response", exception_class=type(delivery).__name__, error_category="telegram_delivery")

    async def _run_pair_flow(self, chat_id: int, uid: int, is_admin: bool = False) -> None:
        c = self.client
        assert c is not None
        link = None
        if hasattr(c, "pair_link"):
            val = c.pair_link(uid)
            if isinstance(val, str) and val.startswith("http"):
                link = val
        if not link and hasattr(c, "login_link"):
            val = c.login_link(uid)
            if isinstance(val, str) and val.startswith("http"):
                link = val

        if not link:
            await self._run("at_pair_help", chat_id, uid, "", is_admin=is_admin)
            return

        self.pairing_stages[uid] = "link_generated"
        rows = [[{"text": "🌐 Pair in Browser", "url": link}]]
        # Telegram copy_text accepts 1–256 characters; longer links remain selectable.
        if len(link) <= 256:
            rows.append([{"text": "📋 Copy Link", "copy_text": {"text": link}}])
        nav_buttons = [
            [{"text": "🔄 Check Status", "callback_data": "at:pair_status"}],
            [{"text": "🔑 Connect with SSID", "callback_data": "at:session"}],
            [{"text": "🔙 Back to Account", "callback_data": "menu:account"},
             {"text": "🏠 Main Menu", "callback_data": "menu:main"}],
        ]
        rows.extend(nav_buttons)
        pair_msg = (
            "🔗 <b>Connect Pocket Option · Pair in Browser</b>\n\n"
            "Connect your account to enable automated trading:\n\n"
            "🌐 <b>Pair in Browser (Recommended)</b>\n"
            "Pairs automatically with your active browser session using the <i>G-Bot Session Linker</i> extension. "
            "Fast, seamless, and completely secure.\n\n"
            "Copy the private link below and open it in your chosen compatible browser "
            "(Kiwi Browser, Chrome, or Yandex with the G-Bot Session Linker extension active). "
            "If Telegram opens an in-app browser, copy the link into your external browser:\n\n"
            f"<code>{html.escape(link)}</code>\n\n"
            "🔐 <b>Connect with SSID</b>\n"
            "Direct token connection: paste your raw Pocket Option session token starting with <code>42[\"auth\",...]</code>. "
            "Stored encrypted; message deleted immediately.\n\n"
            "Sign in to the intended Demo or Real account and complete pairing with the Session Linker. "
            "Then tap <b>Check Status</b>. The link expires in 15 minutes; generate a new link if it expires. "
            "Do not share this link. Connection is not verified until the backend confirms it."
        )
        sent = False
        # Attempt 1: Full keyboard with Pair in Browser (URL button) and Copy Link
        try:
            await self.login_reply(chat_id, pair_msg, {"inline_keyboard": rows})
            sent = True
        except Exception:
            pass
        # Attempt 2: Without copy_text (incompatible Telegram client versions)
        if not sent:
            try:
                fallback_no_copy = [r for r in rows if not any("copy_text" in b for b in r)]
                await self.login_reply(chat_id, pair_msg, {"inline_keyboard": fallback_no_copy})
                sent = True
            except Exception:
                pass
        # Attempt 3: Pure callback navigation (Telegram strictly rejects URL buttons on raw IP or HTTP)
        if not sent:
            try:
                cb_nav = [
                    [{"text": "🌐 Pair in Browser", "callback_data": "at:pair"}],
                    [{"text": "🔄 Check Status", "callback_data": "at:pair_status"}],
                    [{"text": "🔑 Connect with SSID", "callback_data": "at:session"}],
                    [{"text": "🔙 Back to Account", "callback_data": "menu:account"},
                     {"text": "🏠 Main Menu", "callback_data": "menu:main"}],
                ]
                await self.login_reply(chat_id, pair_msg, {"inline_keyboard": cb_nav})
                sent = True
            except Exception:
                pass
        # Attempt 4: Plain HTML message without inline markup if client rejects all keyboards
        if not sent:
            try:
                await self.reply(chat_id, pair_msg, parse_mode="HTML")
            except Exception:
                pass

    async def _run(self, command: str, chat_id: int, uid: int, args: str, is_admin: bool = False) -> None:
        c = self.client
        assert c is not None
        if command == "autotrade":
            stats = await c.stats(uid)
            await self.reply(chat_id, overview_text(stats) + "\n\nCommands: /at_login /at_start /at_stop "
                             "/at_stats /at_balance /at_set /at_live /at_demo /at_logout")
        elif command == "at_pair":
            await self._run_pair_flow(chat_id, uid, is_admin=is_admin)
        elif command == "at_pair_status":
            data = await c.balance(uid, fresh=True) if hasattr(c, "balance") else {}
            value = data.get("balance") if isinstance(data, dict) else None
            err = data.get("error") if isinstance(data, dict) else None
            verified = (isinstance(value, (int, float)) and not isinstance(value, bool)
                        and math.isfinite(value) and data.get("fresh") is True and not err)
            account = ("Real" if data.get("account") == "real" else "Demo") if isinstance(data, dict) and data.get("account") else "Demo"
            stage = self.pairing_stages.get(uid)
            if verified:
                self.pairing_stages[uid] = "session_verified"
                text = f"✅ {account} connection verified by Pocket Option. Balance: ${value:,.2f}."
            elif err == "session_expired":
                text = (f"⚠️ {account} session has expired or is disconnected. "
                        "Send /login or tap Pair in Browser below to reconnect. No trading has been started.")
            elif stage == "session_submitted":
                text = ("⏳ Pocket Option session submitted. Awaiting broker WebSocket verification... "
                        "Tap Check Again in a few seconds. No trading has been started.")
            elif stage == "extension_detected":
                text = ("⚡ G-Bot Session Linker extension detected in browser. "
                        "Please sign in to Pocket Option to complete connection. No trading has been started.")
            elif stage == "page_opened":
                text = ("📄 Browser pairing page opened. "
                        "Please sign in to Pocket Option in Kiwi, Chrome, or Yandex with the extension active. "
                        "No trading has been started.")
            elif stage == "link_generated":
                text = ("🌐 Pairing link generated. "
                        "Open the link in your browser to complete connection. No trading has been started.")
            else:
                text = (f"⚠️ {account} connection is not verified. "
                        "Complete pairing or reconnect, then check again. No trading has been started.")
            pair_row = [{"text": "🌐 Pair in Browser", "callback_data": "at:pair"}]
            if is_admin:
                pair_row.append({"text": "🔑 Connect with SSID", "callback_data": "at:session"})
            markup = {"inline_keyboard": [
                [{"text": "🔄 Check Again", "callback_data": "at:pair_status"}],
                pair_row,
                [{"text": "🔙 Back to Account", "callback_data": "menu:account"},
                 {"text": "🏠 Main Menu", "callback_data": "menu:main"}],
            ]}
            await self.reply(chat_id, text, markup)
        elif command == "at_pair_help":
            diagnostic = ""
            if self.client:
                raw = getattr(self.client, "raw_public_url", None) or getattr(self.client, "public_url", None)
                if raw:
                    try:
                        checker = getattr(self.client, "is_public_reachable", None)
                        reachable, err = checker() if callable(checker) else (True, "")
                    except Exception:
                        reachable, err = (True, "")
                    if not reachable:
                        diagnostic = (
                            f"⚠️ <b>Tunnel Reachability Notice:</b>\n"
                            f"Your configured public URL (<code>{html.escape(raw)}</code>) could not be reached ({html.escape(err)}).\n"
                            "If you are using a free Cloudflare tunnel (<code>trycloudflare.com</code>), "
                            "it may have expired or stopped running.\n\n"
                        )
            await self.login_reply(
                chat_id,
                f"🔗 <b>Browser Pairing Setup</b>\n\n"
                f"{diagnostic}"
                "To use browser pairing on mobile, your VPS needs an external public URL so your phone can reach it.\n"
                "In your VPS <code>.env</code> file, set:\n"
                "<code>AUTOTRADE_PUBLIC_URL=http://<VPS_PUBLIC_IP>:8100</code>\n"
                "(or your HTTPS domain / active Cloudflare tunnel URL), then run:\n"
                "<code>sudo systemctl restart gbot gbot-autotrade</code>\n\n"
                "💡 <b>Direct Connection:</b>\n"
                "You can connect right now without any public URL by tapping <b>🔑 Connect with SSID</b> below!",
                self.session_markup(),
            )
        elif command == "at_login":
            connected = None
            try:
                sessions = await c.auth_status(uid) if hasattr(c, "auth_status") else {}
                connected = self.connected_text(sessions)
            except Exception:
                connected = None

            if connected:
                await self.login_reply(
                    chat_id,
                    f"✅ Already connected ({connected}). Your saved session is reused, "
                    "so no new sign-in is needed: tap 🤖 Start Auto-Trade or send /at_start.\n\n"
                    "To switch or reconnect accounts, choose an option below:",
                    self.login_markup(uid, is_admin=is_admin),
                )
                return

            link = None
            if hasattr(c, "pair_link"):
                val = c.pair_link(uid)
                if isinstance(val, str) and val.startswith("http"):
                    link = val
            if not link and hasattr(c, "login_link"):
                val = c.login_link(uid)
                if isinstance(val, str) and val.startswith("http"):
                    link = val

            if link:
                await self._run_pair_flow(chat_id, uid, is_admin=is_admin)
            else:
                await self.login_reply(
                    chat_id,
                    "🔗 <b>Connect Pocket Option</b>\n\n"
                    "Connect your account to enable automated trading:\n\n"
                    "🌐 <b>Pair in Browser (Recommended)</b>\n"
                    "Pairs automatically with your active browser session using the <i>G-Bot Session Linker</i> extension. "
                    "Fast, seamless, and completely secure.\n\n"
                    "🔐 <b>Connect with SSID</b>\n"
                    "Direct token connection: paste your raw Pocket Option session token starting with <code>42[\"auth\",...]</code>. "
                    "Stored encrypted; message deleted immediately.",
                    self.login_markup(uid, is_admin=is_admin),
                )
        elif command in ("at_session", "at_" + "ssid"):
            choice = args.lower()
            if choice in ("demo", "real"):
                self.pending_session[uid] = (choice, time.monotonic() + SESSION_WAIT_SECONDS)
                await self.reply(chat_id, f"Now paste your {choice.title()} SSID (starts with 42[\"auth\",). "
                                 "It is deleted from the chat immediately.")
            else:
                await self.reply(chat_id, SESSION_PICK_TEXT, self.session_markup())
        elif command == "at_start":
            await c.start(uid)
            stats = await c.stats(uid)
            if stats.get("settings", {}).get("follow_signals", True):
                self._roster_add(uid)
            await self.reply(chat_id, f"Your bot is running in {str(stats.get('mode', 'demo')).upper()} mode.\n\n"
                             + settings_summary(stats.get("settings", {})))
        elif command == "at_stop":
            self._roster_discard(uid)
            await self.reply(chat_id, "Stopping… open trades are allowed to finish first.")
            await c.stop(uid)
            await self.reply(chat_id, "Your bot is stopped.")
        elif command == "at_stats":
            stats_data = await c.stats(uid)
            markup = {"inline_keyboard": [
                [{"text": "🔄 Refresh Stats", "callback_data": "at:stats"}],
                [{"text": "🔙 Back to Trading", "callback_data": "menu:trading"},
                 {"text": "🏠 Main Menu", "callback_data": "menu:main"}]
            ]}
            await self.reply(chat_id, stats_text(stats_data), markup=markup)
        elif command == "at_balance":
            bal_data = await c.balance(uid, fresh=True)
            markup = {"inline_keyboard": [
                [{"text": "🔄 Refresh Balance", "callback_data": "at:balance"}],
                [{"text": "🔙 Back to Account", "callback_data": "menu:account"},
                 {"text": "🏠 Main Menu", "callback_data": "menu:main"}]
            ]}
            await self.reply(chat_id, balance_text(bal_data), markup=markup)
        elif command == "at_set":
            await self._set(chat_id, uid, args)
        elif command == "at_live":
            if args.lower() != "confirm":
                await self.reply(chat_id, LIVE_WARNING, self.live_markup())
                return
            s = await c.update_settings(uid, {"mode": "live", "confirm_live": True})
            await self.reply(chat_id, "Live mode is on: trades now use REAL money.\n\n" + settings_summary(s))
        elif command == "at_demo":
            s = await c.update_settings(uid, {"mode": "demo"})
            await self.reply(chat_id, "Demo mode is on.\n\n" + settings_summary(s))
        elif command == "at_logout":
            self._roster_discard(uid)
            await c.revoke(uid)
            await self.reply(chat_id, "Your bot is stopped and your Pocket Option session was deleted. "
                             "Send /at_login to connect again.")
        elif command == "at_halt":
            await c.halt(uid)
            await self.reply(chat_id, "Auto-trading halted: no new trades for anyone until /at_resume.")
        elif command == "at_resume":
            await c.resume(uid)
            await self.reply(chat_id, "Auto-trading resumed.")
        elif command == "at_lab":
            raw = args.strip()
            if ":" in raw:
                tokens = [t.strip() for t in raw.split(":") if t.strip()]
            else:
                tokens = raw.split()
            sub = tokens[0].lower() if tokens else "menu"
            extra = tokens[1:]

            if sub == "stats":
                exp_id = extra[0] if extra else None
                data = await c.get_lab_stats(exp_id, admin_uid=uid)
                actual = data.get("actual", {})
                exp_info = data.get("experiment")
                title = "🧪 <b>Strategy Laboratory · Statistics</b>"
                if exp_info:
                    title += f" (Exp: <code>{html.escape(exp_info.get('name', exp_info.get('id', '')))}</code>)"
                lines = [
                    title,
                    "",
                    f"<b>Total Actual Trades:</b> {actual.get('total_trades', 0)}",
                    f"<b>Settled:</b> {actual.get('settled_trades', 0)} | <b>Open:</b> {actual.get('open_trades', 0)} | <b>Failed:</b> {actual.get('failed_trades', 0)}",
                    f"<b>Wins:</b> {actual.get('wins', 0)} | <b>Losses:</b> {actual.get('losses', 0)} | <b>Draws:</b> {actual.get('draws', 0)}",
                    f"<b>Win Rate:</b> {actual.get('win_rate') or 0.0:.1f}%",
                    f"<b>Net P&amp;L:</b> ${actual.get('net_pnl', 0.0):+.2f}",
                    f"<b>Max Drawdown:</b> ${actual.get('max_drawdown', 0.0):.2f}",
                    f"<b>Longest Streaks:</b> 🏆 {actual.get('longest_win_streak', 0)}W | ⚠️ {actual.get('longest_loss_streak', 0)}L",
                    f"<b>Avg Execution Latency:</b> {actual.get('avg_execution_latency_ms', 0.0):.1f} ms",
                ]
                timing = actual.get("timing")
                if timing and isinstance(timing, dict) and timing.get("count", 0) > 0:
                    lines.append(f"<b>Latency Breakdown:</b> Risk {timing.get('avg_risk_latency_ms', 0.0):.1f}ms | Order {timing.get('avg_order_latency_ms', 0.0):.1f}ms")

                by_mode = actual.get("by_mode", {})
                if by_mode:
                    lines.append("")
                    lines.append("<b>By Execution Mode:</b>")
                    for m_name, b in by_mode.items():
                        lines.append(f"  • {m_name.upper()}: {b.get('trades', 0)} trades, {b.get('wins', 0)}W-{b.get('losses', 0)}L ({b.get('win_rate') or 0}%), ${b.get('net_profit', 0):+.2f}")

                by_type = actual.get("by_trading_type", {})
                if by_type:
                    lines.append("")
                    lines.append("<b>By Trading Type:</b>")
                    for t_name, b in by_type.items():
                        lines.append(f"  • {t_name.title()}: {b.get('trades', 0)} trades, {b.get('wins', 0)}W-{b.get('losses', 0)}L ({b.get('win_rate') or 0}%), ${b.get('net_profit', 0):+.2f}")

                exp_suffix = f":{exp_id}" if exp_id else ""
                markup = {
                    "inline_keyboard": [
                        [{"text": "👁️ Shadow Stats", "callback_data": f"lab:shadow{exp_suffix}"},
                         {"text": "🔄 Refresh", "callback_data": f"lab:stats{exp_suffix}"}],
                        [{"text": "🧪 Lab Menu", "callback_data": "lab:menu"},
                         {"text": "🏠 Main Menu", "callback_data": "menu:main"}]
                    ]
                }
                await self.reply(chat_id, "\n".join(lines), markup=markup, parse_mode="HTML")

            elif sub == "shadow":
                exp_id = extra[0] if extra else None
                data = await c.get_lab_stats(exp_id, admin_uid=uid)
                shadow = data.get("shadow", {})
                lines = [
                    "👁️ <b>Strategy Laboratory · Shadow Tracking</b>",
                    "<i>Hypothetical opposite trades (zero broker orders, zero balance impact)</i>",
                    "",
                    f"<b>Total Shadow Records:</b> {shadow.get('total_records', 0)}",
                    f"<b>Settled:</b> {shadow.get('settled_records', 0)}",
                    f"<b>Hypothetical Wins:</b> {shadow.get('wins', 0)}",
                    f"<b>Hypothetical Losses:</b> {shadow.get('losses', 0)}",
                    f"<b>Draws:</b> {shadow.get('draws', 0)}",
                    f"<b>Incomplete (Missing Data):</b> {shadow.get('incomplete', 0)}",
                    f"<b>Hypothetical Win Rate:</b> {shadow.get('hypothetical_win_rate') or 0.0:.1f}%",
                ]
                exp_suffix = f":{exp_id}" if exp_id else ""
                markup = {
                    "inline_keyboard": [
                        [{"text": "📊 Actual Stats", "callback_data": f"lab:stats{exp_suffix}"},
                         {"text": "🔄 Refresh", "callback_data": f"lab:shadow{exp_suffix}"}],
                        [{"text": "🧪 Lab Menu", "callback_data": "lab:menu"},
                         {"text": "🏠 Main Menu", "callback_data": "menu:main"}]
                    ]
                }
                await self.reply(chat_id, "\n".join(lines), markup=markup, parse_mode="HTML")

            elif sub == "reset":
                if extra and extra[0].lower() == "confirm":
                    exp_id = extra[1] if len(extra) > 1 else None
                    res = await c.reset_lab_stats(exp_id, admin_uid=uid)
                    ts = res.get("stats_baseline_at", "")
                    if isinstance(ts, (int, float)):
                        ts = datetime.fromtimestamp(ts, timezone.utc).isoformat()
                    ts_info = f" at <code>{html.escape(ts)}</code>" if ts else ""
                    text = (
                        "🔄 <b>Statistics Baseline Reset</b>\n\n"
                        f"New baseline established{ts_info}.\n"
                        "• <b>Historical trade records are permanently preserved</b> in the database.\n"
                        "• Reporting metrics will calculate from this new baseline timestamp forward."
                    )
                    exp_suffix = f":{exp_id}" if exp_id else ""
                    markup = {
                        "inline_keyboard": [
                            [{"text": "📊 View Stats", "callback_data": f"lab:stats{exp_suffix}"},
                             {"text": "🧪 Lab Menu", "callback_data": "lab:menu"}]
                        ]
                    }
                    await self.reply(chat_id, text, markup=markup, parse_mode="HTML")
                else:
                    exp_id = extra[0] if extra else None
                    exp_suffix = f":{exp_id}" if exp_id else ""
                    text = (
                        "⚠️ <b>Reset Statistics Reporting Baseline?</b>\n\n"
                        "This will establish a new baseline timestamp for all Strategy Laboratory performance calculations.\n\n"
                        "• <b>Historical trade records will NOT be deleted</b> (they remain safely stored in the database).\n"
                        "• Win rate, trade counts, P&amp;L, and streak counters will reset relative to the new baseline.\n\n"
                        "Are you sure you want to proceed?"
                    )
                    markup = {
                        "inline_keyboard": [
                            [{"text": "⚠️ Confirm Reset", "callback_data": f"lab:reset:confirm{exp_suffix}"},
                             {"text": "❌ Cancel", "callback_data": "lab:menu"}]
                        ]
                    }
                    await self.reply(chat_id, text, markup=markup, parse_mode="HTML")

            elif sub in ("experiments", "exps"):
                exps = await c.list_lab_experiments(admin_uid=uid)
                if not exps:
                    text = (
                        "🧪 <b>Strategy Laboratory · Experiments</b>\n\n"
                        "No saved experiments found in the laboratory.\n\n"
                        "<i>Note: Experiments can be created via the backend API or run with:</i>\n"
                        "<code>/at_lab start &lt;experiment_id&gt;</code>"
                    )
                    markup = {
                        "inline_keyboard": [
                            [{"text": "🔄 Refresh", "callback_data": "lab:experiments"},
                             {"text": "🧪 Lab Menu", "callback_data": "lab:menu"}]
                        ]
                    }
                else:
                    lines = ["🧪 <b>Strategy Laboratory · Experiments</b>\n"]
                    btn_rows = []
                    for e in exps:
                        eid = e.get("id", "")
                        ename = e.get("name", eid)
                        status = e.get("status", "stopped")
                        badge = "🟢" if status == "running" else ("🟡" if status == "paused" else "⚪")
                        lines.append(f"{badge} <b>{html.escape(ename)}</b> (<code>{html.escape(eid)}</code>)")
                        lines.append(f"   Mode: {e.get('mode', 'normal')} | Type: {e.get('trading_type', 'fixed')} | Status: {status}")
                        if status == "running":
                            btn_rows.append([
                                {"text": f"⏸️ Pause {eid[:12]}", "callback_data": f"lab:pause:{eid}"},
                                {"text": f"⏹️ Stop {eid[:12]}", "callback_data": f"lab:stop:{eid}"}
                            ])
                        elif status == "paused":
                            btn_rows.append([
                                {"text": f"▶️ Resume {eid[:12]}", "callback_data": f"lab:start:{eid}"},
                                {"text": f"⏹️ Stop {eid[:12]}", "callback_data": f"lab:stop:{eid}"}
                            ])
                        else:
                            btn_rows.append([
                                {"text": f"▶️ Start {eid[:12]}", "callback_data": f"lab:start:{eid}"}
                            ])
                    btn_rows.append([
                        {"text": "🔄 Refresh", "callback_data": "lab:experiments"},
                        {"text": "🧪 Lab Menu", "callback_data": "lab:menu"}
                    ])
                    markup = {"inline_keyboard": btn_rows}
                    text = "\n".join(lines)
                await self.reply(chat_id, text, markup=markup, parse_mode="HTML")

            elif sub == "start":
                exp_id = extra[0] if extra else None
                if not exp_id:
                    text = (
                        "⚠️ <b>Experiment ID Required</b>\n\n"
                        "Usage: <code>/at_lab start &lt;experiment_id&gt;</code>\n\n"
                        "<i>Note: Experimental trading strictly requires an active, verified Demo account.</i>"
                    )
                    markup = {
                        "inline_keyboard": [
                            [{"text": "🧪 View Experiments", "callback_data": "lab:experiments"},
                             {"text": "🧪 Lab Menu", "callback_data": "lab:menu"}]
                        ]
                    }
                    await self.reply(chat_id, text, markup=markup, parse_mode="HTML")
                    return
                res = await c.start_lab_experiment(exp_id, admin_uid=uid)
                text = (
                    f"▶️ <b>Experiment Started:</b> <code>{html.escape(res.get('name', exp_id))}</code>\n\n"
                    f"<b>Experiment ID:</b> <code>{html.escape(exp_id)}</code>\n"
                    f"<b>Execution Mode:</b> {str(res.get('mode', 'normal')).upper()}\n"
                    f"<b>Trading Type:</b> {str(res.get('trading_type', 'fixed')).title()}\n"
                    f"<b>Verified Expiry:</b> {res.get('expiry_seconds', 60)}s\n"
                    f"<b>Shadow Tracking:</b> {'Enabled' if res.get('shadow_enabled') else 'Disabled'}\n"
                    f"<b>Status:</b> 🟢 Running (Demo-only)"
                )
                markup = {
                    "inline_keyboard": [
                        [{"text": "⏸️ Pause", "callback_data": f"lab:pause:{exp_id}"},
                         {"text": "⏹️ Stop", "callback_data": f"lab:stop:{exp_id}"}],
                        [{"text": "📊 Stats", "callback_data": f"lab:stats:{exp_id}"},
                         {"text": "🧪 Lab Menu", "callback_data": "lab:menu"}]
                    ]
                }
                await self.reply(chat_id, text, markup=markup, parse_mode="HTML")

            elif sub == "pause":
                exp_id = extra[0] if extra else None
                if not exp_id:
                    text = (
                        "⚠️ <b>Experiment ID Required</b>\n\n"
                        "Usage: <code>/at_lab pause &lt;experiment_id&gt;</code>"
                    )
                    markup = {
                        "inline_keyboard": [
                            [{"text": "🧪 View Experiments", "callback_data": "lab:experiments"},
                             {"text": "🧪 Lab Menu", "callback_data": "lab:menu"}]
                        ]
                    }
                    await self.reply(chat_id, text, markup=markup, parse_mode="HTML")
                    return
                res = await c.pause_lab_experiment(exp_id, admin_uid=uid)
                text = (
                    f"⏸️ <b>Experiment Paused:</b> <code>{html.escape(exp_id)}</code>\n\n"
                    "Experimental trading rules are temporarily suspended. "
                    "Any currently open broker positions will settle normally."
                )
                markup = {
                    "inline_keyboard": [
                        [{"text": "▶️ Resume", "callback_data": f"lab:start:{exp_id}"},
                         {"text": "⏹️ Stop", "callback_data": f"lab:stop:{exp_id}"}],
                        [{"text": "🧪 Lab Menu", "callback_data": "lab:menu"}]
                    ]
                }
                await self.reply(chat_id, text, markup=markup, parse_mode="HTML")

            elif sub == "stop":
                if extra and extra[0].lower() == "confirm":
                    exp_id = extra[1] if len(extra) > 1 else None
                    if not exp_id:
                        await self.reply(chat_id, "Usage: <code>/at_lab stop &lt;experiment_id&gt;</code>", parse_mode="HTML")
                        return
                    res = await c.stop_lab_experiment(exp_id, admin_uid=uid)
                    text = (
                        f"⏹️ <b>Experiment Stopped:</b> <code>{html.escape(exp_id)}</code>\n\n"
                        "Experimental trading deactivated. The trading worker has been returned to standard baseline settings."
                    )
                    markup = {
                        "inline_keyboard": [
                            [{"text": "📊 View Stats", "callback_data": f"lab:stats:{exp_id}"},
                             {"text": "🧪 Lab Menu", "callback_data": "lab:menu"}]
                        ]
                    }
                    await self.reply(chat_id, text, markup=markup, parse_mode="HTML")
                else:
                    exp_id = extra[0] if extra else None
                    if not exp_id:
                        text = (
                            "⚠️ <b>Experiment ID Required</b>\n\n"
                            "Usage: <code>/at_lab stop &lt;experiment_id&gt;</code>"
                        )
                        markup = {
                            "inline_keyboard": [
                                [{"text": "🧪 View Experiments", "callback_data": "lab:experiments"},
                                 {"text": "🧪 Lab Menu", "callback_data": "lab:menu"}]
                            ]
                        }
                        await self.reply(chat_id, text, markup=markup, parse_mode="HTML")
                        return
                    text = (
                        f"⚠️ <b>Stop Experiment:</b> <code>{html.escape(exp_id)}</code>?\n\n"
                        "Stopping will immediately deactivate experimental trading and revert your worker to baseline settings.\n\n"
                        "Are you sure you want to stop this experiment?"
                    )
                    markup = {
                        "inline_keyboard": [
                            [{"text": "⏹️ Confirm Stop", "callback_data": f"lab:stop:confirm:{exp_id}"},
                             {"text": "❌ Cancel", "callback_data": "lab:menu"}]
                        ]
                    }
                    await self.reply(chat_id, text, markup=markup, parse_mode="HTML")

            else:
                text = (
                    "🧪 <b>Strategy Laboratory &amp; Experiment Manager</b>\n\n"
                    "Advanced execution regimes, reverse &amp; shadow modes, and experimental analysis.\n\n"
                    "<b>Commands:</b>\n"
                    "• <code>/at_lab stats [id]</code> — Actual trade statistics &amp; breakdown\n"
                    "• <code>/at_lab shadow [id]</code> — Shadow hypothetical tracking stats\n"
                    "• <code>/at_lab reset [id]</code> — Reset statistics reporting baseline\n"
                    "• <code>/at_lab experiments</code> — View and manage saved experiments\n"
                    "• <code>/at_lab start &lt;id&gt;</code> — Start experiment (Demo-only)\n"
                    "• <code>/at_lab pause &lt;id&gt;</code> — Pause active experiment\n"
                    "• <code>/at_lab stop &lt;id&gt;</code> — Stop active experiment\n"
                )
                markup = {
                    "inline_keyboard": [
                        [{"text": "📊 Actual Stats", "callback_data": "lab:stats"},
                         {"text": "👁️ Shadow Stats", "callback_data": "lab:shadow"}],
                        [{"text": "🧪 Experiments", "callback_data": "lab:experiments"},
                         {"text": "🔄 Reset Stats", "callback_data": "lab:reset"}],
                        [{"text": "🔄 Refresh", "callback_data": "lab:refresh"},
                         {"text": "🔙 Back", "callback_data": "menu:main"}]
                    ]
                }
                await self.reply(chat_id, text, markup=markup, parse_mode="HTML")

    async def _set(self, chat_id: int, uid: int, args: str) -> None:
        parts = args.split()
        if len(parts) != 2:
            current = await self.client.settings(uid)  # type: ignore[union-attr]
            await self.reply(chat_id, settings_summary(current) + "\n\n" + SET_MENU_TEXT, settings_menu_markup())
            return
        name, raw = parts[0].lower(), parts[1]
        if name not in SETTINGS:
            await self.reply(chat_id, f"Unknown setting '{name[:20]}'.\n\n" + SET_USAGE)
            return
        field, kind = SETTINGS[name]
        if kind is str:
            mode = STAKE_MODE_WORDS.get(raw.lower())
            if mode is None:
                await self.reply(chat_id, "Use '/at_set stake_mode fixed' or '/at_set stake_mode martingale'.")
                return
            s = await self.client.update_settings(uid, {field: mode})  # type: ignore[union-attr]
            await self.reply(chat_id, f"Saved: stake_mode = {mode}.\n\n" + settings_summary(s))
            return
        if kind is bool:
            word = raw.lower()
            if word not in ON_WORDS | OFF_WORDS:
                await self.reply(chat_id, f"Use '/at_set {name} on' or '/at_set {name} off'.")
                return
            s = await self.client.update_settings(uid, {field: word in ON_WORDS})  # type: ignore[union-attr]
            await self.reply(chat_id, f"Saved: {name} = {'on' if word in ON_WORDS else 'off'}.\n\n" + settings_summary(s))
            return
        try:
            value = kind(raw)
            if not math.isfinite(value):
                raise ValueError
        except ValueError:
            await self.reply(chat_id, f"'{raw[:20]}' isn't a valid {'whole ' if kind is int else ''}number for {name}.")
            return
        if field == "expiry_seconds" and value != 60:
            await self.reply(chat_id, "Expiry is fixed at 60 seconds (1 minute).")
            return
        if field == "stake" and value < 1.0:
            await self.reply(chat_id, "Stake must be at least $1.00.")
            return
        if field == "base_stake" and value < 1.0:
            await self.reply(chat_id, "Base stake must be at least $1.00.")
            return
        s = await self.client.update_settings(uid, {field: value})  # type: ignore[union-attr]
        await self.reply(chat_id, f"Saved: {name} = {_num(value)}.\n\n" + settings_summary(s))
