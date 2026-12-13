// G-Bot Pairing Extension - Background Service Worker (Manifest V3)

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (!message || !message.type) return;

  if (message.type === 'PAIRING_LINKED') {
    handlePairingLinked(message, sender, sendResponse);
    return true; // async sendResponse
  }

  if (message.type === 'CAPTURED_AUTH_FRAME' && message.frame) {
    handleCapturedFrame(message.frame, sender.tab ? sender.tab.id : null);
  }
});

async function handlePairingLinked(message, sender, sendResponse) {
  try {
    const tabs = await chrome.tabs.query({
      url: ['https://pocketoption.com/*', 'https://*.pocketoption.com/*']
    });

    if (tabs && tabs.length > 0) {
      // Reload the first existing Pocket Option tab so WebSocket connects afresh
      const targetTab = tabs[0];
      await chrome.tabs.reload(targetTab.id);
      await chrome.tabs.update(targetTab.id, { active: true });
      sendResponse({ tabFound: true });
      return;
    }
  } catch (err) {
    console.warn('[G-Bot] Error checking open tabs:', err);
  }
  sendResponse({ tabFound: false });
}

async function handleCapturedFrame(frame, tabId) {
  try {
    const data = await chrome.storage.local.get([
      'pairingToken',
      'backendUrl',
      'lastDemoFrame',
      'lastRealFrame',
      'lastToken'
    ]);

    const { pairingToken, backendUrl, lastDemoFrame, lastRealFrame, lastToken } = data;

    if (!pairingToken || !backendUrl) {
      console.log('[G-Bot] Captured auth frame, but extension is not linked to G-Bot backend yet.');
      notifyTab(tabId, '⚠️ G-Bot: Please tap "Pair in Browser" in Telegram first to link your bot.', false);
      return;
    }

    // Determine Demo vs Real to avoid redundant submissions
    const isDemo = frame.includes('"isDemo":1') || frame.includes('"isDemo":"1"');
    const lastFrameForKind = isDemo ? lastDemoFrame : lastRealFrame;

    if (lastFrameForKind === frame && lastToken === pairingToken) {
      console.log('[G-Bot] Frame already submitted for this account type. Skipping duplicate.');
      return;
    }

    console.log('[G-Bot] Submitting captured auth frame to G-Bot backend:', backendUrl);
    const targetUrl = `${backendUrl.replace(/\/+$/, '')}/api/pair`;

    const response = await fetch(targetUrl, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Authorization': `Bearer ${pairingToken}`
      },
      body: JSON.stringify({
        token: pairingToken,
        ssid: frame
      })
    });

    if (response.ok) {
      const resJson = await response.json().catch(() => ({}));
      const storedKind = resJson.stored ? resJson.stored.toUpperCase() : (isDemo ? 'DEMO' : 'REAL');
      console.log('[G-Bot] Session paired successfully:', storedKind);

      const update = {
        lastToken: pairingToken,
        lastSuccessAt: Date.now()
      };
      if (isDemo) {
        update.lastDemoFrame = frame;
      } else {
        update.lastRealFrame = frame;
      }
      await chrome.storage.local.set(update);

      if (chrome.action && chrome.action.setBadgeText) {
        chrome.action.setBadgeText({ text: 'OK' });
        chrome.action.setBadgeBackgroundColor({ color: '#2fb37a' });
      }

      notifyTab(tabId, `✅ G-Bot: ${storedKind} Account Paired Successfully!`, true);
    } else {
      const err = await response.json().catch(() => ({}));
      const msg = (err.detail && err.detail.message) || err.message || `HTTP ${response.status}`;
      console.error('[G-Bot] Failed to pair session:', msg);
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
