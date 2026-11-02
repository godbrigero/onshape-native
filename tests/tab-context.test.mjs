import test from 'node:test';
import assert from 'node:assert/strict';
import {tabContext, loadedSessionTab} from '../extension/tab-context.js';

test('session POSTs skip discarded tabs without overriding explicit selection', () => {
  const tabs = [{id: 1, discarded: true}, {id: 2, active: false}, {id: 3, active: true}];
  assert.equal(loadedSessionTab(tabs).id, 3);
  assert.equal(loadedSessionTab(tabs.slice(0, 2)).id, 2);
  assert.equal(loadedSessionTab(tabs, 2).id, 2);
  assert.throws(() => loadedSessionTab(tabs, 1), /loaded Onshape/);
  assert.throws(() => loadedSessionTab(tabs, 99), /loaded Onshape/);
  assert.throws(() => loadedSessionTab([]), /loaded Onshape/);
});

test('reports host-scoped tabs and last-focused normal window without selecting a tab', async () => {
  const browser = {
    tabs: {query: async filter => {
      assert.deepEqual(filter, {url: 'https://cad.onshape.com/*'});
      return [{id: 1, windowId: 10, active: true, title: 'Background window', url: 'https://cad.onshape.com/documents/one'},
              {id: 2, windowId: 20, active: true, title: 'Current', url: 'https://cad.onshape.com/documents/two'}];
    }},
    windows: {getLastFocused: async filter => {
      assert.deepEqual(filter, {windowTypes: ['normal']}); return {id: 20, focused: false};
    }},
  };
  const result = await tabContext(browser);
  assert.equal(result.last_focused_window_id, 20);
  assert.equal(result.tabs[1].window_id, 20);
  assert.equal(result.tabs[0].active, true);
  assert.equal(result.browser_window_focused, false); // Codex can have app focus.
});

test('window closing race returns unknown context, never an invented current tab', async () => {
  const result = await tabContext({tabs: {query: async () => [{id: 1}]},
    windows: {getLastFocused: async () => {throw new Error('Window closed');}}});
  assert.equal(result.last_focused_window_id, null);
});

test('tab inventory exposes owned editor cleanup policy but not stale ownership', async () => {
  const url = `https://cad.onshape.com/documents/${'a'.repeat(24)}/w/${'b'.repeat(24)}/e/${'c'.repeat(24)}`;
  const record = {url, window_id: 10, mode: 'shadow', close_after_work: true};
  const context = await tabContext({
    tabs: {query: async () => [{id: 1, windowId: 10, url, discarded: true}, {id: 2, windowId: 20, url}]},
    storage: {session: {get: async () => ({managedEditors: {1: record, 2: record}})}},
    windows: {getLastFocused: async () => ({id: 20})},
  });
  assert.equal(context.tabs[0].managed, true); assert.equal(context.tabs[0].mode, 'shadow');
  assert.equal(context.tabs[0].discarded, true); assert.equal(context.tabs[0].close_after_work, true);
  assert.equal(context.tabs[1].managed, false); assert.equal(context.tabs[1].close_after_work, false);
});
