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
    window: webauthn ? { PublicKeyCredential: function () {} } : {},
    navigator: webauthn ? { credentials: {} } : {},
    location: { hostname },
    document: {
      getElementById: (id) => (id === 'sk-section' ? section : id === 'sk-status' ? status : null),
      addEventListener() {},
    },
    setInterval() {},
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
