import {viewerMesh} from "./viewer-mesh.js";
import {pageCommand} from "./page-adapter.js";
import {restGet} from "./rest-get.js";
import {tabContext, loadedSessionTab} from "./tab-context.js";
import {displayCommand} from "./display-adapter.js";
import {createEditorTabs, matchesEditor, editorUrl} from "./editor-tabs.js";
import {BRIDGE_TOKEN} from "./local-config.js";
import {createConnection} from "./connection.js";

const editors = createEditorTabs(chrome, async (tabId, target) => {
  const results = await chrome.scripting.executeScript({target: {tabId}, world: "MAIN",
    func: pageCommand, args: [{kind: "editor_health", target}]});
  return results[0]?.result;
});
chrome.tabs.onRemoved.addListener(id => { editors.forget(id).catch(() => {}); });

async function resolveTab(job) {
  const tabs = await chrome.tabs.query({url: "https://cad.onshape.com/*"});
  if (job.target) {
    const matches = tabs.filter(t => matchesEditor(t, editorUrl(job.target)));
    if (job.tab_id == null && matches.length === 1) return matches[0];
    const selected = matches.find(t => t.id === job.tab_id);
    if (selected) return selected;
    throw new Error(matches.length ? "Multiple matching tabs; provide tab_id from bridge_status." : "Open the exact target workspace/element in Comet.");
  }
  return loadedSessionTab(tabs, job.tab_id);
}

async function execute(job) {
  if (job.kind === "rest" && job.method === "GET") return restGet(job);
  if (job.kind === "open") return editors.open(job);
  if (job.kind === "editor_tab") return editors.control(job);
  if (job.kind === "tabs") {
    return tabContext(chrome);
  }
  const tab = await resolveTab(job);
  const results = await chrome.scripting.executeScript({target: {tabId: tab.id}, world: "MAIN",
    func: job.kind === "viewer_mesh" ? viewerMesh : job.kind === "display" ? displayCommand : pageCommand, args: [{...job, chunk_response:true}]});
  if (results.length !== 1 || results[0].result === undefined) throw new Error("Page command failed or tab navigated; inspect state before retrying.");
  let result = results[0].result;
  if (result.response_transfer) {
    if (!Number.isSafeInteger(result.length) || result.length < 0 || result.length > 512 * 1024 * 1024)
      throw new Error('Invalid response transfer size.');
    const chunks = []; let offset = 0;
    while (offset < result.length) {
      const reply = await chrome.scripting.executeScript({target:{tabId:tab.id}, world:'MAIN',
        func:pageCommand, args:[{kind:'response_chunk', transfer_id:result.response_transfer, offset}]});
      const part = reply[0]?.result;
      if (!part || typeof part.chunk !== 'string' || !part.chunk.length || part.chunk.length > 512 * 1024 || offset + part.chunk.length > result.length)
        throw new Error('Response transfer interrupted; no request was replayed.');
      chunks.push(part.chunk); offset += part.chunk.length;
      if (part.done !== (offset === result.length)) throw new Error('Response transfer length mismatch.');
    }
    result = JSON.parse(chunks.join(''));
  }
  return {...result, tab_id:tab.id};
}

const connection = createConnection({browser: chrome, token: BRIDGE_TOKEN, execute});
const resume = () => connection.resume().catch(() => {});
// Register listeners synchronously so a cold worker can receive the popup request.
chrome.alarms.onAlarm.addListener(alarm => { if (alarm.name === "native-reconnect") resume(); });
chrome.runtime.onStartup.addListener(resume);
chrome.runtime.onMessage.addListener((message, sender, reply) => {
  // Only this extension's popup can manage its connection; no page messaging.
  if (sender.id !== chrome.runtime.id || sender.url !== chrome.runtime.getURL("popup.html")) return;
  const action = {connect: connection.connect, disconnect: connection.disconnect, status: connection.resume}[message?.type];
  if (!action) return;
  action().then(state => reply({ok: true, ...state}), () => reply({ok: false,
    error: "Could not read or save connection settings. Reload the extension and try again."}));
  return true;
});
// Do not reset an existing alarm on every worker wake; timers alone cannot wake it.
chrome.alarms.get("native-reconnect").then(alarm => {
  if (!alarm) return chrome.alarms.create("native-reconnect", {periodInMinutes: .5});
}).catch(() => {});
resume();
