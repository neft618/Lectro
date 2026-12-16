// Only these routes and the preparation reminder fields belong in a shareable URL.
const views = new Set(['prep', 'library', 'deadlines', 'courses', 'metrics']);
const fallbackKey = 'lectro.telegram.fallback';

export function readView(search) {
  const query = new URLSearchParams(search);
  const view = query.get('view');
  const deepKey = view === 'prep' ? query.get('lesson') : null;
  return {
    tab: views.has(view) ? view : 'schedule',
    deepKey,
    rid: deepKey ? query.get('rid') : null,
  };
}

export function viewPath(view, initialQuery) {
  if (!views.has(view)) return '/';
  const query = new URLSearchParams({ view });
  if (view === 'prep' && initialQuery) {
    for (const key of ['lesson', 'rid']) {
      if (initialQuery.has(key)) query.set(key, initialQuery.get(key));
    }
  }
  return '/?' + query.toString();
}

function withinSessionLifetime(data) {
  const issued = new URLSearchParams(data).get('auth_date');
  if (!issued || !/^\d+$/.test(issued)) return false;
  const age = Date.now() / 1000 - Number(issued);
  return age >= -60 && age <= 86400;
}

export function beginTelegramSession(browser) {
  const { location, history } = browser;
  const launch = new URLSearchParams(location.hash.slice(1));
  const fromFragment = launch.get('tgWebAppData');
  const fromSdk = browser.Telegram?.WebApp?.initData || '';
  const auth = fromFragment ?? fromSdk;
  const query = new URLSearchParams(location.search);
  const path = viewPath(query.get('view'), query) + (location.hash === '#mainContent' ? '#mainContent' : '');
  if (location.pathname + location.search + location.hash !== path) {
    history.replaceState(history.state, '', path);
  }

  try {
    const storage = browser.sessionStorage;
    if (fromFragment && auth !== fromSdk && withinSessionLifetime(auth)) {
      storage.setItem(fallbackKey, auth);
      return auth;
    }
    // On reload the SDK may still remember a previous account if it was absent
    // during the latest launch. This tab's newer fallback session takes priority.
    const navigation = browser.performance?.getEntriesByType?.('navigation')?.[0];
    const newLaunch = Array.from(launch.keys()).some(key => key.startsWith('tgWebApp'));
    if (!newLaunch && navigation?.type === 'reload') {
      const cached = storage.getItem(fallbackKey);
      if (cached) {
        if (withinSessionLifetime(cached)) return cached;
        storage.removeItem(fallbackKey);
        return '';
      }
    }
    storage.removeItem(fallbackKey);
  } catch {
    // Some webviews disable storage. The current launch still works in memory.
  }
  return auth;
}
