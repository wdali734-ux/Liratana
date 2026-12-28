// v14
const CACHE_NAME = 'liratna-shell-v14';
const APP_URL = new URL('./', self.location).href;
const APP_SHELL = [
  './',
  './manifest.json',
  './icon.svg',
  './icon-192.png',
  './icon-512.png',
  './data/prices.json',
  './data/price-history.json'
];
const DATA_PATH_PREFIX = new URL('./data/', self.location).pathname;

function isFreshDataRequest(url) {
  return url.pathname.startsWith(DATA_PATH_PREFIX) && url.pathname.endsWith('.json');
}

self.addEventListener('install', event => {
  event.waitUntil(
    caches.open(CACHE_NAME)
      .then(cache => Promise.all(APP_SHELL.map(url =>
        // عدم توفر ملف لا يجب أن يمنع تثبيت Service Worker
        cache.add(url).catch(() => null)
      )))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', event => {
  event.waitUntil(
    caches.keys()
      .then(keys => Promise.all(keys
        .filter(key => key.startsWith('liratna-shell-') && key !== CACHE_NAME)
        .map(key => caches.delete(key))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', event => {
  const request = event.request;
  const url = new URL(request.url);
  if(request.method !== 'GET' || url.origin !== self.location.origin) return;

  const dataRequest = isFreshDataRequest(url);
  const fetchOptions = dataRequest ? {cache: 'no-store'} : undefined;
  const cacheKey = dataRequest ? new Request(url.origin + url.pathname) : request;

  let cacheUpdate = Promise.resolve();
  const networkPromise = fetch(request, fetchOptions).then(async response => {
    if(response.ok) {
      const copy = response.clone();
      cacheUpdate = caches.open(CACHE_NAME)
        .then(cache => cache.put(cacheKey, copy))
        .catch(() => null);
      return response;
    }
    const cached = await caches.match(cacheKey, {ignoreSearch: true});
    return cached || response;
  });

  // waitUntil يُستدعى متزامناً مع حدث fetch، ويشارك نفس وعد الشبكة مع respondWith
  event.waitUntil(networkPromise.then(() => cacheUpdate).catch(() => null));

  event.respondWith(
    networkPromise.catch(async () => {
      const cached = await caches.match(request, {ignoreSearch: true});
      if(cached) return cached;
      if(request.mode === 'navigate') {
        const app = await caches.match(APP_URL);
        if(app) return app;
      }
      if(dataRequest) {
        return new Response(JSON.stringify({error: 'offline'}), {
          status: 503,
          headers: {'Content-Type': 'application/json; charset=utf-8'}
        });
      }
      return new Response('غير متصل بالإنترنت', {
        status: 503,
        headers: {'Content-Type': 'text/plain; charset=utf-8'}
      });
    })
  );
});
