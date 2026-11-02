// Connection recovery only; commands are never queued or replayed after a drop.
export function createConnection({browser, token, execute, Socket = WebSocket,
  timers = globalThis, now = Date.now}) {
  let socket = null, heartbeat = null, deadline = null, retry = null;
  let enabled = false, connected = false, inFlight = false, error = '', delay = 1000;
  let queue = Promise.resolve();
  const status = () => ({enabled, connected, connecting: !!socket && !connected, error});
  const badge = text => { browser.action.setBadgeText({text}).catch(() => {}); };
  const serialize = action => {
    const task = queue.then(action);
    queue = task.catch(() => {});
    return task;
  };
  function clearTimers() {
    timers.clearInterval(heartbeat); timers.clearTimeout(deadline); timers.clearTimeout(retry);
    heartbeat = deadline = retry = null;
  }
  function close() {
    const previous = socket;
    socket = null; connected = false; clearTimers();
    if (previous) previous.close();
  }
  function schedule() {
    if (!enabled || retry !== null) return;
    retry = timers.setTimeout(() => {
      retry = null;
      resume().catch(() => {});
    }, delay);
    delay = Math.min(delay * 2, 30000);
  }
  function failed(current, reason) {
    if (socket !== current) return;
    close(); error = reason; badge('OFF'); schedule();
  }
  function start() {
    if (!enabled || socket) return;
    timers.clearTimeout(retry); retry = null;
    if (!token) { error = 'Pairing missing. Run the installer, then reload this extension.'; badge('OFF'); return; }
    let current;
    try { current = new Socket('ws://127.0.0.1:8766/extension'); }
    catch { error = 'Cannot open the local bridge connection.'; badge('OFF'); schedule(); return; }
    socket = current; error = ''; badge('…');
    deadline = timers.setTimeout(() => failed(current, 'Local bridge handshake timed out. Retrying automatically.'), 10000);
    current.onopen = () => {
      if (socket !== current) return;
      current.send(JSON.stringify({type: 'hello', token, version: browser.runtime.getManifest().version,
        capabilities: ['tab_context_v1', 'assembly_sidebar_map_v1', 'display_v1', 'native_modeling_v1', 'element_revision_v1', 'editor_tabs_v1', 'ui_exports_v1', 'chunked_upload_v1', 'chunked_response_v1', 'viewer_mesh_v1']}));
    };
    let lastPong = now(), chunkedResponses = false;
    current.onmessage = async event => {
      if (socket !== current) return;
      let message;
      try { message = JSON.parse(event.data); } catch { return; }
      if (!message || typeof message !== 'object') return;
      if (message.type === 'ready') {
        if (connected) return;
        chunkedResponses = message.capabilities?.includes('chunked_response_v1') === true;
        connected = true; error = ''; delay = 1000; lastPong = now(); badge('ON');
        timers.clearTimeout(deadline); deadline = null;
        // Traffic within Chrome's 30-second idle window keeps the worker alive.
        heartbeat = timers.setInterval(() => {
          if (socket !== current) return;
          if (current.readyState !== Socket.OPEN || now() - lastPong > 45000) {
            failed(current, 'Local bridge stopped responding. Retrying automatically.'); return;
          }
          current.send(JSON.stringify({type: 'ping'}));
        }, 20000);
        return;
      }
      if (message.type === 'pong') { lastPong = now(); return; }
      if (!connected || message.type !== 'command') return;
      let result;
      if (inFlight) result = {error: 'Previous command still running; inspect state before continuing.'};
      else {
        inFlight = true;
        try {
          result = await execute(message.job);
          if (JSON.stringify(result).length > 512 * 1024 * 1024)
            result = {error: 'Result too large; inspect state and narrow the query.'};
        } catch (failure) {
          result = {error: String(failure.message || 'Page execution failed').slice(0, 500)};
        } finally { inFlight = false; }
      }
      // A result belongs only to its original connection, even after reconnecting.
      if (socket === current && current.readyState === Socket.OPEN) {
        const text = JSON.stringify(result);
        if (text.length <= 512 * 1024) {
          current.send(JSON.stringify({type:'result', id:message.id, result}));
        } else if (!chunkedResponses) {
          current.send(JSON.stringify({type:'result', id:message.id, result:{error:
            'Installed companion lacks chunked_response_v1. Restart the updated companion; do not replay mutations.'}}));
        } else {
          for (let offset = 0; offset < text.length; offset += 512 * 1024) {
            // Yield under backpressure rather than queueing the whole response.
            while (current.bufferedAmount > 2 * 1024 * 1024) {
              await new Promise(resolve => timers.setTimeout(resolve, 10));
              if (socket !== current || current.readyState !== Socket.OPEN) return;
            }
            if (socket !== current || current.readyState !== Socket.OPEN) return;
            current.send(JSON.stringify({type:'result_chunk', id:message.id, offset,
              chunk:text.slice(offset, offset + 512 * 1024), done:offset + 512 * 1024 >= text.length}));
          }
        }
      }
    };
    current.onclose = event => failed(current, event.code === 1008
      ? 'Bridge rejected pairing or another browser is connected. Check the installed extension and pairing.'
      : 'Local bridge unavailable. Start your AI client; retrying automatically.');
    // onclose provides the actual close code (including pairing rejection).
    current.onerror = () => { if (socket === current) error = 'Local bridge unavailable. Start your AI client; retrying automatically.'; };
  }
  function resume() {
    return serialize(async () => {
      enabled = !!(await browser.storage.local.get('enabled')).enabled;
      if (enabled) { if (retry === null) start(); }
      else { close(); error = ''; badge('OFF'); }
      return status();
    });
  }
  function setEnabled(value) {
    return serialize(async () => {
      await browser.storage.local.set({enabled: value});
      enabled = value;
      if (enabled) { delay = 1000; start(); }
      else { close(); error = ''; badge('OFF'); }
      return status();
    });
  }
  return {status, resume, connect: () => setEnabled(true), disconnect: () => setEnabled(false)};
}
