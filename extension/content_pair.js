// G-Bot Pairing Extension - Pair Page Token Capture
(() => {
  // Only execute on /pair endpoints
  if (!window.location.pathname.startsWith('/pair') && !window.location.pathname.startsWith('/login')) {
    return;
  }

  function extractToken() {
    // 1. Check URL hash (#t=...)
    const hash = window.location.hash || '';
    if (hash.includes('t=')) {
      const match = hash.match(/t=([^&]+)/);
      if (match && match[1]) {
        return decodeURIComponent(match[1]);
      }
    }
    // 2. Check query parameters (?t=...)
    const params = new URLSearchParams(window.location.search);
    if (params.has('t')) {
      return params.get('t');
    }
    // 3. Check sessionStorage preserved across page navigation/reloads
    try {
      const saved = sessionStorage.getItem('gbot_pair_token');
      const savedAt = parseInt(sessionStorage.getItem('gbot_pair_saved_at') || '0', 10);
      if (saved && (Date.now() - savedAt < 15 * 60 * 1000)) {
        return saved;
      }
    } catch (e) {}
    return null;
  }

  function markExtensionActive() {
    window.__GBOT_EXTENSION_ACTIVE__ = true;
    const banner = document.getElementById('ext-status');
    if (banner) {
      banner.style.display = 'block';
      banner.textContent = '⚡ G-Bot Extension Detected: Auto-pairing active!';
      banner.className = 'ext-banner good';
    }
    window.postMessage({ type: 'GBOT_EXT_READY' }, '*');
  }

  function linkToken(token) {
    if (!token) return;
    const backendUrl = window.location.origin;

    chrome.storage.local.set({
      pairingToken: token,
      backendUrl: backendUrl,
      linkedAt: Date.now()
    }, () => {
      console.log('[G-Bot Extension] Pairing token linked with backend:', backendUrl);
      showBanner('✅ Pairing linked! Connecting to Pocket Option...', 'good');

      // Inform background worker to check if Pocket Option is already open
      chrome.runtime.sendMessage({
        type: 'PAIRING_LINKED',
        backendUrl: backendUrl,
        token: token
      }, (resp) => {
        // If not already handled by background worker, redirect after brief delay
        setTimeout(() => {
          if (!resp || !resp.tabFound) {
            window.location.href = 'https://pocketoption.com/en/login';
          }
        }, 1200);
      });
    });
  }

  function showBanner(text, type) {
    const existing = document.getElementById('gbot-pair-banner');
    if (existing) existing.remove();

    const banner = document.createElement('div');
    banner.id = 'gbot-pair-banner';
    banner.style.cssText = `
      position: fixed;
      top: 16px;
      left: 50%;
      transform: translateX(-50%);
      background: ${type === 'good' ? '#1b4d3e' : '#5c1d1d'};
      color: #ffffff;
      border: 1px solid ${type === 'good' ? '#2fb37a' : '#e5604f'};
      padding: 12px 24px;
      border-radius: 8px;
      font-family: system-ui, -apple-system, sans-serif;
      font-size: 15px;
      font-weight: 600;
      z-index: 2147483647;
      box-shadow: 0 4px 16px rgba(0,0,0,0.5);
      text-align: center;
    `;
    banner.textContent = text;
    if (document.body) {
      document.body.prepend(banner);
    } else {
      document.addEventListener('DOMContentLoaded', () => document.body.prepend(banner));
    }
  }

  // Attempt immediate extraction
  const token = extractToken();
  if (token) {
    linkToken(token);
  }

  // Also listen for postMessage from pair_page.html
  window.addEventListener('message', (event) => {
    if (event.source !== window || !event.data) return;
    if (event.data.type === 'GBOT_PAIR_TOKEN' && event.data.token) {
      linkToken(event.data.token);
    }
  });

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', markExtensionActive);
  } else {
    markExtensionActive();
  }
})();
