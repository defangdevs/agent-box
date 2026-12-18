// Focus after send in chat.js, run in a stub browser: a touch tap leaves the
// field blurred (ends iOS dictation); keyboard, mouse and pen sends keep it.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../modules/src/chat.js'), 'utf8');
const start = source.indexOf('  // send-focus begin');
const end = source.indexOf('  // send-focus end');
assert.ok(start > 0 && end > start, 'send-focus block not found');

function rig() {
  const state = { focused: 0, click: null };
  const sandbox = {
    input: { focus: () => { state.focused++; } },
    form: { addEventListener: (type, fn) => { if (type === 'click') state.click = fn; } },
  };
  vm.createContext(sandbox);
  vm.runInContext(source.slice(start, end) + '\nthis.refocus = refocus; this.state = () => keepFocus;', sandbox);  // NOSONAR: runs this repo's own chat.js in a stub
  return { state, sandbox };
}

function submitAfter(click) {
  const r = rig();
  r.state.click(click);
  r.sandbox.refocus(r.sandbox.state());
  return r.state.focused;
}

// A touch tap on the button: no focus, even with a hardware keyboard attached.
assert.equal(submitAfter({ detail: 1, pointerType: 'touch' }), 0);
// A mouse or pen click keeps the focus.
assert.equal(submitAfter({ detail: 1, pointerType: 'mouse' }), 1);
assert.equal(submitAfter({ detail: 1, pointerType: 'pen' }), 1);
// Enter or Space on the focused button (detail 0) keeps it, on a coarse-pointer device too.
assert.equal(submitAfter({ detail: 0, pointerType: '' }), 1);
// A submit with no click before it (Enter in the field) is the keyboard path.
const r = rig();
r.sandbox.refocus(true);
assert.equal(r.state.focused, 1);
console.log('chat-focus ok');

// Wake lock: held while the field is focused, released on blur, retaken when
// the page becomes visible again with the field still focused.
{
  const ws = source.indexOf('  // wake-lock begin');
  const we = source.indexOf('  // wake-lock end');
  assert.ok(ws > 0 && we > ws, 'wake-lock block not found');
  const handlers = {};
  const doc = { hidden: false, activeElement: null, addEventListener: (t, f) => { handlers['doc:' + t] = f; } };
  const input = { addEventListener: (t, f) => { handlers[t] = f; } };
  let requests = 0, releases = 0;
  const nav = { wakeLock: { request: () => { requests++; return Promise.resolve({ addEventListener() {}, release: () => { releases++; return Promise.resolve(); } }); } } };
  const sb = { document: doc, input, navigator: nav };
  vm.createContext(sb);
  vm.runInContext(source.slice(ws, we), sb);  // NOSONAR: runs this repo's own chat.js in a stub
  const tick = () => new Promise((r) => setImmediate(r));
  (async () => {
    doc.activeElement = input;
    handlers.focus(); await tick();
    assert.equal(requests, 1);
    handlers.focus(); await tick();
    assert.equal(requests, 1, 'no second lock while one is held');
    doc.activeElement = null;
    handlers.blur(); await tick();
    assert.equal(releases, 1);
    handlers['doc:visibilitychange'](); await tick();
    assert.equal(requests, 1, 'not retaken while the field is blurred');
    doc.activeElement = input;
    handlers['doc:visibilitychange'](); await tick();
    assert.equal(requests, 2);
    console.log('wake-lock ok');
  })().catch((e) => { console.error(e); process.exit(1); });
}
