const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const html = fs.readFileSync('gateway/admin_ui.html', 'utf8');
const start = html.indexOf('/* -------------------------------- voice tags');
const end = html.indexOf('/* ---------------------------------- models', start);

test('tag filter shows only matching voices', () => {
  const elements = {};
  function element(id) {
    return elements[id] ||= { value: '', children: [], replaceChildren() { this.children = []; }, append(...items) { this.children.push(...items); }, setAttribute() {} };
  }
  const document = { getElementById: element, createElement: () => ({ children: [], append(...items) { this.children.push(...items); }, setAttribute() {} }) };
  element('voice-tag-filter').options = [{value:''}, {value:'Khmer'}, {value:'English'}];
  element('voice-tag-filter').value = 'Khmer';
  const context = vm.createContext({document, Option: function(value) { this.value = value; }, console,
  // The page defines `esc` at its top; the Voice details lines use it.
  esc: value => String(value ?? '').replace(/[&<>"']/g,
    c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))});
// Every question in the page is now an in-app dialog; the tests' own confirm/alert/prompt
// stubs are where each answer comes from.
vm.runInContext(`globalThis.uiConfirm = async (t) => (typeof confirm === 'function' ? confirm(t) : true);
globalThis.uiAlert = async (t) => { if (typeof alert === 'function') alert(t); };
globalThis.uiPrompt = async (t, v) => (typeof prompt === 'function' ? prompt(t, v) : v);`, context);

  vm.runInContext(html.slice(start, end) + '\nvoiceTagRows = [{id:"a",display_name:"First",tags:["Khmer"]},{id:"b",display_name:"Second",tags:["English"]}]; voiceTagLimits = {max_length:32};', context);
  context.renderVoiceTags();
  const rows = element('voice-tag-rows').children;
  assert.equal(rows.length, 2); // matching row and suggestion list
  assert.equal(rows[0].children[0].children[0].textContent, 'First');
});

test('multi-filters, sort order, and inline description editor work together', async () => {
  const elements = {};
  const apiCalls = [];
  function makeStub(tagName) {
    return {
      tagName: tagName || 'div',
      value: '',
      textContent: '',
      children: [],
      options: [],
      disabled: false,
      add(opt) { this.options.push(opt); this.children.push(opt); },
      replaceChildren(...items) { this.children = items; if (this.tagName === 'select') this.options = items; },
      append(...items) { this.children.push(...items); },
      setAttribute() {},
    };
  }
  function element(id) {
    return elements[id] ||= makeStub(id.includes('filter') || id === 'voice-sort' ? 'select' : 'div');
  }
  const document = { getElementById: element, createElement: tag => makeStub(tag) };
  element('voice-tag-filter').options = [{value:''}];
  const context = vm.createContext({
    document,
    Option: function(text, value) { this.text = text; this.value = value !== undefined ? value : text; },
    console,
    api: async (path, opts) => {
      apiCalls.push({ path, opts });
      if (path === '/voices') {
        return {
          voices: [
            { id: 'v1', display_name: 'Bravo', source: 'local', provider_id: 'studio-hub-local', language: 'km', gender: 'f', description: 'Warm storyteller', enabled: true, permission_acknowledged: true, imported_at: 100, tags: ['khmer'] },
            { id: 'v2', display_name: 'Alpha', source: 'local', provider_id: 'studio-hub-local', language: 'en', gender: 'm', description: '', enabled: false, permission_acknowledged: false, imported_at: 200, tags: ['fast'] },
          ],
          tag_limits: { max_tags: 12, max_length: 32 },
          description_max_length: 500,
          tag_suggestions: ['fast', 'khmer'],
          languages: ['en', 'km'],
          providers: [{ id: 'studio-hub-local', name: 'Hub Studio KH (local)', kind: 'studio_hub' }],
        };
      }
      return { ok: true };
    },
    esc: value => String(value ?? '').replace(/[&<>"']/g,
      c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])),
  });
  vm.runInContext(`globalThis.uiConfirm = async () => true; globalThis.uiAlert = async () => {}; globalThis.uiPrompt = async (_t, v) => v;`, context);
  vm.runInContext(html.slice(start, end), context);

  await context.loadVoiceTags();
  element('voice-sort').value = 'imported_at-desc';
  context.renderVoiceTags();
  assert.equal(element('voice-tag-rows').children[0].children[0].children[0].textContent, 'Alpha');

  element('voice-shared-filter').value = 'shared';
  element('voice-gender-filter').value = 'f';
  context.renderVoiceTags();
  const sharedRows = element('voice-tag-rows').children;
  assert.equal(sharedRows.length, 2); // Bravo + datalist
  assert.equal(sharedRows[0].children[0].children[0].textContent, 'Bravo');

  // Inline description display + edit save wiring
  const descWrap = sharedRows[0].children[0].children[2];
  assert.equal(descWrap.children[0].textContent, 'Warm storyteller');
  descWrap.children[1].onclick(); // Edit description
  const editWrap = element('voice-tag-rows').children[0].children[0].children[2];
  editWrap.children[0].value = 'Updated bio';
  await editWrap.children[1].onclick();
  const postCall = apiCalls.find(c => c.path === '/voices/settings');
  assert.ok(postCall, 'expected POST /voices/settings for inline description save');
  assert.deepEqual(JSON.parse(postCall.opts.body), { voice_id: 'v1', description: 'Updated bio' });
});
