const SHELL_CACHE = "folio-shell-v9";
const EPUB_CACHE = "folio-epub-v2";
const SHELL_ASSETS = [
  "/",
  "/styles.css?v=16",
  "/pdf_viewer.js?v=16",
  "/app.js?v=16",
  "/vendor/pdf.min.js",
  "/vendor/pdf.worker.min.js",
  "/vendor/pdf_viewer.min.css",
  "/icon.svg",
  "/manifest.json",
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(SHELL_CACHE).then((cache) => cache.addAll(SHELL_ASSETS)).catch(() => {})
  );
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) =>
        Promise.all(
          keys
            .filter((k) => k !== SHELL_CACHE && k !== EPUB_CACHE)
            .map((k) => caches.delete(k))
        )
      )
      .then(() => self.clients.claim())
      .catch(() => {})
  );
});

async function networkFirstWithFallback(req, timeoutMs = 6000) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const resp = await fetch(req, { signal: controller.signal });
    clearTimeout(timer);
    if (resp && resp.ok) {
      const clone = resp.clone();
      caches
        .open(SHELL_CACHE)
        .then((cache) => cache.put(req, clone))
        .catch(() => {});
    }
    return resp;
  } catch (_) {
    clearTimeout(timer);
    try {
      const cache = await caches.open(SHELL_CACHE);
      const cached = await cache.match(req, { ignoreSearch: true });
      if (cached) return cached;
      if (req.mode === "navigate") {
        const rootCached = await cache.match("/", { ignoreSearch: true });
        if (rootCached) return rootCached;
      }
    } catch (_) {}
    if (req.mode === "navigate") {
      return new Response(
        '<!DOCTYPE html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">' +
          '<body style="font-family:system-ui,sans-serif;background:#f6f1e7;color:#2c241b;display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0;text-align:center;padding:24px">' +
          '<div><h2 style="margin:0 0 8px">Folio could not connect</h2><p style="margin:0 0 16px;opacity:.75">Check your connection and tap Reload.</p>' +
          '<button onclick="location.reload()" style="padding:10px 20px;border:0;border-radius:8px;background:#8c4a27;color:#fff;font-size:15px;cursor:pointer">Reload Folio</button></div></body>',
        { status: 503, headers: { "Content-Type": "text/html; charset=utf-8" } }
      );
    }
    return new Response("Offline", { status: 503, headers: { "Content-Type": "text/plain" } });
  }
}

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;

  // Never intercept dynamic API calls (except covers) or byte-range PDF streams
  if (
    (url.pathname.startsWith("/api/") && !/^\/api\/books\/[^/]+\/cover$/.test(url.pathname)) ||
    url.pathname.startsWith("/pdf/")
  ) {
    return;
  }

  // Cache-first for immutable EPUB resources, self-hosted PDF.js vendor assets & cover thumbnails
  if (
    url.pathname.startsWith("/epub/") ||
    url.pathname.startsWith("/vendor/") ||
    /^\/api\/books\/[^/]+\/cover$/.test(url.pathname)
  ) {
    event.respondWith(
      caches
        .open(EPUB_CACHE)
        .then((cache) =>
          cache.match(req).then((cached) => {
            if (cached) return cached;
            return fetch(req).then((resp) => {
              if (resp.ok) cache.put(req, resp.clone()).catch(() => {});
              return resp;
            });
          })
        )
        .catch(() => fetch(req))
    );
    return;
  }

  // Network-first (never blocked on CacheStorage) with timeout + offline fallback
  event.respondWith(networkFirstWithFallback(req, req.mode === "navigate" ? 8000 : 5000));
});
