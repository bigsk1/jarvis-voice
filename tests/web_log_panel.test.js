/** The in-chat Server Logs panel, using the shipped script and socket event names. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

function setup() {
  const handlers = {};
  const sent = [];
  const socket = {
    connected: true,
    on(name, fn) { handlers[name] = fn; },
    emit(name, data) { sent.push({ name, data }); },
  };
  const controls = ['llm', 'tool', 'workflow'].map(source => ({
    dataset: { source }, addEventListener() {}, classList: { toggle() {} },
  }));
  const element = {
    style: { setProperty() {} }, classList: { add() {}, remove() {} }, dataset: {},
    addEventListener() {}, querySelectorAll() { return controls; },
  };
  let saved = { collapsed: false, height: 250, enabledSources: ['tool', 'obsolete'] };
  const sandbox = {
    window: {}, document: { body: element, getElementById: () => element },
    localStorage: {
      getItem() { return JSON.stringify(saved); },
      setItem(key, value) { saved = JSON.parse(value); },
    },
  };
  const source = fs.readFileSync(path.join(__dirname, '../jarvis-web/client/js/logs.js'), 'utf8');
  vm.runInNewContext(source, sandbox);
  const panel = new sandbox.window.LogPanelManager(socket);
  const rows = [];
  panel._addEntry = (entry, historical) => rows.push([entry.title, historical]);
  panel._addSystemEntry = () => { rows.length = 0; };
  return { panel, handlers, rows, sent, saved: () => saved };
}

const history = {
  sources: ['tool'], cursors: { tool: 'end' },
  history: [{ source: 'tool', title: 'earlier' }, { source: 'llm', title: 'filtered' }],
};

test('first open replays, live advances the cursor, clear and reconnect keep it page-local', () => {
  const { panel, handlers, sent, rows, saved } = setup();
  assert.equal(panel.isCollapsed, true);
  assert.equal(sent.length, 0);
  panel.open();
  assert.equal(sent[0].name, 'logs:subscribe');
  assert.deepEqual([...sent[0].data.sources], ['tool']);
  handlers['logs:subscribed'](history);
  handlers['logs:entry']({ source: 'tool', cursor: 'next', title: 'now' });
  assert.deepEqual(rows, [['earlier', true], ['now', false]]);
  panel._clearEntries();
  panel.close();
  assert.equal(sent.at(-1).name, 'logs:unsubscribe');
  handlers['logs:unsubscribed']();
  panel.open();
  assert.equal(sent.at(-1).data.after.tool, 'next');
  handlers['logs:subscribed']({ sources: ['tool'], history: [], cursors: {tool: 'newest'} });
  assert.deepEqual(rows, []);
  handlers.disconnect();
  handlers.connect();
  assert.equal(sent.at(-1).name, 'logs:subscribe');
  assert.equal(sent.at(-1).data.after.tool, 'newest');
  assert.deepEqual(saved(), { height: 250, autoScroll: true, enabledSources: ['tool'] });
});

test('closing or clearing during the initial replay cannot revive old rows', () => {
  const { panel, handlers, sent, rows } = setup();
  panel.open();
  panel.close();
  handlers['logs:subscribed'](history);
  assert.deepEqual(rows, []);
  assert.equal(sent.at(-1).name, 'logs:unsubscribe');
  handlers['logs:unsubscribed']();
  panel.open();
  assert.equal(sent.at(-1).data.after.tool, undefined);
  panel._clearEntries();
  handlers['logs:subscribed'](history);
  assert.deepEqual(rows, []);
  handlers.disconnect();
  handlers.connect();
  assert.equal(sent.at(-1).data.after.tool, 'end');
});

test('a filter switched off during first open can still show its history later', () => {
  const { panel, handlers, sent, rows } = setup();
  panel.open();
  panel.enabledSources.delete('tool');
  panel._syncSubscription();
  handlers['logs:subscribed'](history);
  assert.equal(sent.at(-1).name, 'logs:set_sources');
  assert.deepEqual(rows, []);
  handlers['logs:subscribed']({ sources: [], history: [], cursors: {} });
  panel.enabledSources.add('tool');
  panel._syncSubscription();
  assert.equal(sent.at(-1).data.after.tool, undefined);
  handlers['logs:subscribed'](history);
  assert.deepEqual(rows, [['earlier', true]]);
});
