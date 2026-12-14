// G-Bot Pairing Extension - Background Service Worker (Manifest V3)

const ALLOWED_BROKER_DOMAINS = ['pocketoption.com', 'po.trade', 'po.market', 'po.cash'];

function isAllowedBrokerUrl(urlStr) {
  if (!urlStr) return false;
  try {
    const parsed = new URL(urlStr);
    if (parsed.protocol !== 'https:' && parsed.protocol !== 'http:') return false;
    const host = parsed.hostname.toLowerCase();
    return ALLOWED_BROKER_DOMAINS.some((d) => host === d || host.endsWith('.' + d));
  } catch {
    return false;
  }
}

function isAllowedBackendUrl(urlStr) {
  if (!urlStr) return false;
  try {
    const parsed = new URL(urlStr);
    return parsed.protocol === 'https:' || parsed.protocol === 'http:';
  } catch {
    return false;
  }
}

function parseAuthFrame(frame) {
  if (typeof frame !== 'string' || !frame.startsWith('42["auth",')) {
    return null;
  }
  try {
    const parsed = JSON.parse(frame.slice(2));
    if (!Array.isArray(parsed) || parsed.length !== 2 || parsed[0] !== 'auth') {
      return null;
    }
    const body = parsed[1];
    if (!body || typeof body !== 'object' || typeof body.session !== 'string' || !body.session) {
      return null;
    }
    let kind = null;
    if (body.isDemo === 1 || body.isDemo === '1' || body.isDemo === true) {
      kind = 'demo';
    } else if (body.isDemo === 0 || body.isDemo === '0' || body.isDemo === false) {
      kind = 'real';
    }
    if (!kind) return null;
    return { kind, sessionLen: body.session.length, uid: body.uid ?? null };
  } catch {
    return null;
  }
}

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (!message || !message.type) return;

  if (message.type === 'PAIRING_LINKED') {
    handlePairingLinked(message, sender, sendResponse);
    return true; // async sendResponse
  }

  if (message.type === 'CAPTURED_AUTH_FRAME' && message.frame) {
    const senderUrl = (sender && sender.tab && sender.tab.url) || message.url;
    if (!isAllowedBrokerUrl(senderUrl)) {
      console.warn('[G-Bot] Refusing auth frame from unauthorized sender domain');
      return;
    }
    handleCapturedFrame(message.frame, sender.tab ? sender.tab.id : null);
  }
});

async function handlePairingLinked(message, sender, sendResponse) {
  try {
    const patterns = ALLOWED_BROKER_DOMAINS.flatMap((d) => [
      `https://${d}/*`,
      `https://*.${d}/*`
    ]);
    const tabs = await chrome.tabs.query({ url: patterns });

    if (tabs && tabs.length > 0) {
      const targetTab = tabs[0];
      await chrome.tabs.reload(targetTab.id);
      await chrome.tabs.update(targetTab.id, { active: true });
      sendResponse({ tabFound: true });
      return;
    }
  } catch (err) {
    console.warn('[G-Bot] Error checking open broker tabs:', err);
  }
  sendResponse({ tabFound: false });
}

async function handleCapturedFrame(frame, tabId) {
  try {
    const parsed = parseAuthFrame(frame);
    if (!parsed) {
      console.warn('[G-Bot] Captured frame rejected: not a valid Pocket Option auth payload');
      return;
    }
    const isDemo = parsed.kind === 'demo';

    const data = await chrome.storage.local.get([
      'pairingToken',
      'backendUrl',
      'lastDemoFrame',
      'lastRealFrame',
      'lastDemoAt',
      'lastRealAt',
      'lastToken'
    ]);

    const { pairingToken, backendUrl, lastDemoFrame, lastRealFrame, lastDemoAt, lastRealAt, lastToken } = data;

    if (!pairingToken || !backendUrl) {
      console.log('[G-Bot] Captured auth frame, but extension is not linked to G-Bot backend yet.');
      notifyTab(tabId, '⚠️ G-Bot: Please tap "Pair in Browser" in Telegram first to link your bot.', false);
      return;
    }

    if (!isAllowedBackendUrl(backendUrl)) {
      console.error('[G-Bot] Invalid backend URL protocol');
      notifyTab(tabId, '❌ G-Bot: Invalid backend URL protocol configured.', false);
      return;
    }

    // Deduplication check per account kind
    const lastFrame = isDemo ? lastDemoFrame : lastRealFrame;
    const lastAt = isDemo ? (lastDemoAt || 0) : (lastRealAt || 0);
    const now = Date.now();

    if (lastFrame === frame && lastToken === pairingToken && (now - lastAt < 60000)) {
      console.log(`[G-Bot] ${parsed.kind.toUpperCase()} frame already submitted recently. Skipping duplicate.`);
      return;
    }

    console.log(`[G-Bot] Submitting captured ${parsed.kind.toUpperCase()} auth frame to backend`);
    const targetUrl = `${backendUrl.replace(/\/+$/, '')}/api/pair`;

    const response = await fetch(targetUrl, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Authorization': `Bearer ${pairingToken}`
      },
      body: JSON.stringify({
        token: pairingToken,
        ssid: frame,
        kind: parsed.kind
      })
    });

    if (response.ok) {
      const resJson = await response.json().catch(() => ({}));
      const storedKind = (resJson.stored || parsed.kind).toUpperCase();
      const connected = resJson.connected;
      const balance = resJson.balance;

      const update = {
        lastToken: pairingToken,
        lastSuccessAt: now
      };
      if (isDemo) {
        update.lastDemoFrame = frame;
        update.lastDemoAt = now;
      } else {
        update.lastRealFrame = frame;
        update.lastRealAt = now;
      }
      await chrome.storage.local.set(update);

      if (connected) {
        if (chrome.action && chrome.action.setBadgeText) {
          chrome.action.setBadgeText({ text: 'OK' });
          chrome.action.setBadgeBackgroundColor({ color: '#2fb37a' });
        }
        const balStr = balance != null ? ` ($${balance})` : '';
        notifyTab(tabId, `✅ G-Bot: ${storedKind} Account Paired & Connected${balStr}!`, true);
      } else {
        if (chrome.action && chrome.action.setBadgeText) {
          chrome.action.setBadgeText({ text: 'SAV' });
          chrome.action.setBadgeBackgroundColor({ color: '#f59e0b' });
        }
        notifyTab(tabId, `✅ G-Bot: ${storedKind} Session Saved! Check Telegram for status.`, true);
      }
    } else {
      const err = await response.json().catch(() => ({}));
      const msg = (err.detail && err.detail.message) || err.message || `HTTP ${response.status}`;
      console.error('[G-Bot] Failed to pair session:', response.status);
      if (chrome.action && chrome.action.setBadgeText) {
        chrome.action.setBadgeText({ text: 'ERR' });
        chrome.action.setBadgeBackgroundColor({ color: '#ef4444' });
      }
      if (response.status === 401) {
        notifyTab(tabId, '❌ G-Bot: Pairing link expired. Tap "Pair in Browser" in Telegram again.', false);
      } else {
        notifyTab(tabId, `❌ G-Bot Pairing Error: ${msg}`, false);
      }
    }
  } catch (err) {
    console.error('[G-Bot] Network error connecting to G-Bot backend:', err);
    notifyTab(tabId, '❌ G-Bot: Could not reach backend server. Check tunnel status.', false);
  }
}

function notifyTab(tabId, text, success) {
  if (tabId) {
    chrome.tabs.sendMessage(tabId, {
      type: 'GBOT_STATUS_BANNER',
      text: text,
      success: success
    }).catch(() => {});
  }
}
