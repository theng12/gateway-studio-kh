// The Browser workers pane (Providers > Browser workers), run in a VM over the page's own source.
//
// What it must not get wrong: a switched-off Gateway (404) reads "off", not an error; unreported
// credits read "unknown", never 0; server text is escaped; pairing and unpairing are drawn only
// in this Mac's app; the token is shown once and dropped on Done; an unknown pairing outcome
// says so instead of inviting a second Pair (which would revoke the first token).

const assert = require('node:assert/strict');
const test = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../gateway/admin_ui.html'), 'utf8');
const start = source.indexOf('function ewAgo(');
const end = source.indexOf('// Pools -- one name', start);
assert.ok(start > 0 && end > start, 'admin_ui.html moved: the Browser workers block');
const block = source.slice(start, end);

function esc(value) {
  return String(value ?? '').replace(/[&<>"']/g,
    c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

function el(value = '') {
  return { value, innerHTML: '', textContent: '', className: '', disabled: false, style: {}, dataset: {},
    type: 'text', setAttribute() {}, getAttribute() { return null; } };
}

function page({ inApp = true, answers = [], confirmValue = true } = {}) {
  const nodes = Object.fromEntries(['ew-workers', 'ew-pair', 'ew-token', 'ew-token-value', 'ew-token-label',
    'ew-msg', 'ew-worker-id', 'ew-kind', 'ew-manager', 'ew-manager-id', 'ew-accounts',
    'ew-pair-toggle', 'ew-more-btn', 'ew-status', 'ew-test-0', 'ew-test-1', 'ew-base'].map(id => [id, el()]));
  const calls = [];
  const scope = [];
  const context = {
    esc, IN_APP: inApp, Date, JSON, Math,
    state: { providers: [] },
    location: { origin: 'http://127.0.0.1:8787' },
    confirm: () => confirmValue,
    document: {
      getElementById: id => nodes[id] || null,
      querySelectorAll: selector => selector === '[data-ew-scope]:checked' ? scope : [],
    },
    api: async (p, opts = {}) => {
      if (p.startsWith('/providers')) return { providers: [] };
      calls.push([p, opts.method || 'GET', opts.body]);
      const next = answers.shift();
      if (next instanceof Error) throw next;
      return next;
    },
  };
  vm.createContext(context);
vm.runInContext(`globalThis.uiConfirm = async (t) => (typeof confirm === 'function' ? confirm(t) : true);
globalThis.uiAlert = async (t) => { if (typeof alert === 'function') alert(t); };
globalThis.uiPrompt = async (t, v) => (typeof prompt === 'function' ? prompt(t, v) : v);`, context);

  vm.runInContext(block, context);
  return { context, nodes, calls, scope };
}

function failure(status, message = 'x', ambiguous = false) {
  return Object.assign(new Error(message), { status, ambiguous });
}

test('the rotate consequence sits beside the button, not only after clicking', () => {
  const { context } = page();
  const html = context.ewCard(WORKER);
  assert.ok(html.includes('Rotate turns dispatch off'), 'the visible hint is missing');
  assert.ok(html.includes('title="Issues a new token'), 'the button has no title');
});

test('a minted token is masked, and Show reveals it without losing the value', async () => {
  const { context, nodes } = page();
  const field = nodes['ew-token-value'];
  field.value = 'ekw_secret';
  field.type = 'password';
  const btn = el();
  context.ewTokenReveal(btn);
  assert.equal(field.type, 'text');
  assert.equal(btn.textContent, 'Hide');
  assert.equal(field.value, 'ekw_secret');
  context.ewTokenReveal(btn);
  assert.equal(field.type, 'password');
  assert.equal(btn.textContent, 'Show');
});

test('the page says the saved token can be shown again on this Mac', () => {
  assert.ok(source.includes('private worker-token file'), 'where it is kept is missing');
  assert.ok(source.includes('Show or Copy it again'), 'the owner’s call is missing');
  assert.ok(source.includes('Rotate replaces it'), 'rotate is explained');
  assert.ok(!source.includes('never read again'), 'the old one-show promise is gone');
});

test('Rotate posts the same worker and kind, shows a new token, and says dispatch is off', async () => {
  const { context, calls, nodes } = page({ answers: [{ token: 'ekw_new' }] });
  const btn = el();
  await context.ewRotate('chrome-<a>', 'video', btn);
  assert.deepEqual(calls[0][0], '/extension-workers');
  assert.equal(calls[0][1], 'POST');
  assert.deepEqual(JSON.parse(calls[0][2]), { worker_id: 'chrome-<a>', kind: 'video' });
  assert.equal(nodes['ew-token-value'].value, 'ekw_new');
  assert.equal(nodes['ew-token-value'].type, 'password');
  assert.ok(nodes['ew-msg'].textContent.includes('dispatch is off'));
  assert.equal(btn.disabled, false);
});

test('an unknown rotate outcome says so rather than inviting a second attempt', async () => {
  const { context, nodes } = page({ answers: [failure(500, 'boom', true)] });
  await context.ewRotate('chrome-<a>', 'video', el());
  assert.ok(nodes['ew-msg'].textContent.includes('Not known whether the token was rotated'));
});

const WORKER = {
  worker_id: 'chrome-<a>', kind: 'video', has_live_token: true, online: true,
  last_seen_at: Date.now() / 1000 - 5, credits: null, extension_version: null, queue_depth: 0,
  current_job: null, held_jobs: [], created_at: 1, revoked_at: null,
};

test('a switched-off Gateway reads off, not an error, and hides pairing', async () => {
  const { context, nodes } = page({ answers: [failure(404, 'Not Found')] });
  await context.loadExtensionWorkers();
  // The next step is said once, in the status line; the empty box does not repeat it.
  assert.match(nodes['ew-status'].innerHTML, /Browser workers are off/);
  assert.match(nodes['ew-status'].innerHTML, /GATEWAY_EXTENSION_WORKERS/, 'the switch is named');
  assert.match(nodes['ew-status'].innerHTML, /Settings → Browser workers/,
    'the place to turn it on is named, in the app, not a hand edit');
  assert.match(nodes['ew-workers'].innerHTML, /Nothing to list while browser workers are off/);
  assert.doesNotMatch(nodes['ew-workers'].innerHTML, /GATEWAY_EXTENSION_WORKERS/, 'the fix is not repeated in the box');
  assert.doesNotMatch(nodes['ew-workers'].innerHTML, /Could not/);
  assert.equal(nodes['ew-pair'].style.display, 'none');
  assert.equal(nodes['ew-manager'].style.display, 'none');
  assert.equal(nodes['ew-accounts'].innerHTML, '');
});

test('unreported credits read unknown, server text is escaped, unpair only in the app', async () => {
  const app = page({ answers: [{ workers: [WORKER] }] });
  await app.context.loadExtensionWorkers();
  const html = app.nodes['ew-workers'].innerHTML;
  assert.match(html, /unknown — not reported yet/);
  assert.doesNotMatch(html, /chrome-<a>/);
  assert.match(html, /chrome-&lt;a&gt;/);
  assert.match(html, /Unpair/, 'the app can unpair from the card overflow');
  // One primary action on the pane: Pair a worker reveals the form; Mint manager lives in ⋯.
  assert.equal(app.nodes['ew-pair-toggle'].style.display, '');
  assert.equal(app.nodes['ew-pair'].style.display, 'none');
  assert.equal(app.nodes['ew-manager'].style.display, 'none');

  const browser = page({ inApp: false, answers: [{ workers: [WORKER] }] });
  await browser.context.loadExtensionWorkers();
  assert.doesNotMatch(browser.nodes['ew-workers'].innerHTML, /Unpair/);
  assert.doesNotMatch(browser.nodes['ew-workers'].innerHTML, /manager scope/);
  assert.equal(browser.nodes['ew-pair'].style.display, 'none');
  assert.equal(browser.nodes['ew-manager'].style.display, 'none');
  assert.equal(browser.nodes['ew-pair-toggle'].style.display, 'none');
});

test('stated credits, a current job and held jobs are drawn', () => {
  const { context } = page();
  const html = context.ewCard({
    ...WORKER, credits: { value: 0, source: 'flow.nzlxg', observedAt: '2026-11-09T10:00:00Z' },
    current_job: { jobId: 'job_1', phase: 'generating', message: null }, held_jobs: ['job_0'],
  });
  assert.match(html, /0 Flow credits/);   // a stated 0 is a claim, drawn as 0
  assert.match(html, /job_1 — generating/);
  assert.match(html, /Held, outcome unknown: job_0/);
});

test('each worker shows its own state, freshness and actual versus desired pacing', () => {
  const { context } = page();
  const state = {
    observed_at: Date.now() / 1000 - 30, connection: 'connected', sign_in: 'signed_in',
    readiness: 'ready', activity: 'idle', paused: false, enabled: true, attention: false,
    next_eligible_at: null, pacing: { minSeconds: 5, maxSeconds: 15 },
  };
  const fresh = context.ewCard({
    ...WORKER, fresh: true, receivedAt: Date.now() / 1000,
    control: { pacing: { minSeconds: 10, maxSeconds: 30 } }, state,
  });
  assert.match(fresh, /State \(fresh, observed/);
  assert.match(fresh, /connection connected · sign-in signed_in/);
  assert.match(fresh, /Readiness: ready · activity: idle/);
  assert.match(fresh, /Pacing: 5–15 s actual · 10–30 s desired · next eligible: unknown/);

  const stale = context.ewCard({ ...WORKER, fresh: false, control: { pacing: null }, state });
  assert.match(stale, /State \(stale/);
  assert.match(stale, /Pacing: 5–15 s actual · unknown desired/);
  assert.match(context.ewCard(WORKER), /State: unknown — not reported yet · pacing unknown desired/);
});

test('the token is shown once and dropped on Done', async () => {
  const { context, nodes, calls } = page({ answers: [{ ok: true, worker_id: 'w', token: 'ekw_once' }, { workers: [] }] });
  nodes['ew-worker-id'].value = ' w ';
  await context.ewPair(el());
  assert.deepEqual(calls[0], ['/extension-workers', 'POST', JSON.stringify({ worker_id: 'w', kind: 'video' })]);
  assert.equal(nodes['ew-token-value'].value, 'ekw_once');
  assert.doesNotMatch(nodes['ew-msg'].textContent, /ekw_/);
  context.ewTokenDone();
  assert.equal(nodes['ew-token-value'].value, '');
  assert.equal(nodes['ew-token'].style.display, 'none');
});

test('an unknown pairing outcome says so and shows no token', async () => {
  const { context, nodes } = page({ answers: [failure(502, 'gateway gone', true)] });
  nodes['ew-worker-id'].value = 'w';
  await context.ewPair(el());
  assert.match(nodes['ew-msg'].textContent, /Not known whether pairing happened/);
  assert.equal(nodes['ew-token-value'].value, '');
});

test('unpair calls DELETE with the id encoded', async () => {
  const { context, calls } = page({ answers: [{ ok: true, revoked: 1 }, { workers: [] }] });
  await context.ewRevoke('a/b', el());
  assert.deepEqual(calls[0].slice(0, 2), ['/extension-workers/a%2Fb', 'DELETE']);
});

const ACCOUNT = {
  provider: 'flow', account_id: 'acct-1', source: 'flow.account',
  observed_at: Date.now() / 1000 - 600, received_at: Date.now() / 1000 - 590,
  connection: 'connected', sign_in: 'signed_in', readiness: 'ready', activity: 'idle',
  attention: false, paused: true, enabled: false, gateway_enabled: false, next_eligible_at: null,
  plan: 'Plus', credit_buckets: null, balance: null, reset_at: null, fresh: false,
  reserved: 0, available: null, reservation_states: {}, needs_reconciliation: false, workers: ['w1'],
};

test('observed accounts keep unknown/stale honest and readiness apart from activity', async () => {
  const { context, nodes } = page({ answers: [{ workers: [], accounts: [ACCOUNT, ACCOUNT] }] });
  await context.loadExtensionWorkers();
  const html = nodes['ew-accounts'].innerHTML;
  assert.equal(html.match(/<div class="card\b[^>]*>/g).length, 1, 'a repeated row is drawn once');
  assert.match(html, /spending OFF/);
  assert.match(html, /stale/);
  assert.match(html, /Source: flow\.account · observed/);
  assert.match(html, /Connection: connected · sign-in: signed_in/);
  assert.match(html, /Readiness: no live report \(last said ready\) · activity: idle/);
  assert.match(html, /Balance: unknown — not observed · reset: unknown/);
  assert.match(html, /Plan: Plus/);
  assert.match(html, /Enable spending/);

  const balance = { value: 4, unit: 'credits', source: 'flow.credits', fresh: false };
  const card = context.ewAccountCard({ ...ACCOUNT, fresh: true, balance });
  assert.match(card, /4 credits \(stale\)/);
  assert.match(card, /Readiness: ready · activity: idle/);
  assert.match(context.ewAccountCard({ ...ACCOUNT, fresh: true, balance: { ...balance, value: 0, fresh: true } }),
    /Balance: 0 credits/);
});

test('account spending is an explicit app-only PUT, never a side effect of refresh', async () => {
  const app = page({ answers: [{ ok: true, enabled: true }, { workers: [], accounts: [] }] });
  await app.context.ewAccountToggle('flow', 'acct/1', false, el());
  assert.deepEqual(app.calls[0], ['/extension-workers/accounts/enabled', 'PUT',
    JSON.stringify({ provider: 'flow', account_id: 'acct/1', enabled: true })]);
  assert.match(app.nodes['ew-msg'].textContent,
    /Spending enabled for this account\. Queued jobs still need an enabled ready worker and an observed quote\./);

  const browser = page({ inApp: false, answers: [{ workers: [], accounts: [ACCOUNT] }] });
  await browser.context.loadExtensionWorkers();
  assert.doesNotMatch(browser.nodes['ew-accounts'].innerHTML, /Enable spending/);
});

test('pairing offers the backed kinds and keeps video as the default', async () => {
  const { context, nodes, calls } = page({ answers: [{ ok: true, token: 'pair-token' }, { workers: [] },
    { ok: true, token: 'pair-token-2' }, { workers: [] }] });
  nodes['ew-worker-id'].value = 'w';
  await context.ewPair(el());
  assert.deepEqual(calls[0][2], JSON.stringify({ worker_id: 'w', kind: 'video' }));

  nodes['ew-kind'].value = 'audio';
  await context.ewPair(el());
  assert.deepEqual(calls[2][2], JSON.stringify({ worker_id: 'w', kind: 'audio' }));
  assert.match(nodes['ew-token-label'].textContent, /into Relay Studio KH/);
});

test('a manager mint posts the exact ticked scope and shows its token once', async () => {
  const once = 'test-manager-token';
  const { context, nodes, calls, scope } = page({ answers: [{ ok: true, manager_id: 'relay', token: once }, { workers: [] }] });
  nodes['ew-manager-id'].value = ' relay ';
  scope.push({ dataset: { ewScope: 'w-video' } }, { dataset: { ewScope: 'w-image' } });
  await context.ewMintManager(el());
  assert.deepEqual(calls[0], ['/extension-workers/manager', 'POST',
    JSON.stringify({ manager_id: 'relay', worker_ids: ['w-video', 'w-image'] })]);
  assert.equal(nodes['ew-token-value'].value, once);
  assert.match(nodes['ew-token-label'].textContent, /Relay.*cannot enable account spending or pair workers/);
  assert.doesNotMatch(nodes['ew-msg'].textContent, /test-manager-token/);
  context.ewTokenDone();
  assert.equal(nodes['ew-token-value'].value, '');
  assert.equal(nodes['ew-token'].style.display, 'none');
});

test('a manager needs a name and an exact nonempty scope before any request', async () => {
  const { context, nodes, calls } = page();
  await context.ewMintManager(el());
  assert.match(nodes['ew-msg'].textContent, /Give the manager a name/);
  nodes['ew-manager-id'].value = 'relay';
  await context.ewMintManager(el());
  assert.match(nodes['ew-msg'].textContent, /Tick at least one paired worker/);
  assert.equal(calls.length, 0);
});

test('an unknown manager outcome says so and shows no token', async () => {
  const { context, nodes, scope } = page({ answers: [failure(502, 'gateway gone', true)] });
  nodes['ew-manager-id'].value = 'relay';
  scope.push({ dataset: { ewScope: 'w1' } });
  await context.ewMintManager(el());
  assert.match(nodes['ew-msg'].textContent, /Not known whether the manager token was minted/);
  assert.equal(nodes['ew-token-value'].value, '');
});

test('Test connection says online, working, or paired-but-silent in plain words', async () => {
  const silent = { ...WORKER, online: false, last_seen_at: Date.now() / 1000 - 600 };
  const never = { ...WORKER, online: false, last_seen_at: null };
  const paused = { ...WORKER, control: { dispatchEnabled: false } };
  const silentPaused = { ...silent, control: { dispatchEnabled: false } };
  const cases = [
    [{ ...WORKER, current_job: { jobId: 'job_7', phase: 'generating' } }, /Connected — .*answered .*working on job_7/],
    [WORKER, /Connected — .*answered .*claiming work now/],
    [paused, /Connected \(dispatch paused\) — .*answered .*dispatch is off/],
    [silent, /paired but silent — last checked in .*Check that Chrome is open/],
    [silentPaused, /paired but silent — .*Dispatch is also paused\./],
    [never, /never contacted this Gateway.*check the address and paste the token again/],
    [{ ...WORKER, has_live_token: false }, /Token refused — .*revoked or replaced/],
  ];
  for (const [worker, pattern] of cases) {
    const app = page({ answers: [{ enabled: true, online_seconds: 90, workers: [worker] }] });
    await app.context.ewTest({ dataset: { ewTest: worker.worker_id, ewTestIndex: '0' }, disabled: false });
    assert.match(app.nodes['ew-test-0'].textContent, pattern);
    assert.equal(app.nodes['ew-test-0'].hidden, false, 'the answer stays under the worker it is about');
  }
});

test('Test connection on an off gateway names where to turn workers on', async () => {
  const app = page({ answers: [{ enabled: false, workers: [] }] });
  await app.context.ewTest({ dataset: { ewTest: 'w', ewTestIndex: '1' }, disabled: false });
  assert.match(app.nodes['ew-test-1'].textContent, /Settings → Browser workers/);
});

test('every card carries Test, and the pairing hint names the address and the one-time token', async () => {
  const app = page({ answers: [{ enabled: false, workers: [] }] });
  assert.ok(app.context.ewCard(WORKER).includes('data-ew-test="chrome-&lt;a&gt;"'), 'no Test action on the card');
  assert.ok(source.includes('id="ew-base"'), 'the pairing hint has no address slot');
  assert.ok(source.includes('copy it into Relay Studio KH'), 'the pairing hint is missing');
  assert.ok(source.includes('the extension fills it in by itself on its first'),
    'the worker id needs no copying is said');
  assert.ok(source.includes('private worker-token file'), 'the pairing token storage hint is missing');
  await app.context.loadExtensionWorkers();
  assert.equal(app.nodes['ew-base'].textContent, 'http://127.0.0.1:8787',
    'the hint shows the address the extension must point at');
});

test('Test connection keeps unknown worker id, token refused and unreachable apart', async () => {
  const unknown = page({ answers: [{ enabled: true, online_seconds: 90, workers: [] }] });
  await unknown.context.ewTest({ dataset: { ewTest: 'ghost', ewTestIndex: '0' }, disabled: false });
  assert.match(unknown.nodes['ew-test-0'].textContent, /Unknown worker id — the Gateway does not list ghost/);

  const unreachable = page({ answers: [failure(0, 'network error')] });
  await unreachable.context.ewTest({ dataset: { ewTest: 'w', ewTestIndex: '1' }, disabled: false });
  assert.match(unreachable.nodes['ew-test-1'].textContent, /Gateway unreachable — network error/);
});

test('a token the extension never used reads "needs the token", with New token on the row', () => {
  const never = { ...WORKER, online: false, last_seen_at: null };
  const html = page({ inApp: true }).context.ewCard(never);
  assert.match(html, /needs the token/);
  assert.match(html, /Paired, but the extension has not used this token yet/);
  assert.match(html, /copy it from Details into the extension/);
  assert.match(html, />New token</, 'the rotate action sits on the row, not only in the menu');
  assert.doesNotMatch(html, /offline · last seen never/, 'a stranded token is not drawn as a broken worker');
});

test('rotate asks first, says the old token dies, and declining posts nothing', async () => {
  const declined = page({ confirmValue: false });
  await declined.context.ewRotate('w', 'video', el());
  assert.equal(declined.calls.length, 0);
  const accepted = page({ answers: [{ token: 'ekw_new' }], confirmValue: true });
  await accepted.context.ewRotate('w', 'video', el());
  assert.equal(accepted.calls[0][1], 'POST');
});

test('a paired worker shows its saved token in Details, readable again any time', () => {
  const html = page({ inApp: true }).context.ewCard({ ...WORKER, token: 'ekw_saved' });
  assert.match(html, /id="ew-tok-0"/);
  assert.match(html, /value="ekw_saved"/);
  assert.match(html, />Show</);
  assert.match(html, /data-ew-tok-copy="0"/);
  assert.match(html, /The token is in Details — Show or Copy it any time/);
});

test('an unpaired worker says what it is and offers Remove on the row', () => {
  const html = page({ inApp: true }).context.ewCard(
    { ...WORKER, has_live_token: false, revoked_at: Date.now() / 1000 });
  assert.match(html, /Unpaired — its token no longer works\. Pair it again, or Remove takes it off this list\./);
  assert.match(html, /data-ew-remove="chrome-&lt;a&gt;"/);
  assert.doesNotMatch(html, /id="ew-tok-0"/, 'a dead token is not offered for copying');
});

test('remove confirms first and posts to the remove route', async () => {
  const declined = page({ confirmValue: false });
  await declined.context.ewRemove('w', el());
  assert.equal(declined.calls.length, 0);
  const accepted = page({ confirmValue: true, answers: [{ ok: true, removed: 1 }, { workers: [] }] });
  await accepted.context.ewRemove('w', el());
  assert.deepEqual(accepted.calls[0], ['/extension-workers/w/remove', 'POST', undefined]);
  assert.match(accepted.nodes['ew-msg'].textContent, /Removed w\. Its finished jobs stay in Jobs/);
});

test('billing tier badge and priority selector update the worker tier', async () => {
  const paidHtml = page({ inApp: true }).context.ewCard({ ...WORKER, billing_tier: 'paid' });
  assert.match(paidHtml, /Pro · overflow/);
  assert.match(paidHtml, /data-ew-tier="chrome-&lt;a&gt;"/);
  assert.match(paidHtml, /<option value="paid" selected>Pro \(overflow\)<\/option>/);

  const p = page({ answers: [{ ok: true, billing_tier: 'paid' }, { workers: [] }] });
  await p.context.ewSetTier('ly38363638', 'paid', el());
  assert.deepEqual(p.calls[0], ['/extension-workers/ly38363638/tier', 'PUT', JSON.stringify({ tier: 'paid' })]);
  assert.match(p.nodes['ew-msg'].textContent, /Pro \(overflow\)/);
});

test('ewEnableAllAccounts enables every disabled observed account and readiness shows Enable spending for all', async () => {
  const { context, calls, nodes } = page({
    answers: [
      { ok: true },
      { ok: true },
      { enabled: true, workers: [], accounts: [] },
    ],
  });
  await context.ewEnableAllAccounts([
    { provider: 'flow', account_id: 'free-1', gateway_enabled: false },
    { provider: 'flow', account_id: 'free-2', gateway_enabled: false },
  ], el());
  assert.deepEqual(calls[0], ['/extension-workers/accounts/enabled', 'PUT', JSON.stringify({ provider: 'flow', account_id: 'free-1', enabled: true })]);
  assert.deepEqual(calls[1], ['/extension-workers/accounts/enabled', 'PUT', JSON.stringify({ provider: 'flow', account_id: 'free-2', enabled: true })]);
  assert.match(nodes['ew-msg'].textContent, /Spending enabled for 2 observed accounts/);
  assert.ok(source.includes('Enable spending for all'), 'Step 4 readiness renders Enable spending for all button');
});

test('Phase 1: ewAccountCard shows worker name, semantic badges, collapsible details, and balanced ewCard', () => {
  const { context, nodes } = page();
  const cardHtml = context.ewAccountCard({
    ...ACCOUNT,
    workers: ['ly38363638'],
    gateway_enabled: true,
    fresh: true,
    balance: { value: 1050, unit: 'credits', fresh: true },
  }, 0);
  assert.match(cardHtml, /<b>ly38363638<\/b>/);
  assert.match(cardHtml, /badge ok">spending ON<\/span>/);
  assert.match(cardHtml, /id="ew-acct-detail-0" hidden/);
  assert.match(cardHtml, /1050 credits/);

  const workerHtml = context.ewCard({ ...WORKER, credits: null }, 0, {
    gateway_enabled: true,
    balance: { value: 50, unit: 'credits', fresh: true },
  });
  assert.match(workerHtml, /50 credits/, 'observed account balance surfaces on worker row when credits telemetry is absent');

  const readyBox = el();
  nodes['ew-readiness'] = readyBox;
  context.renderEwReadiness({
    enabled: true,
    workers: [{ worker_id: 'w1', has_live_token: true, online: true, control: { dispatchEnabled: true } }],
    accounts: [{ provider: 'flow', account_id: 'a1', gateway_enabled: true, fresh: true }],
  }, [{ id: 'p1', kind: 'chrome_extension', enabled: true }]);
  assert.match(readyBox.innerHTML, /All 4 ready/);
  assert.match(readyBox.innerHTML, /id="ew-readiness-body" hidden/, 'completed readiness checklist auto-collapses');
});

test('Clear hold button renders when needs_reconciliation is true and calls /accounts/reconcile', async () => {
  const { context, nodes, calls } = page();
  const heldHtml = context.ewAccountCard({
    ...ACCOUNT,
    gateway_enabled: true,
    fresh: true,
    needs_reconciliation: true,
    reservation_states: { reserved: 0, held: 2, debited: 0, reconciled: 0 },
  }, 0);
  assert.match(heldHtml, /Needs review · 2 held/);
  assert.match(heldHtml, /Clear hold/);
  assert.match(heldHtml, /ewAccountReconcile/);

  const workerHtml = context.ewCard({ ...WORKER, preflight: 'Needs review' }, 0, {
    ...ACCOUNT,
    needs_reconciliation: true,
    reservation_states: { held: 1 },
  });
  assert.match(workerHtml, /Clear hold/);

  const btn = el();
  await context.ewAccountReconcile('flow', 'acct-1', btn);
  assert.equal(calls[0][0], '/extension-workers/accounts/reconcile');
  assert.equal(calls[0][1], 'POST');
  assert.deepEqual(JSON.parse(calls[0][2]), { provider: 'flow', account_id: 'acct-1', outcome: 'failed' });
  assert.match(nodes['ew-msg'].textContent, /Cleared/);
});

test('Upgrade #3: auto-enable spending setting renders and saves via PUT /extension-workers/settings', async () => {
  const { context, nodes, calls } = page({
    answers: [
      { enabled: true, settings: { auto_enable_spending: true }, workers: [], accounts: [] },
      { ok: true, settings: { auto_enable_spending: false } },
      { enabled: true, settings: { auto_enable_spending: false }, workers: [], accounts: [] },
    ],
  });
  nodes['ew-settings'] = el();
  nodes['ew-fleet-audit'] = el();
  await context.loadExtensionWorkers();
  assert.equal(nodes['ew-settings'].hidden, false);
  assert.match(nodes['ew-settings'].innerHTML, /id="ew-auto-enable-spending" checked/);

  const checkbox = { checked: false, disabled: false };
  await context.ewSetAutoEnableSpending(false, checkbox);
  assert.deepEqual(calls[1], ['/extension-workers/settings', 'PUT', JSON.stringify({ auto_enable_spending: false })]);
  assert.match(nodes['ew-msg'].textContent, /Auto-enable spending turned OFF/);
  assert.doesNotMatch(nodes['ew-settings'].innerHTML, /id="ew-auto-enable-spending" checked/);
});

test('Upgrade #5: Fleet Attention & Version Audit banner surfaces sign-in, outdated version, and offline/no-tab workers', async () => {
  const { context, nodes } = page({
    answers: [{
      enabled: true,
      latest_extension_version: '0.50.38',
      settings: { auto_enable_spending: true },
      workers: [
        {
          ...WORKER,
          worker_id: 'w-old',
          online: true,
          connectionState: 'connected',
          extension_version: '0.9.10',
          outdated_extension: true,
        },
        {
          ...WORKER,
          worker_id: 'w-notab',
          online: true,
          connectionState: 'no_flow_tab',
          extension_version: '0.50.38',
          outdated_extension: false,
        },
        {
          ...WORKER,
          worker_id: 'w-offline',
          online: false,
          connectionState: 'offline',
          extension_version: '0.50.38',
        },
      ],
      accounts: [
        { ...ACCOUNT, account_id: 'acct-bad', sign_in: 'signed_out', attention: true, workers: ['w-old'] },
      ],
    }],
  });
  nodes['ew-fleet-audit'] = el();
  nodes['ew-settings'] = el();
  await context.loadExtensionWorkers();
  const auditHtml = nodes['ew-fleet-audit'].innerHTML;
  assert.equal(nodes['ew-fleet-audit'].hidden, false);
  assert.match(auditHtml, /Fleet Attention &amp; Version Audit/);
  assert.match(auditHtml, /fleet v0\.50\.38/);
  assert.match(auditHtml, /Google sign-in/);
  assert.match(auditHtml, /w-old \(acct-bad\)/);
  assert.match(auditHtml, /Outdated extension/);
  assert.match(auditHtml, /w-old \(0\.9\.10\)/);
  assert.match(auditHtml, /Offline \/ no Flow tab/);
  assert.match(auditHtml, /w-notab \(no flow tab\)/);
  assert.match(auditHtml, /w-offline \(offline\)/);
  assert.match(nodes['ew-workers'].innerHTML, /outdated v0\.9\.10/);
});

test('Upgrade #1 (Fleet Join Code): generates, shows masked join_code/token, and revokes', async () => {
  const { context, nodes, calls } = page({
    answers: [
      { enabled: true, workers: [], accounts: [], fleet_join: { active: false, suggested_url: 'http://100.64.0.9:8787', uses: 0 } },
      { ok: true, token: 'gwe_secret123', join_code: 'eyJ1cmwiOiJodHRwOi8vMTAwLjY0LjAuOTo4Nzg3IiwidG9rZW4iOiJnd2Vfc2VjcmV0MTIzIn0', url: 'http://100.64.0.9:8787', expires_at: Date.now() / 1000 + 3600 },
      { enabled: true, workers: [], accounts: [], fleet_join: { active: true, url: 'http://100.64.0.9:8787', uses: 0, expires_at: Date.now() / 1000 + 3600 } },
      { ok: true, revoked: true },
      { enabled: true, workers: [], accounts: [], fleet_join: { active: false, suggested_url: 'http://100.64.0.9:8787', uses: 0 } },
    ],
  });
  nodes['ew-fleet-join'] = el();
  nodes['ew-join-url'] = el('http://100.64.0.9:8787');
  nodes['ew-join-ttl'] = el('24');

  await context.loadExtensionWorkers();
  assert.equal(nodes['ew-fleet-join'].hidden, false);
  assert.match(nodes['ew-fleet-join'].innerHTML, /Remote Fleet Join Code/);
  assert.match(nodes['ew-fleet-join'].innerHTML, /Generate join code/);

  await context.ewGenerateFleetJoin(el());
  assert.deepEqual(calls[1], ['/extension-workers/fleet-join', 'POST', JSON.stringify({ ttl_hours: 24, url: 'http://100.64.0.9:8787' })]);
  assert.match(nodes['ew-fleet-join'].innerHTML, /id="ew-join-code-value" type="password"/);
  assert.match(nodes['ew-fleet-join'].innerHTML, /gwe_secret123/);
  assert.match(nodes['ew-fleet-join'].innerHTML, /Revoke/);

  await context.ewRevokeFleetJoin(el());
  assert.deepEqual(calls[3], ['/extension-workers/fleet-join', 'DELETE', undefined]);
  assert.match(nodes['ew-msg'].textContent, /revoked/);
  assert.doesNotMatch(nodes['ew-fleet-join'].innerHTML, /gwe_secret123/);

  const remote = page({ inApp: false, answers: [{ enabled: true, workers: [], accounts: [], fleet_join: null }] });
  remote.nodes['ew-fleet-join'] = el();
  await remote.context.loadExtensionWorkers();
  assert.equal(remote.nodes['ew-fleet-join'].hidden, true);
});

test('Upgrade #3 (Circuit Breaker): renders badge, audit item, and resets breaker via POST', async () => {
  const tripped = {
    ...WORKER,
    worker_id: 'w-tripped',
    preflight: 'Circuit breaker open',
    circuit_breaker: { open: true, consecutive_failures: 5, open_until: Date.now() / 1000 + 900, last_error: 'flow timeout' },
  };
  const { context, nodes, calls } = page({
    answers: [
      { enabled: true, workers: [tripped], accounts: [] },
      { ok: true, worker_id: 'w-tripped', circuit_breaker: { open: false, consecutive_failures: 0, open_until: null, last_error: null } },
      { enabled: true, workers: [{ ...WORKER, worker_id: 'w-tripped', circuit_breaker: { open: false, consecutive_failures: 0, open_until: null, last_error: null } }], accounts: [] },
    ],
  });
  nodes['ew-fleet-audit'] = el();
  await context.loadExtensionWorkers();
  assert.match(nodes['ew-fleet-audit'].innerHTML, /Circuit breaker open/);
  assert.match(nodes['ew-fleet-audit'].innerHTML, /w-tripped \(5 failures — flow timeout\)/);
  assert.match(nodes['ew-workers'].innerHTML, /breaker open \(5 failures\)/);
  assert.match(nodes['ew-workers'].innerHTML, /data-ew-reset-breaker="w-tripped"/);

  await context.ewResetBreaker('w-tripped', el());
  assert.deepEqual(calls[1], ['/extension-workers/w-tripped/reset-breaker', 'POST', undefined]);
  assert.match(nodes['ew-msg'].textContent, /Circuit breaker reset for w-tripped/);
  assert.doesNotMatch(nodes['ew-workers'].innerHTML, /breaker open/);
});

test('Upgrade #4 (Machine Grouping & Search): filters workers by machine pill and live search', async () => {
  const w1 = { ...WORKER, worker_id: 'mini1-alpha', machine_id: 'mac-1', machine_name: 'Mac Studio' };
  const w2 = { ...WORKER, worker_id: 'mini2-beta', machine_id: 'mac-2', machine_name: 'Mac Mini 2' };
  const { context, nodes } = page({
    answers: [{
      enabled: true,
      workers: [w1, w2],
      accounts: [{ ...ACCOUNT, account_id: 'vip@example.com', workers: ['mini2-beta'] }],
      machines: [
        { machine_id: 'mac-1', machine_name: 'Mac Studio', online: 1, total: 1, busy: 0, sign_in_needed: 0, outdated: 0, breaker_open: 0 },
        { machine_id: 'mac-2', machine_name: 'Mac Mini 2', online: 1, total: 1, busy: 0, sign_in_needed: 0, outdated: 0, breaker_open: 0 },
      ],
    }],
  });
  nodes['ew-filter-bar'] = el();
  await context.loadExtensionWorkers();
  assert.equal(nodes['ew-filter-bar'].hidden, false);
  assert.match(nodes['ew-filter-bar'].innerHTML, /All \(2\)/);
  assert.match(nodes['ew-filter-bar'].innerHTML, /Mac Studio \(1\/1\)/);
  assert.match(nodes['ew-filter-bar'].innerHTML, /Mac Mini 2 \(1\/1\)/);
  assert.match(nodes['ew-workers'].innerHTML, /mini1-alpha/);
  assert.match(nodes['ew-workers'].innerHTML, /mini2-beta/);

  context.ewSelectMachine('mac-1');
  assert.match(nodes['ew-workers'].innerHTML, /mini1-alpha/);
  assert.doesNotMatch(nodes['ew-workers'].innerHTML, /mini2-beta/);

  context.ewSelectMachine('');
  context.ewOnSearch('vip@example.com');
  assert.doesNotMatch(nodes['ew-workers'].innerHTML, /mini1-alpha/);
  assert.match(nodes['ew-workers'].innerHTML, /mini2-beta/);
});

test('Upgrade #5 (Fleet Alerts): renders settings, saves via PUT, and tests via POST', async () => {
  const { context, nodes, calls } = page({
    answers: [
      { enabled: true, workers: [], accounts: [], alerts: { enabled: true, webhook_url: 'https://discord.com/api/webhooks/1/a', cooldown_sec: 900 } },
      { ok: true, alerts: { enabled: true, webhook_url: 'https://hooks.example.com/x', cooldown_sec: 1200 } },
      { enabled: true, workers: [], accounts: [], alerts: { enabled: true, webhook_url: 'https://hooks.example.com/x', cooldown_sec: 1200 } },
      { ok: true, status: 200 },
    ],
  });
  nodes['ew-alerts'] = el();
  nodes['ew-alerts-enabled'] = { checked: true, disabled: false };
  nodes['ew-alerts-url'] = el('https://hooks.example.com/x');
  nodes['ew-alerts-cooldown'] = el('1200');

  await context.loadExtensionWorkers();
  assert.equal(nodes['ew-alerts'].hidden, false);
  assert.match(nodes['ew-alerts'].innerHTML, /Fleet Push Alerts/);
  assert.match(nodes['ew-alerts'].innerHTML, /https:\/\/discord\.com\/api\/webhooks\/1\/a/);

  await context.ewSaveAlerts(el());
  assert.deepEqual(calls[1], ['/extension-workers/alerts', 'PUT', JSON.stringify({ enabled: true, webhook_url: 'https://hooks.example.com/x', cooldown_sec: 1200 })]);
  assert.match(nodes['ew-msg'].textContent, /saved and enabled/);

  await context.ewTestAlerts(el());
  assert.deepEqual(calls[3], ['/extension-workers/alerts/test', 'POST', JSON.stringify({ webhook_url: 'https://hooks.example.com/x' })]);
  assert.match(nodes['ew-msg'].textContent, /Test alert sent successfully/);
});

function fleetEl(extra = {}) {
  return { ...el(), options: [], classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
    querySelector: () => null, hidden: false, removeAttribute() {}, ...extra };
}

function fleetPage({ answers = [] } = {}) {
  const fleetStart = source.indexOf("let fleetFilter = 'all';");
  const fleetEnd = source.indexOf('async function loadJobs()', fleetStart);
  assert.ok(fleetStart > 0 && fleetEnd > fleetStart, 'admin_ui.html moved: the Fleet block');
  const fleetBlock = source.slice(fleetStart, fleetEnd);
  const nodes = new Map([
    ['fleet-mac-health', fleetEl()],
    ['fleet-claim-pool', fleetEl()],
    ['fleet-claim-pool-enabled', fleetEl({ checked: false })],
    ['fleet-claim-pool-starvation', fleetEl({ value: '300' })],
    ['fleet-controller-join', fleetEl()],
    ['fleet-join-url', fleetEl({ value: 'http://100.64.0.9:8787' })],
    ['fleet-join-ttl', fleetEl({ value: '24' })],
    ['fleet-location-action-note', fleetEl()],
    ['fleet-add-location', fleetEl({ showModal() {}, close() {} })],
    ['fleet-add-bundle', fleetEl()],
    ['fleet-add-label', fleetEl()],
    ['fleet-add-url', fleetEl()],
    ['fleet-add-token', fleetEl()],
    ['fleet-body', fleetEl()],
    ['fleet-summary', fleetEl()],
    ['fleet-locations-wrap', fleetEl()],
    ['fleet-locations-status', fleetEl()],
  ]);
  const calls = [];
  const context = {
    esc,
    ago: () => 'just now',
    IN_APP: true,
    state: { view: 'fleet', providers: [] },
    location: { origin: 'http://127.0.0.1:8787' },
    FLEET_STATES: {
      working: ['info', 'Working'], just_finished: ['ok', 'Just finished'],
      needs_attention: ['warn', 'Needs attention'], offline: ['bad', 'Offline'], ready: ['ok', 'Ready'],
    },
    document: {
      getElementById: id => {
        if (!nodes.has(id)) nodes.set(id, fleetEl());
        return nodes.get(id);
      },
      querySelector: () => null,
      querySelectorAll: () => [],
      activeElement: null,
    },
    window: {},
    Date, Number, Math, JSON, Object, Set, Map, String, Array, Promise, isFinite, setTimeout, clearTimeout,
    api: async (p, opts = {}) => {
      calls.push([p, opts.method || 'GET', opts.body]);
      const next = answers.shift();
      if (next instanceof Error) throw next;
      return next;
    },
  };
  vm.createContext(context);
  vm.runInContext(`globalThis.uiConfirm = async () => true;
globalThis.uiAlert = async () => {};
globalThis.uiPrompt = async (t, v) => v;`, context);
  vm.runInContext(fleetBlock, context);
  return { context, nodes, calls };
}

test('Hub Upgrade #1: addFleetLocation supports one-paste Connect Bundle', async () => {
  const bundle = 'eyJsYWJlbCI6Ik9mZmljZSIsInVybCI6Imh0dHA6Ly8xMDAuNjQuMC41OjQ3ODczIiwidG9rZW4iOiJ0b2sifQ';
  const { context, nodes, calls } = fleetPage({
    answers: [
      { controller: { id: 'c1', label: 'Office' }, discovered: 3, credential: { detail: 'OK' } },
      { locations: [], machines: [], summary: {} },
    ],
  });
  nodes.get('fleet-add-bundle').value = bundle;
  await context.addFleetLocation(el());
  assert.deepEqual(calls[0], ['/fleet/controllers', 'POST', JSON.stringify({ bundle })]);
  assert.equal(nodes.get('fleet-add-bundle').value, '');
  assert.match(nodes.get('fleet-location-action-note').textContent, /Added Office\./);
});

test('Hub Upgrade #1 (Controller Join Code): loads, generates masked gwc_ join code, and revokes', async () => {
  const { context, nodes, calls } = fleetPage({
    answers: [
      { active: false, suggested_url: 'http://100.64.0.9:8787', uses: 0 },
      { ok: true, token: 'gwc_ctrl123', join_code: 'eyJ1cmwiOiJodHRwOi8vMTAwLjY0LjAuOTo4Nzg3IiwidG9rZW4iOiJnd2NfY3RybDEyMyJ9', url: 'http://100.64.0.9:8787', expires_at: Date.now() / 1000 + 3600 },
      { active: true, url: 'http://100.64.0.9:8787', uses: 0, expires_at: Date.now() / 1000 + 3600 },
      { ok: true, revoked: true },
      { active: false, suggested_url: 'http://100.64.0.9:8787', uses: 0 },
    ],
  });
  await context.loadFleetControllerJoin();
  const box = nodes.get('fleet-controller-join');
  assert.equal(box.hidden, false);
  assert.match(box.innerHTML, /Hub Controller Join Code/);
  assert.match(box.innerHTML, /Generate join code/);

  nodes.get('fleet-join-url').value = 'http://100.64.0.9:8787';
  nodes.get('fleet-join-ttl').value = '24';
  await context.fleetGenerateControllerJoin(el());
  assert.deepEqual(calls[1], ['/fleet/controller-join', 'POST', JSON.stringify({ ttl_hours: 24, url: 'http://100.64.0.9:8787' })]);
  assert.match(box.innerHTML, /id="fleet-join-code-value" type="password"/);
  assert.match(box.innerHTML, /gwc_ctrl123/);
  assert.match(box.innerHTML, /Revoke/);

  await context.fleetRevokeControllerJoin(el());
  assert.deepEqual(calls[3], ['/fleet/controller-join', 'DELETE', undefined]);
  assert.doesNotMatch(box.innerHTML, /gwc_ctrl123/);
});

test('Hub Upgrade #5 (Unified Mac Health): renders joined Hub + Chrome worker health rows and escapes names', async () => {
  const { context, nodes, calls } = fleetPage({
    answers: [{
      ok: true,
      summary: { total: 2, healthy: 1, attention: 1, offline: 0 },
      machines: [
        {
          key: 'mac-1',
          name: 'Studio <1>',
          machine_id: 'mac-1',
          status: 'healthy',
          hub: { present: true, location: 'Office', reachable: true, studios_ready: 2, studios_total: 2, app_version: '0.6.250', free_ram_gb: 32.5 },
          workers: { present: true, total: 2, online: 2, busy: 1, sign_in_needed: 0, open_breakers: 0, outdated_extension: 0 },
        },
        {
          key: 'mac-2',
          name: 'Mini 2',
          machine_id: 'mac-2',
          status: 'attention',
          hub: { present: false, location: null, reachable: null, studios_ready: 0, studios_total: 0, app_version: null, free_ram_gb: null },
          workers: { present: true, total: 1, online: 1, busy: 0, sign_in_needed: 1, open_breakers: 0, outdated_extension: 1 },
        },
      ],
    }],
  });
  await context.loadFleetMacHealth();
  assert.deepEqual(calls[0], ['/fleet/mac-health', 'GET', undefined]);
  const box = nodes.get('fleet-mac-health');
  assert.equal(box.hidden, false);
  assert.match(box.innerHTML, /Unified Mac Health/);
  assert.match(box.innerHTML, /2 Macs/);
  assert.match(box.innerHTML, /1 healthy/);
  assert.match(box.innerHTML, /1 attention/);
  assert.match(box.innerHTML, /Studio &lt;1&gt;/);
  assert.doesNotMatch(box.innerHTML, /Studio <1>/);
  assert.match(box.innerHTML, /2\/2 studios/);
  assert.match(box.innerHTML, /2\/2 online · 1 busy/);
  assert.match(box.innerHTML, /1 sign-in · 1 outdated/);
});

test('Wave 4 (Direct Pull / Claim Pool): loads, renders toggle + starvation, and saves via PUT', async () => {
  const { context, nodes, calls } = fleetPage({
    answers: [
      { ok: true, enabled: false, lease_seconds: 120, resident_starvation_seconds: 300, active_leases: 2 },
      { ok: true, enabled: true, lease_seconds: 120, resident_starvation_seconds: 180, active_leases: 2 },
    ],
  });
  await context.loadFleetClaimPool();
  assert.deepEqual(calls[0], ['/fleet/claim-pool', 'GET', undefined]);
  const box = nodes.get('fleet-claim-pool');
  assert.equal(box.hidden, false);
  assert.match(box.innerHTML, /Direct Pull \(Claim Pool\)/);
  assert.match(box.innerHTML, /2 active leases/);
  assert.match(box.innerHTML, /id="fleet-claim-pool-enabled"/);
  assert.match(box.innerHTML, /id="fleet-claim-pool-starvation"[^>]*value="300"/);

  nodes.get('fleet-claim-pool-enabled').checked = true;
  nodes.get('fleet-claim-pool-starvation').value = '180';
  await context.saveFleetClaimPool(el());
  assert.deepEqual(
    calls[1],
    ['/fleet/claim-pool', 'PUT', JSON.stringify({ enabled: true, resident_starvation_seconds: 180 })],
  );
  assert.match(box.innerHTML, /badge ok">On<\/span>/);
  assert.match(nodes.get('fleet-location-action-note').textContent, /Direct Pull enabled \(starvation 180s\)\./);
});
