// Fleet: one header in the owner's own words, each number a filter on the same list.
//
// Owner, 2026-12-02: *"i just need simple sorting. working and not working. and versions behind,
// offline, lite mode."* The header is those buckets, counted from the same rows the Groups list
// draws, so a chip's number is exactly what pressing it shows.
const assert = require('node:assert/strict');
const test = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../gateway/admin_ui.html'), 'utf8');

function between(start, end) {
  const first = source.indexOf(start);
  const last = source.indexOf(end, first + 1);
  if (first < 0 || last < 0) throw new Error(`admin_ui.html moved: ${start}`);
  return source.slice(first, last);
}
function esc(value) {
  return String(value ?? '').replace(/[&<>"']/g,
    c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}
function element(extra = {}) {
  return { innerHTML: '', textContent: '', value: '', options: [], selectedOptions: [],
    dataset: {}, querySelector: () => null,
    classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
    hidden: true, appendChild() {}, replaceChildren() {}, remove() {}, insertAdjacentHTML() {},
    addEventListener() {}, ...extra };
}
const IDS = ['fleet-filter', 'fleet-sort', 'fleet-location', 'fleet-search', 'fleet-status',
  'fleet-warnings', 'fleet-body', 'fleet-summary', 'fleet-machines-wrap', 'fleet-active-filters',
  'fleet-facet-state', 'fleet-facet-issues', 'fleet-facet-version', 'fleet-facet-network',
  'fleet-filters', 'fleet-show-wrap', 'fleet-machine-filters', 'fleet-filter-count',
  'fleet-threshold-note', 'fleet-warning-settings', 'fleet-tabs', 'fleet-drops', 'fleet-capacity',
  'fleet-locations-wrap', 'fleet-locations-status', 'fleet-issues'];

function harness(payload) {
  const nodes = new Map(IDS.map(id => [id, element()]));
  const ctx = vm.createContext({
    document: { getElementById: id => nodes.get(id), querySelector: () => null,
      querySelectorAll: () => [], activeElement: null },
    window: {}, esc, ago: () => 'just now',
    FLEET_STATES: { working: ['info', 'Working'], offline: ['bad', 'Offline'],
      ready: ['ok', 'Ready'], needs_attention: ['warn', 'Needs attention'],
      long_idle: ['', 'Idle'], just_finished: ['ok', 'Just finished'] },
    state: { view: 'fleet' }, nodes,
    api: async () => payload,
    Date, Number, Math, isFinite, setTimeout, clearTimeout, JSON,
  });
  vm.runInContext(`globalThis.uiConfirm = async () => true; globalThis.uiAlert = async () => {};`, ctx);
  vm.runInContext(between("let fleetFilter = 'all';", 'async function loadJobs()'), ctx);
  vm.runInContext('globalThis.__setPayload = value => { lastFleetPayload = value; };', ctx);
  return { ctx, nodes };
}

function machine(state, overrides = {}) {
  return { machine: state, label: state, location: 'Blue Room', location_id: 'L1',
    state, reachable: true, hub_version: '0.6.245', version_status: 'latest',
    history: { observed: true, drops_day: 0, problematic: false }, causes: [], ...overrides };
}

const PAYLOAD = {
  machines: [machine('working'), machine('working'), machine('ready'), machine('offline',
    { reachable: false })],
  locations: [
    { id: 'up', label: 'Up', reachable: true },
    { id: 'down1', label: 'Down one', reachable: false },
    { id: 'down2', label: 'Down two', reachable: false },
  ],
  summary: {},
};

test('the header counts the list in the owner’s words, and nothing else', () => {
  const { ctx, nodes } = harness(PAYLOAD);
  ctx.__setPayload(PAYLOAD);
  vm.runInContext('renderFleetCapacity(lastFleetPayload)', ctx);
  const html = nodes.get('fleet-capacity').innerHTML;
  // Four machines and three sites are rows. 4 working (3 Macs + the site that answers),
  // 3 not working (1 offline Mac + 2 sites that did not answer).
  assert.match(html, /class="fleet-lead-number">3</);
  assert.match(html, /not working/);
  assert.match(html, />4 working</);
  assert.match(html, />1 offline</);
  assert.match(html, />2 not answering</);
  assert.match(html, />0 behind on version</);
  assert.match(html, />0 lite mode</);
  assert.match(html, />0 not checked</);
});

test('a machine behind on version reads differently from an offline one', () => {
  const { ctx } = harness(PAYLOAD);
  const behind = { ...PAYLOAD, machines: [
    machine('ready', { machine: 'behind1', label: 'behind1', version_status: 'behind' }),
    machine('offline', { machine: 'gone1', label: 'gone1', reachable: false }),
  ], locations: [] };
  ctx.__setPayload(behind);
  assert.equal(vm.runInContext("fleetBucket({kind:'machine', row: lastFleetPayload.machines[0]}).why", ctx),
    'Behind on version');
  assert.equal(vm.runInContext("fleetBucket({kind:'machine', row: lastFleetPayload.machines[1]}).why", ctx),
    'Offline');
  const groups = vm.runInContext("fleetItems(lastFleetPayload).map(fleetGroupRow).join('')", ctx);
  assert.match(groups, /Behind on version/);
  assert.match(groups, /Offline/);
});

test('a row with no state and no reachability is Not checked, never Working', () => {
  const { ctx } = harness(PAYLOAD);
  ctx.__setPayload(PAYLOAD);
  assert.equal(vm.runInContext(
    "fleetBucket({kind:'machine', row: {machine:'x', reachable:null}}).key", ctx), 'notchecked');
});

test('a chip filters the Groups list to exactly the rows it counted', () => {
  const { ctx } = harness(PAYLOAD);
  ctx.__setPayload(PAYLOAD);
  assert.equal(vm.runInContext("fleetCapacityCount(lastFleetPayload, 'offline')", ctx), 1);
  vm.runInContext("fleetPickStatus('offline')", ctx);
  assert.equal(vm.runInContext('fleetTab', ctx), 'groups');
  assert.equal(vm.runInContext('fleetFilter', ctx), 'offline');
  assert.equal(vm.runInContext('fleetVisible(fleetItems(lastFleetPayload)).length', ctx), 1);
  // Pressing the same chip again shows everything.
  vm.runInContext("fleetPickStatus('offline')", ctx);
  assert.equal(vm.runInContext('fleetFilter', ctx), 'all');
  assert.equal(vm.runInContext('fleetVisible(fleetItems(lastFleetPayload)).length', ctx), 7);
});

test('a site that does not answer is its own slice, not "offline"', () => {
  const { ctx } = harness(PAYLOAD);
  ctx.__setPayload(PAYLOAD);
  vm.runInContext("fleetPickStatus('notanswering')", ctx);
  const rows = vm.runInContext('fleetVisible(fleetItems(lastFleetPayload))', ctx);
  assert.deepEqual([...rows.map(item => item.row.label)], ['Down one', 'Down two']);
});

test('the default order puts Not working first, then Not checked, then Working', () => {
  const { ctx } = harness(PAYLOAD);
  const order = { ...PAYLOAD, machines: [
    machine('ready', { machine: 'fine', label: 'fine' }),
    machine('offline', { machine: 'gone', label: 'gone', reachable: false }),
    machine('ready', { machine: 'stale', label: 'stale', last_known: true }),
  ], locations: [] };
  ctx.__setPayload(order);
  const labels = vm.runInContext(
    'fleetVisible(fleetItems(lastFleetPayload)).map(item => item.row.label)', ctx);
  assert.deepEqual([...labels], ['gone', 'stale', 'fine']);
});
