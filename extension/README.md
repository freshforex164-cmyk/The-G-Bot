# G-Bot Pairing Browser Extension

A lightweight Manifest V3 browser extension for Android (Kiwi Browser) and desktop Chrome/Edge that automatically captures and links your Pocket Option trading session with your G-Bot auto-trade engine.

## Quick Installation on Android (Kiwi Browser)
1. In Telegram, tap **🤖 Auto Trade** or **/at_login** -> **🔗 Pair in Browser**.
2. Tap **Download G-Bot Extension (.zip)**.
3. Open `chrome://extensions` in Kiwi Browser.
4. Toggle **Developer mode** to ON.
5. Tap **+ (from .zip / .crx)** and choose the downloaded `gbot-extension.zip`.
6. Open `pocketoption.com` and log in — your Demo or Real account session connects automatically!

## Features
- **Zero Copy-Paste**: Intercepts the Engine.IO authentication frame directly from Pocket Option's WebSocket.
- **Account-Aware**: Automatically identifies Demo vs Real accounts (`isDemo: 1` vs `0`) and files them into their isolated vault slots.
- **Dynamic Tunnel Support**: Built-in host permissions for `*.trycloudflare.com` tunnel domains.
- **Duplicate Prevention**: Ignores rapid-fire WebSocket reconnects once a session is paired.
