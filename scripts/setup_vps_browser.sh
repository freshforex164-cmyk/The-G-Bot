#!/usr/bin/env bash
# One-command Ubuntu VPS browser setup for The-G-Bot auto-login.
# Usage (from repo root):  bash scripts/setup_vps_browser.sh
set -uo pipefail
cd "$(dirname "$0")/.."
REPO="$(pwd)"
echo "==> Repo: $REPO"

echo "==> Removing broken Chrome APT source / half-installed Snap chromium"
sudo rm -f /etc/apt/sources.list.d/google-chrome.list
sudo dpkg --remove --force-remove-reinstreq chromium-browser chromium-chromedriver 2>/dev/null || true
sudo apt-get -f install -y || true

echo "==> Installing xvfb"
sudo apt-get update -y
sudo apt-get install -y xvfb python3-venv

if [ ! -x .venv/bin/python ]; then
  echo "==> Creating .venv"
  python3 -m venv .venv
fi

echo "==> Installing Python requirements into .venv"
.venv/bin/python -m pip install --upgrade pip setuptools wheel
.venv/bin/python -m pip install -r autotrade/requirements.txt
[ -f requirements.txt ] && .venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m pip install setuptools undetected-chromedriver selenium pyvirtualdisplay

echo "==> Installing Playwright standalone Chromium (non-Snap)"
.venv/bin/python -m playwright install chromium
sudo "$REPO/.venv/bin/python" -m playwright install-deps chromium

BROWSER="$(.venv/bin/python -c 'from autotrade.auth.uc_handshake import _find_browser_binary as f; print(f() or "")')"
if [ -z "$BROWSER" ]; then
  echo "BROWSER NOT FOUND - check the output above for errors." >&2
  exit 1
fi
echo "BROWSER READY: $BROWSER"

echo "==> Restarting services"
for svc in gbot-autotrade.service gbot.service; do
  if systemctl list-unit-files | grep -q "^$svc"; then
    sudo systemctl restart "$svc" && echo "restarted $svc"
  else
    echo "skip: $svc not installed"
  fi
done
echo "==> Done"
