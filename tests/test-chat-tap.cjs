// Tap-to-reply in chat.js, run in a stub browser: a tap shows the bubble's thread,
// a selection (drag, long-press, double-click) does not.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../modules/src/chat.js'), 'utf8');
const start = source.indexOf('  // tap-to-reply begin');
const end = source.indexOf('  // tap-to-reply end');
assert.ok(start > 0 && end > start, 'tap-to-reply block not found');

function rig() {
  const timers = [];
  const quoted = [];
  const state = { selected: '', focused: 0 };
  const sandbox = {
    window: { getSelection: () => ({ isCollapsed: state.selected === '', toString: () => state.selected }) },
    setTimeout: (fn) => { timers.push(fn); return timers.length; },
    clearTimeout: (n) => { timers[n - 1] = null; },
    input: { focus: () => { state.focused += 1; } },
    toggleThread: (item) => quoted.push([item.id, item.text]),
  };
  vm.createContext(sandbox);
  vm.runInContext(source.slice(start, end) + '\nthis.tapToReply = tapToReply;', sandbox);  // NOSONAR: runs this repo's own chat.js in a stub
  const body = { closest: () => null };
  const link = { closest: () => ({}) };
  const flush = () => timers.splice(0).forEach((fn) => fn && fn());
  return { handler: sandbox.tapToReply({ id: 'a1', text: 'hi' }), quoted, state, body, link, flush };
}

// A plain tap quotes.
let r = rig();
r.handler({ target: r.body }); r.flush();
assert.deepEqual(r.quoted, [['a1', 'hi']]);
// ...and focuses the input at once, inside the gesture (iOS), not from the timer.
r = rig();
r.handler({ target: r.body });
assert.equal(r.state.focused, 1);

// A tap on a link or button never quotes.
r = rig();
r.handler({ target: r.link }); r.flush();
assert.equal(r.quoted.length, 0);
assert.equal(r.state.focused, 0);

// Text still selected when the timer fires (drag, long-press): no quote.
r = rig();
r.handler({ target: r.body }); r.state.selected = 'word'; r.flush();
assert.equal(r.quoted.length, 0);

// Double-click: the second click cancels the first, the word stays selected.
r = rig();
r.handler({ target: r.body }); r.handler({ target: r.body }); r.state.selected = 'word'; r.flush();
assert.equal(r.quoted.length, 0);

// Tap inside selected text: the selection clears after the click, so the tap quotes.
r = rig();
r.state.selected = 'word'; r.handler({ target: r.body }); r.state.selected = ''; r.flush();
assert.deepEqual(r.quoted, [['a1', 'hi']]);

console.log('ok');
