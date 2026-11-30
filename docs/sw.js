// Offline support: app shell is cached; bot data is network-first with cached fallback.
const CACHE = "arbbot-v1";
const SHELL = ["./", "index.html", "manifest.webmanifest", "icons/icon-192.png", "icons/icon-512.png"];

self.addEventListener("install", e => {
  e.waitUntil(caches.open(CACHE).then(c => c.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", e => {
  e.waitUntil(caches.keys()
    .then(keys => Promise.all(keys.filter(k => k !== CACHE).map(k => caches.delete(k))))
    .then(() => self.clients.claim()));
});

self.addEventListener("fetch", e => {
  const url = new URL(e.request.url);
  if (e.request.method !== "GET" || url.origin !== location.origin) return;
  // Always try the network first so data and app updates show up; fall back to cache offline.
  e.respondWith(
    fetch(e.request).then(res => {
      if (res.ok) {
        const key = url.pathname.endsWith("state.json") ? new Request(url.pathname) : e.request;
        const copy = res.clone();
        caches.open(CACHE).then(c => c.put(key, copy));
      }
      return res;
    }).catch(() => caches.match(url.pathname.endsWith("state.json") ? new Request(url.pathname) : e.request))
  );
});
