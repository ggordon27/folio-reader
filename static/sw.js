const SHELL_CACHE = "folio-shell-v9";
const EPUB_CACHE = "folio-epub-v2";
const OFFLINE_BOOKS_CACHE = "folio-offline-books-v1";
const SHELL_ASSETS = [
  "/",
  "/styles.css?v=17",
  "/offline.js?v=17",
  "/pdf_viewer.js?v=17",
  "/app.js?v=17",
  "/vendor/pdf.min.js",
  "/vendor/pdf.worker.min.js",
  "/vendor/pdf_viewer.min.css",
  "/icon.svg",
  "/icon-192.png",
  "/icon-512.png",
  "/manifest.json",
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(SHELL_CACHE).then((cache) => cache.addAll(SHELL_ASSETS)).catch(() => {})
  );
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  const keep = new Set([SHELL_CACHE, EPUB_CACHE, OFFLINE_BOOKS_CACHE]);
  event.waitUntil(
    caches
      .keys()
      .then((keys) => Promise.all(keys.filter((k) => !keep.has(k)).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;

  // 1. Pinned PDF files: serve from offline cache first when pinned, else network
  if (url.pathname.startsWith("/pdf/")) {
    event.respondWith(
      caches.open(OFFLINE_BOOKS_CACHE).then((cache) =>
        cache.match(req, { ignoreSearch: true }).then((hit) => hit || fetch(req))
      )
    );
    return;
  }

  // 2. EPUB resources & cover thumbnails: check pinned offline cache, then EPUB cache, then network
  if (url.pathname.startsWith("/epub/") || url.pathname.endsWith("/cover")) {
    event.respondWith(
      caches.open(OFFLINE_BOOKS_CACHE).then((offCache) =>
        offCache.match(req).then((pinHit) => {
          if (pinHit) return pinHit;
          return caches.open(EPUB_CACHE).then((cache) =>
            cache.match(req).then((cached) => {
              if (cached) return cached;
              return fetch(req).then((resp) => {
                if (resp && resp.ok) {
                  cache.put(req, resp.clone()).catch(() => {});
                }
                return resp;
              });
            })
          );
        })
      )
    );
    return;
  }

  // 3. Library & book manifest API GETs: network-first with offline cache fallback
  if (url.pathname === "/api/books" || /^\/api\/books\/[^/]+$/.test(url.pathname)) {
    event.respondWith(
      fetch(req)
        .then((resp) => {
          if (resp && resp.ok) {
            const copy = resp.clone();
            caches.open(OFFLINE_BOOKS_CACHE).then((c) => c.put(req, copy)).catch(() => {});
          }
          return resp;
        })
        .catch(() =>
          caches.open(OFFLINE_BOOKS_CACHE).then((c) => c.match(req)).then((hit) => hit || new Response(JSON.stringify({ error: "Offline" }), { status: 503, headers: { "Content-Type": "application/json" } }))
        )
    );
    return;
  }

  // 4. Other API endpoints stay network-only
  if (url.pathname.startsWith("/api/")) return;

  // 5. Network-first for app shell so updates take effect immediately, with offline fallback
  event.respondWith(
    fetch(req)
      .then((resp) => {
        if (resp && resp.ok) {
          const copy = resp.clone();
          caches.open(SHELL_CACHE).then((c) => c.put(req, copy)).catch(() => {});
        }
        return resp;
      })
      .catch(() => caches.match(req))
  );
});
