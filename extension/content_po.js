// G-Bot Pairing Extension - Pocket Option Content Script (Isolated Execution World)
(() => {
  // Check if declarative MAIN-world hook is active; inject fallback if browser didn't run it
  if (!window.__gbot_ws_hook_installed) {
    try {
      const script = document.createElement('script');
      script.src = chrome.runtime.getURL('injected.js');
      script.onload = function () {
        this.remove();
      };
      (document.head || document.documentElement).appendChild(script);
    } catch (e) {
      console.warn('[G-Bot Extension] Fallback injection note:', e);
    }
  }

  // Listen for auth frame captured in the page context
  window.addEventListener('message', (event) => {
    if (event.source !== window || !event.data) return;
    if (event.data.type === 'GBOT_AUTH_FRAME' && event.data.frame) {
      chrome.runtime.sendMessage({
        type: 'CAPTURED_AUTH_FRAME',
        frame: event.data.frame,
        kind: event.data.kind,
        uid: event.data.uid,
        url: window.location.href
      });
    }
  });

  // Listen for feedback messages from background worker
  chrome.runtime.onMessage.addListener((msg) => {
    if (msg && msg.type === 'GBOT_STATUS_BANNER') {
      showStatusBanner(msg.text, msg.success);
    }
  });

  function showStatusBanner(text, success) {
    const existing = document.getElementById('gbot-po-banner');
    if (existing) existing.remove();

    const banner = document.createElement('div');
    banner.id = 'gbot-po-banner';
    banner.style.cssText = `
      position: fixed;
      top: 20px;
      right: 20px;
      background: ${success ? '#1b4d3e' : '#5c1d1d'};
      color: #ffffff;
      border: 1px solid ${success ? '#2fb37a' : '#e5604f'};
      padding: 14px 20px;
      border-radius: 8px;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      font-size: 14px;
      font-weight: 600;
      z-index: 2147483647;
      box-shadow: 0 6px 24px rgba(0,0,0,0.6);
      transition: opacity 0.5s ease;
    `;
    banner.textContent = text;
    document.documentElement.appendChild(banner);
    setTimeout(() => {
      banner.style.opacity = '0';
      setTimeout(() => banner.remove(), 500);
    }, 6000);
  }
})();
