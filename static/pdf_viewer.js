/**
 * FolioPdfViewer — PDF.js lazy-rendered, virtualized continuous viewer with selectable textLayer,
 * uniform line-merged highlights, Android/touch selectionchange support, in-place highlight editing,
 * TOC navigation, and zoom/fit-width controls.
 */
(function () {
  if (typeof window.pdfjsLib !== "undefined") {
    window.pdfjsLib.GlobalWorkerOptions.workerSrc = "/vendor/pdf.worker.min.js";
  }

  const IS_COMPACT_DEVICE =
    (typeof navigator !== "undefined" &&
      ((navigator.maxTouchPoints > 0 && Math.min(screen.width || 9999, screen.height || 9999) <= 1280) ||
        (navigator.deviceMemory && navigator.deviceMemory <= 4))) ||
    false;
  const EVICT_RADIUS = IS_COMPACT_DEVICE ? 3 : 6;
  const MAX_CONCURRENT_RENDERS = IS_COMPACT_DEVICE ? 2 : 3;
  const MAX_CANVAS_PIXELS = IS_COMPACT_DEVICE ? 3_500_000 : 8_000_000;

  const pdfState = {
    bookId: "",
    doc: null,
    loadingTask: null,
    pageCount: 0,
    pageOffset: 0,
    pageLabels: null,
    scale: 1.25,
    fitWidth: true,
    currentPage: 1,
    renderedPages: new Set(),
    renderingPages: new Set(),
    renderQueue: new Set(),
    renderTasks: new Map(),
    renderGen: 0,
    observer: null,
    resizeObserver: null,
    callbacks: {},
    pendingHighlightPhrase: "",
    pendingHighlightPage: 0,
    baseViewportWidth: 612,
    baseViewportHeight: 792,
    pointerInPopover: false,
    timers: { scroll: null, wheel: null, sel: null, resize: null },
  };

  function getPrintedPageLabel(pdfPageNum) {
    const pno = Number(pdfPageNum) || 0;
    if (pno <= 0) return "";
    const off = Number(pdfState.pageOffset) || 0;
    if (off) {
      const printed = pno + off;
      return printed > 0 ? String(printed) : "";
    }
    if (Array.isArray(pdfState.pageLabels) && pno <= pdfState.pageLabels.length) {
      return String(pdfState.pageLabels[pno - 1] || "").trim();
    }
    return "";
  }

  function formatPrintedPageLabel(pdfPageNum) {
    const lbl = getPrintedPageLabel(pdfPageNum);
    if (lbl) {
      return lbl === String(pdfPageNum) ? `p. ${pdfPageNum}` : `p. ${lbl} (PDF ${pdfPageNum})`;
    }
    const hasCustom = Boolean(Number(pdfState.pageOffset) || (Array.isArray(pdfState.pageLabels) && pdfState.pageLabels.length));
    return hasCustom ? `PDF ${pdfPageNum}` : `p. ${pdfPageNum}`;
  }

  function _els() {
    return {
      container: document.getElementById("pdfViewerContainer"),
      scroll: document.getElementById("pdfPagesScroll"),
      wrap: document.getElementById("pdfPagesWrap"),
      pageInput: document.getElementById("pdfPageInput"),
      pageTotal: document.getElementById("pdfPageTotal"),
      zoomLabel: document.getElementById("pdfZoomLabel"),
      btnPrev: document.getElementById("btnPdfPrevPage"),
      btnNext: document.getElementById("btnPdfNextPage"),
      btnZoomOut: document.getElementById("btnPdfZoomOut"),
      btnZoomIn: document.getElementById("btnPdfZoomIn"),
      btnFitWidth: document.getElementById("btnPdfFitWidth"),
    };
  }

  function _computeFitScale(targetWidth = null) {
    const { scroll } = _els();
    if (!scroll) return 1.25;
    const avail = Math.max(280, scroll.clientWidth - 40);
    const refW = Math.max(200, targetWidth || pdfState.baseViewportWidth);
    const raw = avail / refW;
    return Math.max(0.55, Math.min(3.0, raw));
  }

  async function _measureMedianBodyViewport(doc) {
    const n = doc.numPages || 1;
    // Sample interior pages (skipping page 1 when n > 2 so oversized Project MUSE / JSTOR cover sheets don't skew Fit Width)
    const sampleIndices = n <= 2
      ? Array.from({ length: n }, (_, i) => i + 1)
      : Array.from(new Set([
          2,
          Math.min(n, 4),
          Math.min(n, Math.max(5, Math.floor(n * 0.25))),
          Math.min(n, Math.max(6, Math.floor(n * 0.5))),
          Math.min(n, Math.max(7, Math.floor(n * 0.75))),
        ]));
    const widths = [];
    const heights = [];
    for (const pno of sampleIndices) {
      try {
        const pg = await doc.getPage(pno);
        const vp = pg.getViewport({ scale: 1.0 });
        if (vp.width > 100 && vp.height > 100) {
          widths.push(vp.width);
          heights.push(vp.height);
        }
      } catch (_) {}
    }
    if (!widths.length) return { width: 612, height: 792 };
    widths.sort((a, b) => a - b);
    heights.sort((a, b) => a - b);
    const mid = Math.floor(widths.length / 2);
    return { width: widths[mid], height: heights[mid] };
  }

  async function fitCurrentPageWidth() {
    if (!pdfState.doc) return;
    let refWidth = pdfState.baseViewportWidth;
    try {
      const pno = pdfState.currentPage === 1 && pdfState.pageCount > 2 ? 2 : pdfState.currentPage;
      const pg = await pdfState.doc.getPage(pno);
      const vp = pg.getViewport({ scale: 1.0 });
      if (vp.width > 100) refWidth = vp.width;
    } catch (_) {}
    await setScale(_computeFitScale(refWidth), true);
  }

  function _updateToolbar() {
    const { pageInput, pageTotal, zoomLabel, btnPrev, btnNext } = _els();
    if (pageInput) {
      pageInput.value = String(pdfState.currentPage);
      pageInput.max = String(Math.max(1, pdfState.pageCount));
    }
    if (pageTotal) pageTotal.textContent = String(pdfState.pageCount || 1);
    if (zoomLabel) zoomLabel.textContent = `${Math.round(pdfState.scale * 100)}%`;
    if (btnPrev) btnPrev.disabled = pdfState.currentPage <= 1;
    if (btnNext) btnNext.disabled = pdfState.currentPage >= pdfState.pageCount;
    const btnOffset = document.getElementById("btnPdfPageOffset");
    if (btnOffset) {
      const lbl = getPrintedPageLabel(pdfState.currentPage);
      btnOffset.textContent = lbl && lbl !== String(pdfState.currentPage) ? `№ p. ${lbl}` : "№ Printed Page";
    }
  }

  function _cancelAllRenderTasks() {
    pdfState.renderQueue.clear();
    for (const task of pdfState.renderTasks.values()) {
      try {
        task.cancel();
      } catch (_) {}
    }
    pdfState.renderTasks.clear();
    pdfState.renderingPages.clear();
  }

  function _teardownObserver() {
    if (pdfState.observer) {
      pdfState.observer.disconnect();
      pdfState.observer = null;
    }
  }

  function _evictPageSlot(pno) {
    const { wrap } = _els();
    pdfState.renderQueue.delete(pno);
    const task = pdfState.renderTasks.get(pno);
    if (task) {
      try {
        task.cancel();
      } catch (_) {}
      pdfState.renderTasks.delete(pno);
    }
    pdfState.renderingPages.delete(pno);
    pdfState.renderedPages.delete(pno);
    const slot = wrap?.querySelector(`.pdf-page-slot[data-page-number="${pno}"]`);
    if (!slot) return;
    // Free GPU canvas backing store explicitly before detaching (critical on Android tablets)
    const canvas = slot.querySelector("canvas");
    if (canvas) {
      canvas.width = 0;
      canvas.height = 0;
    }
    slot.innerHTML = `<div class="pdf-page-badge">${formatPrintedPageLabel(pno)}</div>`;
  }

  function _evictFarPages(anchorPage, radius = EVICT_RADIUS) {
    const toEvict = new Set();
    for (const pno of pdfState.renderedPages) {
      if (Math.abs(pno - anchorPage) > radius) toEvict.add(pno);
    }
    for (const pno of pdfState.renderingPages) {
      if (Math.abs(pno - anchorPage) > radius) toEvict.add(pno);
    }
    for (const pno of pdfState.renderQueue) {
      if (Math.abs(pno - anchorPage) > radius) pdfState.renderQueue.delete(pno);
    }
    for (const pno of toEvict) {
      _evictPageSlot(pno);
    }
  }

  function destroy() {
    pdfState.renderGen += 1;
    Object.keys(pdfState.timers).forEach((k) => {
      if (pdfState.timers[k]) {
        clearTimeout(pdfState.timers[k]);
        pdfState.timers[k] = null;
      }
    });
    _teardownObserver();
    _cancelAllRenderTasks();
    if (pdfState.loadingTask) {
      try {
        pdfState.loadingTask.destroy();
      } catch (_) {}
      pdfState.loadingTask = null;
    }
    const { wrap } = _els();
    if (wrap) {
      wrap.querySelectorAll("canvas").forEach((c) => {
        c.width = 0;
        c.height = 0;
      });
      wrap.innerHTML = "";
    }
    if (pdfState.doc) {
      try {
        pdfState.doc.destroy();
      } catch (_) {}
    }
    pdfState.doc = null;
    pdfState.bookId = "";
    pdfState.pageCount = 0;
    pdfState.pageOffset = 0;
    pdfState.pageLabels = null;
    pdfState.currentPage = 1;
    pdfState.pendingHighlightPhrase = "";
    pdfState.pendingHighlightPage = 0;
    pdfState.renderedPages.clear();
    pdfState.renderingPages.clear();
  }

  function _buildPlaceholders() {
    const { wrap, scroll } = _els();
    if (!wrap || !pdfState.doc) return;
    pdfState.renderGen += 1;
    _teardownObserver();
    _cancelAllRenderTasks();
    pdfState.renderedPages.clear();

    const estW = Math.round(pdfState.baseViewportWidth * pdfState.scale);
    const estH = Math.round(pdfState.baseViewportHeight * pdfState.scale);

    const frag = document.createDocumentFragment();
    for (let p = 1; p <= pdfState.pageCount; p++) {
      const slot = document.createElement("div");
      slot.className = "pdf-page-slot";
      slot.dataset.pageNumber = String(p);
      slot.style.width = `${estW}px`;
      slot.style.minHeight = `${estH}px`;
      slot.innerHTML = `<div class="pdf-page-badge">${formatPrintedPageLabel(p)}</div>`;
      frag.appendChild(slot);
    }
    wrap.innerHTML = "";
    wrap.appendChild(frag);

    pdfState.observer = new IntersectionObserver(
      (entries) => {
        for (const entry of entries) {
          if (entry.isIntersecting) {
            const pno = parseInt(entry.target.dataset.pageNumber, 10);
            if (pno) _enqueueRenderPage(pno);
          }
        }
      },
      { root: scroll, rootMargin: IS_COMPACT_DEVICE ? "350px 0px" : "600px 0px" }
    );

    wrap.querySelectorAll(".pdf-page-slot").forEach((slot) => pdfState.observer.observe(slot));
  }

  function _enqueueRenderPage(pageNum) {
    if (!pdfState.doc || pdfState.renderedPages.has(pageNum) || pdfState.renderingPages.has(pageNum)) {
      return;
    }
    pdfState.renderQueue.add(pageNum);
    _drainRenderQueue();
  }

  function _drainRenderQueue() {
    if (!pdfState.doc) return;
    while (pdfState.renderingPages.size < MAX_CONCURRENT_RENDERS && pdfState.renderQueue.size > 0) {
      // Pick the queued page closest to currentPage
      let bestPage = null;
      let bestDist = Infinity;
      for (const pno of pdfState.renderQueue) {
        const d = Math.abs(pno - pdfState.currentPage);
        if (d < bestDist) {
          bestDist = d;
          bestPage = pno;
        }
      }
      if (bestPage === null) break;
      pdfState.renderQueue.delete(bestPage);
      if (bestDist > EVICT_RADIUS) continue;
      _renderPage(bestPage);
    }
  }

  async function _renderPage(pageNum) {
    if (!pdfState.doc || pdfState.renderedPages.has(pageNum) || pdfState.renderingPages.has(pageNum)) {
      return;
    }
    const { wrap } = _els();
    const slot = wrap?.querySelector(`.pdf-page-slot[data-page-number="${pageNum}"]`);
    if (!slot) return;

    const myGen = pdfState.renderGen;
    pdfState.renderingPages.add(pageNum);
    let canvas = null;
    let completed = false;
    try {
      const page = await pdfState.doc.getPage(pageNum);
      if (myGen !== pdfState.renderGen || !pdfState.doc) return;

      const viewport = page.getViewport({ scale: pdfState.scale });
      // Cap DPR and total pixel area so mobile/tablet GPU RAM never exhausts
      let dpr = Math.min(window.devicePixelRatio || 1, IS_COMPACT_DEVICE ? 1.5 : 2);
      const rawPixels = Math.max(1, viewport.width * viewport.height);
      if (rawPixels * dpr * dpr > MAX_CANVAS_PIXELS) {
        dpr = Math.max(0.75, Math.sqrt(MAX_CANVAS_PIXELS / rawPixels));
      }

      slot.style.width = `${Math.round(viewport.width)}px`;
      slot.style.height = `${Math.round(viewport.height)}px`;
      slot.style.minHeight = `${Math.round(viewport.height)}px`;
      slot.style.setProperty("--scale-factor", String(pdfState.scale));
      slot.innerHTML = "";

      canvas = document.createElement("canvas");
      canvas.className = "pdf-page-canvas";
      canvas.width = Math.max(1, Math.floor(viewport.width * dpr));
      canvas.height = Math.max(1, Math.floor(viewport.height * dpr));
      canvas.style.width = `${viewport.width}px`;
      canvas.style.height = `${viewport.height}px`;
      slot.appendChild(canvas);

      const ctx = canvas.getContext("2d", { alpha: false });
      if (!ctx) throw new Error("Canvas 2D context unavailable");
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      const renderTask = page.render({ canvasContext: ctx, viewport });
      pdfState.renderTasks.set(pageNum, renderTask);
      await renderTask.promise;
      pdfState.renderTasks.delete(pageNum);
      if (myGen !== pdfState.renderGen || !pdfState.doc) return;

      const hlLayerDiv = document.createElement("div");
      hlLayerDiv.className = "pdf-highlight-layer";
      hlLayerDiv.style.width = `${viewport.width}px`;
      hlLayerDiv.style.height = `${viewport.height}px`;
      slot.appendChild(hlLayerDiv);

      const textLayerDiv = document.createElement("div");
      textLayerDiv.className = "textLayer";
      textLayerDiv.style.width = `${viewport.width}px`;
      textLayerDiv.style.height = `${viewport.height}px`;
      slot.appendChild(textLayerDiv);

      const textContent = await page.getTextContent();
      if (myGen !== pdfState.renderGen || !pdfState.doc) return;

      if (window.pdfjsLib && typeof window.pdfjsLib.renderTextLayer === "function") {
        await window.pdfjsLib.renderTextLayer({
          textContentSource: textContent,
          container: textLayerDiv,
          viewport,
          textDivs: [],
        }).promise;
      }
      if (myGen !== pdfState.renderGen || !pdfState.doc) return;

      const endOfContent = document.createElement("div");
      endOfContent.className = "endOfContent";
      textLayerDiv.appendChild(endOfContent);

      const badge = document.createElement("div");
      badge.className = "pdf-page-badge";
      badge.textContent = formatPrintedPageLabel(pageNum);
      slot.appendChild(badge);

      completed = true;
      pdfState.renderedPages.add(pageNum);
      _applyHighlightsToPage(pageNum, slot, textLayerDiv, hlLayerDiv);

      if (pdfState.pendingHighlightPhrase && (!pdfState.pendingHighlightPage || pdfState.pendingHighlightPage === pageNum)) {
        const phrase = pdfState.pendingHighlightPhrase;
        if (_pulsePhraseOnPage(slot, textLayerDiv, hlLayerDiv, phrase)) {
          pdfState.pendingHighlightPhrase = "";
          pdfState.pendingHighlightPage = 0;
        }
      }

      _evictFarPages(pdfState.currentPage);
      try {
        page.cleanup();
      } catch (_) {}
    } catch (err) {
      if (err && err.name !== "RenderingCancelledException") {
        console.warn(`PDF page ${pageNum} render error:`, err);
      }
    } finally {
      if (!completed && canvas) {
        canvas.width = 0;
        canvas.height = 0;
      }
      pdfState.renderTasks.delete(pageNum);
      pdfState.renderingPages.delete(pageNum);
      _drainRenderQueue();
    }
  }

  function _buildCompactTextIndex(rootEl) {
    // Maps every non-whitespace character in textLayer text nodes to (node, offset)
    // so PDF kerning spaces (e.g. "anx i eties") never break character-exact matching.
    const chars = [];
    const nodes = [];
    const offsets = [];
    const walker = document.createTreeWalker(rootEl, NodeFilter.SHOW_TEXT, null);
    let node;
    while ((node = walker.nextNode())) {
      const val = node.nodeValue || "";
      for (let i = 0; i < val.length; i++) {
        const ch = val[i];
        if (!/\s/.test(ch)) {
          chars.push(ch.toLowerCase());
          nodes.push(node);
          offsets.push(i);
        }
      }
    }
    return { compact: chars.join(""), nodes, offsets };
  }

  function _findNthOccurrence(haystack, needle, occurrenceIndex = 0) {
    if (!needle) return -1;
    let idx = -1;
    let from = 0;
    const targetN = Math.max(0, Number(occurrenceIndex) || 0);
    for (let n = 0; n <= targetN; n++) {
      const found = haystack.indexOf(needle, from);
      if (found === -1) return idx;
      idx = found;
      from = found + 1;
    }
    return idx;
  }

  function _collectRectsForCompactRange(index, startIdx, endCharIdx, slotRect) {
    // Group index entries by contiguous text node in O(matchLen) — no redundant DOM TreeWalker!
    const rawRects = [];
    let curNode = null;
    let curStart = 0;
    let curEnd = 0;

    const flushNode = () => {
      if (!curNode || curStart >= curEnd) return;
      const len = (curNode.nodeValue || "").length;
      const s = Math.max(0, Math.min(len, curStart));
      const e = Math.max(s, Math.min(len, curEnd));
      if (s < e) {
        const sub = document.createRange();
        sub.setStart(curNode, s);
        sub.setEnd(curNode, e);
        for (const r of sub.getClientRects()) {
          if (r.width >= 1 && r.height >= 1) {
            rawRects.push({
              left: r.left - slotRect.left,
              top: r.top - slotRect.top,
              right: r.right - slotRect.left,
              bottom: r.bottom - slotRect.top,
              height: r.height,
            });
          }
        }
      }
    };

    for (let k = startIdx; k <= endCharIdx; k++) {
      const n = index.nodes[k];
      const off = index.offsets[k];
      if (n !== curNode) {
        flushNode();
        curNode = n;
        curStart = off;
        curEnd = off + 1;
      } else {
        curEnd = off + 1;
      }
    }
    flushNode();
    return _coalesceLineRects(rawRects);
  }

  function _coalesceLineRects(rawRects) {
    // Merge adjacent/overlapping micro-rects on the same visual line into clean single-line highlight bars
    // so per-span height jitter and word-boundary seams disappear completely.
    if (rawRects.length <= 1) {
      return rawRects.map((r) => ({
        left: r.left,
        top: r.top,
        width: r.right - r.left,
        height: r.bottom - r.top,
      }));
    }

    const sorted = [...rawRects].sort((a, b) => {
      const ay = (a.top + a.bottom) / 2;
      const by = (b.top + b.bottom) / 2;
      const tol = Math.min(a.height, b.height) * 0.45;
      if (Math.abs(ay - by) > tol) return ay - by;
      return a.left - b.left;
    });

    const lines = [];
    for (const r of sorted) {
      const rMidY = (r.top + r.bottom) / 2;
      let merged = false;
      for (let i = lines.length - 1; i >= 0; i--) {
        const ln = lines[i];
        const lnMidY = (ln.top + ln.bottom) / 2;
        const maxH = Math.max(ln.bottom - ln.top, r.height);
        const sameLine = Math.abs(rMidY - lnMidY) <= maxH * 0.5;
        // Merge if overlapping or separated by a normal inter-word space (up to ~1.1x line height)
        const horizGap = r.left - ln.right;
        const horizOverlap = r.right >= ln.left - 2 && horizGap <= Math.max(10, maxH * 1.15);
        if (sameLine && horizOverlap) {
          ln.left = Math.min(ln.left, r.left);
          ln.right = Math.max(ln.right, r.right);
          ln.top = Math.min(ln.top, r.top);
          ln.bottom = Math.max(ln.bottom, r.bottom);
          merged = true;
          break;
        }
      }
      if (!merged) {
        lines.push({ left: r.left, top: r.top, right: r.right, bottom: r.bottom });
      }
    }

    return lines.map((ln) => ({
      left: ln.left,
      top: ln.top,
      width: Math.max(1, ln.right - ln.left),
      height: Math.max(1, ln.bottom - ln.top),
    }));
  }

  function _pulsePhraseOnPage(slot, textLayerDiv, hlLayerDiv, phrase) {
    const needle = (phrase || "").replace(/\s+/g, "").toLowerCase().slice(0, 80);
    if (needle.length < 2) return false;
    const index = _buildCompactTextIndex(textLayerDiv);
    const startIdx = index.compact.indexOf(needle);
    if (startIdx === -1) return false;
    const slotRect = slot.getBoundingClientRect();
    if (!slotRect.width || !slotRect.height) return false;
    const endCharIdx = Math.min(index.compact.length - 1, startIdx + needle.length - 1);
    const rects = _collectRectsForCompactRange(index, startIdx, endCharIdx, slotRect);
    if (!rects.length) return false;
    for (const r of rects) {
      const box = document.createElement("div");
      box.className = "pdf-hl-pulse";
      box.style.left = `${r.left - 2}px`;
      box.style.top = `${r.top - 2}px`;
      box.style.width = `${r.width + 4}px`;
      box.style.height = `${r.height + 4}px`;
      hlLayerDiv.appendChild(box);
      setTimeout(() => box.remove(), 2700);
    }
    const { scroll } = _els();
    if (scroll) {
      const targetTop = slot.offsetTop + rects[0].top - scroll.clientHeight * 0.35;
      scroll.scrollTo({ top: Math.max(0, targetTop), behavior: "smooth" });
    }
    return true;
  }

  function _annotationMatchesPage(ann, pageNum) {
    const explicit = Number(ann.pdf_page || 0);
    if (explicit > 0) return explicit === pageNum;
    const pn = (ann.page_number || "").trim().toLowerCase();
    return pn === `p. ${pageNum}` || pn === `p.${pageNum}` || pn === String(pageNum);
  }

  function _applyHighlightsToPage(pageNum, slot, textLayerDiv, hlLayerDiv) {
    if (!slot || !textLayerDiv || !hlLayerDiv) return;
    hlLayerDiv.innerHTML = "";

    const getAnnotations = pdfState.callbacks.getAnnotations;
    const anns = typeof getAnnotations === "function" ? getAnnotations() : [];
    const pageAnns = anns.filter((a) => _annotationMatchesPage(a, pageNum));
    if (!pageAnns.length) return;

    const index = _buildCompactTextIndex(textLayerDiv);
    if (!index.compact.length) return;

    const slotRect = slot.getBoundingClientRect();
    if (!slotRect.width || !slotRect.height) return;

    const colorGroups = new Map();
    const getColorGroup = (color) => {
      let group = colorGroups.get(color);
      if (!group) {
        group = document.createElement("div");
        group.className = `pdf-hl-group hl-${color}`;
        hlLayerDiv.appendChild(group);
        colorGroups.set(color, group);
      }
      return group;
    };

    for (const ann of pageAnns) {
      const needle = (ann.selected_text || "").replace(/\s+/g, "").toLowerCase();
      if (needle.length < 2) continue;

      let startIdx = _findNthOccurrence(index.compact, needle, ann.occurrence_index || 0);
      let matchLen = needle.length;
      if (startIdx === -1 && needle.length > 32) {
        const head = needle.slice(0, 28);
        const tail = needle.slice(-24);
        const hIdx = _findNthOccurrence(index.compact, head, ann.occurrence_index || 0);
        if (hIdx !== -1) {
          startIdx = hIdx;
          const tIdx = index.compact.indexOf(tail, hIdx + head.length);
          matchLen = tIdx !== -1 && tIdx - hIdx < needle.length * 1.4
            ? (tIdx + tail.length) - hIdx
            : Math.min(needle.length, index.compact.length - hIdx);
        }
      }
      if (startIdx === -1) continue;

      const endCharIdx = Math.min(index.compact.length - 1, startIdx + matchLen - 1);
      try {
        const rects = _collectRectsForCompactRange(index, startIdx, endCharIdx, slotRect);
        const color = (ann.color || "yellow").toLowerCase();
        const group = getColorGroup(color);
        for (const r of rects) {
          const box = document.createElement("div");
          box.className = `pdf-hl-rect hl-${color}`;
          box.dataset.annId = ann.id;
          box.style.left = `${r.left}px`;
          box.style.top = `${r.top}px`;
          box.style.width = `${r.width}px`;
          box.style.height = `${r.height}px`;
          group.appendChild(box);
        }
      } catch (err) {
        console.warn("PDF highlight range error:", err);
      }
    }
  }

  function refreshHighlights() {
    const { wrap } = _els();
    if (!wrap) return;
    for (const pno of pdfState.renderedPages) {
      const slot = wrap.querySelector(`.pdf-page-slot[data-page-number="${pno}"]`);
      const tl = slot?.querySelector(".textLayer");
      const hl = slot?.querySelector(".pdf-highlight-layer");
      if (slot && tl && hl) _applyHighlightsToPage(pno, slot, tl, hl);
    }
  }

  function _computeSelectionOccurrenceIndex(slot, sel, compactNeedle) {
    try {
      const tl = slot.querySelector(".textLayer");
      if (!tl || !sel || !sel.rangeCount || compactNeedle.length < 2) return 0;
      const range = sel.getRangeAt(0);
      const pre = document.createRange();
      pre.selectNodeContents(tl);
      pre.setEnd(range.startContainer, range.startOffset);
      const beforeCompact = pre.toString().replace(/\s+/g, "").toLowerCase();
      let count = 0;
      let pos = 0;
      while ((pos = beforeCompact.indexOf(compactNeedle, pos)) !== -1) {
        count += 1;
        pos += 1;
      }
      return count;
    } catch (_) {
      return 0;
    }
  }

  function _evaluatePdfSelection(allowClear = true) {
    const { container } = _els();
    if (!pdfState.doc || !container || container.classList.contains("hidden")) return;
    if (pdfState.pointerInPopover) return;

    const sel = window.getSelection();
    if (!sel || sel.isCollapsed) {
      if (allowClear && typeof pdfState.callbacks.onTextClear === "function") {
        pdfState.callbacks.onTextClear();
      }
      return;
    }

    const text = sel.toString().trim();
    if (text.length < 2) return;

    const anchorNode = sel.anchorNode;
    const focusNode = sel.focusNode;
    const anchorEl = anchorNode?.nodeType === 3 ? anchorNode.parentElement : anchorNode;
    const focusEl = focusNode?.nodeType === 3 ? focusNode.parentElement : focusNode;
    const slot = anchorEl?.closest?.(".pdf-page-slot") || focusEl?.closest?.(".pdf-page-slot");
    if (!slot) return;

    const pageNum = parseInt(slot.dataset.pageNumber, 10) || pdfState.currentPage;
    const compactNeedle = text.replace(/\s+/g, "").toLowerCase();
    const occurrenceIndex = _computeSelectionOccurrenceIndex(slot, sel, compactNeedle);
    if (typeof pdfState.callbacks.onTextSelect === "function") {
      pdfState.callbacks.onTextSelect({
        text,
        pageNumber: `p. ${pageNum}`,
        pageNum,
        occurrenceIndex,
      });
    }
  }

  function _detectCurrentPageFromScroll() {
    const { scroll, wrap } = _els();
    if (!scroll || !wrap || !pdfState.pageCount) return 1;
    const scrollMid = scroll.scrollTop + scroll.clientHeight * 0.25;
    const slots = wrap.querySelectorAll(".pdf-page-slot");
    let best = 1;
    for (const slot of slots) {
      if (slot.offsetTop <= scrollMid) {
        best = parseInt(slot.dataset.pageNumber, 10) || best;
      } else {
        break;
      }
    }
    return best;
  }

  function getScrollPercent() {
    const { scroll } = _els();
    if (!scroll) return 0;
    const maxScroll = scroll.scrollHeight - scroll.clientHeight;
    if (maxScroll <= 0) return 0;
    return Math.max(0, Math.min(1, scroll.scrollTop / maxScroll));
  }

  function getVisibleExcerpt() {
    const { wrap } = _els();
    if (!wrap) return "";
    const slot = wrap.querySelector(`.pdf-page-slot[data-page-number="${pdfState.currentPage}"]`);
    const tl = slot?.querySelector(".textLayer");
    if (!tl) return "";
    return (tl.textContent || "").replace(/\s+/g, " ").trim().slice(0, 180);
  }

  function scrollBy(deltaY) {
    const { scroll } = _els();
    if (!scroll) return;
    scroll.scrollBy({ top: deltaY, behavior: "smooth" });
  }

  function scrollToPage(pageNum, opts = {}) {
    const { scroll, wrap } = _els();
    if (!scroll || !wrap || !pdfState.pageCount) return;
    const clamped = Math.max(1, Math.min(pdfState.pageCount, parseInt(pageNum, 10) || 1));
    const slot = wrap.querySelector(`.pdf-page-slot[data-page-number="${clamped}"]`);
    if (slot) {
      scroll.scrollTo({
        top: Math.max(0, slot.offsetTop - 12),
        behavior: opts.instant ? "auto" : "smooth",
      });
      pdfState.currentPage = clamped;
      _updateToolbar();
      _evictFarPages(clamped);
      _enqueueRenderPage(clamped);
      if (clamped + 1 <= pdfState.pageCount) _enqueueRenderPage(clamped + 1);
      if (typeof pdfState.callbacks.onPageChange === "function") {
        pdfState.callbacks.onPageChange(clamped, pdfState.pageCount);
      }
    }
  }

  function scrollToPageAndHighlight(pageNum, phrase = "") {
    const clamped = Math.max(1, Math.min(pdfState.pageCount || 1, parseInt(pageNum, 10) || pdfState.currentPage));
    const cleanPhrase = (phrase || "").trim();
    if (cleanPhrase) {
      pdfState.pendingHighlightPhrase = cleanPhrase;
      pdfState.pendingHighlightPage = clamped;
    }
    scrollToPage(clamped);
    if (cleanPhrase && pdfState.renderedPages.has(clamped)) {
      const { wrap } = _els();
      const slot = wrap?.querySelector(`.pdf-page-slot[data-page-number="${clamped}"]`);
      const tl = slot?.querySelector(".textLayer");
      const hl = slot?.querySelector(".pdf-highlight-layer");
      if (slot && tl && hl && _pulsePhraseOnPage(slot, tl, hl, cleanPhrase)) {
        pdfState.pendingHighlightPhrase = "";
        pdfState.pendingHighlightPage = 0;
      }
    }
  }

  async function setScale(newScale, isFitWidth = false) {
    const curPage = pdfState.currentPage;
    pdfState.fitWidth = isFitWidth;
    pdfState.scale = Math.max(0.5, Math.min(3.5, newScale));
    _updateToolbar();
    _buildPlaceholders();
    scrollToPage(curPage, { instant: true });
  }

  async function open(bookId, opts = {}, callbacks = {}) {
    destroy();
    const openGen = pdfState.renderGen;
    pdfState.bookId = bookId;
    pdfState.pageOffset = Number(opts.pageOffset) || 0;
    pdfState.pageLabels = Array.isArray(opts.pageLabels) && opts.pageLabels.length ? opts.pageLabels : null;
    pdfState.callbacks = callbacks || {};

    if (typeof window.pdfjsLib === "undefined") {
      throw new Error("PDF.js failed to load. Check your network connection.");
    }

    const url = `/pdf/${encodeURIComponent(bookId)}/book.pdf`;
    const loadingTask = window.pdfjsLib.getDocument({ url, withCredentials: true });
    pdfState.loadingTask = loadingTask;
    const doc = await loadingTask.promise;
    if (openGen !== pdfState.renderGen) {
      try {
        doc.destroy();
      } catch (_) {}
      return;
    }
    pdfState.loadingTask = null;
    pdfState.doc = doc;
    pdfState.pageCount = doc.numPages || 1;

    const bodyVp = await _measureMedianBodyViewport(doc);
    if (openGen !== pdfState.renderGen || pdfState.doc !== doc) {
      return;
    }
    pdfState.baseViewportWidth = bodyVp.width || 612;
    pdfState.baseViewportHeight = bodyVp.height || 792;
    pdfState.scale = _computeFitScale(pdfState.baseViewportWidth);
    pdfState.fitWidth = true;

    const startPage = Math.max(1, Math.min(pdfState.pageCount, opts.startPage || 1));
    if (opts.highlightPhrase) {
      pdfState.pendingHighlightPhrase = opts.highlightPhrase;
      pdfState.pendingHighlightPage = startPage;
    }
    pdfState.currentPage = startPage;
    _updateToolbar();
    _buildPlaceholders();
    scrollToPage(startPage, { instant: true });
  }

  function setPageOffset(offset) {
    pdfState.pageOffset = Number(offset) || 0;
    const { wrap } = _els();
    if (wrap) {
      wrap.querySelectorAll(".pdf-page-slot").forEach((slot) => {
        const pno = parseInt(slot.dataset.pageNumber, 10) || 0;
        const badge = slot.querySelector(".pdf-page-badge");
        if (badge && pno > 0) badge.textContent = formatPrintedPageLabel(pno);
      });
    }
    _updateToolbar();
    if (typeof pdfState.callbacks.onPageChange === "function" && pdfState.pageCount > 0) {
      pdfState.callbacks.onPageChange(pdfState.currentPage, pdfState.pageCount);
    }
  }

  function _bindControlsOnce() {
    const { scroll, pageInput, btnPrev, btnNext, btnZoomOut, btnZoomIn, btnFitWidth, wrap } = _els();
    if (!scroll || scroll.dataset.pdfBound) return;
    scroll.dataset.pdfBound = "1";

    scroll.addEventListener("scroll", () => {
      if (pdfState.timers.scroll) clearTimeout(pdfState.timers.scroll);
      pdfState.timers.scroll = setTimeout(() => {
        const pno = _detectCurrentPageFromScroll();
        if (pno !== pdfState.currentPage) {
          pdfState.currentPage = pno;
          _updateToolbar();
          _evictFarPages(pno);
          if (typeof pdfState.callbacks.onPageChange === "function") {
            pdfState.callbacks.onPageChange(pno, pdfState.pageCount);
          }
        }
        if (typeof pdfState.callbacks.onScrollSave === "function") {
          pdfState.callbacks.onScrollSave(pdfState.currentPage, getScrollPercent());
        }
      }, 180);
    }, { passive: true });

    btnPrev?.addEventListener("click", () => scrollToPage(pdfState.currentPage - 1));
    btnNext?.addEventListener("click", () => scrollToPage(pdfState.currentPage + 1));
    pageInput?.addEventListener("change", () => {
      const val = parseInt(pageInput.value, 10);
      if (!isNaN(val)) scrollToPage(val);
    });
    pageInput?.addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        const val = parseInt(pageInput.value, 10);
        if (!isNaN(val)) scrollToPage(val);
      }
    });

    btnZoomOut?.addEventListener("click", () => setScale(pdfState.scale - 0.15, false));
    btnZoomIn?.addEventListener("click", () => setScale(pdfState.scale + 0.15, false));
    btnFitWidth?.addEventListener("click", () => fitCurrentPageWidth());

    // Keyboard & keypad zoom shortcuts (+ / = / NumpadAdd, - / NumpadSubtract, 0 / Numpad0)
    document.addEventListener("keydown", (e) => {
      const { container } = _els();
      if (!pdfState.doc || !container || container.classList.contains("hidden")) return;
      if (document.querySelector(".modal-backdrop:not(.hidden)")) return;
      const t = e.target;
      if (t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.tagName === "SELECT" || t.isContentEditable)) {
        return;
      }
      if (e.key === "+" || e.key === "=" || e.code === "NumpadAdd") {
        e.preventDefault();
        setScale(pdfState.scale + 0.15, false);
      } else if (e.key === "-" || e.key === "_" || e.code === "NumpadSubtract") {
        e.preventDefault();
        setScale(pdfState.scale - 0.15, false);
      } else if (e.key === "0" || e.code === "Numpad0") {
        e.preventDefault();
        fitCurrentPageWidth();
      }
    });

    // Trackpad pinch-zoom / Ctrl+wheel inside PDF viewer
    let pendingWheelScale = null;
    scroll.addEventListener(
      "wheel",
      (e) => {
        if (!pdfState.doc || !(e.ctrlKey || e.metaKey)) return;
        e.preventDefault();
        const delta = e.deltaY < 0 ? 0.12 : -0.12;
        pendingWheelScale = Math.max(0.5, Math.min(3.5, (pendingWheelScale ?? pdfState.scale) + delta));
        if (pdfState.timers.wheel) clearTimeout(pdfState.timers.wheel);
        pdfState.timers.wheel = setTimeout(() => {
          const target = pendingWheelScale;
          pendingWheelScale = null;
          if (target !== null) setScale(target, false);
        }, 90);
      },
      { passive: false }
    );

    // Track pointer interaction with #selectionPopover so touch taps don't clear selection early
    const popoverEl = document.getElementById("selectionPopover");
    if (popoverEl) {
      popoverEl.addEventListener("pointerdown", () => {
        pdfState.pointerInPopover = true;
        setTimeout(() => {
          pdfState.pointerInPopover = false;
        }, 400);
      });
    }

    // Prevent erratic cross-line selection snapping using PDF.js's endOfContent guard (works for mouse + touch + pen)
    wrap?.addEventListener("pointerdown", (e) => {
      wrap.querySelectorAll(".textLayer .endOfContent.active").forEach((el) => el.classList.remove("active"));
      const tl = e.target?.closest?.(".textLayer");
      const eoc = tl?.querySelector(".endOfContent");
      if (eoc) eoc.classList.add("active");
    });

    // Desktop mouseup -> immediate selection popover
    document.addEventListener("mouseup", (e) => {
      wrap?.querySelectorAll(".textLayer .endOfContent.active").forEach((el) => el.classList.remove("active"));
      if (e.target?.closest?.("#selectionPopover")) return;
      const inScroll = Boolean(e.target?.closest?.("#pdfPagesScroll"));
      setTimeout(() => _evaluatePdfSelection(inScroll), 20);
    });

    // Android tablet / touch selection handles -> Chrome fires selectionchange (NOT mouseup!)
    document.addEventListener("selectionchange", () => {
      const { container } = _els();
      if (!pdfState.doc || !container || container.classList.contains("hidden")) return;
      if (pdfState.timers.sel) clearTimeout(pdfState.timers.sel);
      pdfState.timers.sel = setTimeout(() => {
        wrap?.querySelectorAll(".textLayer .endOfContent.active").forEach((el) => el.classList.remove("active"));
        _evaluatePdfSelection(true);
      }, 200);
    });

    // In-place click/tap hit-test on rendered PDF highlights -> open highlight mini-toolbar
    wrap?.addEventListener("click", (e) => {
      const sel = window.getSelection();
      if (sel && !sel.isCollapsed && sel.toString().trim().length >= 2) return;
      const slot = e.target?.closest?.(".pdf-page-slot");
      if (!slot) return;
      const boxes = slot.querySelectorAll(".pdf-hl-rect[data-ann-id]");
      for (const box of boxes) {
        const r = box.getBoundingClientRect();
        if (e.clientX >= r.left - 2 && e.clientX <= r.right + 2 && e.clientY >= r.top - 2 && e.clientY <= r.bottom + 2) {
          const annId = box.dataset.annId;
          if (annId && typeof pdfState.callbacks.onHighlightClick === "function") {
            e.stopPropagation();
            pdfState.callbacks.onHighlightClick(annId, r);
          }
          return;
        }
      }
    });

    // Re-fit width smoothly when window resizes OR when left/right sidebars toggle
    const handleContainerResize = () => {
      if (!pdfState.doc || !pdfState.fitWidth) return;
      const { container } = _els();
      if (!container || container.classList.contains("hidden")) return;
      if (pdfState.timers.resize) clearTimeout(pdfState.timers.resize);
      pdfState.timers.resize = setTimeout(() => {
        const nextScale = _computeFitScale();
        if (Math.abs(nextScale - pdfState.scale) > 0.08) {
          setScale(nextScale, true);
        }
      }, 150);
    };

    window.addEventListener("resize", handleContainerResize);
    if (typeof ResizeObserver !== "undefined") {
      pdfState.resizeObserver = new ResizeObserver(handleContainerResize);
      pdfState.resizeObserver.observe(scroll);
    }

    // Reclaim GPU canvas memory when backgrounded; re-render current page & highlights on resume
    document.addEventListener("visibilitychange", () => {
      if (!pdfState.doc) return;
      if (document.hidden) {
        _evictFarPages(pdfState.currentPage, 1);
      } else {
        const cur = pdfState.currentPage;
        _enqueueRenderPage(cur);
        if (cur + 1 <= pdfState.pageCount) _enqueueRenderPage(cur + 1);
        refreshHighlights();
      }
    });
  }

  document.addEventListener("DOMContentLoaded", _bindControlsOnce);

  window.FolioPdfViewer = {
    open,
    destroy,
    scrollToPage,
    scrollToPageAndHighlight,
    scrollBy,
    refreshHighlights,
    setPageOffset,
    getPageOffset: () => pdfState.pageOffset,
    getPrintedPageLabel,
    getCurrentPage: () => pdfState.currentPage,
    getPageCount: () => pdfState.pageCount,
    getScrollPercent,
    getVisibleExcerpt,
  };
})();
