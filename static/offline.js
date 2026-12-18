/**
 * FolioOffline — IndexedDB pinned-book storage, Cache Storage asset pinning,
 * and FIFO mutation outbox for true offline reading and note-taking.
 */
(function () {
  const DB_NAME = "folio_offline_v1";
  const DB_VERSION = 1;
  const OFFLINE_CACHE_NAME = "folio-offline-books-v1";

  let _dbPromise = null;

  function openDb() {
    if (_dbPromise) return _dbPromise;
    _dbPromise = new Promise((resolve, reject) => {
      if (typeof indexedDB === "undefined") {
        reject(new Error("IndexedDB unavailable"));
        return;
      }
      const req = indexedDB.open(DB_NAME, DB_VERSION);
      req.onupgradeneeded = () => {
        const db = req.result;
        if (!db.objectStoreNames.contains("pinned_books")) {
          db.createObjectStore("pinned_books", { keyPath: "id" });
        }
        if (!db.objectStoreNames.contains("outbox")) {
          db.createObjectStore("outbox", { keyPath: "seq", autoIncrement: true });
        }
      };
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => reject(req.error || new Error("Failed to open IndexedDB"));
    });
    return _dbPromise;
  }

  async function _tx(storeName, mode, fn) {
    const db = await openDb();
    return new Promise((resolve, reject) => {
      const tx = db.transaction(storeName, mode);
      const store = tx.objectStore(storeName);
      let out;
      try {
        out = fn(store);
      } catch (e) {
        reject(e);
        return;
      }
      tx.oncomplete = () => resolve(out && typeof out.result !== "undefined" ? out.result : out);
      tx.onerror = () => reject(tx.error || new Error("IndexedDB transaction failed"));
    });
  }

  async function isPinned(bookId) {
    try {
      const rec = await _tx("pinned_books", "readonly", (s) => s.get(bookId));
      return Boolean(rec);
    } catch (_) {
      return false;
    }
  }

  async function listPinnedIds() {
    try {
      const keys = await _tx("pinned_books", "readonly", (s) => s.getAllKeys());
      return new Set(keys || []);
    } catch (_) {
      return new Set();
    }
  }

  async function getPinnedBook(bookId) {
    try {
      const rec = await _tx("pinned_books", "readonly", (s) => s.get(bookId));
      return rec ? rec.book : null;
    } catch (_) {
      return null;
    }
  }

  async function listPinnedBooks() {
    try {
      const recs = await _tx("pinned_books", "readonly", (s) => s.getAll());
      return (recs || []).map((r) => r.book).filter(Boolean);
    } catch (_) {
      return [];
    }
  }

  async function updatePinnedBookSnapshot(bookId, updaterFn) {
    try {
      const rec = await _tx("pinned_books", "readonly", (s) => s.get(bookId));
      if (!rec || !rec.book) return;
      const updated = updaterFn({ ...rec.book }) || rec.book;
      rec.book = updated;
      await _tx("pinned_books", "readwrite", (s) => s.put(rec));
      if (typeof caches !== "undefined") {
        const cache = await caches.open(OFFLINE_CACHE_NAME);
        await cache.put(
          `/api/books/${encodeURIComponent(bookId)}`,
          new Response(JSON.stringify(updated), {
            headers: { "Content-Type": "application/json" },
          })
        );
      }
    } catch (_) {}
  }

  async function pinBook(book, onProgress) {
    if (!book || !book.id) throw new Error("No active book to pin");
    if (typeof caches === "undefined") throw new Error("Cache Storage is unavailable in this browser");

    const bookId = book.id;
    const fmt = (book.format || ((book.name || "").toLowerCase().endsWith(".pdf") ? "pdf" : "epub")).toLowerCase();
    const cache = await caches.open(OFFLINE_CACHE_NAME);
    const assetUrls = [];

    const apiUrl = `/api/books/${encodeURIComponent(bookId)}`;
    await cache.put(
      apiUrl,
      new Response(JSON.stringify(book), {
        headers: { "Content-Type": "application/json" },
      })
    );
    assetUrls.push(apiUrl);

    if (fmt === "pdf") {
      if (typeof onProgress === "function") onProgress(0, 1);
      const pdfUrl = `/pdf/${encodeURIComponent(bookId)}/book.pdf`;
      const resp = await fetch(pdfUrl, { credentials: "same-origin" });
      if (!resp.ok) throw new Error(`Failed to cache PDF (HTTP ${resp.status})`);
      await cache.put(pdfUrl, resp.clone());
      assetUrls.push(pdfUrl);
      if (typeof onProgress === "function") onProgress(1, 1);
    } else {
      const chapters = (book.manifest && book.manifest.chapters) || [];
      const uniqueHrefs = Array.from(new Set(chapters.map((c) => c.href).filter(Boolean)));
      const total = uniqueHrefs.length;
      let done = 0;
      const batchSize = 4;
      for (let i = 0; i < uniqueHrefs.length; i += batchSize) {
        const batch = uniqueHrefs.slice(i, i + batchSize);
        await Promise.all(
          batch.map(async (href) => {
            const url = `/epub/${encodeURIComponent(bookId)}/${href}`;
            try {
              const resp = await fetch(url, { credentials: "same-origin" });
              if (resp.ok) {
                await cache.put(url, resp.clone());
                assetUrls.push(url);
              }
            } catch (_) {}
            done += 1;
            if (typeof onProgress === "function") onProgress(done, total);
          })
        );
      }
    }

    await _tx("pinned_books", "readwrite", (s) =>
      s.put({
        id: bookId,
        format: fmt,
        pinnedAt: new Date().toISOString(),
        assetUrls,
        book,
      })
    );
    return { cachedUrls: assetUrls.length };
  }

  async function unpinBook(bookId) {
    try {
      const rec = await _tx("pinned_books", "readonly", (s) => s.get(bookId));
      if (rec && Array.isArray(rec.assetUrls) && typeof caches !== "undefined") {
        const cache = await caches.open(OFFLINE_CACHE_NAME);
        await Promise.all(rec.assetUrls.map((u) => cache.delete(u).catch(() => {})));
      }
      await _tx("pinned_books", "readwrite", (s) => s.delete(bookId));
    } catch (_) {}
  }

  async function enqueueMutation(item) {
    await _tx("outbox", "readwrite", (s) =>
      s.add({
        bookId: item.bookId || "",
        url: item.url,
        method: item.method || "POST",
        body: item.body !== undefined ? item.body : null,
        kind: item.kind || "mutation",
        createdAt: new Date().toISOString(),
      })
    );
    return getOutboxCount();
  }

  async function getOutboxCount() {
    try {
      const items = await _tx("outbox", "readonly", (s) => s.getAll());
      return (items || []).length;
    } catch (_) {
      return 0;
    }
  }

  async function flushOutbox() {
    if (typeof navigator !== "undefined" && navigator.onLine === false) {
      return { flushed: 0, remaining: await getOutboxCount() };
    }
    let items = [];
    try {
      items = (await _tx("outbox", "readonly", (s) => s.getAll())) || [];
    } catch (_) {
      return { flushed: 0, remaining: 0 };
    }
    let flushed = 0;
    for (const item of items) {
      try {
        const opts = {
          method: item.method || "POST",
          credentials: "same-origin",
        };
        if (item.body !== null && item.body !== undefined) {
          opts.headers = { "Content-Type": "application/json" };
          opts.body = typeof item.body === "string" ? item.body : JSON.stringify(item.body);
        }
        const res = await fetch(item.url, opts);
        if (res.ok || res.status === 404 || res.status === 409) {
          await _tx("outbox", "readwrite", (s) => s.delete(item.seq));
          flushed += 1;
        } else if (res.status >= 500) {
          break;
        } else {
          // Drop malformed 4xx to avoid permanently blocking the queue
          await _tx("outbox", "readwrite", (s) => s.delete(item.seq));
        }
      } catch (_) {
        // Still offline or transient network error — stop and retry later
        break;
      }
    }
    return { flushed, remaining: await getOutboxCount() };
  }

  window.FolioOffline = {
    isPinned,
    listPinnedIds,
    getPinnedBook,
    listPinnedBooks,
    updatePinnedBookSnapshot,
    pinBook,
    unpinBook,
    enqueueMutation,
    getOutboxCount,
    flushOutbox,
  };
})();
