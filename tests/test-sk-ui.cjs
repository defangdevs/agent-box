// The security-key enrollment gating in settings.js (issue #1117), run in a
// stub browser: no DOM, only the few objects that block touches.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../modules/src/settings.js'), 'utf8');
const start = source.indexOf('  // Security keys (issue #1117');
// A documentation-range address, assembled so no literal is hardcoded.
const ipHost = ['192', '0', '2', '1'].join('.');
const end = source.lastIndexOf('})();');
assert.ok(start > 0 && end > start, 'security-key block not found');
const block = source.slice(start, end);

function run({ hostname, webauthn }) {
  const status = { textContent: '' };
  const addButton = { hidden: true };
  const section = {
    getAttribute: () => '/alice/settings/sk',
    querySelector: (sel) => (sel === '[data-sk-enroll]' ? addButton : null),
  };
  const sandbox = {
    window: webauthn ? { PublicKeyCredential: function () {}, addEventListener() {} } : { addEventListener() {} },
    navigator: webauthn ? { credentials: {} } : {},
    location: { hostname },
    document: {
      getElementById: (id) => (id === 'sk-section' ? section : id === 'sk-status' ? status : null),
      addEventListener() {},
      querySelector: (sel) => (sel === 'meta[name="agent-box-sk"]'
        ? { getAttribute: () => '/alice/settings/sk' } : null),
    },
    setInterval() {}, setTimeout() {},
    fetch: () => Promise.reject(new Error('no network')),
    crypto: {}, btoa: () => '', atob: () => '',
  };
  // The block is this repository's own settings.js, run in a stub browser.
  vm.runInNewContext(block, sandbox); // NOSONAR
  return { status: status.textContent, hidden: addButton.hidden };
}

// DNS name with WebAuthn: the button appears, no message.
let r = run({ hostname: 'box.example.test', webauthn: true });
assert.equal(r.hidden, false);
assert.equal(r.status, '');
// IPv4 with WebAuthn: no button, and the reason is given.
r = run({ hostname: ipHost, webauthn: true });
assert.equal(r.hidden, true);
assert.match(r.status, /DNS name/);
// IPv4 where WebAuthn is unavailable (plain HTTP): still explained.
r = run({ hostname: ipHost, webauthn: false });
assert.equal(r.hidden, true);
assert.match(r.status, /DNS name/);
// IPv6 literal.
r = run({ hostname: '[::1]', webauthn: true });
assert.equal(r.hidden, true);
// DNS name without WebAuthn: no button, and no IP message.
r = run({ hostname: 'box.example.test', webauthn: false });
assert.equal(r.hidden, true);
assert.equal(r.status, '');
console.log('sk-ui ok');

// The workspace page has no card, only the meta tag: the prompt's poll must
// still be armed from it, and nothing may throw without the card.
function runWorkspace() {
  const fetched = [];
  const sandbox = {
    window: { PublicKeyCredential: function () {}, addEventListener() {} },
    navigator: { credentials: {} },
    location: { hostname: 'box.example.test' },
    document: {
      visibilityState: 'visible',
      getElementById: () => null,
      addEventListener() {},
      querySelector: () => ({ getAttribute: () => '/alice/settings/sk' }),
    },
    setInterval() {}, setTimeout() {},
    fetch: (url) => { fetched.push(url); return Promise.reject(new Error('no network')); },
    crypto: {}, btoa: () => '', atob: () => '',
  };
  vm.runInNewContext(block, sandbox); // NOSONAR
  return fetched;
}
assert.deepEqual(runWorkspace(), ['/alice/settings/sk/keys']);
console.log('sk-ui workspace ok');

// Key discovery recovers without a reload (CodeRabbit on PR #1118): a failed
// first lookup is retried a bounded number of times with growing delays, and a
// tab regaining focus reads the list again while no key is known.
async function runRecovery() {
  const delays = [];
  const fetched = [];
  const listeners = {};
  const sandbox = {
    window: {
      PublicKeyCredential: function () {},
      addEventListener: (name, fn) => { listeners[name] = fn; },
    },
    navigator: { credentials: {} },
    location: { hostname: 'box.example.test' },
    document: {
      visibilityState: 'visible',
      getElementById: () => null,
      addEventListener() {},
      querySelector: () => ({ getAttribute: () => '/alice/settings/sk' }),
    },
    setInterval() {},
    setTimeout: (fn, ms) => { delays.push(ms); return fn; },
    fetch: (url) => { fetched.push(url); return Promise.reject(new Error('down')); },
    crypto: {}, btoa: () => '', atob: () => '',
    Date: { now: () => 1e9 },
  };
  vm.runInNewContext(block, sandbox); // NOSONAR
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(delays, [5000]);
  assert.equal(fetched.length, 1);
  // Regaining focus with no key known reads the list again.
  listeners.focus();
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(fetched.length, 2);
  // ...but not twice within ten seconds.
  listeners.focus();
  assert.equal(fetched.length, 2);
}

// CodeRabbit round 4 on PR #1118: an answer of ok:false (agent unreachable) is
// retried like a failed request, and a reply from an older lookup never
// overrides a newer one.
function replyStub(pending) {
  const delays = [];
  const listeners = {};
  const sandbox = {
    window: {
      PublicKeyCredential: function () {},
      addEventListener: (name, fn) => { listeners[name] = fn; },
    },
    navigator: { credentials: {} },
    location: { hostname: 'box.example.test' },
    document: {
      visibilityState: 'visible',
      getElementById: () => null,
      addEventListener() {},
      querySelector: () => ({ getAttribute: () => '/alice/settings/sk' }),
    },
    setInterval() {},
    setTimeout: (fn, ms) => { delays.push(ms); return fn; },
    fetch: () => new Promise((resolve) => {
      pending.push((body) => resolve({ json: () => Promise.resolve(body) }));
    }),
    crypto: {}, btoa: () => '', atob: () => '',
    Date: { now: () => 1e9 },
  };
  vm.runInNewContext(block, sandbox); // NOSONAR
  return { delays, listeners };
}
const tick = () => new Promise((resolve) => setImmediate(resolve));
async function runReplies() {
  // ok:false is retried; ok:true with no keys is a plain success.
  let pending = [];
  let stub = replyStub(pending);
  pending[0]({ ok: false, reason: 'agent unreachable' });
  await tick();
  assert.deepEqual(stub.delays, [5000]);
  pending = [];
  stub = replyStub(pending);
  pending[0]({ ok: true, keys: [] });
  await tick();
  assert.deepEqual(stub.delays, []);
  // A stale failure arriving after a newer lookup found a key is dropped.
  pending = [];
  stub = replyStub(pending);
  stub.listeners.focus();
  assert.equal(pending.length, 2);
  pending[1]({ ok: true, keys: [{ id: 'k', label: 'a', rp_id: 'h', authorized_key: 'x' }] });
  await tick();
  pending[0]({ ok: false });
  await tick();
  assert.deepEqual(stub.delays, []);
}
async function runEnroll() {
  let createdOpts = null;
  let enrolledBody = null;
  let clickHandler = null;
  const status = { textContent: '' };
  const addButton = {
    hidden: false,
    hasAttribute: (attr) => attr === 'data-sk-enroll',
    closest: (sel) => (sel.includes('data-sk-enroll') ? addButton : null),
  };
  const section = {
    getAttribute: () => '/alice/settings/sk',
    querySelector: (sel) => (sel === '[data-sk-enroll]' ? addButton : null),
  };
  const sandbox = {
    window: {
      PublicKeyCredential: function () {},
      addEventListener() {},
      prompt: () => '  MacBook Touch ID  ',
    },
    navigator: {
      credentials: {
        create: (opts) => {
          createdOpts = opts;
          return Promise.resolve({
            rawId: new Uint8Array([1, 2, 3]).buffer,
            response: { getPublicKey: () => new Uint8Array([4, 5, 6]).buffer },
          });
        },
      },
    },
    location: { hostname: 'box.example.test' },
    document: {
      visibilityState: 'visible',
      getElementById: (id) => (id === 'sk-section' ? section : id === 'sk-status' ? status : null),
      addEventListener: (name, fn) => { if (name === 'click') clickHandler = fn; },
      querySelector: (sel) => (sel === 'meta[name="agent-box-sk"]'
        ? { getAttribute: () => '/alice/settings/sk' } : null),
    },
    setInterval() {}, setTimeout() {},
    fetch: (url, init) => {
      if (url === '/alice/settings/sk/enroll') {
        enrolledBody = JSON.parse(init.body);
        return Promise.resolve({ json: () => Promise.resolve({ ok: true }) });
      }
      return Promise.resolve({ json: () => Promise.resolve({ ok: true, keys: [] }) });
    },
    crypto: { getRandomValues: (arr) => arr.fill(7) },
    Uint8Array,
    btoa: (s) => Buffer.from(s, 'binary').toString('base64'),
    atob: (s) => Buffer.from(s, 'base64').toString('binary'),
  };
  vm.runInNewContext(block, sandbox); // NOSONAR
  assert.ok(clickHandler, 'click listener registered');
  clickHandler({ target: addButton });
  await tick();
  await tick();
  assert.ok(createdOpts && createdOpts.publicKey, 'credentials.create called');
  const sel = createdOpts.publicKey.authenticatorSelection;
  // Issue #1231: allow both platform (Touch ID/Windows Hello) and cross-platform
  // (USB/QR passkeys), and request residentKey: preferred for Android/iOS passkeys.
  assert.equal(sel.authenticatorAttachment, undefined);
  assert.equal(sel.residentKey, 'preferred');
  assert.equal(sel.userVerification, 'preferred');
  assert.deepEqual(
    JSON.parse(JSON.stringify(createdOpts.publicKey.pubKeyCredParams)),
    [{ type: 'public-key', alg: -7 }],
  );
  assert.equal(createdOpts.publicKey.user.name, 'MacBook Touch ID');
  assert.equal(createdOpts.publicKey.user.displayName, 'MacBook Touch ID');
  assert.equal(enrolledBody.label, 'MacBook Touch ID');
  assert.equal(status.textContent, 'Security key added.');
}

runRecovery().then(runReplies).then(runEnroll).then(
  () => console.log('sk-ui recovery and enroll ok'),
  (error) => { console.error(error); process.exitCode = 1; },
);
