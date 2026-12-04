// Browser e2e test for the per-user settings page (issue #36), driving a
// real Chromium against a live instance. Complements tests/settings-page.nix
// (which curls the HTTP surface inside a VM) by covering what only a browser
// exercises:
//   - the cookie leg of the Caddy route (__Host- cookie set on first
//     basic-auth response, then honored WITHOUT credentials),
//   - the HTML5 key-name validation on the form,
//   - the confirm() guards on Delete and Restart (dismiss + accept),
//   - the full save/list/delete flow, asserting the secret VALUE never
//     appears in any served HTML,
//   - (on-box only) env file mode 0600 + content, and the restart actually
//     killing the agent's tmux session.
//
// Each test is self-contained (creates and cleans up its own uniquely-named
// key): Playwright restarts the worker after a failure, so tests must not
// share in-process state.
//
// See playwright.config.ts for the E2E_* environment contract.

import { test, expect, Browser, Page, Locator } from '@playwright/test';
import { execFileSync } from 'child_process';
import * as fs from 'fs';

const USER = process.env.E2E_USER || 'claude';
const PASSWORD = process.env.E2E_PASSWORD || '';
const SETTINGS_PATH = `/${USER}/settings/`;

const ENV_FILE = process.env.E2E_ENV_FILE;
const TMUX_BIN = process.env.E2E_TMUX_BIN;
const TMUX_SOCKET = process.env.E2E_TMUX_SOCKET || 'agent-box';
const TMUX_SESSION = process.env.E2E_TMUX_SESSION || 'main';
const TMUX_TMPDIR = process.env.E2E_TMUX_TMPDIR;

// Unique per call so a leftover key from an aborted run can't cause a false
// pass, and so we never clobber a real key on a deployed box.
let seq = 0;
const uniqueKey = () =>
  `E2E_TEST_${Date.now().toString(36).toUpperCase()}_${seq++}`;

test.beforeAll(() => {
  if (!process.env.E2E_BASE_URL) throw new Error('E2E_BASE_URL is required');
  if (!PASSWORD) throw new Error('E2E_PASSWORD is required');
});

async function authedPage(browser: Browser): Promise<Page> {
  const ctx = await browser.newContext({
    httpCredentials: { username: USER, password: PASSWORD },
  });
  return ctx.newPage();
}

// The add/update form. Rows in the key list carry their own hidden
// input[name=key], so all form interactions must be scoped here.
function addForm(page: Page): Locator {
  return page.locator('form[action$="/settings/set"]');
}

// The secret editor collapses on load when JS is live; the header button
// toggles it. Open it only if needed (a second click would close it again).
async function openSecretEditor(page: Page) {
  if (await page.locator('#secret-editor').isHidden()) {
    await page.getByRole('button', { name: 'Add secret' }).click();
  }
}

async function saveKey(page: Page, key: string, value: string) {
  await openSecretEditor(page);
  await addForm(page).locator('input[name="key"]').fill(key);
  // A <textarea>, not an <input>, since a secret may span lines (a PEM is
  // pasted whole). The attribute selector matches whichever it is.
  await addForm(page).locator('[name="value"]').fill(value);
  await addForm(page).getByRole('button', { name: 'Save' }).click();
  await expect(page.locator('.msg')).toHaveText(/Key saved/);
}

async function deleteKey(page: Page, key: string) {
  page.once('dialog', (d) => d.accept());
  await page
    .locator('li', { hasText: key })
    .getByRole('button', { name: 'Delete' })
    .click();
  await expect(page.locator('li', { hasText: key })).toHaveCount(0);
}

function tmuxSessionAlive(): boolean {
  try {
    execFileSync(TMUX_BIN!, ['-L', TMUX_SOCKET, 'has-session', '-t', TMUX_SESSION], {
      env: { ...process.env, TMUX_TMPDIR: TMUX_TMPDIR || '' },
      stdio: 'pipe',
    });
    return true;
  } catch {
    return false;
  }
}

test('unauthenticated request is rejected with 401', async ({ request }) => {
  const res = await request.get(SETTINGS_PATH);
  expect(res.status()).toBe(401);
  expect(res.headers()['www-authenticate']).toMatch(/^Basic /);
  expect(res.headers()['content-type']).toContain('text/html');
  expect(await res.text()).toContain('Sign in required');
});

test('basic auth renders the page and sets the auth cookie; cookie alone then suffices', async ({ browser }) => {
  const ctx = await browser.newContext({
    httpCredentials: { username: USER, password: PASSWORD },
  });
  const page = await ctx.newPage();
  await page.goto(SETTINGS_PATH);
  await expect(page.getByRole('heading', { name: 'Settings', exact: true })).toBeVisible();

  const cookie = (await ctx.cookies()).find((c) =>
    c.name.startsWith('__Host-agent_box_auth_')
  );
  expect(cookie, 'first authenticated response should set the __Host- auth cookie').toBeTruthy();
  expect(cookie!.sameSite).toBe('Lax');
  // __Host- cookies must have no Domain attribute. Chromium exposes this
  // host-only cookie with the exact request hostname, so it must never
  // collapse to a shared sslip.io or domainstation.com suffix.
  expect(cookie!.domain).toBe(new URL(process.env.E2E_BASE_URL!).hostname);

  // A fresh context with ONLY the cookie (no basic-auth credentials) must get
  // through — this is the leg the VM test cannot cover.
  const cookieCtx = await browser.newContext();
  await cookieCtx.addCookies([
    {
      name: cookie!.name,
      value: cookie!.value,
      url: process.env.E2E_BASE_URL!,
      sameSite: cookie!.sameSite,
      secure: cookie!.secure,
      httpOnly: cookie!.httpOnly,
    },
  ]);
  const cookiePage = await cookieCtx.newPage();
  const res = await cookiePage.goto(SETTINGS_PATH);
  expect(res!.status()).toBe(200);
  await expect(cookiePage.getByRole('heading', { name: 'Settings', exact: true })).toBeVisible();

  // Returning from an external page is a cross-site top-level navigation.
  // Strict withholds the cookie here, even though the same cookie passed
  // the direct-navigation assertion above. The context has no Basic auth.
  const target = new URL(`/${USER}/main/`, process.env.E2E_BASE_URL!).href;
  await cookiePage.route('https://outside.example/', (route) => route.fulfill({
    contentType: 'text/html',
    body: `<a href="${target}">Return to box</a>`,
  }));
  await cookiePage.goto('https://outside.example/');
  const navigation = cookiePage.waitForResponse((response) =>
    response.url() === target && response.request().isNavigationRequest()
  );
  await cookiePage.getByRole('link', { name: 'Return to box' }).click();
  const returned = await navigation;
  expect(returned.status()).toBe(200);
  const headers = await returned.request().allHeaders();
  expect((headers.cookie || '').split('; ').some((part) =>
    part.startsWith(`${cookie!.name}=`)
  )).toBe(true);
  await expect(cookiePage).toHaveURL(target);

  await cookiePage.goto('https://outside.example/');
  const back = await cookiePage.goBack({ waitUntil: 'domcontentloaded' });
  expect(back?.status()).toBe(200);
  await expect(cookiePage).toHaveURL(target);
  await expect(cookiePage).toHaveTitle(/ttyd/i);
});

// Regression for the bug where settings.js's init-time collapse list
// omitted "profile-editor": the form rendered expanded (the no-JS
// fallback) instead of behind the "Add profile" button, and a first click
// on the button then hid it instead of revealing it.
test('session, profile and secret editors all collapse on load and open on click', async ({ browser }) => {
  const page = await authedPage(browser);
  await page.goto(SETTINGS_PATH);

  await expect(page.locator('#session-editor')).toBeHidden();
  await expect(page.locator('#profile-editor')).toBeHidden();
  await expect(page.locator('#secret-editor')).toBeHidden();

  await page.getByRole('button', { name: 'Add session' }).click();
  await expect(page.locator('#session-editor')).toBeVisible();

  await page.getByRole('button', { name: 'Add profile' }).click();
  await expect(page.locator('#profile-editor')).toBeVisible();
});

test('armored public key pane toggles and copies the rendered key', async ({ browser }) => {
  const page = await authedPage(browser);
  await page.goto(SETTINGS_PATH);

  const toggle = page.getByRole('button', { name: /(Show|Hide) public key/ });
  const pane = page.locator('#gpg-key-pane');
  const key = page.locator('#gpg-public-key');
  await expect(toggle).toHaveAttribute('aria-expanded', 'false');
  await expect(pane).toBeHidden();

  await toggle.click();
  await expect(toggle).toHaveText('Hide public key');
  await expect(toggle).toHaveAttribute('aria-expanded', 'true');
  await expect(pane).toBeVisible();
  await expect(key).toContainText('-----BEGIN PGP PUBLIC KEY BLOCK-----');
  await expect(key).toContainText('-----END PGP PUBLIC KEY BLOCK-----');

  const copy = page.getByRole('button', { name: 'Copy armored public key' });
  await copy.click();
  await expect(copy).toHaveAttribute('data-copied', '1');

  await toggle.click();
  await expect(toggle).toHaveText('Show public key');
  await expect(toggle).toHaveAttribute('aria-expanded', 'false');
  await expect(pane).toBeHidden();
});

test('update status reports available commits and links to the GitHub changes', async ({ browser }) => {
  const page = await authedPage(browser);
  const head = '1111111111111111111111111111111111111111';
  await page.route('https://api.github.com/repos/**/compare/**', async (route) => {
    await route.fulfill({
      contentType: 'application/json',
      body: JSON.stringify({
        status: 'ahead',
        ahead_by: 3,
        head_commit: { sha: head },
      }),
    });
  });

  await page.goto(SETTINGS_PATH);
  const status = page.locator('#update-status');
  await expect(status).toHaveAttribute('data-state', 'available');
  await expect(status).toContainText('Agent-box update available: 3 commits.');
  const changes = status.getByRole('link', { name: 'View changes' });
  await expect(changes).toHaveAttribute('href', new RegExp(`/compare/.+\\.\\.\\.${head}$`));
});

test('secret value input is a password field', async ({ browser }) => {
  const page = await authedPage(browser);
  await page.goto(SETTINGS_PATH);
  await expect(addForm(page).locator('input[name="value"]')).toHaveAttribute('type', 'password');
});

test('HTML5 validation blocks an invalid key name', async ({ browser }) => {
  const page = await authedPage(browser);
  await page.goto(SETTINGS_PATH);
  await openSecretEditor(page);
  await addForm(page).locator('input[name="key"]').fill('1BAD-NAME');
  await addForm(page).locator('input[name="value"]').fill('whatever');
  await addForm(page).getByRole('button', { name: 'Save' }).click();
  // The pattern attribute must stop submission client-side: still on the
  // page, no success message, input flagged invalid.
  await expect(addForm(page).locator('input[name="key"]:invalid')).toHaveCount(1);
  await expect(page.locator('.msg')).toHaveCount(0);
});

test('saving a key lists its NAME and never its value; re-saving replaces', async ({ browser }) => {
  const key = uniqueKey();
  const value = `e2e-secret-${key}`;
  const page = await authedPage(browser);
  await page.goto(SETTINGS_PATH);

  await saveKey(page, key, value);
  await expect(page.locator('li', { hasText: key })).toHaveCount(1);
  expect(await page.content()).not.toContain(value);

  // Saving the same key again must replace, not duplicate.
  await saveKey(page, key, value + '-2');
  await expect(page.locator('li', { hasText: key })).toHaveCount(1);
  expect(await page.content()).not.toContain(value);

  // On-box: the env file is user-owned 0600 and holds the REPLACED value.
  if (ENV_FILE) {
    const st = fs.statSync(ENV_FILE);
    expect(st.mode & 0o777).toBe(0o600);
    const content = fs.readFileSync(ENV_FILE, 'utf-8');
    expect(content).toContain(`${key}=${value}-2`);
    expect(content).not.toContain(`${key}=${value}\n`);
  }

  await deleteKey(page, key);
});

test('pencil opens the editor with the key prefilled read-only; saving replaces the value', async ({ browser }) => {
  const key = uniqueKey();
  const page = await authedPage(browser);
  await page.goto(SETTINGS_PATH);
  await saveKey(page, key, 'before-edit');

  await page.locator(`button[data-edit="${key}"]`).click();
  const keyInput = addForm(page).locator('input[name="key"]');
  await expect(keyInput).toHaveValue(key);
  expect(await keyInput.evaluate((el: HTMLInputElement) => el.readOnly)).toBe(true);
  await addForm(page).locator('input[name="value"]').fill('after-edit');
  await addForm(page).getByRole('button', { name: 'Save' }).click();
  await expect(page.locator('.msg')).toHaveText(/Key saved/);
  await expect(page.locator('li', { hasText: key })).toHaveCount(1);

  if (ENV_FILE) {
    expect(fs.readFileSync(ENV_FILE, 'utf-8')).toContain(`${key}=after-edit`);
  }
  await deleteKey(page, key);
});

test('SPA layer: saving and deleting never triggers a full page load', async ({ browser }) => {
  const key = uniqueKey();
  const page = await authedPage(browser);
  await page.goto(SETTINGS_PATH);
  await page.evaluate(() => { (window as any).__noReloadMarker = true; });

  await saveKey(page, key, 'spa-check');
  await deleteKey(page, key);

  expect(await page.evaluate(() => (window as any).__noReloadMarker)).toBe(true);
});

// The live swap patches the DOM toward re-rendered HTML rather than replacing
// it (idiomorph, vendored under modules/src/vendor). These pin the two
// properties that were previously hand-restored after every replaceWith and
// would silently regress the moment the morph options are wrong — as they did
// while this was written: idiomorph reads lifecycle hooks from `callbacks`,
// and a `beforeAttributeUpdated` left at the top level is ignored without a
// word, which closes every folded row on the next swap.
test('morph: a folded-open connection row survives a swap of its region', async ({ browser }) => {
  const page = await authedPage(browser);
  await page.goto(SETTINGS_PATH);

  const row = page.locator('details[data-fold]').first();
  await row.waitFor();
  expect(await row.evaluate((el: HTMLDetailsElement) => el.open)).toBe(false);
  await row.locator('summary').click();
  expect(await row.evaluate((el: HTMLDetailsElement) => el.open)).toBe(true);

  // Saving a secret posts and patches #connect-list among its regions, so
  // this is the real swap path rather than a hand-called helper.
  const key = uniqueKey();
  await saveKey(page, key, 'fold-check');
  expect(await row.evaluate((el: HTMLDetailsElement) => el.open)).toBe(true);
  await deleteKey(page, key);
  expect(await row.evaluate((el: HTMLDetailsElement) => el.open)).toBe(true);
});

test('morph: a swap patches a region in place instead of replacing it', async ({ browser }) => {
  const page = await authedPage(browser);
  await page.goto(SETTINGS_PATH);

  // An expando is invisible to the server and cannot survive re-rendering:
  // it is still there afterwards only if THIS node was patched rather than
  // thrown away. That is what keeps focus, caret, scroll and a mid-paste
  // value across the 2.5s connect poll (issue #410).
  await page.locator('#connect-list button').first().evaluate((el: any) => {
    el.__morphProbe = 'kept';
  });

  const key = uniqueKey();
  await saveKey(page, key, 'identity-check');

  const probe = await page.locator('#connect-list button').first()
    .evaluate((el: any) => el.__morphProbe);
  expect(probe).toBe('kept');
  await deleteKey(page, key);
});

// The other direction, and the one a blanket veto silently breaks: the server
// DOES drive `open` on a connection card — settings-daemon.py renders it open
// while a sign-in flow is waiting, starting, exchanging or failed, which is how
// the code the operator has to paste comes into view. Reaching that state for
// real means running a live `claude auth login`, so the incoming HTML is
// rewritten on the wire instead: same code path, same swap, one attribute
// different from what the daemon actually sent.
test('morph: a row the server renders open is allowed to open', async ({ browser }) => {
  const page = await authedPage(browser);
  await page.route('**/settings/**', async (route, request) => {
    // Never touch the live feed: it is an open SSE stream, so fetching it here
    // would hang, and it carries no HTML to rewrite anyway.
    if (request.url().includes('/events')) return route.continue();
    try {
      const res = await route.fetch();
      const body = await res.text();
      if (!body.includes('data-fold="conn-')) return route.fulfill({ response: res });
      return route.fulfill({
        response: res,
        body: body.replace(/(<details data-fold="conn-[^"]*")/, '$1 open'),
      });
    } catch {
      // A poll still in flight when the test ends; nothing to assert on it.
    }
  });

  await page.goto(SETTINGS_PATH);
  const row = page.locator('details[data-fold^="conn-"]').first();
  await row.waitFor();
  // Rendered open by (rewritten) server HTML on first load.
  expect(await row.evaluate((el: HTMLDetailsElement) => el.open)).toBe(true);

  // Close it by hand, then let a swap deliver server HTML that says open. The
  // veto must not suppress that ADD — only the removal of an operator's fold.
  await row.locator('summary').click();
  expect(await row.evaluate((el: HTMLDetailsElement) => el.open)).toBe(false);

  const key = uniqueKey();
  await saveKey(page, key, 'server-open-check');
  expect(await row.evaluate((el: HTMLDetailsElement) => el.open)).toBe(true);
  await deleteKey(page, key);
  // The fingerprint poll keeps firing after the last assertion; drop the route
  // before teardown so an in-flight one cannot fail the run.
  await page.unrouteAll({ behavior: 'ignoreErrors' });
});

test('morph: a server-opened connection row closes when its state settles', async ({ browser }) => {
  const page = await authedPage(browser);
  let forceOpen = true;
  await page.route('**/settings/**', async (route, request) => {
    if (request.url().includes('/events')) return route.continue();
    try {
      const res = await route.fetch();
      const body = await res.text();
      if (!forceOpen || !body.includes('data-fold="conn-')) {
        return route.fulfill({ response: res, body });
      }
      return route.fulfill({
        response: res,
        body: body.replace(/(<details data-fold="conn-[^"]*")/, '$1 open'),
      });
    } catch {
      // A poll still in flight when the test ends; nothing to assert on it.
    }
  });

  await page.goto(SETTINGS_PATH);
  const row = page.locator('details[data-fold^="conn-"]').first();
  await row.waitFor();
  expect(await row.evaluate((el: HTMLDetailsElement) => el.open)).toBe(true);

  forceOpen = false;
  const key = uniqueKey();
  await saveKey(page, key, 'server-close-check');
  expect(await row.evaluate((el: HTMLDetailsElement) => el.open)).toBe(false);
  await deleteKey(page, key);
  await page.unrouteAll({ behavior: 'ignoreErrors' });
});

test('dismissing the delete confirm keeps the key; accepting removes it', async ({ browser }) => {
  const key = uniqueKey();
  const page = await authedPage(browser);
  await page.goto(SETTINGS_PATH);
  await saveKey(page, key, 'to-be-deleted');
  const row = page.locator('li', { hasText: key });

  page.once('dialog', (d) => d.dismiss());
  await row.getByRole('button', { name: 'Delete' }).click();
  await expect(row).toHaveCount(1);

  page.once('dialog', (d) => d.accept());
  await row.getByRole('button', { name: 'Delete' }).click();
  await expect(page.locator('.msg')).toHaveText(/Key deleted/);
  await expect(row).toHaveCount(0);

  if (ENV_FILE) {
    expect(fs.readFileSync(ENV_FILE, 'utf-8')).not.toContain(key);
  }
});

test('restart is confirm-guarded and kills the agent tmux session', async ({ browser }) => {
  const page = await authedPage(browser);
  await page.goto(SETTINGS_PATH);
  const restart = page.getByRole('button', { name: 'Restart all' });

  if (TMUX_BIN) {
    expect(tmuxSessionAlive(), 'agent tmux session should be alive before the test').toBe(true);
  }

  // Dismissed confirm must be a no-op.
  page.once('dialog', (d) => d.dismiss());
  await restart.click();
  if (TMUX_BIN) expect(tmuxSessionAlive()).toBe(true);

  page.once('dialog', (d) => d.accept());
  await restart.click();
  await expect(page.locator('.msg')).toHaveText(/Restart of all sessions requested/);

  if (TMUX_BIN) {
    await expect.poll(tmuxSessionAlive, { timeout: 10_000 }).toBe(false);
  }
});

// Creation keeps several unsaved settings together until the profile is saved.
test('create a profile with multiple environment settings', async ({ browser }) => {
  const page = await authedPage(browser);
  const name = `e2e_${Date.now().toString(36)}`;
  const first = uniqueKey();
  const second = uniqueKey();
  await page.goto(SETTINGS_PATH);
  await page.getByRole('button', { name: 'Add profile' }).click();
  const editor = page.locator('#profile-editor');
  await editor.getByLabel('Profile name').fill(name);
  await editor.getByLabel('Assistant', { exact: true }).selectOption('claude');
  await editor.getByLabel('Environment setting name').first().fill(first);
  await editor.getByLabel('Value for that setting').first().fill('first-secret');
  await editor.getByRole('button', { name: 'Add setting' }).click();
  await editor.getByLabel('Environment setting name').last().fill('DISCARD_ME');
  await editor.getByRole('button', { name: 'Remove' }).last().click();
  await editor.getByRole('button', { name: 'Add setting' }).click();
  await editor.getByLabel('Environment setting name').last().fill(first);
  await editor.getByLabel('Value for that setting').last().fill('second-secret');
  await editor.getByRole('button', { name: 'Save' }).click();
  await expect(page.locator('.msg')).toContainText('different name');
  await expect(editor).toBeVisible();
  await expect(editor.getByLabel('Value for that setting').last()).toHaveValue('second-secret');
  await editor.getByLabel('Environment setting name').last().fill('');
  await editor.getByRole('button', { name: 'Save' }).click();
  await expect(page.locator('.msg')).toContainText('Enter a name');
  await expect(editor.getByLabel('Value for that setting').last()).toHaveValue('second-secret');
  await editor.getByLabel('Environment setting name').last().fill(second);
  await editor.getByRole('button', { name: 'Save' }).click();
  const profile = page.locator('.prof-row', { hasText: name });
  await expect(profile).toContainText('2 harness settings');
  await profile.locator('summary').click();
  await expect(profile).toContainText(first);
  await expect(profile).toContainText(second);
  await expect(page.locator('body')).not.toContainText('second-secret');
  page.once('dialog', d => d.accept());
  await profile.getByRole('button', { name: 'Delete', exact: true }).click();
  await expect(profile).toHaveCount(0);
  await page.close();
});
