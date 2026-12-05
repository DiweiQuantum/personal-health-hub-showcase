// App shell only. Health data from /api/ is never cached here.
const C = "phh-shell-v44", SHELL = ["./", "index.html", "app.css?v=44", "app.js?v=44",
  "components/ride-map/ride-map.css?v=44", "components/ride-map/ride-map.js?v=44", "components/extras/extras.css?v=44", "components/extras/extras.js?v=44", "components/algo/algo.css?v=44", "components/algo/algo.js?v=44", "icon.svg", "manifest.webmanifest"];
self.addEventListener("install", e => { e.waitUntil(caches.open(C).then(c => c.addAll(SHELL)).then(() => self.skipWaiting())); });
self.addEventListener("activate", e => { e.waitUntil(caches.keys().then(ks => Promise.all(ks.filter(k => k.startsWith("phh-shell-") && k !== C).map(k => caches.delete(k)))).then(() => self.clients.claim())); });
self.addEventListener("fetch", e => {
  const u = new URL(e.request.url);
  if (e.request.method !== "GET" || u.origin !== location.origin || u.pathname.includes("/api/") || u.pathname === "/map-frame") return;
  e.respondWith(fetch(e.request).then(r => { if (r.ok) { const cp = r.clone(); caches.open(C).then(c => c.put(e.request, cp)); } return r; }).catch(() => caches.match(e.request)));
});
