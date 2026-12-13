#!/usr/bin/env bash
# scripts/sync_tunnel.sh - Auto-sync Cloudflare trycloudflare.com tunnel URL to G-Bot environment
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${REPO_DIR}/.env"

echo "=== G-Bot Cloudflare Tunnel Sync ==="
echo "Repo directory: ${REPO_DIR}"
echo "Environment file: ${ENV_FILE}"

if [ ! -f "${ENV_FILE}" ]; then
    echo "Creating .env from .env.example..."
    if [ -f "${REPO_DIR}/.env.example" ]; then
        cp "${REPO_DIR}/.env.example" "${ENV_FILE}"
    else
        touch "${ENV_FILE}"
    fi
fi

# Search journal logs for trycloudflare URL
echo "Searching for active trycloudflare tunnel URL..."
TUNNEL_URL=""
for i in {1..5}; do
    TUNNEL_URL=$(journalctl -u gbot-tunnel -n 150 --no-pager 2>/dev/null | grep -o 'https://[a-zA-Z0-9-]\+\.trycloudflare\.com' | tail -n 1 || true)
    if [ -n "${TUNNEL_URL}" ]; then
        break
    fi
    sleep 2
done

if [ -z "${TUNNEL_URL}" ]; then
    echo "ERROR: Could not find active trycloudflare URL in gbot-tunnel logs."
    echo "Ensure gbot-tunnel.service is running: sudo systemctl status gbot-tunnel"
    exit 1
fi

echo "Found active tunnel URL: ${TUNNEL_URL}"

# Update AUTOTRADE_PUBLIC_URL in .env
if grep -q '^AUTOTRADE_PUBLIC_URL=' "${ENV_FILE}"; then
    sed -i "s|^AUTOTRADE_PUBLIC_URL=.*|AUTOTRADE_PUBLIC_URL=${TUNNEL_URL}|" "${ENV_FILE}"
else
    echo "AUTOTRADE_PUBLIC_URL=${TUNNEL_URL}" >> "${ENV_FILE}"
fi

# Also update AUTOTRADE_PAIR_URL if it exists in .env
if grep -q '^AUTOTRADE_PAIR_URL=' "${ENV_FILE}"; then
    sed -i "s|^AUTOTRADE_PAIR_URL=.*|AUTOTRADE_PAIR_URL=${TUNNEL_URL}|" "${ENV_FILE}"
fi

echo "Updated ${ENV_FILE} with AUTOTRADE_PUBLIC_URL=${TUNNEL_URL}"

# Restart services safely
echo "Restarting gbot-autotrade and gbot services..."
if command -v systemctl >/dev/null 2>&1; then
    sudo systemctl restart gbot-autotrade gbot || true
    echo "Services restarted."
else
    echo "systemctl not found (skipping service restart)."
fi

echo "=== Sync Complete: Public URL is ${TUNNEL_URL} ==="
