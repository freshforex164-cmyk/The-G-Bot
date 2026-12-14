// G-Bot Pairing Extension - Page-level WebSocket Hook (MAIN Execution World)
(() => {
  if (window.__gbot_ws_hook_installed) return;
  window.__gbot_ws_hook_installed = true;

  function safeParseAuth(data) {
    if (typeof data !== 'string' || !data.startsWith('42["auth",')) {
      return null;
    }
    try {
      const parsed = JSON.parse(data.slice(2));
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
      if (!kind) {
        return null;
      }
      return { kind, uid: body.uid ?? null };
    } catch {
      return null;
    }
  }

  const originalSend = WebSocket.prototype.send;
  WebSocket.prototype.send = function (data) {
    try {
      const authInfo = safeParseAuth(data);
      if (authInfo) {
        window.postMessage({
          type: 'GBOT_AUTH_FRAME',
          frame: data,
          kind: authInfo.kind,
          uid: authInfo.uid
        }, '*');
      }
    } catch (err) {
      // Never disrupt normal WebSocket communication
    }
    return originalSend.apply(this, arguments);
  };
  console.log('[G-Bot Extension] WebSocket interceptor active in MAIN world.');
})();
