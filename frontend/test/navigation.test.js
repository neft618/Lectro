import assert from 'node:assert/strict';
import test from 'node:test';
import { beginTelegramSession, readView, viewPath } from '../src/navigation.js';

function sessionStorage() {
  const items = new Map();
  return {
    getItem: key => items.get(key) ?? null,
    setItem: (key, value) => items.set(key, value),
    removeItem: key => items.delete(key),
  };
}

function browser(path, { sdk = '', storage = sessionStorage(), type = 'navigate' } = {}) {
  const location = new URL(path, 'https://lectro.invalid');
  const history = {
    state: null,
    replaceState(state, title, next) { location.href = new URL(next, location).href; },
  };
  return {
    location, history, sessionStorage: storage,
    Telegram: { WebApp: { initData: sdk } },
    performance: { getEntriesByType: () => [{ type }] },
  };
}

const now = Math.floor(Date.now() / 1000);
const fixture = (label, issued = now) => new URLSearchParams({ label, auth_date: issued }).toString();
const launch = data => '#' + new URLSearchParams({ tgWebAppData: data, tgWebAppVersion: '8.0' });

test('only the current preparation reminder supplies a lesson and receipt', () => {
  const reminder = '?view=prep&lesson=abc&rid=123';
  const fromReminder = { tab: 'prep', deepKey: 'abc', rid: '123' };
  assert.deepEqual(readView(reminder), fromReminder);
  assert.deepEqual(readView('?view=library&lesson=abc&rid=123'), { tab: 'library', deepKey: null, rid: null });
  assert.deepEqual(readView('?view=prep'), { tab: 'prep', deepKey: null, rid: null });
  assert.deepEqual(readView('?view=unknown'), { tab: 'schedule', deepKey: null, rid: null });
  assert.deepEqual(readView(reminder), fromReminder);
});

test('capture launch data once and keep only the preparation deep link in the address', () => {
  const auth = fixture('current');
  const tab = browser('/?view=prep&lesson=lesson%2F1&rid=receipt&extra=discard' + launch(auth));
  assert.equal(beginTelegramSession(tab), auth);
  assert.equal(tab.location.href, 'https://lectro.invalid/?view=prep&lesson=lesson%2F1&rid=receipt');
  assert.equal(viewPath('metrics'), '/?view=metrics');
  assert.equal(viewPath('schedule'), '/');
  assert.equal(viewPath('unknown'), '/');
});

test('a fragment-only session survives refresh in its tab, while a shared link starts fresh', () => {
  const storage = sessionStorage();
  const auth = fixture('current');
  beginTelegramSession(browser('/' + launch(auth), { storage }));
  assert.equal(beginTelegramSession(browser('/?view=courses', { storage, type: 'reload' })), auth);
  assert.equal(beginTelegramSession(browser('/#mainContent', { storage, type: 'reload' })), auth);
  assert.equal(beginTelegramSession(browser('/')), '');
  assert.equal(beginTelegramSession(browser('/', { storage })), '');
  assert.equal(beginTelegramSession(browser('/', { storage, type: 'reload' })), '');
});

test('refresh cannot extend the lifetime of a tab-scoped session', t => {
  const storage = sessionStorage();
  beginTelegramSession(browser('/' + launch(fixture('current')), { storage }));
  t.mock.method(Date, 'now', () => (now + 86401) * 1000);
  assert.equal(beginTelegramSession(browser('/', { storage, type: 'reload' })), '');
});

test('a new Telegram launch supersedes an earlier session', () => {
  const storage = sessionStorage();
  const old = fixture('previous');
  const fresh = fixture('current');
  beginTelegramSession(browser('/' + launch(old), { storage }));
  assert.equal(beginTelegramSession(browser('/' + launch(fresh), { sdk: old, storage })), fresh);
  assert.equal(beginTelegramSession(browser('/', { storage, type: 'reload' })), fresh);
  assert.equal(beginTelegramSession(browser('/', { sdk: old, storage, type: 'reload' })), fresh);
  assert.equal(beginTelegramSession(browser('/', { sdk: old, storage, type: 'navigate' })), old);
  assert.equal(beginTelegramSession(browser('/', { storage, type: 'reload' })), '');
});

test('expired or empty launches supersede cached credentials', () => {
  const storage = sessionStorage();
  const expired = fixture('expired', now - 86401);
  for (const data of [expired, '']) {
    beginTelegramSession(browser('/' + launch(fixture('previous')), { storage }));
    assert.equal(beginTelegramSession(browser('/' + launch(data), { storage })), data);
    assert.equal(beginTelegramSession(browser('/', { storage, type: 'reload' })), '');
  }
});

test('launch cleanup and in-memory authorization work with storage disabled', () => {
  const auth = fixture('current');
  const tab = browser('/?view=metrics' + launch(auth));
  Object.defineProperty(tab, 'sessionStorage', { get() { throw new Error('Storage disabled'); } });
  assert.equal(beginTelegramSession(tab), auth);
  assert.equal(tab.location.hash, '');
  assert.equal(beginTelegramSession(browser('/', { sdk: auth, type: 'reload' })), auth);
});
