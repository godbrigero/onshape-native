import {editorDefaults} from './editor-tabs.js';

export function startPopup(document, browser, timers = globalThis) {
  const status = document.getElementById('status'), dot = document.getElementById('dot');
  const toggle = document.getElementById('toggle'), detail = document.getElementById('connection-detail');
  let state = {enabled: false, connected: false}, unavailable = false, busy = false, refreshing = false;
  let refreshDone = Promise.resolve();
  function render() {
    status.textContent = unavailable ? 'Extension worker unavailable' : state.connected ? 'Connected · :8766' :
      state.connecting ? 'Connecting…' : state.enabled ? 'Waiting for local bridge' : 'Disconnected';
    dot.classList.toggle('on', !unavailable && state.connected);
    toggle.textContent = unavailable ? 'Reload extension' : state.enabled ? 'Disconnect' : 'Connect';
    detail.textContent = unavailable ? 'Reload to restore the background worker, then reopen this popup.' : state.error || '';
    detail.hidden = !detail.textContent;
    toggle.disabled = busy;
  }
  async function request(type) {
    let timeout;
    try {
      const response = await Promise.race([
        browser.runtime.sendMessage({type}),
        new Promise((_, reject) => { timeout = timers.setTimeout(() => reject(new Error('Worker timed out')), 4000); }),
      ]);
      if (!response || response.ok === false) throw new Error('Worker unavailable');
      return response;
    } finally { timers.clearTimeout(timeout); }
  }
  function refresh() {
    if (busy || refreshing) return refreshDone;
    refreshing = true;
    refreshDone = (async () => {
      try { state = await request('status'); unavailable = false; }
      catch { unavailable = true; }
      finally { refreshing = false; if (!busy) render(); }
    })();
    return refreshDone;
  }
  // Wire the button before any asynchronous work, including the first status read.
  toggle.onclick = async () => {
    if (busy) return;
    busy = true; render();
    try {
      await refreshDone;
      if (unavailable) {
        // A broken receiver cannot handle messages. Reload from the popup itself.
        await browser.storage.local.set({enabled: true});
        browser.runtime.reload();
      } else {
        state = await request(state.enabled ? 'disconnect' : 'connect');
        unavailable = false;
      }
    } catch { unavailable = true; }
    finally { busy = false; render(); }
  };
  const mode = document.getElementById('editor-mode'), cleanup = document.getElementById('close-after-work');
  function settingsError() {
    detail.textContent = 'Could not save editor preferences. Reload the extension and try again.';
    detail.hidden = false;
  }
  const preferencesReady = browser.storage.local.get(Object.keys(editorDefaults)).then(saved => {
    const preferences = {...editorDefaults, ...saved};
    mode.value = preferences.editor_mode; cleanup.checked = preferences.close_after_work;
  }).catch(settingsError);
  mode.onchange = () => browser.storage.local.set({editor_mode: mode.value}).catch(settingsError);
  cleanup.onchange = () => browser.storage.local.set({close_after_work: cleanup.checked}).catch(settingsError);
  const ready = Promise.all([refresh(), preferencesReady]);
  const interval = timers.setInterval(refresh, 1000);
  return {ready, refresh, dispose: () => timers.clearInterval(interval)};
}
