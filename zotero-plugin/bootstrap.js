/* global Zotero, Services */

const FOLIO_PREF_URL = "extensions.folio-bridge.url";
const DEFAULT_FOLIO_URL = "https://folio-reader-production-8032de0b.up.railway.app";
const FOLIO_MENU_ITEM_ID = "folio-open-item-menuitem";
const FOLIO_TOOLS_ITEM_ID = "folio-set-url-menuitem";

var addedElementIDs = [];

function getFolioBaseUrl() {
  try {
    const val = Zotero.Prefs.get(FOLIO_PREF_URL, true);
    if (val && typeof val === "string" && val.trim()) {
      return val.trim().replace(/\/+$/, "");
    }
  } catch (e) {
    // ignore
  }
  return DEFAULT_FOLIO_URL;
}

function promptForFolioUrl(win) {
  const current = getFolioBaseUrl() || DEFAULT_FOLIO_URL;
  const input = { value: current };
  const ok = Services.prompt.prompt(
    win,
    "Folio URL",
    "Enter your Folio URL (for example, your Railway URL like https://folio-xxx.up.railway.app or http://127.0.0.1:8765):",
    input,
    null,
    {}
  );
  if (!ok) return "";
  const cleaned = (input.value || "").trim().replace(/\/+$/, "");
  if (cleaned) {
    Zotero.Prefs.set(FOLIO_PREF_URL, cleaned, true);
  }
  return cleaned;
}

function openSelectedInFolio(win) {
  const zp = win.ZoteroPane;
  if (!zp) return;
  const items = zp.getSelectedItems();
  if (!items || !items.length) return;

  let baseUrl = getFolioBaseUrl();
  if (!baseUrl) {
    baseUrl = promptForFolioUrl(win);
    if (!baseUrl) return;
  }

  const item = items[0];
  const targetUrl = `${baseUrl}/?zotero_key=${encodeURIComponent(item.key)}`;
  Zotero.launchURL(targetUrl);
}

function registerLocalEndpoints() {
  if (!Zotero.Server || !Zotero.Server.Endpoints) return;

  Zotero.Server.Endpoints["/folio/ping"] = function () {};
  Zotero.Server.Endpoints["/folio/ping"].prototype = {
    supportedMethods: ["GET"],
    init: async function () {
      const userID = Zotero.Users ? Zotero.Users.getCurrentUserID() : "";
      return [
        200,
        "application/json",
        JSON.stringify({ ok: true, version: "1.0.0", userID: String(userID || "") }),
      ];
    },
  };

  Zotero.Server.Endpoints["/folio/upsert-note"] = function () {};
  Zotero.Server.Endpoints["/folio/upsert-note"].prototype = {
    supportedMethods: ["POST"],
    supportedDataTypes: ["application/json"],
    init: async function (requestData) {
      try {
        const body =
          typeof requestData.data === "string"
            ? JSON.parse(requestData.data || "{}")
            : requestData.data || {};
        const parentKey = String(body.parentKey || "").trim();
        const bookId = String(body.bookId || "").trim();
        const noteKey = String(body.noteKey || "").trim();
        const html = String(body.html || "");
        const tags = Array.isArray(body.tags) ? body.tags : ["folio-notes"];

        if (!parentKey || !html) {
          return [400, "application/json", JSON.stringify({ ok: false, error: "parentKey and html required" })];
        }

        const libID = Zotero.Libraries.userLibraryID;
        const parentItem = await Zotero.Items.getByLibraryAndKeyAsync(libID, parentKey);
        if (!parentItem) {
          return [404, "application/json", JSON.stringify({ ok: false, error: `Parent item ${parentKey} not found` })];
        }

        let noteItem = null;
        if (noteKey) {
          const existing = await Zotero.Items.getByLibraryAndKeyAsync(libID, noteKey);
          if (existing && existing.isNote() && !existing.deleted) {
            noteItem = existing;
          }
        }
        if (!noteItem && bookId) {
          const noteIDs = parentItem.getNotes();
          for (const nid of noteIDs) {
            const cand = await Zotero.Items.getAsync(nid);
            if (!cand || cand.deleted) continue;
            const ntext = cand.getNote() || "";
            if (ntext.includes(`data-folio-book-id="${bookId}"`) || ntext.includes(`Folio ID: ${bookId}`)) {
              noteItem = cand;
              break;
            }
          }
        }

        let action = "updated";
        if (!noteItem) {
          noteItem = new Zotero.Item("note");
          noteItem.libraryID = libID;
          noteItem.parentID = parentItem.id;
          action = "created";
        }

        noteItem.setNote(html);
        for (const t of tags) {
          if (t && !noteItem.hasTag(t)) {
            noteItem.addTag(String(t));
          }
        }
        await noteItem.saveTx();

        return [
          200,
          "application/json",
          JSON.stringify({ ok: true, noteKey: noteItem.key, action }),
        ];
      } catch (err) {
        return [
          500,
          "application/json",
          JSON.stringify({ ok: false, error: String(err && err.message ? err.message : err) }),
        ];
      }
    },
  };
}

function unregisterLocalEndpoints() {
  if (!Zotero.Server || !Zotero.Server.Endpoints) return;
  delete Zotero.Server.Endpoints["/folio/ping"];
  delete Zotero.Server.Endpoints["/folio/upsert-note"];
}

function addToWindow(win) {
  const doc = win.document;
  if (!doc) return;

  const itemMenu = doc.getElementById("zotero-itemmenu");
  if (itemMenu && !doc.getElementById(FOLIO_MENU_ITEM_ID)) {
    const mi = doc.createXULElement("menuitem");
    mi.id = FOLIO_MENU_ITEM_ID;
    mi.setAttribute("label", "Open in Folio");
    mi.addEventListener("command", () => openSelectedInFolio(win));
    itemMenu.appendChild(mi);
    addedElementIDs.push(FOLIO_MENU_ITEM_ID);
  }

  const toolsMenu = doc.getElementById("menu_ToolsPopup");
  if (toolsMenu && !doc.getElementById(FOLIO_TOOLS_ITEM_ID)) {
    const ti = doc.createXULElement("menuitem");
    ti.id = FOLIO_TOOLS_ITEM_ID;
    ti.setAttribute("label", "Folio Bridge: Set Folio URL…");
    ti.addEventListener("command", () => promptForFolioUrl(win));
    toolsMenu.appendChild(ti);
    addedElementIDs.push(FOLIO_TOOLS_ITEM_ID);
  }
}

function removeFromWindow(win) {
  const doc = win.document;
  if (!doc) return;
  for (const id of [FOLIO_MENU_ITEM_ID, FOLIO_TOOLS_ITEM_ID]) {
    const el = doc.getElementById(id);
    if (el) el.remove();
  }
}

function startup() {
  registerLocalEndpoints();
  for (const win of Zotero.getMainWindows()) {
    addToWindow(win);
  }
}

function shutdown() {
  unregisterLocalEndpoints();
  for (const win of Zotero.getMainWindows()) {
    removeFromWindow(win);
  }
}

function onMainWindowLoad({ window }) {
  addToWindow(window);
}

function onMainWindowUnload({ window }) {
  removeFromWindow(window);
}

function install() {}
function uninstall() {}
