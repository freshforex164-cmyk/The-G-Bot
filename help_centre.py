"""Interactive Help Centre for G-Bot Telegram Bot.

Provides structured, category-based explanations of G-Bot features, trading workflows,
risk controls, connection methods, and troubleshooting guides.
"""
from __future__ import annotations

import html
from typing import Any

HELP_HOME_TEXT = (
    "<b>📚 Support / Help · G-Bot Help Centre</b>\n\n"
    "Welcome to the Interactive Help Centre. Tap any topic below to learn how G-Bot works, "
    "configure your trading setup, or troubleshoot common issues:\n\n"
    "1. 🔗 <b>Account Connection</b> — Browser pairing & manual SSID\n"
    "2. 🤖 <b>How Auto-Trade Works</b> — End-to-end trading process\n"
    "3. 📊 <b>Signal Mode</b> — 1-minute price-action alerts\n"
    "4. 💵 <b>Fixed Stake Mode</b> — Consistent trade sizing\n"
    "5. 📈 <b>Martingale Mode</b> — 1x→2x→4x recovery rules\n"
    "6. 🎯 <b>Auto-Select Best Asset</b> — Market trend scanner\n"
    "7. 🔄 <b>Asset Switching</b> — Dynamic rotation & cooldowns\n"
    "8. 🛡️ <b>Risk Management</b> — Limits, floors & balance guards\n"
    "9. ⚙️ <b>Settings & Config</b> — Customising your bot\n"
    "10. ❓ <b>Troubleshooting</b> — Solutions to common problems\n"
    "11. ℹ️ <b>About G-Bot</b> — Architecture & core principles\n\n"
    "💡 <i>Payouts may vary. Trading carries risk. Practise on Demo first.</i>"
)

HELP_TOPICS: dict[str, dict[str, str]] = {
    "connect": {
        "title": "🔗 Account Connection",
        "text": (
            "<b>🔗 Account Connection Guide</b>\n\n"
            "G-Bot connects to your Pocket Option account to read balance and execute trades safely.\n\n"
            "<b>Connection Methods:</b>\n\n"
            "1. 🌐 <b>Pair in Browser (Recommended)</b>\n"
            "• Install the <i>G-Bot Session Linker</i> extension in your browser (Chrome, Edge, Kiwi, Brave).\n"
            "• Tap <b>Pair in Browser</b> in G-Bot to open the pairing page.\n"
            "• Log in to Pocket Option in your browser. The extension automatically detects your session and links it to G-Bot.\n"
            "• Fast, zero manual copying, and completely automated.\n\n"
            "2. 🔐 <b>Manual SSID Connection</b>\n"
            "• Tap <b>Connect with SSID</b> and choose 🧪 Demo or 💰 Real.\n"
            "• Paste your raw session token starting with <code>42[\"auth\",...]</code>.\n"
            "• G-Bot instantly deletes your message from the chat for privacy.\n"
            "• The token is stored encrypted in the zero-knowledge vault.\n\n"
            "<b>Account Types:</b>\n"
            "• 🧪 <b>Demo:</b> Safe virtual funds for testing strategies.\n"
            "• 💰 <b>Real:</b> Live broker funds. Requires confirmation.\n\n"
            "🛡️ <b>Security Assurance:</b>\n"
            "G-Bot never stores raw account passwords. All session credentials remain isolated in encrypted storage."
        ),
    },
    "autotrade": {
        "title": "🤖 How Auto-Trade Works",
        "text": (
            "<b>🤖 How Auto-Trade Works</b>\n\n"
            "Auto-Trade is G-Bot's automated execution engine, placing trades on your Pocket Option account "
            "when high-probability price-action setups are confirmed.\n\n"
            "<b>Step-by-Step Workflow:</b>\n"
            "1. <b>Connect Account:</b> Link your Pocket Option account via Browser Pairing or SSID.\n"
            "2. <b>Select Mode:</b> Choose Demo (recommended for testing) or Real.\n"
            "3. <b>Configure Stake:</b> Pick Fixed Stake or Martingale, and set your trade amount.\n"
            "4. <b>Select Asset:</b> Choose an OTC asset manually or tap <b>🎯 Auto-Select Best Asset</b>.\n"
            "5. <b>Start Bot:</b> Tap <b>Start Auto-Trade</b> to begin scanning.\n"
            "6. <b>Candle Analysis:</b> The engine evaluates closed 1-minute candles for trend pullbacks and continuations.\n"
            "7. <b>Risk Validation:</b> When a setup occurs, the bot verifies payout (≥80%), balance, and exposure limits.\n"
            "8. <b>Order Submission:</b> An order is placed with a fixed 60-second expiration.\n"
            "9. <b>Settlement & Reselection:</b> Outcome is recorded, and the bot reassesses asset conditions.\n\n"
            "⚠️ <b>Important Note:</b>\n"
            "Auto-Trade does <i>not</i> place orders continuously. It waits patiently for genuine strategy opportunities. "
            "Trading carries financial risk; practise on Demo first."
        ),
    },
    "signals": {
        "title": "📊 Signal Mode",
        "text": (
            "<b>📊 Signal Mode Guide</b>\n\n"
            "Signal Mode delivers real-time price-action trade alerts directly to this Telegram chat.\n\n"
            "<b>How Signals Work:</b>\n"
            "• Evaluates completed 1-minute candles across supported OTC pairs.\n"
            "• Alerts you to high-probability trend continuation or pullback setups.\n"
            "• 🟢 <b>BUY (CALL):</b> Predicts price closes higher than entry over the next 1 minute.\n"
            "• 🔴 <b>SELL (PUT):</b> Predicts price closes lower than entry over the next 1 minute.\n\n"
            "<b>Signals vs Auto-Trade:</b>\n"
            "• <b>Signal Mode:</b> You receive alerts and choose whether to place manual trades yourself.\n"
            "• <b>Auto-Trade:</b> The bot automatically places trades on your connected Pocket Option account.\n\n"
            "<b>Controls:</b>\n"
            "• To start signals: Select an asset and tap <b>Receive Signals</b>.\n"
            "• To stop signals: Tap <b>🛑 Stop Trading</b> or send /stop."
        ),
    },
    "fixed": {
        "title": "💵 Fixed Stake Mode",
        "text": (
            "<b>💵 Fixed Stake Mode</b>\n\n"
            "In Fixed Stake mode, every single trade uses the exact same configured amount.\n\n"
            "<b>Key Characteristics:</b>\n"
            "• <b>Consistent Sizing:</b> If your stake is $2, every trade placed is $2.\n"
            "• <b>Predictable Risk:</b> Wins add payout profit (e.g. +$1.64 at 82% payout); losses deduct exactly $2.\n"
            "• <b>No Escalation:</b> Losses never increase your next trade amount.\n\n"
            "<b>When to Use Fixed Stake:</b>\n"
            "• Best for conservative risk management and account longevity.\n"
            "• Ideal when testing new market sessions or trading live funds.\n\n"
            "<b>How to Configure:</b>\n"
            "• In Auto-Trade Setup, select <b>Fixed</b> under Stake Mode.\n"
            "• Or send: <code>/at_set stake_mode fixed</code>"
        ),
    },
    "martingale": {
        "title": "📈 Martingale Mode",
        "text": (
            "<b>📈 Martingale Mode (Recovery Ladder)</b>\n\n"
            "Martingale aims to recover prior losses by systematically increasing the trade size following a loss.\n\n"
            "<b>The G-Bot 1x → 2x → 4x Ladder:</b>\n"
            "• <b>Step 0 (Base Stake):</b> The initial trade (e.g. $1).\n"
            "• <b>Step 1 (First Loss):</b> Next trade doubles to <b>2x</b> ($2). A win here covers the prior loss plus profit.\n"
            "• <b>Step 2 (Second Loss):</b> Next trade doubles again to <b>4x</b> ($4). This is the final recovery step.\n"
            "• <b>Reset on Win:</b> A winning trade at <i>any step</i> immediately resets the ladder to 1x ($1).\n"
            "• <b>Sequence Loss Reset:</b> If Step 2 loses, the sequence terminates, resets to 1x, and triggers asset reselection.\n\n"
            "🛑 <b>Safety Restrictions:</b>\n"
            "• Maximum recovery steps: strictly <b>2 steps</b> (capped at 4x).\n"
            "• <b>Minimum Balance Requirement: $20.00</b> (the bot pauses Martingale if balance is below $20).\n\n"
            "⚠️ <b>Risk Warning:</b>\n"
            "Martingale accelerates drawdown during unfavorable market regimes. Always test on Demo first!"
        ),
    },
    "autoselect": {
        "title": "🎯 Auto-Select Best Asset",
        "text": (
            "<b>🎯 Auto-Select Best Asset</b>\n\n"
            "Auto-Select eliminates guesswork by scanning all open Pocket Option pairs in real time to find the strongest trading conditions.\n\n"
            "<b>Evaluation Criteria:</b>\n"
            "• <b>Payout Floor:</b> Requires payout ≥ <b>80%</b>.\n"
            "• <b>Trend Structure:</b> Measures directional displacement, swing breaks, and slope.\n"
            "• <b>Efficiency & Smoothness:</b> Favours clean candle progressions over erratic chop.\n"
            "• <b>Quality Score:</b> Ranks eligible assets out of 100 points.\n\n"
            "<b>What Happens Next:</b>\n"
            "When the best asset is identified, G-Bot automatically switches its signal scanning and Auto-Trade focus to that symbol.\n\n"
            "💡 <i>Tip: Run Auto-Select whenever market conditions slow down or payouts change.</i>"
        ),
    },
    "switching": {
        "title": "🔄 Asset Switching & Rotation",
        "text": (
            "<b>🔄 Asset Switching & Rotation</b>\n\n"
            "G-Bot continuously monitors the active market pair to ensure trades are only taken under favorable conditions.\n\n"
            "<b>Reselection Rules:</b>\n"
            "• <b>Fixed Stake:</b> Re-evaluates market conditions after settled trades.\n"
            "• <b>Martingale:</b> Strictly protects active recovery sequences! The bot will <i>never</i> switch assets mid-ladder. Reselection only occurs after the recovery sequence fully concludes (win or max step).\n"
            "• <b>Inactivity Rotation:</b> If 5 consecutive minutes pass without a valid trading setup, G-Bot automatically scans for a more active pair.\n"
            "• <b>Rotation Cooldown:</b> An asset that is rotated away is paused for 15 minutes to prevent rapid cycling between the same pairs.\n\n"
            "🛡️ <i>Active open trades are always allowed to finish before any asset switch takes effect.</i>"
        ),
    },
    "risk": {
        "title": "🛡️ Risk Management",
        "text": (
            "<b>🛡️ Built-In Risk Management</b>\n\n"
            "G-Bot includes comprehensive financial safeguards designed to protect your account balance:\n\n"
            "<b>1. Pre-Order Balance Checks</b>\n"
            "• Verifies account balance before every order submission.\n"
            "• Rejects orders if balance cannot cover the configured stake.\n\n"
            "<b>2. Payout Floor Protection</b>\n"
            "• Trades are automatically skipped if the broker's payout drops below your threshold (default 80%).\n\n"
            "<b>3. Stop-Loss & Take-Profit Limits</b>\n"
            "• Daily Stop-Loss: Pauses trading if daily losses reach your limit.\n"
            "• Daily Take-Profit: Locks in profits when your daily target is achieved.\n\n"
            "<b>4. Stop Balance Guard</b>\n"
            "• Pauses all trading if your total account balance drops to or below a chosen dollar figure.\n\n"
            "<b>5. Concurrency & Cooldown Guards</b>\n"
            "• Caps simultaneous open positions (default 2).\n"
            "• Enforces cooldown intervals between consecutive executions."
        ),
    },
    "settings": {
        "title": "⚙️ Settings and Configuration",
        "text": (
            "<b>⚙️ Settings & Configuration Guide</b>\n\n"
            "You can customise G-Bot using preset menu buttons or by typing command parameters.\n\n"
            "<b>Key Settings:</b>\n"
            "• <b>stake:</b> Trade amount (e.g. <code>/at_set stake 2</code>)\n"
            "• <b>stake_mode:</b> <code>fixed</code> or <code>martingale</code>\n"
            "• <b>stop_balance:</b> Balance floor to pause bot (e.g. <code>/at_set stop_balance 50</code>)\n"
            "• <b>stop_loss:</b> Daily loss limit in dollars (e.g. <code>/at_set stop_loss 25</code>)\n"
            "• <b>take_profit:</b> Daily profit target (e.g. <code>/at_set take_profit 50</code>)\n"
            "• <b>min_payout:</b> Minimum payout % required (e.g. <code>/at_set min_payout 80</code>)\n"
            "• <b>cooldown:</b> Seconds to wait between trades (e.g. <code>/at_set cooldown 10</code>)\n\n"
            "<b>Quick Preset Menu:</b>\n"
            "Tap <b>⚙️ Settings</b> in the main menu or send <code>/at_set</code> to adjust values with one tap."
        ),
    },
    "troubleshoot": {
        "title": "❓ Troubleshooting",
        "text": (
            "<b>❓ Troubleshooting Common Problems</b>\n\n"
            "<b>1. Account Not Connected:</b>\n"
            "• Tap <b>🔗 Connect Account</b> or send /login. Choose <b>Pair in Browser</b> or <b>Connect with SSID</b>.\n\n"
            "<b>2. Browser Pairing Won't Open:</b>\n"
            "• If using a Cloudflare tunnel that expired, tap <b>🔐 Connect with SSID</b> for direct connection.\n\n"
            "<b>3. Balance Not Updating:</b>\n"
            "• Send <code>/at_balance</code> to force an immediate fresh reading from Pocket Option.\n\n"
            "<b>4. Auto-Trade Not Starting:</b>\n"
            "• Ensure your account is connected, an asset is selected, and balance is at least $20 if using Martingale.\n\n"
            "<b>5. No Signals Being Generated:</b>\n"
            "• Market may be in consolidation or payout below 80%. Tap <b>🎯 Auto-Select Best Asset</b> to find an active trend.\n\n"
            "<b>6. Trading Paused by Risk Restriction:</b>\n"
            "• Check <code>/at_stats</code> to see if your Daily Stop-Loss or Stop Balance was reached.\n\n"
            "<b>7. Telegram Buttons Unresponsive:</b>\n"
            "• Send <code>/start</code> to regenerate the interactive menu."
        ),
    },
    "about": {
        "title": "ℹ️ About G-Bot",
        "text": (
            "<b>ℹ️ About G-Bot · Goodness AI Trader</b>\n\n"
            "<b>Core Architecture:</b>\n"
            "• <b>Price-Action Engine:</b> Evaluates completed 1-minute candles for momentum continuations and mean-reverting pullbacks.\n"
            "• <b>Market Regime Classifier:</b> ATR-normalised trend travel, displacement efficiency, and consolidation filters.\n"
            "• <b>Security Vault:</b> AES-256 encrypted session storage with zero-knowledge token isolation.\n"
            "• <b>Browser Extension Pairing:</b> G-Bot Session Linker captures authenticated sessions without plaintext credential storage.\n"
            "• <b>Execution Pipeline:</b> Asynchronous balance caching, sub-second order dispatch, and monotonic latency telemetry.\n\n"
            "Version: <b>1.2.0 (Stage 1 UX Upgrade)</b>\n"
            "Engine: <b>TanStack / Python 3.12+</b>"
        ),
    },
}


def help_home_keyboard() -> dict[str, Any]:
    """11 category buttons arranged 2 per row + Main Menu."""
    categories = [
        ("🔗 Connection", "help:connect"),
        ("🤖 Auto-Trade", "help:autotrade"),
        ("📊 Signal Mode", "help:signals"),
        ("💵 Fixed Stake", "help:fixed"),
        ("📈 Martingale", "help:martingale"),
        ("🎯 Auto-Select", "help:autoselect"),
        ("🔄 Switching", "help:switching"),
        ("🛡️ Risk Controls", "help:risk"),
        ("⚙️ Settings", "help:settings"),
        ("❓ Troubleshooting", "help:troubleshoot"),
        ("ℹ️ About G-Bot", "help:about"),
    ]
    rows: list[list[dict[str, str]]] = []
    for i in range(0, len(categories), 2):
        pair = categories[i:i + 2]
        rows.append([{"text": label, "callback_data": cb} for label, cb in pair])
    rows.append([{"text": "🏠 Main Menu", "callback_data": "menu:main"}])
    return {"inline_keyboard": rows}


def help_topic_keyboard(topic_key: str) -> dict[str, Any]:
    """Return navigation keyboard for a specific help topic."""
    nav_buttons = [
        {"text": "⬅️ Help Centre", "callback_data": "menu:help"},
        {"text": "🏠 Main Menu", "callback_data": "menu:main"},
    ]
    quick_action: dict[str, str] | None = None
    if topic_key == "connect":
        quick_action = {"text": "🔗 Connect Account", "callback_data": "menu:connect"}
    elif topic_key == "autotrade":
        quick_action = {"text": "🤖 Auto-Trade Setup", "callback_data": "menu:autotrade"}
    elif topic_key == "signals":
        quick_action = {"text": "📊 Signal Mode", "callback_data": "menu:signals"}
    elif topic_key == "autoselect":
        quick_action = {"text": "🎯 Auto-Select Asset", "callback_data": "menu:autoselect"}
    elif topic_key == "settings":
        quick_action = {"text": "⚙️ Open Settings", "callback_data": "menu:settings"}

    rows: list[list[dict[str, str]]] = []
    if quick_action:
        rows.append([quick_action])
    rows.append(nav_buttons)
    return {"inline_keyboard": rows}


def render_help_home() -> tuple[str, dict[str, Any]]:
    return HELP_HOME_TEXT, help_home_keyboard()


def render_help_topic(topic_key: str) -> tuple[str, dict[str, Any]]:
    topic = HELP_TOPICS.get(topic_key)
    if not topic:
        return HELP_HOME_TEXT, help_home_keyboard()
    return topic["text"], help_topic_keyboard(topic_key)
