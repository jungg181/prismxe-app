/* EyePatrol service worker — makes /eyepatrol/ installable as a phone app
   and opens the clock page even with a weak signal. Network-first: the
   live page always wins; the cached copy is used only when offline.
   Bump CACHE when the clock page or icons change. */
const CACHE = 'eyepatrol-v1';
const CORE = ['/eyepatrol/', '/static/eyepatrol/icon-192.png'];

self.addEventListener('install', (e) => {
  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(CORE)).then(() => self.skipWaiting()));
});

self.addEventListener('activate', (e) => {
  e.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (e) => {
  if (e.request.method !== 'GET') return;          // punches / scans / alerts go straight to the server
  const url = new URL(e.request.url);
  if (url.origin !== self.location.origin) return;
  if (url.pathname !== '/eyepatrol/' && !url.pathname.startsWith('/static/eyepatrol/')) return;
  e.respondWith(
    fetch(e.request).then((res) => {
      if (res && res.ok) { const copy = res.clone(); caches.open(CACHE).then((c) => c.put(e.request, copy)); }
      return res;
    }).catch(() => caches.match(e.request))
  );
});
