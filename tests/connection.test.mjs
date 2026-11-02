import test from 'node:test';
import assert from 'node:assert/strict';
import {createConnection} from '../extension/connection.js';
import {startPopup} from '../extension/popup-controller.js';

const flush = async () => { for (let i = 0; i < 20; i++) await Promise.resolve(); };
function clock() {
  let time = 0, next = 1;
  const jobs = new Map();
  const timers = {
    setTimeout(fn, ms) { const id = next++; jobs.set(id, {fn, at: time + ms}); return id; },
    clearTimeout(id) { jobs.delete(id); },
    setInterval(fn, ms) { const id = next++; jobs.set(id, {fn, at: time + ms, interval: ms}); return id; },
    clearInterval(id) { jobs.delete(id); },
  };
  async function advance(ms) {
    const end = time + ms;
    for (;;) {
      const entry = [...jobs].filter(([, job]) => job.at <= end).sort((a, b) => a[1].at - b[1].at)[0];
      if (!entry) break;
      const [id, job] = entry; time = job.at;
      if (job.interval) job.at += job.interval; else jobs.delete(id);
      job.fn(); await flush();
    }
    time = end; await flush();
  }
  return {timers, advance, now: () => time};
}
function fixture({enabled = true, token = 'test-token', execute = async () => ({ok: true})} = {}) {
  const c = clock(), sockets = [], settings = {enabled}, badges = [];
  class Socket {
    static OPEN = 1;
    readyState = 0; sent = [];
    constructor(url) { this.url = url; sockets.push(this); }
    send(data) { assert.equal(this.readyState, 1); this.sent.push(JSON.parse(data)); }
    open() { this.readyState = 1; this.onopen(); }
    receive(data) { return this.onmessage({data: JSON.stringify(data)}); }
    close() { this.readyState = 3; } // The browser delivers close asynchronously.
    drop(code = 1006) { this.readyState = 3; this.onclose({code}); }
  }
  const browser = {
    storage: {local: {get: async () => ({...settings}), set: async value => {Object.assign(settings, value);}}},
    action: {setBadgeText: async value => {badges.push(value.text);}},
    runtime: {getManifest: () => ({version: '0.4.2'})},
  };
  const connection = createConnection({browser, token, execute, Socket, timers: c.timers, now: c.now});
  return {...c, sockets, settings, browser, badges, connection};
}
async function ready(f) {
  await f.connection.resume();
  const socket = f.sockets.at(-1); socket.open(); await socket.receive({type: 'ready', capabilities:['chunked_response_v1']}); return socket;
}

test('a socket is not connected until the authenticated ready handshake', async () => {
  const f = fixture(); await f.connection.resume();
  assert.equal(f.connection.status().connecting, true);
  const s = f.sockets[0]; s.open();
  assert.equal(f.connection.status().connected, false);
  assert.equal(s.sent[0].type, 'hello');
  await s.receive({type: 'ready'});
  assert.equal(f.connection.status().connected, true);
});
test('bridge unavailable at startup retries and preserves enabled preference', async () => {
  const f = fixture(); await f.connection.resume(); f.sockets[0].drop();
  assert.match(f.connection.status().error, /Start your AI client/);
  assert.equal(f.settings.enabled, true);
  await f.advance(1000); assert.equal(f.sockets.length, 2);
  f.sockets[1].drop();
  await f.connection.resume(); // Popup status polling must not bypass backoff.
  await f.advance(1999); assert.equal(f.sockets.length, 2);
  await f.advance(1); assert.equal(f.sockets.length, 3);
  f.sockets[2].open(); await f.sockets[2].receive({type: 'ready'});
  assert.equal(f.connection.status().connected, true);
});
test('manual connect is idempotent and does not interrupt a healthy connection', async () => {
  const f = fixture(), s = await ready(f);
  await Promise.all([f.connection.connect(), f.connection.resume(), f.connection.connect()]);
  assert.equal(f.sockets.length, 1); assert.equal(s.readyState, 1);
});
test('disconnect closes immediately, cancels recovery, and stays disconnected on alarms', async () => {
  const f = fixture(), s = await ready(f);
  await f.connection.disconnect(); s.drop();
  await f.advance(120000); await f.connection.resume();
  assert.equal(f.sockets.length, 1); assert.equal(f.settings.enabled, false);
  assert.equal(f.connection.status().connected, false); assert.equal(f.badges.at(-1), 'OFF');
});
test('serialized settings prevent a delayed startup read from undoing disconnect', async () => {
  const f = fixture(); let resolveRead;
  f.browser.storage.local.get = () => new Promise(resolve => {resolveRead = resolve;});
  const pending = f.connection.resume(); await flush();
  const stop = f.connection.disconnect(); resolveRead({enabled: true});
  await Promise.all([pending, stop]);
  assert.equal(f.settings.enabled, false); assert.equal(f.connection.status().connected, false);
  assert.equal(f.sockets[0].readyState, 3);
});
test('a stalled handshake expires instead of blocking connect forever', async () => {
  const f = fixture(); await f.connection.resume();
  await f.advance(10000);
  assert.match(f.connection.status().error, /handshake timed out/);
  await f.advance(1000); assert.equal(f.sockets.length, 2);
});
test('rejected pairing is visible and never reported as connected', async () => {
  const f = fixture(); await f.connection.resume(); f.sockets[0].open(); f.sockets[0].drop(1008);
  assert.match(f.connection.status().error, /pairing/); assert.equal(f.connection.status().connected, false);
});
test('missing pairing is actionable without attempting a socket', async () => {
  const f = fixture({token: ''}); await f.connection.connect();
  assert.equal(f.sockets.length, 0); assert.match(f.connection.status().error, /Pairing missing/);
});
test('heartbeats keep active connections alive and detect a silent bridge', async () => {
  const f = fixture(), s = await ready(f);
  await f.advance(20000); assert.equal(s.sent.at(-1).type, 'ping');
  await s.receive({type: 'pong'});
  await f.advance(40000); assert.equal(f.connection.status().connected, true);
  await f.advance(20000); assert.equal(f.connection.status().connected, false);
  assert.match(f.connection.status().error, /stopped responding/);
});
test('stale socket callbacks cannot disconnect or execute against a new connection', async () => {
  let executions = 0;
  const f = fixture({execute: async () => {executions++;}}), old = await ready(f);
  old.drop(); await f.advance(1000);
  const current = f.sockets.at(-1); current.open(); await current.receive({type: 'ready'});
  old.drop(); await old.receive({type: 'command', id: 'stale', job: {}});
  assert.equal(executions, 0); assert.equal(f.connection.status().connected, true);
});
test('in-flight work is never replayed or returned on a replacement socket', async () => {
  let resolveJob, executions = 0;
  const f = fixture({execute: () => {executions++; return new Promise(resolve => {resolveJob = resolve;});}});
  const old = await ready(f), pending = old.receive({type: 'command', id: 'original', job: {}});
  old.drop(); await f.advance(1000);
  const current = f.sockets.at(-1); current.open(); await current.receive({type: 'ready'});
  await current.receive({type: 'command', id: 'second', job: {}});
  assert.match(current.sent.at(-1).result.error, /Previous command/);
  resolveJob({saved: true}); await pending;
  assert.equal(executions, 1);
  assert(!current.sent.some(m => m.id === 'original'));
  assert(!old.sent.some(m => m.type === 'result'));
});
test('disabled preference survives worker recreation', async () => {
  const f = fixture({enabled: false}); await f.connection.resume();
  assert.equal(f.sockets.length, 0); await f.connection.connect();
  assert.equal(f.settings.enabled, true); assert.equal(f.sockets.length, 1);
});

function popupFixture(sendMessage) {
  const c = clock(), elements = new Map(), settings = {}, messages = [];
  for (const id of ['status', 'dot', 'toggle', 'connection-detail', 'editor-mode', 'close-after-work'])
    elements.set(id, {textContent: '', classList: {toggle() {}}, disabled: false});
  let reloads = 0;
  const browser = {runtime: {
    sendMessage: async message => {messages.push(message.type); return sendMessage(message);},
    reload: () => {reloads++;},
  }, storage: {local: {get: async () => settings, set: async values => {Object.assign(settings, values);}}}};
  const popup = startPopup({getElementById: id => elements.get(id)}, browser, c.timers);
  return {...c, popup, elements, settings, messages, reloads: () => reloads};
}
test('missing worker shows recovery, loads preferences, and reloads on click', async () => {
  const f = popupFixture(() => {throw new Error('Could not establish connection. Receiving end does not exist.');});
  await f.popup.ready;
  assert.equal(f.elements.get('toggle').textContent, 'Reload extension');
  assert.equal(f.elements.get('close-after-work').checked, true);
  await f.elements.get('toggle').onclick();
  assert.equal(f.reloads(), 1); assert.equal(f.settings.enabled, true);
});
test('silent worker times out so the popup cannot hang forever', async () => {
  const f = popupFixture(() => new Promise(() => {}));
  await f.advance(4000); await f.popup.ready;
  assert.equal(f.elements.get('toggle').textContent, 'Reload extension');
  assert.equal(f.elements.get('toggle').disabled, false);
});
test('connect and disconnect reflect worker replies, including waiting for bridge', async () => {
  const f = popupFixture(({type}) => ({ok: true, enabled: type === 'connect', connected: false,
    error: type === 'connect' ? 'Local bridge unavailable' : ''}));
  await f.popup.ready;
  await f.elements.get('toggle').onclick();
  assert.equal(f.elements.get('status').textContent, 'Waiting for local bridge');
  assert.equal(f.elements.get('toggle').textContent, 'Disconnect');
  assert.match(f.elements.get('connection-detail').textContent, /unavailable/);
  await f.elements.get('toggle').onclick();
  assert.equal(f.elements.get('status').textContent, 'Disconnected');
  assert.deepEqual(f.messages, ['status', 'connect', 'disconnect']);
});
test('a connect message failure is handled and offers worker recovery', async () => {
  const f = popupFixture(({type}) => {
    if (type === 'connect') throw new Error('Receiving end does not exist');
    return {ok: true, enabled: false, connected: false};
  });
  await f.popup.ready; await f.elements.get('toggle').onclick();
  assert.equal(f.elements.get('toggle').textContent, 'Reload extension');
  assert.equal(f.elements.get('toggle').disabled, false);
});
test('click during the initial status read is handled once instead of ignored', async () => {
  let resolveStatus;
  const f = popupFixture(({type}) => type === 'status' ? new Promise(resolve => {resolveStatus = resolve;}) :
    {ok: true, enabled: true, connected: false, connecting: true});
  const click = f.elements.get('toggle').onclick();
  assert.equal(f.elements.get('toggle').disabled, true);
  await f.elements.get('toggle').onclick();
  resolveStatus({ok: true, enabled: false, connected: false});
  await click;
  assert.deepEqual(f.messages, ['status', 'connect']);
  assert.equal(f.elements.get('status').textContent, 'Connecting…');
});

test('large Unicode responses are chunked without replaying execution', async () => {
  const result = {body:'🌍'.repeat(400000)};
  let calls = 0;
  const f = fixture({execute:async()=>{calls++;return result;}}), s = await ready(f);
  await s.receive({type:'command', id:'large', job:{}});
  const chunks = s.sent.filter(m=>m.type==='result_chunk');
  assert(chunks.length > 1);
  let offset = 0;
  for (const chunk of chunks) {
    assert.equal(chunk.id, 'large'); assert.equal(chunk.offset, offset);
    assert(chunk.chunk.length <= 512 * 1024); offset += chunk.chunk.length;
  }
  assert.equal(chunks.at(-1).done, true);
  assert.deepEqual(JSON.parse(chunks.map(c=>c.chunk).join('')), result);
  assert.equal(calls, 1);
});
