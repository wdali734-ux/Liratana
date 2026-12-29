// v18
const CACHE_NAME = 'liratna-shell-v18';
const ALERTS_CACHE = 'liratna-alerts-v1';
const ALERTS_SYNC_TAG = 'liratna-price-alerts';
const ALERTS_URL = new URL('./alerts.json', self.location).href;
const PRICES_URL = new URL('./data/prices.json', self.location).href;
const SYP_OLD_PER_SYP_NEW = 100;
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
        // عدم وجود الملف يجب ألا يمنع تثبيت عامل الخدمة
        cache.add(url).catch(() => null)
      )))
      .then(() => caches.open(ALERTS_CACHE))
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

/* ===== تنبيهات الأسعار ===== */
function isPositive(value) {
  return typeof value === 'number' && Number.isFinite(value) && value > 0;
}

function toAlertUnit(value, unit) {
  if(!isPositive(value)) return null;
  return unit === 'SYP_NEW' ? value / SYP_OLD_PER_SYP_NEW : value;
}

function readAssetPrice(data, asset, city) {
  if(asset === 'USD') {
    const rates = Array.isArray(data.rates) ? data.rates : [];
    if(city) {
      const match = rates.find(rate => rate && rate.city === city);
      if(match && isPositive(match.p)) {
        return {price: match.p, previous: isPositive(match.old) ? match.old : null};
      }
    }
    const currency = data.currencies && data.currencies.USD;
    if(currency && isPositive(currency.sell)) {
      return {price: currency.sell, previous: isPositive(currency.old) ? currency.old : null};
    }
    for(const rate of rates) {
      if(rate && isPositive(rate.p)) {
        return {price: rate.p, previous: isPositive(rate.old) ? rate.old : null};
      }
    }
    return null;
  }
  if(asset === 'G21' || asset === 'G18') {
    const code = asset.slice(1);
    const entry = data.gold && data.gold[code];
    if(entry && isPositive(entry.p)) {
      return {price: entry.p, previous: isPositive(entry.old) ? entry.old : null};
    }
  }
  return null;
}

function ruleMatches(rule, current, previous) {
  const threshold = Number(rule.value);
  if(!isPositive(threshold) || !isPositive(current)) return false;
  if(rule.mode === 'below') return current < threshold;
  if(rule.mode === 'above') return current > threshold;
  if(rule.mode === 'change') return isPositive(previous) && Math.abs(current - previous) >= threshold;
  return false;
}

function alertLabel(asset) {
  if(asset === 'USD') return 'سعر صرف الدولار';
  if(asset === 'G21') return 'ذهب عيار 21';
  if(asset === 'G18') return 'ذهب عيار 18';
  return 'السعر';
}

function modeLabel(mode, valueText, unitText) {
  if(mode === 'below') return `انخفض إلى أقل من ${valueText} ${unitText}`;
  if(mode === 'above') return `ارتفع إلى أكثر من ${valueText} ${unitText}`;
  if(mode === 'change') return `تغيّر بمقدار ${valueText} ${unitText}`;
  return '';
}

async function loadAlertRules() {
  try {
    const cache = await caches.open(ALERTS_CACHE);
    const response = await cache.match(ALERTS_URL);
    if(!response) return [];
    const parsed = await response.json();
    return Array.isArray(parsed) ? parsed : [];
  } catch (error) {
    return [];
  }
}

async function saveAlertRules(rules) {
  const existing = await loadAlertRules();
  const existingById = new Map(existing.filter(rule => rule && rule.id).map(rule => [rule.id, rule]));
  const merged = rules.map(rule => {
    const previous = rule && rule.id ? existingById.get(rule.id) : null;
    if(previous && previous.triggeredAt && !(rule && rule.triggeredAt)) {
      return {...rule, triggeredAt: previous.triggeredAt};
    }
    return rule;
  });
  const cache = await caches.open(ALERTS_CACHE);
  await cache.put(ALERTS_URL, new Response(JSON.stringify(merged), {
    headers: {'Content-Type': 'application/json; charset=utf-8'}
  }));
  return merged;
}

async function evaluatePriceAlerts() {
  const rules = await loadAlertRules();
  if(!rules.length) return;
  let data;
  try {
    const res = await fetch(`${PRICES_URL}?t=${Date.now()}`, {cache: 'no-store'});
    if(!res.ok) return;
    data = await res.json();
  } catch (error) {
    return;
  }

  const triggered = [];
  const updated = rules.map(rule => {
    if(!rule || !rule.id || !rule.active || rule.triggeredAt) return rule;
    const raw = readAssetPrice(data, rule.asset, rule.city || null);
    if(!raw) return rule;
    const current = toAlertUnit(raw.price, rule.unit);
    if(current === null) return rule;
    const previous = toAlertUnit(raw.previous, rule.unit)
      || (isPositive(rule.lastSeen) ? rule.lastSeen : null);
    const next = {
      ...rule,
      lastSeen: current
    };
    if(ruleMatches(rule, current, previous)) {
      next.triggeredAt = new Date().toISOString();
      const unitText = rule.unit === 'SYP_NEW' ? 'ل.س جديدة' : 'ل.س قديمة';
      const valueText = Number(rule.value).toLocaleString('ar-EG', {numberingSystem: 'arab', useGrouping: false, maximumFractionDigits: 2});
      const currentText = current ? current.toLocaleString('ar-EG', {numberingSystem: 'arab', useGrouping: false, maximumFractionDigits: 2}) : '—';
      triggered.push({
        id: rule.id,
        title: 'ليرتنا — تنبيه سعر',
        options: {
          body: `${alertLabel(rule.asset)}: ${modeLabel(rule.mode, valueText, unitText)}. السعر الحالي ${currentText} ${unitText}`,
          icon: './icon-192.png',
          badge: './icon-192.png',
          tag: `liratna-alert-${rule.id}`,
          data: {url: './'}
        }
      });
    }
    return next;
  });

  await saveAlertRules(updated);
  for(const item of triggered) {
    try {
      await self.registration.showNotification(item.title, item.options);
    } catch (error) {
      // تجاهل فشل عرض الإشعار دون إيقاف باقي التنبيهات
    }
  }
  if(triggered.length) {
    const windows = await self.clients.matchAll({type: 'window', includeUncontrolled: true});
    windows.forEach(client => client.postMessage({
      type: 'ALERTS_TRIGGERED',
      ids: triggered.map(item => item.id)
    }));
  }
}

self.addEventListener('message', event => {
  const data = event.data;
  if(!data || typeof data !== 'object') return;
  if(data.type === 'SYNC_ALERTS' && Array.isArray(data.rules)) {
    event.waitUntil(saveAlertRules(data.rules).catch(() => null));
  } else if(data.type === 'CHECK_ALERTS') {
    event.waitUntil(evaluatePriceAlerts().catch(() => null));
  }
});

self.addEventListener('periodicsync', event => {
  if(event.tag === ALERTS_SYNC_TAG) {
    event.waitUntil(evaluatePriceAlerts().catch(() => null));
  }
});

self.addEventListener('sync', event => {
  if(event.tag === ALERTS_SYNC_TAG) {
    event.waitUntil(evaluatePriceAlerts().catch(() => null));
  }
});

self.addEventListener('push', event => {
  let title = 'ليرتنا — تحديث الأسعار';
  let options = {
    body: 'تم توفر تحديث جديد للأسعار',
    icon: './icon-192.png',
    badge: './icon-192.png',
    data: {url: './'}
  };
  if(event.data) {
    try {
      const payload = event.data.json();
      title = payload.title || title;
      options = {...options, ...(payload.options || {})};
    } catch (error) {
      options.body = event.data.text() || options.body;
    }
  }
  event.waitUntil(self.registration.showNotification(title, options));
});

self.addEventListener('notificationclick', event => {
  event.notification.close();
  const targetUrl = (event.notification.data && event.notification.data.url) || './';
  event.waitUntil(
    self.clients.matchAll({type: 'window', includeUncontrolled: true})
      .then(clients => {
        const existing = clients.find(client => client.url === new URL(targetUrl, self.location).href)
          || clients[0];
        if(existing && 'focus' in existing) return existing.focus();
        return self.clients.openWindow(targetUrl);
      })
  );
});
