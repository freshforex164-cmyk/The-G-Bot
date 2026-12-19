"""Hierarchical Telegram presentation; shared transport and delivery remain in telegram_core."""
from __future__ import annotations

import asyncio
import html
import logging
import os
import json
import time
from pathlib import Path
import urllib.error
import urllib.request
import urllib.parse
import uuid
from collections.abc import Mapping
from typing import Any

import telegram_core as core
from asset_recommendations import recommended_symbols
from autotrade_commands import ALL_COMMANDS, AUTOTRADE_ADMIN_COMMANDS
from help_centre import HELP_HOME_TEXT, HELP_TOPICS, help_home_keyboard, help_topic_keyboard, render_help_home, render_help_topic
from lab_diagnostics import scope as lab_scope, event as lab_event, callback as lab_callback
from market_assets import CATALOG, CATEGORIES
from notifications import TelegramSendError

SubscriberFanoutNotifier = core.SubscriberFanoutNotifier
TelegramPollingService = core.TelegramPollingService
_stop_balance_text = core._stop_balance_text
AutotradeError = getattr(core, 'AutotradeError', Exception)
configured_timezone = core.configured_timezone
COMMAND_REPLY_COOLDOWN_SECONDS = core.COMMAND_REPLY_COOLDOWN_SECONDS
PUBLIC_COMMANDS = [
    {"command": "start", "description": "Open G-Bot main menu"},
    {"command": "login", "description": "Connect Pocket Option account"},
    {"command": "help", "description": "Interactive Help Centre"},
    {"command": "stop", "description": "Stop signals and auto-trading"},
]
ADMIN_ONLY_COMMANDS = core.ADMIN_ONLY_COMMANDS | {"at_halt", "at_resume", "at_lab"}
ADMIN_COMMANDS = PUBLIC_COMMANDS + core.ADMIN_COMMANDS[len(core.PUBLIC_COMMANDS):] + AUTOTRADE_ADMIN_COMMANDS


MENU_PARENTS: dict[str, str] = {
    "account": "main",
    "trading": "main",
    "trading:status": "trading",
    "trading:stats": "trading",
    "signals": "trading",
    "signals:prefs": "trading",
    "autotrade": "trading",
    "assets_signals": "main",
    "assets": "assets_signals",
    "autoselect": "assets_signals",
    "assets:current": "assets_signals",
    "wallet": "main",
    "tokens": "wallet",
    "tokens:packages": "tokens",
    "tokens:history": "tokens",
    "referrals": "wallet",
    "settings_help": "main",
    "settings": "settings_help",
    "help": "settings_help",
    "admin:menu": "main",
    "admin:ssid": "admin:menu",
    "admin:controls": "admin:menu",
    "lab:menu": "admin:menu",
    "at_step:account": "main",
    "at_step:stake": "at_step:account",
    "at_step:mode": "at_step:stake",
    "at_step:confirm": "at_step:mode",
    "at_step:review": "at_step:mode",
}
SUPPORT_TELEGRAM_URL = os.environ.get("SUPPORT_TELEGRAM_URL", "").strip() or "https://t.me/Goodness_Forex1"
WELCOME_TEXT = "<b>G-Bot · Goodness AI Trader</b>\nClosed 1-minute price-action signals. Choose your next action."
logger = logging.getLogger("gbot.navigation")
HELP_TEXT = ("<b>Support / Help</b>\n"
             "1. Tap <b>Choose Assets</b>, pick a group, then an asset.\n"
             "2. Tap <b>Signals</b> to get trade alerts, or <b>Auto Trade</b> to let G-Bot trade for you.\n"
             "3. For Auto Trade: pick Demo or Real, log in (or paste your SSID), choose an amount and a mode, "
             "then tap <b>Start Auto Trade</b>.\n\n"
             "<b>Fixed</b>: same amount every trade. <b>Martingale</b>: after a loss the next trade is 2x, "
             "then 4x, then back to your amount (needs $20+ balance).\n"
             "Signals use closed 1-minute candles and 1-minute expiry. Payouts may vary.\n"
             "Trading carries risk. Practise on Demo first.")
WELCOME_IMAGE_PATH = Path(__file__).resolve().parent / "assets" / "welcome.jpg"


def configured_admin_ids(primary: int | None = None) -> frozenset[int]:
    values = {primary} if primary is not None else set()
    for raw in os.environ.get("ADMIN_IDS", "").split(","):
        if raw.strip():
            try:
                values.add(int(raw.strip()))
            except ValueError:
                raise ValueError("ADMIN_IDS must be comma-separated Telegram user IDs.") from None
    return frozenset(values)


def keyboard(*rows: list[tuple[str, str]]) -> dict[str, Any]:
    inline = []
    for row in rows:
        r = []
        for text, data in row:
            if data.startswith("url:"):
                r.append({"text": text, "url": data.removeprefix("url:")})
            else:
                r.append({"text": text, "callback_data": data})
        inline.append(r)
    return {"inline_keyboard": inline}


class TelegramBotClient(core.TelegramBotClient):
    """Remembers the newest bot message per chat so menus can tell when they were pushed up."""

    def _note_sent(self, chat_id, result):
        message_id = result.get("message_id") if isinstance(result, Mapping) else None
        if isinstance(message_id, int):
            try:
                seen = self.__dict__.setdefault("last_sent_message_id", {})
                key = int(chat_id)
                seen[key] = max(seen.get(key, 0), message_id)
            except (TypeError, ValueError):
                pass
        return result

    async def send_message(self, chat_id, text, **kwargs):
        return self._note_sent(chat_id, await super().send_message(chat_id, text, **kwargs))

    async def send_photo(self, chat_id, photo, caption, *, reply_markup=None):
        payload = {"chat_id": chat_id, "caption": caption, "parse_mode": "HTML",
                   "reply_markup": reply_markup or {}}
        if isinstance(photo, Path):
            result = await asyncio.to_thread(self._upload_photo_sync, photo, payload)
        else:
            result = await self.call("sendPhoto", {**payload, "photo": photo})
        return self._note_sent(chat_id, result)

    def _upload_photo_sync(self, photo, payload):
        """Upload the bundled JPEG; no external asset host or working directory needed."""
        boundary = "gbot-" + uuid.uuid4().hex
        try:
            parts = []
            for name, value in payload.items():
                value = json.dumps(value) if isinstance(value, dict) else str(value)
                parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"'
                              f'\r\n\r\n{value}\r\n').encode())
            parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; '
                          'filename="welcome.jpg"\r\nContent-Type: image/jpeg\r\n\r\n').encode())
            parts.extend([photo.read_bytes(), f'\r\n--{boundary}--\r\n'.encode()])
            request = urllib.request.Request(
                f"https://api.telegram.org/bot{self._token}/sendPhoto", data=b"".join(parts),
                headers={"Content-Type": f"multipart/form-data; boundary={boundary}",
                         "Accept": "application/json"}, method="POST")
            with self._opener(request, timeout=self.request_timeout) as response:
                status = response.getcode()
                body = response.read()
        except urllib.error.HTTPError as exc:
            core.TelegramNotifier._raise_api_error(exc.code, exc.read())
            raise TelegramSendError("Telegram photo upload failed.") from None
        except Exception as exc:
            raise TelegramSendError(f"Telegram photo upload failed ({type(exc).__name__}).") from None
        try:
            result = json.loads(body.decode())
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise TelegramSendError("Telegram returned an unreadable photo response.") from None
        if not isinstance(result, dict):
            raise TelegramSendError("Telegram returned an unexpected photo response.")
        if not 200 <= status < 300 or not result.get("ok"):
            core.TelegramNotifier._raise_api_error(status, body)
        return result.get("result")

    async def edit_message_caption(self, chat_id, message_id, caption, *, reply_markup=None):
        return await self.call("editMessageCaption", {"chat_id": chat_id, "message_id": message_id,
                    "caption": caption, "parse_mode": "HTML", "reply_markup": reply_markup or {}})

    async def register_commands(self, admin_id, *, extra_public=None, extra_admin=None):
        # Public users get a single entry point; admin scopes never leak into the default scope.
        await self.call("setMyCommands", {"commands": PUBLIC_COMMANDS, "scope": {"type": "default"}})
        ids = configured_admin_ids(int(admin_id))
        for uid in ids:
            await self.call("setMyCommands", {"commands": ADMIN_COMMANDS,
                                             "scope": {"type": "chat", "chat_id": uid}})


class TelegramCommandHandler(core.TelegramCommandHandler):
    def __init__(
        self,
        *args,
        token_service: Any = None,
        payment_service: Any = None,
        referral_service: Any = None,
        entitlement_service: Any = None,
        **kwargs
    ):
        super().__init__(*args, **kwargs)
        self.admin_ids = configured_admin_ids(self.admin_id)
        self._photo_menus: set[int] = set()
        self._menu_context: dict[int, str] = {}
        self._last_incoming_message_id: dict[int, int] = {}
        self._asset_selection_mode: dict[int, str] = {}
        self._token_service = token_service
        self._payment_service = payment_service
        self._referral_service = referral_service
        self._entitlement_service = entitlement_service

    @property
    def referral_service(self) -> Any:
        if getattr(self, "_referral_service", None) is None:
            try:
                from referrals.config import load_referral_config
                from referrals.repository import PostgresReferralRepository, InMemoryReferralRepository
                from referrals.service import ReferralService
                import os
                db_url = os.environ.get("DATABASE_URL", "").strip()
                if db_url and hasattr(getattr(self, "subscribers", None), "_pool"):
                    repo = PostgresReferralRepository(self.subscribers._pool)
                else:
                    repo = InMemoryReferralRepository()
                self._referral_service = ReferralService(repo, self.token_service, load_referral_config())
            except Exception as exc:
                from referrals.config import load_referral_config
                from referrals.repository import InMemoryReferralRepository
                from referrals.service import ReferralService
                self._referral_service = ReferralService(InMemoryReferralRepository(), self.token_service, load_referral_config())
        return self._referral_service

    @property
    def payment_service(self) -> Any:
        if getattr(self, "_payment_service", None) is None:
            try:
                from payments.config import load_payment_config
                from payments.paystack import PaystackPaymentProvider
                from payments.repository import PostgresPaymentRepository, InMemoryPaymentRepository
                from payments.service import PaymentService
                import os
                db_url = os.environ.get("DATABASE_URL", "").strip()
                if db_url and hasattr(getattr(self, "subscribers", None), "_pool"):
                    repo = PostgresPaymentRepository(self.subscribers._pool)
                else:
                    repo = InMemoryPaymentRepository()
                cfg = load_payment_config()
                self._payment_service = PaymentService(
                    PaystackPaymentProvider(cfg), repo, self.token_service, cfg, referral_service=self.referral_service
                )
            except Exception as exc:
                from payments.config import load_payment_config
                from payments.paystack import PaystackPaymentProvider
                from payments.repository import InMemoryPaymentRepository
                from payments.service import PaymentService
                cfg = load_payment_config()
                self._payment_service = PaymentService(
                    PaystackPaymentProvider(cfg), InMemoryPaymentRepository(), self.token_service, cfg, referral_service=self.referral_service
                )
        return self._payment_service

    @property
    def entitlement_service(self) -> Any:
        if getattr(self, "_entitlement_service", None) is None:
            try:
                from entitlements.config import load_entitlement_config
                from entitlements.repository import PostgresEntitlementRepository, InMemoryEntitlementRepository
                from entitlements.service import EntitlementService
                import os
                db_url = os.environ.get("DATABASE_URL", "").strip()
                if db_url and hasattr(getattr(self, "subscribers", None), "_pool"):
                    repo = PostgresEntitlementRepository(self.subscribers._pool)
                else:
                    repo = InMemoryEntitlementRepository()
                self._entitlement_service = EntitlementService(repo, self.token_service, load_entitlement_config())
            except Exception as exc:
                from entitlements.config import load_entitlement_config
                from entitlements.repository import InMemoryEntitlementRepository
                from entitlements.service import EntitlementService
                self._entitlement_service = EntitlementService(InMemoryEntitlementRepository(), self.token_service, load_entitlement_config())
        return self._entitlement_service

    @property
    def token_service(self) -> Any:
        if getattr(self, "_token_service", None) is None:
            try:
                from tokens.service import TokenService
                from tokens.repository import PostgresTokenRepository, InMemoryTokenRepository
                import os
                db_url = os.environ.get("DATABASE_URL", "").strip()
                if db_url and hasattr(getattr(self, "subscribers", None), "_pool"):
                    repo = PostgresTokenRepository(self.subscribers._pool)
                else:
                    repo = InMemoryTokenRepository()
                self._token_service = TokenService(repo)
            except Exception:
                from tokens.service import TokenService
                from tokens.repository import InMemoryTokenRepository
                self._token_service = TokenService(InMemoryTokenRepository())
        return self._token_service

    def _main_keyboard(self, chat_id: int | None = None, sender_id: int | None = None):
        rows = [
            [("👤 Account", "menu:account"), ("📈 Trading", "menu:trading")],
            [("🎯 Assets & Signals", "menu:assets_signals")],
            [("💎 Wallet & Referrals", "menu:wallet"), ("⚙️ Settings & Help", "menu:settings_help")],
        ]
        if chat_id is not None and sender_id is not None and self._is_admin(sender_id, chat_id):
            rows.append([("🧪 Strategy Laboratory", "admin:menu")])
        return keyboard(*rows)

    def _keyboard(self, chat_id):
        return self._main_keyboard(chat_id)

    async def _get_user_status(self, chat_id: int) -> tuple[bool, str, str, bool, bool]:
        subscriber = self.subscribers.subscribers.get(chat_id)
        is_subscribed = bool(subscriber and subscriber.subscribed)
        asset_name = self._asset_name(subscriber) if subscriber else "Not selected"
        is_auto = self._is_auto(chat_id)
        is_returning = False
        conn_status = "Not Connected"

        if subscriber is not None:
            is_returning = True

        if self.autotrade_enabled and self.autotrade and self.autotrade.client:
            try:
                bal_data = None
                if hasattr(self.autotrade.client, "balance"):
                    try:
                        bal_data = await self.autotrade.client.balance(int(chat_id), fresh=False)
                    except Exception:
                        bal_data = None
                val = bal_data.get("balance") if isinstance(bal_data, dict) else None
                err = bal_data.get("error") if isinstance(bal_data, dict) else None
                if isinstance(val, (int, float)) and not isinstance(val, bool) and not err:
                    is_returning = True
                    kind_label = bal_data.get("account", "Demo").title()
                    conn_status = f"Connected ({kind_label} ✅ · ${val:,.2f})"
                    if getattr(self, "referral_service", None):
                        try:
                            await self.referral_service.qualify_and_reward_connection(
                                f"tg:{chat_id}", account_kind=bal_data.get("account", "demo"), balance=val
                            )
                        except Exception as exc:
                            logger.debug("Referral connection check skipped: %s", exc)
                else:
                    sessions = await self.autotrade.client.auth_status(int(chat_id))
                    connected_txt = self.autotrade.connected_text(sessions)
                    if connected_txt:
                        is_returning = True
                        conn_status = f"Connected ({connected_txt})"
                    elif err == "session_expired":
                        conn_status = "Session Expired ⚠️"
            except Exception:
                pass

        return is_returning, conn_status, asset_name, is_subscribed, is_auto

    async def _welcome_text_for_chat(self, chat_id: int) -> str:
        is_returning, conn_status, asset_name, is_subscribed, is_auto = await self._get_user_status(chat_id)
        if not is_returning:
            return (
                "<b>G-Bot · Goodness AI Trader</b> 🤖\n\n"
                "Welcome to G-Bot! Your professional algorithmic trading assistant for Pocket Option, "
                "analysing closed 1-minute candle price action.\n\n"
                "✨ <b>Core Features:</b>\n"
                "• 📊 <b>Signal Mode:</b> Real-time 1-minute BUY/SELL notifications.\n"
                "• 🤖 <b>Auto-Trade:</b> Automated execution on Demo or Real.\n"
                "• 🎯 <b>Auto-Select:</b> Scans & selects the best trend quality.\n"
                "• 🛡️ <b>Risk Protection:</b> Fixed Stake, Martingale (1x→2x→4x), Stop Balance.\n\n"
                "👉 <b>Getting Started:</b>\n"
                "1. Tap <b>🔗 Connect Account</b> below to link your Pocket Option account.\n"
                "2. Tap <b>📚 Help Centre</b> for interactive step-by-step guides.\n\n"
                "Choose an action from the menu below:"
            )
        return (
            "<b>G-Bot · Goodness AI Trader</b> 🤖\n\n"
            "Welcome back!\n\n"
            "📋 <b>Current Status:</b>\n"
            f"• <b>Account:</b> {conn_status}\n"
            f"• <b>Selected Asset:</b> {asset_name}\n"
            f"• <b>Signals:</b> {'Active 🟢' if is_subscribed else 'Paused ⚪'}\n"
            f"• <b>Auto-Trade:</b> {'Active 🟢' if is_auto else 'Idle ⚪'}\n\n"
            "Choose an action from the menu below:"
        )

    def _mode_keyboard(self, chat_id: int) -> dict[str, Any]:
        kb = super()._mode_keyboard(chat_id)
        rows = list(kb.get("inline_keyboard", []))
        has_main = any(b.get("callback_data") == "menu:main" for r in rows for b in r)
        if not has_main:
            rows.append([{"text": "🏠 Main Menu", "callback_data": "menu:main"}])
        return {"inline_keyboard": rows}

    @staticmethod
    def _selected_keyboard():
        return keyboard([("Change asset", "menu:assets"), ("Stop", "signals:stop")], [("Back", "menu:main")])

    @staticmethod
    def _categories_keyboard():
        rows = [[(category, f"assetcat:{index}")] for index, category in enumerate(CATEGORIES)]
        return keyboard(*rows, [("🏠 Main Menu", "menu:main")])

    def _is_menu_at_bottom(self, chat_id, message_id):
        """True while no signal, reply or user message has arrived below the menu."""
        sent = getattr(self.client, "last_sent_message_id", None)
        newest = sent.get(int(chat_id), 0) if isinstance(sent, dict) else 0
        return max(newest, self._last_incoming_message_id.get(int(chat_id), 0)) <= message_id

    async def _render_menu(self, chat_id, text, reply_markup, *, fresh=False):
        message_id = self.menu_message_ids.get(chat_id)
        if message_id is not None and (fresh or not self._is_menu_at_bottom(chat_id, message_id)):
            # The menu was pushed up (signals, replies) or the user typed a command: move it to the bottom.
            self.menu_message_ids.pop(chat_id, None)
            self._photo_menus.discard(chat_id)
            try:
                await self.client.delete_message(chat_id, message_id)
            except (TelegramSendError, AttributeError):
                pass
            message_id = None
        if message_id is not None:
            try:
                if chat_id in self._photo_menus:
                    await self.client.edit_message_caption(chat_id, message_id, text, reply_markup=reply_markup)
                else:
                    await self.client.edit_message_text(chat_id, message_id, text, reply_markup=reply_markup)
                return
            except (TelegramSendError, AttributeError) as exc:
                if "not modified" in str(exc):
                    return
                try:
                    await self.client.delete_message(chat_id, message_id)
                except (TelegramSendError, AttributeError):
                    pass
        self._photo_menus.discard(chat_id)
        await self._send_menu(chat_id, text, reply_markup)

    async def _send_referral_onboarding(self, chat_id: int, sender_id: int | None = None) -> None:
        old = self.menu_message_ids.pop(chat_id, None)
        self._photo_menus.discard(chat_id)
        if old is not None:
            try:
                await self.client.delete_message(chat_id, old)
            except (TelegramSendError, AttributeError):
                pass
        self._menu_context[chat_id] = "onboarding"
        if hasattr(self.subscribers, "ensure_registered"):
            await asyncio.to_thread(self.subscribers.ensure_registered, chat_id)

        text = (
            "🎁 <b>Welcome to G-Bot!</b> 🤖\n\n"
            "You have joined G-Bot through a referral invitation!\n\n"
            "✨ <b>100 Token Welcome Reward:</b>\n"
            "Both you and your referrer will each receive <b>100 Auto-Trade tokens</b> "
            "once your Pocket Option account is successfully connected and verified.\n\n"
            "👉 <b>How to get started:</b>\n"
            "1. <b>Don't have an account?</b> Tap <b>📝 Register on Pocket Option</b> below to create one.\n"
            "2. <b>Already have an account?</b> Tap <b>🔗 I Already Have an Account</b> to connect via browser pairing or SSID.\n\n"
            "<i>Registration through the link is encouraged but optional — connecting any valid Pocket Option account qualifies for the 100-token reward!</i>"
        )
        buttons = []
        reg_url = (
            os.environ.get("POCKET_OPTION_REGISTRATION_URL", "").strip()
            or getattr(self, "referral_link", None)
            or os.environ.get("REFERRAL_LINK", "").strip()
            or os.environ.get("POCKET_OPTION_AFFILIATE_URL", "").strip()
        )
        if reg_url:
            buttons.append([("📝 Register on Pocket Option", f"url:{reg_url}")])
        buttons.append([("🔗 I Already Have an Account", "at:pair")])
        buttons.append([("🏠 Main Menu", "menu:main")])
        kb = keyboard(*buttons)
        await self._send_menu(chat_id, text, kb)

    async def _restart_menu(self, chat_id, sender_id=None, notice=""):
        old = self.menu_message_ids.pop(chat_id, None)
        self._photo_menus.discard(chat_id)
        if old is not None:
            try:
                await self.client.delete_message(chat_id, old)
            except (TelegramSendError, AttributeError):
                pass
        self._menu_context[chat_id] = "main"
        welcome_text = (notice or "") + await self._welcome_text_for_chat(chat_id)
        if hasattr(self.subscribers, "ensure_registered"):
            await asyncio.to_thread(self.subscribers.ensure_registered, chat_id)
        kb = self._main_keyboard(chat_id, sender_id or chat_id)
        image_url = os.getenv("WELCOME_IMAGE_URL", "").strip()
        photo = image_url if image_url.startswith("https://") else WELCOME_IMAGE_PATH
        if callable(getattr(self.client, "send_photo", None)):
            try:
                result = await self.client.send_photo(chat_id, photo, welcome_text,
                                                      reply_markup=kb)
                message_id = result.get("message_id") if isinstance(result, Mapping) else None
                if isinstance(message_id, int):
                    self.menu_message_ids[chat_id] = message_id
                    self._photo_menus.add(chat_id)
                    return
            except TelegramSendError:
                logger.warning("Welcome image unavailable; opening text menu.")
        await self._send_menu(chat_id, welcome_text, kb)

    async def _show_category(self, chat_id, index_text, notice=""):
        try:
            index = int(index_text)
            if not 0 <= index < len(CATEGORIES):
                raise ValueError
            category = CATEGORIES[index]
        except (ValueError, TypeError):
            await self._show_categories(chat_id)
            return
        refresh = getattr(self.scanner, "refresh_asset_matches", None)
        broker = getattr(self.scanner, "broker", None)
        is_conn = getattr(broker, "is_connected", False) if broker else False
        connected = bool(is_conn() if callable(is_conn) else is_conn)
        try:
            if connected and callable(refresh):
                matches = await asyncio.wait_for(refresh(), timeout=3.0)
            else:
                matches = self._asset_matches()
        except Exception:
            matches = self._asset_matches()
        payouts = await self._live_payouts()
        pairs = getattr(self.scanner, "pairs", {})
        cache = getattr(self.scanner, "recommendations", None)
        recommended = cache.update(pairs, time.time()) if cache is not None else recommended_symbols(pairs, time.time())
        buttons = []
        for asset in CATALOG:
            live = matches.get(asset.id)
            if asset.category != category or live is None or not live.is_open:
                continue
            payout = payouts.get(live.symbol)
            if payout is not None and payout <= 0:
                continue
            label = asset.name + (f" · {payout:g}%" if payout is not None else "")
            if live.symbol in recommended:
                label = "💎 " + label
            buttons.append((label, f"asset:{asset.id}"))
        rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
        rows.append([("Back", "menu:assets"), ("🏠 Main Menu", "menu:main")])
        text = f"{notice}<b>{html.escape(category)}</b>"
        if not buttons:
            broker = getattr(self.scanner, "broker", None)
            is_conn = getattr(broker, "is_connected", False) if broker else False
            connected = bool(is_conn() if callable(is_conn) else is_conn)
            if not connected:
                text += " — feed connecting (reconnecting in background).\n\n⚠️ <i>Market data is currently offline. Please wait or check broker connection.</i>"
            else:
                text += " — no open assets in this category right now."
        else:
            text += " — choose an asset:"
        if any(live.symbol in recommended and live.is_open and live.category == category
               and payouts.get(live.symbol, 1) > 0 for live in matches.values()):
            text += "\n💎 Recommended · cleaner recent patterns, not a guarantee."
        await self._render_menu(chat_id, text, keyboard(*rows))

    async def wait_idle(self) -> None:
        await super().wait_idle()
        while getattr(self, "_nav_tasks", None):
            await asyncio.gather(*tuple(self._nav_tasks), return_exceptions=True)

    def _is_admin(self, sender_id, chat_id):
        allowed_chat = str(chat_id) == str(self.admin_chat_id) if self.admin_chat_id is not None else chat_id == sender_id
        return sender_id in self.admin_ids and allowed_chat

    async def _handle_update(self, update):
        incoming = update.get("message")
        if isinstance(incoming, Mapping) and isinstance(incoming.get("message_id"), int):
            chat_id = self._update_chat_id(update)
            if chat_id is not None:
                self._last_incoming_message_id[int(chat_id)] = incoming["message_id"]
            text = str(incoming.get("text", "")).strip()
            if text.startswith("/start"):
                parts = text.split(maxsplit=1)
                if len(parts) > 1 and parts[1].strip().startswith("ref"):
                    ref_payload = parts[1].strip()
                    sender = incoming.get("from", {})
                    sender_id = sender.get("id") or chat_id
                    uid_int = int(sender_id)
                    is_existing = hasattr(self.subscribers, "subscribers") and uid_int in self.subscribers.subscribers
                    if sender_id and getattr(self, "referral_service", None):
                        try:
                            ok, reason = await self.referral_service.register_referral(
                                f"tg:{sender_id}", ref_payload, is_existing_user=is_existing
                            )
                            if ok:
                                await self._send_referral_onboarding(chat_id, sender_id)
                                return
                            else:
                                await self._restart_menu(chat_id, sender_id, notice=f"ℹ️ <i>{reason}</i>\n\n")
                                return
                        except Exception as exc:
                            logger.warning("Referral registration error: %s", exc)
        callback = update.get("callback_query")
        if isinstance(callback, Mapping):
            chat_id = self._update_chat_id(update)
            if chat_id is None:
                return
            sender = callback.get("from", {})
            sender_id = sender.get("id") if isinstance(sender, Mapping) else None
            message = callback.get("message", {})
            message_id = message.get("message_id") if isinstance(message, Mapping) else None
            known = self.menu_message_ids.get(chat_id)
            if known is None and isinstance(message_id, int):
                self.menu_message_ids[chat_id] = known = message_id   # adopt the menu after a restart
            if message_id != known:
                logger.debug("Ignoring stale callback from message %s (active: %s)", message_id, known)
                callback_id = callback.get("id")
                if callback_id is not None:
                    try:
                        await self.client.answer_callback(str(callback_id))
                    except TelegramSendError:
                        pass
                return
            data = str(callback.get("data", ""))

            # Admin authorization check: strictly block unauthorized callbacks
            if data.startswith("admin:") or data == "lab" or data.startswith("lab:"):
                callback_id = callback.get("id")
                if callback_id is not None:
                    try:
                        await self.client.answer_callback(str(callback_id))
                    except TelegramSendError:
                        pass
                if not self._is_admin(sender_id, chat_id):
                    logger.warning("Unauthorized admin callback %s from sender %s in chat %s", data, sender_id, chat_id)
                    return

            if data.startswith("admin:"):
                callback_id = callback.get("id")
                if callback_id is not None:
                    try:
                        await self.client.answer_callback(str(callback_id))
                    except TelegramSendError:
                        pass
                action = data.removeprefix("admin:")
                if action == "menu":
                    task = asyncio.create_task(self._navigate_locked(chat_id, "admin:menu", sender_id))
                elif action == "ssid":
                    task = asyncio.create_task(self._navigate_locked(chat_id, "admin:ssid", sender_id))
                elif action == "controls":
                    task = asyncio.create_task(self._navigate_locked(chat_id, "admin:controls", sender_id))
                elif action == "health":
                    async def handle_health():
                        report = await self._admin_report_with_payouts()
                        await self._render_menu(
                            chat_id,
                            f"🩺 <b>Bot Health &amp; Metrics</b>\n\n<pre>{html.escape(report)}</pre>",
                            keyboard([("🔄 Refresh", "admin:health"), ("🔙 Back to Controls", "admin:controls")])
                        )
                    task = asyncio.create_task(handle_health())
                elif action == "subscribers":
                    async def handle_subs():
                        ids = await asyncio.to_thread(self.subscribers.subscribed_chat_ids)
                        text = f"👥 <b>Active Subscribers:</b> {len(ids)}\n\nChats: " + ", ".join(map(str, ids))
                        await self._render_menu(
                            chat_id,
                            text,
                            keyboard([("🔄 Refresh", "admin:subscribers"), ("🔙 Back to Controls", "admin:controls")])
                        )
                    task = asyncio.create_task(handle_subs())
                elif action == "pause":
                    action_fn = getattr(self.scanner, "pause", None)
                    if callable(action_fn):
                        action_fn()
                    task = asyncio.create_task(self._render_menu(
                        chat_id,
                        "⏸️ <b>Signal scanning is paused.</b>",
                        keyboard([("▶️ Resume Scanner", "admin:resume"), ("🔙 Back to Controls", "admin:controls")])
                    ))
                elif action == "resume":
                    action_fn = getattr(self.scanner, "resume", None)
                    if callable(action_fn):
                        action_fn()
                    task = asyncio.create_task(self._render_menu(
                        chat_id,
                        "▶️ <b>Signal scanning has resumed.</b>",
                        keyboard([("⏸️ Pause Scanner", "admin:pause"), ("🔙 Back to Controls", "admin:controls")])
                    ))
                elif action == "testsignal":
                    async def handle_testsig():
                        messages = await self.test_signal_provider() if self.test_signal_provider else []
                        text = "\n\n".join(messages) or "Live test-signal pipeline unavailable."
                        await self._render_menu(
                            chat_id,
                            f"📡 <b>Test Signal Pipeline</b>\n\n{text}",
                            keyboard([("📡 Test Again", "admin:testsignal"), ("🔙 Back to Controls", "admin:controls")])
                        )
                    task = asyncio.create_task(handle_testsig())
                elif action == "halt":
                    task = asyncio.create_task(self._autotrade_safe("at_halt", chat_id, sender_id, "", True))
                elif action == "resume_at":
                    task = asyncio.create_task(self._autotrade_safe("at_resume", chat_id, sender_id, "", True))
                else:
                    return
                self._nav_tasks = getattr(self, "_nav_tasks", set())
                self._nav_tasks.add(task)
                task.add_done_callback(self._nav_tasks.discard)
                return

            if (data.startswith("menu:") or data.startswith("help:") or
                data.startswith("at_step:") or data.startswith("at:step_") or
                data.startswith("at:set_kind:") or data in ("nav:back", "nav:cancel", "nav:main")):
                if data in ("nav:back", "menu:back"):
                    current = self._menu_context.get(chat_id, "main")
                    parent = MENU_PARENTS.get(current, "main")
                    task = asyncio.create_task(self._navigate_locked(chat_id, parent, sender_id))
                elif data in ("nav:cancel", "nav:main", "menu:main"):
                    task = asyncio.create_task(self._navigate_locked(chat_id, "main", sender_id))
                elif data.startswith("at:step_stake:"):
                    val = float(data.removeprefix("at:step_stake:"))
                    async def handle_stake_step():
                        try:
                            await self.autotrade.set_stake(int(chat_id), val)
                            await self._render_autotrade_step(chat_id, "stake", sender_id, notice=f"✅ Trade amount set to ${val:.2f}.\n\n")
                        except Exception as exc:
                            err = getattr(exc, "message", None) or str(exc)
                            await self._render_autotrade_step(chat_id, "stake", sender_id, notice=f"⚠️ {html.escape(err)}\n\n")
                    task = asyncio.create_task(handle_stake_step())
                elif data.startswith("at:step_mode:"):
                    smode = data.removeprefix("at:step_mode:")
                    async def handle_mode_step():
                        try:
                            await self.autotrade.client.update_settings(int(chat_id), {"stake_mode": smode})
                            label = "Martingale (1x→2x→4x)" if smode == "martingale" else "Fixed Stake"
                            await self._render_autotrade_step(chat_id, "mode", sender_id, notice=f"✅ Mode set to {label}.\n\n")
                        except Exception as exc:
                            err = getattr(exc, "message", None) or str(exc)
                            await self._render_autotrade_step(chat_id, "mode", sender_id, notice=f"⚠️ {html.escape(err)}\n\n")
                    task = asyncio.create_task(handle_mode_step())
                elif data.startswith("at:set_kind:"):
                    chosen_kind = data.removeprefix("at:set_kind:")
                    async def handle_kind_step():
                        try:
                            ctx = self._menu_context.get(chat_id, "")
                            if chosen_kind == "demo":
                                await self.autotrade.client.update_settings(int(chat_id), {"mode": "demo"})
                                if ctx in ("account", "menu:account"):
                                    await self._navigate(chat_id, "account", sender_id)
                                else:
                                    await self._render_autotrade_step(chat_id, "account", sender_id, notice="✅ Switched to Demo Account.\n\n")
                            elif chosen_kind in ("live", "real"):
                                sessions = await self.autotrade.client.auth_status(int(chat_id))
                                real_s = sessions.get("real") or {}
                                if real_s.get("present") and real_s.get("status") in ("active", "valid"):
                                    await self.autotrade.client.update_settings(int(chat_id), {"mode": "live", "confirm_live": True})
                                    if ctx in ("account", "menu:account"):
                                        await self._navigate(chat_id, "account", sender_id)
                                    else:
                                        await self._render_autotrade_step(chat_id, "account", sender_id, notice="✅ Switched to Real Account.\n\n")
                                else:
                                    err_msg = "⚠️ Real account is not connected. Connect via browser pairing or SSID first.\n\n"
                                    if ctx in ("account", "menu:account"):
                                        await self._navigate(chat_id, "account", sender_id)
                                    else:
                                        await self._render_autotrade_step(chat_id, "account", sender_id, notice=err_msg)
                        except Exception as exc:
                            err = getattr(exc, "message", None) or str(exc)
                            ctx = self._menu_context.get(chat_id, "")
                            if ctx in ("account", "menu:account"):
                                await self._navigate(chat_id, "account", sender_id)
                            else:
                                await self._render_autotrade_step(chat_id, "account", sender_id, notice=f"⚠️ {html.escape(err)}\n\n")
                    task = asyncio.create_task(handle_kind_step())
                else:
                    nav_target = data[5:] if data.startswith("menu:") else data
                    task = asyncio.create_task(self._navigate_locked(chat_id, nav_target, sender_id))
                self._nav_tasks = getattr(self, "_nav_tasks", set())
                self._nav_tasks.add(task)
                task.add_done_callback(self._nav_tasks.discard)
                return
            elif data.startswith("pkg:") or data.startswith("pay:"):
                callback_id = callback.get("id")
                if callback_id is not None:
                    try:
                        await self.client.answer_callback(str(callback_id))
                    except TelegramSendError as exc:
                        logger.warning("Callback answer failed (%s).", type(exc).__name__)
                chat_id = self._update_chat_id(update)
                if chat_id is None:
                    return
                sender = callback.get("from", {})
                sender_id = sender.get("id") if isinstance(sender, Mapping) else None
                if data.startswith("pkg:"):
                    pkg_id = data.removeprefix("pkg:")
                    task = asyncio.create_task(self._handle_package_checkout(chat_id, sender_id, pkg_id))
                elif data.startswith("pay:check:"):
                    ref = data.removeprefix("pay:check:")
                    task = asyncio.create_task(self._handle_payment_check(chat_id, sender_id, ref))
                else:
                    return
                self._nav_tasks = getattr(self, "_nav_tasks", set())
                self._nav_tasks.add(task)
                task.add_done_callback(self._nav_tasks.discard)
                return
            elif data.startswith("at:") and not data.startswith(("at:stake:", "at:smode:", "at:go")):
                callback_id = callback.get("id")
                if callback_id is not None:
                    try:
                        await self.client.answer_callback(str(callback_id))
                    except TelegramSendError as exc:
                        logger.warning("Callback answer failed (%s).", type(exc).__name__)
                chat_id = self._update_chat_id(update)
                if chat_id is None:
                    return
                sender = callback.get("from", {})
                sender_id = sender.get("id") if isinstance(sender, Mapping) else None
                private = sender_id is not None and int(sender_id) == int(chat_id)
                command, args = {
                    "at:balance": ("at_balance", ""),
                    "at:stats": ("at_stats", ""),
                    "at:demo": ("at_demo", ""),
                    "at:live": ("at_live", ""),
                    "at:liveconfirm": ("at_live", "confirm"),
                    "at:login": ("at_login", ""),
                    "at:pair": ("at_pair", ""),
                    "at:pair_status": ("at_pair_status", ""),
                    "at:pair_help": ("at_pair_help", ""),
                    "at:session": ("at_session", ""),
                    "at:session:demo": ("at_session", "demo"),
                    "at:session:real": ("at_session", "real"),
                }.get(data, ("", ""))
                if data.startswith("at:set:") and data.count(":") == 3:
                    _, _, field, value = data.split(":")
                    command, args = "at_set", f"{field} {value}"
                if command and private:
                    is_admin = self._is_admin(sender_id, chat_id)
                    work = self._autotrade_safe(command, chat_id, int(sender_id), args, is_admin)
                    if getattr(self, "background_selection", False):
                        task = asyncio.create_task(work)
                        self._nav_tasks = getattr(self, "_nav_tasks", set())
                        self._nav_tasks.add(task)
                        task.add_done_callback(self._nav_tasks.discard)
                    else:
                        await work
                return
            elif data == "signals:stop":
                callback_id = callback.get("id")
                if callback_id is not None:
                    try:
                        await self.client.answer_callback(str(callback_id))
                    except TelegramSendError as exc:
                        logger.warning("Callback answer failed (%s).", type(exc).__name__)
                chat_id = self._update_chat_id(update)
                if chat_id is None:
                    return
                sender = callback.get("from", {})
                sender_id = sender.get("id") if isinstance(sender, Mapping) else None
                async def handle_signals_stop():
                    if self._autotrade_allowed(chat_id):
                        self._stop_autotrade_in_background(chat_id)
                    await asyncio.to_thread(self.subscribers.set_subscribed, chat_id, False)
                    await self._render_menu(
                        chat_id,
                        "🛑 <b>Trading & Signals Stopped</b>\n\n"
                        "Signal notifications are now paused and any running Auto-Trade execution has been stopped safely.",
                        keyboard([("🏠 Main Menu", "menu:main")])
                    )
                if getattr(self, "background_selection", False):
                    task = asyncio.create_task(handle_signals_stop())
                    self._nav_tasks = getattr(self, "_nav_tasks", set())
                    self._nav_tasks.add(task)
                    task.add_done_callback(self._nav_tasks.discard)
                else:
                    await handle_signals_stop()
                return
            elif data == "lab" or data.startswith("lab:"):
                action = data.split(":")[1] if ":" in data else "menu"
                with lab_scope(action) as lab_cid:
                    lab_event("LAB_CALLBACK_RECEIVED")
                callback_id = callback.get("id")
                if callback_id is not None:
                    try:
                        await self.client.answer_callback(str(callback_id))
                    except TelegramSendError as exc:
                        logger.warning("Callback answer failed (%s).", type(exc).__name__)
                chat_id = self._update_chat_id(update)
                if chat_id is None:
                    return
                sender = callback.get("from", {})
                sender_id = sender.get("id") if isinstance(sender, Mapping) else None
                message = callback.get("message", {})
                message_id = message.get("message_id") if isinstance(message, Mapping) else None
                known = self.menu_message_ids.get(chat_id)
                if known is None and isinstance(message_id, int):
                    self.menu_message_ids[chat_id] = known = message_id
                if message_id != known:
                    return
                if not self._is_admin(sender_id, chat_id):
                    with lab_scope(action, lab_cid):
                        lab_event("LAB_OPERATION_FAILED", stage="telegram_authorization", error_category="authorization")
                    return
                sub = data.split(":", 1)[1] if ":" in data else "menu"
                task = asyncio.create_task(lab_callback(self._navigate_locked(chat_id, f"lab:{sub}", sender_id), action, lab_cid))
                self._nav_tasks = getattr(self, "_nav_tasks", set())
                self._nav_tasks.add(task)
                task.add_done_callback(self._nav_tasks.discard)
                return
        await super()._handle_update(update)

    async def _select_asset(self, chat_id: int, asset_id: str) -> None:
        from market_assets import CATALOG_BY_ID, CATEGORIES
        asset = CATALOG_BY_ID.get(asset_id)
        if asset is None:
            await self._show_categories(chat_id)
            return
        name = html.escape(asset.name, quote=False)
        category_index = str(CATEGORIES.index(asset.category))
        await self._render_menu(
            chat_id,
            f"Checking {name}…",
            {"inline_keyboard": [[{"text": "Back", "callback_data": "assetback"}]]},
        )
        select = getattr(self.scanner, "select_asset", None)
        try:
            live = await select(chat_id, asset_id) if callable(select) else None
        except Exception as exc:
            logger.warning("Asset selection failed (%s).", type(exc).__name__)
            live = None
        if not live:
            await self._show_category(
                chat_id, category_index, f"{name} isn't available right now.\n\n"
            )
            return
        if self._is_auto(chat_id) and self._autotrade_allowed(chat_id) and self.autotrade and self.autotrade.client:
            try:
                await self.autotrade.client.update_settings(int(chat_id), {"symbol_otc": live.symbol})
            except Exception as exc:
                logger.debug("Could not synchronize autotrade symbol (%s).", type(exc).__name__)

        self._asset_selection_mode[chat_id] = "Manual"
        payout_val = getattr(live, "payout", None)
        payout_str = f"{payout_val}%" if payout_val is not None else "≥80%"
        text = (
            f"Selected {name}.\n"
            "📡 Signals is on: you get signal cards (Setup, direction, expiration, payout). No trades are placed.\n\n"
            f"• <b>Payout:</b> {payout_str}\n"
            f"• <b>Category:</b> {asset.category}\n"
            f"• <b>Selection Mode:</b> Manual\n"
            f"• <b>Status:</b> Locked &amp; Ready for Trading ✅\n\n"
            "Tap <b>Confirm &amp; Go to Trading</b> to configure or start trading:"
        )
        mode_row = [("📡 Signals ✅", "mode:signals")]
        if self._autotrade_allowed(chat_id):
            mode_row.append(("🤖 Auto Trade", "mode:autotrade"))
        rows = [
            [("✅ Confirm & Go to Trading", "menu:trading")],
            mode_row,
            [("🔀 Choose Another Asset", "menu:assets"), ("🎯 Auto-Select Best Asset", "menu:autoselect")],
            [("🔙 Back to Assets", "menu:assets_signals"), ("🏠 Main Menu", "menu:main")]
        ]
        markup = keyboard(*rows)
        await self._render_menu(chat_id, text, markup)

    async def _auto_select(self, chat_id):
        await self._render_menu(chat_id, "⚡ <b>Scanning Market Assets</b>\nAnalyzing open assets with payout ≥80% for the cleanest trend…",
                                keyboard([("🔙 Back", "menu:main")]))
        picker = getattr(self.scanner, "auto_select_best", None)
        try:
            found = await picker(chat_id) if callable(picker) else None
        except Exception as exc:
            logger.warning("Auto-select failed (%s).", type(exc).__name__)
            found = None
        if not found:
            reason = getattr(self.scanner, "last_auto_select_reason", "NO_COMPATIBLE_ASSET")
            if reason == "AUTHENTICATION_FAILED":
                msg = (
                    "⚠️ <b>Broker Authentication Required</b>\n\n"
                    "The market data session is invalid or expired. "
                    "Please update PO_SSID or pair your account using /at_ssid or /pair."
                )
            elif reason in ("FEED_UNAVAILABLE", "BROKER_UNAVAILABLE"):
                msg = (
                    "⚠️ <b>Market Data Feed Unavailable</b>\n\n"
                    "The broker connection is currently offline or reconnecting. "
                    "Please wait a moment and try again."
                )
            elif reason == "PAYOUT_UNAVAILABLE":
                msg = (
                    "⚠️ <b>Payout Data Unavailable</b>\n\n"
                    "Live payout information is currently synchronizing with the broker. "
                    "Please try again in a few seconds."
                )
            elif reason == "PAYOUT_BELOW_MINIMUM":
                msg = (
                    "⚠️ <b>No Assets with Sufficient Payout</b>\n\n"
                    "All currently open assets have payouts below the 80% minimum required for strategy execution. "
                    "Try again shortly or check /at_assets."
                )
            else:
                msg = (
                    "⚠️ <b>No Eligible Asset Found</b>\n\n"
                    "No asset currently meets the SCS trend quality threshold with payout ≥80%. "
                    "Try again in a minute or choose an asset manually."
                )
            await self._render_menu(chat_id, msg,
                                    keyboard([("🔀 Choose Asset", "menu:assets")], [("🏠 Main Menu", "menu:main")]))
            return
        asset, score = found
        name = html.escape(score.name, quote=False)
        text = (
            f"🎯 <b>Auto-Selected Asset: {name}</b>\n\n"
            f"• <b>Payout:</b> {score.payout}%\n"
            f"• <b>Strategy Compatibility Score (SCS):</b> {score.total}/100\n\n"
            "This instrument currently demonstrates the cleanest price-action structure among open assets with ≥80% payout. "
            "<i>Past market structure does not guarantee future profitability.</i>\n\n"
            "Choose your next action:"
        )
        self._asset_selection_mode[chat_id] = "Automatic"
        markup = keyboard(
            [("✅ Confirm & Go to Trading", "menu:trading")],
            [("🔀 Choose Another Asset", "menu:assets"), ("🎯 Scan Again", "menu:autoselect")],
            [("🔙 Back to Assets", "menu:assets_signals"), ("🏠 Main Menu", "menu:main")]
        )
        await self._render_menu(chat_id, text, markup)

    async def _navigate_locked(self, chat_id, target, sender_id):
        try:
            async with self._menu_lock(chat_id):
                await self._navigate(chat_id, target, sender_id)
        except Exception:
            logger.exception("Menu navigation failed.")

    async def _navigate(self, chat_id, target, sender_id):
        if target in ("back", "nav:back"):
            current = self._menu_context.get(chat_id, "main")
            target = MENU_PARENTS.get(current, "main")
        elif target in ("cancel", "nav:cancel"):
            target = "main"

        self._menu_context[chat_id] = target
        if target == "assets":
            await self._show_categories(chat_id)
        elif target == "autoselect":
            await self._auto_select(chat_id)
        elif target == "main":
            welcome_text = await self._welcome_text_for_chat(chat_id)
            kb = self._main_keyboard(chat_id, sender_id)
            if chat_id in self._photo_menus:
                await self._render_menu(chat_id, welcome_text, kb)
            else:
                await self._restart_menu(chat_id, sender_id)
        elif target == "signals":
            subscriber = self.subscribers.subscribers.get(chat_id)
            subscribed = bool(subscriber and subscriber.subscribed)
            asset_name = self._asset_name(subscriber) if subscriber else None
            if not subscriber or not subscriber.selected_asset:
                text = (
                    "📊 <b>Signal Mode</b>\n\n"
                    "• <b>Status:</b> Paused ⚪\n"
                    "• <b>Selected Asset:</b> None\n\n"
                    "To receive real-time 1-minute price-action alerts, please choose an asset or use Auto-Select:"
                )
                markup = keyboard(
                    [("🔀 Choose Asset", "menu:assets"), ("🎯 Auto-Select Best Asset", "menu:autoselect")],
                    [("🏠 Main Menu", "menu:main")]
                )
                await self._render_menu(chat_id, text, markup)
                return
            payout_info = await self._payout_line(subscriber.selected_asset)
            status_badge = "Active 🟢" if subscribed else "Paused ⚪"
            text = (
                "📊 <b>Signal Mode</b>\n\n"
                "Real-time 1-minute price-action signals delivered directly to this chat on candle close.\n\n"
                f"• <b>Asset:</b> {asset_name}\n"
                f"• <b>{payout_info}</b>\n"
                f"• <b>Status:</b> {status_badge}\n\n"
                "💡 <i>Signals are informational opportunities for manual trading. They never place trades on your account.</i>"
            )
            buttons = []
            if subscribed:
                buttons.append([("🛑 Stop Signals", "signals:stop"), ("🔀 Change Asset", "menu:assets")])
            else:
                buttons.append([("📡 Activate Signals", "mode:signals"), ("🔀 Choose Asset", "menu:assets")])
            buttons.append([("🎯 Auto-Select Best Asset", "menu:autoselect"), ("⚙️ Settings", "menu:settings")])
            buttons.append([("🏠 Main Menu", "menu:main")])
            await self._render_menu(chat_id, text, keyboard(*buttons))
        elif target == "autotrade":
            name = self._selected_name(chat_id)
            if not name:
                text = (
                    "🤖 <b>Auto-Trade Setup</b>\n\n"
                    "Auto-Trade executes trades automatically on Pocket Option using 1-minute price action.\n\n"
                    "To start Auto-Trade, please select an asset or use Auto-Select to find the strongest trend:"
                )
                markup = keyboard(
                    [("🎯 Auto-Select Best Asset", "menu:autoselect")],
                    [("🔀 Choose Asset", "menu:assets")],
                    [("🏠 Main Menu", "menu:main")]
                )
                await self._render_menu(chat_id, text, markup)
                return
            if self._is_auto(chat_id):
                await self._render_mode_menu(chat_id, name)
            else:
                await self._render_autotrade_step(chat_id, "account", sender_id)
        elif target.startswith("at_step:"):
            step = target.split(":", 1)[1]
            await self._render_autotrade_step(chat_id, step, sender_id)
        elif target in ("account", "menu:account"):
            is_returning, conn_status, asset_name, is_subscribed, is_auto = await self._get_user_status(chat_id)
            kind_str = "Demo"
            balance_str = "Not available"
            if self.autotrade_enabled and self.autotrade and self.autotrade.client:
                try:
                    settings = await self.autotrade.client.settings(int(chat_id))
                    kind_str = "Real" if settings.get("mode") == "live" else "Demo"
                except Exception:
                    pass
                try:
                    bal_data = await self.autotrade.client.balance(int(chat_id), fresh=False)
                    if bal_data and bal_data.get("balance") is not None and not bal_data.get("error"):
                        balance_str = f"${bal_data['balance']:,.2f} ({bal_data.get('account', kind_str).title()})"
                except Exception:
                    pass
            text = (
                "👤 <b>Pocket Option Account</b>\n\n"
                f"• <b>Connection Status:</b> {conn_status}\n"
                f"• <b>Account Mode:</b> {kind_str}\n"
                f"• <b>Verified Balance:</b> {balance_str}\n\n"
                "Connect your Pocket Option account via browser pairing or SSID. "
                "Demo and Real account sessions are maintained independently."
            )
            markup = keyboard(
                [("🌐 Pair in Browser", "at:pair")],
                [("🔄 Check Connection Status", "at:pair_status")],
                [("🧪 Demo Account", "at:set_kind:demo"), ("💵 Real Account", "at:set_kind:live")],
                [("📊 Account Balance", "at:balance")],
                [("🔙 Back to Main Menu", "menu:main")]
            )
            await self._render_menu(chat_id, text, markup)
        elif target in ("connect", "at_login"):
            await self._dispatch("at_login", chat_id, sender_id=sender_id)
        elif target in ("trading", "menu:trading"):
            subscriber = self.subscribers.subscribers.get(chat_id)
            subscribed = bool(subscriber and subscriber.subscribed)
            is_auto = self._is_auto(chat_id)
            asset_name = self._asset_name(subscriber) if subscriber else "Not selected"
            text = (
                "📈 <b>Trading Centre</b>\n\n"
                f"• <b>Selected Asset:</b> {asset_name}\n"
                f"• <b>Signal Mode:</b> {'Active 🟢' if subscribed else 'Paused ⚪'}\n"
                f"• <b>Auto-Trade:</b> {'Active 🟢' if is_auto else 'Idle ⚪'}\n\n"
                "Select a trading mode, review statistics, or adjust signal preferences below:"
            )
            markup = keyboard(
                [("📡 Signals Mode", "menu:signals"), ("🤖 Auto-Trade Mode", "menu:autotrade")],
                [("📊 Trading Stats & Balance", "menu:trading:stats")],
                [("📋 Active Trading Status", "menu:trading:status"), ("⚙️ Signal Preferences", "menu:signals:prefs")],
                [("🛑 Stop All Trading", "signals:stop")],
                [("🔙 Back to Main Menu", "menu:main")]
            )
            await self._render_menu(chat_id, text, markup)
        elif target in ("trading:status", "menu:trading:status"):
            is_auto = self._is_auto(chat_id)
            subscriber = self.subscribers.subscribers.get(chat_id)
            asset_name = self._asset_name(subscriber) if subscriber else "Not selected"
            state = {}
            if self.autotrade_enabled and self.autotrade:
                try:
                    state = await self.autotrade.setup_state(int(chat_id))
                except Exception:
                    pass
            kind = str(state.get("kind", "demo")).title()
            authenticated = bool(state.get("connected", False))
            is_running = bool(state.get("worker_running", is_auto))
            order_exec_conn = bool(state.get("order_execution_connected", False))
            market_data_conn = bool(state.get("market_data_connected", True))
            settings = state.get("settings", {})
            stake = float(settings.get("stake", 1.0))
            smode = str(settings.get("stake_mode", "fixed")).title()
            last_attempt = state.get("last_execution_attempt") or "None yet"
            last_resp = state.get("last_broker_response") or "Standby"

            text = (
                "📋 <b>Active Trading Status</b>\n\n"
                f"• <b>Account Mode:</b> {kind}\n"
                f"• <b>Account Authenticated:</b> {'Verified ✅' if authenticated else 'Unverified ⚠️'}\n"
                f"• <b>Market Data:</b> {'Connected 🟢' if market_data_conn else 'Standby ⚪'}\n"
                f"• <b>Order Execution:</b> {'Connected 🟢' if order_exec_conn else 'Disconnected ⚠️'}\n"
                f"• <b>Worker Engine:</b> {'Running 🟢' if is_running else 'Stopped ⚪'}\n"
                f"• <b>Trading State:</b> {'Active 🟢' if is_auto else 'Idle ⚪'}\n"
                f"• <b>Trading Mode:</b> {smode}\n"
                f"• <b>Current Instrument:</b> {asset_name}\n"
                f"• <b>Base Stake:</b> ${stake:,.2f}\n"
                f"• <b>Last Execution Attempt:</b> {last_attempt}\n"
                f"• <b>Last Broker Response:</b> {last_resp}\n\n"
                "<i>Real-time diagnostics read directly from the G-Bot backend.</i>"
            )
            markup = keyboard(
                [("🔄 Refresh Status", "menu:trading:status"), ("🛑 Stop Trading", "signals:stop")],
                [("🔙 Back to Trading", "menu:trading"), ("🏠 Main Menu", "menu:main")]
            )
            await self._render_menu(chat_id, text, markup)
        elif target in ("trading:stats", "menu:trading:stats"):
            stats = {}
            balance_str = "Not available"
            kind_str = "Demo"
            if self.autotrade_enabled and self.autotrade and self.autotrade.client:
                try:
                    stats = await self.autotrade.client.stats(int(chat_id))
                    settings = stats.get("settings", {})
                    kind_str = "Real" if settings.get("mode") == "live" else "Demo"
                except Exception:
                    pass
                try:
                    bal_data = await self.autotrade.client.balance(int(chat_id), fresh=False)
                    if bal_data and bal_data.get("balance") is not None and not bal_data.get("error"):
                        balance_str = f"${bal_data['balance']:,.2f} ({bal_data.get('account', kind_str).title()})"
                except Exception:
                    pass
            today = stats.get("today", {}) if isinstance(stats, dict) else {}
            trades = today.get("trades", 0)
            wins = today.get("wins", 0)
            losses = today.get("losses", 0)
            win_rate = f"{(wins / trades * 100):.1f}%" if trades > 0 else "N/A"
            pnl = float(today.get("pnl", 0.0))
            streak = today.get("win_streak", 0)
            subscriber = self.subscribers.subscribers.get(chat_id)
            asset_name = self._asset_name(subscriber) if subscriber else "Not selected"
            smode = str(stats.get("settings", {}).get("stake_mode", "fixed")).title()
            text = (
                "📊 <b>Trading Stats &amp; Balance</b>\n\n"
                f"• <b>Active Asset:</b> {asset_name}\n"
                f"• <b>Account Mode:</b> {kind_str}\n"
                f"• <b>Verified Balance:</b> {balance_str}\n"
                f"• <b>Trading Mode:</b> {smode}\n"
                f"• <b>Today's Trades:</b> {trades}\n"
                f"• <b>Wins:</b> {wins} | <b>Losses:</b> {losses}\n"
                f"• <b>Win Rate:</b> {win_rate}\n"
                f"• <b>Realized P/L:</b> ${pnl:+,.2f}\n"
                f"• <b>Win Streak:</b> {streak}\n\n"
                "<i>Authoritative statistics read directly from the G-Bot trade ledger.</i>"
            )
            markup = keyboard(
                [("🔄 Refresh Stats", "menu:trading:stats"), ("📋 Active Diagnostics", "menu:trading:status")],
                [("🛑 Stop Trading", "signals:stop")],
                [("🔙 Back to Trading", "menu:trading"), ("🏠 Main Menu", "menu:main")]
            )
            await self._render_menu(chat_id, text, markup)
        elif target in ("signals:prefs", "menu:signals:prefs"):
            subscriber = self.subscribers.subscribers.get(chat_id)
            subscribed = bool(subscriber and subscriber.subscribed)
            asset_name = self._asset_name(subscriber) if subscriber else "Not selected"
            selected_id = getattr(subscriber, "selected_asset", None)
            payout_info = await self._payout_line(selected_id) if selected_id else "Payout: N/A"
            text = (
                "⚙️ <b>Signal Preferences</b>\n\n"
                f"• <b>Selected Asset:</b> {asset_name}\n"
                f"• <b>{payout_info}</b>\n"
                f"• <b>Signal Delivery:</b> {'Active 🟢' if subscribed else 'Paused ⚪'}\n"
                "• <b>Strategy:</b> Closed 1-minute candle price action\n"
                "• <b>Payout Filter:</b> ≥80% minimum payout required\n\n"
                "Manage your real-time signal alerts:"
            )
            buttons = []
            if subscribed:
                buttons.append([("🛑 Stop Signals", "signals:stop"), ("🔀 Change Asset", "menu:assets")])
            else:
                buttons.append([("📡 Activate Signals", "mode:signals"), ("🔀 Choose Asset", "menu:assets")])
            buttons.append([("🎯 Auto-Select Best Asset", "menu:autoselect")])
            buttons.append([("🔙 Back to Trading", "menu:trading"), ("🏠 Main Menu", "menu:main")])
            await self._render_menu(chat_id, text, keyboard(*buttons))
        elif target in ("assets_signals", "menu:assets_signals"):
            subscriber = self.subscribers.subscribers.get(chat_id)
            asset_name = self._asset_name(subscriber) if subscriber else "Not selected"
            text = (
                "🎯 <b>Assets</b>\n\n"
                f"• <b>Current Asset:</b> {asset_name}\n\n"
                "• <b>Auto-Select:</b> Evaluates open assets with payout ≥80% using Strategy Compatibility Scoring (SCS) and locks the cleanest trend.\n"
                "• <b>Manual Selection:</b> Choose from Currencies, Crypto, Commodities, Stocks, or Indices.\n\n"
                "Choose an action:"
            )
            markup = keyboard(
                [("🎯 Auto-Select Best Asset", "menu:autoselect")],
                [("🔀 Choose Asset Manually", "menu:assets")],
                [("📊 View Current Asset", "menu:assets:current")],
                [("🔙 Back to Main Menu", "menu:main")]
            )
            await self._render_menu(chat_id, text, markup)
        elif target in ("assets:current", "menu:assets:current"):
            subscriber = self.subscribers.subscribers.get(chat_id)
            asset_name = self._asset_name(subscriber) if subscriber else "Not selected"
            selected_id = getattr(subscriber, "selected_asset", None)
            mode = getattr(self, "_asset_selection_mode", {}).get(chat_id, "Manual" if selected_id else "None")
            payout_info = await self._payout_line(selected_id) if selected_id else "Payout: N/A"
            locked_str = "Locked & Ready ✅" if selected_id else "Not Selected ⚪"
            eligible_str = "Eligible for Trading (Payout ≥80%, Market Open ✅)" if selected_id else "Select an asset to trade"
            text = (
                f"📊 <b>Current Selected Asset: {asset_name}</b>\n\n"
                f"• <b>Payout:</b> {payout_info}\n"
                f"• <b>Selection Mode:</b> {mode}\n"
                f"• <b>Lock Status:</b> {locked_str}\n"
                f"• <b>Trading Eligibility:</b> {eligible_str}\n\n"
                "Asset selection is separate from trade execution. Choose an action:"
            )
            buttons = []
            if selected_id:
                buttons.append([("✅ Confirm & Go to Trading", "menu:trading")])
            buttons.append([("🎯 Auto-Select Best Asset", "menu:autoselect"), ("🔀 Choose Asset Manually", "menu:assets")])
            buttons.append([("🔙 Back to Assets", "menu:assets_signals"), ("🏠 Main Menu", "menu:main")])
            await self._render_menu(chat_id, text, keyboard(*buttons))
        elif target in ("wallet", "menu:wallet"):
            from tokens.admin import is_admin_telegram_id
            uid = sender_id or chat_id
            uid_str = f"tg:{uid}"
            is_admin = is_admin_telegram_id(uid)
            bal_text = ""
            try:
                bal = await self.token_service.get_balance(uid_str)
                total_display = f"{bal.total_available} (Unlimited Admin)" if is_admin else str(bal.total_available)
                bal_text = (
                    f"• <b>Total Available Tokens:</b> {total_display}\n"
                    f"• <b>Daily Free:</b> {bal.daily_free} | <b>Purchased:</b> {bal.purchased} | <b>Referral:</b> {bal.referral}\n\n"
                )
            except Exception:
                bal_text = "• <b>Tokens:</b> Available in Token Balance\n\n"
            text = (
                "💎 <b>Wallet & Referrals</b>\n\n"
                f"{bal_text}"
                "Manage your G-Bot auto-trade execution tokens, review ledger transaction history, or view package options:"
            )
            markup = keyboard(
                [("💰 My Token Balance", "menu:tokens"), ("📦 Purchase Packages", "menu:tokens:packages")],
                [("📜 Transaction History", "menu:tokens:history"), ("🔗 Referral Programme", "menu:referrals")],
                [("🔙 Back to Main Menu", "menu:main")]
            )
            await self._render_menu(chat_id, text, markup)
        elif target in ("referrals", "menu:referrals"):
            uid = sender_id or chat_id
            uid_str = f"tg:{uid}"
            stats = await self.referral_service.get_referral_stats(uid_str)
            po_url = (
                os.environ.get("POCKET_OPTION_REGISTRATION_URL", "").strip()
                or getattr(self, "referral_link", None)
                or stats.get("pocket_option_registration_url", "")
                or os.environ.get("REFERRAL_LINK", "").strip()
                or os.environ.get("POCKET_OPTION_AFFILIATE_URL", "").strip()
                or ""
            )
            share_message = self.referral_service.build_invitation_message(stats["link"], po_url)
            share_url = f"https://t.me/share/url?text={urllib.parse.quote(share_message)}"

            history_lines = ""
            recent = stats.get("recent") or []
            if recent:
                items = []
                for item in recent[:5]:
                    st = item.get("status", "pending")
                    st_label = (
                        "🎁 Rewarded (+100 tokens)"
                        if st == "rewarded"
                        else ("🟢 Connected" if st in ("qualified", "connected") else "⏳ Pending")
                    )
                    dt_val = item.get("created_at")
                    dt_str = dt_val.strftime("%Y-%m-%d") if hasattr(dt_val, "strftime") else ""
                    ref_id = str(item.get("referred_user_id", ""))
                    anon = ref_id[:6] + "***" if len(ref_id) > 6 else ref_id
                    items.append(f"• <code>{anon}</code> · {dt_str} · {st_label}")
                history_lines = "\n\n📜 <b>Recent Activity:</b>\n" + "\n".join(items)

            policy_text = (
                "Referral rewards of 100 tokens per verified connection are active (promoted from upcoming release)."
                if stats.get("reward_policy_active")
                else "Referral attribution is active. Automated token reward distribution will be activated in an upcoming release once commercial policy is finalized by the administrator."
            )

            po_section = (
                f"\n👇 Create a Pocket Option account here:\n{html.escape(po_url)}\n"
                if po_url
                else ""
            )
            text = (
                "🔗 <b>G-Bot Referral Programme</b>\n\n"
                "Invite fellow traders using your personal referral link:\n"
                f"<code>{stats['link']}</code>\n"
                f"{po_section}\n"
                "🎁 <b>Reward Policy:</b>\n"
                "You and your referred friend each receive <b>100 Auto-Trade tokens</b> when they connect and verify their Pocket Option account.\n\n"
                "📊 <b>Your Referral Statistics:</b>\n"
                f"• Total Referrals: <b>{stats['total']}</b>\n"
                f"• Pending Signups: <b>{stats['pending']}</b>\n"
                f"• Qualified Purchases: <b>{stats['qualified']}</b>\n"
                f"• Connected & Verified: <b>{stats.get('connected', stats['qualified'])}</b>\n"
                f"• Rewarded Referrals: <b>{stats['rewarded']}</b>\n"
                f"• Earned Tokens: <b>{stats['earned_tokens']:,} tokens</b>"
                f"{history_lines}\n\n"
                f"💡 <i>{policy_text}</i>"
            )
            markup = keyboard(
                [("📤 Share Referral Link", f"url:{share_url}"), ("🔄 Refresh", "menu:referrals")],
                [("🔙 Back to Wallet", "menu:wallet"), ("🏠 Main Menu", "menu:main")]
            )
            await self._render_menu(chat_id, text, markup)
        elif target in ("settings_help", "menu:settings_help"):
            text = (
                "⚙️ <b>Settings & Help Centre</b>\n\n"
                "Configure your trading preferences, browse documentation, or reach out to official support:"
            )
            markup = keyboard(
                [("⚙️ Trading Preferences", "menu:settings")],
                [("📚 Help Centre", "menu:help"), ("💬 Contact Support", f"url:{SUPPORT_TELEGRAM_URL}")],
                [("🔙 Back to Main Menu", "menu:main")]
            )
            await self._render_menu(chat_id, text, markup)
        elif target in ("admin:menu", "menu:admin"):
            if not self._is_admin(sender_id, chat_id):
                logger.warning("Unauthorized admin menu access from %s in %s", sender_id, chat_id)
                return
            text = (
                "🧪 <b>Administrator Control Centre</b>\n\n"
                "Authorized administrator tools for G-Bot and Auto-Trade operations:\n\n"
                "• <b>Strategy Laboratory:</b> Advanced regimes, experiments &amp; shadow metrics.\n"
                "• <b>Manual Session / SSID Tools:</b> Manual Pocket Option session token tools.\n"
                "• <b>Bot Health &amp; Controls:</b> Service metrics, scanner pause/resume &amp; autotrade halt/resume.\n\n"
                "Select an administrative section:"
            )
            markup = keyboard(
                [("🧪 Strategy Laboratory", "lab:menu")],
                [("🔑 Manual Session / SSID Tools", "admin:ssid")],
                [("🛠️ Bot Health & Controls", "admin:controls")],
                [("🔙 Back to Main Menu", "menu:main")]
            )
            await self._render_menu(chat_id, text, markup)
        elif target == "admin:ssid":
            if not self._is_admin(sender_id, chat_id):
                return
            text = (
                "🔑 <b>Administrator Manual Session / SSID Tools</b>\n\n"
                "Connect or inspect Pocket Option session tokens manually.\n"
                "Raw SSID frames starting with <code>42[\"auth\",...]</code> are encrypted on arrival and deleted from chat.\n\n"
                "Choose an action:"
            )
            markup = keyboard(
                [("🔑 Connect Demo SSID", "at:session:demo"), ("🔑 Connect Real SSID", "at:session:real")],
                [("🔄 Check Session Status", "at:pair_status")],
                [("🔙 Back to Admin Menu", "admin:menu"), ("🏠 Main Menu", "menu:main")]
            )
            await self._render_menu(chat_id, text, markup)
        elif target == "admin:controls":
            if not self._is_admin(sender_id, chat_id):
                return
            text = (
                "🛠️ <b>Bot Health &amp; Operational Controls</b>\n\n"
                "Monitor system health and control background scanner and auto-trade services:"
            )
            markup = keyboard(
                [("🩺 Bot Health", "admin:health"), ("👥 Active Subscribers", "admin:subscribers")],
                [("⏸️ Pause Scanner", "admin:pause"), ("▶️ Resume Scanner", "admin:resume")],
                [("📡 Send Test Signal", "admin:testsignal")],
                [("🛑 Halt All Auto-Trade", "admin:halt"), ("🚀 Resume Auto-Trade", "admin:resume_at")],
                [("🔙 Back to Admin Menu", "admin:menu"), ("🏠 Main Menu", "menu:main")]
            )
            await self._render_menu(chat_id, text, markup)
        elif target in ("settings", "at_set"):
            await self._dispatch("at_set", chat_id, sender_id=sender_id)
        elif target == "help":
            text, markup = render_help_home()
            await self._render_menu(chat_id, text, markup)
        elif target.startswith("help:"):
            topic = target.split(":", 1)[1]
            text, markup = render_help_topic(topic)
            await self._render_menu(chat_id, text, markup)
        elif target == "stop":
            await self._dispatch("stop", chat_id, sender_id=sender_id)
        elif target == "lab" or target.startswith("lab:"):
            sub = target.split(":", 1)[1] if ":" in target else "menu"
            await self._dispatch("at_lab", chat_id, sender_id=sender_id, args=sub)
        elif target == "live":
            if sender_id != chat_id:
                return
            await self._render_menu(chat_id, "<b>Switch to Live?</b>\nTrades use real money. Losses are possible.",
                                    keyboard([("Confirm Live", "menu:live_confirm"), ("Back", "mode:autotrade")]))
        elif target == "live_confirm":
            await self._dispatch("at_live", chat_id, sender_id=sender_id, args="confirm")
        elif target in ALL_COMMANDS - ADMIN_ONLY_COMMANDS:
            await self._dispatch(target, chat_id, sender_id=sender_id)
        elif target == "tokens":
            await self._show_token_centre(chat_id, sender_id)
        elif target == "tokens:packages":
            await self._show_token_packages(chat_id, sender_id)
        elif target == "tokens:history" or target.startswith("tokens:history:"):
            page = 0
            if target.startswith("tokens:history:"):
                try:
                    page = max(0, int(target.split(":")[-1]))
                except ValueError:
                    page = 0
            await self._show_token_history(chat_id, sender_id, page=page)

    async def _show_token_centre(self, chat_id: int, sender_id: int | None) -> None:
        from tokens.admin import is_admin_telegram_id
        uid = sender_id or chat_id
        uid_str = f"tg:{uid}"
        is_admin = is_admin_telegram_id(uid)

        try:
            bal = await self.token_service.get_balance(uid_str)
            cfg = getattr(self.token_service, "config", None)
            fixed_cost = getattr(cfg, "fixed_stake_cost", 10)
            martingale_cost = getattr(cfg, "martingale_sequence_cost", 10)

            admin_badge = "♾️ <b>Administrator Access — Unlimited</b>\n\n" if is_admin else ""
            total_display = f"{bal.total_available} (Unlimited Access)" if is_admin else str(bal.total_available)

            text = (
                "💎 <b>G BOT TOKEN CENTRE</b>\n\n"
                f"{admin_badge}"
                f"🆓 <b>Daily Free Tokens:</b> {bal.daily_free}\n"
                f"💰 <b>Purchased Tokens:</b> {bal.purchased}\n"
                f"🎁 <b>Referral Tokens:</b> {bal.referral}\n"
                "━━━━━━━━━━━━━━━━\n"
                f"<b>Total Available:</b> {total_display}\n\n"
                "<b>Real Auto-Trade Costs:</b>\n"
                f"• Fixed Stake: {fixed_cost} tokens\n"
                f"• Martingale Sequence: {martingale_cost} tokens\n"
                "• Daily Reset: Midnight Nigeria Time.\n\n"
                "💡 <i>Daily free tokens expire at midnight. Purchased & referral tokens never expire.</i>"
            )
            markup = keyboard(
                [("📦 Buy Token Packages", "menu:tokens:packages"), ("📜 Transaction History", "menu:tokens:history")],
                [("🔄 Refresh Balance", "menu:tokens"), ("🏠 Main Menu", "menu:main")],
            )
        except Exception as exc:
            logger.error("Failed to retrieve token balance for %s: %s", uid_str, exc)
            text = (
                "💎 <b>G BOT TOKEN CENTRE</b>\n\n"
                "⚠️ <i>Unable to retrieve token balance at this moment. Please try again shortly.</i>"
            )
            markup = keyboard(
                [("🔄 Try Again", "menu:tokens"), ("🏠 Main Menu", "menu:main")]
            )

        await self._render_menu(chat_id, text, markup)

    async def _show_token_packages(self, chat_id: int, sender_id: int | None) -> None:
        from tokens.packages import format_packages_text
        text = format_packages_text()
        markup = keyboard(
            [("📦 Starter ($1.00)", "pkg:starter"), ("📦 Basic ($2.50)", "pkg:basic")],
            [("📦 Standard ($4.00)", "pkg:standard"), ("📦 Premium ($7.00)", "pkg:premium")],
            [("📦 Ultimate ($12.00)", "pkg:ultimate")],
            [("💎 Token Centre", "menu:tokens"), ("🏠 Main Menu", "menu:main")]
        )
        await self._render_menu(chat_id, text, markup)

    async def _handle_package_checkout(self, chat_id: int, sender_id: int | None, package_id: str) -> None:
        from tokens.packages import get_package_by_id
        pkg = get_package_by_id(package_id)
        if pkg is None:
            await self._render_menu(
                chat_id,
                "⚠️ <b>Unknown Package</b>\n\nThe selected token package does not exist.",
                keyboard([("📦 View Packages", "menu:tokens:packages"), ("🏠 Main Menu", "menu:main")])
            )
            return

        uid = sender_id or chat_id
        uid_str = f"tg:{uid}"

        if not self.payment_service.is_available:
            text = (
                "💳 <b>Paystack Online Checkout</b>\n\n"
                f"Package: <b>{pkg.name}</b> ({pkg.tokens:,} tokens — ${pkg.target_price_usd:.2f})\n\n"
                "Automated card checkout is currently undergoing merchant account review and will be activated shortly.\n\n"
                "To purchase token packages or request direct allocation in the meantime, please contact support:\n"
                "👉 <b>@Goodness_Forex1</b>"
            )
            markup = keyboard(
                [("💬 Contact Support", f"url:{SUPPORT_TELEGRAM_URL}")],
                [("🔙 Back to Packages", "menu:tokens:packages"), ("🏠 Main Menu", "menu:main")]
            )
            await self._render_menu(chat_id, text, markup)
            return

        try:
            resp = await self.payment_service.initialize_checkout(uid_str, package_id)
            amount = resp.metadata.get("amount", pkg.target_price_usd)
            currency = resp.metadata.get("currency", "NGN")
            text = (
                f"💳 <b>Paystack Checkout · {pkg.name} Package</b>\n\n"
                f"• <b>Tokens:</b> {pkg.tokens:,} units\n"
                f"• <b>Amount:</b> {currency} {amount:,.2f}\n"
                f"• <b>Reference:</b> <code>{resp.reference}</code>\n\n"
                f"💳 <b>Checkout Link:</b>\n"
                f"<code>{resp.checkout_url}</code>\n\n"
                "Tap <b>💳 Pay Online Now</b> or copy the link above to pay in your browser, then tap <b>🔄 Check Payment Status</b>:"
            )
            markup = keyboard(
                [("💳 Pay Online Now", f"url:{resp.checkout_url}")],
                [("🔄 Check Payment Status", f"pay:check:{resp.reference}")],
                [("🔙 Back to Packages", "menu:tokens:packages"), ("🏠 Main Menu", "menu:main")]
            )
            try:
                await self._render_menu(chat_id, text, markup)
            except core.TelegramSendError:
                fallback_markup = keyboard(
                    [("🔄 Check Payment Status", f"pay:check:{resp.reference}")],
                    [("🔙 Back to Packages", "menu:tokens:packages"), ("🏠 Main Menu", "menu:main")]
                )
                await self._render_menu(chat_id, text, fallback_markup)
        except Exception as exc:
            logger.error("Checkout initialization failed for %s (%s): %s", uid_str, package_id, exc)
            diag = str(exc)
            if "sk_" in diag or "Bearer" in diag:
                diag = "Payment provider configuration error"
            text = (
                "⚠️ <b>Checkout Unavailable</b>\n\n"
                "Could not initialize the payment checkout session at this moment. Please try again shortly or contact support.\n\n"
                f"<i>Notice: {diag[:120]}</i>"
            )
            markup = keyboard(
                [("🔄 Try Again", f"pkg:{package_id}"), ("💬 Contact Support", f"url:{SUPPORT_TELEGRAM_URL}")],
                [("🔙 Back to Packages", "menu:tokens:packages"), ("🏠 Main Menu", "menu:main")]
            )
            await self._render_menu(chat_id, text, markup)

    async def _handle_payment_check(self, chat_id: int, sender_id: int | None, reference: str) -> None:
        try:
            tx = await self.payment_service.verify_and_sync_transaction(reference)
            if tx is None:
                status_info = await self.payment_service.get_transaction_status(reference)
                if not status_info.get("found"):
                    await self._render_menu(
                        chat_id,
                        f"⚠️ <b>Transaction Not Found</b>\n\nReference <code>{reference}</code> was not found.",
                        keyboard([("📦 View Packages", "menu:tokens:packages"), ("🏠 Main Menu", "menu:main")])
                    )
                    return

            if tx and (tx.token_fulfilled or tx.status == "successful"):
                text = (
                    "✅ <b>Payment Confirmed!</b>\n\n"
                    f"Transaction <code>{reference}</code> has been verified.\n"
                    f"<b>+{tx.token_amount:,} tokens</b> have been credited to your G-Bot wallet!\n\n"
                    "Your tokens are active immediately. You may now start Real Auto-Trade sequences."
                )
                markup = keyboard(
                    [("📈 Go to Trading", "menu:trading"), ("💎 Wallet", "menu:wallet")],
                    [("🏠 Main Menu", "menu:main")]
                )
                await self._render_menu(chat_id, text, markup)
            elif tx and tx.status in ("failed", "cancelled"):
                text = (
                    "❌ <b>Payment Unsuccessful</b>\n\n"
                    f"Transaction reference <code>{reference}</code> was not completed.\n\n"
                    "If you were charged, please contact official support with your reference for manual reconciliation."
                )
                markup = keyboard(
                    [("💬 Contact Support", f"url:{SUPPORT_TELEGRAM_URL}")],
                    [("📦 Try Another Package", "menu:tokens:packages"), ("🏠 Main Menu", "menu:main")]
                )
                await self._render_menu(chat_id, text, markup)
            else:
                text = (
                    "⏳ <b>Payment Status: Processing</b>\n\n"
                    f"We are awaiting final confirmation for reference <code>{reference}</code>.\n\n"
                    "Once Paystack confirms the transaction, your token balance will update automatically."
                )
                markup = keyboard(
                    [("🔄 Check Again", f"pay:check:{reference}")],
                    [("🔙 Back to Packages", "menu:tokens:packages"), ("🏠 Main Menu", "menu:main")]
                )
                await self._render_menu(chat_id, text, markup)
        except Exception as exc:
            logger.error("Payment check error for %s: %s", reference, exc)
            text = (
                "⚠️ <b>Status Check Error</b>\n\n"
                "Unable to verify payment status at this time. Please try again in a few moments."
            )
            markup = keyboard(
                [("🔄 Try Again", f"pay:check:{reference}"), ("🏠 Main Menu", "menu:main")]
            )
            await self._render_menu(chat_id, text, markup)

    async def _start_autotrade(self, chat_id: int, name: str) -> None:
        if self._is_auto(chat_id):
            await self._render_mode_menu(chat_id, name)
            return
        uid_str = f"tg:{chat_id}"
        try:
            state = await self.autotrade.setup_state(int(chat_id)) if self.autotrade else {}
        except Exception:
            state = {}
        if state.get("kind") == "real" and getattr(self, "entitlement_service", None):
            access = await self.entitlement_service.check_access(uid_str, "auto_trade_real")
            if not access.allowed:
                text = (
                    "💎 <b>Token Replenishment Required</b>\n\n"
                    f"{access.reason}\n\n"
                    "Real Auto-Trade requires token units to execute trade sequences. Tap <b>📦 Buy Token Packages</b> below to replenish your balance, or switch to 🧪 Demo mode."
                )
                markup = keyboard(
                    [("📦 Buy Token Packages", "menu:tokens:packages")],
                    [("🧪 Switch to Demo", "at:set_kind:demo")],
                    [("🔙 Back to Trading", "menu:trading"), ("🏠 Main Menu", "menu:main")]
                )
                await self._render_menu(chat_id, text, markup)
                return
        await super()._start_autotrade(chat_id, name)

    async def _show_token_history(self, chat_id: int, sender_id: int | None, page: int = 0) -> None:
        from tokens.models import TransactionType
        uid = sender_id or chat_id
        uid_str = f"tg:{uid}"
        page_size = 5
        offset = page * page_size

        try:
            entries = await self.token_service.get_transaction_history(uid_str, limit=page_size + 1, offset=offset)
            has_next = len(entries) > page_size
            page_entries = entries[:page_size]

            type_labels = {
                TransactionType.DAILY_GRANT: "🆓 Daily Free Allowance",
                TransactionType.DAILY_EXPIRY: "⏰ Daily Allowance Expired",
                TransactionType.RESERVATION_CREATED: "🔒 Auto-Trade Sequence Reserved",
                TransactionType.RESERVATION_FINALIZED: "✅ Auto-Trade Sequence Finalized",
                TransactionType.RESERVATION_RELEASED: "🔓 Sequence Reservation Released",
                TransactionType.PURCHASE_CREDIT: "💰 Token Package Purchase",
                TransactionType.REFERRAL_CREDIT: "🎁 Referral Reward Credit",
                TransactionType.REFUND: "↩️ Token Refund",
                TransactionType.REVERSAL: "🔄 Token Reversal",
                TransactionType.ADMIN_ADJUSTMENT: "🛠️ Administrative Adjustment",
            }

            source_names = {
                "daily_free": "Daily Free",
                "purchased": "Purchased",
                "referral": "Referral",
                "mixed": "Mixed",
            }

            lines = [
                "📜 <b>TOKEN TRANSACTION HISTORY</b>",
                f"<i>Page {page + 1}</i>\n",
            ]

            if not page_entries:
                lines.append("<i>No transactions recorded yet. Your token transactions will appear here.</i>")
            else:
                for entry in page_entries:
                    desc = type_labels.get(entry.transaction_type, entry.transaction_type.replace("_", " ").title())
                    dt_str = entry.created_at.strftime("%Y-%m-%d %H:%M UTC") if entry.created_at else ""
                    source_str = source_names.get(entry.token_source, entry.token_source.title())

                    total_delta = entry.daily_free_delta + entry.purchased_delta + entry.referral_delta
                    if total_delta > 0:
                        amt_str = f"+{total_delta} tokens"
                    elif total_delta < 0:
                        amt_str = f"{total_delta} tokens"
                    else:
                        amt_str = f"{entry.amount} tokens"

                    item_lines = [
                        f"• <b>{desc}</b>",
                        f"  Amount: <code>{amt_str}</code> ({source_str})",
                        f"  Time: {dt_str}",
                    ]
                    if entry.sequence_id:
                        short_seq = entry.sequence_id[:8] + "..." if len(entry.sequence_id) > 12 else entry.sequence_id
                        item_lines.append(f"  Sequence: <code>{short_seq}</code>")
                    lines.append("\n".join(item_lines) + "\n")

            text = "\n".join(lines).strip()

            nav_buttons = []
            if page > 0:
                nav_buttons.append(("⬅️ Previous", f"menu:tokens:history:{page - 1}"))
            if has_next:
                nav_buttons.append(("Next ➡️", f"menu:tokens:history:{page + 1}"))

            rows = []
            if nav_buttons:
                rows.append(nav_buttons)
            rows.append([("💎 Token Centre", "menu:tokens"), ("🏠 Main Menu", "menu:main")])
            markup = keyboard(*rows)
        except Exception as exc:
            logger.error("Failed to retrieve transaction history for %s: %s", uid_str, exc)
            text = (
                "📜 <b>TOKEN TRANSACTION HISTORY</b>\n\n"
                "⚠️ <i>Unable to load transaction history at this moment. Please try again shortly.</i>"
            )
            markup = keyboard(
                [("🔄 Try Again", f"menu:tokens:history:{page}"), ("💎 Token Centre", "menu:tokens")]
            )

        await self._render_menu(chat_id, text, markup)

    async def _render_autotrade_step(self, chat_id: int, step: str, sender_id: int | None, notice: str = "") -> None:
        self._menu_context[chat_id] = f"at_step:{step}"
        name = self._selected_name(chat_id) or "Unknown Asset"
        if not self.autotrade_enabled or not self.autotrade:
            await self._render_menu(
                chat_id,
                "🤖 <b>Auto-Trade Unavailable</b>\n\nAuto-Trade service is not configured on this bot.",
                keyboard([("🏠 Main Menu", "menu:main")])
            )
            return

        try:
            state = await self.autotrade.setup_state(int(chat_id))
        except Exception:
            client = getattr(self.autotrade, "client", self.autotrade)
            settings = await client.settings(int(chat_id)) if hasattr(client, "settings") else {}
            state = {
                "kind": settings.get("mode", "demo"),
                "connected": bool(getattr(self.autotrade, "sessions", True)),
                "settings": settings,
                "balance": 100.0,
            }

        kind = str(state.get("kind", "demo"))
        connected = bool(state.get("connected", False))
        settings = state.get("settings", {})
        stake = float(settings.get("stake", 1.0))
        smode = str(settings.get("stake_mode", "fixed"))
        account_label = "💵 REAL" if kind == "real" else "🧪 DEMO"

        if step == "account":
            if not connected:
                which = "Real" if kind == "real" else "Demo"
                rows = list(self.autotrade.login_markup(int(chat_id))["inline_keyboard"])
                rows += [
                    [{"text": "🧪 Demo" + (" ✅" if kind == "demo" else ""), "callback_data": "at:set_kind:demo"},
                     {"text": "💵 Real" + (" ✅" if kind == "real" else ""), "callback_data": "at:set_kind:live"}],
                    [{"text": "🔙 Back", "callback_data": "menu:main"}, {"text": "🏠 Main Menu", "callback_data": "menu:main"}]
                ]
                await self._render_menu(
                    chat_id,
                    f"{notice}⚠️ <b>Pocket Option Account Not Connected</b>\n\n"
                    f"Asset: <b>{name}</b> | Account: <b>{account_label}</b>\n\n"
                    f"Please connect your Pocket Option {which} account to proceed with Auto-Trade:",
                    {"inline_keyboard": rows}
                )
                return

            text = (
                f"{notice}🤖 <b>Auto-Trade Setup · Step 1/4: Account Type</b>\n\n"
                f"Selected Asset: <b>{name}</b>\n\n"
                "Select which Pocket Option account you wish to trade on:\n"
                "• <b>🧪 Demo Account:</b> Practice funds — zero financial risk.\n"
                "• <b>💵 Real Account:</b> Live funds — real capital.\n\n"
                f"Current Account: <b>{account_label}</b> (Connected ✅)\n\n"
                "Tap an account type to switch, or tap Next to continue:"
            )
            markup = keyboard(
                [("🧪 Demo" + (" ✅" if kind == "demo" else ""), "at:set_kind:demo"),
                 ("💵 Real" + (" ✅" if kind == "real" else ""), "at:set_kind:live")],
                [("Next: Stake Amount ➡️", "at_step:stake")],
                [("🔙 Back", "menu:main"), ("🏠 Main Menu", "menu:main")]
            )
            await self._render_menu(chat_id, text, markup)

        elif step == "stake":
            text = (
                f"{notice}🤖 <b>Auto-Trade Setup · Step 2/4: Stake Amount</b>\n\n"
                f"Asset: <b>{name}</b> | Account: <b>{account_label}</b>\n\n"
                f"Current Stake: <b>${stake:.2f}</b>\n\n"
                "Select the trade stake per position:"
            )
            stake_amounts = [1.0, 1.5, 2.0, 2.5, 5.0, 10.0, 25.0, 50.0, 100.0]
            buttons = []
            for amt in stake_amounts:
                label = f"${amt:.2f}" + (" ✅" if abs(amt - stake) < 0.001 else "")
                buttons.append((label, f"at:step_stake:{amt:g}"))
            rows = [buttons[i:i + 3] for i in range(0, len(buttons), 3)]
            rows.append([("Next: Trading Mode ➡️", "at_step:mode")])
            rows.append([("🔙 Back", "at_step:account"), ("🏠 Main Menu", "menu:main")])
            await self._render_menu(chat_id, text, keyboard(*rows))

        elif step == "mode":
            text = (
                f"{notice}🤖 <b>Auto-Trade Setup · Step 3/4: Trading Mode</b>\n\n"
                f"Asset: <b>{name}</b> | Account: <b>{account_label}</b> | Stake: <b>${stake:.2f}</b>\n\n"
                "Select your risk and money management mode:\n\n"
                "• <b>Fixed Stake:</b> Places the same base stake on every trade.\n"
                "• <b>Martingale:</b> Dynamic 2-step recovery progression (1x → 2x → 4x in the same direction) on losses, then resets to base stake.\n\n"
                f"Current Mode: <b>{'Martingale (1x→2x→4x)' if smode == 'martingale' else 'Fixed Stake'}</b>"
            )
            markup = keyboard(
                [("Fixed Stake" + (" ✅" if smode != "martingale" else ""), "at:step_mode:fixed"),
                 ("Martingale (1x→2x→4x)" + (" ✅" if smode == "martingale" else ""), "at:step_mode:martingale")],
                [("Next: Review Configuration ➡️", "at_step:review")],
                [("🔙 Back", "at_step:stake"), ("🏠 Main Menu", "menu:main")]
            )
            await self._render_menu(chat_id, text, markup)

        elif step == "review":
            stop_bal = settings.get("stop_balance", 0.0)
            stop_loss = settings.get("daily_stop_loss", 0.0)
            text = (
                f"{notice}🤖 <b>Auto-Trade Setup · Step 4/4: Review & Confirm</b>\n\n"
                "Please review your configuration before starting:\n\n"
                f"• <b>Account:</b> {account_label} (Connected ✅)\n"
                f"• <b>Selected Asset:</b> {name}\n"
                f"• <b>Base Stake:</b> ${stake:.2f}\n"
                f"• <b>Trading Mode:</b> {'Martingale (1x → 2x → 4x)' if smode == 'martingale' else 'Fixed Stake'}\n"
                f"• <b>Stop Balance:</b> {_stop_balance_text(stop_bal)}\n"
                f"• <b>Daily Stop-Loss:</b> ${float(stop_loss or 0):.2f} (0 = off)\n"
                "• <b>Risk Protection:</b> Risk Guard active\n"
                "• <b>Execution:</b> Confirmed 1-minute candle close\n\n"
                "⚠️ <i>Trades will execute automatically on your Pocket Option account.</i>\n\n"
                "Tap <b>🚀 Confirm & Start Auto-Trade</b> to begin:"
            )
            markup = keyboard(
                [("🚀 Confirm & Start Auto-Trade", "at:go")],
                [("✏️ Edit Settings", "at_step:account"), ("❌ Cancel", "menu:main")],
                [("🔙 Back", "at_step:mode"), ("🏠 Main Menu", "menu:main")]
            )
            await self._render_menu(chat_id, text, markup)

    async def _autotrade_send(self, chat_id, text, *, reply_markup=None, parse_mode=None):
        # Service replies reuse the menu; independently delivered signal messages are untouched.
        markup = dict(reply_markup) if reply_markup else keyboard()
        rows = list(markup.get("inline_keyboard", []))
        has_nav = any(
            btn.get("callback_data") in ("menu:main", "mode:autotrade", "lab:menu")
            for row in rows for btn in row
        )
        if not has_nav:
            rows.append([{"text": "Back", "callback_data": "mode:autotrade"},
                         {"text": "🏠 Main Menu", "callback_data": "menu:main"}])
        await self._render_menu(chat_id, text if parse_mode == "HTML" else html.escape(text, quote=False),
                                {"inline_keyboard": rows}, fresh=parse_mode == "HTML")

    async def _dispatch(self, command, chat_id, *, sender_id=None, from_menu=False, args=""):
        if command == "login":
            command = "at_login"
        if command in ADMIN_ONLY_COMMANDS:
            if from_menu or not self._is_admin(sender_id, chat_id):
                return
            if command in {"at_halt", "at_resume", "at_lab", "lab"}:
                await self._autotrade_safe(command, chat_id, sender_id, args, True)
            elif command in {"admin", "health"}:
                await self._send_command_reply(chat_id, await self._admin_report_with_payouts(), command=command)
            elif command in {"pause", "resume"}:
                action = getattr(self.scanner, command, None)
                if callable(action):
                    action()
                text = "Signal scanning is paused." if command == "pause" else "Signal scanning has resumed."
                await self._send_command_reply(chat_id, text if callable(action) else "Scanner unavailable.", command=command)
            elif command == "subscribers":
                ids = await asyncio.to_thread(self.subscribers.subscribed_chat_ids)
                await self._send_command_reply(chat_id, f"Active subscribers: {len(ids)}\nChats: " + ", ".join(map(str, ids)), command=command)
            elif command == "testsignal":
                messages = await self.test_signal_provider() if self.test_signal_provider else []
                await self._send_command_reply(chat_id, "\n\n".join(messages) or "Live test-signal pipeline unavailable.", command=command, parse_mode=None)
            return
        if command == "start":
            if from_menu:
                await self._show_categories(chat_id)
            else:
                await self._restart_menu(chat_id)
            return
        if command == "help":
            await self._navigate(chat_id, "help", sender_id)
            return
        await super()._dispatch(command, chat_id, sender_id=sender_id, from_menu=from_menu, args=args)