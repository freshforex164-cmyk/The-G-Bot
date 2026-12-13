// G-Bot Pairing Extension - Page-level WebSocket Hook
(() => {
  if (window.__gbot_ws_hook_installed) return;
  window.__gbot_ws_hook_installed = true;

  const originalSend = WebSocket.prototype.send;
  WebSocket.prototype.send = function (data) {
    try {
      if (typeof data === 'string' && data.startsWith('42["auth",')) {
        window.postMessage({
          type: 'GBOT_AUTH_FRAME',
          frame: data
        }, '*');
      }
    } catch (err) {
      // Never disrupt normal WebSocket communication
    }
    return originalSend.apply(this, arguments);
  };
  console.log('[G-Bot Extension] WebSocket interceptor active on Pocket Option.');
})();
