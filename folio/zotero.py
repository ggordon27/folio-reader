"""Zotero integration: Web API v3 (Railway/cloud) + Local Zotero 7 API fallback.

Supports:
- Auto-verifying a Zotero API key (auto-detects numeric userID + read/write permissions)
- Fast paginated & incremental (`since=<version>`) tag & metadata sync from Zotero
- Matching Zotero items to Folio books (zotero_key, Drive path/filename, DOI, ISBN, title+author)
- Resolving `?zotero_key=...` deep links from the Zotero 7 "Open in Folio" plugin
- Writing/updating one living HTML child note per Zotero item (Report + color-coded highlights)
"""

from __future__ import annotations

import concurrent.futures
import html as html_mod
import json
import os
import re
import threading
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx

from .config import HIGHLIGHT_SCHEMA
from .db import get_db, get_setting, parse_concept_tags, set_setting
from .export import format_chicago_citation

DEFAULT_ZOTERO_LOCAL_URL = "http://127.0.0.1:23119"
ZOTERO_WEB_API_BASE = "https://api.zotero.org"
FOLIO_NOTE_TAG = "folio-notes"

_HIGHLIGHT_HEX = {
    "blue": "#2563eb",
    "yellow": "#ca8a04",
    "red": "#dc2626",
    "green": "#16a34a",
    "grey": "#6b7280",
}

_ZOTERO_SYNC_LOCK = threading.Lock()
_ZOTERO_SYNC_STATE: Dict[str, Any] = {
    "running": False,
    "phase": "idle",
    "fetched": 0,
    "total": 0,
    "result": None,
    "error": "",
    "started_at": "",
    "finished_at": "",
}


def get_zotero_sync_progress() -> Dict[str, Any]:
    with _ZOTERO_SYNC_LOCK:
        return dict(_ZOTERO_SYNC_STATE)


def _set_sync_progress(**kwargs):
    with _ZOTERO_SYNC_LOCK:
        _ZOTERO_SYNC_STATE.update(kwargs)


def get_zotero_local_url() -> str:
    return (
        get_setting("zotero_local_url", "").strip()
        or os.environ.get("ZOTERO_LOCAL_URL", "").strip()
        or DEFAULT_ZOTERO_LOCAL_URL
    ).rstrip("/")


def get_zotero_web_config() -> Dict[str, str]:
    return {
        "user_id": (
            get_setting("zotero_user_id", "").strip()
            or os.environ.get("ZOTERO_USER_ID", "").strip()
        ),
        "api_key": (
            get_setting("zotero_api_key", "").strip()
            or os.environ.get("ZOTERO_API_KEY", "").strip()
        ),
    }


def is_zotero_auto_sync_enabled() -> bool:
    val = get_setting("zotero_auto_sync", "1").strip().lower()
    return val not in ("0", "false", "no", "off")


def _web_headers(api_key: str) -> Dict[str, str]:
    return {
        "Zotero-API-Key": api_key,
        "Zotero-API-Version": "3",
        "Content-Type": "application/json",
    }


def detect_zotero_base_attachment_path() -> Optional[Path]:
    """Reads Zotero's configured Linked Attachment Base Directory from settings or prefs.js (macOS local only)."""
    configured = get_setting("zotero_base_attachment_path", "").strip()
    if configured:
        p = Path(configured).expanduser()
        if p.exists():
            return p

    profiles_dir = Path.home() / "Library" / "Application Support" / "Zotero" / "Profiles"
    if profiles_dir.is_dir():
        for prefs_file in sorted(profiles_dir.glob("*/prefs.js")):
            try:
                text = prefs_file.read_text(encoding="utf-8", errors="ignore")
                m = re.search(r'user_pref\("extensions\.zotero\.baseAttachmentPath",\s*"([^"]+)"\);', text)
                if m:
                    raw_path = m.group(1).replace("\\\\", "\\")
                    p = Path(raw_path).expanduser()
                    if p.exists():
                        return p
            except OSError:
                continue
    return None


def _norm_unicode(val: str) -> str:
    return unicodedata.normalize("NFC", str(val or "")).strip()


def _norm_filename(name: str) -> str:
    s = _norm_unicode(name)
    s = Path(s).name.lower()
    return re.sub(r"\s+", " ", s).strip()


def _norm_rel_path(path_str: str) -> str:
    s = _norm_unicode(path_str).replace("\\", "/").strip("/")
    if s.lower().startswith("attachments:"):
        s = s[len("attachments:") :].lstrip("/")
    return s.lower()


def _norm_doi(doi: str) -> str:
    s = str(doi or "").strip().lower()
    s = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", s)
    s = re.sub(r"^doi:\s*", "", s)
    return s.strip().rstrip(".")


def _norm_isbn(isbn: str) -> str:
    return re.sub(r"[^0-9xX]", "", str(isbn or "")).upper()


def _norm_title(title: str) -> str:
    s = _norm_unicode(title).lower()
    s = re.sub(r"\.(?:epub|pdf)$", "", s)
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _main_title(title: str) -> str:
    s = _norm_unicode(title).lower()
    s = re.split(r"[:;—]", s, maxsplit=1)[0]
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _first_surname(author_str: str) -> str:
    raw = _norm_unicode(author_str)
    if not raw or raw.lower() in ("unknown", "unknown author"):
        return ""
    first = re.split(r"[;&]|\band\b", raw, maxsplit=1)[0].strip()
    if "," in first:
        fam = first.split(",", 1)[0].strip()
    else:
        toks = first.split()
        fam = toks[-1] if toks else ""
    return re.sub(r"[^a-z0-9]", "", fam.lower())


def _zotero_creators_to_author_str(creators: List[dict]) -> str:
    if not creators:
        return ""
    authors = [c for c in creators if (c.get("creatorType") or "author") in ("author", "editor")]
    if not authors:
        authors = creators
    names = []
    for c in authors:
        if c.get("name"):
            names.append(str(c["name"]).strip())
        else:
            first = str(c.get("firstName") or "").strip()
            last = str(c.get("lastName") or "").strip()
            if first and last:
                names.append(f"{first} {last}")
            elif last:
                names.append(last)
            elif first:
                names.append(first)
    return "; ".join(n for n in names if n)


def _zotero_item_type_to_entry_type(item_type: str) -> str:
    t = str(item_type or "").strip()
    if t in ("journalArticle", "magazineArticle", "newspaperArticle", "preprint"):
        return "article"
    if t in ("bookSection", "conferencePaper", "encyclopediaArticle"):
        return "incollection"
    return "book"


def _zotero_year_from_date(date_str: str) -> str:
    m = re.search(r"\b(1[5-9]\d{2}|20\d{2})\b", str(date_str or ""))
    return m.group(1) if m else ""


def _extract_zotero_tags(item_data: dict) -> List[str]:
    raw = item_data.get("tags") or []
    out: List[str] = []
    seen = set()
    for t in raw:
        val = str(t.get("tag") if isinstance(t, dict) else t or "").strip()
        if not val or val.lower() == FOLIO_NOTE_TAG:
            continue
        lk = val.lower()
        if lk not in seen:
            seen.add(lk)
            out.append(val)
    out.sort(key=lambda s: s.lower())
    return out


def verify_zotero_api_key(api_key: str, save_user_id: bool = True) -> Dict[str, Any]:
    """
    Verifies a Zotero Web API key using Zotero's official `/keys/{key}` endpoint.
    Automatically discovers the numeric `userID`, `username`, and read/write permissions!
    """
    clean_key = str(api_key or "").strip()
    if not clean_key:
        raise ValueError("Please provide a Zotero API key.")

    with httpx.Client(timeout=15.0) as client:
        resp = client.get(
            f"{ZOTERO_WEB_API_BASE}/keys/{clean_key}",
            headers={"Zotero-API-Version": "3"},
        )
        if resp.status_code == 404 or resp.status_code == 403:
            raise RuntimeError(
                "Invalid Zotero API key. Generate a new key at https://www.zotero.org/settings/keys/new "
                "with 'Allow library access' and 'Allow write access' checked."
            )
        if resp.status_code != 200:
            raise RuntimeError(f"Zotero Web API returned HTTP {resp.status_code}: {resp.text[:200]}")
        info = resp.json()

    user_id = str(info.get("userID") or "").strip()
    username = str(info.get("username") or "").strip()
    access = (info.get("access") or {}).get("user") or {}
    can_read = bool(access.get("library"))
    can_write = bool(access.get("write"))
    can_notes = bool(access.get("notes") or can_write)

    if save_user_id and user_id:
        set_setting("zotero_user_id", user_id)
        if username:
            set_setting("zotero_username", username)

    warnings: List[str] = []
    if not can_read:
        warnings.append("Key does not have 'Allow library access' enabled (needed to read tags & items).")
    if not can_write and not can_notes:
        warnings.append("Key does not have 'Allow write access' enabled (needed to attach Folio reading notes).")

    return {
        "ok": True,
        "user_id": user_id,
        "username": username,
        "can_read": can_read,
        "can_write": can_write,
        "can_notes": can_notes,
        "warnings": warnings,
    }


def resolve_zotero_attachment_path(att_data: dict, att_key: str) -> Optional[Path]:
    """Resolves a Zotero attachment's local file path on disk (macOS local only)."""
    link_mode = str(att_data.get("linkMode") or "")
    raw_path = _norm_unicode(att_data.get("path") or "")
    filename = _norm_unicode(att_data.get("filename") or "")

    candidates: List[Path] = []
    if link_mode == "linked_file" and raw_path:
        if raw_path.startswith("attachments:"):
            rel = raw_path[len("attachments:") :].lstrip("/")
            base = detect_zotero_base_attachment_path()
            if base:
                candidates.append(base / rel)
        else:
            candidates.append(Path(raw_path).expanduser())
    elif link_mode in ("imported_file", "imported_url") and att_key:
        storage_dir = Path.home() / "Zotero" / "storage" / att_key
        if filename:
            candidates.append(storage_dir / filename)
        elif storage_dir.is_dir():
            for ext in ("*.epub", "*.pdf"):
                found = list(storage_dir.glob(ext))
                if found:
                    candidates.append(found[0])

    for cand in candidates:
        if cand.is_file():
            return cand
        parent = cand.parent
        if parent.is_dir():
            target_nfc = _norm_unicode(cand.name).lower()
            try:
                for entry in parent.iterdir():
                    if _norm_unicode(entry.name).lower() == target_nfc and entry.is_file():
                        return entry
            except OSError:
                pass
    return None


def _is_local_zotero_available(local_url: str) -> Tuple[bool, bool, str, str]:
    """Returns (local_connected, bridge_connected, bridge_version, detected_user_id)."""
    local_connected = False
    bridge_connected = False
    bridge_version = ""
    detected_user_id = ""
    try:
        with httpx.Client(timeout=1.2) as client:
            try:
                r = client.get(f"{local_url}/api/users/0/items", params={"limit": 1})
                if r.status_code == 200:
                    local_connected = True
                    items = r.json()
                    if isinstance(items, list) and items:
                        lib_id = (items[0].get("library") or {}).get("id")
                        if lib_id:
                            detected_user_id = str(lib_id)
            except Exception:
                pass
            if local_connected:
                try:
                    rb = client.get(f"{local_url}/folio/ping")
                    if rb.status_code == 200:
                        bdata = rb.json()
                        if isinstance(bdata, dict) and bdata.get("ok"):
                            bridge_connected = True
                            bridge_version = str(bdata.get("version") or "")
                except Exception:
                    pass
    except Exception:
        pass
    return local_connected, bridge_connected, bridge_version, detected_user_id


def get_zotero_status() -> Dict[str, Any]:
    """Checks Zotero Web API config and (if running locally) local Zotero Desktop connectivity."""
    local_url = get_zotero_local_url()
    web_cfg = get_zotero_web_config()
    web_configured = bool(web_cfg["api_key"] and web_cfg["user_id"])

    # Only probe localhost when not clearly in a Railway/cloud container (fast fail anyway)
    local_connected = False
    bridge_connected = False
    bridge_version = ""
    detected_user_id = web_cfg["user_id"]
    if not os.environ.get("RAILWAY_ENVIRONMENT"):
        local_connected, bridge_connected, bridge_version, local_uid = _is_local_zotero_available(local_url)
        if local_uid and not detected_user_id:
            detected_user_id = local_uid

    conn = get_db()
    try:
        linked_cnt = conn.execute(
            "SELECT COUNT(*) AS cnt FROM books WHERE COALESCE(zotero_key, '') != '' AND id NOT IN (SELECT id FROM hidden_books)"
        ).fetchone()["cnt"]
        tagged_cnt = conn.execute(
            "SELECT COUNT(*) AS cnt FROM books WHERE COALESCE(zotero_tags, '[]') NOT IN ('', '[]') AND id NOT IN (SELECT id FROM hidden_books)"
        ).fetchone()["cnt"]
    finally:
        conn.close()

    api_key = web_cfg["api_key"]
    key_masked = (api_key[:4] + "..." + api_key[-4:]) if len(api_key) > 8 else ("Configured" if api_key else "")

    return {
        "web_api_configured": web_configured,
        "zotero_key_masked": key_masked,
        "zotero_user_id": detected_user_id,
        "zotero_username": get_setting("zotero_username", ""),
        "local_connected": local_connected,
        "bridge_connected": bridge_connected,
        "bridge_version": bridge_version,
        "zotero_local_url": local_url,
        "zotero_auto_sync": is_zotero_auto_sync_enabled(),
        "linked_books_count": int(linked_cnt),
        "tagged_books_count": int(tagged_cnt),
        "last_sync_at": get_setting("zotero_last_sync_at", ""),
        "last_library_version": get_setting("zotero_library_version", ""),
        "connected": web_configured or local_connected,
        "can_write_notes": web_configured or bridge_connected,
    }


def _resolve_read_transport() -> Tuple[str, str, Dict[str, str]]:
    """
    Chooses the best Zotero read transport:
    1. Zotero Web API v3 if configured (works on Railway + everywhere)
    2. Local Zotero 7 API if reachable on localhost
    Returns (mode, base_items_url, headers).
    """
    web_cfg = get_zotero_web_config()
    if web_cfg["api_key"]:
        user_id = web_cfg["user_id"]
        if not user_id:
            info = verify_zotero_api_key(web_cfg["api_key"], save_user_id=True)
            user_id = info["user_id"]
        if user_id:
            return "web_api", f"{ZOTERO_WEB_API_BASE}/users/{user_id}", _web_headers(web_cfg["api_key"])

    local_url = get_zotero_local_url()
    local_ok, _, _, _ = _is_local_zotero_available(local_url)
    if local_ok:
        return "local_api", f"{local_url}/api/users/0", {}

    raise RuntimeError(
        "Zotero is not connected. Open Settings → Zotero Integration and paste your Zotero API key "
        "(from https://www.zotero.org/settings/keys/new) — Folio will automatically detect your User ID."
    )


def _fetch_zotero_items_paginated(
    client: httpx.Client,
    base_url: str,
    headers: Dict[str, str],
    params: Optional[Dict[str, Any]] = None,
    max_items: int = 250000,
    progress_cb=None,
) -> Tuple[List[dict], str]:
    """
    Fetches paginated items from Zotero Web API v3 or Local API, using a 4-worker
    thread pool for large libraries while politely respecting Backoff / Retry-After.
    """
    page_size = 100
    base_params = dict(params or {})

    # First page tells us Total-Results & Last-Modified-Version
    first_resp = client.get(f"{base_url}/items", params={**base_params, "limit": page_size, "start": 0}, headers=headers)
    if first_resp.status_code == 429:
        time.sleep(min(15.0, float(first_resp.headers.get("Retry-After") or "3")))
        first_resp = client.get(f"{base_url}/items", params={**base_params, "limit": page_size, "start": 0}, headers=headers)
    if first_resp.status_code == 304:
        return [], ""
    if first_resp.status_code != 200:
        raise RuntimeError(f"Zotero API returned HTTP {first_resp.status_code}: {first_resp.text[:240]}")

    last_version = str(first_resp.headers.get("Last-Modified-Version") or "").strip()
    total_hdr = first_resp.headers.get("Total-Results")
    total_expected = int(total_hdr) if (total_hdr and total_hdr.isdigit()) else 0
    first_batch = first_resp.json()
    if not isinstance(first_batch, list) or not first_batch:
        return [], last_version

    all_items: List[dict] = list(first_batch)
    if progress_cb:
        progress_cb(len(all_items), total_expected or len(all_items))

    if len(first_batch) < page_size or (total_expected and len(all_items) >= total_expected):
        return all_items, last_version

    cap = min(max_items, total_expected) if total_expected else max_items
    offsets = list(range(page_size, cap, page_size))

    def _fetch_page(start_offset: int) -> List[dict]:
        req_params = {**base_params, "limit": page_size, "start": start_offset}
        for attempt in range(4):
            resp = client.get(f"{base_url}/items", params=req_params, headers=headers)
            if resp.status_code == 429 or resp.status_code >= 500:
                wait_s = min(15.0, float(resp.headers.get("Retry-After") or (2.0 * (attempt + 1))))
                time.sleep(wait_s)
                continue
            if resp.status_code != 200:
                raise RuntimeError(f"Zotero API returned HTTP {resp.status_code}: {resp.text[:240]}")
            backoff = resp.headers.get("Backoff")
            if backoff:
                try:
                    time.sleep(min(5.0, float(backoff)))
                except ValueError:
                    pass
            data = resp.json()
            return data if isinstance(data, list) else []
        raise RuntimeError(f"Zotero API page at offset {start_offset} failed after retries")

    if total_expected > page_size:
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            for batch in pool.map(_fetch_page, offsets):
                if batch:
                    all_items.extend(batch)
                if progress_cb:
                    progress_cb(len(all_items), total_expected)
    else:
        for off in offsets:
            batch = _fetch_page(off)
            if not batch:
                break
            all_items.extend(batch)
            if progress_cb:
                progress_cb(len(all_items), len(all_items))
            if len(batch) < page_size:
                break

    return all_items, last_version


def _build_zotero_indexes(
    parent_items: Dict[str, dict],
    attachments_by_parent: Dict[str, List[dict]],
) -> Dict[str, Dict[str, List[str]]]:
    by_rel_path: Dict[str, List[str]] = {}
    by_filename: Dict[str, List[str]] = {}
    by_doi: Dict[str, List[str]] = {}
    by_isbn: Dict[str, List[str]] = {}
    by_title_author: Dict[str, List[str]] = {}
    by_main_title_author: Dict[str, List[str]] = {}

    for key, item in parent_items.items():
        data = item.get("data") or {}
        doi = _norm_doi(data.get("DOI") or "")
        if doi:
            by_doi.setdefault(doi, []).append(key)

        isbn = _norm_isbn(data.get("ISBN") or "")
        if isbn:
            by_isbn.setdefault(isbn, []).append(key)

        title = str(data.get("title") or "")
        author_str = _zotero_creators_to_author_str(data.get("creators") or [])
        fam = _first_surname(author_str)
        nt = _norm_title(title)
        mt = _main_title(title)
        if nt and fam:
            by_title_author.setdefault(f"{nt}||{fam}", []).append(key)
        if mt and fam and len(mt) >= 6:
            by_main_title_author.setdefault(f"{mt}||{fam}", []).append(key)

        for att in attachments_by_parent.get(key, []):
            ad = att.get("data") or {}
            raw_path = str(ad.get("path") or "")
            fname = str(ad.get("filename") or "")
            if raw_path:
                rp = _norm_rel_path(raw_path)
                if rp:
                    by_rel_path.setdefault(rp, []).append(key)
                fn = _norm_filename(raw_path)
                if fn:
                    by_filename.setdefault(fn, []).append(key)
            if fname:
                fn = _norm_filename(fname)
                if fn:
                    by_filename.setdefault(fn, []).append(key)

    return {
        "by_rel_path": by_rel_path,
        "by_filename": by_filename,
        "by_doi": by_doi,
        "by_isbn": by_isbn,
        "by_title_author": by_title_author,
        "by_main_title_author": by_main_title_author,
    }


def _match_book_to_zotero_key(
    book: dict,
    parent_items: Dict[str, dict],
    indexes: Dict[str, Dict[str, List[str]]],
) -> str:
    existing = str(book.get("zotero_key") or "").strip()
    if existing and existing in parent_items:
        return existing

    # 1. Relative path match (e.g. Drive folder_path "nerd stuff/marxism/..." + name)
    folder_path = _norm_unicode(book.get("folder_path") or "").replace("\\", "/").strip("/")
    name = _norm_unicode(book.get("name") or "")
    if folder_path and name:
        fp_lower = folder_path.lower()
        for prefix in ("nerd stuff/", "my drive/nerd stuff/"):
            if fp_lower.startswith(prefix):
                rel = f"{folder_path[len(prefix):]}/{name}".lower().strip("/")
                hits = indexes["by_rel_path"].get(rel)
                if hits:
                    return hits[0]

    # 2. Exact filename match
    fn = _norm_filename(name)
    if fn:
        hits = indexes["by_filename"].get(fn)
        if hits and len(set(hits)) == 1:
            return hits[0]

    # 3. DOI match
    doi = _norm_doi(book.get("doi") or "")
    if doi:
        hits = indexes["by_doi"].get(doi)
        if hits:
            return hits[0]

    # 4. ISBN match
    isbn = _norm_isbn(book.get("isbn") or "")
    if isbn:
        hits = indexes["by_isbn"].get(isbn)
        if hits:
            return hits[0]

    # 5. Normalized title + first author surname
    title = str(book.get("title") or book.get("name") or "")
    fam = _first_surname(book.get("author") or "")
    if fam:
        nt = _norm_title(title)
        if nt:
            hits = indexes["by_title_author"].get(f"{nt}||{fam}")
            if hits:
                return hits[0]
        mt = _main_title(title)
        if mt and len(mt) >= 6:
            hits = indexes["by_main_title_author"].get(f"{mt}||{fam}")
            if hits and len(set(hits)) == 1:
                return hits[0]

    return ""


def _zotero_biblio_fields(data: dict) -> Dict[str, str]:
    item_type = str(data.get("itemType") or "")
    container = (
        str(data.get("publicationTitle") or "").strip()
        or str(data.get("bookTitle") or "").strip()
        or str(data.get("proceedingsTitle") or "").strip()
    )
    return {
        "title": str(data.get("title") or "").strip(),
        "author": _zotero_creators_to_author_str(data.get("creators") or []),
        "publisher": str(data.get("publisher") or "").strip(),
        "pub_year": _zotero_year_from_date(data.get("date") or ""),
        "entry_type": _zotero_item_type_to_entry_type(item_type),
        "container_title": container,
        "volume": str(data.get("volume") or "").strip(),
        "issue": str(data.get("issue") or "").strip(),
        "pages": str(data.get("pages") or "").strip(),
        "place": str(data.get("place") or "").strip(),
        "edition": str(data.get("edition") or "").strip(),
        "doi": _norm_doi(data.get("DOI") or ""),
        "isbn": str(data.get("ISBN") or "").strip(),
    }


def sync_zotero_library(full_sync: bool = False) -> Dict[str, Any]:
    """
    Syncs Zotero items & tags into Folio (via Zotero Web API v3 on Railway, or local Zotero API).
    Uses incremental `since=<libraryVersion>` on subsequent syncs when `full_sync=False` for speed!
    """
    mode, base_url, headers = _resolve_read_transport()
    prev_version = "" if full_sync else get_setting("zotero_library_version", "").strip()
    params: Dict[str, Any] = {"itemType": "-note"}
    if prev_version and prev_version.isdigit():
        params["since"] = prev_version

    _set_sync_progress(phase="fetching", fetched=0, total=0, error="")
    with httpx.Client(timeout=45.0) as client:
        all_items, new_version = _fetch_zotero_items_paginated(
            client,
            base_url,
            headers,
            params=params,
            progress_cb=lambda f, t: _set_sync_progress(fetched=f, total=t),
        )
    _set_sync_progress(phase="matching")

    parent_items: Dict[str, dict] = {}
    attachments_by_parent: Dict[str, List[dict]] = {}
    for item in all_items:
        key = str(item.get("key") or "").strip()
        data = item.get("data") or {}
        itype = str(data.get("itemType") or "")
        if not key or itype in ("note", "annotation"):
            continue
        if itype == "attachment":
            ctype = str(data.get("contentType") or "").lower()
            raw_path = str(data.get("path") or "").lower()
            fname = str(data.get("filename") or "").lower()
            if (
                "pdf" in ctype
                or "epub" in ctype
                or raw_path.endswith((".pdf", ".epub"))
                or fname.endswith((".pdf", ".epub"))
            ):
                parent_key = str(data.get("parentItem") or "").strip()
                if parent_key:
                    attachments_by_parent.setdefault(parent_key, []).append(item)
        else:
            parent_items[key] = item

    indexes = _build_zotero_indexes(parent_items, attachments_by_parent)
    now_iso = datetime.now(timezone.utc).isoformat()

    conn = get_db()
    matched_count = 0
    newly_linked = 0
    tags_updated = 0
    total_books = 0
    try:
        rows = conn.execute(
            """
            SELECT id, name, title, author, folder_path, doi, isbn,
                   zotero_key, zotero_tags, publisher, pub_year, entry_type,
                   container_title, volume, issue, pages, place, edition
            FROM books
            WHERE id NOT IN (SELECT id FROM hidden_books)
            """
        ).fetchall()
        total_books = len(rows)

        with conn:
            for r in rows:
                book = dict(r)
                zkey = _match_book_to_zotero_key(book, parent_items, indexes)
                if not zkey:
                    continue
                matched_count += 1
                if not (book.get("zotero_key") or "").strip():
                    newly_linked += 1

                zdata = parent_items[zkey].get("data") or {}
                ztags = _extract_zotero_tags(zdata)
                ztags_json = json.dumps(ztags, ensure_ascii=False)
                if ztags_json != (book.get("zotero_tags") or "[]"):
                    tags_updated += 1

                bib = _zotero_biblio_fields(zdata)
                conn.execute(
                    """
                    UPDATE books
                    SET zotero_key = ?,
                        zotero_tags = ?,
                        publisher = COALESCE(NULLIF(publisher, ''), ?),
                        pub_year = COALESCE(NULLIF(pub_year, ''), ?),
                        entry_type = COALESCE(NULLIF(entry_type, ''), ?),
                        container_title = COALESCE(NULLIF(container_title, ''), ?),
                        volume = COALESCE(NULLIF(volume, ''), ?),
                        issue = COALESCE(NULLIF(issue, ''), ?),
                        pages = COALESCE(NULLIF(pages, ''), ?),
                        place = COALESCE(NULLIF(place, ''), ?),
                        edition = COALESCE(NULLIF(edition, ''), ?),
                        doi = COALESCE(NULLIF(doi, ''), ?),
                        isbn = COALESCE(NULLIF(isbn, ''), ?)
                    WHERE id = ?
                    """,
                    (
                        zkey,
                        ztags_json,
                        bib["publisher"],
                        bib["pub_year"],
                        bib["entry_type"],
                        bib["container_title"],
                        bib["volume"],
                        bib["issue"],
                        bib["pages"],
                        bib["place"],
                        bib["edition"],
                        bib["doi"],
                        bib["isbn"],
                        book["id"],
                    ),
                )
    finally:
        conn.close()

    set_setting("zotero_last_sync_at", now_iso)
    if new_version:
        set_setting("zotero_library_version", new_version)

    res = {
        "ok": True,
        "transport": mode,
        "incremental": bool(prev_version),
        "zotero_items_scanned": len(parent_items),
        "folio_books_scanned": total_books,
        "matched_books": matched_count,
        "newly_linked": newly_linked,
        "tags_updated": tags_updated,
        "library_version": new_version or prev_version,
        "synced_at": now_iso,
    }
    _set_sync_progress(phase="done", result=res)
    return res


def start_zotero_sync_background(full_sync: bool = False) -> Dict[str, Any]:
    """Starts Zotero library sync in a background daemon thread so huge libraries never hit HTTP timeouts."""
    with _ZOTERO_SYNC_LOCK:
        if _ZOTERO_SYNC_STATE.get("running"):
            return {"ok": True, "already_running": True, "progress": dict(_ZOTERO_SYNC_STATE)}
        _ZOTERO_SYNC_STATE.update(
            {
                "running": True,
                "phase": "starting",
                "fetched": 0,
                "total": 0,
                "result": None,
                "error": "",
                "started_at": datetime.now(timezone.utc).isoformat(),
                "finished_at": "",
            }
        )

    def _worker():
        try:
            res = sync_zotero_library(full_sync=full_sync)
            _set_sync_progress(
                running=False,
                phase="done",
                result=res,
                error="",
                finished_at=datetime.now(timezone.utc).isoformat(),
            )
        except Exception as exc:
            _set_sync_progress(
                running=False,
                phase="error",
                error=str(exc),
                finished_at=datetime.now(timezone.utc).isoformat(),
            )

    t = threading.Thread(target=_worker, daemon=True, name="folio-zotero-sync")
    t.start()
    return {"ok": True, "started": True, "progress": get_zotero_sync_progress()}


def search_zotero_items(query: str, limit: int = 20) -> List[dict]:
    """Searches Zotero (Web API or Local API) for bibliographic items (for manual linking in Folio)."""
    q = str(query or "").strip()
    if not q:
        return []
    _mode, base_url, headers = _resolve_read_transport()
    with httpx.Client(timeout=15.0) as client:
        resp = client.get(
            f"{base_url}/items/top",
            params={"q": q, "limit": min(50, max(1, limit))},
            headers=headers,
        )
        if resp.status_code != 200:
            raise RuntimeError(f"Zotero search failed (HTTP {resp.status_code})")
        items = resp.json()

    results = []
    for item in items if isinstance(items, list) else []:
        data = item.get("data") or {}
        itype = str(data.get("itemType") or "")
        if itype in ("attachment", "note", "annotation"):
            continue
        results.append(
            {
                "key": item.get("key") or "",
                "itemType": itype,
                "title": str(data.get("title") or "").strip(),
                "author": _zotero_creators_to_author_str(data.get("creators") or []),
                "year": _zotero_year_from_date(data.get("date") or ""),
                "doi": _norm_doi(data.get("DOI") or ""),
                "tags": _extract_zotero_tags(data),
            }
        )
    return results


def resolve_or_import_zotero_item(zotero_key: str) -> Dict[str, Any]:
    """
    Resolves a Zotero item key (parent item OR PDF/EPUB attachment) to a Folio book_id.
    Works on both Railway (via Zotero Web API v3 matching Drive books) and local Mac (can also import local files).
    """
    key = re.sub(r"[^A-Za-z0-9]", "", str(zotero_key or "").strip())
    if not key:
        raise ValueError("Invalid Zotero item key")

    # Fast path: already linked in Folio SQLite (no network call needed!)
    conn = get_db()
    try:
        fast_row = conn.execute(
            "SELECT id, name, title, format FROM books WHERE zotero_key = ? AND id NOT IN (SELECT id FROM hidden_books) LIMIT 1",
            (key,),
        ).fetchone()
    finally:
        conn.close()
    if fast_row:
        return {
            "ok": True,
            "book_id": fast_row["id"],
            "zotero_key": key,
            "matched": True,
            "imported": False,
            "title": fast_row["title"] or fast_row["name"],
            "format": fast_row["format"] or "epub",
        }

    mode, base_url, headers = _resolve_read_transport()
    with httpx.Client(timeout=20.0) as client:
        r = client.get(f"{base_url}/items/{key}", headers=headers)
        if r.status_code != 200:
            raise RuntimeError(f"Zotero item '{key}' not found (HTTP {r.status_code})")
        item = r.json()
        data = item.get("data") or {}
        itype = str(data.get("itemType") or "")

        parent_item = item
        parent_key = key
        chosen_att: Optional[dict] = None

        if itype == "attachment":
            chosen_att = item
            p_key = str(data.get("parentItem") or "").strip()
            if p_key:
                pr = client.get(f"{base_url}/items/{p_key}", headers=headers)
                if pr.status_code == 200:
                    parent_item = pr.json()
                    parent_key = p_key
        else:
            cr = client.get(f"{base_url}/items/{key}/children", headers=headers)
            if cr.status_code == 200:
                children = cr.json() if isinstance(cr.json(), list) else []
                readable: List[dict] = []
                for ch in children:
                    cd = ch.get("data") or {}
                    if cd.get("itemType") != "attachment":
                        continue
                    ct = str(cd.get("contentType") or "").lower()
                    rp = str(cd.get("path") or "").lower()
                    fn = str(cd.get("filename") or "").lower()
                    if "epub" in ct or rp.endswith(".epub") or fn.endswith(".epub"):
                        readable.insert(0, ch)  # prefer EPUB if both exist
                    elif "pdf" in ct or rp.endswith(".pdf") or fn.endswith(".pdf"):
                        readable.append(ch)
                if readable:
                    chosen_att = readable[0]

    parent_data = parent_item.get("data") or {}
    ztags = _extract_zotero_tags(parent_data)
    ztags_json = json.dumps(ztags, ensure_ascii=False)
    bib = _zotero_biblio_fields(parent_data)

    conn = get_db()
    try:
        row = conn.execute(
            "SELECT * FROM books WHERE zotero_key = ? AND id NOT IN (SELECT id FROM hidden_books) LIMIT 1",
            (parent_key,),
        ).fetchone()

        if not row:
            all_rows = conn.execute(
                "SELECT id, name, title, author, folder_path, doi, isbn, zotero_key, format FROM books WHERE id NOT IN (SELECT id FROM hidden_books)"
            ).fetchall()
            att_list = [chosen_att] if chosen_att else []
            indexes = _build_zotero_indexes({parent_key: parent_item}, {parent_key: att_list})
            for candidate in all_rows:
                if _match_book_to_zotero_key(dict(candidate), {parent_key: parent_item}, indexes) == parent_key:
                    row = candidate
                    break

        if row:
            book_id = row["id"]
            with conn:
                conn.execute(
                    """
                    UPDATE books
                    SET zotero_key = ?,
                        zotero_tags = ?,
                        publisher = COALESCE(NULLIF(publisher, ''), ?),
                        pub_year = COALESCE(NULLIF(pub_year, ''), ?),
                        entry_type = COALESCE(NULLIF(entry_type, ''), ?),
                        container_title = COALESCE(NULLIF(container_title, ''), ?),
                        volume = COALESCE(NULLIF(volume, ''), ?),
                        issue = COALESCE(NULLIF(issue, ''), ?),
                        pages = COALESCE(NULLIF(pages, ''), ?),
                        place = COALESCE(NULLIF(place, ''), ?),
                        edition = COALESCE(NULLIF(edition, ''), ?),
                        doi = COALESCE(NULLIF(doi, ''), ?),
                        isbn = COALESCE(NULLIF(isbn, ''), ?)
                    WHERE id = ?
                    """,
                    (
                        parent_key,
                        ztags_json,
                        bib["publisher"],
                        bib["pub_year"],
                        bib["entry_type"],
                        bib["container_title"],
                        bib["volume"],
                        bib["issue"],
                        bib["pages"],
                        bib["place"],
                        bib["edition"],
                        bib["doi"],
                        bib["isbn"],
                        book_id,
                    ),
                )
            return {
                "ok": True,
                "book_id": book_id,
                "zotero_key": parent_key,
                "matched": True,
                "imported": False,
                "title": row["title"] or bib["title"] or row["name"],
                "format": row["format"] or "epub",
            }
    finally:
        conn.close()

    # Local fallback: if running on Mac with local disk access, import the local attachment directly
    if chosen_att and mode == "local_api":
        att_key = str(chosen_att.get("key") or parent_key)
        att_data = chosen_att.get("data") or {}
        local_file = resolve_zotero_attachment_path(att_data, att_key)
        if local_file and local_file.is_file():
            fmt = "epub" if local_file.suffix.lower() == ".epub" else "pdf"
            book_id = f"zot_{att_key}"
            now_iso = datetime.now(timezone.utc).isoformat()
            pdf_cat = "article" if (fmt == "pdf" and bib["entry_type"] == "article") else ("book" if fmt == "pdf" else "")

            conn = get_db()
            try:
                with conn:
                    conn.execute(
                        """
                        INSERT INTO books (
                            id, name, title, author, publisher, size, modified_time,
                            folder_path, tags, zotero_key, zotero_tags, local_path,
                            format, pdf_category, pub_year, entry_type, container_title,
                            volume, issue, pages, place, edition, doi, isbn, meta_verified
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, '[]', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                        ON CONFLICT(id) DO UPDATE SET
                            zotero_key = excluded.zotero_key,
                            zotero_tags = excluded.zotero_tags,
                            local_path = excluded.local_path,
                            title = COALESCE(NULLIF(excluded.title, ''), books.title),
                            author = COALESCE(NULLIF(excluded.author, ''), books.author)
                        """,
                        (
                            book_id,
                            local_file.name,
                            bib["title"] or local_file.stem,
                            bib["author"],
                            bib["publisher"],
                            local_file.stat().st_size,
                            now_iso,
                            "Zotero",
                            parent_key,
                            ztags_json,
                            str(local_file),
                            fmt,
                            pdf_cat,
                            bib["pub_year"],
                            bib["entry_type"],
                            bib["container_title"],
                            bib["volume"],
                            bib["issue"],
                            bib["pages"],
                            bib["place"],
                            bib["edition"],
                            bib["doi"],
                            bib["isbn"],
                        ),
                    )
            finally:
                conn.close()

            return {
                "ok": True,
                "book_id": book_id,
                "zotero_key": parent_key,
                "matched": False,
                "imported": True,
                "title": bib["title"] or local_file.stem,
                "format": fmt,
            }

    att_hint = ""
    if chosen_att:
        ad = chosen_att.get("data") or {}
        att_hint = ad.get("filename") or ad.get("path") or ""
    raise RuntimeError(
        f"No matching PDF/EPUB found in your Folio Google Drive library for '{bib['title'] or parent_key}'"
        + (f" (attachment: {att_hint})" if att_hint else "")
        + ". Make sure the file is in your indexed Google Drive folders and click 'Refresh from Drive' first."
    )


def _markdown_to_simple_html(md_text: str) -> str:
    """Converts basic Markdown (headings, bold, italic, bullets, blockquotes, paragraphs) into Zotero-safe HTML."""
    lines = (md_text or "").splitlines()
    out: List[str] = []
    in_ul = False

    def _inline(s: str) -> str:
        esc = html_mod.escape(s)
        esc = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", esc)
        esc = re.sub(r"\*(.+?)\*", r"<em>\1</em>", esc)
        esc = re.sub(r"`([^`]+)`", r"<code>\1</code>", esc)
        return esc

    for raw in lines:
        line = raw.strip()
        if not line:
            if in_ul:
                out.append("</ul>")
                in_ul = False
            continue
        if re.match(r"^[-*•]\s+", line):
            if not in_ul:
                out.append("<ul>")
                in_ul = True
            bullet_text = re.sub(r"^[-*•]\s+", "", line)
            out.append(f"<li>{_inline(bullet_text)}</li>")
            continue
        if in_ul:
            out.append("</ul>")
            in_ul = False
        if line.startswith("### "):
            out.append(f"<h4>{_inline(line[4:])}</h4>")
        elif line.startswith("## "):
            out.append(f"<h3>{_inline(line[3:])}</h3>")
        elif line.startswith("# "):
            out.append(f"<h2>{_inline(line[2:])}</h2>")
        elif line.startswith("> "):
            out.append(f"<blockquote><p>{_inline(line[2:])}</p></blockquote>")
        elif line == "---":
            out.append("<hr/>")
        else:
            out.append(f"<p>{_inline(line)}</p>")

    if in_ul:
        out.append("</ul>")
    return "\n".join(out)


def format_zotero_note_html(book: dict, annotations: List[dict], folio_base_url: str = "") -> str:
    """
    Formats a single living HTML child note for Zotero containing the book's Reading Report
    (if generated) plus all color-coded highlights, reader notes, and Gemini insights.
    """
    book_id = str(book.get("id") or "")
    title = (book.get("title") or book.get("name") or "Untitled").strip()
    citation = format_chicago_citation(book)
    synced_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    base = (folio_base_url or "").strip().rstrip("/")
    open_link_html = (
        f' &middot; <a href="{html_mod.escape(base + "/?book=" + book_id)}">Open in Folio</a>'
        if base
        else ""
    )

    parts: List[str] = [
        f'<div data-folio-book-id="{html_mod.escape(book_id)}">',
        f"<h1>Folio Reading Notes: {html_mod.escape(title)}</h1>",
        f"<p><strong>Citation:</strong> {html_mod.escape(citation)}<br/>"
        f"<strong>Highlights:</strong> {len(annotations)} &middot; "
        f"<strong>Last synced:</strong> {html_mod.escape(synced_str)}{open_link_html}</p>",
    ]

    saved_report = get_setting(f"report_{book_id}", "").strip()
    if saved_report:
        parts.append("<hr/>")
        parts.append("<h2>Synthesized Reading Report</h2>")
        parts.append(_markdown_to_simple_html(saved_report))

    parts.append("<hr/>")
    parts.append("<h2>Highlights by Analytical Category</h2>")

    if not annotations:
        parts.append("<p><em>No highlights saved in Folio yet.</em></p>")
    else:
        known_colors = set(HIGHLIGHT_SCHEMA.keys())
        for color_key, meta in HIGHLIGHT_SCHEMA.items():
            cat_items = [a for a in annotations if (a.get("color") or "yellow").lower() == color_key]
            if not cat_items:
                continue
            hex_color = _HIGHLIGHT_HEX.get(color_key, "#6b7280")
            parts.append(
                f'<h3 style="color:{hex_color};">[{color_key.upper()}] {html_mod.escape(meta["label"])} ({len(cat_items)})</h3>'
            )
            for item in cat_items:
                ch_title = item.get("chapter_title") or f"Section {int(item.get('chapter_index') or 0) + 1}"
                pg_str = f", {item['page_number']}" if item.get("page_number") else ""
                c_tags = parse_concept_tags(item.get("tags"))
                tag_html = (
                    " " + " ".join(f"<code>#{html_mod.escape(t)}</code>" for t in c_tags)
                    if c_tags
                    else ""
                )
                quote = html_mod.escape((item.get("selected_text") or "").strip())
                parts.append(
                    f'<blockquote style="border-left:3px solid {hex_color}; padding-left:10px; margin:8px 0;">'
                    f'<p><strong>[{html_mod.escape(ch_title + pg_str)}]</strong>{tag_html} &ldquo;{quote}&rdquo;</p>'
                    f"</blockquote>"
                )
                if (item.get("note") or "").strip():
                    note_html = html_mod.escape(item["note"].strip()).replace("\n", "<br/>")
                    parts.append(f"<p><strong>Reader Note:</strong> {note_html}</p>")
                if (item.get("gemini_response") or "").strip():
                    parts.append("<p><strong>Gemini Insight:</strong></p>")
                    parts.append(_markdown_to_simple_html(item["gemini_response"].strip()))

        other_items = [a for a in annotations if (a.get("color") or "yellow").lower() not in known_colors]
        if other_items:
            parts.append(f"<h3>[OTHER] Uncategorized Highlights ({len(other_items)})</h3>")
            for item in other_items:
                quote = html_mod.escape((item.get("selected_text") or "").strip())
                parts.append(f"<blockquote><p>&ldquo;{quote}&rdquo;</p></blockquote>")
                if (item.get("note") or "").strip():
                    parts.append(f"<p><strong>Reader Note:</strong> {html_mod.escape(item['note'].strip())}</p>")

    parts.append(f'<p style="font-size:0.8em;color:#888;">Folio ID: {html_mod.escape(book_id)}</p>')
    parts.append("</div>")
    return "\n".join(parts)


def _upsert_note_via_web_api(
    parent_key: str,
    book_id: str,
    note_html: str,
    existing_note_key: str,
    user_id: str,
    api_key: str,
) -> Tuple[str, str]:
    """Creates or updates a single living child note via Zotero Web API v3. Returns (note_key, action)."""
    headers = _web_headers(api_key)
    base = f"{ZOTERO_WEB_API_BASE}/users/{user_id}/items"
    with httpx.Client(timeout=25.0) as client:
        target_key = existing_note_key.strip()
        target_version = None

        if target_key:
            r = client.get(f"{base}/{target_key}", headers=headers)
            if r.status_code == 200:
                d = r.json()
                target_version = d.get("version")
            else:
                target_key = ""

        if not target_key:
            rc = client.get(f"{base}/{parent_key}/children", headers=headers, params={"itemType": "note"})
            if rc.status_code == 200:
                for ch in rc.json() if isinstance(rc.json(), list) else []:
                    body = str((ch.get("data") or {}).get("note") or "")
                    if f'data-folio-book-id="{book_id}"' in body or f"Folio ID: {book_id}" in body:
                        target_key = str(ch.get("key") or "")
                        target_version = ch.get("version")
                        break

        if target_key and target_version is not None:
            patch_headers = {**headers, "If-Unmodified-Since-Version": str(target_version)}
            pr = client.patch(
                f"{base}/{target_key}",
                headers=patch_headers,
                json={"note": note_html, "tags": [{"tag": FOLIO_NOTE_TAG}]},
            )
            if pr.status_code not in (200, 204):
                raise RuntimeError(f"Zotero Web API update failed (HTTP {pr.status_code}): {pr.text[:240]}")
            return target_key, "updated"

        payload = [
            {
                "itemType": "note",
                "parentItem": parent_key,
                "note": note_html,
                "tags": [{"tag": FOLIO_NOTE_TAG}],
            }
        ]
        cr = client.post(base, headers=headers, json=payload)
        if cr.status_code not in (200, 201):
            raise RuntimeError(f"Zotero Web API create failed (HTTP {cr.status_code}): {cr.text[:240]}")
        res = cr.json()
        success = res.get("success") or res.get("successful") or {}
        if isinstance(success, dict) and success:
            first_val = next(iter(success.values()))
            new_key = first_val.get("key") if isinstance(first_val, dict) else str(first_val)
            return str(new_key), "created"
        failed = res.get("failed") or {}
        if failed:
            raise RuntimeError(f"Zotero Web API rejected note: {json.dumps(failed)[:240]}")
        raise RuntimeError(f"Zotero Web API did not return a created note key: {cr.text[:240]}")


def sync_notes_to_zotero(book_id: str, folio_base_url: str = "") -> Dict[str, Any]:
    """
    Creates or updates the single living Folio reading-notes child note on the book's linked Zotero item.
    Uses Zotero Web API v3 first (works on Railway + everywhere), falling back to local Zotero Bridge plugin.
    """
    conn = get_db()
    try:
        book_row = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
        if not book_row:
            raise ValueError("Book not found")
        book = dict(book_row)
        ann_rows = conn.execute(
            "SELECT * FROM annotations WHERE book_id = ? AND COALESCE(deleted_at, '') = '' ORDER BY chapter_index ASC, created_at ASC",
            (book_id,),
        ).fetchall()
        anns = [dict(r) for r in ann_rows]
    finally:
        conn.close()

    parent_key = str(book.get("zotero_key") or "").strip()
    if not parent_key:
        raise RuntimeError(
            "This book is not linked to a Zotero item yet. Click 'Sync Zotero' in the library or link it manually first."
        )

    note_html = format_zotero_note_html(book, anns, folio_base_url=folio_base_url)
    existing_note_key = str(book.get("zotero_note_key") or "").strip()

    note_key = ""
    action = ""
    transport = ""

    # 1. Primary: Zotero Web API v3 (works on Railway cloud + local Mac)
    web_cfg = get_zotero_web_config()
    if web_cfg["api_key"]:
        user_id = web_cfg["user_id"]
        if not user_id:
            info = verify_zotero_api_key(web_cfg["api_key"], save_user_id=True)
            user_id = info["user_id"]
        if user_id:
            note_key, action = _upsert_note_via_web_api(
                parent_key=parent_key,
                book_id=book_id,
                note_html=note_html,
                existing_note_key=existing_note_key,
                user_id=user_id,
                api_key=web_cfg["api_key"],
            )
            transport = "web_api"

    # 2. Fallback: Local Zotero Bridge plugin (when running Folio locally without Web API)
    if not transport and not os.environ.get("RAILWAY_ENVIRONMENT"):
        local_url = get_zotero_local_url()
        try:
            with httpx.Client(timeout=10.0) as client:
                r = client.post(
                    f"{local_url}/folio/upsert-note",
                    json={
                        "parentKey": parent_key,
                        "bookId": book_id,
                        "noteKey": existing_note_key,
                        "html": note_html,
                        "tags": [FOLIO_NOTE_TAG],
                    },
                )
                if r.status_code == 200:
                    rdata = r.json()
                    if isinstance(rdata, dict) and rdata.get("ok"):
                        note_key = str(rdata.get("noteKey") or existing_note_key)
                        action = str(rdata.get("action") or "updated")
                        transport = "local_bridge"
        except httpx.ConnectError:
            pass

    if not transport:
        raise RuntimeError(
            "Zotero Web API is not configured. Open Settings → Zotero Integration and paste your Zotero API key "
            "(with 'Allow library access' and 'Allow write access' checked)."
        )

    now_iso = datetime.now(timezone.utc).isoformat()
    conn = get_db()
    try:
        with conn:
            conn.execute(
                "UPDATE books SET zotero_note_key = ?, zotero_synced_at = ? WHERE id = ?",
                (note_key, now_iso, book_id),
            )
    finally:
        conn.close()

    return {
        "ok": True,
        "book_id": book_id,
        "zotero_key": parent_key,
        "note_key": note_key,
        "action": action,
        "transport": transport,
        "annotation_count": len(anns),
        "synced_at": now_iso,
    }


def link_book_to_zotero(book_id: str, zotero_key: str) -> Dict[str, Any]:
    """Manually links (or unlinks if zotero_key is empty) a Folio book to a Zotero item and pulls its tags."""
    clean_key = re.sub(r"[^A-Za-z0-9]", "", str(zotero_key or "").strip())
    ztags: List[str] = []
    if clean_key:
        try:
            _mode, base_url, headers = _resolve_read_transport()
            with httpx.Client(timeout=10.0) as client:
                r = client.get(f"{base_url}/items/{clean_key}", headers=headers)
                if r.status_code == 200:
                    ztags = _extract_zotero_tags((r.json() or {}).get("data") or {})
        except Exception:
            pass

    conn = get_db()
    try:
        with conn:
            if clean_key:
                conn.execute(
                    "UPDATE books SET zotero_key = ?, zotero_tags = ? WHERE id = ?",
                    (clean_key, json.dumps(ztags, ensure_ascii=False), book_id),
                )
            else:
                conn.execute(
                    "UPDATE books SET zotero_key = '', zotero_tags = '[]', zotero_note_key = '', zotero_synced_at = '' WHERE id = ?",
                    (book_id,),
                )
    finally:
        conn.close()
    return {"ok": True, "book_id": book_id, "zotero_key": clean_key, "zotero_tags": ztags}
